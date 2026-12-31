# SPDX-License-Identifier: BSD-2-Clause-Patent
"""预构建发布清单 Ed25519 伴生签名、验签与向后兼容回归测试。"""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from installer import macos_online_update, prebuilt
from scripts import pad_prebuilt
from tests.synthetic_fixtures import wifi_kernel


def _make_ed25519_pair():
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    pub_pem = priv.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    return priv_pem, pub_pem


class OtaManifestEd25519Tests(unittest.TestCase):
    def _make_stage_dirs(self, base: Path):
        stages = {}
        for kind in ("boot", "kernel", "userland"):
            d = base / kind
            d.mkdir(parents=True)
            if kind == "kernel":
                (d / "bin").mkdir(parents=True)
                (d / "bin/mach.native").write_bytes(wifi_kernel())
            else:
                (d / "placeholder.txt").write_text(f"{kind}\n", encoding="utf-8")
            stages[kind] = d
        return stages

    def test_pack_and_verify_signed_release(self):
        priv_pem, pub_pem = _make_ed25519_pair()
        _, other_pub_pem = _make_ed25519_pair()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages = self._make_stage_dirs(root / "stages")
            out = root / "release"
            manifest = prebuilt.pack_release(
                stages,
                out,
                version="0.6.72",
                signing_key_pem=priv_pem,
                key_id="release-2026",
            )
            sig_file = out / prebuilt.SIGNATURE_NAME
            self.assertTrue(sig_file.is_file())
            envelope = json.loads(sig_file.read_text(encoding="utf-8"))
            self.assertEqual(envelope["algorithm"], "ed25519")
            self.assertEqual(envelope["key_id"], "release-2026")

            # 正确公钥强制验签通过
            verified = prebuilt.verify_release_dir(
                out, audit=False, public_keys={"release-2026": pub_pem}, require_signature=True
            )
            self.assertEqual(verified, manifest)
            # online_update 模式兼容共存伴生签名文件
            verified = prebuilt.verify_update_dir(out, public_keys=[pub_pem], require_signature=True)
            self.assertEqual(verified, manifest)

            # 错公钥拒绝
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_release_dir(
                    out, audit=False, public_keys=[other_pub_pem], require_signature=True
                )
            # key_id 不匹配拒绝
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_release_dir(
                    out, audit=False, public_keys={"other-key": pub_pem}, require_signature=True
                )

            # 篡改签名任意字节拒绝
            orig_sig = sig_file.read_bytes()
            bad_env = dict(envelope)
            sig_b64 = bad_env["signature"]
            bad_env["signature"] = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
            sig_file.write_text(json.dumps(bad_env), encoding="utf-8")
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_release_dir(
                    out, audit=False, public_keys=[pub_pem], require_signature=True
                )
            sig_file.write_bytes(orig_sig)

            # 仅改变 JSON 序列化，同步更新两处摘要。旧签名必须在完整目录校验中失败。
            manifest_path = out / prebuilt.MANIFEST_NAME
            payload = manifest_path.read_bytes()
            self.assertEqual(prebuilt.verify_manifest_signature(payload, orig_sig, [pub_pem]), envelope)
            changed = payload + b"\n"
            manifest_path.write_bytes(changed)
            old_digest = hashlib.sha256(payload).hexdigest()
            new_digest = hashlib.sha256(changed).hexdigest()
            sums_path = out / prebuilt.SUMS_NAME
            sums = sums_path.read_text(encoding="ascii")
            self.assertIn(f"{old_digest}  {prebuilt.MANIFEST_NAME}\n", sums)
            sums_path.write_text(sums.replace(old_digest, new_digest), encoding="ascii", newline="\n")
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_manifest_signature(changed, orig_sig, [pub_pem])
            envelope["manifest_sha256"] = new_digest
            sig_file.write_text(json.dumps(envelope), encoding="utf-8")
            for verify, options in ((prebuilt.verify_release_dir, {"audit": False}), (prebuilt.verify_update_dir, {})):
                with self.subTest(verify=verify.__name__), self.assertRaises(prebuilt.ComplianceError):
                    verify(out, public_keys=[pub_pem], require_signature=True, **options)

            # 重新签署完全相同的字节后恢复通过，排除归档或清单结构错误导致的假绿。
            sig_file.write_bytes(prebuilt.sign_manifest_bytes(changed, priv_pem, key_id="release-2026"))
            self.assertEqual(prebuilt.verify_update_dir(out, public_keys=[pub_pem], require_signature=True), manifest)

    def test_unsigned_legacy_release_backward_compatibility(self):
        _, pub_pem = _make_ed25519_pair()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages = self._make_stage_dirs(root / "stages")
            out = root / "release"
            prebuilt.pack_release(stages, out, version="0.6.72")
            self.assertFalse((out / prebuilt.SIGNATURE_NAME).exists())

            # 非强制模式下向后兼容旧版无签名目录
            prebuilt.verify_release_dir(out, audit=False, public_keys=[pub_pem], require_signature=False)
            # 强制模式下拦截无签名目录
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_release_dir(out, audit=False, public_keys=[pub_pem], require_signature=True)

    def test_cli_signing_and_verification_flags(self):
        priv_pem, pub_pem = _make_ed25519_pair()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages = self._make_stage_dirs(root / "stages")
            out = root / "release"
            priv_path = root / "ed25519.key"
            pub_path = root / "ed25519.pub"
            priv_path.write_bytes(priv_pem)
            pub_path.write_bytes(pub_pem)

            # 仅打包具备完整审计输入的合成内核，直接走 CLI 默认的正式审计与验签路径。
            with patch("builtins.print"), patch("sys.stderr"):
                pad_prebuilt.main([
                    "pack",
                    "--kernel", str(stages["kernel"]),
                    "--output-dir", str(out),
                    "--version", "0.6.72",
                    "--signing-key", str(priv_path),
                    "--key-id", "ci-key",
                ])
                signature = out / prebuilt.SIGNATURE_NAME
                self.assertEqual(json.loads(signature.read_bytes())["key_id"], "ci-key")
                args = ["verify", str(out), "--public-key", str(pub_path)]
                pad_prebuilt.main([*args, "--require-signature"])
                _, other_pub = _make_ed25519_pair()
                pub_path.write_bytes(other_pub)
                with self.assertRaises(SystemExit) as wrong_key:
                    pad_prebuilt.main([*args, "--require-signature"])
                self.assertEqual(wrong_key.exception.code, 2)
                pub_path.write_bytes(pub_pem)
                signature.unlink()
                with self.assertRaises(SystemExit) as unsigned:
                    pad_prebuilt.main([*args, "--require-signature"])
                self.assertEqual(unsigned.exception.code, 2)
                pad_prebuilt.main(args)

    def _make_dummy_esp(self, base: Path) -> Path:
        esp = base / "esp"
        payloads = esp / "EFI/UniXNU/Payloads"
        payloads.mkdir(parents=True)
        for name in ("kernel.macho", "kernel.macho.adt", "kernel.macho.gpuaddon",
                     "kernel.macho.trustcache", "kernel.macho.vroot"):
            (payloads / name).write_bytes(b"ok")
        return esp

    def test_online_update_end_to_end_signature_verification(self):
        priv_pem, pub_pem = _make_ed25519_pair()
        _, other_pub_pem = _make_ed25519_pair()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages = self._make_stage_dirs(root / "stages")
            signed_out = root / "signed"
            unsigned_out = root / "unsigned"
            esp = self._make_dummy_esp(root)
            cache = root / "cache"
            pub_path = root / "ed25519.pub"
            other_pub_path = root / "other.pub"
            pub_path.write_bytes(pub_pem)
            other_pub_path.write_bytes(other_pub_pem)

            prebuilt.pack_release(
                stages, signed_out, version="0.6.72", signing_key_pem=priv_pem, key_id="ota-k1"
            )
            prebuilt.pack_release(stages, unsigned_out, version="0.6.72")

            # 1. perform_online_update: 合法签名通过
            res = macos_online_update.perform_online_update(
                release_dir=signed_out,
                esp_dir=esp,
                cache_dir=cache,
                dry_run=True,
                public_keys=[pub_pem],
                require_signature=True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])

            # 2. perform_online_update: 错公钥拒绝
            with self.assertRaises(prebuilt.ComplianceError):
                macos_online_update.perform_online_update(
                    release_dir=signed_out,
                    esp_dir=esp,
                    cache_dir=cache,
                    dry_run=True,
                    public_keys=[other_pub_pem],
                    require_signature=True,
                )

            # 3. perform_online_update: 强制验签拒绝无签名发布
            with self.assertRaises(prebuilt.ComplianceError):
                macos_online_update.perform_online_update(
                    release_dir=unsigned_out,
                    esp_dir=esp,
                    cache_dir=cache,
                    dry_run=True,
                    public_keys=[pub_pem],
                    require_signature=True,
                )

            # 4. CLI main: 正确公钥返回 0，错公钥返回非 0
            with patch("builtins.print"), patch("sys.stderr"):
                rc_ok = macos_online_update.main([
                    "--release-dir", str(signed_out),
                    "--esp-dir", str(esp),
                    "--cache-dir", str(cache),
                    "--public-key", str(pub_path),
                    "--require-signature",
                    "--dry-run",
                ])
                rc_bad = macos_online_update.main([
                    "--release-dir", str(signed_out),
                    "--esp-dir", str(esp),
                    "--cache-dir", str(cache),
                    "--public-key", str(other_pub_path),
                    "--require-signature",
                    "--dry-run",
                ])
            self.assertEqual(rc_ok, 0)
            self.assertNotEqual(rc_bad, 0)

    def test_verify_manifest_pure_python_fallback_and_rfc8032_vectors(self):
        import base64
        import builtins

        # 1. RFC 8032 Section 7.1 官方测试向量 #1（空消息）与 #2（单字节 0x72）
        vec1_pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        vec1_sig = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        self.assertTrue(prebuilt._ed25519_verify_pure(vec1_pub, vec1_sig, b""))
        bad_vec1_sig = bytes([vec1_sig[0] ^ 0x01]) + vec1_sig[1:]
        self.assertFalse(prebuilt._ed25519_verify_pure(vec1_pub, bad_vec1_sig, b""))
        self.assertFalse(prebuilt._ed25519_verify_pure(vec1_pub, vec1_sig, b"\x00"))

        vec2_pub = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
        vec2_sig = bytes.fromhex(
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
        )
        self.assertTrue(prebuilt._ed25519_verify_pure(vec2_pub, vec2_sig, b"\x72"))
        self.assertFalse(prebuilt._ed25519_verify_pure(vec2_pub, vec2_sig, b"\x73"))

        # 非 Ed25519 SPKI 前缀必须拒绝
        fake_der = b"\x30\x2a" + b"\x00" * 42
        fake_pem = (
            b"-----BEGIN PUBLIC KEY-----\n"
            + base64.b64encode(fake_der)
            + b"\n-----END PUBLIC KEY-----\n"
        )
        self.assertIsNone(prebuilt._ed25519_extract_raw_public_key(fake_pem))

        # 2. 屏蔽 cryptography（模拟平板精简 Python 环境且不依赖 openssl/LibreSSL）端到端交叉验签
        priv_pem, pub_pem = _make_ed25519_pair()
        _, other_pub_pem = _make_ed25519_pair()
        manifest_bytes = json.dumps({"format": prebuilt.MANIFEST_FORMAT, "version": "0.6.72"}).encode("utf-8")
        sig_bytes = prebuilt.sign_manifest_bytes(manifest_bytes, priv_pem, key_id="fb-key")
        real_import = builtins.__import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "cryptography" or name.startswith("cryptography."):
                raise ImportError("mocked missing cryptography")
            return real_import(name, globals, locals, fromlist, level)

        with patch.object(builtins, "__import__", side_effect=fake_import):
            env = prebuilt.verify_manifest_signature(manifest_bytes, sig_bytes, {"fb-key": pub_pem})
            self.assertEqual(env["key_id"], "fb-key")
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_manifest_signature(manifest_bytes, sig_bytes, [other_pub_pem])
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_manifest_signature(manifest_bytes, sig_bytes, [fake_pem])
            tampered = manifest_bytes.replace(b"0.6.72", b"0.6.73")
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_manifest_signature(tampered, sig_bytes, [pub_pem])

    def test_ed25519_edge_cases_and_private_repo_missing_sig_fallback(self):
        import base64

        priv_pem, pub_pem = _make_ed25519_pair()
        manifest_bytes = json.dumps({"format": prebuilt.MANIFEST_FORMAT, "version": "0.6.73"}).encode("utf-8")
        sig_bytes = prebuilt.sign_manifest_bytes(manifest_bytes, priv_pem, key_id="edge-k1")

        # 1. schema_version=True (bool 是 int 子类) 必须拒绝
        bad_env = json.loads(sig_bytes.decode("utf-8"))
        bad_env["schema_version"] = True
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.verify_manifest_signature(manifest_bytes, json.dumps(bad_env).encode("utf-8"), [pub_pem])

        # 2. PEM 前置注释行允许，多 PEM 块必须拒绝
        commented_pem = b"# OPD2404 release pubkey\n" + pub_pem
        self.assertIsNotNone(prebuilt._ed25519_extract_raw_public_key(commented_pem))
        self.assertIsNone(prebuilt._ed25519_extract_raw_public_key(pub_pem + b"\n" + pub_pem))

        # 3. 低阶公钥/签名点（全零 32 字节编码为阶 1 单位元）必须拒绝
        low_order_pub = b"\x01" + b"\x00" * 31
        zero_sig = b"\x01" + b"\x00" * 63
        self.assertFalse(prebuilt._ed25519_verify_pure(low_order_pub, zero_sig, b"msg"))

        # 4. 私有仓 API 模式缺失伴生 .sig 文件时优雅降级并清理陈旧缓存
        import io
        import os
        import urllib.error

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "rel"
            dest.mkdir()
            stale_sig = dest / prebuilt.SIGNATURE_NAME
            stale_sig.write_text("stale", encoding="utf-8")
            boot_name = prebuilt.ARCHIVE_NAMES["boot"]
            boot_sha = hashlib.sha256(b"boot").hexdigest()
            manifest_obj = {
                "format": prebuilt.MANIFEST_FORMAT,
                "version": "0.6.73",
                "archives": {
                    "boot": {"filename": boot_name, "sha256": boot_sha, "size": 4},
                },
            }
            manifest_raw = json.dumps(manifest_obj).encode("utf-8")
            manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
            sums_raw = f"{boot_sha}  {boot_name}\n{manifest_sha}  {prebuilt.MANIFEST_NAME}\n".encode("utf-8")
            meta_raw = json.dumps({
                "assets": [
                    {"name": prebuilt.SUMS_NAME, "url": "https://api.github.com/repos/o/r/releases/assets/1"},
                    {"name": prebuilt.MANIFEST_NAME, "url": "https://api.github.com/repos/o/r/releases/assets/2"},
                ]
            }).encode("utf-8")

            class _Resp:
                def __init__(self, body: bytes):
                    self._bio = io.BytesIO(body)
                    self.status = 200
                    self.headers = {"Content-Length": str(len(body))}

                def read(self, n=-1):
                    return self._bio.read(n)

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            class _FakeOpener:
                def open(self, req, timeout=60):
                    url = req.full_url if hasattr(req, "full_url") else str(req)
                    if "api.github.com/repos/o/r/releases/tags/" in url:
                        return _Resp(meta_raw)
                    if url.endswith("/assets/1"):
                        return _Resp(sums_raw)
                    if url.endswith("/assets/2"):
                        return _Resp(manifest_raw)
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))

            with (
                patch("installer.apple_inputs.build_url_opener", return_value=_FakeOpener()),
                patch("urllib.request.build_opener", return_value=_FakeOpener()),
                patch.dict(os.environ, {"GITHUB_TOKEN": "tok-test"}, clear=False),
            ):
                got = prebuilt.download_release(
                    dest,
                    version="0.6.73",
                    release_base="https://github.com/o/r/releases/download",
                    assets=[],
                    public_keys=[pub_pem],
                    require_signature=False,
                    max_retries=0,
                )
            self.assertEqual(got["version"], "0.6.73")
            self.assertFalse(stale_sig.exists())


if __name__ == "__main__":
    unittest.main()
