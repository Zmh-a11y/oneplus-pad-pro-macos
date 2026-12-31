#!/usr/bin/env python3
"""Stage OPD2404 dual-mode cover + Apple native battery + real SoC + touch/trackpad boot image."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from xml.parsers.expat import ExpatError
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_pad_audio_hal as audio
import build_pad_video_service as video
from installer import _toml as tomllib
from installer import prebuilt

LEGACY_COMPANION_APP = "Applications/PadCompanion.app"
# NGPUADD2 has no directory entries. The kernel fills this directory from
# the booted OS so an upgrade cannot accidentally ship another build's plist.
COREOS_MARKER = "coreos/.opd2404-os-name"


def is_legacy_companion_path(name):
    return (name + "/").casefold().startswith(LEGACY_COMPANION_APP.casefold() + "/")


def verify_media_bundle(spec, binary, plist, seal):
    """Check the same signed bytes in build reports and inherited addons."""
    from build_pad_boot_switch import verify_macho_cdhash
    if not seal:
        raise ValueError(f"{spec.BUNDLE_REL} 缺少 CodeResources")
    signed = verify_macho_cdhash(binary, spec.IDENT, bundle=True, require_execseg=True,
                                 special_slots={1: plist, 3: seal})
    try:
        info = plistlib.loads(plist)
    except ExpatError as exc:
        raise ValueError(f"{spec.BUNDLE_REL} Info.plist 无效") from exc
    if (not isinstance(info, dict) or info.get("CFBundleIdentifier") != spec.IDENT or
            info.get("CFBundleExecutable") != Path(spec.BINARY).name):
        raise ValueError(f"{spec.BUNDLE_REL} 插件标识与可执行文件不匹配")
    return signed["cdhash"]


def _stage_signed(files, extra_cdhashes, directory, required, spec, resources, *, optional_resources=(),
                  bundle=False):
    """校验整个构建结果后再一起写入，避免失败时留下部分文件或信任项。"""
    directory = Path(directory)
    manifest = directory / "report.json"
    if not required and not manifest.exists():
        return None
    report = json.loads(manifest.read_bytes())
    if not isinstance(report, dict) or report.get("built") is not True or not isinstance(report.get("files"), dict):
        raise ValueError(f"{directory.name} 构建报告无效")
    spec_extra_bins = getattr(spec, "EXTRA_BINARIES", {}) or {}
    report_extra_bins = report.get("extra_binaries") or {}
    if not isinstance(report_extra_bins, dict):
        raise ValueError(f"{directory.name} extra_binaries 字段无效")
    has_extra_bins = bool(report_extra_bins)
    expected_base = {spec.BINARY, *resources}
    actual_files = set(report["files"].keys())
    if has_extra_bins:
        expected_full = expected_base | set(spec_extra_bins.keys()) | set(optional_resources)
        if not expected_base <= actual_files or not actual_files <= expected_full:
            raise ValueError(f"{directory.name} 文件清单与组件定义不匹配")
        if set(report_extra_bins.keys()) != set(spec_extra_bins.keys()):
            raise ValueError(f"{directory.name} 额外签名二进制清单不匹配")
    else:
        allowed_files = expected_base | set(optional_resources)
        if not expected_base <= actual_files or not actual_files <= allowed_files:
            raise ValueError(f"{directory.name} 文件清单与组件定义不匹配")
    cdhash = report.get("cdhash")
    if not isinstance(cdhash, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", cdhash):
        raise ValueError(f"{directory.name} CDHash 无效")
    staged = {}
    executable_paths = {spec.BINARY, *report_extra_bins.keys()}
    for name, expected in report["files"].items():
        path = directory / name
        parts = name.split("/")
        if (not re.fullmatch(r"[a-zA-Z0-9_.+/ -]+", name) or set(parts) & {"", ".", ".."}
                or any(p.startswith(" ") or p.endswith(" ") or "  " in p for p in parts)
                or path.is_symlink() or not path.resolve().is_relative_to(directory.resolve())):
            raise ValueError(f"无效的插件路径 {name}")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if expected != digest or (name == spec.BINARY and report.get("sha256") != digest):
            raise ValueError(f"{name} SHA-256 不匹配")
        is_exec = name in executable_paths or name.startswith("bin/")
        staged[name] = (0o755 if is_exec else 0o644, data)
    from build_pad_boot_switch import verify_macho_cdhash
    is_companion = spec.IDENT == "org.opd2404.companion"
    binary = staged[spec.BINARY][1]
    if bundle:
        actual = verify_media_bundle(spec, binary, staged[spec.PLIST][1], staged[spec.SEAL][1])
    else:
        actual = verify_macho_cdhash(binary, spec.IDENT, require_execseg=is_companion)["cdhash"]
    if actual != cdhash.lower():
        raise ValueError(f"{directory.name} 签名与清单不匹配")
    if is_companion:
        # boot-switch 对比并迁移随包分发的 XML plist。
        try:
            job = plistlib.loads(staged[spec.PLIST][1], fmt=plistlib.FMT_XML)
        except (ExpatError, plistlib.InvalidFileException) as exc:
            raise ValueError("pad-companion 启动任务需要有效的 XML plist") from exc
        program = "/private/var/ngpu/" + spec.BINARY
        if (not isinstance(job, dict) or job.get("Label") != spec.IDENT
                or job.get("Program", program) != program or job.get("ProgramArguments") != [program]
                or job.get("LimitLoadToSessionType") not in ("Aqua", ["Aqua"])
                or job.get("RunAtLoad") is not True):
            raise ValueError("pad-companion 启动任务与当前程序不匹配")
    collected_cdhashes = [cdhash]
    for bin_rel, bin_ident in spec_extra_bins.items():
        if bin_rel not in report_extra_bins:
            continue
        meta = report_extra_bins[bin_rel]
        if not isinstance(meta, dict):
            raise ValueError(f"{directory.name} 额外签名条目格式无效: {bin_rel}")
        extra_hash = meta.get("cdhash")
        if not isinstance(extra_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", extra_hash):
            raise ValueError(f"{directory.name} 额外二进制 CDHash 无效: {bin_rel}")
        if meta.get("sha256") != report["files"].get(bin_rel):
            raise ValueError(f"{bin_rel} SHA-256 与 extra_binaries 不匹配")
        if verify_macho_cdhash(staged[bin_rel][1], bin_ident)["cdhash"] != extra_hash.lower():
            raise ValueError(f"{bin_rel} 签名与清单不匹配")
        collected_cdhashes.append(extra_hash)
    if spec.IDENT == "org.opd2404.wifi-service":
        if (set(staged) != {spec.BINARY, *resources} or
                b"opd2404-wifi-v3-service-r2\0" not in staged[spec.BINARY][1]):
            raise ValueError("首连服务与当前安装器和驱动协议不匹配，请重建")
        program = "/private/var/ngpu/" + spec.BINARY
        for path, action in ((spec.PLIST_KICK, "kick"), (spec.PLIST_CONTROLS, "controls"),
                             (spec.PLIST_JOIN, "join")):
            job = plistlib.loads(staged[path][1])
            autostart = action != "join"
            if (not isinstance(job, dict) or job.get("Label") != Path(path).stem
                    or job.get("Program", program) != program
                    or job.get("ProgramArguments") != [program, action]
                    or job.get("RunAtLoad", False) is not autostart
                    or job.get("KeepAlive", False) != ({"SuccessfulExit": False} if autostart else False)):
                raise ValueError(f"无线启动任务与首连流程不符 {path}")
    files.update(staged)
    for h in collected_cdhashes:
        if not any(existing.lower() == h.lower() for existing in extra_cdhashes):
            extra_cdhashes.append(h)
    return report


def stage_media_into_addon(files, hashes, audio_hal=None, video_service=None, *, payload=None):
    """Use the same signed Data entries for direct staging and release archives."""
    staged, trusted = {}, list(hashes)
    metadata = {}
    replaced_prefixes = []
    replaced_labels = []
    for label, spec, directory in (("audio_hal", audio, audio_hal), ("video_service", video, video_service)):
        if directory:
            report = _stage_signed(staged, trusted, directory, True, spec, (spec.PLIST, spec.SEAL), bundle=True)
            metadata[label + "_cdhash"] = report["cdhash"]
            metadata[label + "_sha256"] = report["sha256"]
            replaced_prefixes.append(spec.BUNDLE_REL + "/")
            replaced_labels.append(label)
    if not replaced_prefixes:
        return
    # Replace only the bundles explicitly supplied in this staging call.
    prefixes = tuple(replaced_prefixes)
    for name in list(files):
        if name.startswith(prefixes):
            del files[name]
    files.update(staged)
    hashes[:] = trusted
    if payload is not None:
        for label in replaced_labels:
            payload.pop(label + "_cdhash", None)
            payload.pop(label + "_sha256", None)
        payload.update(metadata)


def _native_metal_input(directory):
    """兼容构建输出目录、独立 bundle 和已展开的 addon。构建目录必须随附报告。"""
    root = Path(directory)
    if root.name == "NativeAdrenoMetal.bundle":
        bundle = root
    elif (root / "GPUBundles").is_dir():
        bundle = root / prebuilt.METAL_BUNDLE
    elif (root / "NativeAdrenoMetal.bundle").is_dir():
        bundle = root / "NativeAdrenoMetal.bundle"
    else:
        bundle = root / "staging/NativeAdrenoMetal.bundle"
        return bundle, root / "plugin-build.json"
    report = bundle.parent.parent / "plugin-build.json" if bundle.parent.name == "staging" else None
    return bundle, report


def stage_native_metal_into_addon(files, hashes, gpu_bundle=None):
    """校验显式或继承的插件，只在签名、资源和源码锁全部通过后更新信任项。"""
    prefix, marker = prebuilt.METAL_BUNDLE, prebuilt.METAL_MARKER
    old = [key for key in files if key in (marker, prefix) or key.startswith(prefix + "/")]
    if not gpu_bundle and not old:
        return None
    expected = prebuilt.native_metal_expectations()
    if gpu_bundle:
        bundle, report = _native_metal_input(gpu_bundle)
        publish = bundle.with_name("NativeAdrenoMetal.publish")
        component = prebuilt.verify_native_metal_bundle(
            bundle, publish_marker=publish, plugin_report=report, **expected)
        staged = {}
        digests = {}
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                rel = path.relative_to(bundle).as_posix()
                name = f"{prefix}/{rel}"
                prebuilt.audit_member_name(name)
                body = path.read_bytes()
                staged[name] = (0o755 if rel == prebuilt.METAL_BINARY else 0o644, body)
                digests[rel] = hashlib.sha256(body).hexdigest()
        marker_data = publish.read_bytes()
        if not marker_data or prebuilt.native_metal_files_sha256(digests) != component["bundle_files_sha256"]:
            raise prebuilt.ComplianceError("暂存过程中 NativeMetal 插件内容发生变化")
        staged[marker] = (0o644, marker_data)
        for key in old:
            del files[key]
        files.update(staged)
    else:
        # 继承路径只有 NGPUADD2 内的字节，不能信任父版本 runtime.json 中的报告。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in old:
                prebuilt.audit_member_name(name)
                mode, data = files[name]
                if name == f"{prefix}/{prebuilt.METAL_BINARY}" and mode != 0o755:
                    raise prebuilt.ComplianceError("继承的 NativeMetal 主程序权限错误")
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as output:
                    output.write(data)
            component = prebuilt.verify_native_metal_bundle(root, publish_marker=root / marker, **expected)
    if component["cdhash"] not in {h.lower() for h in hashes}:
        hashes.append(component["cdhash"])
    return component


def stage_boot_switch_into_addon(files, extra_cdhashes, boot_switch_dir, required=False):
    import build_pad_boot_switch as switch
    return _stage_signed(files, extra_cdhashes, boot_switch_dir, required, switch, (switch.PLIST, switch.BOOTD))


def stage_companion_into_addon(files, extra_cdhashes, companion_dir, required=False):
    import build_pad_companion as companion
    # 父镜像可能仍带旧应用包，必须先验证替代品，避免生成指向空路径的登录项。
    legacy = [name for name in files if is_legacy_companion_path(name)]
    report = _stage_signed(files, extra_cdhashes, companion_dir, required or bool(legacy), companion,
                           (companion.PLIST,), optional_resources=companion.OPTIONAL_RESOURCES)
    for name in legacy:
        del files[name]
    return report


def stage_osk_into_addon(files, extra_cdhashes, osk_dir, required=False):
    import build_pad_osk as osk
    opt = tuple(getattr(osk, "TOUCH_RESOURCES", ()))
    return _stage_signed(files, extra_cdhashes, osk_dir, required, osk, (osk.PLIST,), optional_resources=opt)


def stage_wifi_service_into_addon(files, extra_cdhashes, wifi_service_dir, required=False):
    import build_pad_wifi_service as wifi_svc
    return _stage_signed(files, extra_cdhashes, wifi_service_dir, required, wifi_svc, wifi_svc.RESOURCES)


def stage_powerd_into_addon(files, extra_cdhashes, powerd_dir, required=False):
    import build_pad_powerd as powerd
    return _stage_signed(files, extra_cdhashes, powerd_dir, required, powerd, (powerd.PLIST,))


def stage_torch_into_addon(files, extra_cdhashes, torch_dir, required=False):
    import build_pad_torch as torch
    return _stage_signed(files, extra_cdhashes, torch_dir, required, torch, ())


def stage_rotated_into_addon(files, extra_cdhashes, rotated_dir, required=False):
    import build_pad_rotated as rotated
    return _stage_signed(files, extra_cdhashes, rotated_dir, required, rotated, (rotated.PLIST,))


def stage_baa_compat_into_addon(files, extra_cdhashes, baa_compat_dir, required=False):
    """校验并暂存 arm64e libunixnu_baa_compat.dylib 与 libunixnu_ids_compat.dylib（MH_DYLIB，零静态构造器）。"""
    if __package__:
        from . import build_pad_baa_compat as baa
    else:
        import build_pad_baa_compat as baa

    directory = Path(baa_compat_dir)
    manifest = directory / "report.json"
    if not required and not manifest.exists():
        return None
    report = json.loads(manifest.read_bytes())
    if not isinstance(report, dict) or report.get("built") is not True or not isinstance(report.get("files"), dict):
        raise ValueError("baa-compat 构建报告无效")
    expected_specs = {spec["rel"]: spec for spec in baa.LIBS}
    if set(report["files"].keys()) != set(expected_specs.keys()):
        raise ValueError("baa-compat 文件清单与组件定义不匹配")
    staged = {}
    computed = {}
    for rel, spec in expected_specs.items():
        path = directory / rel
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError(f"baa-compat 插件路径无效: {rel}")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if report["files"].get(rel) != digest:
            raise ValueError(f"baa-compat 文件 SHA-256 不匹配: {rel}")
        meta = baa.verify_dylib_and_cdhash(path, spec["ident"])
        if spec.get("require_interpose") and not meta.get("has_interpose"):
            raise ValueError(f"baa-compat 缺少必需的 __interpose 段: {rel}")
        computed[rel] = meta
        staged[rel] = (0o755, data)
    primary_rel = baa.LIBS[0]["rel"]
    secondary_rel = baa.LIBS[1]["rel"]
    if str(report.get("cdhash", "")).lower() != computed[primary_rel]["cdhash"]:
        raise ValueError("baa-compat 主 dylib CDHash 与报告不匹配")
    if str(report.get("sha256", "")).lower() != computed[primary_rel]["sha256"]:
        raise ValueError("baa-compat 主 dylib SHA-256 与报告不匹配")
    extra_reported = [str(h).lower() for h in (report.get("extra_cdhashes") or ())]
    if extra_reported != [computed[secondary_rel]["cdhash"]]:
        raise ValueError("baa-compat extra_cdhashes 与 libunixnu_ids_compat.dylib 签名不匹配")
    files.update(staged)
    for rel in (primary_rel, secondary_rel):
        h = computed[rel]["cdhash"]
        if not any(existing.lower() == h for existing in extra_cdhashes):
            extra_cdhashes.append(h)
    return report


def add_touch_probe_firmware(data):
    from pad_adt_identity import _walk_adt
    from prepare_pad_touch_inputs import probe_firmware
    nodes = {}
    if _walk_adt(data, 0, (), nodes)[0] != len(data):
        raise ValueError("Unexpected ADT length")
    start, count, end, props = nodes[("chosen",)]
    image = probe_firmware()
    name = "opd2404-nt36532-probe-fw"
    if name in props:
        offset, size = props[name]
        if data[offset:offset + size] != image:
            raise ValueError("Conflicting touch probe firmware")
        return
    data[end:end] = struct.pack("<32sI", name.encode(), len(image)) + image + bytes(-len(image) % 4)
    struct.pack_into("<I", data, start, count + 1)
    if _walk_adt(data, 0)[0] != len(data):
        raise ValueError("Invalid ADT after adding touch probe firmware")


def remove_owner_module(path, cdhash):
    """Remove the single-entry module owned by the archived executable."""
    from stage_pad_scoped_gpu import trust_modules
    digest = bytes.fromhex(cdhash)
    if len(digest) != 20:
        raise ValueError("Invalid archived executable CDHash")
    ident = uuid.uuid5(uuid.NAMESPACE_URL, "org.unixnu.owner:" + cdhash)
    expected = struct.pack("<I16sI", 2, ident.bytes, 1) + digest + bytes((2, 0, 0, 0))
    modules = trust_modules(path)
    if expected not in modules or any(digest in m for m in modules if m != expected):
        raise ValueError("Archived executable trust entry differs from its dedicated module")
    kept = [module for module in modules if module != expected]
    offsets = []
    offset = 4 + len(kept) * 4
    for module in kept:
        offsets.append(offset)
        offset += len(module)
    path.write_bytes(struct.pack(f"<{1 + len(kept)}I", len(kept), *offsets) + b"".join(kept))
    if trust_modules(path) != kept:
        raise ValueError("Owner trust readback differs after removing the executable entry")


def _parse_args(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--parent", type=Path,
                    default=ROOT / "out/power-caihong/wifi-serial-iris33-input-soc-diag")
    ap.add_argument("--kernel-build", type=Path,
                    default=ROOT / "evidence/direct-ufs-edge-kernel-build.json")
    ap.add_argument("--coverd", type=Path,
                    default=ROOT / "out/power-caihong/coverd")
    ap.add_argument("--boot-switch", type=Path, default=ROOT / "out/power-caihong/boot-switch")
    ap.add_argument("--require-boot-switch", action="store_true")
    ap.add_argument("--companion", type=Path, default=ROOT / "out/power-caihong/pad-companion")
    ap.add_argument("--require-companion", action="store_true")
    ap.add_argument("--osk", type=Path, default=ROOT / "out/power-caihong/pad-osk")
    ap.add_argument("--require-osk", action="store_true")
    ap.add_argument("--wifi-service", type=Path, default=ROOT / "out/power-caihong/wifi-service")
    ap.add_argument("--require-wifi-service", action="store_true")
    ap.add_argument("--powerd", type=Path, default=ROOT / "out/power-caihong/pad-powerd")
    ap.add_argument("--require-powerd", action="store_true")
    ap.add_argument("--torch", type=Path, default=ROOT / "out/power-caihong/pad-torch")
    ap.add_argument("--require-torch", action="store_true")
    ap.add_argument("--rotated", type=Path, default=ROOT / "out/power-caihong/pad-rotated")
    ap.add_argument("--require-rotated", action="store_true")
    ap.add_argument("--audio-hal", type=Path, default=ROOT / "out/power-caihong/audio-hal")
    ap.add_argument("--require-audio-hal", action="store_true")
    ap.add_argument("--video-service", type=Path, default=ROOT / "out/power-caihong/video-service",
                    help="Signed IRIS33 VTDecoderXPCService plug-in")
    ap.add_argument("--require-video-service", action="store_true")
    ap.add_argument("--corefp-helper", type=Path, default=None,
                    help="Optional directory containing pure-arm64 unixnu-corefp-helper and report.json")
    ap.add_argument("--music-bridge", type=Path, default=None,
                    help="Optional directory containing arm64e libunixnu_music_bridge.dylib and report.json")
    ap.add_argument("--baa-compat", type=Path, default=None,
                    help="Optional directory containing arm64e libunixnu_{baa,ids}_compat.dylib and report.json")
    ap.add_argument("--gpu-bundle", type=Path, default=None,
                    help="Optional directory containing staging/NativeAdrenoMetal.bundle and plugin-build.json")
    ap.add_argument("--bt-encoding", type=int, default=3, choices=(1, 3),
                    help="ADT /arm-io/bluetooth transport-encoding (3 = native macOS UART HCI)")
    ap.add_argument("--extra-boot-args", type=str, default="",
                    help="Optional extra kernel boot-args appended to unixnu.toml")
    ap.add_argument("--remove-boot-arg", action="append", default=[],
                    help="Optional exact token(s) to remove from kernel_args in unixnu.toml")
    ap.add_argument("--root-policies", type=Path, default=None,
                    help="Optional VROOTB01 root-policies.bin to replace kernel.macho.vroot")
    ap.add_argument("--ipsw-trust", type=Path, nargs=3, default=None,
                    help="Optional 3 IPSW IM4P trustcaches (Static, SystemOS, App) replacing base modules 0..2")
    ap.add_argument("--os-uuid", type=str, default=None,
                    help="Optional new OS volume UUID replacing boot-uuid / apfs-preboot-uuid / root-matching in ADT")
    ap.add_argument("--output", type=Path,
                    default=ROOT / "out/power-caihong/hid-standard-dualmode")
    args = ap.parse_args(argv)
    for key in ("audio_hal", "video_service"):
        directory = getattr(args, key)
        if not (directory / "report.json").is_file():
            if getattr(args, "require_" + key) or directory != ap.get_default(key):
                raise FileNotFoundError(directory / "report.json")
            setattr(args, key, None)
    return args


def _rewrite_xnu_args_toml(raw: str, old_args: str, new_args: str) -> str:
    """Safely rewrite the XNU entry's TOML args string with valid TOML escaping and full validation."""
    if not isinstance(new_args, str) or "\0" in new_args or "\r" in new_args or "\n" in new_args:
        raise ValueError("Invalid kernel_args value")
    parsed_before = tomllib.loads(raw)
    entry_args = [e["args"] for e in parsed_before.get("entry", []) if isinstance(e, dict) and e.get("id") == "xnu"]
    if entry_args != [old_args]:
        raise ValueError("Boot loader and manifest disagree on XNU arguments")
    pattern = re.compile(r'^(args\s*=\s*)("(?:\\.|[^"\\])*"|\'[^\']*\')(\s*(?:#.*)?)$', re.MULTILINE)
    matches = []
    for match in pattern.finditer(raw):
        try:
            literal_val = tomllib.loads("v = " + match.group(2))["v"]
        except ValueError:
            continue
        if literal_val == old_args:
            matches.append(match)
    if len(matches) != 1:
        raise ValueError("Boot loader and manifest disagree on XNU arguments")
    target = matches[0]
    escaped_literal = json.dumps(new_args, ensure_ascii=True)
    updated = raw[:target.start(2)] + escaped_literal + raw[target.end(2):]
    parsed_after = tomllib.loads(updated)
    after_args = [e["args"] for e in parsed_after.get("entry", []) if isinstance(e, dict) and e.get("id") == "xnu"]
    if after_args != [new_args]:
        raise ValueError("Rewritten unixnu.toml args readback mismatch")
    prebuilt.audit_boot_config(updated)
    return updated


