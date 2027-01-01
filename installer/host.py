# SPDX-License-Identifier: BSD-2-Clause-Patent
"""绑定单一 USB 序列号的 ADB、Recovery 与 Fastboot 传输。"""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import time
from uuid import uuid4

from scripts import pad_device_identity
from . import boot_guard, boot_slot
from .baseline import (android_hardware, android_version_fields, android_ota_snapshot_pending, flash_unlocked,
                       inspect_android_ota_snapshot, normalize_slot, ram_class)
from .layout import GIB, SECTOR, START, region_sizes
from .state import atomic_write, file_sha256


def _zero_digest(length):
    digest = hashlib.sha256()
    zero = bytes(1 << 20)
    while length:
        size = min(length, len(zero))
        digest.update(zero[:size])
        length -= size
    return digest.hexdigest()


DISK = "/dev/block/sda"
REMOTE_HOLD = "/tmp/opd2404-boot-lun-hold"
WRITE_HOLD = "/tmp/opd2404-partition-writing"
HOLD_STATUS = f"if [ -e {REMOTE_HOLD} ] || [ -e {WRITE_HOLD} ]; then echo 1; else echo 0; fi"
BY_NAME = "/dev/block/by-name/"
SWITCH = Path(__file__).resolve().parents[1] / "userland/boot-switch/android/pad-boot-switch.sh"


def root_command(su, command):
    if su is None:
        raise ValueError("需要 Android Shell Root 权限")
    return f"{su} -c {shlex.quote(command)}" if su else command


ANDROID_SU_CANDIDATES = (
    "",
    "/debug_ramdisk/su",
    "/sbin/su",
    "/system/bin/su",
    "/data/adb/ksu/bin/su",
    "/data/adb/ap/bin/su",
    "su",
)


def detect_android_su(shell):
    # 空字符串表示当前 ADB 已是根用户。只用只读命令探测，避免重试有副作用的操作。
    for su in ANDROID_SU_CANDIDATES:
        try:
            if shell(root_command(su, "id -u")) == "0":
                return su
        except (OSError, subprocess.SubprocessError):
            continue
    return None


_OTA_PROBE = r"""set -e
# inspect /metadata/ota/state and active Virtual A/B snapshot status
[ -r /sys/block ] && [ -x /sys/block ] || exit 1
for dm in /sys/block/dm-*; do
    [ -d "$dm" ] || continue
    name=$(cat "$dm/dm/name")
    [ -n "$name" ] || exit 1
    case "$name" in
        *[cC][oO][wW]*) holders=$(ls -1 "$dm/holders")
               if [ -n "$holders" ]; then printf 'cow:%s\n' "$name"; fi ;;
    esac
done
meta_root=""
temp_mnt=""
cleanup_ota_probe() {
    if [ -n "$temp_mnt" ]; then
        umount "$temp_mnt" >/dev/null 2>&1 || true
        rmdir "$temp_mnt" >/dev/null 2>&1 || true
    fi
}
trap cleanup_ota_probe EXIT
if [ ! -e /dev/block/by-name/metadata ]; then
    printf 'meta_err:metadata_missing\n'
else
    meta_dev=$(readlink -f /dev/block/by-name/metadata 2>/dev/null || true)
    if [ -z "$meta_dev" ] || [ ! -b "$meta_dev" ]; then
        printf 'meta_err:metadata_not_block\n'
    else
        mounted_src=$(awk '$2=="/metadata" {print $1; exit}' /proc/mounts 2>/dev/null || true)
        mounted_real=""
        if [ -n "$mounted_src" ]; then
            mounted_real=$(readlink -f "$mounted_src" 2>/dev/null || printf '%s' "$mounted_src")
        fi
        if [ "$mounted_real" = "$meta_dev" ] && [ -d /metadata ] && ls /metadata >/dev/null 2>&1; then
            meta_root="/metadata"
        else
            temp_mnt=$(mktemp -d /dev/caihong-meta.XXXXXX 2>/dev/null || mktemp -d 2>/dev/null || true)
            if [ -n "$temp_mnt" ] && (mount -t ext4 -o ro,noload "$meta_dev" "$temp_mnt" >/dev/null 2>&1 || mount -t f2fs -o ro,norecovery "$meta_dev" "$temp_mnt" >/dev/null 2>&1); then
                if ls "$temp_mnt" >/dev/null 2>&1; then
                    meta_root="$temp_mnt"
                else
                    printf 'meta_err:metadata_unreadable\n'
                fi
            else
                # An unmountable volume can only be exempted after a full,
                # bounded, byte-for-byte zero check of the block device.
                bytes=$(blockdev --getsize64 "$meta_dev" 2>/dev/null || true)
                if [ -n "$bytes" ] && [ "$bytes" -gt 0 ] && [ "$bytes" -le 134217728 ]; then
                    digest=$(sha256sum "$meta_dev" 2>/dev/null || true)
                    printf 'blank_check:%s:%s\n' "$bytes" "${digest%% *}"
                fi
                printf 'meta_err:metadata_unmounted\n'
            fi
        fi
    fi
fi
emit_ota_file() {
    tag="$1"
    target="$2"
    if [ ! -e "$target" ] && [ ! -L "$target" ]; then
        printf '%s:absent\n' "$tag"
        return 0
    fi
    if [ -L "$target" ] || [ ! -f "$target" ] || [ ! -r "$target" ]; then
        printf 'meta_err:%s_unreadable\n' "$tag"
        return 0
    fi
    tmp_buf=$(mktemp /dev/caihong-ota.XXXXXX 2>/dev/null || mktemp 2>/dev/null || true)
    if [ -z "$tmp_buf" ]; then
        printf 'meta_err:%s_tmp_failed\n' "$tag"
        return 0
    fi
    if ! dd if="$target" of="$tmp_buf" bs=4097 count=1 >/dev/null 2>&1; then
        rm -f "$tmp_buf"
        printf 'meta_err:%s_read_failed\n' "$tag"
        return 0
    fi
    byte_len=$(wc -c <"$tmp_buf" | tr -d ' \t\r\n')
    if [ -z "$byte_len" ]; then
        rm -f "$tmp_buf"
        printf 'meta_err:%s_stat_failed\n' "$tag"
        return 0
    fi
    if [ "$byte_len" -gt 4096 ]; then
        rm -f "$tmp_buf"
        printf 'meta_err:%s_truncated\n' "$tag"
        return 0
    fi
    if [ "$byte_len" -eq 0 ]; then
        rm -f "$tmp_buf"
        printf '%s:empty\n' "$tag"
        return 0
    fi
    hex_payload=$(od -An -tx1 -v "$tmp_buf" 2>/dev/null | tr -d ' \t\r\n' || true)
    rm -f "$tmp_buf"
    if [ -z "$hex_payload" ]; then
        printf 'meta_err:%s_encode_failed\n' "$tag"
        return 0
    fi
    printf '%s:ok:%s:%s\n' "$tag" "$byte_len" "$hex_payload"
}
if [ -n "$meta_root" ]; then
    if [ -L "$meta_root/ota" ] || { [ -e "$meta_root/ota" ] && [ ! -d "$meta_root/ota" ]; }; then
        printf 'meta_err:ota_not_dir\n'
    elif [ -d "$meta_root/ota" ]; then
        if ! ls "$meta_root/ota" >/dev/null 2>&1 || [ ! -x "$meta_root/ota" ]; then
            printf 'meta_err:ota_unreadable\n'
        fi
        if [ -L "$meta_root/ota/snapshots" ] || { [ -e "$meta_root/ota/snapshots" ] && [ ! -d "$meta_root/ota/snapshots" ]; }; then
            printf 'meta_err:snapshots_not_dir\n'
        elif [ -d "$meta_root/ota/snapshots" ]; then
            if ! ls "$meta_root/ota/snapshots" >/dev/null 2>&1; then
                printf 'meta_err:snapshots_unreadable\n'
            else
                for file in "$meta_root"/ota/snapshots/*; do
                    [ -e "$file" ] || [ -L "$file" ] || continue
                    printf 'file:%s\n' "$(basename "$file")"
                done
            fi
        fi
        emit_ota_file merge_state "$meta_root/ota/merge_state"
        emit_ota_file state "$meta_root/ota/state"
    else
        printf 'merge_state:absent\nstate:absent\n'
    fi
fi
printf 'probe_done:1\n'"""


