# SPDX-License-Identifier: BSD-2-Clause-Patent
"""平板安装、检查与恢复。"""

import argparse
from contextlib import ExitStack, contextmanager, suppress
import errno
import getpass
import hashlib
import http.client
import inspect
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unicodedata
from urllib.parse import urlsplit
import urllib.request
from uuid import uuid4
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from installer import apple_inputs, baseline, boot_slot, device_firmware, executor, f2fs_shrink, host, layout, macos_seed, prebuilt, tablet_setup, usb_transport
from installer.state import file_sha256, save_json, work_lock
from scripts import pad_device_identity
from tools.build_installer_img import clone_with_extra_cmdline, extract_ramdisk_file, inspect_installer_img

# 主线 Linux 7.4 ath12k 所需公开上游 linux-firmware WCN7850 固件（仅在用户本机临时注入内存启动镜像）。
UPSTREAM_WCN7850_BASE = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/ath12k/WCN7850/hw2.0/"
UPSTREAM_WCN7850_MIRRORS = (
    UPSTREAM_WCN7850_BASE,
    "https://gitlab.com/kernel-firmware/linux-firmware/-/raw/main/ath12k/WCN7850/hw2.0/",
)
UPSTREAM_WCN7850_FILES = (
    ("amss.bin", "fw_amss", "43aadfd3df887f27de74020273aee484bac6a31dd53068f91baf2a9b094d6a68"),
    ("m3.bin", "fw_m3", "0e72f44df7defc269fe92dcea25d4d409046c04b77d41c510c52879b3dfc1055"),
    ("board-2.bin", "fw_b2", "1480382c72a15c07bfd49881e50260150418f40459955662921e42198ec0d3ee"),
)

_STAGE_DESCRIPTIONS = {
    "backup_verified": "原厂引导与分区表备份核验完成",
    "shrink_start": "正在离线检查并无损收缩 Android 数据卷...",
    "userdata_shrunk": "Android 数据卷离线无损缩容完成",
    "scratch_start": "正在初始化平板安装高速暂存区...",
    "scratch_staged": "平板安装高速暂存区已就绪",
    "root_write_start": "正在流式解密并将 macOS 根镜像写入系统分区...",
    "root_verified": "macOS 系统根分区写入与整卷 SHA-256 回读校验通过",
    "data_seed_start": "正在格式化 macOS APFS 数据卷并写入初始账户与系统预置...",
    "data_seeded": "macOS APFS 数据卷初始化完成",
    "esp_and_nvram_staged": "双系统 EFI 启动分区（含原厂恢复备份）与 NVRAM 写入完成",
    "gpt_written": "正在提交双系统 GPT 分区表并执行主备表回读核对...",
    "gpt_committed": "双系统 GPT 分区表已原子提交并通过校验",
    "userdata_erased": "已按选择清空 Android userdata 分区",
    "metadata_erased": "已按选择重置 Android metadata 分区",
    "boot_committed": "已将双系统引导程序挂接至当前活动槽并通过回读校验",
    "boot_slot_active_marked": "当前活动引导槽位状态标记与核验完成",
    "boot_slot_verified": "当前活动引导槽位启动状态核验完成",
    "upgrade_committed": "macOS 启动组件无损升级已提交并通过回读校验",
    "restore_gpt_resume": "正在继续恢复未完成的原厂 GPT 分区表事务...",
    "restore_committed": "原厂 Android 分区表与引导镜像已完整恢复",
}


def _log(message: str) -> None:
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        safe = str(message).encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, flush=True)


def _is_tty(stream=None) -> bool:
    target = sys.stdout if stream is None else stream
    try:
        return bool(hasattr(target, "isatty") and target.isatty())
    except Exception:
        return False


def _fmt_bytes(num_bytes: int | float) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB"):
        if value < 1024.0 or unit == "B" and value < 1024.0:
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} GiB"


def _fmt_duration(seconds: float) -> str:
    secs = max(0, int(seconds + 0.5))
    mins, sec = divmod(secs, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{sec:02d}"
    return f"{mins:02d}:{sec:02d}"


def _char_display_width(ch: str) -> int:
    if ord(ch) < 32:
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_display_width(ch) for ch in text)


def _truncate_display(text: str, max_cols: int) -> str:
    if max_cols <= 0:
        return ""
    if _display_width(text) <= max_cols:
        return text
    if max_cols <= 2:
        out = []
        used = 0
        for ch in text:
            w = _char_display_width(ch)
            if used + w > max_cols:
                break
            out.append(ch)
            used += w
        return "".join(out)
    budget = max_cols - 2
    out = []
    used = 0
    for ch in text:
        w = _char_display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out) + ".."


def _terminal_max_cols() -> int:
    try:
        cols = shutil.get_terminal_size((100, 24)).columns
    except Exception:
        cols = 100
    return max(40, cols - 2)


class _CliProgressBar:
    """跨平台纯 ASCII 终端实时进度条，严格按中日韩双宽字符控制单行列宽，防止终端自动折行刷屏。"""

    def __init__(self, label: str, total: int | None = None, *, stream=None, width: int = 20, max_cols: int | None = None):
        self.label = label
        self.total = total if (total is not None and total > 0) else None
        self.stream = sys.stdout if stream is None else stream
        self.tty = _is_tty(self.stream)
        self.width = width
        self.max_cols = max_cols
        self._anchor_time: float | None = None
        self._anchor_done: int = 0
        self._last_render: float = 0.0
        self._last_width: int = 0
        self._last_milestone: int = 0
        self._active_line: bool = False
        self._finished: bool = False
        self._current_done: int = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.clear_inline()
        elif not self._finished and self._current_done > 0:
            self.finish()
        return False

    def clear_inline(self) -> None:
        if self.tty and self._active_line:
            self.stream.write("\n")
            self.stream.flush()
            self._active_line = False
            self._last_width = 0

    def _write_tty_line(self, line: str, *, newline: bool = False) -> None:
        limit = self.max_cols if self.max_cols is not None else _terminal_max_cols()
        line = _truncate_display(line, limit)
        cur_w = _display_width(line)
        pad_count = max(0, min(self._last_width, limit) - cur_w)
        suffix = "\n" if newline else ""
        self.stream.write("\r" + line + (" " * pad_count) + suffix)
        self.stream.flush()
        self._last_width = 0 if newline else cur_w
        self._active_line = not newline

    def update(self, done: int, total: int | None = None) -> None:
        if self._finished:
            return
        if total is not None and total > 0:
            self.total = total
        done = max(0, int(done))
        if self.total is not None:
            done = min(done, self.total)
        self._current_done = done
        now = time.monotonic()
        if self._anchor_time is None:
            self._anchor_time = now
            self._anchor_done = done
        is_complete = self.total is not None and done >= self.total
        if self.tty:
            if not is_complete and (now - self._last_render) < 0.15:
                return
            self._last_render = now
            line = self._format_line(done, now)
            self._write_tty_line(line, newline=is_complete)
            if is_complete:
                self._finished = True
        else:
            if self.total is None or self.total < (8 << 20):
                return
            pct = int(done * 100 // self.total)
            milestone = (pct // 25) * 25
            if milestone >= 25 and milestone > self._last_milestone:
                self._last_milestone = milestone
                print(f"    {self.label}: {pct}% ({_fmt_bytes(done)} / {_fmt_bytes(self.total)})",
                      file=self.stream, flush=True)
                if milestone >= 100:
                    self._finished = True

    def finish(self) -> None:
        if self._finished:
            return
        target = self.total if self.total is not None else self._current_done
        if self.tty:
            now = time.monotonic()
            if self._anchor_time is None:
                self._anchor_time = now
                self._anchor_done = target
            line = self._format_line(target, now, force_complete=True)
            self._write_tty_line(line, newline=True)
        self._finished = True

    def _format_line(self, done: int, now: float, *, force_complete: bool = False) -> str:
        limit = self.max_cols if self.max_cols is not None else _terminal_max_cols()
        elapsed = max(0.0, now - (self._anchor_time or now))
        delta = max(0, done - self._anchor_done)
        speed = (delta / elapsed) if elapsed >= 0.25 and delta > 0 else 0.0
        speed_str = f"{speed / (1 << 20):.1f} MB/s" if speed >= (1 << 19) else (
            f"{speed / 1024.0:.0f} KB/s" if speed > 0 else "-- MB/s"
        )
        if self.total:
            ratio = 1.0 if force_complete else min(1.0, done / self.total)
            pct = ratio * 100.0
            if ratio >= 1.0:
                eta_str = f"用时 {_fmt_duration(elapsed)}"
            elif speed > 0:
                eta_str = f"剩余 {_fmt_duration((self.total - done) / speed)}"
            else:
                eta_str = "剩余 --:--"
            for bar_w in (self.width, 12):
                filled = int(ratio * bar_w)
                bar = "#" * filled + "-" * (bar_w - filled)
                tail = (f"  [{bar}] {pct:5.1f}%  "
                        f"{_fmt_bytes(done)} / {_fmt_bytes(self.total)}  {speed_str}  {eta_str}")
                candidate = f"    {self.label}{tail}"
                if _display_width(candidate) <= limit:
                    return candidate
            label_budget = max(8, limit - 4 - _display_width(tail))
            return f"    {_truncate_display(self.label, label_budget)}{tail}"
        tail = f"  已传输 {_fmt_bytes(done)}  {speed_str}"
        label_budget = max(8, limit - 4 - _display_width(tail))
        return f"    {_truncate_display(self.label, label_budget)}{tail}"


class _ActivityHeartbeat:
    """在长耗时阻塞步骤（如在线 F2FS 缩容、等待内存系统握手）期间于 TTY 终端显示实时耗时提示。"""

    def __init__(self, label: str, *, delay: float = 3.0, interval: float = 3.0, stream=None):
        self.label = label
        self.delay = delay
        self.interval = interval
        self.stream = sys.stdout if stream is None else stream
        self.tty = _is_tty(self.stream)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_width = 0

    def _worker(self) -> None:
        start = time.monotonic()
        if self._stop.wait(self.delay):
            return
        while not self._stop.is_set():
            elapsed = time.monotonic() - start
            limit = _terminal_max_cols()
            msg = _truncate_display(f"    [进行中] {self.label}（已用时 {_fmt_duration(elapsed)}）...", limit)
            cur_w = _display_width(msg)
            pad = " " * max(0, min(self._last_width, limit) - cur_w)
            try:
                self.stream.write("\r" + msg + pad)
                self.stream.flush()
                self._last_width = cur_w
            except Exception:
                return
            if self._stop.wait(self.interval):
                break

    def __enter__(self):
        if self.tty:
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self.tty and self._last_width > 0:
            try:
                limit = _terminal_max_cols()
                wipe = min(self._last_width, limit)
                self.stream.write("\r" + (" " * wipe) + "\r")
                self.stream.flush()
            except Exception:
                pass
            self._last_width = 0
        return False


def _file_sha256_with_progress(path: Path, label: str | None = None) -> str:
    size = path.stat().st_size
    if size < (32 << 20) or not label:
        return file_sha256(path)
    digest = hashlib.sha256()
    done = 0
    with path.open("rb") as stream, _CliProgressBar(label, size) as bar:
        while chunk := stream.read(4 << 20):
            digest.update(chunk)
            done += len(chunk)
            bar.update(done, size)
    return digest.hexdigest()


def _reuse_cached_apple_components(cache_root: Path, target_apple_dir: Path) -> int:
    """自动关联同缓存根目录下其他小版本已下载完成的 Apple 官方 IPSW 组件（后续仍经 SHA-256 严格核验）。"""
    reused = 0
    if not cache_root.is_dir():
        return 0
    try:
        candidates = sorted(
            (p / "apple" for p in cache_root.iterdir()
             if p.is_dir() and p.name.startswith("v") and (p / "apple") != target_apple_dir and (p / "apple").is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return 0
    if not candidates:
        return 0
    target_apple_dir.mkdir(parents=True, exist_ok=True)
    for src_dir in candidates:
        try:
            entries = list(src_dir.iterdir())
        except OSError:
            continue
        for item in entries:
            if item.name.endswith(".partial") or item.is_symlink() or not item.is_file():
                continue
            dest = target_apple_dir / item.name
            if dest.exists():
                continue
            try:
                os.link(item, dest)
                if not item.name.endswith((".json", ".pem", ".header")):
                    reused += 1
            except OSError:
                continue
    return reused


def _host_device_lock_dir(serial: str, cache_dir: Path | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(serial or "").strip())
    if not safe:
        raise ValueError("缺少有效设备序列号，无法建立主机互斥锁")
    # 同一设备使用独立于 --cache-dir 的固定锁目录，防止跨缓存目录并发操作同一平板。
    _ = cache_dir
    override = os.environ.get("PAD_INSTALLER_LOCK_DIR", "").strip()
    base = Path(override) if override else ROOT / ".cache/pad-installer/locks"
    return base / safe


@contextmanager
def host_device_lock(serial: str, *, cache_dir: Path | None = None):
    """按设备序列号绑定主机并发互斥文件锁，防止同一平板被多终端并发刷写。"""
    lock_dir = _host_device_lock_dir(serial, cache_dir)
    cm = work_lock(lock_dir)
    try:
        cm.__enter__()
    except OSError as exc:
        lock_busy = (
            exc.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))
            or getattr(exc, "winerror", None) in (32, 33)
        )
        if lock_busy:
            raise RuntimeError(f"设备 {serial} 已有正在运行的主机安装或恢复任务，请勿并发操作") from exc
        raise RuntimeError(f"无法创建或访问设备 {serial} 的主机锁文件 ({lock_dir}): {exc}") from exc
    exc_info = (None, None, None)
    try:
        yield lock_dir
    except BaseException:
        exc_info = sys.exc_info()
        raise
    finally:
        cm.__exit__(*exc_info)


def _fetch_upstream_wcn7850(cache_dir: Path, proxy: str | None = None) -> dict[str, tuple[int, bytes]]:
    """按精确 SHA-256 缓存公开上游 WCN7850 无线固件，离线时优雅降级返回空字典。"""
    folder = Path(cache_dir) / "linux-firmware-wcn7850"
    opener = apple_inputs.build_url_opener(proxy)
    staged = {}
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for remote_name, staged_name, expected_sha in UPSTREAM_WCN7850_FILES:
            local = folder / staged_name
            if not (local.is_file() and file_sha256(local) == expected_sha):
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    part = Path(tmp) / staged_name
                    last_exc = None
                    for base_url in UPSTREAM_WCN7850_MIRRORS:
                        try:
                            req = urllib.request.Request(
                                base_url + remote_name,
                                headers={"User-Agent": "curl/8.5.0"},
                            )
                            with opener.open(req, timeout=60) as resp, part.open("wb") as out:
                                shutil.copyfileobj(resp, out)
                            if file_sha256(part) != expected_sha:
                                raise ValueError(f"{remote_name} SHA-256 校验失败")
                            part.replace(local)
                            last_exc = None
                            break
                        except (OSError, ValueError, http.client.HTTPException) as exc:
                            last_exc = exc
                            with suppress(OSError):
                                part.unlink()
                    if last_exc is not None:
                        raise last_exc
            staged["opt/caihong/upstream-ath12k/" + staged_name] = (0o644, local.read_bytes())
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"提示：未能缓存上游 WCN7850 无线固件（{exc}），将回退使用平板原厂固件", file=sys.stderr)
        return {}
    return staged


def _bootstrap_options(sub):
    sub.add_argument("--action", choices=tablet_setup.ACTIONS, default="install")
    sub.add_argument("--mode", choices=("host-usb", "tablet-wifi", "tablet-wizard"), default="host-usb")
    sub.add_argument("--proxy", help="电脑下载代理")
    sub.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE)
    sub.add_argument("--version", default=(ROOT / "VERSION").read_text().strip())
    sub.add_argument("--cache-dir", type=Path, default=Path(".cache/pad-installer"))
    sub.add_argument("--ipsw", default=layout.BOARD["ipsw"]["url"])
    sub.add_argument("--installer-img", type=Path, help="本地安装镜像")
    sub.add_argument("--transport", choices=("auto", "serial", "adb"), default="auto")
    sub.add_argument("--port", help="安装器串口")
    sub.add_argument("--wifi-ssid")
    sub.add_argument("--wifi-psk")
    sub.add_argument("--wifi-security", choices=("open", "wpa2-psk", "wpa3-sae"),
                     help="预置给新 macOS 系统的 Wi-Fi 安全类型（默认按密码自动识别）")
    sub.add_argument("--account-user", default=macos_seed.DEFAULT_USER)
    sub.add_argument("--account-password", default=macos_seed.DEFAULT_PASSWORD)
    sub.add_argument("--no-auto-login", action="store_true")
    sub.add_argument("--tablet-proxy", help="平板可访问的下载代理")
    capacity = sub.add_mutually_exclusive_group()
    capacity.add_argument("--data-gib", type=int, help="macOS 数据分区容量")
    capacity.add_argument("--android-gib", type=int, help="Android 用户数据分区容量")
    sub.add_argument("--prompt-partition-size", action="store_true",
                     help="在预览模式下也启用交互式分区容量选择")
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument("--keep-android-data", action="store_true", help="保留 Android 数据（安装默认）")
    mode.add_argument("--erase-userdata", action="store_true", help="清空 Android 数据")
    sub.add_argument("--pure-macos", action="store_true",
                     help="首次安装时启用纯 macOS 单系统空间最大化布局（清空原厂 Android 数据，仅保留最小 4 GiB 占位）")
    sub.add_argument("--allow-mismatched-baseline", action="store_true",
                     help="仅用于 restore：在已确认底包兼容时放行基线不匹配恢复")
    init_boot_mode = sub.add_mutually_exclusive_group()
    init_boot_mode.add_argument("--allow-modified-init-boot", action="store_true",
                                help="在 boot 与 vendor_boot 完全匹配时放行被 Magisk/Root 改写的 init_boot")
    init_boot_mode.add_argument("--strict-init-boot", action="store_true",
                                help="恢复单系统时严格校验 init_boot 哈希一致（拒绝已被 Root 改写的 init_boot）")
    sub.add_argument("--dry-run", action="store_true", help="只读预览")
    sub.add_argument("--yes", action="store_true", help="预览后直接执行")
    sub.add_argument("--public-key", action="append", type=Path, dest="public_keys",
                     help="受信 Ed25519 公钥 PEM 路径（可重复指定，指定后主机和平板均强制验签）")
    sub.add_argument("--require-signature", action="store_true",
                     help="强制要求并校验发布清单 Ed25519 签名")


FastbootLinkError = pad_device_identity.FastbootLinkError
_is_broken_fastboot_serial = pad_device_identity.is_broken_fastboot_serial
_fastboot_warm_reboot_guidance = pad_device_identity.fastboot_warm_reboot_guidance