def main() -> None:
    args = _parse_args()

    out = args.output.resolve()
    if out == ROOT or not out.is_relative_to(ROOT):
        raise ValueError(f"Output directory must be inside repository root {ROOT}: {out}")
    if out.exists():
        raise FileExistsError(f"Output directory already exists: {out}")

    # 只有完整打包才需要上游工具和设备输入。
    from stage_pad_scoped_gpu import (
        ADDON, PAYLOAD, entries, inventory, read, sha,
        trust_modules, write_json, write_ufs_fat,
    )
    from pad_adt_identity import _walk_adt, add_board_soc_name, add_board_syscfg_v2, apply_board_identity
    from build_pad_bluetooth import add_bluetooth_properties

    build = read(args.kernel_build)
    if args.video_service and not build.get("iris33_linked"):
        raise ValueError("VideoToolbox service requires a kernel built with --iris33")
    kernel = ROOT / build["kernel"]
    if args.video_service:
        from build_pad_video_service import require_iris_host
        require_iris_host(kernel)
    if not (build["selected_page_size"] == 16384 and build["mapping_complete"]
            and not build["missing"] and not build["stubbed"] and sha(kernel) == build["kernel_sha256"]):
        raise ValueError("Incomplete native 16 KiB kernel build")

    coverd_report = read(args.coverd / "report.json")
    coverd_bin = args.coverd / "bin/unixnu-coverd"
    coverd_plist = args.coverd / "Library/LaunchDaemons/org.unixnu.coverd.plist"
    if sha(coverd_bin) != coverd_report["sha256"]:
        raise ValueError("unixnu-coverd binary sha256 mismatch")

    previous = read(args.parent / "payload-build.json")
    payload = previous["payload"]
    runtime = read(Path(previous["metal_runtime"])) if previous.get("metal_runtime") and Path(previous["metal_runtime"]).is_file() else {}

    out.parent.mkdir(parents=True, exist_ok=True)
    stage_out = Path(tempfile.mkdtemp(dir=out.parent, prefix=f".{out.name}.staging-"))
    os.chmod(stage_out, 0o700)
    image = stage_out / "boot.fat"
    token = secrets.randbits(64) or 1

    try:
        with tempfile.TemporaryDirectory(dir=stage_out) as tmp:
            tree = Path(tmp) / "build"
            verify = Path(tmp) / "readback"
            tree.mkdir()
            verify.mkdir()

            subprocess.run(["mcopy", "-s", "-i", args.parent / "boot.fat", "::/EFI", tree], check=True)
            before = inventory(tree)
            if before[PAYLOAD] != payload["payload_kernel_sha256"]:
                raise ValueError("Parent FAT kernel mismatch")
            addon_name = PAYLOAD + ".gpuaddon"
            if before.get(addon_name) != payload.get("gpu_addon_sha256"):
                raise ValueError("Parent FAT addon sha256 mismatch")

            # 1. Replace kernel.macho
            shutil.copyfile(kernel, tree / PAYLOAD)
            shutil.copyfile(kernel, stage_out / "kernel.macho")

            # 2. Add unixnu-coverd + LaunchDaemon (and optional CoreAudio HAL bundle) to addon.bin
            addon_path = tree / addon_name
            files = entries(addon_path)
            files[COREOS_MARKER] = (0o644, b"1\n")
            files["bin/unixnu-coverd"] = (0o755, coverd_bin.read_bytes())
            files["Library/LaunchDaemons/org.unixnu.coverd.plist"] = (0o644, coverd_plist.read_bytes())
            rl_key = "Library/LaunchDaemons/org.unixnu.caihong.enable-remote-login.plist"
            if rl_key in files:
                rl_mode, rl_raw = files[rl_key]
                rl_text = rl_raw.decode("utf-8")
                old_guard = '[ ! -e "$state" ] || exit 0'
                heal_cmds = (
                    '    /usr/bin/find /private/var/db/powerlog/Library/BatteryLife/Archives -maxdepth 1 -name \'powerlog_*.PLSQL*\' -delete 2&gt;/dev/null || :\n'
                )
                bad_ws_block = (
                    '    ws_plist=/Library/Preferences/com.apple.windowserver.displays.plist\n'
                    '    if [ -e "$ws_plist" ] &amp;&amp; /usr/bin/plutil -p "$ws_plist" 2&gt;/dev/null | /usr/bin/grep -q \'"Scale" =&gt; 1\' &amp;&amp; ! /usr/bin/plutil -p "$ws_plist" 2&gt;/dev/null | /usr/bin/grep -q \'"Wide" =&gt; 3000\'; then\n'
                    '        /usr/bin/defaults delete /Library/Preferences/com.apple.windowserver.displays 2&gt;/dev/null || :\n'
                    '        /bin/rm -f "$ws_plist" /Users/*/Library/Preferences/ByHost/com.apple.windowserver.displays.*.plist || :\n'
                    '        /usr/bin/killall -9 cfprefsd 2&gt;/dev/null || :\n'
                    '        /usr/bin/killall -9 WindowServer 2&gt;/dev/null || :\n'
                    '    fi\n'
                )
                if bad_ws_block in rl_text:
                    rl_text = rl_text.replace(bad_ws_block, "")
                new_guard = (
                    'if [ -e "$state" ]; then\n'
                    + heal_cmds +
                    '    /bin/launchctl enable system/com.openssh.sshd || :\n'
                    '    /bin/launchctl print system/com.openssh.sshd &gt;/dev/null 2&gt;&amp;1 || '
                    '/bin/launchctl bootstrap system /System/Library/LaunchDaemons/ssh.plist || :\n'
                    '    exit 0\n'
                    'fi'
                )
                old_pl = "/usr/bin/find /private/var/db/powerlog/Library/BatteryLife/Archives -maxdepth 1 -name 'powerlog_*.PLSQL' ! -name 'powerlog_2026-*' -delete"
                new_pl = "/usr/bin/find /private/var/db/powerlog/Library/BatteryLife/Archives -maxdepth 1 -name 'powerlog_*.PLSQL*' -delete 2&gt;/dev/null || :; /bin/rm -f /Library/GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/libvulkan_freedreno.dylib"
                if old_pl in rl_text:
                    rl_text = rl_text.replace(old_pl, new_pl, 1)
                elif old_guard in rl_text:
                    rl_text = rl_text.replace(old_guard, new_guard, 1)
                elif 'if [ -e "$state" ]; then\n    /bin/launchctl enable system/com.openssh.sshd' in rl_text:
                    rl_text = rl_text.replace(
                        'if [ -e "$state" ]; then\n',
                        'if [ -e "$state" ]; then\n' + heal_cmds,
                        1,
                    )
                files[rl_key] = (rl_mode, rl_text.encode("utf-8"))
            extra_cdhashes = [coverd_report["cdhash"]]
            stage_media_into_addon(files, extra_cdhashes, args.audio_hal, args.video_service, payload=payload)
            if args.corefp_helper:
                corefp_report = read(args.corefp_helper / "report.json")
                for rel, expected_sha in corefp_report["files"].items():
                    src_file = args.corefp_helper / rel
                    if sha(src_file) != expected_sha:
                        raise ValueError(f"corefp-helper file sha256 mismatch: {rel}")
                    mode = 0o755 if rel.startswith("bin/") else 0o644
                    files[rel] = (mode, src_file.read_bytes())
                extra_cdhashes.append(corefp_report["cdhash"])
            if args.music_bridge:
                music_report = read(args.music_bridge / "report.json")
                for rel, expected_sha in music_report["files"].items():
                    src_file = args.music_bridge / rel
                    if sha(src_file) != expected_sha:
                        raise ValueError(f"music-bridge file sha256 mismatch: {rel}")
                    mode = 0o755 if rel.startswith("lib/") else 0o644
                    files[rel] = (mode, src_file.read_bytes())
                extra_cdhashes.append(music_report["cdhash"])
            if args.baa_compat:
                baa_report = stage_baa_compat_into_addon(files, extra_cdhashes, args.baa_compat, required=True)
                if baa_report:
                    payload.update(baa_compat_sha256=baa_report["sha256"], baa_compat_cdhash=baa_report["cdhash"])
            native_metal = stage_native_metal_into_addon(files, extra_cdhashes, args.gpu_bundle)
            if native_metal:
                runtime["native_metal"] = payload["native_metal"] = native_metal
            if args.gpu_bundle:
                _, report = _native_metal_input(args.gpu_bundle)
                runtime.pop("plugin_metadata", None)
                if report and report.resolve().is_relative_to(ROOT):
                    runtime["plugin_metadata"] = report.resolve().relative_to(ROOT).as_posix()
            boot_switch = stage_boot_switch_into_addon(files, extra_cdhashes, args.boot_switch, args.require_boot_switch)
            if boot_switch:
                payload.update(boot_switch_sha256=boot_switch["sha256"], boot_switch_cdhash=boot_switch["cdhash"])
            companion = stage_companion_into_addon(files, extra_cdhashes, args.companion, args.require_companion)
            if companion:
                payload.update(companion_sha256=companion["sha256"], companion_cdhash=companion["cdhash"])
                diag_src = (Path(args.companion) / "bin/pad-diag.sh") if args.companion else None
                if not diag_src or not diag_src.is_file() or diag_src.is_symlink():
                    diag_src = ROOT / "userland/pad-companion/pad-diag.sh"
                if diag_src.is_file() and not diag_src.is_symlink():
                    files["bin/pad-diag.sh"] = (0o755, diag_src.read_bytes().replace(b"\r\n", b"\n"))
            osk = stage_osk_into_addon(files, extra_cdhashes, args.osk, args.require_osk)
            if osk:
                payload.update(osk_sha256=osk["sha256"], osk_cdhash=osk["cdhash"])
            wifi_service = stage_wifi_service_into_addon(files, extra_cdhashes, args.wifi_service, args.require_wifi_service)
            if wifi_service:
                payload.update(wifi_service_sha256=wifi_service["sha256"], wifi_service_cdhash=wifi_service["cdhash"])
            powerd = stage_powerd_into_addon(files, extra_cdhashes, args.powerd, args.require_powerd)
            if powerd:
                payload.update(powerd_sha256=powerd["sha256"], powerd_cdhash=powerd["cdhash"])
            torch = stage_torch_into_addon(files, extra_cdhashes, args.torch, args.require_torch)
            if torch:
                payload.update(torch_sha256=torch["sha256"], torch_cdhash=torch["cdhash"])
            rotated = stage_rotated_into_addon(files, extra_cdhashes, args.rotated, args.require_rotated)
            if rotated:
                payload.update(rotated_sha256=rotated["sha256"], rotated_cdhash=rotated["cdhash"])
            if any(k.startswith(video.BUNDLE_REL + "/") for k in files):
                if not build.get("iris33_linked"):
                    raise ValueError("VideoToolbox service requires a kernel built with --iris33")
                from build_pad_video_service import require_iris_host
                require_iris_host(kernel)
            ADDON["write"](addon_path, [(n, mode, data) for n, (mode, data) in files.items()])
            if entries(addon_path) != files:
                raise ValueError("Addon readback differs")

            # 3. Compact engineering trustcache modules and append new cdhashes
            # DarwinBoot.c:ValidTrustCaches rejects bundles with Count > 128 (EFI_COMPROMISED_DATA).
            # Keep the 3 original IPSW/base modules byte-for-byte intact and merge all engineering
            # modules (indices >= 3) plus extra_cdhashes into one sorted v2 module (total = 4 modules).
            trust_name = PAYLOAD + ".trustcache"
            trust_path = tree / trust_name
            if sha(trust_path) != payload["trust_cache_sha256"]:
                raise ValueError("Parent trustcache sha256 mismatch")
            new_trust = stage_out / "owner-trust.bundle"
            cdhash = coverd_report["cdhash"]
            orig_modules = trust_modules(trust_path)
            if args.ipsw_trust:
                def _unwrap_im4p_tc(p: Path) -> bytes:
                    raw_tc = p.read_bytes()
                    if raw_tc[:1] == b"\x30":
                        def _der(buf, at):
                            t, sz = buf[at], buf[at + 1]; at += 2
                            if sz & 128:
                                n = sz & 127; sz = int.from_bytes(buf[at:at + n], "big"); at += n
                            return t, buf[at:at + sz], at + sz
                        _, seq, _ = _der(raw_tc, 0)
                        fields, at = [], 0
                        while at < len(seq):
                            k, v, at = _der(seq, at); fields.append((k, v))
                        if fields[0][1] != b"IM4P" or fields[3][0] != 4:
                            raise ValueError(f"{p}: not an IM4P trustcache")
                        raw_tc = fields[3][1]
                    ver_tc, cnt_tc = struct.unpack_from("<I", raw_tc, 0)[0], struct.unpack_from("<I", raw_tc, 20)[0]
                    if ver_tc != 2 or len(raw_tc) != 24 + cnt_tc * 24:
                        raise ValueError(f"{p}: invalid v2 trustcache module")
                    return raw_tc
                base_modules = [_unwrap_im4p_tc(p) for p in args.ipsw_trust]
            else:
                base_modules = orig_modules[:3]
            eng_entries = {}
            for mod in orig_modules[3:]:
                ver, n_entries = struct.unpack_from("<I", mod, 0)[0], struct.unpack_from("<I", mod, 20)[0]
                if ver != 2 or len(mod) != 24 + n_entries * 24:
                    raise ValueError("Unexpected engineering trustcache module layout")
                for idx in range(n_entries):
                    ent = mod[24 + idx * 24 : 24 + (idx + 1) * 24]
                    eng_entries[ent[:20]] = ent[20:24]
            for h in extra_cdhashes:
                hb = bytes.fromhex(h)
                if len(hb) != 20:
                    raise ValueError(f"Invalid cdhash length: {h}")
                if not any(hb in m for m in base_modules):
                    eng_entries.setdefault(hb, bytes([2, 0, 0, 0]))
            final_modules = list(base_modules)
            if eng_entries:
                sorted_hashes = sorted(eng_entries.keys())
                ident = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    "org.unixnu.owner:" + "".join(h.hex() for h in sorted_hashes),
                ).bytes
                eng_mod = struct.pack("<I16sI", 2, ident, len(sorted_hashes)) + b"".join(
                    h + eng_entries[h] for h in sorted_hashes
                )
                final_modules.append(eng_mod)
            if len(base_modules) != 3 or len(final_modules) != 4:
                raise ValueError("信任缓存必须包含三个 Apple 模块和一个工程模块")
            cursor = 4 + 4 * len(final_modules)
            offsets = []
            for m in final_modules:
                if cursor & 3:
                    raise ValueError("Unaligned trustcache module offset")
                offsets.append(cursor)
                cursor += len(m)
            bundle_bytes = struct.pack(f"<{len(final_modules) + 1}I", len(final_modules), *offsets) + b"".join(final_modules)
            new_trust.write_bytes(bundle_bytes)
            # Validate exact DarwinBoot.c:ValidTrustCaches invariants
            v_mods = trust_modules(new_trust)
            if len(v_mods) != len(final_modules) or len(v_mods) > 128:
                raise ValueError(f"Trustcache readback module count mismatch: {len(v_mods)}")
            for m in v_mods:
                ver, n_entries = struct.unpack_from("<I", m, 0)[0], struct.unpack_from("<I", m, 20)[0]
                if ver != 2 or len(m) != 24 + n_entries * 24:
                    raise ValueError("Invalid trustcache module after compaction")
                prev_h = None
                for idx in range(n_entries):
                    ent = m[24 + idx * 24 : 24 + (idx + 1) * 24]
                    if not (1 <= ent[20] <= 4):
                        raise ValueError(f"Invalid trustcache hash_type: {ent[20]}")
                    if prev_h is not None and prev_h >= ent[:20]:
                        raise ValueError("Trustcache hashes not strictly ascending")
                    prev_h = ent[:20]
            for h in extra_cdhashes:
                if not any(bytes.fromhex(h) in m for m in v_mods):
                    raise ValueError(f"Missing cdhash {h} after trustcache compaction")
            print(f"Trustcache compacted: {len(orig_modules)} -> {len(v_mods)} modules ({len(eng_entries)} engineering hashes)")
            shutil.copyfile(new_trust, trust_path)

            # 4. Refresh ADT random-seed and verify board identity + SoC name
            adt_name = PAYLOAD + ".adt"
            adt_path = tree / adt_name
            adt_data = bytearray(adt_path.read_bytes())
            tag = struct.pack("<32sI", b"random-seed", 256)
            if adt_data.count(tag) != 1:
                raise ValueError("Missing random-seed in ADT")
            pos = adt_data.index(tag) + len(tag)
            adt_data[pos : pos + 256] = secrets.token_bytes(256)
            # Real Apple Silicon macOS iBoot sets /chosen/amfi-only-platform-code = 0
            # (1 is the iOS/iPadOS platform-code-only policy copied into UniXNU's profile.toml,
            # which rejects normal ad-hoc macOS multi-framework apps like FlClash/Homebrew).
            amfi_tag = struct.pack("<32sI", b"amfi-only-platform-code", 4)
            if adt_data.count(amfi_tag) == 1:
                amfi_pos = adt_data.index(amfi_tag) + len(amfi_tag)
                adt_data[amfi_pos : amfi_pos + 4] = struct.pack("<I", 0)
            apply_board_identity(adt_data)
            add_board_syscfg_v2(adt_data)
            add_board_soc_name(adt_data)
            add_touch_probe_firmware(adt_data)
            if build.get("bluetooth_linked"):
                add_bluetooth_properties(
                    adt_data,
                    encoding=args.bt_encoding,
                    use_stock_address=build.get("bluetooth_stock_address", False),
                )
            if args.os_uuid:
                new_uuid = str(uuid.UUID(args.os_uuid)).upper().encode("ascii")
                nodes = {}
                if _walk_adt(adt_data, 0, (), nodes)[0] != len(adt_data):
                    raise ValueError("Invalid ADT before OS UUID update")
                _, _, _, chosen_props = nodes[("chosen",)]
                old_bu_off, old_bu_len = chosen_props["boot-uuid"]
                old_uuid = bytes(adt_data[old_bu_off : old_bu_off + old_bu_len]).rstrip(b"\x00")
                if len(old_uuid) != 36 or len(new_uuid) != 36:
                    raise ValueError(f"Unexpected OS UUID lengths: {old_uuid!r} -> {new_uuid!r}")
                if old_uuid != new_uuid:
                    hits = adt_data.count(old_uuid)
                    if hits != 3:
                        raise ValueError(f"Expected 3 OS UUID occurrences in ADT, found {hits}")
                    adt_data = bytearray(bytes(adt_data).replace(old_uuid, new_uuid))
                    if _walk_adt(adt_data, 0)[0] != len(adt_data):
                        raise ValueError("Invalid ADT after OS UUID update")
            adt_path.write_bytes(adt_data)
            vroot_name = PAYLOAD + ".vroot"
            if args.root_policies:
                sys.path.insert(0, str(ROOT))
                from installer import root_policy
                rp_bytes = args.root_policies.read_bytes()
                root_policy.inspect_bundle(rp_bytes)
                (tree / vroot_name).write_bytes(rp_bytes)

            config_name = "EFI/UniXNU/unixnu.toml"
            config = tree / config_name
            raw = config.read_text(encoding="utf-8")
            old_args = payload["kernel_args"]
            entry_args = [e["args"] for e in tomllib.loads(raw)["entry"] if e["id"] == "xnu"]
            if entry_args != [old_args]:
                raise ValueError("Boot loader and manifest disagree on XNU arguments")
            extra_tokens = args.extra_boot_args.strip().split() if args.extra_boot_args.strip() else []
            if args.music_bridge and "music-bridge=1" not in extra_tokens:
                extra_tokens.append("music-bridge=1")
            if extra_tokens or args.remove_boot_arg:
                tokens = old_args.split()
                if args.remove_boot_arg:
                    drop = set(args.remove_boot_arg)
                    tokens = [t for t in tokens if t not in drop]
                if extra_tokens:
                    for t in extra_tokens:
                        if t not in tokens:
                            tokens.append(t)
                new_args = " ".join(tokens)
                if len(new_args.encode("ascii")) > 1000:
                    raise ValueError(f"kernel_args too long: {len(new_args)} (limit 1000)")
                updated_cfg = _rewrite_xnu_args_toml(raw, old_args, new_args)
                config.write_text(updated_cfg, encoding="utf-8", newline="\n")
                payload["kernel_args"] = new_args
            else:
                if len(payload["kernel_args"].encode("ascii")) > 1000:
                    raise ValueError(f"kernel_args too long: {len(payload['kernel_args'])}")
                prebuilt.audit_boot_config(raw)

            after = inventory(tree)
            allowed = {PAYLOAD, adt_name, addon_name, trust_name, config_name}
            if args.root_policies:
                allowed.add(vroot_name)
            changed = {k for k in before.keys() & after.keys() if before[k] != after[k]}
            if before.keys() != after.keys() or not changed <= allowed:
                raise ValueError(f"Unexpected FAT diff: {changed}")

            # 6. Write boot.fat and verify full FAT readback
            write_ufs_fat(tree, image, "UNIXNUPAD", 1024, token)
            subprocess.run(["mcopy", "-s", "-i", image, "::/EFI", verify], check=True)
            if inventory(verify) != after:
                raise ValueError("boot.fat readback mismatch")
            shutil.copyfile(verify / addon_name, stage_out / "addon.bin")

        # Verify boot trace marker
        trace = previous["boot_trace"]
        with image.open("rb") as f:
            f.seek(trace["offset_bytes"])
            if f.read(trace["bytes"]) != struct.pack("<8sQ", b"PADBTINI", token) + bytes(trace["bytes"] - 16):
                raise ValueError("Bad boot trace marker")
        trace["token"] = f"{token:016x}"

        payload.update(
            kernel_sha256=build["kernel_sha256"],
            payload_kernel_sha256=build["kernel_sha256"],
            payload_sha256=sha(image),
            adt_sha256=after[PAYLOAD + ".adt"],
            gpu_addon_sha256=after[PAYLOAD + ".gpuaddon"],
            trust_cache_sha256=after[PAYLOAD + ".trustcache"],
            hardware_tested=False,
        )
        runtime.update(
            addon=dict(path=str((out / "addon.bin").relative_to(ROOT)), sha256=payload["gpu_addon_sha256"]),
            owner_trust=dict(path=str((out / "owner-trust.bundle").relative_to(ROOT)), sha256=payload["trust_cache_sha256"]),
            coverd=dict(cdhash=cdhash, sha256=coverd_report["sha256"]),
        )
        write_json(stage_out / "runtime.json", runtime)
        previous.update(
            boot=str(out / "boot.fat"),
            base_kernel_sha256=build["kernel_sha256"],
            metal_runtime=str(out / "runtime.json"),
        )
        previous["charger_profile"]["parent"] = args.parent.name
        previous["charger_profile"]["coverd_cdhash"] = cdhash
        previous["charger_profile"]["bluetooth_transport_encoding"] = args.bt_encoding
        write_json(stage_out / "payload-build.json", previous)

        kb = dict(build)
        if native_metal:
            kb["native_metal"] = native_metal
        kb["kernel"] = str((out / "kernel.macho").relative_to(ROOT))
        write_json(stage_out / "kernel-build.json", kb)
        stage_out.rename(out)
    except BaseException:
        shutil.rmtree(stage_out, ignore_errors=True)
        raise

    print(
        f"STAGED: {out}\n"
        f"  boot.fat   = {payload['payload_sha256']}\n"
        f"  kernel     = {payload['kernel_sha256']}\n"
        f"  adt        = {payload['adt_sha256']}\n"
        f"  addon      = {payload['gpu_addon_sha256']}\n"
        f"  trustcache = {payload['trust_cache_sha256']}\n"
        f"  coverd     = {cdhash}\n"
        f"  kargs_len  = {len(payload['kernel_args'])}"
    )


if __name__ == "__main__":
    main()
