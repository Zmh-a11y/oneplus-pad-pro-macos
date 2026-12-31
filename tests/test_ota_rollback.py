# SPDX-License-Identifier: BSD-2-Clause-Patent
"""macOS 在线更新器一键双向安全回滚（--rollback）单元测试。"""

from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from installer import assemble, macos_online_update as ota
from tests.synthetic_fixtures import BOOT_TOML, make_valid_adt_template


def _make_adt_with_version(version: str | None, ecid: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08") -> bytes:
    raw, _ = make_valid_adt_template()
    adt = bytearray(raw)
    assemble._set_adt_property(adt, ("chosen",), "unique-chip-id", ecid)
    if version is not None:
        assemble._set_adt_property(adt, ("chosen",), "opd2404-project-version", version.encode("utf-8") + b"\x00")
    return bytes(adt)


def _populate_slot(slot_dir: Path, tag: bytes, version: str | None,
                   *, ecid: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08",
                   config: bytes = BOOT_TOML) -> dict[str, bytes]:
    payloads = slot_dir / "Payloads"
    payloads.mkdir(parents=True, exist_ok=True)
    (slot_dir / "unixnu.toml").write_bytes(config)
    files = {
        "kernel.macho": b"KRN-" + tag,
        "kernel.macho.adt": _make_adt_with_version(version, ecid=ecid),
        "kernel.macho.gpuaddon": b"ADD-" + tag,
        "kernel.macho.trustcache": b"TRC-" + tag,
        "kernel.macho.vroot": b"VRT-" + tag,
    }
    for name, data in files.items():
        (payloads / name).write_bytes(data)
    return files


class OtaRollbackTests(unittest.TestCase):
    def _make_esp(self, base: Path):
        esp = base / "esp"
        cur = esp / "EFI/UniXNU"
        prev = esp / "EFI/PREV/UniXNU"
        cur_files = _populate_slot(cur, b"0672", "0.6.72")
        prev_files = _populate_slot(prev, b"0665", "0.6.65")
        return esp, cur, prev, cur_files, prev_files

    def test_dry_run_and_bidirectional_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp, cur, prev, cur_files, prev_files = self._make_esp(root)
            cache = root / "cache"

            with patch.object(ota, "_verify_root_policy"):
                preview = ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=cache, dry_run=True)
                self.assertTrue(preview["ok"])
                self.assertTrue(preview["dry_run"])
                self.assertFalse(preview["rolled_back"])
                self.assertEqual(preview["current_version"], "0.6.72")
                self.assertEqual(preview["target_version"], "0.6.65")
                # dry-run 不得修改磁盘
                self.assertEqual((cur / "Payloads/kernel.macho").read_bytes(), cur_files["kernel.macho"])
                self.assertEqual((prev / "Payloads/kernel.macho").read_bytes(), prev_files["kernel.macho"])

                # 正式回滚：0.6.72 <-> 0.6.65
                with patch("builtins.print"):
                    rc = ota.main(["--rollback", "--yes", "--esp-dir", str(esp), "--cache-dir", str(cache)])
                self.assertEqual(rc, 0)
                for name in ota._BOOT_FIVE_PAYLOADS:
                    self.assertEqual((cur / "Payloads" / name).read_bytes(), prev_files[name])
                    self.assertEqual((prev / "Payloads" / name).read_bytes(), cur_files[name])

                # 再次回滚无损切回 0.6.72
                res2 = ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=cache)
                self.assertTrue(res2["rolled_back"])
                self.assertEqual(res2["target_version"], "0.6.72")
                self.assertEqual(res2["previous_version"], "0.6.65")
                for name in ota._BOOT_FIVE_PAYLOADS:
                    self.assertEqual((cur / "Payloads" / name).read_bytes(), cur_files[name])
                    self.assertEqual((prev / "Payloads" / name).read_bytes(), prev_files[name])

    def test_rejects_invalid_prev_states_without_touching_current(self):
        # 1. PREV 缺失
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp = root / "esp"
            cur = esp / "EFI/UniXNU"
            cur_files = _populate_slot(cur, b"0672", "0.6.72")
            with self.assertRaises(ValueError):
                ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
            self.assertEqual((cur / "Payloads/kernel.macho").read_bytes(), cur_files["kernel.macho"])

        # 2. PREV 缺少单个载荷
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp, cur, prev, cur_files, _ = self._make_esp(root)
            (prev / "Payloads/kernel.macho.gpuaddon").unlink()
            with patch.object(ota, "_verify_root_policy"):
                with self.assertRaises(ValueError):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
            self.assertEqual((cur / "Payloads/kernel.macho").read_bytes(), cur_files["kernel.macho"])

        # 3. symlink 攻击拦截（兼容无管理员符号链接权限的 Windows 环境）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp, cur, prev, cur_files, _ = self._make_esp(root)
            evil = prev / "evil-link"
            try:
                evil.symlink_to(cur)
                use_mock_symlink = False
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                evil.write_bytes(b"placeholder")
                use_mock_symlink = True
            with patch.object(ota, "_verify_root_policy"):
                if use_mock_symlink:
                    orig_is_symlink = Path.is_symlink

                    def _fake_is_symlink(p):
                        return p == evil or orig_is_symlink(p)

                    with patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_is_symlink):
                        with self.assertRaises(ValueError):
                            ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
                else:
                    with self.assertRaises(ValueError):
                        ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
            self.assertEqual((cur / "Payloads/kernel.macho").read_bytes(), cur_files["kernel.macho"])

        # 4. unixnu.toml 非法（含 CRLF）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp, cur, prev, cur_files, _ = self._make_esp(root)
            (prev / "unixnu.toml").write_bytes(BOOT_TOML.replace(b"\n", b"\r\n"))
            with patch.object(ota, "_verify_root_policy"):
                with self.assertRaises(Exception):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
            self.assertEqual((cur / "Payloads/kernel.macho").read_bytes(), cur_files["kernel.macho"])

        # 5. ADT 缺少有效 unique-chip-id
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp, cur, prev, cur_files, _ = self._make_esp(root)
            (prev / "Payloads/kernel.macho.adt").write_bytes(_make_adt_with_version("0.6.65", ecid=b"\x00" * 8))
            with patch.object(ota, "_verify_root_policy"):
                with self.assertRaises(ValueError):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
            self.assertEqual((cur / "Payloads/kernel.macho").read_bytes(), cur_files["kernel.macho"])

        # 6. 提交后回读校验失败必须自动反向恢复原槽
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp, cur, prev, cur_files, prev_files = self._make_esp(root)
            with (
                patch.object(ota, "_verify_root_policy"),
                patch.object(ota, "_verify_committed_boot", side_effect=ValueError("simulated readback mismatch")),
            ):
                with self.assertRaisesRegex(ValueError, "simulated readback mismatch"):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
            for name in ota._BOOT_FIVE_PAYLOADS:
                self.assertEqual((cur / "Payloads" / name).read_bytes(), cur_files[name])
                self.assertEqual((prev / "Payloads" / name).read_bytes(), prev_files[name])

    def test_legacy_prev_config_and_xnu_path_validation_and_signal_guard(self):
        # 1. 历史 EFI/PREV 缺少新版本 boot-args（如旧版无 aks-keybag=1）时回退预检必须放行
        legacy_cfg = BOOT_TOML.replace(b"aks-keybag=1", b"")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp = root / "esp"
            cur = esp / "EFI/UniXNU"
            prev = esp / "EFI/PREV/UniXNU"
            _populate_slot(cur, b"0673", "0.6.73")
            _populate_slot(prev, b"0654", "0.6.54", config=legacy_cfg)
            with patch.object(ota, "_verify_root_policy"):
                preview = ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache", dry_run=True)
                self.assertTrue(preview["ok"])
                self.assertEqual(preview["target_version"], "0.6.54")

        # 2. unixnu.toml 声明路径与实际载荷目录不匹配时拒绝回退
        bad_path_cfg = BOOT_TOML + b'path = "kernel.macho"\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp = root / "esp"
            cur = esp / "EFI/UniXNU"
            prev = esp / "EFI/PREV/UniXNU"
            _populate_slot(cur, b"0673", "0.6.73")
            _populate_slot(prev, b"0665", "0.6.65", config=bad_path_cfg)
            with patch.object(ota, "_verify_root_policy"):
                with self.assertRaises(ValueError):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")

        # 3. 验证 --rollback 与 --migrate-esp-identity 入口之前均已安装临界区信号保护
        src = (Path(__file__).resolve().parents[1] / "installer/macos_online_update.py").read_text(encoding="utf-8")
        self.assertIn("signal.signal(signal.SIGTERM, _handle_sigterm)", src)
        self.assertLess(
            src.index("signal.signal(signal.SIGTERM, _handle_sigterm)"),
            src.index("if args.rollback:"),
        )

    def test_rollback_from_flat_current_to_payloads_prev(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp = root / "esp"
            cur = esp / "EFI/UniXNU"
            prev = esp / "EFI/PREV/UniXNU"
            cur.mkdir(parents=True)
            (cur / "unixnu.toml").write_bytes(BOOT_TOML)
            cur_files = {
                "kernel.macho": b"KRN-FLAT",
                "kernel.macho.adt": _make_adt_with_version("0.6.60"),
                "kernel.macho.gpuaddon": b"ADD-FLAT",
                "kernel.macho.trustcache": b"TRC-FLAT",
                "kernel.macho.vroot": b"VRT-FLAT",
            }
            for name, data in cur_files.items():
                (cur / name).write_bytes(data)
            prev_files = _populate_slot(prev, b"0672", "0.6.72")
            with patch.object(ota, "_verify_root_policy"):
                res = ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
                self.assertTrue(res["rolled_back"])
                self.assertEqual(res["target_version"], "0.6.72")
                self.assertEqual(res["previous_version"], "0.6.60")
                for name in ota._BOOT_FIVE_PAYLOADS:
                    self.assertEqual((cur / "Payloads" / name).read_bytes(), prev_files[name])
                    self.assertEqual((prev / name).read_bytes(), cur_files[name])
                    # UEFI 固件固定读取 EFI/PREV/UniXNU/Payloads，必须同步保留完整兼容副本
                    self.assertEqual((prev / "Payloads" / name).read_bytes(), cur_files[name])
                # 再次回滚切回平铺布局
                res_back = ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "cache")
                self.assertTrue(res_back["rolled_back"])
                self.assertEqual(res_back["target_version"], "0.6.60")
                for name in ota._BOOT_FIVE_PAYLOADS:
                    self.assertEqual((cur / name).read_bytes(), cur_files[name])
                    self.assertEqual((prev / "Payloads" / name).read_bytes(), prev_files[name])

            # 验证从平铺布局回滚校验失败时，会自动清理临时补入的 Payloads 兼容目录
            esp2 = root / "esp_fail"
            cur2 = esp2 / "EFI/UniXNU"
            prev2 = esp2 / "EFI/PREV/UniXNU"
            cur2.mkdir(parents=True)
            (cur2 / "unixnu.toml").write_bytes(BOOT_TOML)
            for name, data in cur_files.items():
                (cur2 / name).write_bytes(data)
            _populate_slot(prev2, b"0672", "0.6.72")
            with (
                patch.object(ota, "_verify_root_policy"),
                patch.object(ota, "_verify_committed_boot", side_effect=ValueError("flat rb fail")),
            ):
                with self.assertRaisesRegex(ValueError, "flat rb fail"):
                    ota.rollback_to_previous_boot(esp_dir=esp2, cache_dir=root / "cache")
            self.assertFalse((cur2 / "Payloads").exists())
            for name in ota._BOOT_FIVE_PAYLOADS:
                self.assertEqual((cur2 / name).read_bytes(), cur_files[name])

    def test_lf_and_adt_version_helper(self):
        self.assertIsNone(ota._read_adt_project_version(b"corrupt"))
        self.assertEqual(ota._read_adt_project_version(_make_adt_with_version("0.6.72")), "0.6.72")
        self.assertIsNone(ota._read_adt_project_version(_make_adt_with_version(None)))
        self.assertNotIn(b"\r\n", (Path(__file__)).read_bytes())


if __name__ == "__main__":
    unittest.main()