def _decode_ota_field(raw_text: str) -> tuple[bytes, bool]:
    text = raw_text.strip()
    if text in ("absent", "empty"):
        return b"", False
    if text.startswith("ok:"):
        parts = text.split(":", 2)
        if len(parts) != 3 or not parts[1].isdecimal():
            return b"", True
        expected_len = int(parts[1])
        if not 0 < expected_len <= 4096:
            return b"", True
        try:
            decoded = bytes.fromhex(parts[2].strip())
        except ValueError:
            return b"", True
        if len(decoded) != expected_len:
            return b"", True
        return decoded, False
    # 兼容旧版探测桩格式，但将模糊空输出或无字节计数的裸空 hex 标记为未证实读取，防止掩盖探测失败
    if not text:
        return b"", True
    if text.startswith("hex:"):
        hex_body = text[4:].strip()
        if not hex_body:
            return b"", True
        try:
            return bytes.fromhex(hex_body), False
        except ValueError:
            return b"", True
    return raw_text.encode("utf-8", errors="surrogateescape"), False


def inspect_android_ota_detailed(props, shell, su):
    """Keep the source of unknown status across transport and transaction boundaries."""
    prop_pending, _ = inspect_android_ota_snapshot(props, "")
    if prop_pending:
        return True, False, ""
    if su is None:
        return False, True, "root_unavailable"
    try:
        report = shell(root_command(su, _OTA_PROBE))
    except (OSError, subprocess.SubprocessError):
        return False, True, "probe_failed"
    lines = [line.strip() for line in report.splitlines() if line.strip()]
    if not lines or lines[-1] != "probe_done:1" or lines.count("probe_done:1") != 1:
        return False, True, "probe_incomplete"
    cows = [s[4:] for s in lines if s.startswith("cow:")]
    snapshots = [s[5:] for s in lines if s.startswith("file:")]
    if cows or snapshots:
        return True, False, ""
    errors = [s[9:] for s in lines if s.startswith("meta_err:")]
    if errors:
        if len(lines) == 3 and errors == ["metadata_unmounted"]:
            match = re.fullmatch(r"blank_check:([1-9][0-9]{0,8}):([0-9a-f]{64})", lines[0])
            if match and int(match[1]) <= 128 << 20:
                if match[2] == _zero_digest(int(match[1])):
                    return False, True, "metadata_blank"
        # Only the independently checked byte count and zero digest above
        # may produce the special restore exception. Never echo it from text.
        if errors[0] in ("metadata_blank", "root_unavailable"):
            return False, True, "probe_malformed"
        return False, True, errors[0] or "metadata_unreadable"
    fields = {}
    for line in lines[:-1]:
        key, _, raw = line.partition(":")
        if key not in ("state", "merge_state") or key in fields:
            return False, True, "probe_malformed"
        if raw not in ("empty", "absent") and not raw.startswith("ok:"):
            return False, True, "probe_malformed"
        value, bad = _decode_ota_field(raw)
        if bad:
            return False, True, "probe_malformed"
        fields[key] = value
    if set(fields) != {"state", "merge_state"}:
        return False, True, "probe_incomplete"
    pending, unknown = inspect_android_ota_snapshot(
        props, "", root_verified=True, ota_state_bytes=fields["state"],
        merge_state_bytes=fields["merge_state"])
    return pending, unknown, "state_unknown" if unknown else ""


