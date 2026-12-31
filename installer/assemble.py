# SPDX-License-Identifier: BSD-2-Clause-Patent
# Copyright (c) 2026, UniXNU contributors. All rights reserved.
"""板级安装和升级计划。镜像逐个写入，升级不打开根分区或数据卷。"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zlib

from . import _toml as tomllib
from . import device_firmware, macos_seed, maintenance, root_policy
from .apple_inputs import (CHUNK, MAX_RAM_STAGING_MIB, ROOT, ROOT_COMPONENTS, _guard_target,
                           decode_kernelcache, unwrap_im4p)
from .baseline import normalize_slot
from .layout import BOARD, CFG, SECTOR
from .prebuilt import audit_adt_runtime, audit_boot_config, extract_archive, require_board_userland, verify_release_dir, wifi_kernel_identity
from .state import atomic_write, file_sha256, work_lock

MIB = 1 << 20
TRUST = tuple(BOARD["payload"]["runtime"]["trust_components"])
BOOT_INPUTS = ("KernelCache", *TRUST)
COMMON_STEPS = ("extract_vendor_firmware", "prelink_kernel", "compose_addon_and_trustcache",
                "stamp_adt_and_vroot")
INSTALL_STEPS = ("stage_root_windows", "seed_data_volume")
FINAL_STEPS = ("build_boot_fat", "hook_boot_a")

APPLE_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_APPLE_TRANSLATION = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", APPLE_BASE32)
NVRAM_V3_BANK_SIZE = 0x10000
NVRAM_APPLE_GUID = bytes.fromhex("4D1EDE0538C74A6A9CC64BCCA8B38C14")


@dataclass(frozen=True)
class RootWindow:
    name: str
    source: Path
    offset: int
    size: int


@dataclass(frozen=True)
class AssemblyPlan:
    prebuilt_dir: Path
    apple_cache_dir: Path
    work_dir: Path
    mode: str
    identity: dict
    manifest: dict
    inputs: dict
    steps: tuple[str, ...]
    windows: tuple[RootWindow, ...]
    firmware_dir: Path | None
    root_device: Path | None
    data_device: Path | None
    boot_device: Path | None
    dry_run: bool
    seed_settings: dict = field(default_factory=dict, repr=False)
    slot: str = "a"
    require_device_inputs: bool = False
    reference_utc: int | None = None
    reference_utc_anchor: tuple[float, float] | None = None

    @property
    def preserve_previous_efi(self):
        return self.mode == "upgrade"


@dataclass
class AssemblyResult:
    plan: AssemblyPlan
    completed_steps: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    outputs: dict = field(default_factory=dict)


def wifi_mac_from_ecid(ecid: bytes) -> bytes:
    """与板级 WifiProbe/ShengEthernet 驱动完全一致的 FNV-1a 派生 Wi-Fi/en0 MAC。"""
    if len(ecid) != 8 or not any(ecid):
        raise ValueError("需要有效的 8 字节 unique-chip-id")
    value = 0xCBF29CE484222325
    for byte in ecid:
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    address = bytearray(value.to_bytes(8, "little")[:6])
    address[0] = (address[0] & 0xFE) | 2
    return bytes(address)


def apple_identity_from_ecid(ecid: bytes) -> dict[str, str]:
    """安装、离线暂存和 OTA 都能取得原始 8 字节 ECID，无需另外持久化随机身份。"""
    if len(ecid) != 8 or not any(ecid):
        raise ValueError("需要有效的 8 字节 unique-chip-id")

    def code(label, length):
        digest = hashlib.sha256(b"caihong/" + label + b"\0" + ecid).digest()
        return base64.b32encode(digest).decode("ascii")[:length].translate(_APPLE_TRANSLATION)

    return {"board_serial": code(b"serial", 10), "mlb": code(b"mlb", 17)}


def derive_device_identity(tablet_serial):
    if not isinstance(tablet_serial, str) or not tablet_serial.strip():
        raise ValueError("缺少平板序列号")
    seed = hashlib.sha256(tablet_serial.strip().encode()).digest()

    def derive(label):
        return hashlib.sha256(b"caihong/" + label + b"\0" + seed).digest()

    def mac(label):
        address = bytearray(derive(label)[:6])
        address[0] = (address[0] & 0xfc) | 2
        return address.hex(":")

    ecid = bytearray(derive(b"ecid")[:8])
    ecid[0] |= 1  # 确保非零确定性 64 位芯片标识
    codes = apple_identity_from_ecid(bytes(ecid))
    # prebuilt.audit_adt_template 使用此保留名称查询已发布的槽宽。直到所有
    # 固定偏移完成写入前，保留 12 字节序列号槽和原有可选 NUL。
    if tablet_serial == "template":
        codes["board_serial"] = codes["board_serial"].ljust(12, "\0")
    return dict(wifi_mac=wifi_mac_from_ecid(bytes(ecid)).hex(":"), bt_mac=mac(b"bluetooth"),
                unique_chip_id=ecid.hex().upper(),
                **codes,
                system_uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, "org.unixnu.caihong:" + seed.hex())).upper())


def v3_nvram_bank(mlb: str, rom: bytes) -> bytes:
    """IODTNVRAM NVV3，16 KiB system 和 48 KiB common，变量按字节连续排列。"""
    if not re.fullmatch(f"[{APPLE_BASE32}]{{17}}", mlb) or len(rom) != 6 or not any(rom):
        raise ValueError("无效的 MLB 或 ROM")
    bank = bytearray(struct.pack("<IIIBBBBII", 0x4E565633, NVRAM_V3_BANK_SIZE, 1,
                                 0, 0, 1, 0, 0x4000, 0xC000))
    for name, value in ((b"MLB\0", mlb.encode("ascii")), (b"ROM\0", rom)):
        bank.extend(struct.pack("<HBBIII16sI", 0x55AA, 0x7F, 0, 0, len(name), len(value),
                                NVRAM_APPLE_GUID, zlib.crc32(value)))
        bank.extend(name)
        bank.extend(value)
    return bytes(bank).ljust(NVRAM_V3_BANK_SIZE, b"\xff")


def _check_module(data):
    if len(data) < 24:
        raise ValueError("信任缓存头截断")
    version, _, count = struct.unpack_from("<I16sI", data)
    if version != 2 or len(data) != 24 + count * 24:
        raise ValueError("信任缓存 v2 长度或版本无效")
    previous = b""
    for at in range(24, len(data), 24):
        key = data[at:at + 20]
        if not 1 <= data[at + 20] <= 4 or previous >= key:
            raise ValueError("信任缓存哈希类型或顺序无效")
        previous = key


def merge_compacted_trustcache(base_modules, extra_cdhashes, output_path):
    modules = []
    for item in base_modules:
        raw = Path(item).read_bytes() if isinstance(item, (str, os.PathLike)) else bytes(item)
        module = unwrap_im4p(raw) if raw.startswith(b"\x30") else raw
        _check_module(module)
        modules.append(module)
    if len(modules) != 3:
        raise ValueError("需要三个 Apple v2 信任模块")
    hashes = set()
    for value in extra_cdhashes:
        if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{40}", value):
            value = bytes.fromhex(value)
        if not isinstance(value, bytes) or len(value) != 20:
            raise ValueError("cdhash 必须为 20 字节或 40 位十六进制")
        hashes.add(value)
    for module in modules:
        for at in range(24, len(module), 24):
            hashes.discard(module[at:at + 20])
    if not hashes:
        raise ValueError("缺少独立的工程 cdhash")
    keys = sorted(hashes)
    ident = uuid.uuid5(uuid.NAMESPACE_URL, "org.unixnu.owner:" + "".join(h.hex() for h in keys))
    modules.append(struct.pack("<I16sI", 2, ident.bytes, len(keys))
                   + b"".join(h + b"\x02\0\0\0" for h in keys))
    offsets, cursor = [], 20
    for module in modules:
        offsets.append(cursor)
        cursor += len(module)
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        candidate = Path(temp) / "bundle"
        candidate.write_bytes(struct.pack("<5I", 4, *offsets) + b"".join(modules))
        data = candidate.read_bytes()
        count, *starts = struct.unpack_from("<5I", data)
        if count != 4 or starts != offsets or len(data) != cursor:
            raise ValueError("信任缓存回读头无效")
        for i, (start, end) in enumerate(zip(starts, starts[1:] + [cursor])):
            if start % 4 or data[start:end] != modules[i]:
                raise ValueError("信任模块回读不一致")
            _check_module(data[start:end])
        candidate.replace(dest)
    return dest


def _publish_files(pairs):
    """候选文件与目标同卷。后续替换失败时按相反顺序恢复旧版。"""
    undo = []
    try:
        for source, dest in pairs:
            if dest.is_symlink():
                raise ValueError(f"目标是符号链接 {dest}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            backup = source.parent / (".previous-" + uuid.uuid4().hex)
            if dest.exists():
                dest.replace(backup)
            undo.append((dest, backup))
            source.replace(dest)
    except BaseException:
        for dest, backup in reversed(undo):
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink(missing_ok=True)
            if backup.exists():
                backup.replace(dest)
        raise


def build_boot_fat_tree(stage_dir, *, kernel_path, adt_path, addon_path, trustcache_path,
                        vroot_path, unixnu_toml_text, previous_efi_dir=None,
                        maintenance_dir=None):
    stage = Path(stage_dir)
    efi = stage / "EFI"
    if efi.is_symlink() or (efi / "PREV").is_symlink() or (efi / "MAINT").is_symlink():
        raise ValueError("EFI 路径禁止链接")
    stage.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=stage.parent) as tmp:
        current = Path(tmp) / "UniXNU"
        payload = current / "Payloads"
        payload.mkdir(parents=True)
        for suffix, source in (("", kernel_path), (".adt", adt_path), (".gpuaddon", addon_path),
                               (".trustcache", trustcache_path), (".vroot", vroot_path)):
            shutil.copyfile(source, payload / ("kernel.macho" + suffix))
        (current / "unixnu.toml").write_bytes(unixnu_toml_text.encode("utf-8"))
        pairs = [(current, efi / "UniXNU")]
        if maintenance_dir is not None:
            maint_src = Path(maintenance_dir)
            maintenance.verify_maintenance_dir(maint_src)
            maint_stage = Path(tmp) / "MAINT"
            maint_stage.mkdir(parents=True)
            for fname in (maintenance.MAINTENANCE_MANIFEST_NAME, maintenance.MAINTENANCE_IMAGE_NAME):
                shutil.copyfile(maint_src / fname, maint_stage / fname)
            pairs.append((maint_stage, efi / "MAINT"))
        if previous_efi_dir is not None:
            old = Path(previous_efi_dir)
            if (old / "EFI").is_dir():
                old /= "EFI"
            if old.name.casefold() != "unixnu":
                old /= "UniXNU"
            if old.is_symlink() or not old.is_dir():
                raise ValueError("升级缺少原 EFI/UniXNU")
            previous = Path(tmp) / "previous"

            def ignore(directory, names):
                skipped = [name for name in names if name.casefold() == "prev"]
                for name in set(names) - set(skipped):
                    if (Path(directory) / name).is_symlink():
                        raise ValueError("旧 EFI 树包含链接")
                return skipped

            shutil.copytree(old, previous, ignore=ignore)
            pairs.insert(0, (previous, efi / "PREV/UniXNU"))
        _publish_files(pairs)
    return efi / "UniXNU"


def _apple_files(cache, mode):
    files = {}
    required = list(BOOT_INPUTS)
    if mode == "install":
        required.extend(ROOT_COMPONENTS.values())
    for receipt in cache.glob("*.json"):
        try:
            record = json.loads(receipt.read_bytes())
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        component = record.get("component")
        component = ROOT_COMPONENTS.get(component, component)
        if component not in required or record.get("build", BOARD["ipsw"]["build"]) != BOARD["ipsw"]["build"]:
            continue
        source = receipt.with_suffix("")
        if not source.is_file() or source.name.endswith(".aea"):
            continue
        if record.get("sha256") != file_sha256(source):
            raise ValueError(f"Apple 缓存摘要错误 {component}")
        files[component] = source
    aliases = {v: k for k, v in ROOT_COMPONENTS.items()}
    aliases.update({TRUST[1]: "SystemTrustCache", TRUST[2]: "AppTrustCache"})
    for component in required:
        if component in files:
            continue
        short = aliases.get(component, component)
        names = [short, component]
        if component == "KernelCache":
            names.insert(0, "kernelcache.decompressed")
        suffixes = ("", ".raw.dmg", ".dmg", ".img", ".raw", ".im4p", ".bin", ".trustcache")
        for name in names:
            for suffix in suffixes:
                path = cache / (name + suffix)
                if path.is_file() and path.stat().st_size:
                    files[component] = path
                    break
            if component in files:
                break
        else:
            raise ValueError(f"缺少 Apple 输入 {component}")
    return files


def plan_assembly(prebuilt_dir, apple_cache_dir, work_dir, *, mode="install", serial=None,
                  firmware_dir=None, root_device=None, data_device=None, boot_device=None,
                  dry_run=False, seed_settings=None, slot="a",
                  require_device_inputs=False, reference_utc=None,
                  reference_utc_anchor=None):
    slot = normalize_slot(slot)
    if mode not in ("install", "upgrade"):
        raise ValueError("仅支持 install 或 upgrade")
    settings = macos_seed.normalize_settings(seed_settings) if mode == "install" else {}
    if serial is None:
        from scripts.pad_device_identity import resolve_serial
        serial = resolve_serial(autodetect=False)
    identity = derive_device_identity(serial)
    release, cache, work = (Path(p).absolute() for p in (prebuilt_dir, apple_cache_dir, work_dir))
    manifest = verify_release_dir(release)
    missing = {"boot", "kernel", "userland"} - manifest["archives"].keys()
    if missing:
        raise ValueError("缺少预构建包 " + ", ".join(sorted(missing)))
    inputs = _apple_files(cache, mode)
    steps = COMMON_STEPS
    windows = []
    root = data = None
    boot = Path(boot_device) if boot_device else work / "boot.fat"
    boot_image = work / f"boot_{slot}.img"
    protected = {Path(p).resolve() for p in (root_device, data_device) if p is not None}
    if boot.resolve() in protected or boot.resolve() == boot_image.resolve():
        raise ValueError("启动卷与其他目标重叠")
    if mode == "install":
        root = Path(root_device) if root_device else work / "unixnu-root.img"
        data = Path(data_device) if data_device else work / "unixnu-data.img"
        _guard_target(root)
        if len({p.resolve() for p in (root, data, boot, boot_image)}) != 4:
            raise ValueError("根、数据和启动目标必须分离")
        cursor = MIB
        for name, component in ROOT_COMPONENTS.items():
            source = inputs[component]
            size = source.stat().st_size
            if not size or cursor % SECTOR:
                raise ValueError("根窗口大小或偏移无效")
            if size > MAX_RAM_STAGING_MIB * MIB:
                _guard_target(source)
            windows.append(RootWindow(name, source, cursor, size))
            cursor += (size + MIB - 1) // MIB * MIB
        if cursor > CFG["root_gib"] << 30:
            raise ValueError("根窗口超出板级分区容量")
        steps += INSTALL_STEPS
    sources = {path.resolve() for path in inputs.values()}
    if firmware_dir is not None:
        sources.add((Path(firmware_dir) / f"boot_{slot}.img").resolve())
    for target in (root, data, boot, boot_image):
        if target is None:
            continue
        if target.resolve() in sources or (target.exists() and not (target.is_file() or target.is_block_device())):
            raise ValueError(f"组装目标无效或覆盖输入 {target}")
    return AssemblyPlan(release, cache, work, mode, identity, manifest, inputs, steps + FINAL_STEPS,
                        tuple(windows), Path(firmware_dir) if firmware_dir else None,
                        root, data, boot, dry_run, settings, slot,
                        bool(require_device_inputs), reference_utc, reference_utc_anchor)


def _write_root_index(stream, index):
    """A stale SHNGROOT must be invalid on disk before any window changes."""
    stream.seek(0)
    if len(index) != SECTOR or stream.write(index) != SECTOR:
        raise OSError("根窗口索引写入不完整")
    stream.flush()
    os.fsync(stream.fileno())
    stream.seek(0)
    if stream.read(SECTOR) != index:
        raise OSError("根窗口索引回读不符")


def _stage_windows(plan, target, policy_dir):
    """按 UniXNU userdata.py 的 SHNGROOT 格式，最后提交带摘要的首扇区。"""
    _guard_target(target)
    windows = list(plan.windows)
    if tuple(w.name for w in windows) != root_policy.NAMES:
        raise ValueError("根窗口不完整或次序错误")
    cursor = MIB
    for window in windows:
        if window.offset != cursor or window.size <= 0:
            raise ValueError(f"{window.name} 根窗口边界无效")
        cursor += (window.size + MIB - 1) // MIB * MIB
    for window in plan.windows:
        path = policy_dir / (window.name + ".vroot")
        if path.exists():
            size = path.stat().st_size
            if not size:
                raise ValueError(f"{path.name} 根哈希表为空")
            windows.append(RootWindow(path.name, path, cursor, size))
            cursor += (size + MIB - 1) // MIB * MIB
    if len(windows) not in (3, 6) or cursor > CFG["root_gib"] << 30:
        raise ValueError("根策略对象不完整或超出根分区容量")
    block = target.is_block_device()
    with target.open("r+b" if block else "x+b") as out:
        if block:
            if out.seek(0, os.SEEK_END) < cursor:
                raise ValueError("根分区容量不足")
            _write_root_index(out, bytes(SECTOR))
        else:
            out.truncate(cursor)
        header = bytearray(SECTOR)
        struct.pack_into("<8sIIQ", header, 0, b"SHNGROOT", 2 if len(windows) > 3 else 1, len(windows), cursor)
        for index, window in enumerate(windows):
            out.seek(window.offset)
            digest = hashlib.sha256()
            with window.source.open("rb") as src:
                remaining = window.size
                while remaining:
                    chunk = src.read(min(CHUNK, remaining))
                    if not chunk:
                        raise ValueError("根窗口读取不完整")
                    if out.write(chunk) != len(chunk):
                        raise OSError(f"{window.name} 根窗口写入不完整")
                    digest.update(chunk)
                    remaining -= len(chunk)
                if src.read(1):
                    raise ValueError("根窗口源文件大小变化")
            if index < 3 and digest.hexdigest() != BOARD["root"][window.name.lower() + "_image_sha256"]:
                raise ValueError(f"{window.name} 与板级明文 SHA-256 不符")
            sector, flags = (512, 1) if index < 3 else (SECTOR, 3)
            struct.pack_into("<32sQQII32s", header, 24 + index * 128, window.name.encode(),
                             window.offset, window.size, sector, flags, digest.digest())
        header[-32:] = hashlib.sha256(header[:-32]).digest()
        out.flush()
        os.fsync(out.fileno())
        _write_root_index(out, header)


def _prelink_file(stage, relative):
    path = stage / "kernel/prelink" / relative
    if path.is_file() and not path.is_symlink():
        return path
    raise ValueError(f"缺少预链接文件 {relative}")


BOARD_PRELINK_EXTRA_ROOTS = (
    "com.apple.driver.IOBluetoothHIDDriver",
    "com.apple.driver.AppleCredentialManager",
    "com.apple.driver.FairPlayIOKit",
    "com.apple.IOTextEncryptionFamily",
    "com.apple.kec.Compression",
    "com.apple.kext.triggers",
    "com.apple.filesystems.smbfs",
    "com.apple.driver.AppleUSBAudio",
    "com.apple.driver.AppleUSBCardReader",
    "com.apple.driver.AppleUSBMassStorageInterfaceNub",
    "com.apple.iokit.IOSCSIMultimediaCommandsDevice",
    "com.apple.iokit.IOSCSIReducedBlockCommandsDevice",
    "com.apple.iokit.SCSITaskUserClient",
    "com.apple.filesystems.cd9660",
    "com.apple.filesystems.udf",
    "com.apple.driver.AppleHIDALSService",
    "com.apple.driver.AppleHIDMouse",
    "com.apple.driver.AppleUSBHIDMouse",
    "com.apple.driver.AppleUSBMergeNub",
    "com.apple.driver.usb.AppleUSBHostBillboardDevice",
    "com.apple.driver.usb.AppleUSBHostDeviceSupport",
    "com.apple.driver.usb.AppleUSBHostiOSDevice",
    "com.apple.driver.usb.networking",
    "com.apple.driver.usb.cdc",
    "com.apple.driver.usb.cdc.ecm",
    "com.apple.driver.usb.cdc.ncm",
    "com.apple.driver.usb.ethernet.asix",
    "com.apple.driver.usb.realtek8153patcher",
    "com.apple.iokit.IOUserEthernet",
    "com.apple.macos.driver.AppleUSBEthernetHost",
    "com.apple.driver.usb.cdc.acm",
    "com.apple.driver.usb.serial",
    "com.apple.iokit.IOVideoFamily",
    # 游戏手柄、Apple 蓝牙妙控鼠板多点手势、访达网络文件系统（WebDAV/SMB/AutoFS）与 L2TP/PPPoE VPN 原生驱动
    "com.apple.iokit.IOGameControllerFamily",
    "com.apple.driver.AppleGameControllerPersonality",
    "com.apple.driver.AppleBluetoothMultitouch",
    "com.apple.driver.AppleMultitouchDriver",
    "com.apple.driver.AppleActuatorDriver",
    "com.apple.filesystems.webdav",
    "com.apple.filesystems.autofs",
    "com.apple.nke.l2tp",
    "com.apple.nke.pppoe",
)


PRELINK_FILES = (
    "emit_prelink.py", "fileset_emit.py", "fileset_layout.py", "fileset_match.py",
    "fileset_names.py", "fileset_segmented.py", "fileset_shape.py", "kc_image.py",
    "native_prelink.py", "fixtures/fileset-26C5035r-symbols.json",
)


def validate_prelink_kit(kit):
    """Bind entry point, dependencies and symbol map to the board wrapper."""
    digest = hashlib.sha256()
    for rel in sorted(PRELINK_FILES):
        path = kit / rel
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"预链接套件缺少 {rel}")
        data = path.read_bytes().replace(b"\r\n", b"\n")
        digest.update(rel.encode() + b"\0" + hashlib.sha256(data).digest())
    if digest.hexdigest() != BOARD["kernel"]["prelink"]["kit_sha256"]:
        raise ValueError("预链接工具或符号表与板级版本不匹配")


def validate_prelink_inputs(stage):
    kit = _prelink_file(stage, "kits/XnuPrelink/fileset_segmented.py").parent
    validate_prelink_kit(kit)
    for script in kit.rglob("*.py"):
        try:
            compile(script.read_bytes(), str(script), "exec", dont_inherit=True)
        except (ValueError, SyntaxError) as exc:
            raise ValueError(f"预链接脚本无法解析 {script.name}") from exc
    profile = _prelink_file(stage, Path("profiles/os") / BOARD["board"]["os_profile"] / "profile.toml")
    with profile.open("rb") as stream:
        defaults = tomllib.load(stream)["kernel"]["prelink"]
    natives = [p for p in (stage / "kernel").rglob("mach.*") if p.is_file()]
    if len(natives) != 1:
        raise ValueError("内核包需要唯一的 mach.* 原生内核")
    roots = defaults.get("roots")
    if not isinstance(roots, list) or not roots or not all(isinstance(r, str) and r.strip() for r in roots):
        raise ValueError("预链接配置缺少有效的 roots")
    record = stage / "kernel/startup.o.json"
    data = json.loads(record.read_text(encoding="utf-8").rstrip().removesuffix(","))
    args = data.get("arguments") if isinstance(data, dict) else None
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("startup.o.json 缺少有效的编译参数")
    required = {"-mkernel", "-fptrauth-function-pointer-type-discrimination", "-fptrauth-block-descriptor-pointers"}
    defines = {arg[2:] for arg in args if arg.startswith("-D")}
    defines.update(value for flag, value in zip(args, args[1:]) if flag == "-D")
    if (not required <= set(args) or "XNU_BOARD_OPD2404=1" not in defines
            or not any(arg.startswith("--target=arm64e-apple-") for arg in args)):
        raise ValueError("startup.o.json 与本板 arm64e 内核编译参数不匹配")
    with natives[0].open("rb") as source:
        wifi_kernel_identity(source)
    return kit, list(dict.fromkeys([*roots, *BOARD_PRELINK_EXTRA_ROOTS])), natives[0]


def _prelink(plan, stage):
    cache = plan.inputs["KernelCache"]
    spec = BOARD["kernel"]["prelink"]
    pin = spec["kernelcache_sha256"]
    if cache.name != "kernelcache.decompressed":
        cache = decode_kernelcache(cache.read_bytes(), stage / "kernelcache.decompressed", expected_sha256=pin)
    elif file_sha256(cache) != pin:
        raise ValueError("KernelCache 与板级摘要不匹配")
    kit, roots, native = validate_prelink_inputs(stage)
    # 板级脚本以自身位置定位工具与编译记录，隔离复制以免改写源码树。
    tree = stage / "prelink"
    script = tree / spec["tool"]
    script.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / spec["tool"], script)
    shutil.copytree(kit, tree / "kits/XnuPrelink")
    record = tree / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/osfmk/DEVELOPMENT/startup.o.json"
    record.parent.mkdir(parents=True)
    shutil.copyfile(stage / "kernel/startup.o.json", record)
    cmd = [sys.executable, script, "--kernel", native, "--prelinked", cache,
           "--slide=0", "--page-size", str(BOARD["arch"]["page_size"]),
           "--early-security-init", spec["early_security_init"]]
    for name in roots:
        cmd.extend(["--root", name])
    subprocess.run([*cmd, "--output", stage / "kernel.macho"], check=True, cwd=tree)
    if not (stage / "kernel.macho").is_file():
        raise ValueError("预链接未产生内核")


def _requires_board_inputs(plan):
    return bool(
        plan.require_device_inputs
        or (plan.root_device and plan.root_device.is_block_device())
        or (plan.boot_device and plan.boot_device.is_block_device())
    )


def _compose(plan, stage):
    require_board_userland(stage / "userland")
    if _requires_board_inputs(plan):
        device_firmware.require_wifi_firmware(stage / "vendor/addon")
    settings = getattr(plan, "seed_settings", {})
    _compose_components(plan.inputs, stage, install_id=settings.get("wifi_install_id") or "-")


def _compose_components(inputs, stage, *, install_id=None):
    """校验组件签名，流式写 NGPUADD2 并合并对应的 trustcache。"""
    entries = {}
    for base in (stage / "userland/addon", stage / "vendor/addon"):
        for source in base.rglob("*"):
            if source.is_file():
                name = source.relative_to(base).as_posix()
                if name in entries or source.is_symlink():
                    raise ValueError(f"插件条目冲突或为链接 {name}")
                entries[name] = source
    hashes = json.loads((stage / "userland/cdhashes.json").read_bytes())
    listed = {h.lower() for h in hashes}
    from scripts.stage_pad_dualmode import (COREOS_MARKER, stage_boot_switch_into_addon, stage_companion_into_addon,
                                            stage_osk_into_addon, stage_powerd_into_addon,
                                            stage_rotated_into_addon, stage_torch_into_addon,
                                            stage_wifi_service_into_addon)
    modes = {}
    for package, verify in (("boot-switch", stage_boot_switch_into_addon),
                            ("pad-companion", stage_companion_into_addon),
                            ("pad-osk", stage_osk_into_addon),
                            ("wifi-service", stage_wifi_service_into_addon),
                            ("pad-powerd", stage_powerd_into_addon),
                            ("pad-torch", stage_torch_into_addon),
                            ("pad-rotated", stage_rotated_into_addon)):
        folder = stage / "userland" / package
        if folder.is_dir():
            verified = {}
            report = verify(verified, hashes, folder, required=True)
            required_hashes = [report["cdhash"], *(report.get("extra_cdhashes") or ())]
            if any(h.lower() not in listed for h in required_hashes):
                raise ValueError(f"{package} 缺少签名摘要")
            for name, (mode, _) in verified.items():
                if name in modes:
                    raise ValueError(f"插件条目重复 {name}")
                entries[name] = folder / name
                modes[name] = mode
    if not entries:
        raise ValueError("缺少插件目录")
    # NGPUADD2 只存放文件。仅建立 coreos 目录，启动时从只读系统卷复制真实版本信息。
    # 兼容预置固定目录标记文件（供旧版在线升级器首次升级携带），严格拒绝任何其他 coreos/* 条目。
    for name in list(entries):
        if name.startswith("coreos/"):
            if name != COREOS_MARKER or entries[name].read_bytes() != b"1\n":
                raise ValueError("coreos 视图必须由本机系统卷生成")
    coreos_marker = stage / "os-name-view"
    coreos_marker.write_bytes(b"1\n")
    entries[COREOS_MARKER] = coreos_marker
    modes[COREOS_MARKER] = 0o644
    # Upgrade keeps Data. Always replace the boot-side marker, including
    # when this installation carries no first-boot Wi-Fi profile.
    if install_id is not None:
        name = "etc/wifi/install-id"
        if name in entries:
            raise ValueError("无线安装标识必须由本次组装生成")
        marker = stage / "wifi-install-id"
        marker.write_bytes((install_id + "\n").encode("ascii"))
        entries[name] = marker
        modes[name] = 0o644
    # The kernel consumer rejects the entire archive at the first bad entry.
    if len(entries) > 4096 or any(".." in name or len(name.encode()) >= 160 for name in entries):
        raise ValueError("插件数量或路径超出内核加载限制")
    with (stage / "addon.bin").open("wb") as out:
        out.write(bytes(24))
        for name, source in sorted(entries.items()):
            raw = name.encode() + b"\0"
            if len(raw) > 160:
                raise ValueError(f"插件路径过长 {name}")
            start = out.tell()
            out.write(bytes(24) + raw + bytes(-len(raw) % 8))
            body = out.tell()
            compressor = zlib.compressobj(9)
            with source.open("rb") as stream:
                while chunk := stream.read(1 << 20):
                    out.write(compressor.compress(chunk))
            out.write(compressor.flush())
            length = out.tell() - body
            out.write(bytes(-length % 8))
            end = out.tell()
            out.seek(start)
            executable = (
                "/Contents/MacOS/" in name
                or name.startswith("bin/")
                or (name.startswith("lib/") and name.endswith(".dylib"))
                or source.stat().st_mode & 0o111
            )
            mode = modes.get(name, 0o755 if executable else 0o644)
            out.write(struct.pack("<IIQQ", len(raw), mode, source.stat().st_size, length))
            out.seek(end)
        out.seek(0)
        if end > root_policy.MAX_ADDON:
            raise ValueError("运行时插件超过 DarwinBoot 的 64 MiB 读取上限")
        out.write(struct.pack("<8sIIQ", b"NGPUADD2", len(entries), 0, end))
    merge_compacted_trustcache([inputs[k] for k in TRUST], hashes, stage / "trustcache")


def _walk_adt(data, start, path=(), nodes=None):
    """遍历扁平 Apple Device Tree，强制拒绝同节点重名属性、空属性名及同父节点重名子节点。"""
    if start + 8 > len(data):
        raise ValueError("ADT 节点头截断")
    count, children = struct.unpack_from("<II", data, start)
    pos = start + 8
    properties = {}
    for _ in range(count):
        if pos + 36 > len(data):
            raise ValueError("ADT 属性头截断")
        raw_key, length = struct.unpack_from("<32sI", data, pos)
        length &= 0x7FFFFFFF
        pos += 36
        if pos + length > len(data):
            raise ValueError("ADT 属性内容越界")
        nul = raw_key.find(b"\0")
        key_bytes = raw_key if nul < 0 else raw_key[:nul]
        if nul >= 0 and any(raw_key[nul:]):
            raise ValueError("ADT 属性名尾部包含非零填充字节")
        try:
            prop_name = key_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError("ADT 属性名包含非 ASCII 字符") from exc
        if not prop_name or any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in prop_name):
            raise ValueError(f"ADT 属性名非法: {prop_name!r}")
        if prop_name in properties:
            raise ValueError(f"ADT 节点 {('/' + '/'.join(path)) if path else '/'} 包含重复属性 {prop_name}")
        properties[prop_name] = (pos, length)
        pos += (length + 3) & ~3
    props_end = pos
    name_prop = properties.get("name")
    if not name_prop:
        raise ValueError("ADT 节点缺少 name 属性")
    raw_node_name = bytes(data[name_prop[0]:name_prop[0] + name_prop[1]]).rstrip(b"\0")
    try:
        name = raw_node_name.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("ADT 节点名包含非 ASCII 字符") from exc
    if not name or "/" in name:
        raise ValueError(f"ADT 节点名非法: {name!r}")
    if start == 0:
        cur_path = () if name == "device-tree" else (name,)
    else:
        cur_path = (*path, name)
    seen_children = set()
    for _ in range(children):
        child_end, _cc, _cpe, child_props = _walk_adt(data, pos, cur_path, nodes)
        c_np = child_props["name"]
        child_name = bytes(data[c_np[0]:c_np[0] + c_np[1]]).rstrip(b"\0").decode("ascii")
        if child_name in seen_children:
            raise ValueError(f"ADT 节点 {('/' + '/'.join(cur_path)) if cur_path else '/'} 包含重复的同名子节点 {child_name}")
        seen_children.add(child_name)
        pos = child_end
    if nodes is not None:
        if cur_path in nodes:
            raise ValueError(f"ADT 包含重复节点路径 {cur_path!r}")
        nodes[cur_path] = (start, count, props_end, properties)
    return pos, count, props_end, properties


def audit_text_fixups(data, board=BOARD, nodes=None):
    """核对 26C62 的板级清单及 /chosen 中按零字节分隔的完整记录。"""
    if nodes is None:
        nodes = {}
        if _walk_adt(data, 0, (), nodes)[0] != len(data):
            raise ValueError("ADT 长度不匹配")
    payload = board["payload"]
    if board["ipsw"]["build"] != "26C62" or payload["runtime"]["build"] != "26C62":
        raise ValueError("系统镜像与运行时必须同为 26C62")
    if ("chosen",) not in nodes:
        raise ValueError("ADT 缺少 /chosen 节点")
    if any(path != ("chosen",) and "text-fixups" in node[3] for path, node in nodes.items()):
        raise ValueError("ADT 指令修正只允许出现在 /chosen")
    page_size = board["arch"]["page_size"]
    if page_size != 16384:
        raise ValueError("板级指令清单要求原生 16 KiB 页")
    entries = payload.get("text_fixups")
    if not isinstance(entries, list):
        raise ValueError("text_fixups 必须是列表")
    if len(entries) > 32:
        raise ValueError("指令清单超出内核 32 条上限")
    spans = []
    for entry in entries:
        if not isinstance(entry, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]{1,63},[0-9a-fA-F]{1,16}(?:,(?:[0-9a-fA-F]{8}){1,4}){2}", entry):
            raise ValueError("指令修正记录格式无效")
        name, offset, before, after = entry.split(",")
        start = int(offset, 16)
        end = start + len(before) // 2
        if (len(before) != len(after) or before.lower() == after.lower() or start % 4
                or end > 1 << 63 or start // page_size != (end - 1) // page_size
                or any(name == n and a < end and start < b for n, a, b in spans)):
            raise ValueError("指令修正长度、范围或对齐无效")
        spans.append((name, start, end))
    if entries != BOARD["payload"]["text_fixups"]:
        raise ValueError("生成配置不符合 26C62 板级清单")
    expected = b"".join(entry.encode("ascii") + b"\0" for entry in entries)
    prop = nodes[("chosen",)][3].get("text-fixups")
    if prop is not None:
        pos, size = prop
        if not expected or data[pos:pos + size] != expected:
            raise ValueError("ADT 指令修正与 26C62 板级清单不符")
    elif expected:
        raise ValueError("ADT 缺少板级指令修正")


def _set_adt_property(adt: bytearray, node_path: tuple[str, ...], prop_name: str, value: bytes) -> None:
    """向指定 ADT 节点写入或替换属性，并校验整棵 ADT 二进制长度一致。"""
    encoded_name = prop_name.encode("ascii")
    if not encoded_name or len(encoded_name) >= 32:
        raise ValueError(f"ADT 属性名长度非法: {prop_name!r}")
    nodes = {}
    if _walk_adt(adt, 0, (), nodes)[0] != len(adt):
        raise ValueError("写入属性前 ADT 结构校验失败")
    target = nodes.get(node_path)
    if target is None:
        raise ValueError(f"ADT 缺少目标节点: {node_path!r}")
    start, count, props_end, properties = target
    padded_new = value + bytes(-len(value) % 4)
    if prop_name in properties:
        off, old_len = properties[prop_name]
        old_padded = old_len + (-old_len % 4)
        adt[off - 4:off + old_padded] = struct.pack("<I", len(value)) + padded_new
    else:
        entry = struct.pack("<32sI", encoded_name, len(value)) + padded_new
        struct.pack_into("<I", adt, start, count + 1)
        adt[props_end:props_end] = entry
    if _walk_adt(adt, 0)[0] != len(adt):
        raise ValueError(f"写入属性 {prop_name} 后 ADT 结构损坏")


def _encode_identity_field(name: str, value: str) -> bytes:
    if name.endswith("_mac"):
        return bytes.fromhex(value.replace(":", ""))
    if name == "unique_chip_id":
        return bytes.fromhex(value)
    return value.encode("ascii")


def apply_board_identity(adt: bytearray) -> dict[str, str]:
    """仅在模板偏移写入和旧 ECID 继承后执行，绝不改写 unique-chip-id。"""
    if not isinstance(adt, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    nodes = {}
    if _walk_adt(adt, 0, (), nodes)[0] != len(adt) or ("chosen",) not in nodes or () not in nodes:
        raise ValueError("无效的板级 ADT")
    chosen = nodes[("chosen",)][3]
    off, length = chosen.get("unique-chip-id", (0, 0))
    ecid = bytes(adt[off:off + length])
    codes = apple_identity_from_ecid(ecid)
    # 始终与板级 WifiProbe/ShengEthernet 驱动保持同一 FNV-1a(unique-chip-id) 派生规则，
    # 避免历史 SHA256 mac-address-wifi0 导致 NVRAM ROM 与 en0 硬件 MAC 不一致。
    rom = wifi_mac_from_ecid(ecid)
    bank = v3_nvram_bank(codes["mlb"], rom)
    mlb = codes["mlb"].encode("ascii") + b"\0"
    _set_adt_property(adt, (), "serial-number", codes["board_serial"].encode("ascii") + b"\0")
    _set_adt_property(adt, (), "mlb-serial-number", mlb)
    _set_adt_property(adt, ("chosen",), "mlb" if "mlb" in chosen else "mlb-serial-number", mlb)
    _set_adt_property(adt, ("chosen",), "mac-address-wifi0", rom)
    for key, value in (("nvram-bank-size", len(bank)), ("nvram-bank-count", 1),
                       ("nvram-current-bank", 0), ("nvram-raw", 0)):
        _set_adt_property(adt, ("chosen",), key, struct.pack("<I", value))
    _set_adt_property(adt, ("chosen",), "nvram-proxy-data", bank)
    return codes


def _apply_live_memory_envelope(adt: bytearray, chosen_props: dict, *, require_hw: bool = False) -> None:
    """按目标平板本机 /sys/firmware/fdt 真实 DDR 段更新启动设备树内存跨度；真机组装时拒绝静默回退模板值。"""
    fdt_path = Path(os.environ.get("CAIHONG_LIVE_FDT_PATH", "/sys/firmware/fdt"))
    if not fdt_path.is_file():
        if require_hw:
            raise ValueError(f"缺少本机设备树 {fdt_path}，无法核实目标平板物理内存布局")
        return
    try:
        banks = device_firmware.parse_fdt_memory_banks(fdt_path.read_bytes())
    except (OSError, ValueError) as exc:
        if require_hw:
            raise ValueError(f"解析本机设备树物理内存布局失败: {exc}") from exc
        return
    # 低段可独立映射，高地址引导窗口必须连续。dram-size 描述地址跨度。
    envelope = device_firmware.memory_envelope(banks, require_hw=require_hw)
    if envelope is None:
        return
    low, high, window = envelope
    mem_targets = (
        ("dram-base", low),
        ("dram-size", high - low),
        ("darwinboot-memory-size", window),
    )
    missing_props = [key for key, _ in mem_targets if key not in chosen_props or chosen_props[key][1] != 8]
    if missing_props:
        if require_hw:
            raise ValueError(f"模板 ADT /chosen 缺少 8 字节内存属性: {', '.join(missing_props)}")
        return
    for key, val in mem_targets:
        struct.pack_into("<Q", adt, chosen_props[key][0], val)


def _inspect_existing_adt_chip_id(previous_adt_path: Path) -> tuple[str | None, str]:
    """核查旧版已安装 ESP 的 kernel.macho.adt，返回 (ecid_hex, status)。
    status 取值: 'inherited' | 'absent_file' | 'absent_prop' | 'invalid'。"""
    if not previous_adt_path.is_file():
        return None, "absent_file"
    try:
        old_data = previous_adt_path.read_bytes()
        old_nodes = {}
        if _walk_adt(old_data, 0, (), old_nodes)[0] != len(old_data) or ("chosen",) not in old_nodes:
            return None, "invalid"
        chosen_props = old_nodes[("chosen",)][3]
        if "unique-chip-id" not in chosen_props:
            return None, "absent_prop"
        off, length = chosen_props["unique-chip-id"]
        if length != 8:
            return None, "invalid"
        raw = bytes(old_data[off:off + 8])
        if not any(raw):
            return None, "invalid"
        return raw.hex().upper(), "inherited"
    except (OSError, ValueError, UnicodeDecodeError):
        return None, "invalid"


def _read_existing_adt_chip_id(previous_adt_path: Path) -> str | None:
    """兼容查询接口：返回合法非零 unique-chip-id 十六进制字符串，否则返回 None。"""
    ecid, _status = _inspect_existing_adt_chip_id(previous_adt_path)
    return ecid


def _stamp(plan, stage, *, verified_fw=None):
    """先按模板写入设备身份并按本机真实硬件注入内存跨度与专有固件，升级时继承旧 ESP 既有芯片标识与根策略。"""
    boot = stage / "boot"
    adt = bytearray((boot / "kernel.macho.adt").read_bytes())
    slots = json.loads((boot / "identity-offsets.json").read_bytes())
    for name, value in plan.identity.items():
        if name not in slots:
            if name == "unique_chip_id":
                # 兼容稍后通过结构化 _set_adt_property 写入的旧版测试夹具，真实发布包由 _audit_adt 强制要求全部 6 项。
                continue
            raise ValueError(f"缺少 ADT 身份槽位 {name}")
        raw = _encode_identity_field(name, value)
        offsets = slots[name]
        if not offsets:
            raise ValueError(f"缺少 ADT 身份槽位 {name}")
        for start in offsets:
            end = start + len(raw)
            if start < 0 or end > len(adt) or any(adt[start:end]):
                raise ValueError(f"ADT 身份槽位无效 {name}")
            adt[start:end] = raw

    require_hw = _requires_board_inputs(plan)
    nodes = {}
    valid_adt = False
    try:
        valid_adt = _walk_adt(adt, 0, (), nodes)[0] == len(adt) and ("chosen",) in nodes
    except (ValueError, UnicodeDecodeError):
        valid_adt = False

    if not valid_adt:
        if require_hw:
            raise ValueError("模板 kernel.macho.adt 结构无效，无法注入本机运行参数与固件")
    else:
        chosen_props = nodes[("chosen",)][3]
        if "random-seed" in chosen_props and chosen_props["random-seed"][1] == 256:
            seed_off = chosen_props["random-seed"][0]
            adt[seed_off:seed_off + 256] = secrets.token_bytes(256)
        _apply_live_memory_envelope(adt, chosen_props, require_hw=require_hw)
        _set_adt_property(adt, ("chosen",), "unique-chip-id", bytes.fromhex(plan.identity["unique_chip_id"]))
        if verified_fw is not None:
            fw_blobs = dict(verified_fw)
            fw_blobs.pop("opd2404-rtc-calibration", None)
            rtc = device_firmware.collect_rtc_calibration_blob(
                reference_utc=plan.reference_utc, reference_utc_anchor=plan.reference_utc_anchor)
            if rtc:
                fw_blobs["opd2404-rtc-calibration"] = rtc
        else:
            fw_blobs = device_firmware.collect_macos_adt_firmware(
                slot=plan.slot,
                labels_dir=os.environ.get("CAIHONG_PARTLABELS_DIR", "/dev/disk/by-partlabel"),
                linux_fw_dir=os.environ.get("CAIHONG_LINUX_FW_DIR", "/run/fw"),
                reference_utc=plan.reference_utc,
                reference_utc_anchor=plan.reference_utc_anchor,
                live_fdt_path=os.environ.get("CAIHONG_LIVE_FDT_PATH", "/sys/firmware/fdt"),
            )
        for prop_name, blob in sorted(fw_blobs.items()):
            _set_adt_property(adt, ("chosen",), prop_name, blob)
        if require_hw:
            required_fw = (
                "opd2404-nt36532-fw",
                "opd2404-a750-gmu-fw",
                "opd2404-a750-sqe-fw",
                "opd2404-a750-zap-fw",
            )
            missing_fw = [key for key in required_fw if key not in fw_blobs]
            if missing_fw:
                raise ValueError(f"缺少平板本机必需固件，无法生成完整启动设备树: {', '.join(missing_fw)}")
            live = Path(os.environ.get("CAIHONG_LIVE_FDT_PATH", "/sys/firmware/fdt"))
            device_firmware.verify_live_fdt_zap_compatibility(live.read_bytes(), fw_blobs["opd2404-a750-zap-fw"])

    policy = plan.apple_cache_dir / "root-policies.bin"
    existing_ecid = None
    if plan.preserve_previous_efi:
        previous = stage / "previous"
        previous.mkdir()
        subprocess.run(["mcopy", "-s", "-i", plan.boot_device, "::/EFI/UniXNU", previous], check=True)
        prev_adt_file = previous / "UniXNU/Payloads/kernel.macho.adt"
        existing_ecid, ecid_status = _inspect_existing_adt_chip_id(prev_adt_file)
        if ecid_status == "inherited" and existing_ecid and valid_adt:
            _set_adt_property(adt, ("chosen",), "unique-chip-id", bytes.fromhex(existing_ecid))
        elif ecid_status == "invalid":
            raise ValueError("已安装的旧版 EFI/UniXNU/Payloads/kernel.macho.adt 损坏或芯片标识全零，已中止升级以防止静默变更设备身份")
        elif ecid_status == "absent_prop" and require_hw:
            raise ValueError("旧版 ADT 缺少 unique-chip-id，无法安全继承设备身份")
        elif ecid_status == "absent_file" and require_hw:
            raise ValueError("已安装的旧版 EFI 缺少 UniXNU/Payloads/kernel.macho.adt，无法核实既有设备身份")
        # 升级不改根窗口，保留与当前窗口匹配的策略。
        policy = previous / "UniXNU/Payloads/kernel.macho.vroot"
    if valid_adt:
        from scripts.pad_adt_identity import clear_display_notch_properties
        clear_display_notch_properties(adt)
        codes = apply_board_identity(adt)
        audit_adt_runtime(adt)
    (stage / "board.adt").write_bytes(adt)
    objects = root_policy.load(policy, check_tables=not plan.preserve_previous_efi,
                               kernel=stage / "kernel.macho")
    if not plan.preserve_previous_efi:
        for window in getattr(plan, "windows", ()):
            if objects[window.name][0] != window.size:
                raise ValueError(f"{window.name} 长度与根策略不匹配")
    shutil.copyfile(policy, stage / "root.vroot")
    if valid_adt and existing_ecid:
        # 仅在成功生成匹配的 ADT 和根策略后，让组装结果反映实际继承的身份。
        plan.identity.update(
            unique_chip_id=existing_ecid,
            wifi_mac=wifi_mac_from_ecid(bytes.fromhex(existing_ecid)).hex(":"),
            **codes,
        )


def _seed_data(plan, target):
    # 本地组装使用独占创建的稀疏候选镜像，平板安装直接使用已限定范围的块设备。
    with target.open("xb") as stream:
        stream.truncate(CFG["min_data_gib"] << 30)
    macos_seed.format_and_seed_data(plan.inputs["OS"], target, plan.seed_settings, run_dir=target.parent)


def _fat(plan, stage, target):
    tree = stage / "tree"
    boot = stage / "boot"
    previous = stage / "previous" if plan.preserve_previous_efi else None
    if (boot / "EFI").is_dir():
        shutil.copytree(boot / "EFI", tree / "EFI")
    build_boot_fat_tree(tree, kernel_path=stage / "kernel.macho", adt_path=stage / "board.adt",
                        addon_path=stage / "addon.bin", trustcache_path=stage / "trustcache",
                        vroot_path=stage / "root.vroot", previous_efi_dir=previous,
                        unixnu_toml_text=audit_boot_config((boot / "unixnu.toml").read_text(encoding="utf-8")))
    with target.open("xb") as out:
        out.truncate(CFG["boot_gib"] << 30)
    subprocess.run(["mkfs.fat", "-F", "32", "-S", str(SECTOR), "-n", BOARD["payload"]["volume"],
                    target], check=True)
    subprocess.run(["mcopy", "-s", "-i", target, tree / "EFI", "::/"], check=True)


class _LocalRunner:
    def __init__(self, plan, stack):
        if plan.mode == "install" and plan.root_device.is_block_device():
            for window in plan.windows:
                if file_sha256(window.source) != BOARD["root"][window.name.lower() + "_image_sha256"]:
                    raise ValueError(f"{window.name} 与板级摘要不匹配")
        self.stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=plan.work_dir)))
        self.stack = stack
        self.pending = []
        self.block_outputs = []
        self.outputs = {}
        for kind in ("boot", "kernel", "userland"):
            archive = plan.manifest["archives"][kind]
            source = plan.prebuilt_dir / archive["filename"]
            if file_sha256(source) != archive["sha256"]:
                raise ValueError(f"计划生成后归档发生变化 {kind}")
            extract_archive(source, self.stage / kind, kind=kind)

    def candidate(self, name, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.outputs[name] = dest
        if dest.is_block_device():
            if name == "root":
                return dest
            _guard_target(self.stage)
            path = self.stage / (name + ".img")
            self.block_outputs.append((path, dest))
            return path
        temp = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=dest.parent)))
        path = temp / dest.name
        self.pending.append((path, dest))
        return path

    def publish(self):
        # 数据和启动卷先在磁盘构造。检查所有块设备容量后再按顺序提交。
        for source, dest in self.block_outputs:
            with dest.open("rb") as out:
                if out.seek(0, os.SEEK_END) < source.stat().st_size:
                    raise ValueError(f"目标块设备容量不足 {dest}")
        for source, dest in self.block_outputs:
            with source.open("rb") as src, dest.open("r+b") as out:
                shutil.copyfileobj(src, out, CHUNK)
                out.flush()
                os.fsync(out.fileno())
        _publish_files(self.pending)

    def __call__(self, step, plan):
        stage = self.stage
        boot_part = f"boot_{plan.slot}"
        filename = boot_part + ".img"
        if step == "extract_vendor_firmware":
            if not plan.firmware_dir or not plan.firmware_dir.is_dir():
                raise ValueError("需要本机提取的厂商固件目录")
            vendor = stage / "vendor"
            vendor.mkdir()
            source = plan.firmware_dir / filename
            if not source.is_file():
                raise ValueError(f"缺少当前活动槽位 {plan.slot.upper()} 的原厂启动镜像备份 {filename}")
            shutil.copyfile(source, vendor / filename)
            addon = plan.firmware_dir / "addon"
            if addon.is_dir():
                shutil.copytree(addon, vendor / "addon", symlinks=True)
        elif step == "prelink_kernel":
            _prelink(plan, stage)
        elif step == "compose_addon_and_trustcache":
            _compose(plan, stage)
        elif step == "stamp_adt_and_vroot":
            _stamp(plan, stage)
        elif step == "stage_root_windows":
            _stage_windows(plan, self.candidate("root", plan.root_device), plan.apple_cache_dir)
        elif step == "seed_data_volume":
            _seed_data(plan, self.candidate("data", plan.data_device))
        elif step == "build_boot_fat":
            _fat(plan, stage, self.candidate("boot", plan.boot_device))
        elif step == "hook_boot_a":
            from tools.boot_hook import hook_boot_image
            image = hook_boot_image(stage0_path=stage / "boot/stage0.bin", uefi_path=stage / "boot/uefi.bin",
                                    android_path=stage / "vendor" / filename,
                                    boot_bytes=(stage / "vendor" / filename).stat().st_size)
            atomic_write(self.candidate(boot_part, plan.work_dir / filename), image)
            self.outputs["boot_image"] = self.outputs[boot_part]
        else:
            raise ValueError(f"未知组装步骤 {step}")


def run_assembly(plan, *, runner=None, progress_cb=None):
    """默认在本地组装。注入的 runner(step, plan) 接管实际步骤，预览只发事件。"""
    result = AssemblyResult(plan)
    expected = COMMON_STEPS + (INSTALL_STEPS if plan.mode == "install" else ()) + FINAL_STEPS
    if plan.steps != expected or plan.mode not in ("install", "upgrade"):
        raise ValueError("组装计划步骤与操作模式不符")

    def report(step, status, index):
        event = dict(step=step, status=status, index=index, total=len(plan.steps), mode=plan.mode)
        result.events.append(event)
        if progress_cb:
            progress_cb(event.copy())

    with ExitStack() as stack:
        local = None
        if not plan.dry_run and runner is None:
            plan.work_dir.mkdir(parents=True, exist_ok=True)
            stack.enter_context(work_lock(plan.work_dir))
            local = runner = _LocalRunner(plan, stack)
        for index, step in enumerate(plan.steps, 1):
            if plan.dry_run:
                report(step, "planned", index)
                continue
            report(step, "started", index)
            try:
                runner(step, plan)
                if local and index == len(plan.steps):
                    local.publish()
                    result.outputs.update(local.outputs)
            except Exception:
                report(step, "failed", index)
                raise
            result.completed_steps.append(step)
            report(step, "completed", index)
    return result
