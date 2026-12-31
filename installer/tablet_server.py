# SPDX-License-Identifier: BSD-2-Clause-Patent
"""USB 安装服务。协议流与子进程日志分开，单会话串行执行事务。"""

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zlib

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import boot_slot
from installer.usb_transport import CHUNK, SERIAL_ARQ_RETRIES, SERIAL_DL_FRAME_MAX, SERIAL_FLOW_WINDOW, _write


def heartbeat():
    try:
        Path("/run/installer-active").write_text(f"{int(time.monotonic())}\n")
    except OSError:
        pass


@contextmanager
def _destination(path, offset, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    if offset is None:
        if path.exists() and not path.is_file():
            raise ValueError("整文件接收仅允许普通文件")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                yield out
                out.close()
                tmp.replace(path)
            finally:
                out.close()
                tmp.unlink(missing_ok=True)
    else:
        if offset < 0 or not (path.is_file() or path.is_block_device()):
            raise ValueError("窗口目标无效")
        with path.open("r+b") as out:
            if offset + size > out.seek(0, os.SEEK_END):
                raise ValueError("窗口超出目标容量")
            out.seek(offset)
            yield out


RECEIVE_IDLE_TIMEOUT = 300.0


class _TtyReader(io.RawIOBase):
    """在底层裸描述符按需执行 select 空闲超时，避免上层 BufferedReader 已预读缓冲时误阻塞。"""
    def __init__(self, fd, timeout=RECEIVE_IDLE_TIMEOUT):
        self.fd, self.timeout = fd, timeout
        os.set_blocking(fd, False)

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            if self.timeout and self.timeout > 0:
                if not select.select([self.fd], [], [], self.timeout)[0]:
                    raise TimeoutError("USB 接收数据空闲超时")
            else:
                select.select([self.fd], [], [])
            try:
                data = os.read(self.fd, min(len(buffer), 65536))
                buffer[:len(data)] = data
                return len(data)
            except BlockingIOError:
                continue


def _read_with_idle_timeout(reader, n, timeout=RECEIVE_IDLE_TIMEOUT):
    """在 POSIX 真实文件描述符上启用无进展空闲超时，使用 read1 避免凑满大块缓冲绕过超时。"""
    if isinstance(getattr(reader, "raw", None), _TtyReader):
        prev = reader.raw.timeout
        reader.raw.timeout = timeout
        try:
            return reader.read1(n)
        finally:
            reader.raw.timeout = prev
    if hasattr(reader, "peek") and hasattr(reader, "read1"):
        # 若 BufferedReader 内部缓冲区已有预读数据，直接非阻塞读出避免 select 误判超时
        buf_size = getattr(reader, "_read_buf_len", None)
        if buf_size is None:
            raw_obj = getattr(reader, "raw", None)
            if raw_obj is not None and os.name == "posix" and timeout and timeout > 0 and hasattr(reader, "fileno"):
                try:
                    fd = reader.fileno()
                except (OSError, ValueError, AttributeError):
                    fd = None
                if isinstance(fd, int) and fd >= 0:
                    ready, _, _ = select.select([fd], [], [], 0)
                    if not ready:
                        ready, _, _ = select.select([fd], [], [], timeout)
                        if not ready:
                            raise TimeoutError("USB 接收数据空闲超时")
                return reader.read1(n)
    if os.name == "posix" and timeout and timeout > 0 and hasattr(reader, "fileno"):
        try:
            fd = reader.fileno()
        except (OSError, ValueError, AttributeError):
            fd = None
        if isinstance(fd, int) and fd >= 0:
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                raise TimeoutError("USB 接收数据空闲超时")
        if hasattr(reader, "read1"):
            return reader.read1(n)
    return reader.read(n)


def _drain_reader(reader, quiet_seconds: float = 0.15) -> None:
    raw_obj = getattr(reader, "raw", None)
    if isinstance(raw_obj, _TtyReader):
        prev = raw_obj.timeout
        raw_obj.timeout = quiet_seconds
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    if not reader.read1(65536):
                        break
                except TimeoutError:
                    break
        finally:
            raw_obj.timeout = prev


def _read_exact_server(reader, n: int, *, timeout: float) -> bytes:
    out = bytearray()
    while len(out) < n:
        chunk = _read_with_idle_timeout(reader, n - len(out), timeout=timeout)
        if not chunk:
            raise EOFError("串口帧接收中断")
        out.extend(chunk)
    return bytes(out)


def _read_line_with_timeout(reader, *, max_len: int = 256, timeout: float = RECEIVE_IDLE_TIMEOUT) -> str:
    raw_obj = getattr(reader, "raw", None)
    if isinstance(raw_obj, _TtyReader):
        prev = raw_obj.timeout
        raw_obj.timeout = timeout
        try:
            raw = reader.readline(max_len)
        finally:
            raw_obj.timeout = prev
    else:
        if os.name == "posix" and timeout and timeout > 0 and hasattr(reader, "fileno"):
            try:
                fd = reader.fileno()
            except (OSError, ValueError, AttributeError):
                fd = None
            if isinstance(fd, int) and fd >= 0:
                if not select.select([fd], [], [], timeout)[0]:
                    raise TimeoutError("串口控制行读取超时")
        raw = reader.readline(max_len)
    if not raw or not raw.endswith(b"\n"):
        raise EOFError("串口控制行中断")
    return raw.rstrip(b"\r\n").decode("utf-8", errors="replace")


def _iter_download_frames(source, total_size: int, frame_max: int, hasher=None):
    """按 256 KiB 探测可压缩/全零区段，不可压缩区切分为 <= 8 KiB 微帧，确保单帧绝不超出 Windows usbser 硬件缓冲。"""
    remaining = total_size
    probe_unit = 256 << 10
    while remaining > 0:
        block = source.read(min(probe_unit, remaining))
        if not block:
            raise EOFError("本地备份读取提前结束")
        if hasher is not None:
            hasher.update(block)
        remaining -= len(block)
        comp = zlib.compress(block, 1)
        if len(comp) <= frame_max:
            yield ("Z", len(block), comp)
        else:
            for pos in range(0, len(block), frame_max):
                piece = block[pos:pos + frame_max]
                z_piece = zlib.compress(piece, 1)
                if len(z_piece) < len(piece):
                    yield ("Z", len(piece), z_piece)
                else:
                    yield ("R", len(piece), piece)


def _send_data_stream(source, total_size: int, writer, reader, *,
                      flow_window: int = 0, hasher=None, idle_timeout: float = RECEIVE_IDLE_TIMEOUT) -> None:
    """向主机发送备份镜像；启用串口流控时使用 <= 8 KiB 微帧 + zlib 压缩 + CRC32 自动重传。"""
    if flow_window <= 0:
        _write(writer, f"DATA {total_size}\n".encode("ascii"))
        remaining = total_size
        while remaining > 0:
            block = source.read(min(CHUNK, remaining))
            if not block:
                raise EOFError("本地备份读取提前结束")
            _write(writer, block)
            if hasher is not None:
                hasher.update(block)
            remaining -= len(block)
            heartbeat()
        return

    dl_max = min(SERIAL_DL_FRAME_MAX, flow_window) if flow_window >= 1024 else SERIAL_DL_FRAME_MAX
    _write(writer, f"ZDATA {total_size} {dl_max}\n".encode("ascii"))
    seq = 0
    for mode, raw_len, wire in _iter_download_frames(source, total_size, dl_max, hasher=hasher):
        crc = zlib.crc32(wire) & 0xFFFFFFFF
        packet = f"F {seq} {mode} {raw_len} {len(wire)} {crc:08x}\n".encode("ascii") + wire
        for attempt in range(1, SERIAL_ARQ_RETRIES + 2):
            _write(writer, packet)
            heartbeat()
            try:
                ack_line = _read_line_with_timeout(reader, max_len=64, timeout=min(15.0, idle_timeout))
            except TimeoutError as exc:
                if attempt > SERIAL_ARQ_RETRIES:
                    raise EOFError("等待主机下载微帧确认超时") from exc
                _drain_reader(reader, 0.1)
                continue
            if ack_line == f"OK {seq}":
                break
            if attempt > SERIAL_ARQ_RETRIES:
                raise EOFError(f"主机下载微帧重传超限: {ack_line!r}")
            _drain_reader(reader, 0.1)
        seq += 1
    _write(writer, f"FEND {seq}\n".encode("ascii"))


def receive(reader, path, size, digest, *, offset=None, ready=None, ack=None,
            flow_window=0, idle_timeout=RECEIVE_IDLE_TIMEOUT):
    if size < 0 or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("文件大小或 SHA-256 格式无效")
    with _destination(path, offset, size) as out:
        hasher = hashlib.sha256()
        remaining = size
        failure = None
        if flow_window > 0:
            if ready:
                ready(flow_window)
            expected_seq = 0
            retries = 0
            while remaining > 0:
                try:
                    hdr = _read_line_with_timeout(reader, max_len=128, timeout=min(8.0, idle_timeout))
                    parts = hdr.split()
                    if (len(parts) != 6 or parts[0] != "U" or not parts[1].isdecimal()
                            or parts[2] not in ("Z", "R") or not parts[3].isdecimal()
                            or not parts[4].isdecimal()):
                        raise ValueError("上传帧头格式无效")
                    seq = int(parts[1])
                    mode = parts[2]
                    raw_len = int(parts[3])
                    wire_len = int(parts[4])
                    want_crc = int(parts[5], 16)
                    if not (0 < wire_len <= max(flow_window, 65536) + 1024):
                        raise ValueError("上传帧长度异常")
                    if seq == expected_seq - 1 and expected_seq > 0:
                        wire = _read_exact_server(reader, wire_len, timeout=min(8.0, idle_timeout))
                        if (zlib.crc32(wire) & 0xFFFFFFFF) != want_crc:
                            raise ValueError("重复上传帧 CRC32 不匹配")
                        retries = 0
                        heartbeat()
                        if ack:
                            ack(f"OK {seq}")
                        continue
                    max_raw_frame = max(flow_window, 1 << 20)
                    if seq != expected_seq or not (0 < raw_len <= min(remaining, max_raw_frame)):
                        raise ValueError("上传帧序号或长度异常")
                    wire = _read_exact_server(reader, wire_len, timeout=min(8.0, idle_timeout))
                    if (zlib.crc32(wire) & 0xFFFFFFFF) != want_crc:
                        raise ValueError("上传帧 CRC32 不匹配")
                    if mode == "Z":
                        decomp = zlib.decompressobj()
                        chunk = decomp.decompress(wire, raw_len + 1)
                        if not decomp.eof or decomp.unconsumed_tail or decomp.unused_data or len(chunk) != raw_len:
                            raise ValueError("上传帧解压长度不符")
                    else:
                        chunk = wire
                        if len(chunk) != raw_len:
                            raise ValueError("上传帧长度不符")
                except (TimeoutError, ValueError, zlib.error) as exc:
                    retries += 1
                    if retries > SERIAL_ARQ_RETRIES:
                        raise EOFError(f"串口上传帧重传超限: {exc}") from exc
                    _drain_reader(reader, 0.15)
                    if ack:
                        ack(f"RETRY {expected_seq}")
                    continue
                retries = 0
                remaining -= raw_len
                if not failure:
                    try:
                        if out.write(chunk) != raw_len:
                            raise OSError("文件写入不完整")
                        hasher.update(chunk)
                    except OSError as exc:
                        failure = exc
                heartbeat()
                if ack:
                    ack(f"OK {expected_seq}")
                expected_seq += 1
            for _ in range(SERIAL_ARQ_RETRIES + 1):
                end_hdr = _read_line_with_timeout(reader, max_len=128, timeout=min(20.0, idle_timeout))
                if end_hdr == f"UEND {expected_seq}":
                    break
                parts = end_hdr.split()
                if (expected_seq > 0 and len(parts) == 6 and parts[0] == "U"
                        and parts[1].isdecimal() and int(parts[1]) == expected_seq - 1
                        and parts[2] in ("Z", "R") and parts[3].isdecimal()
                        and parts[4].isdecimal()):
                    wire_len = int(parts[4])
                    try:
                        want_crc = int(parts[5], 16)
                    except ValueError:
                        want_crc = -1
                    if 0 < wire_len <= max(flow_window, 65536) + 1024 and want_crc >= 0:
                        wire = _read_exact_server(reader, wire_len, timeout=min(8.0, idle_timeout))
                        if (zlib.crc32(wire) & 0xFFFFFFFF) == want_crc:
                            heartbeat()
                            if ack:
                                ack(f"OK {expected_seq - 1}")
                            continue
                raise EOFError("上传结束标记不匹配")
            else:
                raise EOFError("上传结束标记重试超限")
        else:
            if ready:
                ready()
            while remaining:
                chunk = _read_with_idle_timeout(reader, min(CHUNK, remaining), timeout=idle_timeout)
                if not chunk:
                    raise EOFError("接收文件中断")
                remaining -= len(chunk)
                # 写入失败也要读完当前帧，禁止把剩余二进制数据解释为命令。
                if not failure:
                    try:
                        if out.write(chunk) != len(chunk):
                            raise OSError("文件写入不完整")
                        hasher.update(chunk)
                    except OSError as exc:
                        failure = exc
                heartbeat()
        if failure:
            raise failure
        if hasher.hexdigest() != digest:
            raise ValueError("SHA-256 校验失败")
        out.flush()
        os.fsync(out.fileno())
    return digest


class _TtyWriter:
    """Bound each USB frame, including a stalled host that never reads it."""
    def __init__(self, fd, timeout=60.0):
        self.fd, self.timeout = fd, timeout
        os.set_blocking(fd, False)

    def write(self, data):
        deadline = time.monotonic() + self.timeout
        pending = memoryview(data)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [self.fd], [], remaining)[1]:
                raise BrokenPipeError("USB 发送超时")
            try:
                n = os.write(self.fd, pending[:65536])
            except BlockingIOError:
                continue
            except OSError as exc:
                raise BrokenPipeError("USB 写入中断") from exc
            if not n:
                raise BrokenPipeError("USB 写入中断")
            pending = pending[n:]
        return len(data)

    def flush(self):
        pass  # Unbuffered descriptor.


