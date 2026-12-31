# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 yzddMr6
# From GunyahVM's macOS input code (src/gunyahvm/macos_aea.py); the format and the key
# derivation follow blacktop/ipsw pkg/aea (MIT), reimplemented.
# 改编自 https://github.com/yzddmr6/onepluspad-2pro-macos 的 tools/apple_aea.py。
# 本地变更包括代理、标准流、内存上限、原子发布及独立命令行。
"""读取 AEA1 元数据，使用 Apple 发布的 FCS 密钥验证并解密官方 IPSW 成员。"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from pathlib import Path
import tempfile
import base64
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import os
import struct
import sys
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    serialization = None

PROFILE_SYMMETRIC = 1
CHECKSUM_BYTES = {0: 0, 1: 8, 2: 32}



class Invalid(ValueError):
    pass


def official(url):
    """密钥请求及重定向仅接受 Apple 的 HTTPS 域名。"""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or parsed.port not in (None, 443)
            or not (host in ("apple.com", "cdn-apple.com") or host.endswith(".apple.com")
                    or host.endswith(".cdn-apple.com"))):
        raise Invalid(f"密钥地址并非 Apple HTTPS 地址: {url}")
    return url


class AppleRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        official(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _extract(salt, ikm):
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def _expand(prk, info, length):
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def _hkdf(ikm, salt, info, length):
    return _expand(_extract(salt or b"", ikm), info, length)


_KEM = b"KEM" + struct.pack(">H", 0x10)
_SUITE = b"HPKE" + struct.pack(">HHH", 0x10, 1, 2)


def _labeled_extract(suite, salt, label, ikm):
    return _extract(salt, b"HPKE-v1" + suite + label + ikm)


def _labeled_expand(suite, prk, label, info, length):
    return _expand(prk, struct.pack(">H", length) + b"HPKE-v1" + suite + label + info, length)


def hpke_open(private_key, enc, ciphertext):
    """RFC 9180 基本模式，首条消息使用空信息和附加数据。"""
    ephemeral = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), enc)
    shared_dh = private_key.exchange(ec.ECDH(), ephemeral)
    recipient = private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = _labeled_expand(_KEM, _labeled_extract(_KEM, b"", b"eae_prk", shared_dh),
                             b"shared_secret", enc + recipient, 32)
    context = (b"\0" + _labeled_extract(_SUITE, b"", b"psk_id_hash", b"")
               + _labeled_extract(_SUITE, b"", b"info_hash", b""))
    secret = _labeled_extract(_SUITE, shared, b"secret", b"")
    key = _labeled_expand(_SUITE, secret, b"key", context, 32)
    nonce = _labeled_expand(_SUITE, secret, b"base_nonce", context, 12)
    return AESGCM(key).decrypt(nonce, ciphertext, b"")


def _ctr(key, iv, data):
    return Cipher(algorithms.AES(key[:32]), modes.CTR(iv)).decryptor().update(data)


def _mac(key, data, salt=b""):
    mac = hmac.new(key, salt, hashlib.sha256)
    mac.update(data)
    mac.update(struct.pack("<Q", len(salt)))
    return mac.digest()


class _Lzfse:
    COMPRESSION_LZFSE = 0x801

    def __init__(self):
        self.local = threading.local()
        name = ctypes.util.find_library("lzfse") or {"darwin": "liblzfse.dylib", "win32": "lzfse.dll"}.get(sys.platform, "liblzfse.so.1")
        try:
            lib = ctypes.CDLL(name)
            self._decode_lzfse = lib.lzfse_decode_buffer
            self._decode_lzfse.restype = ctypes.c_size_t
            self._decode_lzfse.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p,
                                           ctypes.c_size_t, ctypes.c_void_p]
            self.scratch_size = lib.lzfse_decode_scratch_size
            self.scratch_size.restype = ctypes.c_size_t
            self._apple_compression = None
        except OSError as exc:
            if sys.platform != "darwin":
                raise Invalid("请安装 liblzfse（Windows 需要 lzfse.dll）") from exc
            try:
                lib = ctypes.CDLL("/usr/lib/libcompression.dylib")
            except OSError as mac_exc:
                raise Invalid("缺少 liblzfse 或系统解压库") from mac_exc
            self._apple_compression = lib.compression_decode_buffer
            self._apple_compression.restype = ctypes.c_size_t
            self._apple_compression.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p,
                                                ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
            self._decode_lzfse = None
            self.scratch_size = None

    def __call__(self, data, size):
        local = self.local
        if getattr(local, "out", None) is None or len(local.out) < size + 1:
            local.out = ctypes.create_string_buffer(size + 1)
            local.scratch = ctypes.create_string_buffer(self.scratch_size()) if self.scratch_size else None
        if self._apple_compression is not None:
            n = self._apple_compression(local.out, size + 1, data, len(data), None, self.COMPRESSION_LZFSE)
        else:
            n = self._decode_lzfse(local.out, size + 1, data, len(data), local.scratch)
        if n != size:
            raise Invalid(f"LZFSE 解压后有 {n} 字节，预期 {size}")
        return ctypes.string_at(local.out, size)


def metadata(stream):
    magic, profile, size = struct.unpack("<4sII", stream.read(12))
    if magic != b"AEA1":
        raise Invalid("未找到 AEA1 文件头")
    if size > 1 << 20:
        raise Invalid("AEA 元数据过大")
    auth = stream.read(size)
    if len(auth) != size:
        raise Invalid("AEA 元数据不完整")
    values, at = {}, 0
    while at < len(auth):
        (length,) = struct.unpack_from("<I", auth, at)
        if length < 5 or at + length > len(auth):
            raise Invalid("AEA 元数据条目无效")
        key, sep, value = auth[at + 4:at + length].partition(b"\0")
        if not sep:
            raise Invalid("AEA 元数据条目无效")
        values[key.decode()] = value
        at += length
    return profile, auth, values


def fcs_key_pem(values, opener=None):
    """从元数据指定的 Apple 地址读取 FCS 密钥。"""
    url = official(values["com.apple.wkms.fcs-key-url"].decode())
    opener = opener or urllib.request.build_opener(AppleRedirect()).open
    with opener(urllib.request.Request(url, headers={"Accept-Encoding": "identity"}),
                timeout=60) as reply:
        official(reply.geturl())
        return reply.read(1 << 16)


def archive_key(values, pem):
    """按标准协议用已发布的 FCS 密钥解封归档密钥。"""
    key = serialization.load_pem_private_key(pem, None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise Invalid("FCS 密钥类型不匹配")
    response = json.loads(values["com.apple.wkms.fcs-response"])
    return hpke_open(key, base64.b64decode(response["enc-request"]),
                     base64.b64decode(response["wrapped-key"]))


def decrypt(stream, out, key, profile, auth, total_in):
    if profile & 0xFFFFFF != PROFILE_SYMMETRIC:
        raise Invalid("不支持该 AEA 配置")
    digest = hashlib.sha256()
    salt = stream.read(32)
    main = _hkdf(key, salt, b"AEA_AMK" + struct.pack("<I", profile), 32)
    root_mac, root_data, cluster_mac = stream.read(32), stream.read(48), stream.read(32)
    rk = _hkdf(main, b"", b"AEA_RHEK", 80)
    mac = hmac.new(rk[:32], cluster_mac, hashlib.sha256)
    mac.update(auth)
    mac.update(root_data)
    mac.update(struct.pack("<Q", 32 + len(auth)))
    if not hmac.compare_digest(mac.digest(), root_mac):
        raise Invalid("AEA 根头认证失败")
    root = _ctr(rk[32:64], rk[64:80], root_data)
    size, encrypted, segment, per_cluster, compression, checksum = struct.unpack_from("<QQIIBB", root)
    if encrypted != total_in:
        raise Invalid("AEA 归档不完整")
    if checksum not in CHECKSUM_BYTES or compression not in b"-e" or not 0 < segment <= 8 << 20 \
            or not 0 < per_cluster <= 1 << 14:
        raise Invalid("不支持该 AEA 布局")
    entry = 8 + CHECKSUM_BYTES[checksum]
    lzfse = _Lzfse() if compression == ord("e") else None
    workers = min(4, max(1, (4 << 20) // segment))

    def segment_job(prk, index, data, plain_size, expected_mac, expected_sum):
        k = _expand(prk, b"AEA_SK" + struct.pack("<I", index), 80)
        if not hmac.compare_digest(_mac(k[:32], data), expected_mac):
            raise Invalid(f"AEA 段 {index} 认证失败")
        plain = _ctr(k[32:64], k[64:80], data)
        if len(data) != plain_size:
            if compression != ord("e"):
                raise Invalid("AEA 压缩类型不匹配")
            plain = lzfse(plain, plain_size)
        if checksum == 2 and hashlib.sha256(plain).digest() != expected_sum:
            raise Invalid(f"AEA 段 {index} 校验失败")
        return plain
    done = 0
    with ThreadPoolExecutor(workers) as pool:
        cluster = 0
        while done < size:
            ck = _hkdf(main, b"", b"AEA_CK" + struct.pack("<I", cluster), 32)
            material = _hkdf(ck, b"", b"AEA_CHEK", 80)
            headers = stream.read(entry * per_cluster)
            macs = stream.read(32 + 32 * per_cluster)
            if len(macs) != 32 + 32 * per_cluster:
                raise Invalid("AEA 簇被截断")
            if not hmac.compare_digest(_mac(material[:32], headers, macs), cluster_mac):
                raise Invalid(f"AEA 簇 {cluster} 认证失败")
            cluster_mac = macs[:32]
            headers = _ctr(material[32:64], material[64:80], headers)
            prk = _extract(b"", ck)
            jobs, queued = [], done
            for index in range(per_cluster):
                plain_size, packed = struct.unpack_from("<II", headers, index * entry)
                expected = min(segment, size - queued)
                if plain_size != expected:
                    raise Invalid("AEA 分段长度不匹配")
                if expected == 0:
                    if packed:
                        raise Invalid("未使用的 AEA 段非空")
                    continue
                if not 0 < packed <= segment:
                    raise Invalid("AEA 分段长度无效")
                data = stream.read(packed)
                if len(data) != packed:
                    raise Invalid("AEA 分段被截断")
                checksum_bytes = headers[index * entry + 8:(index + 1) * entry]
                future = pool.submit(segment_job, prk, index, data, plain_size,
                                     macs[32 + 32 * index:64 + 32 * index], checksum_bytes)
                jobs.append((future, plain_size))
                queued += plain_size
                # 限制在途分段的总大小。
                if len(jobs) >= workers:
                    done = _drain(jobs[:1], out, done, digest)
                    jobs = jobs[1:]
            done = _drain(jobs, out, done, digest)
            cluster += 1
        pad_key = _hkdf(main, b"", b"AEA_PAK", 80)
        pad_mac = hmac.new(pad_key[:32], digestmod=hashlib.sha256)
        while block := stream.read(65536):
            pad_mac.update(block)
        if not hmac.compare_digest(pad_mac.digest(), cluster_mac):
            raise Invalid("AEA 填充认证失败")
    out.flush()
    return digest.hexdigest()


def _drain(jobs, out, done, digest):
    for future, plain_size in jobs:
        plain = future.result()
        digest.update(plain)
        # 复用已有分区时也必须覆盖全零段。
        out.write(plain)
        done += plain_size
    return done


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "fetch-key", "verify-key", "decrypt"))
    parser.add_argument("source", help="归档路径，- 表示标准输入")
    parser.add_argument("-o", "--output", default="-", help="目标路径，- 表示标准输出")
    parser.add_argument("--input-size", type=int, help="从标准输入解密时的归档字节数")
    parser.add_argument("--proxy", help="HTTP(S) 代理地址，direct 表示强制直连")
    parser.add_argument("--key-file", type=Path, help="本地 FCS PEM")
    parser.add_argument("--expected-sha256", help="明文摘要")
    args = parser.parse_args()
    if args.proxy in ("direct", ""):
        proxies = {}
    elif args.proxy:
        proxies = {"http": args.proxy, "https": args.proxy}
    else:
        proxies = None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), AppleRedirect())
    stdin = args.source == "-"
    with nullcontext(sys.stdin.buffer) if stdin else open(args.source, "rb") as stream:
        profile, auth, values = metadata(stream)
        if args.action == "inspect":
            print(json.dumps(dict(profile=profile, fields=sorted(values),
                                  fcs_url=values.get("com.apple.wkms.fcs-key-url", b"").decode())))
            return
        if args.action in ("verify-key", "decrypt") and serialization is None:
            parser.error("验密或解密需要 cryptography，请先运行 python -m pip install cryptography")
        if args.action in ("verify-key", "decrypt") and (profile & 0xFFFFFF != PROFILE_SYMMETRIC):
            raise Invalid("不支持该 AEA 配置")
        size = args.input_size if stdin else os.fstat(stream.fileno()).st_size
        if args.action == "decrypt" and not size:
            parser.error("从标准输入解密时需要 --input-size")
        pem = args.key_file.read_bytes() if args.key_file else fcs_key_pem(values, opener.open)
        if args.action == "verify-key":
            archive_key(values, pem)

        def write(out):
            if args.action in ("fetch-key", "verify-key"):
                out.write(pem)
                return
            digest = decrypt(stream, out, archive_key(values, pem), profile, auth, size)
            if args.expected_sha256 and digest != args.expected_sha256.lower():
                raise Invalid("AEA 明文 SHA-256 不匹配")

        if args.output == "-":
            write(sys.stdout.buffer)
        else:
            dest = Path(args.output)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
                partial = Path(tmp.name)
            try:
                with partial.open("wb") as out:
                    write(out)
                    out.flush()
                    os.fsync(out.fileno())
                partial.replace(dest)
            finally:
                partial.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, struct.error) as exc:
        sys.exit(f"AEA 处理失败 {exc}")
