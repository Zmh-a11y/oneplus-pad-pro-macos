# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.74 二次盲审根源修复专项真实回归测试（C11/C++17 宿主实编 + Python 真实路径）。"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from installer import (
    assemble,
    boot_slot,
    executor,
    layout,
    macos_online_update as ota,
    prebuilt,
    state,
    tablet_server,
    tablet_setup,
)
from scripts import pad_install
from tests.synthetic_fixtures import BOOT_TOML, make_valid_adt_template, wifi_kernel

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(n) for n in ("gcc", "clang", "cc") if shutil.which(n)), None)
CXX = next((shutil.which(n) for n in ("g++", "clang++", "c++") if shutil.which(n)), None)


def _make_ed25519_pair():
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    pub_pem = priv.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    return priv_pem, pub_pem


def _make_adt_with_version(version: str, ecid: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08") -> bytes:
    raw, _ = make_valid_adt_template()
    adt = bytearray(raw)
    assemble._set_adt_property(adt, ("chosen",), "unique-chip-id", ecid)
    assemble._set_adt_property(adt, ("chosen",), "opd2404-project-version", version.encode("utf-8") + b"\x00")
    return bytes(adt)


def _populate_boot_slot(slot_dir: Path, tag: bytes, version: str, *, flat: bool = False) -> dict[str, bytes]:
    target = slot_dir if flat else (slot_dir / "Payloads")
    target.mkdir(parents=True, exist_ok=True)
    cfg = BOOT_TOML
    if flat:
        cfg = cfg + b'path = "kernel.macho"\n'
    (slot_dir / "unixnu.toml").write_bytes(cfg)
    files = {
        "kernel.macho": b"KRN-" + tag,
        "kernel.macho.adt": _make_adt_with_version(version),
        "kernel.macho.gpuaddon": b"ADD-" + tag,
        "kernel.macho.trustcache": b"TRC-" + tag,
        "kernel.macho.vroot": b"VRT-" + tag,
    }
    for name, data in files.items():
        (target / name).write_bytes(data)
    return files


class _FakeDisk:
    def __init__(self, gpt_bytes: list[bytes]):
        self._gpt = list(gpt_bytes)

    def read_gpt(self) -> list[bytes]:
        return list(self._gpt)


class V0674NativeHostRegressionTests(unittest.TestCase):
    """直接编译并运行仓库真实 C11/C++17 源码回归测试（零逻辑复制）。"""

    @unittest.skipUnless(CC and os.name == "posix", "需要 POSIX 环境与 C11 编译器")
    def test_c11_pad_github_update_security_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pad_github_update_security_test"
            subprocess.run(
                [
                    CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-Wno-unused-result",
                    f"-I{ROOT}", str(ROOT / "tests/pad_github_update_security_test.c"),
                    "-o", str(exe),
                ],
                check=True,
                timeout=30,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
            self.assertIn("PASS: pad_github_update_security_test", res.stdout)

    @unittest.skipUnless(CC and os.name == "posix", "需要 POSIX 环境与 C11 编译器")
    def test_c11_boot_switch_async_ota_rollback_state_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "boot_switch_ota_rollback_test"
            subprocess.run(
                [
                    CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-Wno-unused-result",
                    f"-I{ROOT / 'tests/boot_switch_stubs'}", f"-I{ROOT}",
                    str(ROOT / "tests/boot_switch_ota_rollback_test.c"),
                    "-lpthread", "-o", str(exe),
                ],
                check=True,
                timeout=30,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
            self.assertIn("PASS: boot_switch_ota_rollback_test", res.stdout)

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_cpp17_power_policy_eco_lpm_and_zero_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pad_power_policy_eco_lpm_test"
            subprocess.run(
                [
                    CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                    f"-I{ROOT}", str(ROOT / "tests/pad_power_policy_eco_lpm_test.cpp"),
                    "-o", str(exe),
                ],
                check=True,
                timeout=30,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
            self.assertIn("PASS: pad_power_policy_eco_lpm_test", res.stdout)

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_cpp17_bluetooth_proto_and_shim_regressions(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pad_bt_proto_regressions_test"
            subprocess.run(
                [
                    CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                    f"-I{ROOT}", f"-I{ROOT / 'package'}",
                    str(ROOT / "tests/pad_bt_proto_regressions_test.cpp"),
                    "-o", str(exe),
                ],
                check=True,
                timeout=30,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
            self.assertIn("PASS: pad_bt_proto_regressions_test", res.stdout)


class V0674PythonRegressionTests(unittest.TestCase):
    """直接导入真实 Python 模块验证 C-P0-2、C-P1-2、C-P1-4、C-P2-1 与 C-P3-1。"""

    def test_cp0_2_host_usb_with_wifi_ssid_keeps_unified_release_dir(self):
        from tests.test_installer_transactions import MemoryDevice

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            run_dir.mkdir()
            dev = MemoryDevice()
            dev.info["source_model"] = "OPD2404"
            dev.info["project_id"] = "23821"
            dev.info["android_api"] = 35
            dev.info["os_version"] = "15"
            dev.info["ota_snapshot_pending"] = False
            dev.info["metadata_erased"] = False
            dev.node = lambda name: root / f"node-{name}"

            # 1) 真实调用 TabletRuntime._begin(...) 模拟 host-usb + --wifi-ssid
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "LABELS", root / "no-labels"),
                patch.object(tablet_setup, "undo_directory", return_value=None),
                patch.object(tablet_setup, "work_lock", side_effect=lambda *a, **kw: tempfile.TemporaryDirectory()),
                patch.object(tablet_setup, "_run", return_value="1"),
                patch.object(tablet_setup.executor, "_preflight"),
                patch.object(tablet_setup.executor, "verify_install_boot"),
            ):
                rt = tablet_setup.TabletRuntime()
                rt.disk = dev
                try:
                    rt._begin(
                        {
                            "action": "install",
                            "confirmed": True,
                            "serial": "synthetic-usb",
                            "version": "0.6.74",
                            "wifi_ssid": "HomeWiFi-5G",
                            "wifi_psk": "12345678",
                            "wifi_security": "wpa2-psk",
                            "erase_userdata": True,
                            "keep_android_data": False,
                            "online_release_cache": False,
                        },
                    )
                    up = rt.upload_path(f"release/{prebuilt.MANIFEST_NAME}", None, 128)
                    # 上传路径与预检路径必须为同一目录（self.work / "release"），不得分裂到 release-cache
                    self.assertEqual(rt.release, rt.work / "release")
                    self.assertEqual(up.parent, rt.release)
                    self.assertFalse((run_dir / "release-cache").exists())
                finally:
                    rt.close()

                # 2) tablet-wifi 显式启用 online_release_cache=True 时，self.release 与 upload_path 仍同源
                rt2 = tablet_setup.TabletRuntime()
                rt2.disk = dev
                try:
                    rt2._begin(
                        {
                            "action": "install",
                            "confirmed": True,
                            "serial": "synthetic-usb",
                            "version": "0.6.74",
                            "wifi_ssid": "HomeWiFi-5G",
                            "wifi_psk": "12345678",
                            "wifi_security": "wpa2-psk",
                            "erase_userdata": True,
                            "keep_android_data": False,
                            "online_release_cache": True,
                        },
                    )
                    up2 = rt2.upload_path(f"release/{prebuilt.MANIFEST_NAME}", None, 128)
                    self.assertEqual(rt2.release, run_dir / "release-cache" / "v0.6.74")
                    self.assertEqual(up2.parent, rt2.release)
                finally:
                    rt2.close()

            # 3) tablet_server USB 通道必须拒绝 unlock-disk 启用 online_release_cache
            fake_runtime = SimpleNamespace(
                execute=lambda verb, params: {"ok": True},
                close=lambda: None,
            )
            reader = io.BytesIO(b'I1 unlock-disk {"online_release_cache":true}\n')
            writer = io.BytesIO()
            tablet_server.serve(reader, writer, runtime=fake_runtime)
            reply_text = writer.getvalue().decode("utf-8", errors="replace")
            self.assertIn("END I1 1", reply_text)
            self.assertIn("USB 事务不允许启用平板本地在线缓存标志", reply_text)

    def test_cp1_2_flat_rollback_preserves_original_payloads_on_verify_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            esp = root / "esp"
            cur = esp / "EFI/UniXNU"
            prev = esp / "EFI/PREV/UniXNU"
            cur_files = _populate_boot_slot(cur, b"CUR-0674", "0.6.74", flat=False)
            prev_files = _populate_boot_slot(prev, b"OLD-FLAT", "0.6.60", flat=True)
            cache = root / "cache"

            with (
                patch.object(ota, "_verify_root_policy"),
                patch.object(ota, "_verify_committed_boot", side_effect=ValueError("模拟提交后回读失败")),
            ):
                with self.assertRaisesRegex(ValueError, "模拟提交后回读失败"):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=cache)

            # 反向回换后原 EFI/UniXNU/Payloads/ 必须完好无损保留
            for name, expected in cur_files.items():
                self.assertTrue((cur / "Payloads" / name).is_file(), f"原 Payloads/{name} 丢失")
                self.assertEqual((cur / "Payloads" / name).read_bytes(), expected)
            # 原 EFI/PREV/UniXNU 平铺载荷也必须完好恢复
            for name, expected in prev_files.items():
                self.assertTrue((prev / name).is_file(), f"原平铺 PREV/{name} 丢失")
                self.assertEqual((prev / name).read_bytes(), expected)
            # 不得遗留临时退休 Payloads 目录
            leftovers = [p.name for p in cur.iterdir() if ".retired-payloads" in p.name]
            self.assertEqual(leftovers, [])

    def test_cp1_4_zero_persistent_write_clears_install_pending_and_strict_original_gpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            orig_gpt = [b"GPT-HDR-PRIMARY", b"GPT-HDR-BACKUP"]
            disk = _FakeDisk(orig_gpt)

            ts = object.__new__(tablet_setup.TabletRuntime)
            ts.disk = disk
            ts.read_only = False
            ts.writable = True
            ts.initial_gpt = list(orig_gpt)
            ts.failure = None
            ts.lock_failure = None
            ts.persistent_stages = []
            ts.session = object()
            ts.action = "install"
            ts.device = {"serial": "SER-CP14"}
            ts.slot = "a"
            ts.before = None
            ts.after = None
            ts.metadata_erased = False
            ts._created_install_pending = True
            ts._rollback_clean = False
            ts.transaction_journal = {"session_id": "s1", "action": "install", "stages": []}

            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
                patch.object(tablet_setup, "_sync_fs"),
                patch.object(tablet_setup, "_run", side_effect=lambda *args: "1" if "--getro" in args else ""),
                patch.object(ts, "_sync_executor_stages"),
            ):
                (run_dir / boot_slot.RELOCK).touch()
                boot_slot.set_install_pending("action=install slot=a", root=run_dir)
                self.assertTrue(boot_slot.has_install_pending(root=run_dir))

                # 零持久化写入 + 只读回锁 + GPT 一致 -> 自动清除 install-pending
                ts._lock_read_only()
                self.assertTrue(ts.read_only)
                self.assertFalse(ts.writable)
                self.assertFalse(boot_slot.has_install_pending(root=run_dir))

            # 若已有持久化阶段，绝不能清除 install-pending
            ts.writable = True
            ts.read_only = False
            ts.persistent_stages = ["userdata_shrunk"]
            ts._created_install_pending = True
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
                patch.object(tablet_setup, "_sync_fs"),
                patch.object(tablet_setup, "_run", side_effect=lambda *args: "1" if "--getro" in args else ""),
                patch.object(ts, "_sync_executor_stages"),
            ):
                (run_dir / boot_slot.RELOCK).touch()
                boot_slot.set_install_pending("action=install slot=a", root=run_dir)
                ts._lock_read_only()
                self.assertTrue(boot_slot.has_install_pending(root=run_dir))

            # _journal_allows_safe_recovery 对缺失或非法 original_gpt 严格返回 False
            gpt_hashes = [hashlib.sha256(b).hexdigest() for b in orig_gpt]
            base_journal = {
                "session_id": "s2",
                "action": "install",
                "read_only": True,
                "stages": ["backup_verified", "scratch_start"],
                "gpt_readback": list(gpt_hashes),
            }
            bad_original_gpts = [
                None,
                [],
                [gpt_hashes[0]],
                [gpt_hashes[0], gpt_hashes[1], gpt_hashes[0]],
                [gpt_hashes[0], ""],
                [gpt_hashes[0], 12345],
                "not-a-list",
            ]
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
            ):
                for bad in bad_original_gpts:
                    j = dict(base_journal)
                    if bad is not None:
                        j["original_gpt"] = bad
                    (run_dir / "last-transaction.json").write_text(json.dumps(j), encoding="utf-8")
                    self.assertFalse(
                        ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False),
                        f"非法 original_gpt={bad!r} 必须被拒绝",
                    )

                # 合法 2 元素且与当前盘一致时放行
                ok_j = dict(base_journal, original_gpt=list(gpt_hashes))
                (run_dir / "last-transaction.json").write_text(json.dumps(ok_j), encoding="utf-8")
                self.assertTrue(ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False))

    def test_d3_p1_3_real_parsed_before_gpt_roundtrip_and_legacy_single_hash_compat(self):
        """带真实解析 self.before GPT 对象的 _persist_session_journal -> _journal_allows_safe_recovery 往返与旧单摘要兼容。"""
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            raw_primary, raw_backup = layout.build_synthetic_gpt()
            parsed_before = layout.parse_gpt(raw_primary, raw_backup, 60_817_408)
            disk = _FakeDisk([raw_primary, raw_backup])

            ts = object.__new__(tablet_setup.TabletRuntime)
            ts.disk = disk
            ts.read_only = True
            ts.writable = False
            ts.initial_gpt = (raw_primary, raw_backup)
            ts.failure = "模拟暂存中断"
            ts.lock_failure = None
            ts.persistent_stages = ["backup_verified", "scratch_start"]
            ts.session = object()
            ts.action = "install"
            ts.device = {"serial": "SER-D3P13"}
            ts.slot = "a"
            ts.before = parsed_before
            ts.after = None
            ts.metadata_erased = False

            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
            ):
                boot_slot.set_install_pending("action=install slot=a", root=run_dir)
                ts._persist_session_journal()
                saved = json.loads((run_dir / "last-transaction.json").read_text(encoding="utf-8"))
                expected_pair = [
                    hashlib.sha256(raw_primary).hexdigest(),
                    hashlib.sha256(raw_backup).hexdigest(),
                ]
                self.assertEqual(saved["original_gpt"], expected_pair)
                self.assertTrue(ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False))

                # 兼容旧版单字符串 _gpt_hash(live_obj) 组合摘要，拒绝篡改的单字符串
                legacy_j = dict(saved, original_gpt=executor._gpt_hash(parsed_before))
                (run_dir / "last-transaction.json").write_text(json.dumps(legacy_j), encoding="utf-8")
                self.assertTrue(ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False))

                bad_legacy_j = dict(saved, original_gpt="0" * 64)
                (run_dir / "last-transaction.json").write_text(json.dumps(bad_legacy_j), encoding="utf-8")
                self.assertFalse(ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False))

    def test_d3_p1_1_verify_release_dir_online_update_skips_missing_installer_and_host_tools(self):
        priv_pem, pub_pem = _make_ed25519_pair()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages = {}
            for kind in ("boot", "kernel", "userland", "host_tools"):
                d = root / "stages" / kind
                d.mkdir(parents=True)
                if kind == "kernel":
                    (d / "bin").mkdir(parents=True)
                    (d / "bin/mach.native").write_bytes(wifi_kernel())
                else:
                    (d / "placeholder.txt").write_text(f"{kind}\n", encoding="utf-8")
                stages[kind] = d
            fake_img = root / "installer.img"
            fake_img.write_bytes(b"IMG-BYTES")
            rel = root / "release"
            prebuilt.pack_release(
                stages, rel, version="0.6.75", installer_img=fake_img,
                signing_key_pem=priv_pem, key_id="k-online",
            )
            (rel / prebuilt.INSTALLER_NAME).unlink()
            (rel / prebuilt.ARCHIVE_NAMES["host_tools"]).unlink()

            with self.assertRaises(ValueError):
                prebuilt.verify_release_dir(rel, audit=False, public_keys={"k-online": pub_pem}, require_signature=True)
            manifest = prebuilt.verify_release_dir(
                rel,
                audit=False,
                public_keys={"k-online": pub_pem},
                require_signature=True,
                online_update=True,
            )
            self.assertEqual(manifest["version"], "0.6.75")

    def test_d3_p1_4_pure_macos_blank_metadata_defer_and_executor_update_propagation(self):
        info = {
            "serial": "SER-PURE",
            "mode": "device",
            "model": "OPD2404",
            "soc": "SM8650",
            "project_id": "23927",
            "android_api": 35,
            "os_version": "15",
            "current_slot": "a",
            "unlocked": True,
            "ram_gib": 16,
            "battery_percent": 80,
            "charging": True,
            "ota_snapshot_pending": False,
            "ota_snapshot_unknown": True,
            "ota_unknown_reason": "metadata_blank",
        }
        for act in ("restore", "upgrade", "reinstall"):
            self.assertEqual(pad_install._check_device(info, action=act)["serial"], "SER-PURE")
        with self.assertRaises(ValueError):
            pad_install._check_device(info, action="install")
        bad_info = dict(info, ota_unknown_reason="metadata_unmountable")
        with self.assertRaises(ValueError):
            pad_install._check_device(bad_info, action="upgrade")

        stock_raw = layout.build_synthetic_gpt()
        stock_gpt = layout.parse_gpt(*stock_raw, 60_817_408)
        pure_gpt = layout.plan_layout(stock_gpt, pure_macos=True).gpt
        dual_gpt = layout.plan_layout(stock_gpt, android_gib=64).gpt

        class _FakeUpdateTransport:
            def __init__(self, gpt_obj, query_info):
                self._gpt = gpt_obj
                self._info = query_info

            def query(self):
                return dict(self._info)

            def read_gpt(self):
                return (self._gpt.primary, self._gpt.backup)

            def require_recovery(self):
                pass

        q_info = dict(info, total_sectors=60_817_408, sector_size=4096)
        with tempfile.TemporaryDirectory() as tmp:
            tx_pure = executor._Transaction(
                _FakeUpdateTransport(pure_gpt, q_info), {"execute": False}, "update", Path(tmp) / "w1"
            )
            self.assertTrue(tx_pure.allow_erased_metadata)
            with self.assertRaisesRegex(ValueError, "纯 macOS"):
                executor._Transaction(
                    _FakeUpdateTransport(dual_gpt, q_info), {"execute": False}, "update", Path(tmp) / "w2"
                )
            with self.assertRaises(ValueError):
                executor._Transaction(
                    _FakeUpdateTransport(pure_gpt, dict(q_info, ota_unknown_reason="metadata_unmountable")),
                    {"execute": False}, "update", Path(tmp) / "w3",
                )

    def test_d3_p1_5_and_p1_6_signature_fail_closed_and_tablet_wizard_rejected(self):
        _, pub_pem = _make_ed25519_pair()
        p = pad_install.parser()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pub_file = root / "ota.pub"
            pub_file.write_bytes(pub_pem)
            bare_payload = root / "payload"
            bare_payload.mkdir()
            bare_img = root / "standalone.img"
            bare_img.write_bytes(b"FAKE-IMG")

            # 1. push-macos 拒绝 --require-signature + 裸 --payload-dir（及缺公钥）
            args_pl = p.parse_args([
                "push-macos", "--host", "192.168.1.10",
                "--payload-dir", str(bare_payload),
                "--public-key", str(pub_file), "--require-signature", "--dry-run",
            ])
            with self.assertRaises(prebuilt.ComplianceError):
                pad_install.execute_push_macos(args_pl)
            args_no_key = p.parse_args([
                "push-macos", "--host", "192.168.1.10", "--require-signature", "--dry-run",
            ])
            with self.assertRaises(prebuilt.ComplianceError):
                pad_install.execute_push_macos(args_no_key)

            # 2. bootstrap 拒绝 tablet-wizard + --require-signature / --public-key，及独立 --installer-img
            info = {
                "serial": "SER-SIG", "mode": "fastboot", "model": "OPD2404", "soc": "SM8650",
                "current_slot": "a", "unlocked": True, "ram_gib": 16,
                "battery_percent": None, "charging": False,
            }
            args_wiz = p.parse_args([
                "bootstrap", "--mode", "tablet-wizard", "--public-key", str(pub_file), "--dry-run",
            ])
            with self.assertRaisesRegex(ValueError, "tablet-wizard"):
                pad_install.plan_bootstrap(args_wiz, info)

            args_img = p.parse_args([
                "bootstrap", "--mode", "host-usb", "--installer-img", str(bare_img),
                "--public-key", str(pub_file), "--require-signature", "--dry-run",
            ])
            with self.assertRaises(prebuilt.ComplianceError):
                pad_install.plan_bootstrap(args_img, info)

    def test_d3_p2_26_27_29_payload_dir_toml_priority_flat_rollback_and_macos_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # D3-P2-26: _payload_dir 优先依据 unixnu.toml XNU 入口并要求完整非空 5 载荷，否则回退另一布局
            slot = root / "EFI/UniXNU"
            _populate_boot_slot(slot, b"PL", "0.6.75", flat=False)
            _populate_boot_slot(slot, b"FL", "0.6.74", flat=True)
            # unixnu.toml 指向 flat kernel.macho，两个目录都完整时应优先命中 flat
            self.assertEqual(ota._payload_dir(slot), slot)
            # 若 flat 缺少非空 kernel.macho，自动回退到完整的 Payloads/
            (slot / "kernel.macho").write_bytes(b"")
            self.assertEqual(ota._payload_dir(slot), slot / "Payloads")

            # D3-P2-27: 平铺回滚首步 os.replace 成功后若下一步失败立即归还 retired_cur_compat
            esp = root / "esp2"
            cur = esp / "EFI/UniXNU"
            prev = esp / "EFI/PREV/UniXNU"
            _populate_boot_slot(cur, b"CUR-FLAT", "0.6.74", flat=True)
            _populate_boot_slot(prev, b"PREV-PL", "0.6.73", flat=False)
            orphan_dir = cur / "Payloads"
            orphan_dir.mkdir(exist_ok=True)
            (orphan_dir / "keep-orphan.txt").write_bytes(b"ORPHAN-DATA")
            orig_path_replace = Path.replace

            def fail_second_replace(self_p, target):
                if target == cur / "Payloads" and ".rb-compat-" in str(self_p):
                    raise OSError("injected compat install failure")
                return orig_path_replace(self_p, target)

            with (
                patch.object(ota, "_verify_root_policy"),
                patch.object(Path, "replace", fail_second_replace),
            ):
                with self.assertRaisesRegex(OSError, "injected compat install failure"):
                    ota.rollback_to_previous_boot(esp_dir=esp, cache_dir=root / "c2")
            self.assertEqual((cur / "Payloads/keep-orphan.txt").read_bytes(), b"ORPHAN-DATA")

            # D3-P2-29: macos_update_lock 支持 OPD2404_INSTALL_LOCK_PATH 覆盖
            custom_lock = root / "custom-lock/.install.lock"
            with patch.dict(os.environ, {"OPD2404_INSTALL_LOCK_PATH": str(custom_lock)}):
                with state.macos_update_lock(root / "other-cache") as locked_path:
                    self.assertEqual(locked_path, custom_lock)
                    self.assertTrue(custom_lock.is_file())

    def test_cp2_1_and_cp3_1_prebuilt_partial_isolation_stale_sig_manifest_sha_and_pem_comments(self):
        priv_pem, pub_pem = _make_ed25519_pair()

        # 1. _load_pem_bytes 兼容前置 # 注释行与空行
        commented_pub = b"\n# OPD2404 OTA signing public key\n# created 2026-12-31\n\n" + pub_pem
        loaded = prebuilt._load_pem_bytes(commented_pub)
        self.assertTrue(loaded.startswith(b"-----BEGIN PUBLIC KEY-----"))

        # 2. 并发 .chunks.partial 与单流 .partial 严格隔离
        payload = bytes((i * 37) & 0xFF for i in range(256 * 1024))
        payload_sha = hashlib.sha256(payload).hexdigest()

        observed = {
            "range_requests": 0,
            "saw_chunks_partial": False,
            "single_partial_untouched": True,
        }
        hook_paths: dict[str, Path] = {}

        class RangeHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()

            def do_GET(self):
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    observed["range_requests"] += 1
                    chunks_p = hook_paths.get("chunks_partial")
                    single_p = hook_paths.get("single_partial")
                    if chunks_p is not None and chunks_p.is_file():
                        observed["saw_chunks_partial"] = True
                    if single_p is not None:
                        if not single_p.is_file() or single_p.read_bytes() != b"CORRUPT-SINGLE-STREAM-PARTIAL":
                            observed["single_partial_untouched"] = False
                    s, e = rng[6:].split("-", 1)
                    start = int(s)
                    end = int(e) if e else (len(payload) - 1)
                    chunk = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "blob.bin"
                # 预置一个被损坏的单流 .partial 文件，并发下载使用独立 .chunks.partial 不被污染
                single_partial = dest.with_name(dest.name + ".partial")
                chunks_partial = dest.with_name(dest.name + ".chunks.partial")
                single_partial.write_bytes(b"CORRUPT-SINGLE-STREAM-PARTIAL")
                hook_paths["single_partial"] = single_partial
                hook_paths["chunks_partial"] = chunks_partial
                prebuilt.download_file_parallel(
                    f"http://127.0.0.1:{server.server_port}/blob.bin",
                    dest,
                    digest=payload_sha,
                    size=len(payload),
                    proxy="direct",
                    workers=2,
                    chunk_bytes=64 * 1024,
                    min_parallel_bytes=128 * 1024,
                )
                self.assertGreaterEqual(observed["range_requests"], 2)
                self.assertTrue(observed["saw_chunks_partial"], "并发下载中途未观测到 .chunks.partial")
                self.assertTrue(observed["single_partial_untouched"], "并发下载中途不得触碰 .partial")
                self.assertEqual(dest.read_bytes(), payload)
                self.assertFalse(chunks_partial.exists())
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=5)

        # 3. 签名信封 manifest_sha256 核对 + download_release 无公钥时清理陈旧 .sig
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages = {}
            for kind in ("boot", "kernel", "userland"):
                d = root / "stages" / kind
                d.mkdir(parents=True)
                if kind == "kernel":
                    (d / "bin").mkdir(parents=True)
                    (d / "bin/mach.native").write_bytes(wifi_kernel())
                else:
                    (d / "placeholder.txt").write_text(f"{kind}\n", encoding="utf-8")
                stages[kind] = d
            rel = root / "release"
            prebuilt.pack_release(stages, rel, version="0.6.74", signing_key_pem=priv_pem, key_id="k1")

            # 带前置注释的公钥应通过验签
            prebuilt.verify_release_dir(rel, audit=False, public_keys={"k1": commented_pub}, require_signature=True)

            # 篡改信封中的 manifest_sha256（即使不改签名值），必须被拒
            sig_path = rel / prebuilt.SIGNATURE_NAME
            env_obj = json.loads(sig_path.read_text(encoding="utf-8"))
            orig_sig_bytes = sig_path.read_bytes()
            env_obj["manifest_sha256"] = "0" * 64
            sig_path.write_text(json.dumps(env_obj), encoding="utf-8")
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt.verify_release_dir(rel, audit=False, public_keys={"k1": pub_pem}, require_signature=True)
            sig_path.write_bytes(orig_sig_bytes)

            # download_release 在 public_keys=None 时清理陈旧残留 .sig
            rel_files = {p.name: p.read_bytes() for p in rel.iterdir() if p.is_file() and p.name != prebuilt.SIGNATURE_NAME}

            class ReleaseHandler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    name = self.path.rsplit("/", 1)[-1]
                    data = rel_files.get(name)
                    if data is None:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            srv2 = ThreadingHTTPServer(("127.0.0.1", 0), ReleaseHandler)
            th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            th2.start()
            try:
                dl_dir = root / "dl"
                dl_dir.mkdir()
                stale_sig = dl_dir / prebuilt.SIGNATURE_NAME
                stale_sig.write_text('{"stale":true}\n', encoding="utf-8")
                prebuilt.download_release(
                    dl_dir,
                    version="0.6.74",
                    release_base=f"http://127.0.0.1:{srv2.server_port}",
                    assets=["boot", "kernel", "userland"],
                    proxy="direct",
                    public_keys=None,
                    require_signature=False,
                )
                self.assertFalse(stale_sig.exists(), "无公钥下载未清理陈旧 .sig 文件")
            finally:
                srv2.shutdown()
                srv2.server_close()
                th2.join(timeout=5)

    def test_r4_01_baa_compat_amfi_exemption_after_done_label(self):
        """校验 BAA 兼容补丁中 security/mac_base.c 的 AMFI 90 豁免块位于 done: 标签之后。"""
        patch_text = (ROOT / "patches/xnu/opd2404-baa-compat-inject.patch").read_text(encoding="utf-8")
        self.assertIn("diff --git a/security/mac_base.c b/security/mac_base.c", patch_text)
        mac_section = patch_text.split("diff --git a/security/mac_base.c b/security/mac_base.c", 1)[1]
        hunks = re.split(r"(?m)^@@ ", mac_section)
        amfi_hunk = next((h for h in hunks if "opd2404_baa_compat_consume_pid" in h and "uap->call == 90" in h), None)
        self.assertIsNotNone(amfi_hunk, "缺少 security/mac_base.c 的 AMFI 90 豁免块")
        # 该块必须位于 __mac_syscall 收尾 return error; 之前（即 done: 标签之后），不得出现在 done: 之前。
        self.assertIn("\n \treturn error;\n }", amfi_hunk)
        self.assertNotIn("\ndone:", amfi_hunk)
        self.assertNotIn("\n done:", amfi_hunk)
        # 若本地存在参考 XNU 源码树，进一步直接校验合入后 __mac_syscall 中 done: 严格先于 BAA 豁免块。
        ref_candidates = [
            ROOT / "sources/UniXNU/xnu/security/mac_base.c",
            Path("/var/tmp/opd2404-build-v0671/UniXNU/xnu/security/mac_base.c"),
        ]
        for ref_mac in ref_candidates:
            if not ref_mac.is_file():
                continue
            src = ref_mac.read_text(encoding="utf-8", errors="replace")
            if "opd2404_baa_compat_consume_pid" in src:
                fn_idx = src.find("__mac_syscall(")
                self.assertGreater(fn_idx, 0)
                fn_body = src[fn_idx:fn_idx + 8000]
                done_idx = fn_body.find("done:")
                baa_idx = fn_body.find("opd2404_baa_compat_consume_pid")
                self.assertGreater(done_idx, 0)
                self.assertGreater(baa_idx, done_idx, "security/mac_base.c 中 BAA 豁免块必须位于 done: 之后")
                break

    @unittest.skipUnless(os.name == "posix", "POSIX 权限位与 umask 校验需要 Linux/macOS")
    def test_r4_02_update_dir_0700_under_0007_umask(self):
        """校验 umask(0007) 下 state.py 与 macos_online_update.py 建出的更新目录为 0700，且 0770 存量可收紧。"""
        import stat as _stat

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dir_state = root / "state-update-dir"
            dir_ota = root / "ota-update-dir"
            old_umask = os.umask(0o007)
            try:
                state.ensure_macos_update_dir(dir_state)
                self.assertEqual(_stat.S_IMODE(dir_state.lstat().st_mode), 0o700)
                os.chmod(dir_state, 0o770)
                state.ensure_macos_update_dir(dir_state)
                self.assertEqual(_stat.S_IMODE(dir_state.lstat().st_mode), 0o700)

                with patch.object(ota, "DEFAULT_CACHE_DIR", dir_ota):
                    ota._prepare_cache_dir(dir_ota)
                    self.assertEqual(_stat.S_IMODE(dir_ota.lstat().st_mode), 0o700)
                    os.chmod(dir_ota, 0o770)
                    ota._prepare_cache_dir(dir_ota)
                    self.assertEqual(_stat.S_IMODE(dir_ota.lstat().st_mode), 0o700)
            finally:
                os.umask(old_umask)

    def test_r4_03_root_restore_passes_allow_modified_init_boot_and_zero_write_clears_pending(self):
        """校验 Root 设备恢复原厂 Android 透传放行参数，且零写盘校验失败自动回锁并清理 install-pending。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            run_dir.mkdir()
            work_dir = root / "work"
            backup_dir = work_dir / "backup"
            backup_dir.mkdir(parents=True)
            orig_gpt = (b"GPT-PRIMARY-V2", b"GPT-BACKUP-V2")

            class _RestoreStubDisk:
                def __init__(self):
                    self.gpt = orig_gpt

                def read_gpt(self):
                    return self.gpt

                def require_recovery(self):
                    pass

                def query(self):
                    return {
                        "serial": "SER-ROOT-RESTORE",
                        "source_model": "OPD2404",
                        "project_id": "23821",
                        "android_api": 35,
                        "os_version": "15",
                        "current_slot": "a",
                        "ota_snapshot_pending": False,
                        "metadata_erased": False,
                    }

            def _make_rt(params):
                ts = object.__new__(tablet_setup.TabletRuntime)
                ts.disk = _RestoreStubDisk()
                ts.action = "restore"
                ts.params = dict(params)
                ts.device = ts.disk.query()
                ts.slot = "a"
                ts.before = layout.parse_gpt(*layout.build_synthetic_gpt(), 60_817_408)
                ts.after = ts.before
                ts.initial_gpt = orig_gpt
                ts.work = work_dir
                ts.backup = backup_dir
                ts.resume_receipt = None
                ts.keep_android_data = False
                ts.metadata_erased = False
                ts.writable = False
                ts.read_only = True
                ts.assembled = False
                ts.session = object()
                ts.windows = tablet_setup.ExitStack()
                ts.persistent_stages = []
                ts.failure = None
                ts.lock_failure = None
                ts._created_install_pending = False
                ts._rollback_clean = False
                return ts

            # 1) Root 设备恢复：默认透传 allow_modified_init_boot=True 且成功清除 install-pending
            captured = {}

            def _fake_restore_ok(disk, opts):
                captured.update(opts)
                cb = opts.get("on_restore_start")
                if callable(cb):
                    cb()

            ts_ok = _make_rt({"action": "restore", "erase_userdata": True})
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
                patch.object(tablet_setup, "_sync_fs"),
                patch.object(tablet_setup, "_run", side_effect=lambda *a: "1" if "--getro" in a else ""),
                patch.object(tablet_setup.executor, "_preflight"),
                patch.object(tablet_setup.executor, "cmd_restore_android", side_effect=_fake_restore_ok),
            ):
                ts_ok._apply()
                ts_ok._lock_read_only()
                self.assertIs(captured.get("allow_modified_init_boot"), True)
                self.assertIn("restore_start", ts_ok.persistent_stages)
                self.assertIn("restore_committed", ts_ok.persistent_stages)
                self.assertFalse(boot_slot.has_install_pending(root=run_dir))

            # 2) 零写盘校验失败（如禁用 allow_modified_init_boot 触发 verify_restore_source 拦截）：
            #    persistent_stages 为空，_lock_read_only 自动回锁并清理 install-pending，不锁死设备。
            captured_fail = {}

            def _fake_restore_fail(disk, opts):
                captured_fail.update(opts)
                raise ValueError("当前槽位的 init_boot_a 在安装后已被改写")

            ts_fail = _make_rt({"action": "restore", "erase_userdata": True, "allow_modified_init_boot": False})
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
                patch.object(tablet_setup, "_sync_fs"),
                patch.object(tablet_setup, "_run", side_effect=lambda *a: "1" if "--getro" in a else ""),
                patch.object(tablet_setup.executor, "_preflight"),
                patch.object(tablet_setup.executor, "cmd_restore_android", side_effect=_fake_restore_fail),
            ):
                with self.assertRaisesRegex(ValueError, "init_boot_a"):
                    ts_fail._apply()
                self.assertIs(captured_fail.get("allow_modified_init_boot"), False)
                self.assertEqual(ts_fail.persistent_stages, [])
                self.assertTrue(boot_slot.has_install_pending(root=run_dir))
                ts_fail._lock_read_only()
                self.assertTrue(ts_fail.read_only)
                self.assertFalse(ts_fail.writable)
                self.assertFalse(boot_slot.has_install_pending(root=run_dir))


if __name__ == "__main__":
    unittest.main()