def _count_broken_fastboot_devices(probe) -> int:
    try:
        res = probe(
            ["fastboot", "devices"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    count = 0
    for line in (res.stdout or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "fastboot" and _is_broken_fastboot_serial(fields[0]):
            count += 1
    return count


def _tool(name, runner, serial, *args, timeout=15, check=True):
    try:
        result = runner([name, "-s", serial, *map(str, args)], capture_output=True,
                        text=True, timeout=timeout, check=check, errors="replace")
    except subprocess.CalledProcessError as exc:
        if name == "fastboot":
            combined = "\n".join(
                s for s in (getattr(exc, "stdout", ""), getattr(exc, "stderr", "")) if s
            ).strip()
            if pad_device_identity.is_fastboot_link_error_text(combined):
                summary = combined.splitlines()[0] if combined else str(exc)
                raise FastbootLinkError(
                    f"Fastboot 通信失败（{summary}）。\n{_fastboot_warm_reboot_guidance(serial)}"
                ) from exc
        raise
    if name == "adb":
        return result.stdout.strip()
    return "\n".join(s for s in (result.stdout, result.stderr) if s).strip()


def _lookup_cached_device_identity(
    serial: str,
    cache_dir: Path | None = None,
) -> tuple[str | None, str | None]:
    """在纯 Fastboot 模式下（一加原厂 ABL product 仅返回 pineapple），从本机同序列号历史备份记录恢复已核实的零售型号与项目号。"""
    if not serial:
        return None, None
    roots: list[Path] = []
    if cache_dir is not None:
        roots.append(Path(cache_dir).expanduser() / "recovery")
    roots.append(ROOT / ".cache/pad-installer/recovery")
    seen_roots: set[Path] = set()
    for rec_root in roots:
        resolved = rec_root.resolve()
        if resolved in seen_roots or not rec_root.is_dir():
            continue
        seen_roots.add(resolved)
        candidates = sorted(
            rec_root.glob("*/transaction.json"),
            key=lambda p: p.stat().st_mtime if p.is_file() else 0,
            reverse=True,
        )
        for tx_file in candidates:
            with suppress(OSError, ValueError, TypeError):
                rec = json.loads(tx_file.read_text(encoding="utf-8"))
                if not isinstance(rec, dict) or rec.get("serial") != serial:
                    continue
                mdl = rec.get("model")
                prj = baseline.normalize_project_id(rec.get("project_id"))
                if mdl in layout.CFG["supported_models"]:
                    return mdl, (prj if prj in layout.CFG["supported_project_ids"] else None)
    return None, None


def _fastboot_info(serial, runner, model=None, *, cache_dir: Path | None = None):
    def variable(name):
        text = _tool("fastboot", runner, serial, "getvar", name)
        value = re.search(rf"(?m)\b{re.escape(name)}:\s*(\S+)", text)
        return value[1] if value else ""

    def optional_variable(name):
        try:
            return variable(name)
        except (FastbootLinkError, subprocess.TimeoutExpired):
            raise
        except Exception:
            return ""

    ram_raw = optional_variable("ram-size")
    ram_gib = host.parse_fastboot_ram_gib(ram_raw)
    fb_model = optional_variable("model")
    fb_prj = None
    for prj_var in ("prjname", "project_name", "project"):
        cand_p = baseline.normalize_project_id(optional_variable(prj_var))
        if cand_p in layout.CFG["supported_project_ids"]:
            fb_prj = cand_p
            break
    product = fb_model if fb_model in layout.CFG["supported_models"] else variable("product")
    if model and product and re.fullmatch(r"OPD[0-9]+", product) and product != model:
        raise ValueError("引导加载程序报告的机型与预检不一致")
    resolved_model = model or (product if product in layout.CFG["supported_models"] else "")
    if not resolved_model and runner is subprocess.run:
        cached_model, cached_prj = _lookup_cached_device_identity(serial, cache_dir=cache_dir)
        if cached_model:
            resolved_model = cached_model
            if not fb_prj and cached_prj:
                fb_prj = cached_prj
    if not resolved_model and fb_prj in ("23927", "23976", "23978"):
        resolved_model = "OPD2404" if fb_prj == "23927" else "OPD2403"
    out = dict(serial=serial, mode="fastboot", model=resolved_model or product,
               current_slot=variable("current-slot").lstrip("_").lower(),
               unlocked=variable("unlocked").lower() in ("yes", "true", "1"),
               ram_gib=ram_gib,
               battery_percent=None, charging=False)
    if fb_prj:
        out["project_id"] = fb_prj
    return out


def _load_validated_public_key_pems(public_keys, *, require_signature: bool = False) -> list[str] | None:
    if require_signature and not public_keys:
        raise prebuilt.ComplianceError(
            "启用 --require-signature 强制验签时必须同时通过 --public-key 提供受信 Ed25519 公钥"
        )
    if not public_keys:
        return None
    pems: list[str] = []
    for item in public_keys:
        raw = prebuilt._load_pem_bytes(item)
        if prebuilt._ed25519_extract_raw_public_key(raw) is None:
            raise prebuilt.ComplianceError(f"无效的 Ed25519 公钥 PEM: {item}")
        pems.append(raw.decode("utf-8"))
    return pems


def _bootstrap_signature_options(args) -> dict:
    keys = getattr(args, "public_keys", None) or None
    required = bool(keys or getattr(args, "require_signature", False))
    return dict(public_keys=_load_validated_public_key_pems(keys, require_signature=required),
                require_signature=required)


def _verify_signed_installer_img(image: Path, *, public_keys, expected_version: str | None = None) -> None:
    if not public_keys:
        raise prebuilt.ComplianceError("启用 --require-signature 强制验签时必须提供受信 Ed25519 公钥")
    img = Path(image)
    if img.is_symlink() or not img.is_file() or img.name != prebuilt.INSTALLER_NAME:
        raise prebuilt.ComplianceError(
            "启用 --require-signature 强制验签时禁止使用未绑定已签名发布清单的独立 --installer-img"
        )
    parent = img.parent
    sums_path = parent / prebuilt.SUMS_NAME
    manifest_path = parent / prebuilt.MANIFEST_NAME
    sig_path = parent / prebuilt.SIGNATURE_NAME
    for req in (sums_path, manifest_path, sig_path):
        if req.is_symlink() or not req.is_file():
            raise prebuilt.ComplianceError(
                "启用 --require-signature 强制验签时禁止使用未绑定已签名发布清单的独立 --installer-img"
            )
    sums = prebuilt._parse_sums(sums_path.read_bytes())
    manifest, assets = prebuilt._checked_manifest(manifest_path, sums)
    prebuilt.verify_manifest_signature(manifest_path.read_bytes(), sig_path.read_bytes(), public_keys)
    if prebuilt.INSTALLER_NAME not in assets:
        raise prebuilt.ComplianceError("已签名发布清单未包含 installer.img 记录")
    if expected_version is not None and manifest["version"] != expected_version:
        raise prebuilt.ComplianceError("签名发布清单版本与指定版本不一致")
    entry = assets[prebuilt.INSTALLER_NAME]
    if img.stat().st_size != entry["size"] or file_sha256(img) != sums[prebuilt.INSTALLER_NAME]:
        raise prebuilt.ComplianceError("本地 --installer-img 与已签名发布清单摘要不符")


def _check_device(info, *, action=None):
    baseline.check_android_version(info)
    if info.get("project_id") and str(info["project_id"]).strip() not in layout.CFG["supported_project_ids"]:
        raise ValueError("设备项目号与板级配置不匹配")
    if not baseline.supported_soc(info.get("soc")):
        raise ValueError("仅支持 SM8650 平板")
    if info["model"] not in layout.CFG["supported_models"]:
        raise ValueError("仅支持 OPD2404 和 OPD2403")
    if info.get("mode") in ("device", "recovery") and info.get("ram_gib") is None:
        raise ValueError("无法读取平板运行内存容量，已中止操作以保护数据")
    if info.get("ram_gib") is not None and info["ram_gib"] < layout.CFG["min_ram_gib"]:
        raise ValueError(f"运行内存不足，至少需要 {layout.CFG['min_ram_gib']} GiB")
    if info.get("current_slot") not in baseline.VALID_SLOTS:
        raise ValueError("未识别到有效的活动槽位（需要 A 槽或 B 槽）")
    # The tablet rechecks the disk layout, backup and OTA state before unlocking.
    reason = info.get("ota_unknown_reason")
    defer = (
        reason == "root_unavailable"
        or (action in ("restore", "upgrade", "reinstall") and reason == "metadata_blank")
    )
    if info.get("ota_snapshot_unknown") and not defer:
        raise ValueError(baseline.OTA_UNKNOWN_MESSAGE)
    if info.get("ota_snapshot_pending"):
        raise ValueError("检测到未合并完成的系统 OTA 动态分区快照，请先正常开机进入 Android 桌面等待合并完成")
    if not info["unlocked"]:
        raise ValueError("请先解锁引导加载程序")
    level = info.get("battery_percent")
    minimum = 15 if info.get("charging") else 30
    if info.get("mode") in ("device", "recovery") and level is None:
        raise ValueError("无法读取平板当前电量，已中止操作以保护数据")
    if level is not None and not minimum <= level <= 100:
        raise ValueError(f"电量过低，请充电至 {minimum}% 以上")
    return info


def _try_recover_idle_ram_installer(explicit_serial: str | None) -> str | None:
    """若平板仍停留在上一轮只读内存安装环境的 USB 串口模式，自动通知平板安全重启回 Android 并等待设备上线。"""
    discover = (usb_transport.discover_windows_com_ports if os.name == "nt"
                else usb_transport.discover_posix_ports)
    try:
        ports = discover(explicit_serial)
    except Exception:
        return None
    if len(ports) != 1:
        return None
    rebooted_serial = None
    reboot_mode = "normal"
    try:
        with usb_transport.open_tablet_transport("serial", port=ports[0], serial=explicit_serial, timeout=8) as ch:
            if ch.command("ping") != "pong":
                return None
            live = json.loads(ch.command("info"))
            live_ser = str(live.get("serial") or "").strip()
            if explicit_serial and live_ser and live_ser != explicit_serial:
                return None
            lock_resp_raw = ch.command("lock-disk")
            lock_status = {}
            with suppress(ValueError, TypeError):
                parsed = json.loads(lock_resp_raw)
                if isinstance(parsed, dict):
                    lock_status = parsed
            fastboot_allowed = bool(
                lock_status.get("fastboot_recovery_allowed")
                or (not lock_status and live.get("fastboot_recovery_allowed"))
            )
            if fastboot_allowed:
                ch.command("reboot fastboot")
                reboot_mode = "fastboot"
            else:
                try:
                    ch.command("reboot normal")
                    reboot_mode = "normal"
                except RuntimeError:
                    if live.get("fastboot_recovery_allowed"):
                        ch.command("reboot fastboot")
                        reboot_mode = "fastboot"
                    else:
                        raise
            rebooted_serial = explicit_serial or live_ser or None
    except Exception:
        return None
    if reboot_mode == "fastboot":
        _log("检测到平板当前处于仅允许 Fastboot 恢复的内存安装状态，已自动通知平板安全重启至 Fastboot...")
        deadline = time.monotonic() + 45.0
        with _ActivityHeartbeat("正在等待平板重启进入 Fastboot 模式"):
            while time.monotonic() < deadline:
                for tool, states in (("fastboot", ("fastboot",)), ("adb", ("device", "recovery"))):
                    try:
                        res = subprocess.run(
                            [tool, "devices"], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=8, check=False,
                        )
                    except OSError:
                        continue
                    for line in (res.stdout or "").splitlines():
                        fields = line.split()
                        if (len(fields) >= 2 and fields[1] in states
                                and ":" not in fields[0]
                                and not _is_broken_fastboot_serial(fields[0])
                                and (not rebooted_serial or fields[0] == rebooted_serial)):
                            _log(f"  -> 平板已上线（{fields[1]}，序列号 {fields[0]}）。")
                            return fields[0]
                time.sleep(1.5)
        return None
    _log("检测到平板当前仍停留在上一轮内存安装环境中，已通过 USB 自动通知平板安全重启回到 Android...")
    _log("正在等待平板开机上线（约需 25~45 秒；开机进入桌面后请解锁屏幕）...")
    deadline = time.monotonic() + 75.0
    with _ActivityHeartbeat("正在等待平板重启进入 Android 系统"):
        while time.monotonic() < deadline:
            try:
                res = subprocess.run(
                    ["adb", "devices"], stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=8, check=False,
                )
                for line in (res.stdout or "").splitlines():
                    fields = line.split()
                    if (len(fields) >= 2 and fields[1] in ("device", "recovery")
                            and ":" not in fields[0]
                            and (not rebooted_serial or fields[0] == rebooted_serial)):
                        _log(f"  -> 平板已重新回到 Android 系统（序列号 {fields[0]}）。")
                        return fields[0]
            except OSError:
                break
            time.sleep(1.5)
    return None


def preflight_bootstrap(args, *, adb=None, fastboot=None):
    if adb is None:
        adb = subprocess.run
    if fastboot is None:
        fastboot = subprocess.run
    allow_recover = not bool(getattr(args, "dry_run", False))
    serial = pad_device_identity.resolve_serial(explicit=args.serial, autodetect=False)
    if not serial:
        found = set()
        saw_broken_fastboot = False
        for tool, runner in (("adb", adb), ("fastboot", fastboot)):
            try:
                result = runner([tool, "devices"], capture_output=True, text=True, check=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                continue
            for line in result.stdout.splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[1] in ("device", "recovery", "fastboot") and ":" not in fields[0]:
                    if tool == "fastboot" and _is_broken_fastboot_serial(fields[0]):
                        saw_broken_fastboot = True
                        continue
                    found.add(fields[0])
        if not found and saw_broken_fastboot:
            raise FastbootLinkError(_fastboot_warm_reboot_guidance(""))
        if not found and allow_recover and adb is subprocess.run and fastboot is subprocess.run:
            recovered = _try_recover_idle_ram_installer(None)
            if recovered:
                found.add(recovered)
        if len(found) != 1:
            raise ValueError("请连接一台平板或用 --serial 指定设备")
        serial = pad_device_identity.resolve_serial(explicit=found.pop(), autodetect=False)
    elif allow_recover and adb is subprocess.run and fastboot is subprocess.run:
        has_online = False
        for tool in ("adb", "fastboot"):
            with suppress(OSError, subprocess.SubprocessError):
                res = subprocess.run([tool, "devices"], capture_output=True, text=True, check=True, timeout=8)
                if any(len(line.split()) >= 2 and line.split()[0] == serial
                       and line.split()[1] in ("device", "recovery", "fastboot")
                       for line in res.stdout.splitlines()):
                    has_online = True
                    break
        if not has_online:
            with host_device_lock(serial):
                _try_recover_idle_ram_installer(serial)

    def query(*command):
        return _tool("adb", adb, serial, *command)

    try:
        mode = query("get-state")
    except (OSError, subprocess.SubprocessError):
        # 直接处于 Fastboot 模式时先快检是否命中异常占位序列号，避免后续多次 getvar 长时间超时
        with suppress(OSError, subprocess.SubprocessError):
            fb_list = fastboot(["fastboot", "devices"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, check=False, timeout=8)
            has_target = False
            has_broken = False
            for line in (fb_list.stdout or "").splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[1] == "fastboot":
                    if fields[0] == serial:
                        has_target = True
                    elif _is_broken_fastboot_serial(fields[0]):
                        has_broken = True
            if not has_target and has_broken:
                raise FastbootLinkError(_fastboot_warm_reboot_guidance(serial))
        return _check_device(_fastboot_info(serial, fastboot, cache_dir=getattr(args, "cache_dir", None)))
    if mode not in ("device", "recovery"):
        raise ValueError("请允许 USB 调试或进入引导加载程序")
    props = dict(re.findall(r"(?m)^\[([^]]+)\]: \[([^\r\n]*)\]", query("shell", "getprop")))
    unlocked = baseline.flash_unlocked(props.items())
    try:
        battery = query("shell", "dumpsys", "battery")
    except subprocess.SubprocessError:
        battery = ""
    level = re.search(r"\blevel:\s*(\d+)", battery)
    charging = bool(re.search(r"\bstatus:\s*(?:2|5)\b", battery))
    percent = int(level[1]) if level else None
    if percent is None:
        try:
            raw = query("shell", "cat", "/sys/class/power_supply/battery/capacity")
            percent = int(raw) if raw.isdecimal() else None
            charging = query("shell", "cat", "/sys/class/power_supply/battery/status") in ("Charging", "Full")
        except subprocess.SubprocessError:
            pass

    def shell(command):
        return query("shell", command)

    nominal_ram = host._integer(props.get("ro.boot.ram_size", ""))
    ram_gib = nominal_ram if nominal_ram in (8, 12, 16, 24) else None
    with suppress(OSError, ValueError, subprocess.SubprocessError, TypeError):
        mem_match = re.search(r"MemTotal:\s+(\d+)", shell("cat /proc/meminfo"))
        if mem_match and int(mem_match[1]) > 0:
            measured = baseline.ram_class(int(mem_match[1]) << 10)
            if measured > 0:
                ram_gib = measured
    slot_suffix = props.get("ro.boot.slot_suffix", "").strip().lower().removeprefix("_")
    slot_plain = props.get("ro.boot.slot", "").strip().lower().removeprefix("_")
    current_slot = "" if (slot_suffix and slot_plain and slot_suffix != slot_plain) else (slot_suffix or slot_plain)
    ota_pending, ota_unknown, ota_reason = host.inspect_android_ota_detailed(
        props, shell, host.detect_android_su(shell))
    hardware = baseline.android_hardware(props)
    version = baseline.android_version_fields(props, required=mode == "device" and args.action != "restore")
    return _check_device(dict(serial=serial, mode=mode, unlocked=unlocked, **version,
                              ram_gib=ram_gib,
                              ota_snapshot_pending=ota_pending,
                              ota_snapshot_unknown=ota_unknown, ota_unknown_reason=ota_reason,
                              **hardware, project_explicit=bool(hardware["project_id"]),
                              current_slot=current_slot,
                              display_id=(props.get("ro.build.display.id") or "").strip() or None,
                              battery_percent=percent, charging=charging), action=args.action)


def plan_bootstrap(args, info):
    _check_device(info, action=args.action)
    wizard = args.mode == "tablet-wizard"
    if wizard and (getattr(args, "require_signature", False) or getattr(args, "public_keys", None)):
        raise ValueError(
            "平板触控向导模式（tablet-wizard）无法继承主机公钥配置，请改用 host-usb 或 tablet-wifi 模式执行签名校验"
        )
    signature = _bootstrap_signature_options(args)
    if args.action not in tablet_setup.ACTIONS:
        raise ValueError("未知操作")
    if args.action in ("install", "reinstall") and not wizard:
        seed_check = dict(
            user=args.account_user,
            password=args.account_password,
            auto_login=not args.no_auto_login,
        )
        pending_psk = args.mode == "tablet-wifi" and args.wifi_psk is None and not args.yes
        if args.wifi_ssid and not pending_psk:
            seed_check.update(
                wifi_ssid=args.wifi_ssid,
                wifi_psk=args.wifi_psk or "",
                wifi_security=getattr(args, "wifi_security", None) or "",
            )
        macos_seed.normalize_settings(seed_check)
    if args.action == "restore" and args.keep_android_data:
        raise ValueError("恢复原厂布局需要清空数据")
    if args.action in ("upgrade", "reinstall") and args.erase_userdata:
        raise ValueError("升级或仅重装 macOS 不允许清空 Android 数据")
    if getattr(args, "allow_mismatched_baseline", False) and args.action != "restore":
        raise ValueError("--allow-mismatched-baseline 仅支持 restore 恢复单系统操作")
    if ((getattr(args, "strict_init_boot", False) or getattr(args, "allow_modified_init_boot", False))
            and args.action != "restore"):
        raise ValueError("--strict-init-boot / --allow-modified-init-boot 仅支持 restore 恢复单系统操作")
    pure_macos = bool(getattr(args, "pure_macos", False))
    if pure_macos:
        if args.action != "install":
            raise ValueError("--pure-macos 仅适用于首次安装（--action install）")
        if args.keep_android_data:
            raise ValueError("--pure-macos 需要清空原厂 Android 数据，不能与 --keep-android-data 同时使用")
        if args.android_gib is not None or args.data_gib is not None:
            raise ValueError("--pure-macos 不能与 --android-gib 或 --data-gib 同时指定")
    erase = args.action == "restore" or args.erase_userdata or pure_macos
    if args.android_gib is not None and (args.action != "install" or
                                         args.android_gib < layout.CFG["min_android_gib"]):
        raise ValueError("首次安装的 Android 数据分区至少需要 24 GiB")
    if args.data_gib is not None and (args.action != "install" or args.data_gib < layout.CFG["min_data_gib"]):
        raise ValueError("首次安装的 Data 分区至少需要 32 GiB")
    wifi = args.mode == "tablet-wifi" and args.action != "restore"
    for url in (args.proxy, args.tablet_proxy, args.release_base):
        if url and (urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname):
            raise ValueError("请使用 HTTP 或 HTTPS 地址")
    if not wizard and args.action != "restore" and not args.ipsw.startswith(("https://", "http://")):
        if wifi:
            raise ValueError("平板下载需要可访问的 IPSW 网址")
        if not Path(args.ipsw).expanduser().is_file():
            raise ValueError("找不到本地 IPSW 文件")
    version = prebuilt._version(args.version)
    cache = args.cache_dir / ("v" + version)
    release = cache / "release"
    image = args.installer_img or release / prebuilt.INSTALLER_NAME
    if args.installer_img:
        if signature["require_signature"]:
            _verify_signed_installer_img(image, public_keys=signature["public_keys"], expected_version=version)
        inspect_installer_img(image, action=args.action)
    steps = ["校验本地安装镜像" if args.installer_img else "下载或校验缓存中的安装镜像"]
    plan = dict(info=info, cache=cache, release=release, image=image, version=version, wifi=wifi,
                steps=steps, keep_android_data=not erase, erase_userdata=erase,
                pure_macos=pure_macos, android_gib=args.android_gib, data_gib=args.data_gib)
    if not wizard and not wifi and args.action != "restore":
        steps.append("在电脑缓存并校验发布包和所需的 IPSW 组件")
    if info["mode"] == "device" and args.action == "install" and not erase:
        steps.append("检测 Android 加密与发布依赖，按需在当前系统在线预缩容。缩容会改写数据卷，请先备份")
    if info["mode"] != "fastboot":
        steps.append("重启到引导加载程序，复查解锁状态和活动槽位")
    if wizard:
        steps.append("通过 fastboot 临时启动平板触控安装向导，在平板屏幕上完成容量分配、网络配置与确认")
        return plan
    steps.extend(["通过 fastboot 临时启动安装镜像", "连接平板安装器并核对序列号"])
    if wifi:
        steps.append("交接 Wi-Fi 配置，平板独立执行后续步骤")
    steps.append("检查电量、磁盘和分区表，核对原厂备份")
    if args.action == "install" and not erase:
        steps.append("核实 Android 数据卷、剩余空间和加密卷预缩容凭证")
    if args.action == "restore":
        steps.append("恢复原厂引导和分区表，清空 Android 与 macOS 数据")
    else:
        steps.append("平板下载并校验发布包" if wifi else "通过 USB 传输并校验发布包")
        if args.action == "install":
            if pure_macos:
                steps.append("启用纯 macOS 单系统空间最大化布局（清空 Android 数据并保留最小 4 GiB 占位），使用 unixnu-data 暂存安装文件")
            elif erase:
                steps.append("清空 Android 数据，使用 unixnu-data 暂存安装文件")
            else:
                steps.append("保留 Android 数据，复核预缩容结果或离线缩小 F2FS 后使用 unixnu-data 暂存安装文件")
            steps.append("根镜像传输、解密或校验中断时暂存区可能已写入，需保留外部备份")
            steps.append("平板下载并校验根镜像" if wifi else "通过 USB 分块写入并校验根镜像")
            steps.append("组装根镜像和 Data 卷，提交分区表及双系统引导")
        elif args.action == "reinstall":
            steps.append("保留 Android 数据，清除并重装 macOS 系统与数据卷（现有 macOS 个人数据将被覆盖）")
            steps.append("平板下载并校验根镜像" if wifi else "通过 USB 分块写入并校验根镜像")
            steps.append("重建 macOS 根镜像、Data 卷、ESP 与双系统引导")
        else:
            steps.append("保留上一版 EFI，更新引导并保留数据卷")
    steps.append("校验写入结果并锁定磁盘")
    return plan


def _cache_inputs(args, plan):
    release = plan["release"]
    cache_release = args.mode == "host-usb" and args.action != "restore"
    signature = plan.get("signature_options") or _bootstrap_signature_options(args)
    uploads = []
    if cache_release or not args.installer_img:
        _log(f"[1/6] 正在获取并校验板级预编译发布包 (v{plan['version']})...")
        active_bars: dict[str, _CliProgressBar] = {}
        downloaded_names: set[str] = set()

        def _on_release_progress(name: str, done: int, size: int | None) -> None:
            downloaded_names.add(name)
            bar = active_bars.get(name)
            if bar is None:
                for prev in active_bars.values():
                    prev.finish()
                active_bars.clear()
                bar = _CliProgressBar(f"下载 {name}", size)
                active_bars[name] = bar
            bar.update(done, size)

        try:
            manifest = prebuilt.download_release(
                release, version=plan["version"], release_base=args.release_base,
                assets=None if cache_release else [prebuilt.INSTALLER_NAME], proxy=args.proxy,
                progress_cb=_on_release_progress, **signature)
        finally:
            for prev in active_bars.values():
                prev.clear_inline()
            active_bars.clear()
        if not downloaded_names:
            _log("  -> 发布包已命中本地缓存并通过 SHA-256 校验。")
        if (args.action != "restore"
                and isinstance(manifest, dict) and isinstance(manifest.get("archives"), dict)
                and not {"boot", "kernel", "userland"} <= manifest["archives"].keys()):
            raise ValueError("发布包缺少启动、内核或用户组件")
        if cache_release:
            _log("  -> 正在审计发布包签名清单与内核组件完整性...")
            prebuilt.verify_release_dir(release, audit=True, **signature)
            names = [prebuilt.SUMS_NAME, prebuilt.MANIFEST_NAME]
            if signature["require_signature"] or (release / prebuilt.SIGNATURE_NAME).is_file():
                names.append(prebuilt.SIGNATURE_NAME)
            names += [item["filename"] for item in manifest["archives"].values()]
            if "installer" in manifest:
                names.append(prebuilt.INSTALLER_NAME)
            uploads.extend((release / name, "release/" + name) for name in names)
    else:
        _log(f"[1/6] 正在校验指定的本地安装镜像 ({plan['image']})...")
    image = plan["image"]
    inspect_installer_img(image, action=args.action)
    embedded = extract_ramdisk_file(image, "opt/caihong/VERSION").decode("ascii").strip()
    if embedded != plan["version"]:
        raise ValueError(f"安装镜像内置版本 {embedded!r} 与所选版本 {plan['version']!r} 不一致")
    digest = _file_sha256_with_progress(image, f"校验 {image.name}")
    if args.installer_img:
        if signature["require_signature"]:
            _verify_signed_installer_img(image, public_keys=signature["public_keys"], expected_version=plan["version"])
        sidecar = image.with_name(image.name + ".sha256")
        sums = image.parent / prebuilt.SUMS_NAME
        if sidecar.is_file():
            if not sidecar.read_text().lower().startswith(digest):
                raise ValueError("本地安装镜像 SHA-256 不符")
        elif sums.is_file() and image.name == prebuilt.INSTALLER_NAME:
            if prebuilt._parse_sums(sums.read_bytes()).get(image.name) != digest:
                raise ValueError("本地安装镜像 SHA-256 不符")
    _log(f"  -> 安装镜像核验通过 (v{embedded})。")
    if cache_release:
        apple_dir = plan["cache"] / "apple"
        _log("[2/6] 正在准备 Apple 官方 macOS 系统镜像组件（按需拉取并支持断点缓存复用）...")
        reused = _reuse_cached_apple_components(args.cache_dir, apple_dir)
        if reused > 0:
            _log(f"  -> 已发现并关联本地历史缓存中的 {reused} 个 Apple 系统组件，将逐一校验复用。")
        _log("  -> 正在连接 Apple 官方服务器读取 IPSW 组件目录清单...")
        apple_bar: dict[str, _CliProgressBar | None] = {"bar": None}

        def _on_apple_event(event: str, idx: int, total_cnt: int, comp: str,
                            fname: str, done_or_size: int, total_or_raw: int, *, cached: bool = False) -> None:
            current_bar = apple_bar["bar"]
            if event == "start":
                if current_bar is not None:
                    current_bar.clear_inline()
                    apple_bar["bar"] = None
            elif event == "progress":
                if current_bar is None:
                    current_bar = _CliProgressBar(f"[{idx}/{total_cnt}] 下载 {comp}", total_or_raw)
                    apple_bar["bar"] = current_bar
                current_bar.update(done_or_size, total_or_raw)
            elif event == "done":
                size_note = (
                    f"传输 {_fmt_bytes(done_or_size)} -> 镜像 {_fmt_bytes(total_or_raw)}"
                    if 0 < done_or_size != total_or_raw else _fmt_bytes(total_or_raw)
                )
                if current_bar is not None:
                    current_bar.finish()
                    apple_bar["bar"] = None
                    _log(f"  -> [{idx}/{total_cnt}] {comp} 下载并校验完成 ({size_note})。")
                elif cached:
                    _log(f"  -> [{idx}/{total_cnt}] {comp} 已命中本地缓存并通过校验 ({_fmt_bytes(total_or_raw)})。")
                else:
                    _log(f"  -> [{idx}/{total_cnt}] {comp} 提取并校验完成 ({_fmt_bytes(total_or_raw)})。")
            elif event == "key":
                _log(f"  -> [{idx}/{total_cnt}] 正在获取并核验 {comp} 的 Apple 官方 AEA 解密密钥...")

        apple_kwargs = {"host": True}
        try:
            sig_params = inspect.signature(tablet_setup.fetch_apple).parameters
            if "event_cb" in sig_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            ):
                apple_kwargs["event_cb"] = _on_apple_event
        except (TypeError, ValueError):
            pass
        try:
            apple = tablet_setup.fetch_apple(args.ipsw, apple_dir, args.action, args.proxy, **apple_kwargs)
        finally:
            if apple_bar["bar"] is not None:
                apple_bar["bar"].clear_inline()
                apple_bar["bar"] = None
        # 确保全部引导组件与 AEA 解密密钥排在根镜像窗口之前上传，使平板在首次改盘前完成全套预检
        small_apple = []
        window_apple = []
        for name, path in apple.items():
            entry = (path, "apple/" + name)
            if name.endswith((".aea", ".raw.dmg")):
                window_apple.append(entry)
            else:
                small_apple.append(entry)
        uploads.extend(small_apple)
        uploads.extend(window_apple)
    else:
        _log("[2/6] 当前模式无需在电脑端预下载 Apple 根镜像组件。")
    if uploads:
        large_count = sum(1 for p, _ in uploads if p.stat().st_size >= (32 << 20))
        if large_count > 0:
            _log("  -> 正在生成待传输大镜像的本地 SHA-256 校验清单...")
    return digest, [(path, target, _file_sha256_with_progress(path, f"校验 {target}")) for path, target in uploads]


def _format_gpt_breakdown(planned_gpt) -> dict[str, int]:
    """从规划后的 GPT 提取 Android 数据区、macOS 固定系统区与 macOS Data 数据区的精确字节容量。"""
    android_bytes = planned_gpt.userdata.size_bytes
    boot_bytes = planned_gpt.by_name("unixnu-boot").size_bytes
    nvram_bytes = planned_gpt.by_name("macos_nvram").size_bytes
    root_bytes = planned_gpt.by_name("unixnu-root").size_bytes
    macos_sys_bytes = boot_bytes + nvram_bytes + root_bytes
    macos_data_bytes = planned_gpt.by_name("unixnu-data").size_bytes
    return {
        "android_bytes": android_bytes,
        "boot_bytes": boot_bytes,
        "nvram_bytes": nvram_bytes,
        "root_bytes": root_bytes,
        "macos_sys_bytes": macos_sys_bytes,
        "macos_data_bytes": macos_data_bytes,
        "macos_total_bytes": macos_sys_bytes + macos_data_bytes,
    }


def _probe_online_layout_budget(info: dict, *, keep_android_data: bool, adb=subprocess.run) -> dict | None:
    """在交互规划与确认预览前，以只读方式探测本机原厂分区表、Android 已用空间与合法自定义容量上下界。"""
    if info.get("mode") not in ("device", "recovery") or adb is not subprocess.run and not callable(adb):
        return None
    serial = info.get("serial")
    if not serial:
        return None

    def shell(command, **kwargs):
        return _tool("adb", adb, serial, "shell", command, **kwargs)

    block = f2fs_shrink.F2FS_BLOCK_SIZE
    head_blocks = f2fs_shrink.RAW_SUPER_HEAD_BYTES // block
    align = f2fs_shrink.ALIGN_8M
    gib = layout.GIB
    marker = b"__PAD_BIN_OK__"

    su = None
    with suppress(Exception):
        su = host.detect_android_su(shell)

    def root(command, **kwargs):
        return shell(host.root_command(su, command), **kwargs)

    def read_blocks(node: str, count: int, skip: int = 0) -> bytes:
        expected = count * block
        read_timeout = max(20, expected // (1 << 20) * 2 + 20)
        cmd = f"dd if={node} bs={block} skip={skip} count={count} 2>/dev/null && printf '__PAD_BIN_OK__'"
        wrapped = f"({host.root_command(su, cmd)}) 2>/dev/null"
        res = adb(["adb", "-s", serial, "exec-out", wrapped],
                  stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=read_timeout)
        raw_out = res.stdout
        if not isinstance(raw_out, (bytes, bytearray)) or not raw_out.endswith(marker):
            raise ValueError("读取分区头不完整")
        payload = bytes(raw_out[:-len(marker)])
        if len(payload) != expected:
            raise ValueError("读取分区头长度不符")
        return payload

    table = None
    if su is not None:
        with suppress(Exception):
            total_bytes = int(root(f"blockdev --getsize64 {host.DISK}").strip())
            if total_bytes > 0 and total_bytes % block == 0:
                total_sectors = total_bytes // block
                first, last = layout.region_sizes(read_blocks(host.DISK, 1, 1))
                cand = layout.parse_gpt(
                    read_blocks(host.DISK, first),
                    read_blocks(host.DISK, last, total_sectors - last),
                    total_sectors,
                )
                if layout.detect_layout(cand) == "stock":
                    table = cand
                else:
                    return None
    if table is None and not keep_android_data:
        with suppress(Exception):
            sectors_512_raw = shell("cat /sys/class/block/sda/size 2>/dev/null || true").strip()
            if sectors_512_raw.isdecimal() and int(sectors_512_raw) > 0:
                total_sectors = (int(sectors_512_raw) * 512) // block
                if total_sectors >= layout.MIN_SECTORS:
                    table = layout.parse_gpt(*layout.build_synthetic_gpt(total_sectors), total_sectors)
    if table is None:
        return None

    used_bytes = None
    minimum_bytes = layout.CFG["min_android_gib"] * gib
    sb = None
    hard_min = None

    if keep_android_data:
        if su is None:
            return None
        try:
            raw_node = root("readlink -f /dev/block/by-name/userdata").strip()
            if not re.fullmatch(r"/dev/block/sd[a-z][1-9][0-9]*", raw_node):
                return None
            head = read_blocks(raw_node, head_blocks)
            plain = any(
                struct.unpack_from("<I", head, pos)[0] == f2fs_shrink.F2FS_MAGIC
                for pos in (f2fs_shrink.F2FS_SUPER_OFFSET, f2fs_shrink.F2FS_SUPER_BACKUP_OFFSET)
            )
            target_node = raw_node
            reserved_cnt = 32768
            if not plain:
                holders = root(f"ls -1 /sys/class/block/{Path(raw_node).name}/holders").split()
                if len(holders) != 1 or not re.fullmatch(r"dm-[0-9]+", holders[0]):
                    return None
                dm = holders[0]
                target_node = "/dev/block/" + dm
                res_txt = root(f"cat /sys/fs/f2fs/{dm}/current_reserved_blocks 2>/dev/null || true").strip()
                reserved_cnt = int(res_txt or "0") + 32768
            prefix = read_blocks(target_node, (64 << 10) // block)
            sb = _online_superblocks(prefix)

            def read_cp(index: int) -> bytes:
                off = index * block
                if off + block <= len(prefix):
                    return prefix[off:off + block]
                return read_blocks(target_node, 1, index)

            counts = f2fs_shrink.checkpoint_counts(sb, read_cp)
            if counts is None:
                return None
            user_blks, valid_blks = counts
            used_bytes = valid_blks * block
            minimum_bytes = f2fs_shrink.compute_online_min_android_bytes(
                sb, used_bytes, user_block_count=user_blks, reserved_blocks=reserved_cnt
            )
            hard_min = max(
                f2fs_shrink.MIN_ANDROID_BYTES,
                (sb["block_count"] - user_blks + valid_blks + reserved_cnt) * block
                + f2fs_shrink.MIN_HEADROOM_BYTES // 2,
            )
        except Exception:
            return None

    def _plan_fits_minimum(planned_gpt) -> bool:
        limit = planned_gpt.userdata.size_bytes // align * align
        if limit < minimum_bytes:
            return False
        if sb is not None and hard_min is not None:
            try:
                f2fs_shrink.compute_online_resize_blocks(sb, limit, min_bytes=hard_min)
            except f2fs_shrink.F2fsShrinkError:
                return False
        return True

    upper_scan = int(table.userdata.size_bytes // gib) + 2
    valid_android_gibs: list[int] = []
    for g in range(layout.CFG["min_android_gib"], upper_scan):
        try:
            planned = tablet_setup.plan_install_layout(table, android_gib=g)
        except ValueError:
            break
        if _plan_fits_minimum(planned):
            valid_android_gibs.append(g)

    if not valid_android_gibs:
        if keep_android_data and used_bytes is not None:
            raise ValueError(
                f"当前 Android 已用数据 {_fmt_bytes(used_bytes)} 过多，保留全部数据与安全余量后剩余空间不足以安装 macOS"
                f"（macOS 系统与最小数据卷至少需要约 {layout.CFG['boot_gib'] + layout.CFG['root_gib'] + layout.CFG['min_data_gib'] + 1} GiB），"
                "请先在 Android 中清理部分文件，或改选清空数据模式。"
            )
        return None

    min_android_gib = valid_android_gibs[0]
    max_android_gib = valid_android_gibs[-1]

    valid_data_gibs: list[int] = []
    for g in range(layout.CFG["min_data_gib"], upper_scan):
        try:
            planned = tablet_setup.plan_install_layout(table, data_gib=g)
        except ValueError:
            break
        if _plan_fits_minimum(planned):
            valid_data_gibs.append(g)

    min_data_gib = valid_data_gibs[0] if valid_data_gibs else layout.CFG["min_data_gib"]
    max_data_gib = valid_data_gibs[-1] if valid_data_gibs else layout.CFG["min_data_gib"]

    default_floor = layout.default_android_gib(table.total_sectors * layout.SECTOR)
    if keep_android_data:
        auto_android_gib = max((minimum_bytes + gib - 1) // gib, min_android_gib, default_floor)
    else:
        auto_android_gib = max(min_android_gib, default_floor)
    auto_android_gib = min(auto_android_gib, max_android_gib)
    auto_gpt = tablet_setup.plan_install_layout(table, android_gib=auto_android_gib)

    return {
        "table": table,
        "stock_userdata_bytes": table.userdata.size_bytes,
        "used_bytes": used_bytes,
        "minimum_bytes": minimum_bytes,
        "min_android_gib": min_android_gib,
        "max_android_gib": max_android_gib,
        "min_data_gib": min_data_gib,
        "max_data_gib": max_data_gib,
        "auto_android_gib": auto_android_gib,
        "auto_gpt": auto_gpt,
    }


def _prompt_partition_allocation(args, plan: dict, budget: dict | None, *, prompt_fn=input) -> bool:
    """在命令行交互安装时展示自动规划的具体容量分配，并允许用户按 Android 或 macOS Data 容量自由输入。返回 False 表示用户取消。"""
    print("")
    if budget is not None:
        auto_bd = _format_gpt_breakdown(budget["auto_gpt"])
        used_note = (
            f"，Android 当前已用 {_fmt_bytes(budget['used_bytes'])}"
            if budget["used_bytes"] is not None else ""
        )
        print(f"双系统分区容量规划（本机可分配用户空间 {_fmt_bytes(budget['stock_userdata_bytes'])}{used_note}）：")
        print(
            f"  1. 自动规划（默认推荐）：Android 数据区 {_fmt_bytes(auto_bd['android_bytes'])} | "
            f"macOS 总计 {_fmt_bytes(auto_bd['macos_total_bytes'])}（系统固定 {_fmt_bytes(auto_bd['macos_sys_bytes'])} + "
            f"Data 数据区 {_fmt_bytes(auto_bd['macos_data_bytes'])}）"
        )
        print(
            f"  2. 自定义输入 Android 数据分区容量"
            f"（可设整数范围：{budget['min_android_gib']} ~ {budget['max_android_gib']} GiB）"
        )
        print(
            f"  3. 自定义输入 macOS Data 数据分区容量"
            f"（可设整数范围：{budget['min_data_gib']} ~ {budget['max_data_gib']} GiB）"
        )
    else:
        print("双系统分区容量规划：")
        print(
            "  1. 自动规划（默认推荐）：512 GB 及以上机型默认 Android 128 GiB / 256 GB 机型默认 64 GiB / 128 GB 机型默认 32 GiB"
            "（保留数据模式下按已用空间自动上浮，另划 18.01 GiB macOS 系统固定分区，其余全部分配给 macOS Data 数据区）"
        )
        print(f"  2. 自定义输入 Android 数据分区容量（整数 GiB，最小 {layout.CFG['min_android_gib']} GiB）")
        print(f"  3. 自定义输入 macOS Data 数据分区容量（整数 GiB，最小 {layout.CFG['min_data_gib']} GiB）")

    while True:
        choice = prompt_fn("请选择分区容量方案 [1]: ").strip().lower()
        if choice in ("", "1"):
            print("")
            return True
        if choice in ("q", "quit", "0"):
            return False
        if choice in ("2", "3"):
            break
        print("请输入 1、2 或 3（输入 q 取消）。")

    if choice == "2":
        low = budget["min_android_gib"] if budget else layout.CFG["min_android_gib"]
        high = budget["max_android_gib"] if budget else None
        default_val = budget["auto_android_gib"] if budget else 128
        range_tip = f"{low} ~ {high}" if high is not None else f">= {low}"
        print("提示：ColorOS 存储设置会按十进制容量档位进位显示（如设为 128 GiB 约 137.4 GB 会显示 256 GB 档位；若希望显示 128 GB 可设为 110 ~ 118 GiB）。")
        while True:
            raw = prompt_fn(f"请输入分配给 Android 数据分区的容量（整数 GiB，范围 {range_tip}）[{default_val}]: ").strip().lower()
            if raw in ("q", "quit"):
                return False
            val_str = str(default_val) if raw == "" else raw
            if not val_str.isdecimal():
                print("请输入正整数（单位 GiB，输入 q 取消）。")
                continue
            val = int(val_str)
            if val < low:
                if budget and budget["used_bytes"] is not None and low > layout.CFG["min_android_gib"]:
                    print(
                        f"输入过小：保留当前 {_fmt_bytes(budget['used_bytes'])} Android 数据与文件系统安全余量"
                        f"至少需要 {low} GiB，请重新输入（输入 q 取消）。"
                    )
                else:
                    print(f"输入过小：Android 数据分区至少需要 {low} GiB，请重新输入（输入 q 取消）。")
                continue
            if high is not None and val > high:
                print(
                    f"输入过大：需为 macOS 保留 18.01 GiB 系统固定分区与至少 {layout.CFG['min_data_gib']} GiB 数据分区，"
                    f"Android 最大可设 {high} GiB，请重新输入（输入 q 取消）。"
                )
                continue
            args.android_gib = val
            plan["android_gib"] = val
            args.data_gib = None
            plan["data_gib"] = None
            print("")
            return True

    low = budget["min_data_gib"] if budget else layout.CFG["min_data_gib"]
    high = budget["max_data_gib"] if budget else None
    default_val = (
        min(high, max(low, int(_format_gpt_breakdown(budget["auto_gpt"])["macos_data_bytes"] // layout.GIB)))
        if (budget and high is not None) else 128
    )
    range_tip = f"{low} ~ {high}" if high is not None else f">= {low}"
    while True:
        raw = prompt_fn(f"请输入分配给 macOS Data 数据分区的容量（整数 GiB，范围 {range_tip}）[{default_val}]: ").strip().lower()
        if raw in ("q", "quit"):
            return False
        val_str = str(default_val) if raw == "" else raw
        if not val_str.isdecimal():
            print("请输入正整数（单位 GiB，输入 q 取消）。")
            continue
        val = int(val_str)
        if val < low:
            print(f"输入过小：macOS Data 数据分区至少需要 {low} GiB，请重新输入（输入 q 取消）。")
            continue
        if high is not None and val > high:
            if budget and budget["used_bytes"] is not None:
                print(
                    f"输入过大：保留当前 {_fmt_bytes(budget['used_bytes'])} Android 数据至少需要 {budget['min_android_gib']} GiB，"
                    f"macOS Data 最大可设 {high} GiB，请重新输入（输入 q 取消）。"
                )
            else:
                print(
                    f"输入过大：需为 Android 数据分区至少保留 {layout.CFG['min_android_gib']} GiB，"
                    f"macOS Data 最大可设 {high} GiB，请重新输入（输入 q 取消）。"
                )
            continue
        args.data_gib = val
        plan["data_gib"] = val
        args.android_gib = None
        plan["android_gib"] = None
        print("")
        return True


def _print_install_partition_summary(args, plan: dict, budget: dict | None) -> None:
    """在执行确认摘要页清晰展示本次自动规划或自定义容量对应的各分区实际分配明细。"""
    if args.mode == "tablet-wizard" and plan["android_gib"] is None and plan["data_gib"] is None:
        if plan["keep_android_data"]:
            print("保留加密数据时将在重启前在线收缩 Android /data 文件系统至安全下界（最终分区容量在平板屏幕上确认；未提交新分区表前取消不会改动原厂分区表与引导）")
        else:
            print("分区容量在平板上选择")
        return

    planned_gpt = None
    if budget is not None:
        if plan.get("pure_macos"):
            planned_gpt = tablet_setup.plan_install_layout(budget["table"], pure_macos=True)
        elif plan["android_gib"] is not None or plan["data_gib"] is not None:
            planned_gpt = tablet_setup.plan_install_layout(
                budget["table"], data_gib=plan["data_gib"], android_gib=plan["android_gib"]
            )
            # 对显式传入的命令行参数同样提前核验是否满足当前 Android 已用数据下限
            limit = planned_gpt.userdata.size_bytes // f2fs_shrink.ALIGN_8M * f2fs_shrink.ALIGN_8M
            if limit < budget["minimum_bytes"]:
                raise ValueError(
                    f"指定的分区大小不足以保留当前 Android 数据（至少需为 Android 保留 {budget['min_android_gib']} GiB，"
                    f"或 macOS Data 不超过 {budget['max_data_gib']} GiB）"
                )
        else:
            planned_gpt = budget["auto_gpt"]

    used_suffix = (
        f"，Android 当前已用 {_fmt_bytes(budget['used_bytes'])}"
        if (budget is not None and budget["used_bytes"] is not None) else ""
    )
    data_policy_note = "保留原有 Android 数据" if plan["keep_android_data"] else "清空原有 Android 数据"

    if planned_gpt is not None:
        bd = _format_gpt_breakdown(planned_gpt)
        if plan.get("pure_macos"):
            title = f"纯 macOS 单系统空间最大化布局（保留最小 {layout.MIN_PURE_MACOS_ANDROID_GIB} GiB Android 占位，{data_policy_note}）"
        elif plan["android_gib"] is not None:
            title = f"自定义容量（指定 Android 数据区 {plan['android_gib']} GiB，{data_policy_note}{used_suffix}）"
        elif plan["data_gib"] is not None:
            title = f"自定义容量（指定 macOS Data 数据区 {plan['data_gib']} GiB，{data_policy_note}{used_suffix}）"
        else:
            title = f"自动规划（{data_policy_note}{used_suffix}）"
        print(f"分区方案  {title}")
        print(f"  - Android 数据分区 (userdata)      {_fmt_bytes(bd['android_bytes'])}")
        print(
            f"  - macOS 引导与系统分区 (固定)      {_fmt_bytes(bd['macos_sys_bytes'])}"
            f"（{_fmt_bytes(bd['boot_bytes'])} 引导 + {_fmt_bytes(bd['nvram_bytes'])} 守卫 + {_fmt_bytes(bd['root_bytes'])} 系统根）"
        )
        print(f"  - macOS 用户数据分区 (unixnu-data) {_fmt_bytes(bd['macos_data_bytes'])}")
        return

    if plan.get("pure_macos"):
        print(
            f"分区方案  纯 macOS 单系统空间最大化布局（清空原有 Android 数据，仅保留最小 {layout.MIN_PURE_MACOS_ANDROID_GIB} GiB 占位，其余空间全部分配给 macOS）"
        )
        return

    if plan["android_gib"] is not None:
        print(
            f"Android 容量  至少 {plan['android_gib']} GiB"
            "（另划 18.01 GiB macOS 引导与系统根分区，其余空间全部分配给 macOS Data 数据区）"
        )
    elif plan["data_gib"] is not None:
        print(
            f"Data 容量  至少 {plan['data_gib']} GiB"
            "（另划 18.01 GiB macOS 引导与系统根分区，其余空间全部分配给 Android 数据区）"
        )
    else:
        print(
            "Data 容量  自动规划（512 GB 及以上机型默认 Android 128 GiB / 256 GB 机型默认 64 GiB / 128 GB 机型默认 32 GiB，"
            "保留数据模式下按实际已用空间自动上浮；另划 18.01 GiB macOS 系统固定分区，其余全部分配给 macOS Data 数据区）"
        )


def _online_target_bytes(table, args, minimum):
    gib, align = layout.GIB, f2fs_shrink.ALIGN_8M
    android = args.android_gib
    automatic = android is None and args.data_gib is None
    if automatic:
        min_needed_gib = (minimum + gib - 1) // gib
        android = min_needed_gib
        if args.mode != "tablet-wizard":
            default_gib = layout.default_android_gib(table.total_sectors * layout.SECTOR)
            max_start = (
                (table.last_usable_lba + 1 - sum(s[2] for s in layout.TAIL) // layout.SECTOR)
                // layout.ALIGN
                * layout.ALIGN
            )
            max_android_gib = max(0, (max_start - table.userdata.first_lba) * layout.SECTOR // gib)
            android = max(min_needed_gib, default_gib)
            if max_android_gib >= min_needed_gib:
                android = min(android, max_android_gib)
    planned = tablet_setup.plan_install_layout(table, args.data_gib, android)
    # 原厂分区起点未按 8 MiB 对齐，凭证向上对齐后仍须完全落在目标分区内。
    limit = planned.userdata.size_bytes // align * align
    if limit < minimum:
        raise ValueError("目标分区不足以保留 Android 数据、预留块和安全余量")
    return minimum if automatic and args.mode == "tablet-wizard" else limit


def _online_superblocks(raw):
    block = f2fs_shrink.F2FS_BLOCK_SIZE
    primary = f2fs_shrink.parse_f2fs_superblock(raw[:block])
    backup = f2fs_shrink.parse_f2fs_superblock(raw[block:2 * block])
    if not primary["block_count"] or primary != backup:
        raise ValueError("F2FS 主备超级块无效或不一致")
    return primary


def _run_online_resize(image, blocks, root, push, node):
    binary = extract_ramdisk_file(image, "bin/pad-f2fs-online-shrink")
    remote = "/data/local/tmp/pad-f2fs-online-shrink-" + uuid4().hex
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / "pad-f2fs-online-shrink"
        local.write_bytes(binary)
        try:
            push(local, remote)
            if root(f"sha256sum {remote}").split()[:1] != [hashlib.sha256(binary).hexdigest()]:
                raise ValueError("在线缩容工具传输摘要不符")
            root(f"chmod 700 {remote}")
            try:
                result = json.loads(root(f"{remote} /data {blocks} {node}", timeout=7200))
            except subprocess.CalledProcessError as exc:
                raise ValueError(f"内核在线缩容失败，{exc.stderr or exc.returncode}") from exc
            if not isinstance(result, dict) or result.get("ok") is not True or result.get("requested_blocks") != blocks:
                raise ValueError("内核在线缩容结果无效")
        finally:
            root(f"rm -f {remote}")


def _verify_online_required_firmware(slot: str, info: dict, root, read_remote, extra_files=None, *, selected=None, sources=None, evidence=None) -> str:
    """在执行任何在线 F2FS 缩容前，用与平板端和内核驱动完全一致的规则校验本机设备树内存图与全部必需固件。"""
    try:
        part_state = root(f"test -e /dev/block/by-name/super -a -e /dev/block/by-name/dtbo_{slot} && echo OK")
    except subprocess.SubprocessError as exc:
        raise ValueError("在线预缩容前固件预检未通过，缺少 super 或当前槽位 dtbo 分区，已保持原盘不动") from exc
    if part_state.strip() != "OK":
        raise ValueError("在线预缩容前固件预检未通过，缺少 super 或当前槽位 dtbo 分区，已保持原盘不动")

    live_fdt = read_remote("/sys/firmware/fdt", max_bytes=4 << 20)
    if not live_fdt:
        raise ValueError("在线预缩容前无法读取本机设备树，已保持原盘不动")
    try:
        device_firmware.verify_display_profile(live_fdt)
        device_firmware.memory_envelope(device_firmware.parse_fdt_memory_banks(live_fdt))
    except ValueError as exc:
        raise ValueError(f"在线预缩容前设备树内存核验未通过（{exc}），已保持原盘不动") from exc

    def first_valid(candidates: tuple[str, ...], validator, label: str) -> bytes:
        last_err = "未找到文件"
        for remote_path in candidates:
            blob = read_remote(remote_path)
            if not blob:
                continue
            try:
                validator(blob)
                return blob
            except ValueError as exc:
                last_err = f"{remote_path}: {exc}"
        raise ValueError(f"在线预缩容前固件预检未通过（{label}: {last_err}），已保持原盘不动")

    blobs = {}
    blobs["opd2404-a750-gmu-fw"] = first_valid(
        device_firmware.ONLINE_GMU_CANDIDATES,
        device_firmware.validate_a750_gmu_firmware,
        "Adreno 750 GMU 固件",
    )
    blobs["opd2404-a750-sqe-fw"] = first_valid(
        device_firmware.ONLINE_SQE_CANDIDATES,
        device_firmware.validate_a750_sqe_firmware,
        "Adreno 750 SQE 固件",
    )
    blobs["opd2404-a750-zap-fw"] = first_valid(
        device_firmware.ONLINE_ZAP_CANDIDATES,
        lambda blob: device_firmware.verify_live_fdt_zap_compatibility(live_fdt or None, blob),
        "Adreno 750 ZAP 固件",
    )

    injected = extra_files or {}
    wifi = device_firmware.select_wifi_firmware(
        lambda key: read_remote("/vendor/firmware_mnt/image/kiwi/" + key,
                                max_bytes=device_firmware.WIFI_MAX_BYTES),
        lambda key: injected.get("opt/caihong/upstream-ath12k/" + key, (None, None))[1], sources=sources,
    )
    missing = sorted(set(device_firmware.WIFI_FIRMWARE) - wifi.keys())
    if missing or root(f"test -e /dev/block/by-name/modem_{slot} && echo OK").strip() != "OK":
        raise ValueError("在线预缩容前无法验证当前槽 WCN7850 固件或 modem 分区 " + ", ".join(missing))

    pool = []
    tp_listing = root(
        "find /odm/firmware/tp /vendor/firmware/tp -type f -name 'FW_NT36532*' 2>/dev/null || true"
    ).splitlines()
    prj = device_firmware.resolve_project("pad.project_id=" + str(info.get("project_id") or ""),
                                          dict(device_firmware._iter_fdt_nodes(live_fdt)).get("/", {}))
    if prj and prj not in layout.CFG["supported_project_ids"]:
        raise ValueError("设备树项目号不在支持范围内")
    prj_explicit = bool(prj)
    fdt_fw_hint = device_firmware._extract_fdt_touch_firmware_name(live_fdt)
    for path in tp_listing:
        path = path.strip()
        if not path:
            continue
        src_rank = 0 if path.startswith("/odm/") else 1
        score = device_firmware.score_nt36532_candidate_path(
            path, prj, project_explicit=prj_explicit, source_rank=src_rank,
            fdt_firmware_name=fdt_fw_hint,
        )
        if score[0] >= 2:
            continue
        blob = read_remote(path, max_bytes=1 << 20)
        if blob:
            with suppress(ValueError):
                cand = device_firmware.build_nt36532_candidate(
                    path, blob, prj, project_explicit=prj_explicit,
                    source_rank=src_rank, live_fdt=live_fdt,
                )
                if cand is not None:
                    pool.append(cand)
    touch = device_firmware.choose_touch_firmware(pool)[1] if pool else None
    dtbo_blob = read_remote(f"/dev/block/by-name/dtbo_{slot}", max_bytes=32 << 20)
    try:
        probe = device_firmware.extract_nt36532_from_dtbo(dtbo_blob or b"", live_fdt_bytes=live_fdt)
    except device_firmware.TouchConflict:
        raise
    except ValueError as exc:
        if not touch:
            raise ValueError(f"在线预缩容前无法核实 NT36532 触控固件 {exc}") from exc
        probe = None
    blobs["opd2404-nt36532-fw"] = touch or probe
    if touch and probe and touch != probe:
        blobs["opd2404-nt36532-probe-fw"] = probe
    vpu = None
    for path in device_firmware.ONLINE_VPU_CANDIDATES:
        if root(f"test -f {path} && echo OK || true").strip() != "OK":
            continue
        vpu = read_remote(path, max_bytes=64 << 20)
        if not vpu:
            raise ValueError(f"无法完整读取视频固件 {path}")
        break
    if selected is not None:
        selected.update(wifi)
        if vpu:
            selected[device_firmware.VPU_ADDON] = vpu
    if evidence is not None:
        evidence.update(project_id=prj, firmware_sha256=device_firmware.firmware_digest(blobs, wifi, vpu))
    return device_firmware.wifi_digest(wifi)


def _new_recovery_dir(plan):
    # 每次创建独立目录，禁止将不同底包的备份拼在一起。
    root = plan["cache"].parent / "recovery"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = root / uuid4().hex
    folder.mkdir(mode=0o700)
    print(f"本次原厂恢复备份目录  {folder.resolve()}")
    return folder


def export_undo(channel, folder, serial):
    if not serial:
        raise ValueError("导出升级前镜像必须指定 --serial")
    record = json.loads(channel.command("undo-index"))
    if (record.get("serial") != serial or record.get("slot") not in ("a", "b")
            or not record.get("disk_guid") or set(record["files"]) != set(tablet_setup.UNDO_LIMITS)):
        raise ValueError("升级前镜像清单与指定设备不符")
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "undo-index.json"
    if manifest.exists():
        if manifest.is_symlink() or json.loads(manifest.read_bytes()) != record:
            raise ValueError("输出目录属于另一回滚事务")
    elif any(folder.iterdir()):
        raise ValueError("请指定空输出目录或同一事务的导出目录")
    else:
        save_json(manifest, record, exclusive=True)
    for name, limit in tablet_setup.UNDO_LIMITS.items():
        entry = record["files"][name]
        size = entry["size"]
        if type(size) is not int or not 0 < size <= limit or not re.fullmatch("[0-9a-f]{64}", entry["sha256"]):
            raise ValueError(f"无效的升级前镜像清单 {name}")
        dest = folder / name
        if not dest.exists():
            with dest.open("xb") as out, _CliProgressBar(f"导出回滚镜像 {name}", size) as bar:
                prev_cb = getattr(channel, "on_progress", None)
                channel.on_progress = bar.update
                try:
                    channel.command("undo-file " + name, download=out, size=size)
                    out.flush()
                    os.fsync(out.fileno())
                except BaseException:
                    out.close()
                    dest.unlink(missing_ok=True)
                    raise
                finally:
                    channel.on_progress = prev_cb
        if (dest.is_symlink() or not dest.is_file() or dest.stat().st_size != size
                or file_sha256(dest) != entry["sha256"]):
            raise ValueError(f"电脑端文件与升级前镜像不符 {name}，请换空目录重试")
    state = json.loads((folder / "install-state.json").read_bytes())
    if (state["operation"] != "update" or state["serial"] != serial
            or state["disk_guid"] != record["disk_guid"] or state["details"]["slot"] != record["slot"]):
        raise ValueError("升级事务身份不一致")
    sources = state["details"].get("rollback_sources", {})
    for name, part in (("previous-esp.fat", "unixnu-boot"), ("previous-guard.img", "macos_nvram"),
                       ("previous-boot.img", executor.slot_boot_partition(record["slot"]))):
        if record["files"][name]["sha256"] != sources.get(part):
            raise ValueError(f"已取回备份，但 {name} 与写入前的原始摘要不符，请保持供电")
    result = channel.command("undo-confirm " + json.dumps(record, separators=(",", ":")))
    if result not in ("verified", "verified-hold"):
        raise RuntimeError("平板未确认完整导出，可重新运行同一命令")
    print(f"已导出并逐项核实升级前镜像和事务记录 {folder}。请继续核实分区和回滚状态。")
    if result == "verified-hold":
        print("引导盘挂起或内置闪存只读状态尚未确认，请继续供电，切勿重启。")


def _export_recovery(channel, plan, action, serial, slot):
    record = json.loads(channel.command("recovery-index"))
    names = ("manifest.json", *executor.GPT_FILES, *executor.slot_boot_files(slot))
    if (record.get("serial") != serial or record.get("slot") != slot or record.get("action") != action
            or set(record["files"]) != set(names)):
        raise ValueError("独立恢复清单与本次事务不匹配")
    folder = _new_recovery_dir(plan)
    for name in names:
        entry = record["files"][name]
        size = entry["size"]
        if type(size) is not int or not 0 < size <= 256 << 20:
            raise ValueError("备份文件长度无效")
        dest = folder / name
        with dest.open("xb") as out:
            if size >= (2 << 20):
                with _CliProgressBar(f"回传原厂备份 {name}", size) as bar:
                    prev_cb = getattr(channel, "on_progress", None)
                    channel.on_progress = bar.update
                    try:
                        channel.command("recovery-file " + name, download=out, size=size)
                    finally:
                        channel.on_progress = prev_cb
            else:
                channel.command("recovery-file " + name, download=out, size=size)
            out.flush()
            os.fsync(out.fileno())
        if file_sha256(dest) != entry["sha256"]:
            raise ValueError(f"电脑回读备份摘要不匹配 {name}")
    _log(f"  -> 原厂引导与分区表备份已回传至电脑并通过双端 SHA-256 校验（共 {len(names)} 个文件）。")
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if (manifest["serial"] != serial or manifest["disk_guid"] != record["disk_guid"]
            or executor._check_manifest_slot(manifest, {"current_slot": slot}) != slot
            or any(manifest["sha256"][n] != record["files"][n]["sha256"] for n in names[1:])):
        raise ValueError("电脑原厂备份与事务清单不一致")
    record["stages"] = []

    def stage(name):
        record["stages"].append(name)
        record["updated_utc"] = int(time.time())
        save_json(folder / "transaction.json", record)

    stage("backup_verified")
    channel.on_stage = stage
    return stage


def _online_boot_snapshot(slot, root, read):
    """Reuse Recovery's two-slot geometry rules without opening a writer."""
    class AndroidGeometry:
        _text = staticmethod(root)
        _check_target = host.HostTransport._check_target
        _boot_mapping = host.HostTransport._boot_mapping

    geometry, expected, other = host.HostTransport.boot_geometry(AndroidGeometry(), slot)
    parent, unit, total = geometry

    class Snapshot:
        sector, total_sectors = unit, total

        def read(self, lba, count):
            return read("/dev/block/" + parent, count, lba, unit=unit)

    return geometry, expected, other, boot_slot.read_boot_pair(Snapshot(), slot, expected, other)


def _backup_online(plan, info, table, root, read, target):
    slot = baseline.normalize_slot(info["current_slot"])
    block = layout.SECTOR
    nodes = {}
    for part in executor.slot_triplet(slot):
        node = root(f"readlink -f /dev/block/by-name/{part}")
        if (not re.fullmatch(r"/dev/block/sd[a-z][1-9][0-9]*", node)
                or "PARTNAME=" + part not in root(f"cat /sys/class/block/{Path(node).name}/uevent").splitlines()):
            raise ValueError(f"原厂引导分区标签不匹配 {part}")
        size = int(root(f"blockdev --getsize64 {node}"))
        if not 0 < size <= 256 << 20 or size % block:
            raise ValueError(f"原厂引导分区容量异常 {part}")
        nodes[part] = (node, size)

    class AndroidReader:
        def partition_size(self, name):
            return nodes[name][1]

        def read_partition(self, name):
            node, size = nodes[name]
            return read(node, size // block)

    folder = _new_recovery_dir(plan)
    current = dict(info, total_sectors=table.total_sectors, sector_size=block)
    executor._backup(AndroidReader(), folder, current, table, None)
    executor._verify_backup(AndroidReader(), folder, current, table)
    if target is not None:
        executor.verify_install_boot(current, (folder / f"boot_{slot}.img").read_bytes())
    record = dict(action="online-shrink" if target is not None else "android-backup",
                  serial=info["serial"], slot=slot, disk_guid=table.disk_guid,
                  wifi=plan.get("wifi_evidence"),
                  model=info.get("model"), project_id=info.get("project_id"),
                  original_gpt=executor._gpt_hash(table), target_bytes=target,
                  manifest_sha256=file_sha256(folder / "manifest.json"), stages=[])

    def stage(name):
        record["stages"].append(name)
        record["updated_utc"] = int(time.time())
        save_json(folder / "transaction.json", record)

    stage("backup_verified")
    plan["android_backup"] = folder
    return stage, folder


def _preflight_online_boot(image, extras, stage, stock, evidence):
    from tools.boot_hook import hook_boot_image
    # Exact stock size and the largest legal receipt, before any filesystem change.
    with tempfile.TemporaryDirectory() as tmp:
        token = f2fs_shrink.format_pre_shrunk_token(2**64 - 1, 2**64 - 1, "f" * 64)
        clone_with_extra_cmdline(image, Path(tmp) / "candidate.img",
                                 f"{f2fs_shrink.PRE_SHRUNK_CMDLINE_KEY}={token} {evidence}", extra_files=extras)
    hooked = hook_boot_image(stage0_path=stage / "boot/stage0.bin", uefi_path=stage / "boot/uefi.bin",
                             android_path=stock, boot_bytes=stock.stat().st_size)
    if len(hooked) != stock.stat().st_size or executor._stock(hooked) != stock.read_bytes():
        raise ValueError("缩容前无法核实目标槽引导镜像容量和还原结果")


def prepare_encrypted_userdata_online(info, args, plan, *, adb=subprocess.run) -> str | None:
    standalone = args.mode in ("tablet-wizard", "tablet-wifi")
    if info["mode"] != "device" or args.action != "install" or (not plan["keep_android_data"] and not standalone):
        return None
    if info.get("ram_gib") is None or info["ram_gib"] < layout.CFG["min_ram_gib"]:
        raise ValueError(f"在线预缩容要求至少 {layout.CFG['min_ram_gib']} GiB 已确认内存，已保持原盘不动")
    serial = info["serial"]

    def shell(command, **kwargs):
        return _tool("adb", adb, serial, "shell", command, **kwargs)

    _log("[3/6] 正在执行 Android 在线环境核验与无损分区准备...")
    _log("  -> 正在检测 Android Root 权限（请留意平板屏幕，若弹出 Root/Magisk 授权提示请点击“允许”）...")
    su = host.detect_android_su(shell)
    if su is None:
        if not plan["keep_android_data"]:
            return None
        if args.mode == "tablet-wizard":
            _log("未获得 Android Shell Root 权限，无法在线预缩容加密卷。可在平板上选择清空模式并分配容量。")
            return None
        raise ValueError("保留原厂数据需要 Android Shell Root 权限，或使用 --erase-userdata 清空数据")
    _log("  -> 已获得 Android Root 权限。")

    def root(command, **kwargs):
        return shell(host.root_command(su, command), **kwargs)

    def push(local, remote):
        _tool("adb", adb, serial, "push", local, remote, timeout=60)

    block = f2fs_shrink.F2FS_BLOCK_SIZE
    head_blocks = f2fs_shrink.RAW_SUPER_HEAD_BYTES // block

    _EXEC_OUT_MARKER = b"__PAD_BIN_OK__"

    def read(node, count, skip=0, *, unit=block):
        expected = count * unit
        read_timeout = max(30, expected // (1 << 20) * 2 + 30)
        # 使用 adb exec-out 强制 Windows 客户端 stdout 走 _O_BINARY 原生二进制流，防止 0x0A 被膨胀为 0x0D 0x0A
        command = f"dd if={node} bs={unit} skip={skip} count={count} 2>/dev/null && printf '__PAD_BIN_OK__'"
        wrapped = f"({host.root_command(su, command)}) 2>/dev/null"
        result = adb(["adb", "-s", serial, "exec-out", wrapped],
                     stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=read_timeout)
        raw_out = result.stdout
        if not raw_out.endswith(_EXEC_OUT_MARKER):
            raise ValueError(f"读取 {node} 的数据不完整")
        payload = raw_out[:-len(_EXEC_OUT_MARKER)]
        if len(payload) != expected:
            raise ValueError(f"读取 {node} 的数据不完整（期望 {expected} 字节，实际 {len(payload)} 字节）")
        return payload

    def read_remote_file(remote_path: str, *, max_bytes: int = 2 << 20) -> bytes:
        quoted = host.shlex.quote(remote_path)
        # An exact-size prefix is not evidence that the file ended there.
        command = f"test -r {quoted} && dd if={quoted} bs=65536 count={max_bytes // 65536 + 1} 2>/dev/null"
        regular = remote_path.startswith(("/vendor/", "/odm/"))
        if regular:
            command += f" && printf '\\nSIZE=' && stat -Lc %s {quoted}"
        command += " && printf '\\n__PAD_BIN_OK__'"
        wrapped = f"({host.root_command(su, command)}) 2>/dev/null"
        res = adb(["adb", "-s", serial, "exec-out", wrapped],
                  stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=60)
        if res.returncode or not res.stdout.endswith(b"\n" + _EXEC_OUT_MARKER):
            return b""
        data = res.stdout[:-(len(_EXEC_OUT_MARKER) + 1)]
        if regular:
            data, sep, size = data.rpartition(b"\nSIZE=")
            if not sep or not size.strip().isdigit() or int(size) != len(data):
                return b""
        return data if len(data) <= max_bytes else b""

    plain = False
    if plan["keep_android_data"]:
        raw = root("readlink -f /dev/block/by-name/userdata")
        if not re.fullmatch(r"/dev/block/sd[a-z][1-9][0-9]*", raw):
            raise ValueError("userdata 分区映射不符")
        head = read(raw, head_blocks)
        plain = any(struct.unpack_from("<I", head, pos)[0] == f2fs_shrink.F2FS_MAGIC
                    for pos in (f2fs_shrink.F2FS_SUPER_OFFSET, f2fs_shrink.F2FS_SUPER_BACKUP_OFFSET))
        if plain and not standalone:
            return None  # host-usb will export the tablet's transaction before any writes.

    total_bytes = int(root(f"blockdev --getsize64 {host.DISK}"))
    if total_bytes % block or int(root(f"blockdev --getss {host.DISK}")) != block:
        raise ValueError("UFS 容量或扇区大小无效")
    total = total_bytes // block
    first, last = layout.region_sizes(read(host.DISK, 1, 1))
    table = layout.parse_gpt(read(host.DISK, first), read(host.DISK, last, total - last), total)
    if plain or not plan["keep_android_data"]:
        if layout.detect_layout(table) == "stock":
            _backup_online(plan, info, table, root, read, None)
        return None
    if layout.detect_layout(table) != "stock":
        raise ValueError("在线预缩容仅适用于原厂布局")
    raw_uevent = root(f"cat /sys/class/block/{Path(raw).name}/uevent || true").splitlines()
    if "PARTNAME=userdata" not in raw_uevent:
        raise ValueError("userdata 分区标签不符")
    slot = baseline.normalize_slot(info["current_slot"])
    def verify_firmware(selected=None):
        sources, proof = {}, {}
        digest = _verify_online_required_firmware(slot, info, root, read_remote_file, plan.get("extra_files"),
                                                 selected=selected, sources=sources, evidence=proof)
        return dict(sha256=digest, sources=sources, **proof)

    payloads = {} if args.mode == "host-usb" else None
    _log("  -> 正在核验本机设备树及原厂图形、无线、触控与视频固件...")
    plan["wifi_evidence"] = verify_firmware(payloads)
    _log("  -> 本机设备树与原厂必需固件核验通过。")
    wifi_id = plan["wifi_evidence"]["sha256"]
    proof = plan["wifi_evidence"]
    evidence = f"pad.wifi_sha256={wifi_id} pad.firmware_sha256={proof['firmware_sha256']}"
    if proof.get("project_id") and not info.get("project_id"):
        evidence += " pad.project_id=" + proof["project_id"]

    holders = root(f"ls -1 /sys/class/block/{Path(raw).name}/holders").split()
    if len(holders) != 1 or not re.fullmatch(r"dm-[0-9]+", holders[0]):
        raise ValueError("加密 userdata 缺少唯一的明文映射")
    dm = holders[0]
    node = "/dev/block/" + dm
    mounted = root('readlink -f "$(awk \'$2=="/data" && $3=="f2fs" {print $1}\' /proc/mounts)"')
    if mounted != node or root(f"ls -1 /sys/class/block/{dm}/slaves") != Path(raw).name:
        raise ValueError("挂载的 /data 与 userdata 明文映射不符")

    u_part = table.userdata
    original = u_part.size_bytes
    if raw != f"{host.DISK}{u_part.index}":
        raise ValueError("userdata 分区编号与 GPT 不一致")
    def mapping_matches():
        sysfs = f"/sys/class/block/{Path(raw).name}"
        return (int(root(f"cat {sysfs}/start")) * 512 == u_part.first_lba * block
                and int(root(f"cat {sysfs}/size")) * 512 == original
                and root(f"ls -1 /sys/class/block/{dm}/slaves").split() == [Path(raw).name]
                and root('readlink -f "$(awk \'$2=="/data" && $3=="f2fs" {print $1}\' /proc/mounts)"') == node
                and int(root(f"blockdev --getsize64 {raw}")) == original
                and int(root(f"blockdev --getsize64 {node}")) == original)

    if not mapping_matches():
        raise ValueError("加密映射或 userdata 容量与 GPT 不符")

    prefix = read(node, (64 << 10) // block)
    sb = _online_superblocks(prefix)
    if sb["block_count"] * block > original:
        raise ValueError("F2FS 超出原始分区范围")

    def checkpoint(index):
        offset = index * block
        if offset + block <= len(prefix):
            return prefix[offset:offset + block]
        return read(node, 1, index)

    counts = f2fs_shrink.checkpoint_counts(sb, checkpoint)
    if counts is None:
        raise ValueError("无法读取 F2FS 检查点计数")
    user, valid = counts
    used = valid * block
    reserved = root(f"cat /sys/fs/f2fs/{dm}/current_reserved_blocks 2>/dev/null || true")
    reserved_cnt = int(reserved or "0") + 32768
    minimum = f2fs_shrink.compute_online_min_android_bytes(
        sb, used, user_block_count=user, reserved_blocks=reserved_cnt)
    target = _online_target_bytes(table, args, minimum)
    # 按区段向下取整不得低于 24 GiB 硬底线，且必须保留全部有效块、预留块与至少 2 GiB 安全余量。
    hard_min = max(
        f2fs_shrink.MIN_ANDROID_BYTES,
        (sb["block_count"] - user + valid + reserved_cnt) * block + f2fs_shrink.MIN_HEADROOM_BYTES // 2,
    )
    blocks = f2fs_shrink.compute_online_resize_blocks(sb, target, min_bytes=hard_min)
    if blocks is not None:
        _log("  -> 正在检查当前槽引导结构并核对发布包根策略...")
        boot_snapshot = _online_boot_snapshot(slot, root, read)
        release = plan["release"]
        signature = plan.get("signature_options") or _bootstrap_signature_options(args)
        if args.mode != "host-usb":
            prebuilt.download_release(
                release, version=plan["version"],
                release_base=args.release_base, proxy=args.proxy, **signature)
        manifest = prebuilt.verify_release_dir(release, audit=True, **signature)
        if manifest["version"] != plan["version"]:
            raise ValueError("预缩容发布版本不一致")
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            tablet_setup.unpack_install_assets(release, manifest, stage)
            objects = tablet_setup._policies(stage, stage)
            for name, entry in plan.get("root_uploads", {}).items():
                if name.endswith(".raw.dmg"):
                    component = Path(name).name.removesuffix(".raw.dmg")
                    if (entry["size"], entry["sha256"]) != (objects[component][0], objects[component][1].hex()):
                        raise ValueError(f"{component} 根组件与策略不匹配")
            if args.mode == "host-usb":
                from installer import assemble, apple_inputs, root_policy
                paths = plan["apple_paths"]
                for component in apple_inputs.ROOT_COMPONENTS:
                    raw_name = component + ".raw.dmg"
                    encrypted = component + ".aea"
                    if (raw_name in paths) == (encrypted in paths):
                        raise ValueError(f"预缩容前缺少唯一的根组件 {component}")
                    if encrypted in paths:
                        with paths[encrypted].open("rb") as stream:
                            tablet_setup._verify_archive_key(stream, key=paths[component + ".pem"].read_bytes())
                            end = stream.tell()
                            stream.seek(0)
                            if stream.read(end) != paths[component + ".header"].read_bytes():
                                raise ValueError(f"{component} 的 AEA 头与实际归档不一致")
                device_firmware.stage_verified_addon(
                    stage / "vendor/addon", payloads, payloads.pop(device_firmware.VPU_ADDON, None))
                payloads.clear()
                assemble._compose_components(paths, stage, install_id="0" * 32)
                # Use exactly the release kit and pinned input that will run on the tablet.
                if os.name == "nt" and not shutil.which("lzfse"):
                    _log("  -> 提示：当前 Windows 主机未安装 lzfse，已跳过本机预链接试跑，将在平板端 ARM64 Linux 环境执行实际预链接。")
                else:
                    try:
                        assemble._prelink(SimpleNamespace(inputs=paths), stage)
                        root_policy.load(stage / "root-policies.bin", kernel=stage / "kernel.macho")
                    except FileNotFoundError as exc:
                        raise ValueError(f"在线缩容前预链接失败，请检查 lzfse 和内核输入。{exc}") from exc
            else:
                _log("  -> 已核对离线预链接套件。平板下载模式尚未验证 Apple 输入、实际预链接或最终插件大小。")
            _log(f"  -> 正在读取并回读备份原厂分区表与当前活动槽 ({slot.upper()} 槽) 引导镜像（约需 10~25 秒）...")
            with _ActivityHeartbeat(f"正在通过 ADB 备份并回读校验 {slot.upper()} 槽原厂引导镜像"):
                checkpoint_stage, folder = _backup_online(plan, info, table, root, read, target)
            _preflight_online_boot(plan["image"], plan.get("extra_files"), stage, folder / f"boot_{slot}.img",
                                   (evidence + " " + _version_args(info)).strip())
        if verify_firmware() != plan["wifi_evidence"]:
            raise ValueError("预缩容前固件选择或设备项目号已变化")
        # 下载期间可能出现电量下降、槽位切换或新的 OTA 快照，执行首次在线缩容前实时全量复核。
        props = dict(re.findall(r"(?m)^\[([^]]+)\]: \[([^\r\n]*)\]", shell("getprop")))
        live_version = baseline.android_version_fields(props, required=True)
        baseline.check_android_version(live_version)
        if any(info.get(k) and info[k] != live_version[k] for k in live_version):
            raise ValueError("Android 底包版本在预检后改变或丢失")
        for key, value in baseline.android_hardware(props).items():
            if (value or None) != (info.get(key) or None):
                raise ValueError(f"缩容前硬件信息发生变化 {key}")
        if not baseline.flash_unlocked(props.items()):
            raise ValueError("引导加载程序未处于解锁状态，已中止在线缩容")
        s_suf = props.get("ro.boot.slot_suffix", "").strip().lower().removeprefix("_")
        s_pln = props.get("ro.boot.slot", "").strip().lower().removeprefix("_")
        live_slot = "" if (s_suf and s_pln and s_suf != s_pln) else (s_suf or s_pln)
        if not live_slot:
            raise ValueError("实时活动槽位缺失或冲突，已中止在线缩容")
        if live_slot != slot:
            raise ValueError(f"下载期间平板活动槽位已从 {slot.upper()} 变为 {live_slot.upper()}，已中止在线缩容")
        live_batt = ""
        with suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
            live_batt = shell("dumpsys battery")
        lvl_m = re.search(r"\blevel:\s*(\d+)", live_batt)
        live_chg = bool(re.search(r"\bstatus:\s*(?:2|5)\b", live_batt))
        live_pct = int(lvl_m[1]) if lvl_m else None
        if live_pct is None:
            with suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
                cap_raw = shell("cat /sys/class/power_supply/battery/capacity").strip()
                if cap_raw.isdecimal():
                    live_pct = int(cap_raw)
                    live_chg = shell("cat /sys/class/power_supply/battery/status").strip() in ("Charging", "Full")
        if live_pct is None:
            raise ValueError("无法读取缩容前实时电量，已保持原盘不动")
        min_pct = 15 if live_chg else 30
        if live_pct is None or not min_pct <= live_pct <= 100:
            raise ValueError(f"执行缩容前实时电量不足（至少需要 {min_pct}%），已保持原盘不动")
        info["battery_percent"] = live_pct
        info["charging"] = live_chg
        ota_p, ota_u = host.inspect_android_ota(props, shell, su)
        if ota_u:
            raise ValueError(baseline.OTA_UNKNOWN_MESSAGE)
        if ota_p:
            raise ValueError(baseline.OTA_SNAPSHOT_MESSAGE)
        if (int(root(f"blockdev --getsize64 {host.DISK}")) != total_bytes
                or int(root(f"blockdev --getss {host.DISK}")) != block
                or read(host.DISK, first) != table.primary
                or read(host.DISK, last, total - last) != table.backup
                or root("readlink -f /dev/block/by-name/userdata") != raw
                or root(f"ls -1 /sys/class/block/{Path(raw).name}/holders").split() != [dm]
                or not mapping_matches()):
            raise ValueError("在线缩容前磁盘布局或数据映射已改变")
        if plan.get("image_digest") and file_sha256(plan["image"]) != plan["image_digest"]:
            raise ValueError("预缩容期间安装镜像已改变")
        if _online_boot_snapshot(slot, root, read) != boot_snapshot:
            raise ValueError("在线缩容前引导盘映射或 GPT 发生变化")
        # The earlier backup can be stale even when the two GPTs did not change.
        for part in executor.slot_triplet(slot):
            original = folder / (part + ".img")
            raw_boot = read(host.BY_NAME + part, original.stat().st_size // block)
            if part == executor.slot_boot_partition(slot):
                raw_boot = executor._stock(raw_boot)
            if hashlib.sha256(raw_boot).hexdigest() != file_sha256(original):
                raise ValueError(f"缩容前原厂引导分区发生变化 {part}")
        del raw_boot
        _log(
            f"  -> 正在在线无损收缩 Android /data 数据分区"
            f"（原容量 {_fmt_bytes(u_part.size_bytes)} -> 目标 {_fmt_bytes(target)}，有效数据 {_fmt_bytes(used)}，请保持 USB 连接）..."
        )
        checkpoint_stage("shrink_start")
        with _ActivityHeartbeat("Android /data 在线无损搬移与缩容执行中"):
            _run_online_resize(plan["image"], blocks, root, push, node)
        checkpoint_stage("resize_returned")
        _log("  -> Android /data 在线无损缩容已完成，正在刷新磁盘缓冲并复核超级块...")
    elif standalone:
        _log(f"  -> Android /data 当前容量已满足要求，正在备份 {slot.upper()} 槽原厂引导镜像...")
        _backup_online(plan, info, table, root, read, None)
    else:
        _log("  -> Android /data 当前容量已满足双系统目标边界，无需重复缩容。")
    root("sync", timeout=120)
    root(f"blockdev --flushbufs {raw}", timeout=120)
    new_sb = _online_superblocks(read(node, head_blocks))
    size = new_sb["block_count"] * block
    align = f2fs_shrink.ALIGN_8M
    shrunk = (size + align - 1) // align * align
    lower = blocks if blocks is not None else sb["block_count"]
    if not used <= size <= target or shrunk > target or not lower <= new_sb["block_count"] <= sb["block_count"]:
        raise ValueError("在线缩容后的 F2FS 容量与目标不符")
    digest = f2fs_shrink.digest_raw_super_head(read(raw, head_blocks))
    token = f2fs_shrink.format_pre_shrunk_token(shrunk, used, digest)
    if blocks is not None:
        checkpoint_stage("volume_verified")
    _log(f"  -> Android 数据卷在线核验通过（缩容后对齐边界 {_fmt_bytes(shrunk)}）。")
    return f"{f2fs_shrink.PRE_SHRUNK_CMDLINE_KEY}={token} {evidence}"


def _version_args(info):
    fields = {key: info.get(key) for key in ("android_api", "os_version", "project_id")}
    if info.get("model") in layout.CFG["supported_models"]:
        fields["source_model"] = info["model"]
    ser = str(info.get("serial") or "").strip()
    if ser and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", ser):
        fields["serial"] = ser
    batt = info.get("battery_percent")
    if type(batt) is int and 0 <= batt <= 100:
        fields["battery_percent"] = str(batt)
        fields["charging"] = "1" if info.get("charging") else "0"
    return " ".join(f"pad.{key}={value}" for key, value in fields.items() if value)


def _diagnose_installer_timeout(serial: str, fastboot) -> str:
    """在连接平板内存安装器超时后执行无副作用的只读状态检查，指出平板停留在 Fastboot 还是主机驱动异常。"""
    notes: list[str] = []
    if fastboot is subprocess.run:
        with suppress(Exception):
            fb = subprocess.run(
                ["fastboot", "devices"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6, check=False,
            )
            for line in (fb.stdout or "").splitlines():
                parts = line.split()
                if len(parts) >= 2 and (not serial or parts[0] == serial) and parts[1] == "fastboot":
                    notes.append("检测到平板当前仍停留在 Fastboot 模式，内存安装镜像未能完成引导或已异常退出回退")
                    break
        if os.name == "nt":
            diag_ps = (
                "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
                "Where-Object { $_.InstanceId -match 'VID_1D6B&PID_0104|VID_18D1&PID_D001|VID_22D9' } | "
                "ForEach-Object { \"$($_.Status)|$($_.Class)|$($_.FriendlyName)|$($_.InstanceId)\" }"
            )
            with suppress(Exception):
                pnp = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", diag_ps],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, check=False,
                )
                rows = [r.strip() for r in (pnp.stdout or "").splitlines() if r.strip()]
                if rows and not notes:
                    installer_rows = [r for r in rows if "VID_1D6B&PID_0104" in r.upper() or "VID_18D1&PID_D001" in r.upper()]
                    if installer_rows and not any("|PORTS|" in r.upper() for r in installer_rows):
                        notes.append(f"平板内存安装器 USB 接口已上线但当前 Windows 未将其识别为 COM 串口（{'; '.join(installer_rows[:2])}）")
                    elif rows:
                        notes.append(f"当前 USB 设备状态：{'; '.join(rows[:2])}")
    return f"（{'；'.join(notes)}）" if notes else ""


def _maybe_fix_windows_fastboot_guid() -> bool:
    """当全新 Windows 主机在平板首次重启入 Fastboot 时为新 USB PID 挂载无 GUID 的通用 WinUSB 时按需自动绑定。"""
    if os.name != "nt":
        return False
    check_ps = (
        "$g = '{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}'; $need = $false; "
        "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
        "Where-Object { $_.InstanceId -match '^USB\\\\(VID_22D9|VID_18D1)' -and $_.InstanceId -notmatch 'PID_D001' } | ForEach-Object { "
        "  if ($_.Status -ne 'OK') { $need = $true } "
        "  $dp = 'HKLM:\\SYSTEM\\CurrentControlSet\\Enum\\' + $_.InstanceId + '\\Device Parameters'; "
        "  $p = Get-ItemProperty ('HKLM:\\SYSTEM\\CurrentControlSet\\Enum\\' + $_.InstanceId) -ErrorAction SilentlyContinue; "
        "  if ($p -and (($p.CompatibleIDs -join ';') -match 'Class_ff&SubClass_42')) { "
        "    $guids = (Get-ItemProperty $dp -Name 'DeviceInterfaceGUIDs' -ErrorAction SilentlyContinue).DeviceInterfaceGUIDs; "
        "    if (-not $guids -or ($guids -notcontains $g)) { $need = $true } "
        "  } "
        "}; if ($need) { Write-Output 'NEED_FIX' }"
    )
    try:
        probe = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", check_ps],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
        )
        if "NEED_FIX" not in (probe.stdout or ""):
            return False
    except Exception:
        return False
    cache_root = ROOT / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    fix_script = cache_root / "fix_oneplus_usb.ps1"
    fix_script.write_text(
        "$adbGuid = '{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}'\n"
        "$inf = Join-Path $PSScriptRoot 'usb_driver\\android_winusb.inf'\n"
        "if (Test-Path -LiteralPath $inf) { pnputil.exe /add-driver $inf /install | Out-Null }\n"
        "Get-ChildItem 'HKLM:\\SYSTEM\\CurrentControlSet\\Enum\\USB' -ErrorAction SilentlyContinue |\n"
        "  Where-Object { $_.PSChildName -match '^(VID_22D9|VID_18D1)' -and $_.PSChildName -notmatch 'PID_D001' } | ForEach-Object {\n"
        "    Get-ChildItem $_.PSPath -ErrorAction SilentlyContinue | ForEach-Object {\n"
        "      $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue\n"
        "      if (($p.CompatibleIDs -join ';') -match 'Class_ff&SubClass_42') {\n"
        "        $dp = Join-Path $_.PSPath 'Device Parameters'\n"
        "        if (-not (Test-Path $dp)) { New-Item $dp -Force | Out-Null }\n"
        "        New-ItemProperty -Path $dp -Name 'DeviceInterfaceGUIDs' -PropertyType MultiString -Value @($adbGuid) -Force | Out-Null\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |\n"
        "  Where-Object { $_.InstanceId -match '^USB\\\\(VID_22D9|VID_18D1)' -and $_.InstanceId -notmatch 'PID_D001' -and ($_.Class -eq 'USBDevice' -or $_.Status -ne 'OK') } |\n"
        "  ForEach-Object { pnputil.exe /restart-device $_.InstanceId | Out-Null }\n",
        encoding="utf-8",
    )
    _log("  -> 检测到平板 Fastboot 接口在当前 Windows 上尚未绑定接口标识，请在弹出的管理员授权框中点击“是”...")
    ps_path = str(fix_script).replace('"', '\\"').replace("'", "''")
    elevate_cmd = (
        f"$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs "
        f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','\"{ps_path}\"') "
        f"-PassThru -Wait; "
        f"if (-not $p) {{ exit 1 }}; exit $p.ExitCode"
    )
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", elevate_cmd],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False,
        )
    except Exception as exc:
        _log(f"  -> Windows USB 驱动提权执行失败：{exc}")
        return False
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        suffix = f"（{detail}）" if detail else ""
        _log(f"  -> Windows USB 驱动提权执行失败（退出码 {res.returncode}）{suffix}")
        return False
    time.sleep(2.0)
    return True


def _wait_for_fastboot_device(
    serial: str,
    fastboot,
    *,
    timeout: float = 75.0,
    adb=None,
    expect_bootloader_from_adb: bool = False,
    info=None,
    run_probe=None,
    sleep=time.sleep,
    monotonic=time.monotonic,
    baseline_broken_count: int = 0,
) -> None:
    _ = adb
    if run_probe is None and fastboot is not subprocess.run:
        return
    probe = run_probe if run_probe is not None else subprocess.run
    start = monotonic()
    deadline = start + timeout
    driver_attempted = False
    last_adb_probe: float | None = None
    broken_serial_streak = 0
    no_perm_streak = 0
    is_c17 = bool(info and baseline.is_coloros17_or_newer(info))
    while (now := monotonic()) < deadline:
        try:
            res = probe(
                ["fastboot", "devices"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
            )
            broken_count = 0
            saw_no_perm = False
            for line in (res.stdout or "").splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[0] == serial and fields[1] == "fastboot":
                    return
                if len(fields) >= 2 and fields[1] == "fastboot" and _is_broken_fastboot_serial(fields[0]):
                    broken_count += 1
                elif "no permissions" in line.lower():
                    saw_no_perm = True
            if broken_count > baseline_broken_count:
                broken_serial_streak += 1
                if broken_serial_streak >= 3:
                    raise FastbootLinkError(_fastboot_warm_reboot_guidance(serial))
            else:
                broken_serial_streak = 0
            if saw_no_perm and os.name != "nt":
                no_perm_streak += 1
                if no_perm_streak >= 3:
                    raise RuntimeError(
                        f"检测到 Fastboot 设备权限不足（no permissions，目标序列号 {serial}）。"
                        "请配置 USB udev 规则或使用 sudo 执行 Fastboot 操作后重试。"
                    )
            else:
                no_perm_streak = 0
        except (OSError, subprocess.SubprocessError):
            pass
        elapsed = now - start
        if not driver_attempted and run_probe is None and elapsed >= 10.0:
            driver_attempted = True
            _maybe_fix_windows_fastboot_guid()
        if expect_bootloader_from_adb and elapsed >= 15.0 and (
            last_adb_probe is None or (now - last_adb_probe) >= 3.0
        ):
            last_adb_probe = now
            try:
                adb_res = probe(
                    ["adb", "devices"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
                )
                for line in (adb_res.stdout or "").splitlines():
                    fields = line.split()
                    if len(fields) >= 2 and fields[0] == serial and fields[1] in ("device", "recovery"):
                        if is_c17:
                            raise RuntimeError(
                                f"设备 {serial} 未能停留在 Fastboot 模式，已自动重启回 Android（{fields[1]}）。"
                                f"{baseline.COLOROS17_FASTBOOT_NOTICE}"
                            )
                        raise RuntimeError(
                            f"设备 {serial} 未能停留在 Fastboot 模式，已自动重启回 Android（{fields[1]}）。"
                            "请检查物理按键、USB 连接或系统引导限制后重试。"
                        )
            except OSError:
                pass
        sleep(1.0)
    msg = (
        f"等待设备 {serial} 进入 Fastboot 模式超时（{int(timeout)} 秒）。"
        "请检查 USB 数据线连接，并在 Windows 设备管理器中确认已安装 Google Android Bootloader Interface 驱动。"
    )
    if is_c17:
        msg += f"\n{baseline.COLOROS17_FASTBOOT_NOTICE}"
    raise TimeoutError(msg)


def _boot(args, plan, digest, adb, fastboot, *, extra_cmdline=None, extra_files=None):
    info = plan["info"]
    serial = info["serial"]
    if file_sha256(plan["image"]) != digest:
        raise ValueError("安装镜像已改变")
    _log("[4/6] 正在引导平板进入内存安装环境（纯内存临时启动，尚未改写分区表）...")
    with ExitStack() as stack:
        image = plan["image"]
        if extra_cmdline is not None or extra_files:
            _log("  -> 正在打包带本机预检凭证的临时启动镜像...")
            folder = stack.enter_context(tempfile.TemporaryDirectory())
            image = clone_with_extra_cmdline(
                image, Path(folder) / "installer-boot.img",
                extra_cmdline or "", extra_files=extra_files)
        baseline_broken = 0
        if info["mode"] != "fastboot":
            if info["mode"] == "recovery" and _tool("adb", adb, serial, "shell", host.HOLD_STATUS) != "0":
                raise RuntimeError("Recovery 引导盘事务挂起或状态未知，请勿重启或关机")
            if fastboot is subprocess.run:
                baseline_broken = _count_broken_fastboot_devices(subprocess.run)
            _log("  -> 正在将平板重启至 Fastboot 引导加载程序...")
            _tool("adb", adb, serial, "reboot", "bootloader")
        _log("  -> 正在等待 Fastboot 设备上线并复查解锁状态与活动槽位...")
        with _ActivityHeartbeat("正在等待平板进入 Fastboot 模式"):
            if info["mode"] != "fastboot":
                _wait_for_fastboot_device(
                    serial, fastboot, adb=adb, expect_bootloader_from_adb=True, info=info,
                    baseline_broken_count=baseline_broken,
                )
            live = _check_device(_fastboot_info(serial, fastboot, info["model"], cache_dir=getattr(args, "cache_dir", None)))
        if live["current_slot"] != info["current_slot"]:
            raise ValueError("引导加载程序活动槽位与预检不一致")
        _log(f"  -> Fastboot 核验通过（{live['current_slot'].upper()} 槽），正在发送并启动内存安装镜像 ({_fmt_bytes(image.stat().st_size)})...")
        _tool("fastboot", fastboot, serial, "boot", image, timeout=180)
        _log("  -> 内存安装镜像已发送，平板正在引导启动。")


def execute_bootstrap(args, plan=None, *, adb=None, fastboot=None,
                      transport_factory=usb_transport.open_tablet_transport, confirm=input):
    if adb is None:
        adb = subprocess.run
    if fastboot is None:
        fastboot = subprocess.run
    if plan is None:
        plan = plan_bootstrap(args, preflight_bootstrap(args, adb=adb, fastboot=fastboot))
    info = plan["info"]
    serial = info["serial"]
    slot = info["current_slot"]
    budget = None
    want_size_prompt = (
        args.action == "install"
        and args.mode != "tablet-wizard"
        and not plan.get("pure_macos")
        and plan["android_gib"] is None
        and plan["data_gib"] is None
        and (getattr(args, "prompt_partition_size", False) or (not args.yes and not args.dry_run))
    )
    if args.action == "install" and args.mode != "tablet-wizard" and (
        want_size_prompt or adb is subprocess.run
    ):
        if want_size_prompt and info.get("mode") in ("device", "recovery") and plan["keep_android_data"]:
            _log("正在读取本机分区容量与当前 Android 数据占用（若平板屏幕弹出 Root/Magisk 授权请点击“允许”）...")
        budget = _probe_online_layout_budget(info, keep_android_data=plan["keep_android_data"], adb=adb)
    if want_size_prompt:
        if not _prompt_partition_allocation(args, plan, budget, prompt_fn=confirm):
            print("已取消")
            return plan
    print(f"{info['model']}  {serial}  {slot.upper()} 槽  v{plan['version']}")
    print(f"缓存目录  {plan['cache']}")
    state = "已存在" if plan["image"].is_file() else "待下载"
    print(f"安装镜像  {plan['image']}（{state}）")
    if info.get("mode") != "fastboot" and baseline.is_coloros17_or_newer(info):
        print(f"注意：{baseline.COLOROS17_FASTBOOT_NOTICE}")
    if args.action == "install":
        _print_install_partition_summary(args, plan, budget)
    if args.action == "install":
        print("请先独立备份个人文件。原厂 GPT 不变也不能保证数据卷可用。")
        if plan["keep_android_data"] and info["mode"] == "device":
            print("如需在线缩容，电脑会在重启平板前修改 /data。")
            if args.mode != "host-usb":
                print("此模式在缩容前仅核验离线套件，Apple 输入、真实预链接和最终插件大小需在平板下载后核验。")
        if args.mode == "tablet-wizard" or plan["wifi"]:
            print("向导和联网交接仅在可读取原厂分区时导出电脑备份，请核对本次打印的目录。")
    elif args.action == "reinstall":
        print("警告：仅重装 macOS 会保留 Android 数据，但会清除并覆盖现有 macOS 系统与 Data 个人数据，请先独立备份。")
    for index, step in enumerate(plan["steps"], 1):
        print(f"{index}. {step}")
    if args.dry_run:
        print("只读预览完成")
        return plan
    prompt = "确认清除并重装 macOS？[y/N] " if args.action == "reinstall" else "确认继续？[y/N] "
    if not args.yes and confirm(prompt).strip().lower() not in ("y", "yes"):
        print("已取消")
        return plan
    with host_device_lock(serial, cache_dir=getattr(args, "cache_dir", None)):
        return _execute_bootstrap_locked(
            args, plan, info, serial, slot,
            adb=adb, fastboot=fastboot, transport_factory=transport_factory,
        )


def _execute_bootstrap_locked(args, plan, info, serial, slot, *, adb, fastboot, transport_factory):
    _log("\n========== 开始执行安装流程 ==========")
    params = dict(action=args.action, version=plan["version"], serial=serial, confirmed=True,
                  keep_android_data=plan["keep_android_data"], erase_userdata=plan["erase_userdata"],
                  android_gib=plan["android_gib"], data_gib=plan["data_gib"],
                  online_release_cache=bool(plan["wifi"]),
                  host_utc=int(time.time()))
    if plan.get("pure_macos"):
        params["pure_macos"] = True
    if args.action == "restore":
        if getattr(args, "allow_mismatched_baseline", False):
            params["allow_mismatched_baseline"] = True
        params["allow_modified_init_boot"] = not bool(getattr(args, "strict_init_boot", False))
    if args.action in ("install", "reinstall"):
        params.update(account_user=args.account_user, account_password=args.account_password,
                      auto_login=not args.no_auto_login)
        if not plan["wifi"] and args.wifi_ssid:
            params.update(wifi_ssid=args.wifi_ssid, wifi_psk=args.wifi_psk or "")
            if getattr(args, "wifi_security", None):
                params["wifi_security"] = args.wifi_security
    if plan["wifi"]:
        ssid = args.wifi_ssid or (None if args.yes else input("Wi-Fi 名称  ").strip())
        if not ssid:
            raise ValueError("请通过 --wifi-ssid 指定网络")
        psk = args.wifi_psk
        if psk is None and not args.yes:
            psk = getpass.getpass("Wi-Fi 密码（开放网络留空）  ")
        tablet_setup.wifi_config(ssid, psk, security=getattr(args, "wifi_security", None))
        if args.action in ("install", "reinstall"):
            macos_seed.format_wifi_profile(ssid, psk, getattr(args, "wifi_security", None))
        params.update(wifi_ssid=ssid, wifi_psk=psk, proxy=args.tablet_proxy,
                      ipsw=args.ipsw, release_base=args.release_base)
        if getattr(args, "wifi_security", None):
            params["wifi_security"] = args.wifi_security
    # 两端复用同一份已校验的 PEM，避免传输主机路径或在下载期间反复读取公钥。
    signature = _bootstrap_signature_options(args)
    plan["signature_options"] = signature
    if args.mode in ("host-usb", "tablet-wifi") and args.action != "restore" and signature["require_signature"]:
        params.update(signature)
    digest, uploads = _cache_inputs(args, plan)
    plan["image_digest"] = digest
    if args.mode == "host-usb" and args.action in ("install", "reinstall"):
        params["root_uploads"] = {
            name: {"size": path.stat().st_size, "sha256": sha}
            for path, name, sha in uploads if name.endswith((".aea", ".raw.dmg"))
        }
        plan["root_uploads"] = params["root_uploads"]
        plan["apple_paths"] = {Path(name).name: path for path, name, _ in uploads if name.startswith("apple/")}
    extra_files = None
    if args.action != "restore":
        extra_files = _fetch_upstream_wcn7850(args.cache_dir, proxy=args.proxy) or None
    if extra_files:
        plan["extra_files"] = extra_files
    extra = prepare_encrypted_userdata_online(info, args, plan, adb=adb)
    if extra is None and not plan.get("android_backup"):
        standalone = args.mode in ("tablet-wizard", "tablet-wifi")
        if info["mode"] != "device" or args.action != "install" or (not plan["keep_android_data"] and not standalone):
            _log("[3/6] 当前模式无需执行 Android 在线预缩容，直接进入内存引导阶段。")
    plan.pop("extra_files", None)
    plan.pop("signature_options", None)
    plan.pop("root_uploads", None)
    plan.pop("apple_paths", None)
    mode_arg = "pad.host_usb=1" if args.mode == "host-usb" else None
    extra = " ".join(filter(None, (extra, _version_args(info), mode_arg))) or None
    if args.action == "install" and (args.mode == "tablet-wizard" or plan["wifi"]) and not plan.get("android_backup"):
        _log("本次没有电脑端原厂备份。继续前请确认另有独立备份，平板临时日志重启后失效。")
    _boot(args, plan, digest, adb, fastboot, extra_cmdline=extra, extra_files=extra_files)
    if args.mode == "tablet-wizard":
        _log("平板触控安装向导已启动，请在平板屏幕上完成容量分配与后续操作")
        return plan
    request = json.dumps(params, separators=(",", ":"))
    _log("  -> [连接 1/4] 正在等待平板内存系统加载驱动并枚举 USB 串口（通常约 1~2 分钟）...")
    with ExitStack() as conn_stack:
        detected_port_holder = {"port": None}

        def _on_port_detected(port_name: str) -> None:
            detected_port_holder["port"] = port_name

        with _ActivityHeartbeat("正在等待平板内存安装器 USB 串口上线"):
            try:
                accepts_status = False
                with suppress(TypeError, ValueError):
                    sig_p = inspect.signature(transport_factory).parameters
                    accepts_status = "on_status" in sig_p
                tf_kwargs = dict(transport=args.transport, port=args.port, serial=serial, timeout=180)
                if accepts_status:
                    tf_kwargs["on_status"] = _on_port_detected
                channel = conn_stack.enter_context(transport_factory(**tf_kwargs))
            except TimeoutError as exc:
                hint = _diagnose_installer_timeout(serial, fastboot)
                if hint:
                    raise TimeoutError(f"{exc}{hint}") from exc
                raise
        port_note = f" ({detected_port_holder['port']})" if detected_port_holder["port"] else ""
        _log(f"  -> [连接 2/4] 已打开平板 USB 传输通道{port_note}，正在发送协议握手 (ping)...")
        with _ActivityHeartbeat("正在等待平板安装服务响应握手"):
            prev_ping_to = channel._set_io_timeout(15.0) if hasattr(channel, "_set_io_timeout") else None
            try:
                pong = channel.command("ping")
            finally:
                if prev_ping_to is not None:
                    channel._set_io_timeout(prev_ping_to)
            if pong != "pong":
                raise ValueError("无法连接平板安装器")
        _log("  -> [连接 3/4] 协议握手通过，正在读取并核对平板实时硬件信息、槽位与 OTA 状态...")
        with _ActivityHeartbeat("正在读取平板实时硬件与分区状态"):
            live = json.loads(channel.command("info"))
        if (live.get("model") and live["model"] != plan["info"]["model"]) or not baseline.supported_soc(live.get("soc")):
            raise ValueError("平板型号或 SoC 与预检不一致")
        if live.get("serial") != serial:
            raise ValueError("连接的平板与预检设备不一致")
        if "current_slot" in live and baseline.normalize_slot(live["current_slot"]) != slot:
            raise ValueError("平板活动槽位与预检不一致")
        if live.get("ota_snapshot_unknown") and not (
                args.action in ("restore", "upgrade", "reinstall")
                and live.get("ota_unknown_reason") == "metadata_blank"):
            raise ValueError(baseline.OTA_UNKNOWN_MESSAGE)
        if live.get("ota_snapshot_pending"):
            raise ValueError(baseline.OTA_SNAPSHOT_MESSAGE)
        batt_disp = f"，实时电量 {live['battery_percent']}%" if live.get("battery_percent") is not None else ""
        _log(f"  -> [连接 4/4] 已连接平板内存安装器（序列号 {serial}，活动槽 {slot.upper()} 核验通过{batt_disp}）。")
        if plan["wifi"]:
            params["host_utc"] = int(time.time())
            _log("[5/6] 正在向平板交接 Wi-Fi 网络与安装配置...")
            channel.command("wifi-setup " + json.dumps(params, separators=(",", ":")))
            _log("[6/6] 平板已接手下载与安装")
            return plan
        stage = None
        busy_state = {"label": "平板正在处理事务", "start": time.monotonic(), "inline_width": 0}
        tty_out = _is_tty(sys.stdout)

        def _clear_busy_inline() -> None:
            if tty_out and busy_state["inline_width"] > 0:
                wipe = min(busy_state["inline_width"], _terminal_max_cols())
                sys.stdout.write("\r" + (" " * wipe) + "\r")
                sys.stdout.flush()
                busy_state["inline_width"] = 0

        def _set_busy_phase(label: str) -> None:
            _clear_busy_inline()
            busy_state["label"] = label
            busy_state["start"] = time.monotonic()

        def _on_busy() -> None:
            if not tty_out:
                return
            elapsed = time.monotonic() - busy_state["start"]
            limit = _terminal_max_cols()
            msg = _truncate_display(
                f"    [进行中] {busy_state['label']}（已用时 {_fmt_duration(elapsed)}，请勿断开 USB）...",
                limit,
            )
            cur_w = _display_width(msg)
            pad = " " * max(0, min(busy_state["inline_width"], limit) - cur_w)
            sys.stdout.write("\r" + msg + pad)
            sys.stdout.flush()
            busy_state["inline_width"] = cur_w

        try:
            _log("[5/6] 正在核对平板原厂恢复备份并通过 USB 推送系统安装载荷...")
            _log("  -> 平板端正在执行磁盘只读预检并生成原厂引导备份...")
            channel.on_busy = _on_busy
            _set_busy_phase("平板端只读预检与原厂备份生成中")
            channel.command("unlock-disk " + request)
            _clear_busy_inline()
            raw_stage = _export_recovery(channel, plan, args.action, serial, slot)

            def stage(name: str) -> None:
                raw_stage(name)
                _clear_busy_inline()
                desc = _STAGE_DESCRIPTIONS.get(name)
                if desc:
                    _log(f"  -> [平板状态] {desc}")
                    busy_state["label"] = desc
                    busy_state["start"] = time.monotonic()

            channel.on_stage = stage
            if uploads:
                total_files = len(uploads)
                total_bytes = sum(p.stat().st_size for p, _, _ in uploads)
                _log(f"  -> 开始通过 USB 向平板传输安装载荷（共 {total_files} 个文件，总计 {_fmt_bytes(total_bytes)}）...")
                announced_prelink = False
                for idx, (path, target, sha) in enumerate(uploads, 1):
                    is_window = target.endswith((".aea", ".raw.dmg"))
                    if is_window and not announced_prelink:
                        announced_prelink = True
                        _log("  -> 平板正在预链接内核并准备高速暂存卷（首次写入大镜像前约需 15~30 秒）...")
                        _set_busy_phase("平板端内核预链接与暂存卷准备中")
                    fsize = path.stat().st_size
                    if fsize >= (2 << 20):
                        with _CliProgressBar(f"[{idx}/{total_files}] 推送 {target}", fsize) as bar:
                            def _upload_prog(done_b: int, total_b: int, _bar=bar) -> None:
                                _clear_busy_inline()
                                _bar.update(done_b, total_b)

                            channel.on_progress = _upload_prog
                            try:
                                if is_window:
                                    channel.send_window(path, target, 0, sha)
                                else:
                                    channel.send_file(path, target, sha)
                            finally:
                                channel.on_progress = None
                    else:
                        if is_window:
                            channel.send_window(path, target, 0, sha)
                        else:
                            channel.send_file(path, target, sha)
                        _clear_busy_inline()
                        _log(f"  -> [{idx}/{total_files}] 已推送并校验 {target} ({_fmt_bytes(fsize)})")
                _log("  -> 全部安装文件已通过 USB 传输并通过平板端 SHA-256 校验。")
            if args.action != "restore":
                _log("[6/6] 平板正在组装写入 macOS 系统分区并提交双系统引导（请勿拔线或断电）...")
                params["host_utc"] = int(time.time())
                assemble_req = json.dumps(params, separators=(",", ":"))
                _set_busy_phase("平板正在解密写入根分区与初始化数据卷")
                channel.command("run-assemble " + assemble_req)
                _clear_busy_inline()
                _log("  -> 系统分区组装完成，正在提交双系统分区表与活动槽引导并执行回读校验...")
            else:
                _log("[6/6] 平板正在恢复原厂 Android 分区表与引导并执行回读校验（请勿拔线或断电）...")
            _set_busy_phase("平板正在提交分区表与引导镜像并回读校验")
            channel.command("run-apply " + json.dumps(params, separators=(",", ":")))
            _clear_busy_inline()
        except BaseException as primary:
            _clear_busy_inline()
            channel.on_progress = None
            channel.on_busy = None
            try:
                lock_resp = channel.command("lock-disk")
                if stage:
                    stage("session_closed_after_error")
            except Exception as cleanup:
                raise RuntimeError(f"{primary}，清理失败，须核实磁盘只读状态 {cleanup}") from primary
            post_info = None
            if isinstance(lock_resp, str) and lock_resp.strip().startswith("{"):
                with suppress(ValueError, TypeError):
                    parsed_lock = json.loads(lock_resp)
                    if isinstance(parsed_lock, dict) and (
                        "reboot_blocked" in parsed_lock or "install_pending" in parsed_lock or "disk_lock" in parsed_lock
                    ):
                        post_info = parsed_lock
            if post_info is None and isinstance(channel, (usb_transport.WindowsSerialTransport, usb_transport.PosixSerialTransport)):
                with suppress(Exception):
                    post_info = json.loads(channel.command("info"))
            safe_to_reboot = (
                isinstance(post_info, dict)
                and post_info.get("disk_lock") == "readonly"
                and isinstance(post_info.get("rollback_pending"), bool)
                and not post_info["rollback_pending"]
                and isinstance(post_info.get("install_pending"), bool)
                and not post_info["install_pending"]
                and isinstance(post_info.get("reboot_blocked"), bool)
                and not post_info["reboot_blocked"]
            )
            if not safe_to_reboot:
                if isinstance(post_info, dict) and post_info.get("fastboot_recovery_allowed") is True:
                    _log("  -> 提示：安装中止于暂存区阶段（分区表未改动且内置闪存已锁定只读），已阻止直接进入 Android；可安全切回 Fastboot 或重新运行清空重装 / 恢复原厂。")
                else:
                    _log("  -> 警告：平板当前处于紧急恢复保护态（回滚挂起 / 写盘未完结 / 磁盘只读未确认），已禁止自动重启；请保持供电与 USB 连接，切勿强制重启，先运行 export-undo 或核实分区表状态。")
            else:
                auto_rebooted = False
                reboot_failed = False
                if isinstance(channel, (usb_transport.WindowsSerialTransport, usb_transport.PosixSerialTransport)):
                    try:
                        channel.command("reboot normal")
                        auto_rebooted = True
                    except Exception:
                        reboot_failed = True
                if auto_rebooted:
                    _log("  -> 提示：平板内置闪存已锁定为只读保护状态，并已自动通知平板安全重启回到原厂系统。")
                elif reboot_failed:
                    _log("  -> 警告：平板内置闪存已锁定为只读保护状态，但自动重启命令未成功确认；请先核实平板状态后再决定是否重启。")
                else:
                    _log("  -> 提示：平板内置闪存已锁定为只读保护状态；若平板仍停留在内存安装环境，同时长按「电源键 + 音量上键」10~12 秒即可重启回到 Android。")
            raise
        else:
            channel.on_progress = None
            channel.on_busy = None
            channel.command("lock-disk")
            stage("complete")
            auto_rebooted = False
            if isinstance(channel, (usb_transport.WindowsSerialTransport, usb_transport.PosixSerialTransport)):
                with suppress(Exception):
                    channel.command("reboot normal")
                    auto_rebooted = True
    _log("========== 全部流程执行完毕 ==========")
    if auto_rebooted:
        _log("操作完成（内置闪存已重新锁定为只读保护状态，平板正在自动重启进入双系统引导）")
    else:
        _log("操作完成（内置闪存已重新锁定为只读保护状态，现在可重启平板进入双系统引导菜单）")
    return plan


_SSH_COMMON_OPTS = (
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=3",
)


def _validate_ssh_target(host: str, user: str, port: int) -> tuple[str, str, int]:
    host_clean = (host or "").strip()
    user_clean = (user or "").strip()
    if not host_clean or len(host_clean) > 253:
        raise ValueError(f"无效的平板主机名或 IP: {host!r}")
    if host_clean.startswith("[") or host_clean.endswith("]"):
        if not (host_clean.startswith("[") and host_clean.endswith("]")):
            raise ValueError(f"无效的平板主机名或 IP: {host!r}")
        inner = host_clean[1:-1]
        if not inner or not re.fullmatch(r"[0-9A-Fa-f:.]+(%[A-Za-z0-9._\-]+)?", inner):
            raise ValueError(f"无效的平板主机名或 IP: {host!r}")
        try:
            ipaddress.IPv6Address(inner)
        except ValueError as exc:
            raise ValueError(f"无效的平板主机名或 IP: {host!r}") from exc
        host_clean = inner
    elif ":" in host_clean:
        if not re.fullmatch(r"[0-9A-Fa-f:.]+(%[A-Za-z0-9._\-]+)?", host_clean):
            raise ValueError(f"无效的平板主机名或 IP: {host!r}")
        try:
            ipaddress.IPv6Address(host_clean)
        except ValueError as exc:
            raise ValueError(f"无效的平板主机名或 IP: {host!r}") from exc
    elif not re.fullmatch(r"[A-Za-z0-9._\-]+", host_clean) or host_clean.startswith("-"):
        raise ValueError(f"无效的平板主机名或 IP: {host!r}")
    if not user_clean or len(user_clean) > 64 or not re.fullmatch(r"[A-Za-z0-9._\-]+", user_clean) or user_clean.startswith("-"):
        raise ValueError(f"无效的 SSH 用户名: {user!r}")
    if type(port) is not int or not (1 <= port <= 65535):
        raise ValueError(f"无效的 SSH 端口号: {port!r}")
    return host_clean, user_clean, port


def _scp_remote_target(user: str, host: str) -> str:
    return f"{user}@[{host}]" if ":" in host else f"{user}@{host}"


def _cleanup_stale_installer_partials(rel_dir: Path) -> None:
    """安全清理共享缓存目录中非活跃遗留的 installer.img 断点文件，避免阻断 push-macos 在线发布目录校验。"""
    if not rel_dir.is_dir():
        return
    leftovers = (
        prebuilt.INSTALLER_NAME + ".partial",
        prebuilt.INSTALLER_NAME + ".chunks.partial",
        prebuilt.INSTALLER_NAME + ".partial.chunks.json",
    )
    for name in leftovers:
        cand = rel_dir / name
        if not cand.exists() and not cand.is_symlink():
            continue
        if cand.is_dir() and not cand.is_symlink():
            continue
        try:
            if os.name != "nt" and not cand.is_symlink():
                import fcntl
                with cand.open("r+b") as fh:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    cand.unlink(missing_ok=True)
            else:
                cand.unlink(missing_ok=True)
        except OSError:
            continue


def _prepare_online_release_dir(rel_dir: Path, stage: Path) -> Path:
    """若共享缓存目录仍存在其他进程占用的 installer.img 临时文件，构造仅含在线升级资产的洁净硬链接视图。"""
    _cleanup_stale_installer_partials(rel_dir)
    leftovers = (
        prebuilt.INSTALLER_NAME + ".partial",
        prebuilt.INSTALLER_NAME + ".chunks.partial",
        prebuilt.INSTALLER_NAME + ".partial.chunks.json",
    )
    if not any((rel_dir / name).exists() or (rel_dir / name).is_symlink() for name in leftovers):
        return rel_dir
    clean_dir = stage / "online-release"
    clean_dir.mkdir(parents=True, exist_ok=True)
    wanted = {
        prebuilt.SUMS_NAME,
        prebuilt.MANIFEST_NAME,
        prebuilt.SIGNATURE_NAME,
        *(prebuilt.ARCHIVE_NAMES[k] for k in ("boot", "kernel", "userland")),
    }
    for name in wanted:
        src = rel_dir / name
        if src.is_file() and not src.is_symlink():
            dst = clean_dir / name
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
    return clean_dir


_REMOTE_MOUNT_UNIXNU_SH = r"""
set -eu
has_five_payloads() {
  dir="$1"
  [ -d "$dir" ] && [ ! -L "$dir" ] || return 1
  for f in kernel.macho kernel.macho.gpuaddon kernel.macho.trustcache kernel.macho.adt kernel.macho.vroot; do
    [ -f "$dir/$f" ] && [ ! -L "$dir/$f" ] && [ -s "$dir/$f" ] || return 1
  done
  return 0
}

resolve_slot_layout() {
  slot="$1"
  [ -d "$slot" ] && [ ! -L "$slot" ] || return 1
  wants_flat=0
  if [ -f "$slot/unixnu.toml" ] && [ ! -L "$slot/unixnu.toml" ]; then
    if grep -Eq '^[[:space:]]*path[[:space:]]*=[[:space:]]*"(\./|/)*kernel\.macho"[[:space:]]*(#.*)?$' "$slot/unixnu.toml"; then
      wants_flat=1
    fi
  fi
  if [ "$wants_flat" = "1" ] && has_five_payloads "$slot"; then
    printf '.\n'
    return 0
  fi
  if has_five_payloads "$slot/Payloads"; then
    printf 'Payloads\n'
    return 0
  fi
  if has_five_payloads "$slot"; then
    printf '.\n'
    return 0
  fi
  return 1
}

find_boot_dev() {
  candidates=""
  for dev in $(/usr/sbin/diskutil list | awk '/UNIXNUPAD|unixnu-boot|unixnu_boot|OPD2404 Boot/ {print $NF}'); do
    case "$dev" in disk[0-9]*) candidates="$candidates $dev" ;; esac
  done
  for dev in $(/usr/sbin/diskutil list | awk '/DOS_FAT_32|Windows_FAT_32|MS-DOS|EFI/ {print $NF}'); do
    case "$dev" in disk[0-9]*) candidates="$candidates $dev" ;; esac
  done
  for dev in $(/usr/sbin/diskutil list | awk '/^\/dev\/disk[0-9]+/ {sub(/^\/dev\//, "", $1); print $1}'); do
    info_txt=$(/usr/sbin/diskutil info "$dev" 2>/dev/null || true)
    if printf '%s\n' "$info_txt" | grep -Eiq 'UNIXNUPAD|unixnu-boot|unixnu_boot|OPD2404 Boot|DOS_FAT_32|Windows_FAT_32|MS-DOS|FAT32|msdos|EFI'; then
      candidates="$candidates $dev"
    fi
  done

  seen=" "
  for dev in $candidates; do
    case "$dev" in
      disk[0-9]*)
        case "$seen" in *" $dev "*) continue ;; esac
        seen="$seen$dev "
        mnt=$(/usr/sbin/diskutil info "$dev" 2>/dev/null | sed -n 's/^[[:space:]]*Mount Point:[[:space:]]*//p' | head -n 1)
        mounted_here=0
        if [ -z "$mnt" ]; then
          /usr/sbin/diskutil mount "$dev" >/dev/null 2>&1 || continue
          mounted_here=1
          mnt=$(/usr/sbin/diskutil info "$dev" 2>/dev/null | sed -n 's/^[[:space:]]*Mount Point:[[:space:]]*//p' | head -n 1)
        fi
        if [ -n "$mnt" ] && [ ! -L "$mnt/EFI" ] && [ ! -L "$mnt/EFI/UniXNU" ]; then
          if pl_rel=$(resolve_slot_layout "$mnt/EFI/UniXNU"); then
            printf '%s\t%s\t%s\t%s\n' "$dev" "$mnt" "$mounted_here" "$pl_rel"
            return 0
          fi
        fi
        if [ "$mounted_here" = "1" ]; then
          /usr/sbin/diskutil unmount "$dev" >/dev/null 2>&1 || true
        fi
        ;;
    esac
  done
  return 1
}
"""


def execute_push_macos(args, *, confirm=input) -> dict:
    """电脑端直推运行中的平板 macOS 升级（通过 SSH/SCP，零平板 Python 依赖，免退回 Android）。"""
    import shlex
    from installer import macos_online_update

    host_clean, user_clean, port = _validate_ssh_target(args.host, args.user, args.port)
    cache_root = Path(args.cache_dir).expanduser().resolve()
    payload_dir = Path(args.payload_dir).expanduser().resolve() if getattr(args, "payload_dir", None) else None
    pub_keys = getattr(args, "public_keys", None) or None
    req_sig = bool(getattr(args, "require_signature", False))
    if req_sig or pub_keys:
        _load_validated_public_key_pems(pub_keys, require_signature=req_sig)
    if payload_dir is not None and req_sig:
        raise prebuilt.ComplianceError(
            "启用 --require-signature 强制验签时禁止使用未绑定已签名发布清单的裸 --payload-dir，"
            "请改用带签名清单的 --release-dir 或远端版本下载"
        )

    if payload_dir is not None:
        version = "local-payload"
        rel_dir = payload_dir
    elif args.release_dir:
        rel_dir = Path(args.release_dir).expanduser().resolve()
        local_manifest = prebuilt.verify_release_dir(
            rel_dir,
            audit=False,
            public_keys=pub_keys,
            require_signature=req_sig,
            online_update=True,
        )
        local_ver = local_manifest["version"]
        if args.version:
            want_ver = prebuilt._version(args.version)
            if local_ver != want_ver:
                raise ValueError(f"本地发布目录版本 ({local_ver}) 与指定的 --version ({want_ver}) 不一致")
            version = want_ver
        else:
            version = local_ver
    else:
        version = prebuilt._version(args.version) if args.version else prebuilt._version(None)
        rel_dir = cache_root / f"v{version}" / "release"

    plan = {
        "host": host_clean,
        "user": user_clean,
        "port": port,
        "version": version,
        "release_dir": str(rel_dir),
        "payload_dir": str(payload_dir) if payload_dir else None,
        "reboot": bool(args.reboot),
        "dry_run": bool(args.dry_run),
    }
    display_host = f"[{host_clean}]" if ":" in host_clean else host_clean
    prefix = "[预览] " if args.dry_run else ""
    _log(f"{prefix}将向运行中的 macOS（{user_clean}@{display_host}:{port}）直推升级 {version}")
    if payload_dir is not None:
        _log(f"  1. 校验本地已组装载荷目录 ({payload_dir})")
    else:
        _log("  1. 在电脑端校验或下载 boot / kernel / userland 发布包与明文 KernelCache")
        _log("  2. 通过 SSH 从平板拉回本机旧 ADT / 固件 / TrustCache / vroot 并在电脑端完成预链接组装")
    _log("  3. 通过 SCP 上传新版 EFI/UniXNU 载荷并由平板原生 diskutil/shasum 备份 EFI/PREV 后原子替换")
    if args.dry_run:
        return plan

    if not getattr(args, "yes", False):
        prompt = (
            f"确认向 {user_clean}@{display_host}:{port} 推送升级 {version}"
            + (" 并在完成后重启平板？[y/N] " if args.reboot else "？[y/N] ")
        )
        if confirm(prompt).strip().lower() not in ("y", "yes"):
            _log("已取消")
            plan["cancelled"] = True
            return plan

    ssh_bin = shutil.which("ssh")
    scp_bin = shutil.which("scp")
    if not ssh_bin or not scp_bin:
        raise RuntimeError("未检测到系统 ssh 或 scp 命令，无法执行局域网直推升级")

    remote_dir = f"/var/tmp/opd2404-push-{uuid4().hex[:12]}"
    remote_target = f"{user_clean}@{host_clean}"
    scp_target = _scp_remote_target(user_clean, host_clean)
    ssh_base = [ssh_bin, *_SSH_COMMON_OPTS, "-p", str(port)]
    scp_base = [scp_bin, *_SSH_COMMON_OPTS, "-P", str(port)]

    with tempfile.TemporaryDirectory(prefix="opd2404-push-") as tmp_str:
        stage = Path(tmp_str)
        push_files: dict[str, Path] = {}
        old_slot_hashes: dict[str, str] = {}
        target_flat = False

        if payload_dir is not None:
            _log(f"[1/3] 正在校验本地已组装载荷目录 ({payload_dir})...")
            cfg_path = payload_dir / "unixnu.toml"
            if not cfg_path.is_file() or cfg_path.is_symlink():
                raise ValueError("本地载荷目录缺少必需文件: unixnu.toml")
            cfg_text = cfg_path.read_bytes().decode("utf-8")
            prebuilt.audit_boot_config(cfg_text)
            entry_paths = macos_online_update._resolve_xnu_entry_paths(
                cfg_text,
                payload_dir,
                error_message="本地 --payload-dir 中 unixnu.toml 的 XNU 引导入口路径无效或不一致",
            )
            if entry_paths not in ({"Payloads/kernel.macho"}, {"kernel.macho"}):
                raise ValueError("本地 --payload-dir 中 unixnu.toml 的 XNU 引导入口路径无效或不一致")
            target_flat = (entry_paths == {"kernel.macho"})
            push_files["unixnu.toml"] = cfg_path
            if target_flat:
                src_payload_dir = payload_dir
            elif (payload_dir / "Payloads").is_dir() and not (payload_dir / "Payloads").is_symlink():
                src_payload_dir = payload_dir / "Payloads"
            else:
                src_payload_dir = payload_dir
            required_payloads = (
                "kernel.macho",
                "kernel.macho.gpuaddon",
                "kernel.macho.trustcache",
                "kernel.macho.adt",
            )
            for name in required_payloads:
                cand = src_payload_dir / name
                if not cand.is_file() or cand.is_symlink() or not cand.stat().st_size:
                    raise ValueError(f"本地载荷目录缺少与 unixnu.toml 布局匹配的必需文件: {name}")
                push_files[name] = cand
            vroot_cand = src_payload_dir / "kernel.macho.vroot"
            if vroot_cand.is_file() and not vroot_cand.is_symlink() and vroot_cand.stat().st_size:
                macos_online_update._verify_root_policy(vroot_cand, push_files["kernel.macho"])
                push_files["kernel.macho.vroot"] = vroot_cand
            else:
                _log("  -> 本地载荷目录未提供 kernel.macho.vroot，正在拉取平板现有根策略并校验与待推送内核的锚点匹配...")
                vroot_pull_dir = stage / "remote-vroot"
                vroot_pull_dir.mkdir(parents=True)
                vroot_pull_script = (
                    _REMOTE_MOUNT_UNIXNU_SH
                    + "\nDEV=\"\"\nDID_MNT=0\n"
                    + "cleanup() {\n"
                    + "  if [ \"$DID_MNT\" = \"1\" ] && [ -n \"$DEV\" ]; then\n"
                    + "    /usr/sbin/diskutil unmount \"$DEV\" >/dev/null 2>&1 || true\n"
                    + "  fi\n"
                    + "}\n"
                    + "trap 'exit 130' INT\ntrap 'exit 143' TERM\ntrap 'exit 129' HUP\ntrap cleanup EXIT\n"
                    + f"mkdir -p {shlex.quote(remote_dir + '/pull')}\n"
                    + "INFO=$(find_boot_dev)\n"
                    + "DEV=$(printf '%s' \"$INFO\" | cut -f1)\n"
                    + "MNT=$(printf '%s' \"$INFO\" | cut -f2)\n"
                    + "DID_MNT=$(printf '%s' \"$INFO\" | cut -f3)\n"
                    + "PL_REL=$(printf '%s' \"$INFO\" | cut -f4)\n"
                    + "SRC_DIR=\"$MNT/EFI/UniXNU\"\n"
                    + "if [ \"$PL_REL\" != \".\" ]; then SRC_DIR=\"$SRC_DIR/$PL_REL\"; fi\n"
                    + f"cp \"$SRC_DIR/kernel.macho.vroot\" {shlex.quote(remote_dir + '/pull/kernel.macho.vroot')}\n"
                )
                try:
                    subprocess.run(
                        [*ssh_base, remote_target, "sh -s"],
                        input=vroot_pull_script.encode("utf-8"),
                        timeout=60,
                        check=True,
                    )
                    remote_vroot = vroot_pull_dir / "kernel.macho.vroot"
                    subprocess.run(
                        [*scp_base, f"{scp_target}:{remote_dir}/pull/kernel.macho.vroot", str(remote_vroot)],
                        timeout=60,
                        check=True,
                    )
                except Exception as exc:
                    raise ValueError(
                        f"本地 --payload-dir 缺少 kernel.macho.vroot，且无法从平板获取现有根策略以校验内核锚点（{exc}），"
                        "请补全与目标 kernel.macho 配套的 kernel.macho.vroot 后重试"
                    ) from exc
                finally:
                    with suppress(subprocess.TimeoutExpired, OSError):
                        subprocess.run(
                            [*ssh_base, remote_target, f"rm -rf {shlex.quote(remote_dir)}"],
                            timeout=15,
                            check=False,
                        )
                try:
                    macos_online_update._verify_root_policy(remote_vroot, push_files["kernel.macho"])
                except Exception as exc:
                    raise ValueError(
                        f"本地 --payload-dir 缺少 kernel.macho.vroot，且平板现有根策略与待推送 kernel.macho 内核锚点不匹配（{exc}），"
                        "请补全与目标内核配套的 kernel.macho.vroot 后重试"
                    ) from exc
                push_files["kernel.macho.vroot"] = remote_vroot
                old_slot_hashes["kernel.macho.vroot"] = file_sha256(remote_vroot)
        else:
            if args.release_dir:
                _log(f"[1/4] 正在校验本地发布目录 ({rel_dir})...")
                verified_manifest = prebuilt.verify_release_dir(
                    rel_dir,
                    audit=True,
                    public_keys=pub_keys,
                    require_signature=req_sig,
                    online_update=True,
                )
                if verified_manifest["version"] != version:
                    raise ValueError(
                        f"本地发布目录版本 ({verified_manifest['version']}) 与指定的 --version ({version}) 不一致"
                    )
                effective_rel_dir = rel_dir
            else:
                _log(f"[1/4] 正在电脑端下载并校验 v{version} 发布包...")
                _cleanup_stale_installer_partials(rel_dir)
                prebuilt.download_release(
                    rel_dir,
                    version=version,
                    release_base=args.release_base,
                    assets=["boot", "kernel", "userland"],
                    proxy=args.proxy,
                    public_keys=pub_keys,
                    require_signature=req_sig,
                )
                effective_rel_dir = _prepare_online_release_dir(rel_dir, stage)
                prebuilt.verify_release_dir(
                    effective_rel_dir,
                    audit=True,
                    public_keys=pub_keys,
                    require_signature=req_sig,
                    online_update=True,
                )

            _log("[2/4] 正在电脑端准备明文 KernelCache 并从平板拉取旧引导本机资产...")
            # 由 apple_inputs.decode_kernelcache 统一选择解码器（含纯 Python LZFSE/LZVN）并校验摘要。
            try:
                kc_file = macos_online_update.ensure_decompressed_kernelcache(
                    cache_root / "apple",
                    explicit_path=args.kernelcache,
                    ipsw=args.ipsw,
                    proxy=args.proxy,
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, struct.error, EOFError) as exc:
                raise RuntimeError(
                    f"准备 KernelCache 失败（{exc}）。若遇到不支持的 LZFSE/LZVN 变体，"
                    "请先解压对应版本的 KernelCache，再用 --kernelcache <明文文件路径> "
                    "（Windows 脚本用 -Kernelcache <明文文件路径>）重试。仍会校验板级 SHA-256。"
                ) from exc
            pull_dir = stage / "prev-esp" / "EFI" / "UniXNU" / "Payloads"
            pull_dir.mkdir(parents=True)
            pull_script = (
                _REMOTE_MOUNT_UNIXNU_SH
                + "\nDEV=\"\"\nDID_MNT=0\n"
                + "cleanup() {\n"
                + "  if [ \"$DID_MNT\" = \"1\" ] && [ -n \"$DEV\" ]; then\n"
                + "    /usr/sbin/diskutil unmount \"$DEV\" >/dev/null 2>&1 || true\n"
                + "  fi\n"
                + "}\n"
                + "trap 'exit 130' INT\ntrap 'exit 143' TERM\ntrap 'exit 129' HUP\ntrap cleanup EXIT\n"
                + f"mkdir -p {shlex.quote(remote_dir + '/pull')}\n"
                + "INFO=$(find_boot_dev)\n"
                + "DEV=$(printf '%s' \"$INFO\" | cut -f1)\n"
                + "MNT=$(printf '%s' \"$INFO\" | cut -f2)\n"
                + "DID_MNT=$(printf '%s' \"$INFO\" | cut -f3)\n"
                + "PL_REL=$(printf '%s' \"$INFO\" | cut -f4)\n"
                + "SRC_DIR=\"$MNT/EFI/UniXNU\"\n"
                + "if [ \"$PL_REL\" != \".\" ]; then SRC_DIR=\"$SRC_DIR/$PL_REL\"; fi\n"
                + "for f in kernel.macho kernel.macho.adt kernel.macho.gpuaddon kernel.macho.trustcache kernel.macho.vroot; do\n"
                + f"  cp \"$SRC_DIR/$f\" {shlex.quote(remote_dir + '/pull')}/\"$f\"\n"
                + "done\n"
            )
            try:
                subprocess.run(
                    [*ssh_base, remote_target, "sh -s"],
                    input=pull_script.encode("utf-8"),
                    timeout=90,
                    check=True,
                )
                for fname in ("kernel.macho", "kernel.macho.adt", "kernel.macho.gpuaddon", "kernel.macho.trustcache", "kernel.macho.vroot"):
                    dst_pull = pull_dir / fname
                    subprocess.run(
                        [*scp_base, f"{scp_target}:{remote_dir}/pull/{fname}", str(dst_pull)],
                        timeout=180,
                        check=True,
                    )
                    old_slot_hashes[fname] = file_sha256(dst_pull)
            finally:
                with suppress(subprocess.TimeoutExpired, OSError):
                    subprocess.run(
                        [*ssh_base, remote_target, f"rm -rf {shlex.quote(remote_dir)}"],
                        timeout=15,
                        check=False,
                    )

            _log("[3/4] 正在电脑端预链接新版内核并组装本机专属引导载荷...")
            macos_online_update.perform_online_update(
                release_dir=effective_rel_dir,
                esp_dir=stage / "prev-esp",
                kernelcache_path=kc_file,
                cache_dir=cache_root / "online-stage",
                dry_run=False,
                public_keys=pub_keys,
                require_signature=req_sig,
            )
            built_root = stage / "prev-esp" / "EFI" / "UniXNU"
            built_cfg = (built_root / "unixnu.toml").read_bytes().decode("utf-8")
            prebuilt.audit_boot_config(built_cfg)
            built_paths = macos_online_update._resolve_xnu_entry_paths(
                built_cfg,
                built_root,
                error_message="新版 unixnu.toml 的 XNU 引导入口路径无效或不一致",
            )
            target_flat = (built_paths == {"kernel.macho"})
            built_payload_dir = built_root if target_flat else (built_root / "Payloads")
            push_files["unixnu.toml"] = built_root / "unixnu.toml"
            for name in ("kernel.macho", "kernel.macho.gpuaddon", "kernel.macho.trustcache", "kernel.macho.adt", "kernel.macho.vroot"):
                push_files[name] = built_payload_dir / name

        # 生成纯 LF 校验清单与平板端带共享锁、持锁旧槽复核、平铺兼容与统一逆向回滚的提交脚本
        upload_dir = stage / "upload"
        upload_dir.mkdir()
        sha_lines: list[str] = []
        for name, src in sorted(push_files.items()):
            dst = upload_dir / name
            shutil.copyfile(src, dst)
            sha_lines.append(f"{file_sha256(dst)}  {name}")
        (upload_dir / "SHA256SUMS").write_bytes(("\n".join(sha_lines) + "\n").encode("utf-8"))
        has_old_slot_sums = bool(old_slot_hashes)
        if has_old_slot_sums:
            old_lines = [f"{digest}  {name}" for name, digest in sorted(old_slot_hashes.items())]
            (upload_dir / "OLD_SLOT_SHA256SUMS").write_bytes(("\n".join(old_lines) + "\n").encode("utf-8"))

        apply_sh = (
            _REMOTE_MOUNT_UNIXNU_SH
            + f"\nUP={shlex.quote(remote_dir + '/upload')}\n"
            + f"TARGET_FLAT={'1' if target_flat else '0'}\n"
            + f"HAS_OLD_SLOT_SUMS={'1' if has_old_slot_sums else '0'}\n"
            + r"""
LOCK_DIR="/private/var/db/opd2404-update"
LOCK_FILE="$LOCK_DIR/.install.lock"
if [ "${1:-}" != "--locked" ]; then
  PY_RUNTIME="$LOCK_DIR/pyruntime"
  PY_FW_BIN="$PY_RUNTIME/Python.framework/Versions/Current/bin/python3"
  PY_BIN=""
  PY_USE_RUNTIME=0
  if [ -x "$PY_FW_BIN" ] && DYLD_FRAMEWORK_PATH="$PY_RUNTIME" DYLD_LIBRARY_PATH="$PY_RUNTIME/Python.framework/Versions/Current/lib" "$PY_FW_BIN" -c 'import fcntl' >/dev/null 2>&1; then
    PY_BIN="$PY_FW_BIN"
    PY_USE_RUNTIME=1
  else
    for cand in $(command -v python3 2>/dev/null || true) \
                /private/var/db/opd2404-update/python*/bin/python3 \
                /Library/Frameworks/Python.framework/Versions/*/bin/python3 \
                /usr/bin/python3; do
      if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c 'import fcntl' >/dev/null 2>&1; then
        PY_BIN="$cand"
        break
      fi
    done
  fi
  if [ -n "$PY_BIN" ]; then
    PY_LOCK_CODE='import errno, fcntl, os, sys
lock_file = sys.argv[1]
os.makedirs(os.path.dirname(lock_file), mode=0o700, exist_ok=True)
fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as exc:
    os.close(fd)
    if exc.errno in (errno.EACCES, errno.EAGAIN):
        sys.stderr.write("检测到其他在线更新事务正在进行（.install.lock 已占用），请稍后重试\n")
        sys.exit(2)
    raise
os.set_inheritable(fd, True)
child_env = dict(os.environ)
child_env.pop("DYLD_FRAMEWORK_PATH", None)
child_env.pop("DYLD_LIBRARY_PATH", None)
os.execve(sys.argv[2], sys.argv[2:], child_env)
'
    if [ "$PY_USE_RUNTIME" = "1" ]; then
      exec env DYLD_FRAMEWORK_PATH="$PY_RUNTIME" DYLD_LIBRARY_PATH="$PY_RUNTIME/Python.framework/Versions/Current/lib" "$PY_BIN" -c "$PY_LOCK_CODE" "$LOCK_FILE" /bin/sh "$0" --locked
    fi
    exec "$PY_BIN" -c "$PY_LOCK_CODE" "$LOCK_FILE" /bin/sh "$0" --locked
  fi
  if [ -x /usr/bin/perl ]; then
    mkdir -p "$LOCK_DIR"
    exec /usr/bin/perl -MFcntl=:flock,F_GETFD,F_SETFD,FD_CLOEXEC -e '
my $lock_file = shift @ARGV;
open(my $fh, ">>", $lock_file) or die "无法打开锁文件 $lock_file: $!\n";
if (!flock($fh, LOCK_EX | LOCK_NB)) {
    print STDERR "检测到其他在线更新事务正在进行（.install.lock 已占用），请稍后重试\n";
    exit 2;
}
my $flags = fcntl($fh, F_GETFD, 0);
if (defined $flags) {
    fcntl($fh, F_SETFD, $flags & ~FD_CLOEXEC) or die "无法保留锁句柄: $!\n";
}
exec @ARGV or die "exec 失败: $!\n";
' "$LOCK_FILE" /bin/sh "$0" --locked
  fi
  echo "警告：未检测到可用 Python 或 Perl flock 环境，已中止并发不安全的写盘" >&2
  exit 1
fi

(cd "$UP" && /usr/bin/shasum -a 256 -c SHA256SUMS)
INFO=$(find_boot_dev)
DEV=$(printf '%s' "$INFO" | cut -f1)
MNT=$(printf '%s' "$INFO" | cut -f2)
DID_MNT=$(printf '%s' "$INFO" | cut -f3)

COMMIT_OK=0
IN_CLEANUP=0
SWAPPING=0
INSTALLING_FLAT_COMPAT=0
HAD_PREV=0
MOVED_CUR=0
MOVED_NEW=0
MOVED_ORPHAN_PL=0
ADDED_FLAT_COMPAT=0
NEW_DIR=""
RETIRE_DIR=""
COMPAT_STAGE=""
ORPHAN_PREV_PL=""
OLD_BACKUP_SUMS=""
OLD_IS_FLAT=0
OLD_SRC_DIR=""

verify_dir_sums() {
  base_dir="$1"
  sums_file="$2"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    want_sha=$(printf '%s' "$line" | awk '{print $1}')
    fname=$(printf '%s' "$line" | awk '{print $2}')
    target="$base_dir/$fname"
    if [ ! -f "$target" ] || [ -L "$target" ]; then
      echo "回读校验缺少文件: $target" >&2
      return 1
    fi
    got_sha=$(/usr/bin/shasum -a 256 "$target" | awk '{print $1}')
    if [ "$got_sha" != "$want_sha" ]; then
      echo "回读校验 SHA-256 不匹配: $target" >&2
      return 1
    fi
  done < "$sums_file"
  return 0
}

verify_tree_hashes() {
  tree_root="$1"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    want_sha=$(printf '%s' "$line" | awk '{print $1}')
    fname=$(printf '%s' "$line" | awk '{print $2}')
    if [ "$fname" = "unixnu.toml" ] || [ "$TARGET_FLAT" = "1" ]; then
      target="$tree_root/$fname"
    else
      target="$tree_root/Payloads/$fname"
    fi
    if [ ! -f "$target" ] || [ -L "$target" ]; then
      echo "回读校验缺少文件: $fname" >&2
      return 1
    fi
    got_sha=$(/usr/bin/shasum -a 256 "$target" | awk '{print $1}')
    if [ "$got_sha" != "$want_sha" ]; then
      echo "回读校验 SHA-256 不匹配: $fname" >&2
      return 1
    fi
  done < "$UP/SHA256SUMS"
  return 0
}

verify_old_slot_restored() {
  [ -n "$OLD_BACKUP_SUMS" ] && [ -f "$OLD_BACKUP_SUMS" ] || return 0
  if [ "$OLD_IS_FLAT" = "1" ]; then
    restore_dir="$MNT/EFI/UniXNU"
  else
    restore_dir="$MNT/EFI/UniXNU/Payloads"
  fi
  verify_dir_sums "$restore_dir" "$OLD_BACKUP_SUMS"
}

sync_rollback_flags_from_disk() {
  if [ "$SWAPPING" = "1" ]; then
    if [ -n "$RETIRE_DIR" ] && [ -d "$RETIRE_DIR" ]; then
      HAD_PREV=1
    fi
    if [ -n "$NEW_DIR" ] && [ ! -e "$NEW_DIR" ] && [ -d "$MNT/EFI/UniXNU" ] && [ -d "$MNT/EFI/PREV/UniXNU" ]; then
      MOVED_NEW=1
      MOVED_CUR=1
    elif [ ! -d "$MNT/EFI/UniXNU" ] && [ ! -e "$MNT/EFI/UniXNU" ] && [ -d "$MNT/EFI/PREV/UniXNU" ]; then
      MOVED_CUR=1
    fi
  fi
  if [ -n "$ORPHAN_PREV_PL" ] && { [ -e "$ORPHAN_PREV_PL" ] || [ -L "$ORPHAN_PREV_PL" ]; }; then
    MOVED_ORPHAN_PL=1
  fi
  if [ "$INSTALLING_FLAT_COMPAT" = "1" ] && [ -n "$COMPAT_STAGE" ] && [ ! -e "$COMPAT_STAGE" ]; then
    if [ "$MOVED_CUR" = "0" ] && [ -d "$MNT/EFI/UniXNU/Payloads" ]; then
      ADDED_FLAT_COMPAT=1
    elif [ "$MOVED_CUR" = "1" ] && [ -d "$MNT/EFI/PREV/UniXNU/Payloads" ]; then
      ADDED_FLAT_COMPAT=1
    fi
  fi
}

rollback_swap() {
  rb_fail=0
  if [ "$MOVED_NEW" = "1" ] && [ -d "$MNT/EFI/UniXNU" ] && [ -n "$NEW_DIR" ] && [ ! -e "$NEW_DIR" ]; then
    if mv "$MNT/EFI/UniXNU" "$NEW_DIR"; then
      MOVED_NEW=0
    else
      rb_fail=1
    fi
  fi
  if [ "$MOVED_CUR" = "1" ] && [ -d "$MNT/EFI/PREV/UniXNU" ] && [ ! -e "$MNT/EFI/UniXNU" ]; then
    if mv "$MNT/EFI/PREV/UniXNU" "$MNT/EFI/UniXNU"; then
      MOVED_CUR=0
    else
      rb_fail=1
    fi
  fi
  if [ "$HAD_PREV" = "1" ] && [ -n "$RETIRE_DIR" ] && [ -d "$RETIRE_DIR" ] && [ ! -e "$MNT/EFI/PREV/UniXNU" ]; then
    if mv "$RETIRE_DIR" "$MNT/EFI/PREV/UniXNU"; then
      HAD_PREV=0
    else
      rb_fail=1
    fi
  fi
  if [ "$ADDED_FLAT_COMPAT" = "1" ] && [ "$MOVED_CUR" = "0" ] && { [ -e "$MNT/EFI/UniXNU/Payloads" ] || [ -L "$MNT/EFI/UniXNU/Payloads" ]; }; then
    if rm -rf "$MNT/EFI/UniXNU/Payloads"; then
      ADDED_FLAT_COMPAT=0
    else
      rb_fail=1
    fi
  fi
  if [ "$MOVED_ORPHAN_PL" = "1" ] && [ "$MOVED_CUR" = "0" ] && [ -n "$ORPHAN_PREV_PL" ] && { [ -e "$ORPHAN_PREV_PL" ] || [ -L "$ORPHAN_PREV_PL" ]; } && [ ! -e "$MNT/EFI/UniXNU/Payloads" ] && [ ! -L "$MNT/EFI/UniXNU/Payloads" ]; then
    if mv "$ORPHAN_PREV_PL" "$MNT/EFI/UniXNU/Payloads"; then
      MOVED_ORPHAN_PL=0
    else
      rb_fail=1
    fi
  fi
  /bin/sync || true
  if ! verify_old_slot_restored; then
    echo "警告：逆向回滚后旧槽 EFI/UniXNU 回读校验未通过，请勿重启并检查启动分区" >&2
    rb_fail=1
  fi
  return $rb_fail
}

cleanup() {
  rc=$?
  if [ "$IN_CLEANUP" = "1" ]; then
    return
  fi
  IN_CLEANUP=1
  set +e
  if [ "$COMMIT_OK" != "1" ]; then
    sync_rollback_flags_from_disk
    if [ "$MOVED_NEW" = "1" ] || [ "$MOVED_CUR" = "1" ] || [ "$HAD_PREV" = "1" ] || [ "$ADDED_FLAT_COMPAT" = "1" ] || [ "$MOVED_ORPHAN_PL" = "1" ]; then
      if ! rollback_swap; then
        [ "$rc" = "0" ] && rc=1
      fi
    fi
    if [ -n "$NEW_DIR" ] && [ -e "$NEW_DIR" ]; then
      rm -rf "$NEW_DIR"
    fi
    if [ -n "$COMPAT_STAGE" ] && [ -e "$COMPAT_STAGE" ]; then
      rm -rf "$COMPAT_STAGE"
    fi
  fi
  if [ "$DID_MNT" = "1" ] && [ -n "$DEV" ]; then
    /usr/sbin/diskutil unmount "$DEV" >/dev/null 2>&1 || true
  fi
  exit $rc
}
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
trap cleanup EXIT

if [ -L "$MNT/EFI" ] || [ -L "$MNT/EFI/UniXNU" ] || [ ! -d "$MNT/EFI/UniXNU" ]; then
  echo "当前启动分区 EFI/UniXNU 缺失或为符号链接，已中止" >&2
  exit 1
fi

if OLD_REL=$(resolve_slot_layout "$MNT/EFI/UniXNU"); then
  if [ "$OLD_REL" = "." ]; then
    OLD_SRC_DIR="$MNT/EFI/UniXNU"
    OLD_IS_FLAT=1
  else
    OLD_SRC_DIR="$MNT/EFI/UniXNU/$OLD_REL"
    OLD_IS_FLAT=0
  fi
else
  echo "当前启动分区 EFI/UniXNU 缺少完整旧五载荷，已中止覆盖" >&2
  exit 1
fi

if [ "$HAS_OLD_SLOT_SUMS" = "1" ]; then
  if ! verify_dir_sums "$OLD_SRC_DIR" "$UP/OLD_SLOT_SHA256SUMS"; then
    echo "持锁复核失败：旧槽位载荷在准备期间已发生变化，已中止覆盖" >&2
    exit 1
  fi
fi

OLD_BACKUP_SUMS="$UP/.old-live.sha256"
: > "$OLD_BACKUP_SUMS"
for f in kernel.macho kernel.macho.gpuaddon kernel.macho.trustcache kernel.macho.adt kernel.macho.vroot; do
  old_sha=$(/usr/bin/shasum -a 256 "$OLD_SRC_DIR/$f" | awk '{print $1}')
  printf '%s  %s\n' "$old_sha" "$f" >> "$OLD_BACKUP_SUMS"
done

NEW_DIR="$MNT/EFI/.UniXNU.new.$$"
rm -rf "$NEW_DIR"
if [ "$TARGET_FLAT" = "1" ]; then
  mkdir -p "$NEW_DIR"
  DST_PL="$NEW_DIR"
else
  mkdir -p "$NEW_DIR/Payloads"
  DST_PL="$NEW_DIR/Payloads"
fi
cp "$UP/unixnu.toml" "$NEW_DIR/unixnu.toml"
for f in kernel.macho kernel.macho.gpuaddon kernel.macho.trustcache kernel.macho.adt kernel.macho.vroot; do
  if [ ! -f "$UP/$f" ]; then
    echo "上传目录缺少必需载荷: $f" >&2
    exit 1
  fi
  cp "$UP/$f" "$DST_PL/$f"
done
if [ -d "$MNT/EFI/UniXNU/Resources" ] && [ ! -L "$MNT/EFI/UniXNU/Resources" ]; then
  cp -R "$MNT/EFI/UniXNU/Resources" "$NEW_DIR/Resources"
fi
/bin/sync
verify_tree_hashes "$NEW_DIR"

if [ "$OLD_IS_FLAT" = "1" ]; then
  COMPAT_STAGE="$MNT/EFI/.UniXNU.prevcompat.$$"
  rm -rf "$COMPAT_STAGE"
  mkdir -p "$COMPAT_STAGE"
  for f in kernel.macho kernel.macho.gpuaddon kernel.macho.trustcache kernel.macho.adt kernel.macho.vroot; do
    cp "$OLD_SRC_DIR/$f" "$COMPAT_STAGE/$f"
  done
  /bin/sync
  verify_dir_sums "$COMPAT_STAGE" "$OLD_BACKUP_SUMS"
  if [ -e "$MNT/EFI/UniXNU/Payloads" ] || [ -L "$MNT/EFI/UniXNU/Payloads" ]; then
    ORPHAN_PREV_PL="$MNT/EFI/.UniXNU.orphanpl.$$"
    rm -rf "$ORPHAN_PREV_PL"
    mv "$MNT/EFI/UniXNU/Payloads" "$ORPHAN_PREV_PL"
    MOVED_ORPHAN_PL=1
  fi
  INSTALLING_FLAT_COMPAT=1
  mv "$COMPAT_STAGE" "$MNT/EFI/UniXNU/Payloads"
  ADDED_FLAT_COMPAT=1
fi

mkdir -p "$MNT/EFI/PREV"
RETIRE_DIR="$MNT/EFI/PREV/.UniXNU.retire.$$"
rm -rf "$RETIRE_DIR"
SWAPPING=1
if [ -d "$MNT/EFI/PREV/UniXNU" ]; then
  mv "$MNT/EFI/PREV/UniXNU" "$RETIRE_DIR"
  HAD_PREV=1
fi
mv "$MNT/EFI/UniXNU" "$MNT/EFI/PREV/UniXNU"
MOVED_CUR=1
mv "$NEW_DIR" "$MNT/EFI/UniXNU"
MOVED_NEW=1
/bin/sync

verify_tree_hashes "$MNT/EFI/UniXNU"
verify_dir_sums "$MNT/EFI/PREV/UniXNU/Payloads" "$OLD_BACKUP_SUMS"
COMMIT_OK=1

if [ "$HAD_PREV" = "1" ] && [ -d "$RETIRE_DIR" ]; then
  rm -rf "$RETIRE_DIR"
fi
if [ "$MOVED_ORPHAN_PL" = "1" ] && [ -n "$ORPHAN_PREV_PL" ] && { [ -e "$ORPHAN_PREV_PL" ] || [ -L "$ORPHAN_PREV_PL" ]; }; then
  rm -rf "$ORPHAN_PREV_PL"
fi
/bin/sync
if [ -x /private/var/ngpu/bin/boot-switch ]; then
  /private/var/ngpu/bin/boot-switch clear-attempts >/dev/null 2>&1 || true
fi
echo "OPD2404_PUSH_MACOS_OK"
"""
        )
        apply_path = stage / "apply.sh"
        apply_path.write_bytes(apply_sh.encode("utf-8"))

        _log(f"正在通过 SCP 上传新版引导载荷至平板 {scp_target}:{remote_dir} ...")
        subprocess.run([*ssh_base, remote_target, f"mkdir -p {shlex.quote(remote_dir)}"], timeout=30, check=True)
        reboot_triggered = False
        try:
            subprocess.run(
                [*scp_base, "-r", str(upload_dir), str(apply_path), f"{scp_target}:{remote_dir}/"],
                timeout=300,
                check=True,
            )
            _log("正在平板端校验 SHA-256、备份 EFI/PREV 并原子替换 EFI/UniXNU（若分区或锁目录不可写或需重启将请求管理员密码）...")
            probe_writable_sh = (
                _REMOTE_MOUNT_UNIXNU_SH
                + "\nDEV=\"\"\nDID_MNT=0\n"
                + "cleanup() {\n"
                + "  if [ \"$DID_MNT\" = \"1\" ] && [ -n \"$DEV\" ]; then\n"
                + "    /usr/sbin/diskutil unmount \"$DEV\" >/dev/null 2>&1 || true\n"
                + "  fi\n"
                + "}\n"
                + "trap cleanup EXIT\n"
                + "INFO=$(find_boot_dev)\n"
                + "DEV=$(printf '%s' \"$INFO\" | cut -f1)\n"
                + "MNT=$(printf '%s' \"$INFO\" | cut -f2)\n"
                + "DID_MNT=$(printf '%s' \"$INFO\" | cut -f3)\n"
                + "W=0\n"
                + "LOCK_DIR=/private/var/db/opd2404-update\n"
                + "LOCK_OK=0\n"
                + "if [ -e \"$LOCK_DIR/.install.lock\" ]; then\n"
                + "  if [ -w \"$LOCK_DIR/.install.lock\" ]; then LOCK_OK=1; fi\n"
                + "elif [ -d \"$LOCK_DIR\" ] && [ -w \"$LOCK_DIR\" ]; then\n"
                + "  LOCK_OK=1\n"
                + "fi\n"
                + "if [ \"$LOCK_OK\" = \"1\" ] && [ -w \"$MNT/EFI\" ] && [ -w \"$MNT/EFI/UniXNU\" ]; then W=1; fi\n"
                + "echo \"WRITABLE=$W\"\n"
            )
            probe_res = subprocess.run(
                [*ssh_base, remote_target, "sh -s"],
                input=probe_writable_sh.encode("utf-8"),
                capture_output=True,
                timeout=30,
                check=False,
            )
            probe_stdout = (probe_res.stdout or b"").decode("utf-8", errors="replace")
            direct_writable = (probe_res.returncode == 0 and "WRITABLE=1" in probe_stdout)
            apply_remote = shlex.quote(remote_dir + "/apply.sh")
            cleanup_remote = f"rm -rf {shlex.quote(remote_dir)}"
            if direct_writable and not args.reboot:
                subprocess.run([*ssh_base, remote_target, f"/bin/sh {apply_remote}"], timeout=300, check=True)
            elif direct_writable and args.reboot:
                subprocess.run(
                    [*ssh_base, "-t", remote_target, f"/bin/sh {apply_remote} && {cleanup_remote} && sudo /sbin/shutdown -r now"],
                    timeout=300,
                    check=True,
                )
                reboot_triggered = True
            else:
                remote_cmd = f"sudo /bin/sh {apply_remote}"
                if args.reboot:
                    remote_cmd += f" && {cleanup_remote} && sudo /sbin/shutdown -r now"
                subprocess.run([*ssh_base, "-t", remote_target, remote_cmd], timeout=300, check=True)
                if args.reboot:
                    reboot_triggered = True
        finally:
            if not reboot_triggered:
                with suppress(subprocess.TimeoutExpired, OSError):
                    subprocess.run(
                        [*ssh_base, remote_target, f"rm -rf {shlex.quote(remote_dir)}"],
                        timeout=15,
                        check=False,
                    )

    _log("局域网直推 macOS 在线升级已完成！")
    return plan


def execute_logs_macos(args) -> dict:
    """通过 SSH 一键采集运行中平板 macOS 的系统日志与硬件遥测状态。"""
    import shlex

    host_clean, user_clean, port = _validate_ssh_target(args.host, args.user, args.port)
    minutes = max(1, min(int(args.minutes), 180))
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise RuntimeError("未检测到系统 ssh 命令，无法读取平板 macOS 日志")

    predicate = args.predicate or (
        'process == "PadCompanion" OR process == "pad-osk" OR process == "PadTouchKeyboard" '
        'OR process == "pad-rotated" OR process == "akd" OR process == "storeaccountd" '
        'OR subsystem == "com.apple.syspolicy" OR eventMessage CONTAINS "opd2404"'
    )
    remote_parts = []
    if args.sysctl:
        remote_parts.append("sysctl -a 2>/dev/null | grep -E '^(hw\\.opd2404_|kern\\.osversion|hw\\.model)' || true")
    log_pipeline = (
        f"/usr/bin/log show --last {minutes}m --style compact --predicate {shlex.quote(predicate)} "
        f"| tail -n {int(args.lines)}"
    )
    remote_parts.append(f"/bin/bash -o pipefail -c {shlex.quote(log_pipeline)}")
    remote_cmd = " ; echo '=== MACOS LOGS ===' ; ".join(remote_parts)
    subprocess.run(
        [ssh_bin, *_SSH_COMMON_OPTS, "-p", str(port), f"{user_clean}@{host_clean}", remote_cmd],
        timeout=60,
        check=True,
    )
    return {"host": host_clean, "user": user_clean, "port": port, "minutes": minutes}


def parser():
    root = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    root.add_argument("--serial", help="USB 序列号")
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, help_text, aliases=()):
        sub = commands.add_parser(name, aliases=aliases, help=help_text, allow_abbrev=False)
        sub.set_defaults(command=name)
        sub.add_argument("--serial", default=argparse.SUPPRESS, help="USB 序列号")
        return sub

    _bootstrap_options(command("bootstrap", "临时启动平板安装器"))
    push_mac = command("push-macos", "通过局域网 SSH 直推升级运行中的平板 macOS（免退回 Android）")
    push_mac.add_argument("--host", required=True, help="平板 macOS 的局域网 IP 或主机名")
    push_mac.add_argument("--user", default="pad", help="平板 macOS SSH 登录用户名（默认 pad）")
    push_mac.add_argument("--port", type=int, default=22, help="SSH 端口（默认 22）")
    push_mac.add_argument("--version", help="目标发布版本号")
    push_mac.add_argument("--release-dir", type=Path, help="使用已校验的本地发布目录")
    push_mac.add_argument("--payload-dir", type=Path, help="直接推送已组装的本地引导载荷目录（kernel.macho/gpuaddon/trustcache/adt/unixnu.toml）")
    push_mac.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE, help="发布包基址")
    push_mac.add_argument("--kernelcache", type=Path, help="指定本地 KernelCache，提供与板级摘要匹配的明文文件可跳过解压")
    push_mac.add_argument("--ipsw", default=layout.BOARD["ipsw"]["url"], help="IPSW URL 或本地文件路径")
    push_mac.add_argument("--proxy", help="电脑端下载代理")
    push_mac.add_argument("--cache-dir", type=Path, default=Path(".cache/pad-installer"), help="本地缓存目录")
    push_mac.add_argument("--reboot", action="store_true", help="升级完成后自动重启平板")
    push_mac.add_argument("--dry-run", action="store_true", help="仅校验参数并预览，不连接平板")
    push_mac.add_argument("--yes", action="store_true", help="跳过确认直接执行")
    push_mac.add_argument("--public-key", action="append", type=Path, dest="public_keys",
                          help="受信 Ed25519 公钥 PEM 路径（可重复指定）")
    push_mac.add_argument("--require-signature", action="store_true",
                          help="强制要求并校验发布清单 Ed25519 签名")
    logs_mac = command("logs-macos", "通过局域网 SSH 一键采集运行中平板 macOS 的实时日志与硬件状态")
    logs_mac.add_argument("--host", required=True, help="平板 macOS 的局域网 IP 或主机名")
    logs_mac.add_argument("--user", default="pad", help="平板 macOS SSH 登录用户名（默认 pad）")
    logs_mac.add_argument("--port", type=int, default=22, help="SSH 端口（默认 22）")
    logs_mac.add_argument("--minutes", type=int, default=10, help="回溯最近多少分钟日志（默认 10）")
    logs_mac.add_argument("--lines", type=int, default=200, help="最多输出日志行数（默认 200）")
    logs_mac.add_argument("--predicate", help="自定义 log show --predicate 过滤条件")
    logs_mac.add_argument("--sysctl", action="store_true", default=True, help="同时采集 hw.opd2404_* 硬件遥测状态")
    undo = command("export-undo", "通过 USB 导出挂起事务的升级备份，核实后解除备份保留限制")
    dest = undo.add_mutually_exclusive_group(required=True)
    dest.add_argument("directory", type=Path, nargs="?", help="备份目录，可继续相同事务")
    dest.add_argument("--output", type=Path, help="指定备份目录")
    undo.add_argument("--transport", choices=("auto", "serial", "adb"), default="serial")
    undo.add_argument("--port", help="安装器串口")
    command("inspect", "只读检查设备", ["status"])
    baseline = command("baseline-check", "检查原厂系统基线与降级风险")
    baseline.add_argument("package_path", nargs="?", type=Path, help="官方全量包 payload.bin 或解包镜像目录")
    baseline.add_argument("--package", "--ota", dest="package", type=Path, help="官方全量包 payload.bin 或解包镜像目录")
    switch = command("switch", "设置下次启动目标")
    switch.add_argument("target", choices=["android", "macos", "menu", "fastboot"])
    switch.add_argument("--no-reboot", action="store_true", help="仅设置目标")
    install = command("install", "安装 macOS")
    preview = command("plan", "只读预览安装布局")
    update = command("update", "更新启动文件", ["upgrade"])
    restore = command("restore-android", "恢复 Android", ["restore"])
    recover = command("recover-gpt", "核对 USB 外置事务并完成中断的 GPT 切换")
    recover.add_argument("--backup", required=True, type=Path, help="包含 transaction.json 的 USB 备份目录")
    recover.add_argument("--execute", action="store_true", help="只提交匹配的 GPT，默认只读预览")
    for sub in (install, update, restore, preview):
        sub.add_argument("--work", type=Path, default=Path("out/install"), help="事务目录")
        if sub is not preview:
            sub.add_argument("--execute", action="store_true", help="执行操作，默认只读预览")
    preview.set_defaults(command="install", execute=False)
    capacity = preview.add_mutually_exclusive_group()
    capacity.add_argument("--macos-gib", type=int)
    capacity.add_argument("--android-gib", type=int)
    for sub in (install, update):
        sub.add_argument("--esp-image", type=Path, help="1 GiB FAT32 启动镜像")
        sub.add_argument("--stage0", type=Path)
        sub.add_argument("--uefi", type=Path)
    sizes = install.add_mutually_exclusive_group()
    sizes.add_argument("--macos-gib", type=int, help="macOS 四个分区合计容量")
    sizes.add_argument("--android-gib", type=int, help="Android 用户数据容量")
    mode = install.add_mutually_exclusive_group()
    mode.add_argument("--erase-userdata", action="store_true", help="清除 Android 数据")
    mode.add_argument("--keep-android-data", action="store_true", help="缩小 F2FS")
    install.add_argument("--f2fs-shrink", type=Path, help="Recovery 缩容工具")
    install.add_argument("--stock-boot-backup", type=Path)
    install.add_argument("--boot-mode", choices=["stage0", "tethered"], default="stage0")
    install.add_argument("--root-image", type=Path)
    install.add_argument("--data-image", type=Path)
    update.add_argument("--update-boot", "--update-boot-a", action="store_true", help="重新生成并更新活动槽位的 boot")
    update.add_argument("--backup", type=Path, help="含 manifest.json 的原厂备份目录")
    update.add_argument("--boot-image", type=Path, help="更新为指定的挂接镜像")
    restore.add_argument("--backup", required=True, type=Path, help="含 manifest.json 的原厂备份目录")
    restore.add_argument("--erase-userdata", action="store_true", help="清除 Android 数据")
    restore.add_argument("--allow-modified-init-boot", action="store_true",
                         help="当原厂 boot 与 vendor_boot 完全匹配时，放行已被 Magisk/Root 改写的 init_boot 恢复")
    restore.add_argument("--allow-mismatched-baseline", action="store_true",
                         help="仅用于明确核实兼容性的手动恢复，允许引导三件套和版本不匹配，仍严格检查 GPT")
    return root


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args(argv)
    try:
        if args.command == "bootstrap":
            execute_bootstrap(args)
            return 0
        if args.command == "push-macos":
            execute_push_macos(args)
            return 0
        if args.command == "logs-macos":
            execute_logs_macos(args)
            return 0
        if args.command == "export-undo":
            if not args.serial:
                raise ValueError("请用 --serial 指定待导出平板的序列号")
            with host_device_lock(args.serial), usb_transport.open_tablet_transport(
                args.transport, args.port, args.serial
            ) as channel:
                export_undo(channel, args.directory or args.output, args.serial)
            return 0
        t = executor.HostTransport(args.serial, getattr(args, "f2fs_shrink", None))
        if args.command == "inspect":
            executor.cmd_inspect(t)
        elif args.command == "baseline-check":
            result = executor.cmd_baseline_check(t, args.package or args.package_path)
            return 0 if result.ready else 2
        elif args.command == "switch":
            with host_device_lock(t.serial):
                executor.cmd_switch(t, args.target, args.no_reboot)
        else:
            actions = {"recover-gpt": executor.cmd_recover_gpt, "install": executor.cmd_install, "update": executor.cmd_update,
                       "restore-android": executor.cmd_restore_android}
            with host_device_lock(t.serial):
                actions[args.command](t, args)
    except subprocess.SubprocessError as exc:
        print("外部命令执行失败", exc.cmd[0], file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, struct.error, zlib.error,
            EOFError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