def inspect_android_ota(props, shell, su) -> tuple[bool, bool]:
    return inspect_android_ota_detailed(props, shell, su)[:2]


def query_android_ota(props, shell, su):
    pending, unknown = inspect_android_ota(props, shell, su)
    if unknown:
        raise ValueError("无法核实 Android OTA 快照状态")
    return pending


def _integer(text):
    return int(text, 16 if text.startswith("0x") else 10) if re.fullmatch(r"(0x[0-9a-fA-F]+|[0-9]+)", text) else None


def parse_fastboot_ram_gib(raw_text: str | None) -> int | float | None:
    """解析不同版本 Bootloader 返回的 ram-size（兼容 GiB/MiB/KiB/Bytes 带单位及裸 MiB/字节数值）。"""
    if not raw_text:
        return None
    cleaned = str(raw_text).strip()
    if not cleaned:
        return None
    match = re.fullmatch(r"(0x[0-9a-fA-F]+|[0-9]+)\s*([A-Za-z]*)", cleaned)
    if not match:
        return None
    num_text, unit_raw = match[1], match[2].lower()
    val = int(num_text, 16 if num_text.lower().startswith("0x") else 10)
    if val <= 0:
        return None
    if unit_raw in ("g", "gb", "gib"):
        ram_bytes = val * GIB
    elif unit_raw in ("m", "mb", "mib"):
        ram_bytes = val << 20
    elif unit_raw in ("k", "kb", "kib"):
        ram_bytes = val << 10
    elif unit_raw in ("b", "byte", "bytes"):
        ram_bytes = val
    elif unit_raw == "":
        if val <= 128:
            ram_bytes = val * GIB
        elif 1024 <= val <= 131072:
            ram_bytes = val << 20
        elif (1 << 20) <= val < GIB:
            ram_bytes = val << 10
        else:
            ram_bytes = val
    else:
        return None
    return ram_class(ram_bytes)


def _fat32(path):
    with path.open("rb") as stream:
        boot = stream.read(512)
    if (path.stat().st_size != GIB or boot[510:512] != b"\x55\xaa"
            or boot[82:90] != b"FAT32   " or struct.unpack_from("<H", boot, 11)[0] != SECTOR
            or struct.unpack_from("<I", boot, 32)[0] * SECTOR != GIB):
        raise ValueError("需要 1 GiB、4 KiB 扇区的 FAT32 ESP")


def prepare_esp(source, output, *, previous=None, backup=None):
    """仅修改主机副本，mtools 失败时不发布镜像。"""
    from .executor import GPT_FILES, manifest_slot, slot_boot_files

    _fat32(source)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        tmp = Path(folder)
        image = tmp / "new.img"
        shutil.copyfile(source, image)

        def tool(name, *args, volume=image, check=True):
            return subprocess.run([name, "-i", str(volume), *args], check=check,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE).returncode

        def mkdir(directory):
            if tool("mdir", directory, check=False):
                tool("mmd", directory)

        tool("mdir", "::/EFI")
        if previous:
            _fat32(previous)
            tool("mcopy", "-s", "::/EFI", tmp, volume=previous)
            efi = tmp / "EFI"
            for item in efi.iterdir():
                if item.name.upper() == "PREV":
                    shutil.rmtree(item)
                if item.name.upper() == "CAIHONG":
                    for entry in item.iterdir():
                        if entry.name.lower() == "backup":
                            # 原厂镜像只保存一份，避免把整套备份再复制进 EFI/PREV。
                            backup = entry.rename(tmp / "backup")
            if not tool("mdir", "::/EFI/PREV", check=False):
                tool("mdeltree", "::/EFI/PREV")
            tool("mcopy", "-s", efi, "::/EFI/PREV")
        if backup:
            mkdir("::/EFI/CAIHONG")
            mkdir("::/EFI/CAIHONG/backup")
            manifest = json.loads((backup / "manifest.json").read_bytes())
            for name in ("manifest.json", *GPT_FILES, *slot_boot_files(manifest_slot(manifest))):
                if (backup / name).is_file():
                    tool("mcopy", "-o", backup / name, "::/EFI/CAIHONG/backup/")
            lun_backup = backup / "boot-lun-gpt"
            if lun_backup.is_dir() and not lun_backup.is_symlink():
                files = [p for p in sorted(lun_backup.iterdir()) if p.is_file() and not p.is_symlink()]
                if files:
                    mkdir("::/EFI/CAIHONG/backup/boot-lun-gpt")
                    for item in files:
                        tool("mcopy", "-o", item, "::/EFI/CAIHONG/backup/boot-lun-gpt/")
        image.replace(output)


