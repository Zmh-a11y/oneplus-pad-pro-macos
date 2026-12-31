#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并核验 OPD2404 的启动切换工具。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "userland/boot-switch/boot-switch.c"
IDENT = "org.opd2404.boot-switch"
BINARY = "bin/boot-switch"
PLIST = "Library/LaunchDaemons/org.opd2404.boot-healthy.plist"
BOOTD = "Library/LaunchDaemons/org.opd2404.bootd.plist"


def write_bundle_code_resources(contents_dir: Path) -> Path:
    """为 macOS .app/.bundle 生成标准 Contents/_CodeSignature/CodeResources 密封清单。"""
    contents = Path(contents_dir)
    files_v1: dict[str, bytes] = {}
    files_v2: dict[str, dict[str, bytes]] = {}
    skip_top = {"Info.plist", "PkgInfo", "MacOS", "_CodeSignature"}
    for item in sorted(contents.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        rel = item.relative_to(contents).as_posix()
        top = rel.split("/", 1)[0]
        if top in skip_top:
            continue
        body = item.read_bytes()
        h1 = hashlib.sha1(body).digest()
        h2 = hashlib.sha256(body).digest()
        files_v1[rel] = h1
        files_v2[rel] = {"hash": h1, "hash2": h2}
    code_resources = {
        "files": files_v1,
        "files2": files_v2,
        "rules": {
            "^Resources/": True,
            "^Resources/.*\\.lproj/": {"optional": True, "weight": 1000.0},
            "^Resources/.*\\.lproj/locversion.plist$": {"omit": True, "weight": 1100.0},
            "^Resources/Base\\.lproj/": {"weight": 1010.0},
            "^version.plist$": True,
        },
        "rules2": {
            ".*\\.dSYM($|/)": {"weight": 11.0},
            "^(.*/)?\\.DS_Store$": {"omit": True, "weight": 2000.0},
            "^(Frameworks|SharedFrameworks|PlugIns|Plug-ins|XPCServices|Helpers|MacOS|Library/(Automator|Spotlight|LoginItems))/": {
                "nested": True,
                "weight": 10.0,
            },
            "^.*": True,
            "^Info\\.plist$": {"omit": True, "weight": 20.0},
            "^PkgInfo$": {"omit": True, "weight": 20.0},
            "^Resources/": {"weight": 20.0},
            "^Resources/.*\\.lproj/": {"optional": True, "weight": 1000.0},
            "^Resources/.*\\.lproj/locversion.plist$": {"omit": True, "weight": 1100.0},
            "^Resources/Base\\.lproj/": {"weight": 1010.0},
            "^[^/]+$": {"nested": True, "weight": 10.0},
            "^embedded\\.provisionprofile$": {"weight": 20.0},
            "^version\\.plist$": {"weight": 20.0},
        },
    }
    seal = contents / "_CodeSignature/CodeResources"
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_bytes(plistlib.dumps(code_resources))
    return seal


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes((n,))
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes((0x80 | len(raw),)) + raw


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes((tag,)) + _der_len(len(body)) + body


def _der_encode_int(val: int) -> bytes:
    if val == 0:
        raw = b"\x00"
    elif val > 0:
        raw = val.to_bytes((val.bit_length() + 8) // 8, "big")
    else:
        nbytes = ((val + 1).bit_length() + 8) // 8
        raw = val.to_bytes(nbytes, "big", signed=True)
    return _der_tlv(0x02, raw)


def _der_encode_entitlement_dict(mapping: dict) -> bytes:
    """将字典编码为 Apple CoreEntitlements 规范上下文构造标签 0xB0，并按原始键名 UTF-8 字节序排序。"""
    entries = []
    for k, v in sorted(mapping.items(), key=lambda kv: str(kv[0]).encode("utf-8")):
        key_bytes = str(k).encode("utf-8")
        entries.append(_der_tlv(0x30, _der_tlv(0x0C, key_bytes) + _der_encode_entitlement_value(v)))
    return _der_tlv(0xB0, b"".join(entries))


def _der_encode_entitlement_value(val) -> bytes:
    if isinstance(val, bool):
        return _der_tlv(0x01, b"\xff" if val else b"\x00")
    if isinstance(val, int):
        return _der_encode_int(val)
    if isinstance(val, str):
        return _der_tlv(0x0C, val.encode("utf-8"))
    if isinstance(val, (list, tuple)):
        return _der_tlv(0x30, b"".join(_der_encode_entitlement_value(v) for v in val))
    if isinstance(val, dict):
        return _der_encode_entitlement_dict(val)
    raise TypeError(f"不支持的 Entitlement DER 值类型: {type(val).__name__}")


def encode_der_entitlements(entitlements_dict: dict) -> bytes:
    """将 Entitlements 字典编码为 Apple CoreEntitlements 规范 ASN.1 DER（[APPLICATION 16] { INT(1), CONT [16] }）。"""
    return _der_tlv(0x70, _der_encode_int(1) + _der_encode_entitlement_dict(entitlements_dict))


EMPTY_REQUIREMENTS_BLOB = struct.pack(">3I", 0xFADE0C01, 12, 0)
EMPTY_CMS_BLOB = struct.pack(">2I", 0xFADE0B01, 8)


def resign_macho_adhoc(
    binary_path: Path,
    ident: str,
    *,
    entitlements_plist: Path | None = None,
    special_slots: dict[int, bytes] | None = None,
    main_binary: bool = True,
) -> bytes:
    """将 thin arm64e Mach-O 重签为 Apple codesign/rcodesign 标准兼容的 v0x20400 Ad-Hoc SuperBlob。

    补齐 ldid-metal 缺失的 __TEXT execSegBase/execSegLimit/execSegFlags(CS_EXECSEG_MAIN_BINARY)、
    CSSLOT_REQUIREMENTS (slot 2 / -2)、CSSLOT_DER_ENTITLEMENTS (slot 7 / -7) 及空 CMS 槽位，
    避免 macOS 27 Gatekeeper / syspolicyd 误报“.app 已损坏”。
    """
    path = Path(binary_path)
    raw = bytearray(path.read_bytes())
    if len(raw) < 32:
        raise ValueError("Mach-O 文件头不完整")
    magic, cpu, sub, kind, ncmds, sizeofcmds = struct.unpack_from("<6I", raw, 0)
    valid_kinds = (2,) if main_binary else (6, 8)
    if (magic, cpu) != (0xFEEDFACF, 0x100000C) or kind not in valid_kinds:
        raise ValueError("Mach-O 类型与待签名的 arm64/arm64e 程序或插件不符")

    at = 32
    end = 32 + sizeofcmds
    if end > len(raw):
        raise ValueError("Mach-O 加载命令越界")
    text_fileoff = 0
    text_filesize = 0
    linkedit_cmd_off = None
    linkedit_fileoff = 0
    cs_cmd_off = None
    cs_dataoff = None

    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<2I", raw, at)
        if cmd == 0x19:  # LC_SEGMENT_64
            segname = bytes(raw[at + 8 : at + 24]).split(b"\0", 1)[0]
            _, _, fileoff, filesize = struct.unpack_from("<4Q", raw, at + 24)
            if segname == b"__TEXT":
                text_fileoff = fileoff
                text_filesize = filesize
            elif segname == b"__LINKEDIT":
                linkedit_cmd_off = at
                linkedit_fileoff = fileoff
        elif cmd == 0x1D:  # LC_CODE_SIGNATURE
            cs_cmd_off = at
            cs_dataoff, _ = struct.unpack_from("<2I", raw, at + 8)
        at += cmdsize

    if cs_cmd_off is None or cs_dataoff is None or linkedit_cmd_off is None:
        raise ValueError("Mach-O 缺少 LC_CODE_SIGNATURE 或 __LINKEDIT 段")
    if text_filesize == 0:
        raise ValueError("Mach-O 缺少有效的 __TEXT 段大小")

    code_limit = cs_dataoff
    # 先截断旧签名，确保待哈希代码区精确为 [0, code_limit)
    del raw[code_limit:]

    slots_data: dict[int, bytes] = dict(special_slots or {})
    extra_blobs: list[tuple[int, bytes]] = [(2, EMPTY_REQUIREMENTS_BLOB)]
    slots_data[2] = EMPTY_REQUIREMENTS_BLOB

    if entitlements_plist is not None and Path(entitlements_plist).is_file():
        xml_bytes = Path(entitlements_plist).read_bytes()
        ent_dict = plistlib.loads(xml_bytes)
        if isinstance(ent_dict, dict) and ent_dict:
            xml_blob = struct.pack(">2I", 0xFADE7171, 8 + len(xml_bytes)) + xml_bytes
            der_body = encode_der_entitlements(ent_dict)
            der_blob = struct.pack(">2I", 0xFADE7172, 8 + len(der_body)) + der_body
            extra_blobs.append((5, xml_blob))
            extra_blobs.append((7, der_blob))
            slots_data[5] = xml_blob
            slots_data[7] = der_blob

    extra_blobs.append((0x10000, EMPTY_CMS_BLOB))

    page_shift = 12
    page_size = 1 << page_shift
    n_code_slots = (code_limit + page_size - 1) // page_size
    n_special_slots = max(slots_data.keys()) if slots_data else 0

    ident_bytes = ident.encode("utf-8") + b"\x00"
    # CodeDirectory v0x20400 头部长度固定为 88 字节：
    # 44B (v0x20001 base) + 4B scatterOffset + 4B teamOffset + 4B spare3 + 8B codeLimit64 + 8B execSegBase + 8B execSegLimit + 8B execSegFlags = 88B
    cd_header_len = 88
    ident_offset = cd_header_len
    hash_offset = ident_offset + len(ident_bytes) + n_special_slots * 32

    special_hashes = bytearray()
    for slot_idx in range(n_special_slots, 0, -1):
        payload = slots_data.get(slot_idx)
        special_hashes.extend(hashlib.sha256(payload).digest() if payload is not None else (b"\x00" * 32))

    # 先确定 SuperBlob 最终尺寸并回写头部 LC_CODE_SIGNATURE 与 __LINKEDIT，再计算代码页哈希，
    # 确保 page 0 的 SHA-256 严格覆盖更新后的加载命令。
    cd_len = hash_offset + n_code_slots * 32
    sb_header_len = 12 + (1 + len(extra_blobs)) * 8
    sb_raw_len = sb_header_len + cd_len + sum(len(b) for _, b in extra_blobs)
    sb_pad = (-sb_raw_len) % 16
    new_cs_size = sb_raw_len + sb_pad

    struct.pack_into("<2I", raw, cs_cmd_off + 8, code_limit, new_cs_size)
    new_linkedit_filesize = (code_limit + new_cs_size) - linkedit_fileoff
    new_linkedit_vmsize = (new_linkedit_filesize + 0x3FFF) & ~0x3FFF
    struct.pack_into("<Q", raw, linkedit_cmd_off + 32, new_linkedit_vmsize)
    struct.pack_into("<Q", raw, linkedit_cmd_off + 48, new_linkedit_filesize)

    code_hashes = bytearray()
    for i in range(n_code_slots):
        chunk = raw[i * page_size : min((i + 1) * page_size, code_limit)]
        code_hashes.extend(hashlib.sha256(chunk).digest())

    exec_seg_flags = 0x1 if main_binary else 0x0  # CS_EXECSEG_MAIN_BINARY
    cd_header = struct.pack(
        ">9I4B4IQ3Q",
        0xFADE0C02,          # magic
        cd_len,              # length
        0x20400,             # version
        0x00000002,          # flags: CS_ADHOC
        hash_offset,         # hashOffset
        ident_offset,        # identOffset
        n_special_slots,     # nSpecialSlots
        n_code_slots,        # nCodeSlots
        code_limit,          # codeLimit
        32,                  # hashSize (SHA-256)
        2,                   # hashType (kSecCodeSignatureHashSHA256)
        0,                   # platform
        page_shift,          # pageSize (log2 = 12 -> 4096)
        0,                   # spare2
        0,                   # scatterOffset
        0,                   # teamOffset
        0,                   # spare3
        0,                   # codeLimit64
        text_fileoff,        # execSegBase
        text_filesize,       # execSegLimit
        exec_seg_flags,      # execSegFlags
    )
    assert len(cd_header) == cd_header_len
    cd_blob = cd_header + ident_bytes + bytes(special_hashes) + bytes(code_hashes)
    assert len(cd_blob) == cd_len

    all_blobs = [(0, cd_blob), *extra_blobs]
    offsets = []
    cur = sb_header_len
    for slot_id, blob in all_blobs:
        offsets.append((slot_id, cur))
        cur += len(blob)
    assert cur == sb_raw_len
    superblob = bytearray(struct.pack(">3I", 0xFADE0CC0, cur, len(all_blobs)))
    for slot_id, off in offsets:
        superblob.extend(struct.pack(">2I", slot_id, off))
    for _, blob in all_blobs:
        superblob.extend(blob)
    if sb_pad:
        superblob.extend(b"\x00" * sb_pad)
    assert len(superblob) == new_cs_size

    raw.extend(superblob)

    final_bytes = bytes(raw)
    path.write_bytes(final_bytes)
    return final_bytes


def verify_macho_cdhash(data, expected_ident, *, special_slots=None, require_execseg=False, bundle=False):
    """校验 thin arm64e 主程序或指定的 MH_BUNDLE 插件的 CodeDirectory。"""
    if len(data) < 32:
        raise ValueError("Mach-O 文件头不完整")
    magic, cpu, sub, kind, count, size = struct.unpack_from("<6I", data)
    if (magic, cpu, kind) != (0xFEEDFACF, 0x100000C, 8 if bundle else 2) or sub not in (2, 0x80000002, 0x81000002):
        raise ValueError("arm64e Mach-O 类型与预期不符")
    at, end = 32, 32 + size
    if end > len(data):
        raise ValueError("Mach-O 加载命令越界")
    signature = None
    text_filesize = 0
    for _ in range(count):
        if at + 8 > end:
            raise ValueError("Mach-O 加载命令缺失")
        cmd, length = struct.unpack_from("<2I", data, at)
        if length < 8 or length % 8 or at + length > end:
            raise ValueError("Mach-O 加载命令长度错误")
        if cmd == 0x19 and length >= 72:
            segname = data[at + 8 : at + 24].split(b"\0", 1)[0]
            if segname == b"__TEXT":
                _, _, _, text_filesize = struct.unpack_from("<4Q", data, at + 24)
        elif cmd == 0x1D:
            if length != 16 or signature is not None:
                raise ValueError("LC_CODE_SIGNATURE 无效")
            signature = struct.unpack_from("<2I", data, at + 8)
        at += length
    if at != end or signature is None:
        raise ValueError("签名命令缺失或命令表长度错误")
    offset, length = signature
    if offset < end or length < 12 or offset + length > len(data):
        raise ValueError("签名范围无效")
    blob = data[offset:offset + length]
    magic, size, entries = struct.unpack_from(">3I", blob)
    table_end = 12 + entries * 8
    if magic != 0xFADE0CC0 or not table_end <= size <= length:
        raise ValueError("无效的签名 SuperBlob")
    cd = None
    has_requirements_slot = False
    der_ent_blob = None
    for slot, pos in struct.iter_unpack(">2I", blob[12:table_end]):
        if pos < table_end or pos + 8 > size:
            raise ValueError("签名索引越界")
        tag, n = struct.unpack_from(">2I", blob, pos)
        if n < 8 or pos + n > size:
            raise ValueError("签名子块越界")
        if slot == 0:
            if cd is not None or tag != 0xFADE0C02 or n < 44:
                raise ValueError("主 CodeDirectory 无效")
            cd = blob[pos:pos + n]
        elif slot == 2 and tag == 0xFADE0C01:
            has_requirements_slot = True
        elif slot == 7 and tag == 0xFADE7172:
            der_ent_blob = blob[pos:pos + n]
    if der_ent_blob is not None:
        der_payload = der_ent_blob[8:]
        if len(der_payload) < 6 or der_payload[0] != 0x70:
            raise ValueError("DER entitlements 容器标签无效")
        len_byte = der_payload[1]
        if len_byte < 0x80:
            inner_off, inner_len = 2, len_byte
        else:
            len_n = len_byte & 0x7F
            if len_n == 0 or 2 + len_n > len(der_payload):
                raise ValueError("DER entitlements 容器标签无效")
            inner_off = 2 + len_n
            inner_len = int.from_bytes(der_payload[2:inner_off], "big")
        if (inner_off + inner_len != len(der_payload)
                or der_payload[inner_off:inner_off + 4] != b"\x02\x01\x01\xb0"):
            raise ValueError("DER entitlements 容器标签无效")
    if cd is None:
        raise ValueError("缺少主 CodeDirectory")
    cd_version = struct.unpack_from(">I", cd, 8)[0]
    flags, hashes, ident, specials, pages, limit = struct.unpack_from(">6I", cd, 12)
    if not flags & 2 or limit != offset or cd[36:38] != b"\x20\x02" or not 12 <= cd[39] <= 16:
        raise ValueError("需要 SHA-256 临时签名及完整代码范围")
    exec_seg_limit = 0
    exec_seg_flags = 0
    if cd_version >= 0x20400 and len(cd) >= 88:
        _, exec_seg_limit, exec_seg_flags = struct.unpack_from(">3Q", cd, 64)
    if require_execseg:
        if cd_version < 0x20400 or len(cd) < 88:
            raise ValueError("Bundle 签名需要 CodeDirectory v0x20400+")
        if text_filesize and exec_seg_limit != text_filesize:
            raise ValueError(f"CodeDirectory execSegLimit ({exec_seg_limit}) 与 __TEXT ({text_filesize}) 不匹配")
        if bool(exec_seg_flags & 0x1) == bundle:
            raise ValueError("CodeDirectory 的 CS_EXECSEG_MAIN_BINARY 标志与 Mach-O 类型不符")
        if not has_requirements_slot:
            raise ValueError("SuperBlob 缺少 CSSLOT_REQUIREMENTS (slot 2)")
    page_size = 1 << cd[39]
    strings_end = hashes - specials * 32
    if not 44 <= ident < strings_end or hashes + pages * 32 > len(cd):
        raise ValueError("CodeDirectory 偏移越界")
    if not cd[ident:strings_end].startswith(expected_ident.encode() + b"\0"):
        raise ValueError("签名标识不匹配")
    if pages != (limit + page_size - 1) // page_size:
        raise ValueError("签名未覆盖全部代码页")
    for i in range(pages):
        start = hashes + 32 * i
        page = data[i * page_size:min((i + 1) * page_size, limit)]
        if cd[start:start + 32] != hashlib.sha256(page).digest():
            raise ValueError(f"代码页 {i} 的 SHA-256 不匹配")
    if special_slots:
        if specials < max(special_slots.keys()):
            raise ValueError("CodeDirectory 缺少必需的 Bundle 特殊槽位")
        for slot_idx, slot_bytes in special_slots.items():
            pos = hashes - 32 * slot_idx
            if pos < 44 or cd[pos:pos + 32] != hashlib.sha256(slot_bytes).digest():
                raise ValueError(f"CodeDirectory 特殊槽位 -{slot_idx} SHA-256 不匹配")
    result = dict(cdhash=hashlib.sha256(cd).hexdigest()[:40],
                  sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                  code_directory_page_bytes=page_size)
    if require_execseg:
        result.update(identifier=expected_ident, version=cd_version,
                      exec_seg_limit=exec_seg_limit, exec_seg_flags=exec_seg_flags)
    return result


def build_signed(description, package, src, ident, executable, resources, flags=()):
    """两个用户态程序共用交叉工具链、签名校验和发布清单格式。"""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--work", type=Path, default=ROOT / ".cache/pad-metal-linux")
    parser.add_argument("--output", type=Path, default=ROOT / "out/power-caihong" / package)
    args = parser.parse_args()
    work, out = args.work.resolve(), args.output.resolve()
    binary = out / executable
    binary.parent.mkdir(parents=True, exist_ok=True)
    llvm = work / "llvm-apt/sysroot/usr"
    sdk = work / "sdk-extract/Library/Developer/CommandLineTools/SDKs/MacOSX27.2.sdk"
    tools = work / "bin"
    llvm_bin = llvm / "lib/llvm-24/bin"
    env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", PAD_METAL_SDK=str(sdk),
               PAD_METAL_BIN=str(tools), PAD_METAL_LLVM=str(llvm_bin),
               LD_LIBRARY_PATH=f"{llvm}/lib/x86_64-linux-gnu:{llvm}/lib/llvm-24/lib")
    subprocess.run([tools / "clang", "-target", "arm64e-apple-macos27.0", "-isysroot", sdk,
                    "-O2", "-Wall", "-Wextra", "-Werror", *flags, "-o", binary, src], env=env, check=True)
    subprocess.run([llvm_bin / "llvm-strip", "-x", binary], env=env, check=True)
    ent = src.with_name("entitlements.plist")
    subprocess.run([tools / "ldid-metal", f"-S{ent}",
                    "-Hsha256", f"-I{ident}", binary], env=env, check=True)
    ldid_bin = tools / "ldid-metal"
    real_signer = ldid_bin.is_file() and binary.is_file() and b"__LINKEDIT" in binary.read_bytes()[:4096]
    if real_signer:
        resign_macho_adhoc(binary, ident, entitlements_plist=ent if ent.is_file() else None)
    info = verify_macho_cdhash(binary.read_bytes(), ident, require_execseg=real_signer)
    files = {executable: info["sha256"]}
    for name in resources:
        dest = out / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src.with_name(dest.name), dest)
        files[name] = hashlib.sha256(dest.read_bytes()).hexdigest()
    report = dict(built=True, target="macos27", source=src.relative_to(ROOT).as_posix(), **info, files=files)
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{package} 构建完成，CDHash {info['cdhash']}")


def main():
    build_signed(__doc__, "boot-switch", SRC, IDENT, BINARY, (PLIST, BOOTD))


if __name__ == "__main__":
    main()