def serve(reader=None, writer=None, *, root=None, runtime=None, allowed_commands=(), host_marker=None,
          flow_window: int = 0):
    """测试可注入独立目录。设备进程只向事务已开放的输入区写入。"""
    reader = reader if reader is not None else sys.stdin.buffer
    writer = writer if writer is not None else sys.stdout.buffer
    sandbox = Path(root).resolve() if root is not None else None

    # Only the protocol thread sends progress. A blocked tty must never park
    # the disk worker between the secondary and primary GPT writes.
    stages = deque(maxlen=128)
    sending = threading.Lock()
    receiving = threading.Event()

    def emit(line):
        with sending:
            _write(writer, (line + "\n").encode())

    def flush_stages():
        while stages:
            stage = stages.popleft()
            if isinstance(stage, threading.Event):
                stage.set()
            else:
                emit("STAGE " + stage)

    def drain_progress():
        # Called only AFTER both tables and the refreshed mapping are verified.
        # The writer owns USB. A stalled terminal cannot retain the disk lock.
        sent = threading.Event()
        stages.append(sent)
        return sent.wait(8)

    def ready(win: int = 0):
        receiving.set()
        emit(f"ZREADY {win}" if win > 0 else "READY")

    def send_ack(msg: str = "ACK"):
        emit(msg)

    def target(name, offset, size, digest=None):
        if runtime is not None:
            if offset is not None:
                return runtime.upload_path(name, offset, size, digest=digest)
            return runtime.upload_path(name, offset, size)
        if sandbox is None:
            raise PermissionError("未开放接收目录")
        path = (sandbox / name).resolve()
        if not path.is_relative_to(sandbox) or path.is_block_device():
            raise PermissionError("接收路径越界")
        return path

    def dispatch(verb, rest):
        if verb == "ping" and not rest:
            return "pong"
        if verb == "info" and not rest:
            info = runtime.info() if runtime else {"model": "OPD2404", "soc": "SM8650"}
            return json.dumps(info, separators=(",", ":"))
        if verb == "boot-trace":
            labels = Path("/dev/disk/by-partlabel")
            parts = rest.split()
            target_kind = parts[0] if parts else "nvram"
            if target_kind == "nvram" and len(parts) <= 1:
                nvram_node = labels / "macos_nvram"
                if not nvram_node.exists():
                    return json.dumps({"present": False}, separators=(",", ":"))
                with nvram_node.open("rb") as stream:
                    nvram_raw = stream.read(65536)
                return json.dumps({
                    "present": True,
                    "nvram_64k_z_b64": base64.b64encode(zlib.compress(nvram_raw, 6)).decode("ascii"),
                }, separators=(",", ":"))
            if target_kind == "esp" and len(parts) == 3:
                off = int(parts[1])
                length = int(parts[2])
                if off < 0 or not (0 < length <= 32768) or off + length > (1 << 20):
                    raise ValueError("boot-trace esp 范围无效")
                esp_node = labels / "unixnu-boot"
                if not esp_node.exists():
                    return json.dumps({"present": False}, separators=(",", ":"))
                with esp_node.open("rb") as stream:
                    total = stream.seek(0, os.SEEK_END)
                    base_off = max(0, total - (1 << 20))
                    stream.seek(base_off + off)
                    chunk = stream.read(length)
                return json.dumps({
                    "present": True,
                    "esp_size": total,
                    "offset": off,
                    "data_z_b64": base64.b64encode(zlib.compress(chunk, 6)).decode("ascii"),
                }, separators=(",", ":"))
            raise ValueError("boot-trace 参数无效")
        if runtime and verb in ("undo-index", "undo-file", "undo-confirm"):
            with runtime.undo_access() as (folder, index):
                if verb == "undo-file":
                    if rest not in index["files"]:
                        raise ValueError("文件不在升级前镜像清单中")
                    transferred = hashlib.sha256()
                    with (folder / rest).open("rb") as source, sending:
                        receiving.set()
                        _send_data_stream(
                            source,
                            index["files"][rest]["size"],
                            writer,
                            reader,
                            flow_window=flow_window,
                            hasher=transferred,
                        )
                    # Retain evidence across USB reconnects. Listing a digest
                    # alone must never be sufficient to release reboot holds.
                    sent = folder / (rest + ".sent")
                    try:
                        with sent.open("r+b" if sent.exists() else "xb") as receipt:
                            receipt.write(transferred.hexdigest().encode("ascii"))
                    except OSError:
                        # Do not cause the PC to discard an otherwise complete
                        # backup. Confirmation below will retain the hold.
                        return "sent-unconfirmed"
                    return "sent"
                for name, entry in index["files"].items():
                    digest = hashlib.sha256()
                    with (folder / name).open("rb") as stream:
                        while block := stream.read(CHUNK):
                            digest.update(block)
                            heartbeat()
                    entry["sha256"] = digest.hexdigest()
                if verb == "undo-index" and not rest:
                    return json.dumps(index, separators=(",", ":"))
                if verb != "undo-confirm" or json.loads(rest) != index:
                    raise ValueError("未确认全部升级前镜像已导出")
                for name, entry in index["files"].items():
                    sent = folder / (name + ".sent")
                    if not sent.is_file() or sent.read_text(encoding="ascii") != entry["sha256"]:
                        raise ValueError("平板未能确认全部文件已传输，请保留电脑端备份并换空目录重试")
                state = json.loads((folder / "install-state.json").read_bytes())
                sources = state["details"].get("rollback_sources", {})
                for name, part in (("previous-esp.fat", "unixnu-boot"), ("previous-guard.img", "macos_nvram"),
                                   ("previous-boot.img", "boot_" + index["slot"])):
                    if sources.get(part) != index["files"][name]["sha256"]:
                        raise ValueError(f"升级前记录与保留镜像不匹配 {name}")
                heartbeat()
                pending = folder / "pending"
                if pending.exists():
                    pending.replace(folder / "exported")
                else:
                    (folder / "exported").touch()
                # 若仅因未导出升级备份而设置重启阻断锁且闪存已只读回锁，则在核验导出后解除阻断锁。
                run_dir = folder.parent
                if not (run_dir / boot_slot.RELOCK).exists():
                    try:
                        boot_slot.check_hold()
                        from installer import tablet_setup as _ts
                        if _ts.disk_lock_status() == "readonly":
                            boot_slot.clear_reboot_block(root=run_dir)
                    except (RuntimeError, OSError):
                        pass
                try:
                    runtime.check_reboot()
                except (RuntimeError, OSError):
                    return "verified-hold"
                return "verified"
        if verb == "recovery-index" and runtime and not rest:
            index = runtime.recovery_index()
            runtime.stage_sink = stages.append
            runtime.progress_barrier = drain_progress
            return json.dumps(index, separators=(",", ":"))
        if verb == "recovery-file" and runtime:
            if (not runtime.session or runtime.writable or runtime.assembled
                    or rest not in runtime.recovery_index()["files"]):
                raise ValueError("备份文件不在本次只读事务中")
            path = runtime.backup / rest
            with path.open("rb") as source, sending:
                receiving.set()
                _send_data_stream(
                    source,
                    path.stat().st_size,
                    writer,
                    reader,
                    flow_window=flow_window,
                )
            return "sent"
        if verb in ("recv-file", "recv-window"):
            args = shlex.split(rest)
            if len(args) != (4 if verb == "recv-window" else 3):
                raise ValueError("接收参数无效")
            offset = int(args[1]) if verb == "recv-window" else None
            size = int(args[-2])
            path = target(args[0], offset, size, args[-1])
            return receive(reader, path, size, args[-1], offset=offset, ready=ready, ack=send_ack,
                           flow_window=flow_window)
        if verb == "accept-push" and runtime:
            tmp, dest, digest = shlex.split(rest)
            if not re.fullmatch(r"/run/caihong/push-[0-9a-f]{24}", tmp):
                raise ValueError("ADB 临时路径无效")
            source = Path(tmp)
            try:
                if source.is_symlink() or not source.is_file():
                    raise ValueError("ADB 临时文件无效")
                size = source.stat().st_size
                with source.open("rb") as stream:
                    return receive(stream, target(dest, None, size), size, digest)
            finally:
                source.unlink(missing_ok=True)
        if verb == "shell" and rest in allowed_commands:
            output = subprocess.check_output(shlex.split(rest), timeout=30)
            return json.dumps(output.decode(errors="replace"))
        if runtime and verb in ("unlock-disk", "lock-disk", "run-assemble", "run-apply", "wifi-setup"):
            params = json.loads(rest or "{}")
            if not isinstance(params, dict):
                raise ValueError("事务参数应为 JSON 对象")
            if verb == "unlock-disk" and params.get("online_release_cache"):
                raise ValueError("USB 事务不允许启用平板本地在线缓存标志")
            return json.dumps(runtime.execute(verb, params), separators=(",", ":"))
        raise ValueError("不支持该命令")

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            while raw := reader.readline(65537):
                if not raw.endswith(b"\n") or len(raw) > 65536:
                    break
                match = re.fullmatch(rb"(I[0-9]{1,18}) ([^\r\n]*)\r?\n", raw)
                if not match:
                    continue
                tag = match[1].decode()
                # 仅打开 ttyGS0 时主机可能尚未连接，收到首个有效帧再交接。
                if host_marker is not None:
                    host_marker.touch()
                    host_marker = None
                heartbeat()
                emit("BEGIN " + tag)
                rc = 1
                disconnected = False
                reboot = None
                reboot_lock = None
                verb = ""
                try:
                    verb, _, rest = match[2].decode().partition(" ")
                    if verb == "reboot" and runtime and rest in ("", "normal", "fastboot"):
                        target_mode = rest or "normal"
                        runtime.close()
                        lock_cm = runtime.acquire_reboot_lock() if hasattr(runtime, "acquire_reboot_lock") else None
                        if lock_cm is not None:
                            lock_cm.__enter__()
                            reboot_lock = lock_cm
                        boot_slot.check_hold()
                        if hasattr(runtime, "check_reboot"):
                            runtime.check_reboot(mode=target_mode)
                        else:
                            boot_slot.check_restart()
                        if hasattr(runtime, "prepare_reboot"):
                            runtime.prepare_reboot(target_mode)
                        reboot = target_mode
                    else:
                        receiving.clear()
                        job = pool.submit(dispatch, verb, rest)
                        next_busy = time.monotonic() + 10
                        while not job.done():
                            try:
                                job.result(timeout=0.25)
                            except TimeoutError:
                                if not job.done() and not receiving.is_set():
                                    flush_stages()
                                    if time.monotonic() >= next_busy:
                                        heartbeat()
                                        emit("BUSY")
                                        next_busy = time.monotonic() + 10
                            finally:
                                if job.done():
                                    flush_stages()
                        flush_stages()
                        emit(job.result())
                    rc = 0
                except EOFError as exc:
                    if reboot_lock is not None:
                        with suppress(Exception):
                            reboot_lock.__exit__(None, None, None)
                        reboot_lock = None
                    note = runtime.format_stage_note() if (runtime and hasattr(runtime, "format_stage_note")) else ""
                    if runtime and hasattr(runtime, "_persist_session_journal"):
                        runtime._persist_session_journal(failed_error=str(exc))
                    if runtime:
                        runtime.close()
                    emit("数据传输中断" + note)
                    return
                except (BrokenPipeError, ConnectionResetError):
                    if reboot_lock is not None:
                        with suppress(Exception):
                            reboot_lock.__exit__(None, None, None)
                        reboot_lock = None
                    disconnected = True
                    # The pool waits for disk work before close() touches the journal.
                    if runtime:
                        runtime.progress_lost = True
                    return
                except Exception as exc:
                    if reboot_lock is not None:
                        with suppress(Exception):
                            reboot_lock.__exit__(None, None, None)
                        reboot_lock = None
                    note = ""
                    if runtime and verb in ("recv-window", "recv-file", "accept-push"):
                        if hasattr(runtime, "format_stage_note"):
                            note = runtime.format_stage_note()
                        if hasattr(runtime, "_persist_session_journal"):
                            runtime._persist_session_journal(failed_error=str(exc))
                        runtime.close()
                    if isinstance(exc, subprocess.SubprocessError):
                        emit("平板工具执行失败" + note)
                    else:
                        msg = " ".join(str(exc).splitlines())
                        if note and note not in msg:
                            msg = msg + note
                        emit("错误 " + msg[:2048])
                finally:
                    heartbeat()
                    if not disconnected:
                        emit(f"END {tag} {rc}")
                    if not reboot and reboot_lock is not None:
                        with suppress(Exception):
                            reboot_lock.__exit__(None, None, None)
                        reboot_lock = None
                if reboot:
                    try:
                        if reboot_lock is not None and hasattr(runtime, "execute_reboot_locked"):
                            runtime.execute_reboot_locked(reboot)
                        else:
                            runtime.reboot(reboot)
                    finally:
                        if reboot_lock is not None:
                            with suppress(Exception):
                                reboot_lock.__exit__(None, None, None)
                            reboot_lock = None
                    return
    finally:
        if runtime:
            runtime.close()


if __name__ == "__main__":
    import termios
    import tty
    from installer.tablet_setup import TabletRuntime

    for _fd in (sys.stdin.fileno(), sys.stdout.fileno()):
        try:
            tty.setraw(_fd, termios.TCSANOW)
            _tc = termios.tcgetattr(_fd)
            _tc[0] = 0
            _tc[1] = 0
            _tc[2] = (_tc[2] & ~(termios.CSIZE | termios.PARENB | getattr(termios, "CRTSCTS", 0))) | termios.CS8 | termios.CREAD | termios.CLOCAL
            _tc[3] = 0
            termios.tcsetattr(_fd, termios.TCSANOW, _tc)
        except termios.error:
            pass

    # 子进程继承日志描述符，避免 mkfs 等工具把输出混入协议。
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as channel:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        tty_in = io.BufferedReader(_TtyReader(sys.stdin.fileno()), buffer_size=65536)
        serve(
            reader=tty_in,
            writer=_TtyWriter(channel.fileno()),
            runtime=TabletRuntime(),
            host_marker=Path("/run/installer-host"),
            flow_window=SERIAL_FLOW_WINDOW,
        )