class HostTransport:
    def __init__(self, serial=None, f2fs_shrink=None):
        resolve = pad_device_identity.resolve_serial
        try:
            self.serial = resolve("adb", explicit=serial)
        except (RuntimeError, FileNotFoundError) as exc:
            if isinstance(exc, RuntimeError) and not str(exc).startswith("no adb USB"):
                raise
            self.serial = resolve("fastboot", explicit=serial)
        self.helper = f2fs_shrink
        self.mode = None
        self.active_slot = None
        self.root = False
        self.su = None
        self.total = 0

    def _run(self, tool, *args, **kwargs):
        kwargs.setdefault("timeout", 30)
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("check", True)
        return subprocess.run([tool, "-s", self.serial, *args], stderr=subprocess.PIPE, **kwargs)

    def _adb(self, *args, **kwargs):
        return self._run("adb", *args, **kwargs).stdout

    def _shell(self, command, *, root=True, **kwargs):
        if root and not self.root:
            if self.su is None:
                self.su = detect_android_su(lambda cmd: self._text(cmd, root=False))
            command = root_command(self.su, command)
        real_adb = getattr(self._adb, "__func__", None) is HostTransport._adb
        if os.name == "nt" and real_adb and "input" not in kwargs and "stdin" not in kwargs:
            if "stdout" in kwargs:
                return self._adb("exec-out", f"({command}) 2>/dev/null", stdin=subprocess.DEVNULL, **kwargs)
            check = kwargs.pop("check", True)
            wrapped = f"({command}) 2>/dev/null; printf '__PAD_BIN_RC_%d__' $?"
            res = self._run("adb", "exec-out", wrapped, stdin=subprocess.DEVNULL, check=check, **kwargs)
            raw = res.stdout or b""
            if res.returncode != 0:
                return raw
            match = re.search(rb"__PAD_BIN_RC_(\d+)__\Z", raw[-64:])
            if not match:
                if check:
                    raise subprocess.CalledProcessError(1, ["adb", "-s", self.serial, "exec-out", command], output=raw)
                return raw
            payload = raw[:len(raw) - len(match.group(0))]
            rc = int(match.group(1))
            if rc != 0 and check:
                raise subprocess.CalledProcessError(rc, ["adb", "-s", self.serial, "exec-out", command], output=payload)
            return payload
        return self._adb("shell", "-T", command, **kwargs)

    def _text(self, command, **kwargs):
        return self._shell(command, **kwargs).decode().strip()

    def _fastboot_state(self):
        try:
            result = self._run("fastboot", "getvar", "all", timeout=10)
        except subprocess.TimeoutExpired as exc:
            if pad_device_identity.has_only_broken_fastboot(self.serial):
                raise pad_device_identity.FastbootLinkError(
                    pad_device_identity.fastboot_warm_reboot_guidance(self.serial)
                ) from exc
            raise
        except subprocess.CalledProcessError as exc:
            combined = b"\n".join(
                part for part in (exc.stdout or b"", exc.stderr or b"") if part
            ).decode(errors="replace").strip()
            if (pad_device_identity.is_fastboot_link_error_text(combined)
                    or pad_device_identity.has_only_broken_fastboot(self.serial)):
                summary = combined.splitlines()[0] if combined else str(exc)
                raise pad_device_identity.FastbootLinkError(
                    f"Fastboot 通信失败（{summary}）。\n"
                    f"{pad_device_identity.fastboot_warm_reboot_guidance(self.serial)}"
                ) from exc
            raise
        text = (result.stderr + result.stdout).decode(errors="replace")
        fields = dict(re.findall(r"(?m)^(?:\(bootloader\)\s*)?([\w-]+(?::[\w-]+)?):[ \t]*([^\r\n]+)", text))
        sizes = {k.split(":")[1]: _integer(v) for k, v in fields.items() if k.startswith("partition-size:")}
        layout = None
        if sizes.get("unixnu-boot") == GIB and sizes.get("unixnu-root") == 17 * GIB and (
                sizes.get("unixnu-data") or 0) >= 32 * GIB:
            layout = "installed_v2" if sizes.get("macos_nvram") == 8 << 20 else "installed_legacy"
        elif sizes.get("userdata") and not any(k.startswith("unixnu-") for k in sizes):
            layout = "stock"
        self.mode = "fastboot"
        raw_slot = fields.get("current-slot", "")
        self.active_slot = raw_slot.strip().lower().removeprefix("_") if raw_slot else None
        raw_ram = fields.get("ram-size", "")
        ram_bytes = _integer(raw_ram)
        ram_gib = parse_fastboot_ram_gib(raw_ram)
        return dict(serial=self.serial, mode=self.mode, model=fields.get("model") or fields.get("product"),
                    ram_bytes=ram_bytes, ram_gib=ram_gib, layout=layout,
                    storage_bytes=_integer(fields.get("storage-size", "")),
                    current_slot=self.active_slot, unlocked=fields.get("unlocked") == "yes",
                    rollback_index=_integer(fields.get("rollback-index", "")),
                    security_patch=fields.get("security-patch"), os_version=fields.get("os-version"))

    def fetch_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "guard.img"
            result = self._run("fastboot", "fetch", "macos_nvram", str(target), check=False)
            if result.returncode or not target.exists() or target.stat().st_size != 8 << 20:
                return None
            return vars(boot_guard.load(target.read_bytes()))

    def rollback_index(self):
        if self.mode == "fastboot":
            return None
        text = self._text("avbctl get-rollback-index 0", check=False)
        match = re.fullmatch(r"(?:Rollback Index \(0\) is )?([0-9]+)", text, re.I)
        return int(match[1]) if match else None

    def query(self):
        try:
            self.mode = self._adb("get-state", timeout=8).decode().strip()
        except (FileNotFoundError, subprocess.CalledProcessError):
            return self._fastboot_state()
        props = dict(re.findall(r"(?m)^\[([^]]+)\]: \[([^\r\n]*)\]", self._text("getprop", root=False)))
        if props.get("ro.bootmode") == "recovery":
            self.mode = "recovery"

        def shell(command):
            return self._text(command, root=False)

        self.su = detect_android_su(shell)
        self.root = self.su == ""
        hardware = android_hardware(props)
        slot_suffix = props.get("ro.boot.slot_suffix", "").strip().lower().removeprefix("_")
        slot_plain = props.get("ro.boot.slot", "").strip().lower().removeprefix("_")
        if slot_suffix and slot_plain and slot_suffix != slot_plain:
            slot = ""
        else:
            slot = slot_suffix or slot_plain
        pending, ota_unknown, ota_reason = inspect_android_ota_detailed(props, shell, self.su)
        ram = int(self._text("awk '/^MemTotal:/{print $2}' /proc/meminfo", root=False)) << 10
        # 实测 MemTotal 有效时直接以其分桶结果为准，避免扩容机残留的 ro.boot.ram_size 压低容量。
        nominal = _integer(props.get("ro.boot.ram_size", ""))
        gib = ram_class(ram) if ram > 0 else (nominal if nominal in (8, 12, 16, 24) else 0)
        battery = _integer(self._text("cat /sys/class/power_supply/battery/capacity", root=False, check=False))
        status = self._text("cat /sys/class/power_supply/battery/status", root=False, check=False)
        if battery is None or not status:
            dump = self._text("dumpsys battery", root=False, check=False)
            if battery is None:
                lvl = re.search(r"\blevel:\s*(\d+)", dump)
                battery = int(lvl[1]) if lvl else None
            if not status:
                st = re.search(r"\bstatus:\s*(\d+)", dump)
                if st:
                    status = {"2": "Charging", "5": "Full"}.get(st[1], status)
        sector = _integer(self._text("cat /sys/class/block/sda/queue/logical_block_size", root=False, check=False))
        blocks = _integer(self._text("cat /sys/class/block/sda/size", root=False, check=False))
        if not sector or not blocks:
            if self.su is not None:
                sector = int(self._text(f"blockdev --getss {DISK}"))
                blocks = int(self._text(f"blockdev --getsz {DISK}"))
            else:
                parts_text = self._text("cat /proc/partitions", root=False, check=False)
                for line in parts_text.splitlines():
                    parts = line.split()
                    if len(parts) >= 4 and parts[3] == "sda" and parts[2].isdecimal():
                        blocks = int(parts[2]) * 2
                        sector = SECTOR
                        break
                if not sector or not blocks:
                    sector = SECTOR
                    blocks = 0
        self.total = (blocks * 512 // sector) if blocks and sector else 0
        self.active_slot = slot
        return dict(mode=self.mode, serial=self.serial, **hardware, ram_gib=gib, ram_bytes=ram,
                    storage_bytes=(blocks * 512 if blocks > 0 else None),
                    total_sectors=self.total, sector_size=sector,
                    ota_snapshot_pending=pending,
                    ota_snapshot_unknown=ota_unknown, ota_unknown_reason=ota_reason,
                    current_slot=slot, unlocked=flash_unlocked(props.items()),
                    battery_percent=battery, charging=status in ("Charging", "Full"),
                    has_root=(self.su is not None),
                    display_id=(props.get("ro.build.display.id") or "").strip() or None,
                    **android_version_fields(props),
                    security_patch=props.get("ro.build.version.security_patch"),
                    rollback_index=_integer(props.get("ro.boot.rollback_index", "")))

    def _check_boot_hold(self):
        if getattr(self, "_boot_hold", False) or self._text(HOLD_STATUS) != "0":
            raise boot_slot.BootSlotDamagedError("Recovery 引导盘事务挂起，禁止写入，请勿重启或关机")

    def require_recovery(self):
        self._check_boot_hold()
        if (self.mode != "recovery" or not self.root or self._text("getprop ro.bootmode") != "recovery"
                or self._text("getprop sys.boot_completed") == "1"):
            raise RuntimeError("请进入已解锁的 A 槽或 B 槽 root Recovery")
        slots = {self._text(f"getprop ro.boot.{prop}").strip().lower().removeprefix("_")
                 for prop in ("slot_suffix", "slot")} - {""}
        if len(slots) != 1 or not slots <= {"a", "b"}:
            raise RuntimeError("Recovery 活动槽位缺失或冲突")
        live_slot = slots.pop()
        if self.active_slot is not None and live_slot != self.active_slot:
            raise RuntimeError("Recovery 活动槽位无效或已改变")
        self.active_slot = live_slot
        if (int(self._text(f"blockdev --getss {DISK}")) != SECTOR
                or int(self._text(f"blockdev --getsize64 {DISK}")) != self.total * SECTOR):
            raise RuntimeError("UFS 容量或扇区大小变化")

    def _region(self, start, count):
        return self._shell(f"dd if={DISK} bs=4096 skip={start} count={count} status=none")

    def read_gpt(self):
        a, b = region_sizes(self._region(1, 1))
        return self._region(0, a), self._region(self.total-b, b)

    def write_gpt(self, primary, backup):
        self.require_recovery()
        if (not primary or not backup or len(primary) % SECTOR or len(backup) % SECTOR
                or len(primary) + len(backup) > self.total * SECTOR):
            raise ValueError("GPT 写入范围无效")
        if self._text("awk '$2==\"/data\" {print $1}' /proc/mounts"):
            self._shell("sync && umount /data")
        for start, data in ((self.total-len(backup)//SECTOR, backup), (0, primary)):
            self._shell(f"dd of={DISK} bs=4096 seek={start} conv=notrunc,fsync status=none", input=data)
            if self._region(start, len(data)//SECTOR) != data:
                raise RuntimeError("GPT 回读失败，请保留 Recovery")

    def refresh(self, gpt):
        u_idx = gpt.userdata_index
        if self._text("blockdev --getsize64 " + BY_NAME + "userdata", check=False) != str(
                gpt.userdata.size_bytes):
            self.require_recovery()
            self._adb("reboot", "recovery")
            self._wait_recovery()
        for index, p in gpt.partitions.items():
            if index < u_idx:
                continue
            node = BY_NAME + p.name
            if (self._text("readlink -f " + node) != DISK + str(index)
                    or self.partition_size(p.name) != p.size_bytes
                    or int(self._text(f"cat /sys/class/block/sda{index}/start")) != p.first_lba * 8):
                raise RuntimeError(f"{p.name} 映射未刷新，请重新进入 Recovery")

    def check_update_mapping(self, table):
        for name in ("unixnu-boot", "macos_nvram"):
            part = table.by_name(name)
            if (self._check_target(name) != DISK + str(part.index)
                    or self.partition_size(name) != part.size_bytes
                    or int(self._text(f"cat /sys/class/block/sda{part.index}/start")) != part.first_lba * 8):
                raise RuntimeError(f"{name} 升级分区映射已变化")


    def verify_root_contents(self, table, policy):
        from . import root_policy
        part = table.by_name("unixnu-root")
        node = self._check_target(part.name)
        if (node != DISK + str(part.index) or self.partition_size(part.name) != part.size_bytes
                or int(self._text(f"cat /sys/class/block/sda{part.index}/start")) != part.first_lba * 8):
            raise RuntimeError("根分区映射与 GPT 不符")
        header = self._shell(f"dd if={node} bs={root_policy.SECTOR} count=1 status=none")
        for name, offset, length, digest in root_policy.validate_index(header, part.size_bytes, policy):
            actual = self._text(f"set -o pipefail; dd if={node} bs=4M iflag=skip_bytes,count_bytes "
                                f"skip={offset} count={length} status=none | sha256sum", timeout=7200)
            if actual.split()[0] != digest.hex():
                raise ValueError(f"根窗口内容错误 {name}")

    def partition_size(self, name):
        return int(self._text("blockdev --getsize64 " + BY_NAME + name))

    def read_partition(self, name):
        if self.partition_size(name) > 256 << 20:
            raise ValueError("分区超出内存读取限制")
        return self._shell(f"dd if={BY_NAME}{name} bs=1M status=none", timeout=180)

    def update_blocks(self, name, size):
        """Read a stable mapping in bounded pieces on a reconnected host."""
        node = self._check_target(name)
        if self.partition_size(name) != size or size % SECTOR:
            raise ValueError("升级分区容量已变化")
        stride = 8 << 20
        for start in range(0, size, stride):
            length = min(stride, size - start)
            data = self._shell(f"dd if={node} bs={SECTOR} skip={start // SECTOR} "
                               f"count={length // SECTOR} status=none", timeout=180)
            if len(data) != length:
                raise RuntimeError(f"{name} 残留分段读取不完整")
            yield data

    def dump_esp(self, path):
        with path.open("wb") as stream:
            self._shell(f"dd if={BY_NAME}unixnu-boot bs=4M status=none", stdout=stream, timeout=600)
        if self.digest("unixnu-boot", GIB) != file_sha256(path):
            raise RuntimeError("原 ESP 读取校验失败")

    def _check_target(self, name):
        from .executor import ALL_BOOT_PARTITIONS

        if name not in {"userdata", "metadata", *ALL_BOOT_PARTITIONS,
                        "unixnu-root", "unixnu-data", "unixnu-boot", "macos_nvram"}:
            raise ValueError("写入目标不在许可范围")
        path = self._text("readlink -f " + BY_NAME + name)
        if not re.fullmatch(r"/dev/block/sd[a-z][1-9][0-9]*", path):
            raise RuntimeError("分区节点无效")
        labels = self._text(f"cat /sys/class/block/{Path(path).name}/uevent").splitlines()
        lun0_only = name in {"userdata", "unixnu-boot", "macos_nvram", "unixnu-root", "unixnu-data"}
        if f"PARTNAME={name}" not in labels or (lun0_only and not path.startswith(DISK)):
            raise RuntimeError(f"{name} 分区映射不符")
        return path

    def write_partition(self, name, path):
        self.require_recovery()
        if name in ("userdata", "metadata"):
            raise ValueError("禁止直接写入 Android 数据分区")
        node = self._check_target(name)
        with path.open("rb") as stream:
            self._shell(f"mkdir {WRITE_HOLD} || exit 1; "
                        f"dd of={node} bs=4M conv=notrunc,fsync status=none; "
                        f"rc=$?; rmdir {WRITE_HOLD} || exit 1; exit $rc",
                        stdin=stream, timeout=14400)

    def digest(self, name, size):
        return self._text(f"set -o pipefail; dd if={BY_NAME}{name} bs=4M iflag=count_bytes "
                          f"count={size} status=none | sha256sum", timeout=7200).split()[0]

    def check_metadata_target(self):
        self._check_target("metadata")
        size = self.partition_size("metadata")
        if not 0 < size <= 128 << 20 or size % SECTOR:
            raise ValueError("metadata 容量不在可验证范围内")
        return size

    def discard_installed_volume(self, table, name):
        """在提交原厂 GPT 前先清零并丢弃当前双系统数据卷头部，避免切表后残留旧缩容文件系统头。"""
        from .layout import detect_layout
        kind = detect_layout(table)
        allowed = ("userdata", "unixnu-root", "unixnu-data") if kind == "installed_v2" else ("userdata",)
        if (name not in allowed or kind not in ("installed_v2", "installed_legacy")
                or self.read_gpt() != (table.primary, table.backup)):
            raise ValueError("恢复清理前的原始布局不符")
        self.require_recovery()
        node = self._check_target(name)
        part = table.by_name(name)
        if (node != DISK + str(part.index)
                or self.partition_size(name) != part.size_bytes
                or int(self._text(f"cat /sys/class/block/sda{part.index}/start")) != part.first_lba * 8):
            raise ValueError(f"恢复清理分区范围不符 {name}")
        mount = "/data" if name == "userdata" else ""
        umount_cmd = f"if grep -q ' {mount} ' /proc/mounts; then umount {mount}; fi; " if mount else ""
        head_sectors = min(256, max(1, part.size_bytes // SECTOR))
        self._text(
            f"set -e; {umount_cmd}"
            f"dev=$(readlink -f {BY_NAME}{name}); test \"$dev\" = {node}; test -b \"$dev\"; "
            'test -z "$(ls /sys/class/block/$(basename "$dev")/holders)"; '
            f'blkdiscard "$dev"; '
            f'dd if=/dev/zero of="$dev" bs={SECTOR} count={head_sectors} conv=notrunc,fsync status=none; sync',
            timeout=900,
        )

    def erase(self, name):
        self.require_recovery()
        if name not in ("userdata", "metadata"):
            raise ValueError("禁止清除该分区")
        mount = "/data" if name == "userdata" else "/metadata"
        node = self._check_target(name)
        if name == "metadata":
            size = self.check_metadata_target()
            operation = (f'test "$(blockdev --getsize64 "$dev")" = {size}; '
                         f'dd if=/dev/zero of="$dev" bs={SECTOR} count={size // SECTOR} '
                         'conv=notrunc,fsync status=none')
        else:
            head_sectors = 256  # 1 MiB: 确定性清零旧缩容 F2FS 超级块与加密元数据头
            operation = (f'blkdiscard "$dev"; '
                         f'dd if=/dev/zero of="$dev" bs={SECTOR} count={head_sectors} '
                         'conv=notrunc,fsync status=none')
        self._text(f"set -e; if grep -q ' {mount} ' /proc/mounts; then umount {mount}; fi; "
                   f"dev=$(readlink -f {BY_NAME}{name}); test \"$dev\" = {node}; test -b \"$dev\"; "
                   'test -z "$(ls /sys/class/block/$(basename "$dev")/holders)"; '
                   + operation + "; sync", timeout=900)
        if name == "metadata" and (self.partition_size(name) != size
                                   or self.digest(name, size) != _zero_digest(size)):
            raise RuntimeError("metadata 清空回读失败")

    @staticmethod
    def esp_root_policy(esp):
        from . import root_policy
        _fat32(esp)
        with tempfile.TemporaryDirectory() as tmp:
            kernel = Path(tmp) / "kernel.macho"
            policy = Path(tmp) / "kernel.macho.vroot"
            for target in (kernel, policy):
                subprocess.run(["mcopy", "-i", esp, "::/EFI/UniXNU/Payloads/" + target.name, target],
                               check=True, capture_output=True)
            return root_policy.load(policy, check_tables=False, kernel=kernel)

    def validate_install_images(self, root, data, esp):
        from . import root_policy
        with data.open("rb") as source:
            head = source.read(SECTOR)
        if len(head) != SECTOR or head[32:36] != b"NXSB":
            raise ValueError("Data 缺少 APFS 容器头")
        block, count = struct.unpack_from("<IQ", head, 36)
        if block not in (4096, 8192, 16384, 32768, 65536) or not 0 < count * block <= data.stat().st_size:
            raise ValueError("Data 容器容量不符")
        root_policy.check_windows(root, self.esp_root_policy(esp), verify_images=True)

    def shrink(self, before, new_size):
        self.require_recovery()
        part = before.userdata
        old_size = part.size_bytes
        raw = self._check_target("userdata")
        def check_mapping():
            self.require_recovery()
            sysfs = f"/sys/class/block/{Path(raw).name}"
            if (raw != DISK + str(part.index) or self._check_target("userdata") != raw
                    or int(self._text(f"cat {sysfs}/start")) * 512 != part.first_lba * SECTOR
                    or int(self._text(f"cat {sysfs}/size")) * 512 != old_size
                    or self.partition_size("userdata") != old_size
                    or self.read_gpt() != (before.primary, before.backup)):
                raise RuntimeError("Recovery userdata 范围或原厂分区表已改变")
        check_mapping()
        tool = "f2fs-shrink"
        if self.helper:
            tool = "/tmp/f2fs-shrink-" + uuid4().hex
            self._adb("push", str(self.helper), tool)
            if self._text("sha256sum " + tool).split()[0] != file_sha256(self.helper):
                raise RuntimeError("缩容工具摘要不符")
            self._shell("chmod 700 " + tool)
        probe = json.loads(self._text(f"{tool} probe {raw}"))
        blocks = int(probe["blocks"])
        limit = new_size // SECTOR
        if probe["partition_bytes"] != old_size or limit >= old_size // SECTOR:
            raise RuntimeError("F2FS 原始容量不符")
        expected = blocks - max(0, (blocks-limit + 511)//512)*512
        check_mapping()
        self._shell(f"{tool} shrink {raw} {old_size} {blocks} {limit}", timeout=7200)
        self._shell("sync && umount /data")
        self._shell(f"{tool} offline {raw} {old_size} {expected} {limit} "
                    + shlex.quote(probe["mapped"]))

    def _wait_recovery(self):
        time.sleep(3)
        self._adb("wait-for-recovery", timeout=600)
        old_total, old_slot = self.total, self.active_slot
        device = self.query()
        if old_slot != device["current_slot"]:
            raise RuntimeError("重新连接后的活动槽位已改变")
        if not device["unlocked"] or self.total != old_total:
            raise RuntimeError("重新连接后的设备状态变化")
        self.require_recovery()

    def trial_boot(self, image):
        before = boot_guard.load(self.read_partition("macos_nvram"))
        if before.slot < 0:
            raise RuntimeError("启动计数记录无效，未执行试启动")
        self.require_recovery()
        self._adb("reboot", "bootloader")
        self._run("fastboot", "boot", str(image), timeout=150)
        print(f"试启动后请等待桌面加载，再返回 {self.active_slot.upper()} 槽 Recovery 读取启动计数。", flush=True)
        self._wait_recovery()
        return boot_guard.confirmed_trial(self.read_partition("macos_nvram"), before)

    def switch(self, target, no_reboot):
        self._check_boot_hold()
        command = "sh -s -- next " + target + (" --no-reboot" if no_reboot else "")
        self._shell(command, input=SWITCH.read_bytes().replace(b"\r\n", b"\n"))

    def _boot_mapping(self, name):
        part = Path(self._check_target(name)).name
        match = re.fullmatch(r"(sd[a-z]+)([1-9][0-9]*)", part)
        if not match:
            raise ValueError(f"无法识别引导盘节点 {part}")
        parent, number = match.groups()
        fields = dict(line.split("=", 1) for line in self._text(
            f"cat /sys/class/block/{part}/uevent").splitlines() if "=" in line)
        if fields.get("PARTN", number) != number or fields.get("PARTNAME") != name:
            raise ValueError(f"引导分区映射异常 {part}")
        sector = int(self._text(f"cat /sys/class/block/{parent}/queue/logical_block_size"))
        if sector not in (512, 4096):
            raise ValueError("无效的引导盘扇区大小")

        def sectors(node, key):
            value, remainder = divmod(int(self._text(f"cat /sys/class/block/{node}/{key}")) * 512, sector)
            if value <= 0 or remainder:
                raise ValueError(f"引导盘 {node}/{key} 未按扇区对齐")
            return value

        start = sectors(part, "start")
        return (parent, sector, sectors(parent, "size")), (int(number), start, start + sectors(part, "size") - 1)

    def _boot_lun(self, slot):
        self.require_recovery()
        slot = normalize_slot(slot)
        if slot != self.active_slot:
            raise ValueError("请求标记的槽位与 Recovery 不符")
        geometry, expected, other = self.boot_geometry(slot)
        return _AdbSectorDisk(self, *geometry), expected, other

    def boot_geometry(self, slot):
        geometry, expected = self._boot_mapping("boot_" + slot)
        other_geometry, other = self._boot_mapping("boot_b" if slot == "a" else "boot_a")
        if geometry[0] == Path(DISK).name:
            raise ValueError("引导盘不能与重分区主盘共用 LUN")
        if other_geometry != geometry:
            raise ValueError("两个引导分区必须位于同一 UFS LUN")
        return geometry, expected, other

    def describe_boot_slot(self, slot):
        disk, expected, other = self._boot_lun(slot)
        return boot_slot.describe_slot(boot_slot.read_boot_pair(disk, slot, expected, other), expected[0])

    def verify_boot_success(self, slot):
        disk, expected, other = self._boot_lun(slot)
        boot_slot.verify_success(boot_slot.read_boot_pair(disk, slot, expected, other), expected[0])

    def preflight_boot_slot(self, slot):
        disk, expected, other = self._boot_lun(slot)
        _, primary = boot_slot.read_boot_pair(disk, slot, expected, other)
        value = primary.entries[primary.slot_byte_offset(expected[0])]
        if value != boot_slot.compute_marked_slot_byte(value):
            disk.probe_write()

    def mark_boot_slot_successful(self, slot: str, *, backup_dir: Path) -> bool:
        dst = Path(backup_dir) / "boot-lun-gpt"
        hold = dst / "installer-hold"
        boot_slot.check_hold(hold)
        disk, expected, other = self._boot_lun(slot)

        def save(copies):
            for lba, blob in (run for copy in copies for run in copy.runs()):
                path = dst / f"sector-{lba}.bin"
                atomic_write(path, blob)
                if path.read_bytes() != blob:
                    raise ValueError(f"主机端 GPT 扇区备份 {path.name} 校验失败")
            # Exercise all output flags with zero blocks before the first real write.
            disk.probe_write()

        with boot_slot.hold_during_write(hold):
            self._shell(f"mkdir {REMOTE_HOLD}")
            try:
                result = boot_slot.mark_boot_slot(disk, slot=slot, expected_part=expected,
                                                  other_part=other, backup_cb=save)
            except boot_slot.BootSlotDamagedError as exc:
                self._boot_hold = True
                raise boot_slot.BootSlotDamagedError(f"{exc} 原始扇区备份 {dst}") from exc
            finally:
                if not getattr(self, "_boot_hold", False):
                    try:
                        self._shell(f"rmdir {REMOTE_HOLD}")
                    except BaseException as error:
                        self._boot_hold = True
                        raise boot_slot.BootSlotDamagedError(
                            f"无法解除引导盘保护，请勿重启或关机，先核对备份 {dst}") from error
        return result


class _AdbSectorDisk:
    physical = True

    def __init__(self, host, parent, sector, total_sectors):
        self.host, self.dev = host, f"/dev/block/{parent}"
        self.sector, self.total_sectors = sector, total_sectors

    def read(self, lba, count):
        data = self.host._shell(
            f"dd if={self.dev} bs={self.sector} skip={lba} count={count} iflag=direct status=none")
        if len(data) != count * self.sector:
            raise ValueError(f"远端扇区 {lba} 读取不完整")
        return data

    def _output(self, lba, count):
        return (f"dd of={self.dev} bs={self.sector} seek={lba} count={count} "
                "iflag=fullblock oflag=direct conv=notrunc,fsync status=none")

    def probe_write(self):
        self.host._shell(self._output(0, 0) + " if=/dev/null")

    def write(self, lba, data):
        if len(data) != self.sector or not 0 < lba < self.total_sectors:
            raise ValueError("远端扇区写入范围不符")
        self.host._shell(self._output(lba, 1), input=data)

    def flush(self):
        self.host._shell("sync")
