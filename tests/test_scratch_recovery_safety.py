# SPDX-License-Identifier: BSD-2-Clause-Patent
"""暂存区恢复门禁（_recovery_status / _journal_allows_safe_recovery）安全回归测试。"""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from installer import tablet_setup


class _FakeDisk:
    def __init__(self, gpt_bytes: list[bytes]):
        self._gpt = list(gpt_bytes)

    def read_gpt(self) -> list[bytes]:
        return list(self._gpt)


class ScratchRecoverySafetyTests(unittest.TestCase):
    def _make_stub_setup(self, disk: _FakeDisk) -> tablet_setup.TabletRuntime:
        ts = object.__new__(tablet_setup.TabletRuntime)
        ts.disk = disk
        ts.read_only = True
        ts.writable = False
        ts.initial_gpt = disk.read_gpt()
        ts.failure = None
        ts.lock_failure = None
        ts.persistent_stages = ["backup_verified", "scratch_start"]
        ts.session = object()
        ts.action = "install"
        ts.device = {"serial": "SER-TEST"}
        ts.slot = "a"
        ts.before = None
        ts.after = None
        ts.metadata_erased = False
        gpt_hashes = [hashlib.sha256(b).hexdigest() for b in disk.read_gpt()]
        ts.transaction_journal = {
            "session_id": "test-session",
            "action": "install",
            "read_only": True,
            "stages": ["backup_verified", "scratch_start"],
            "original_gpt": list(gpt_hashes),
            "gpt_readback": list(gpt_hashes),
        }
        return ts

    def test_recovery_status_evaluates_journal_when_probe_disk_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            disk = _FakeDisk([b"GPT-A", b"GPT-B"])
            ts = self._make_stub_setup(disk)
            (run_dir / "install-pending").write_text("pending\n", encoding="utf-8")
            # 1) 含非暂存阶段（userdata_shrunk）：即使 probe_disk=False 也必须拒绝安全恢复
            shrunk_journal = dict(ts.transaction_journal, stages=["backup_verified", "userdata_shrunk"])
            (run_dir / "last-transaction.json").write_text(json.dumps(shrunk_journal), encoding="utf-8")
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
            ):
                st_shrunk = ts._recovery_status(probe_disk=False)
                self.assertTrue(st_shrunk["install_pending"])
                self.assertFalse(st_shrunk["fastboot_recovery_allowed"])

                # 2) 纯暂存阶段且 GPT 完好：probe_disk=False 也不再错误短路为 False
                (run_dir / "last-transaction.json").write_text(
                    json.dumps(ts.transaction_journal), encoding="utf-8"
                )
                st_ok = ts._recovery_status(probe_disk=False)
                self.assertTrue(st_ok["fastboot_recovery_allowed"])

    def test_journal_allows_safe_recovery_requires_original_gpt_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            orig_gpt = [b"GPT-ORIG-0", b"GPT-ORIG-1"]
            mutated_gpt = [b"GPT-MUT-0", b"GPT-MUT-1"]
            disk = _FakeDisk(orig_gpt)
            ts = self._make_stub_setup(disk)
            (run_dir / "install-pending").write_text("pending\n", encoding="utf-8")
            (run_dir / "last-transaction.json").write_text(
                json.dumps(ts.transaction_journal), encoding="utf-8"
            )
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "undo_directory", return_value=None),
            ):
                # 原盘 GPT 未变时允许安全恢复
                self.assertTrue(ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False))
                # 原盘 GPT 已被修改后，即便 journal 声称只读暂存也必须拒绝
                disk._gpt = list(mutated_gpt)
                self.assertFalse(ts._journal_allows_safe_recovery(reboot_mode="fastboot", probe_disk=False))

    def test_persist_session_journal_writes_even_when_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            disk = _FakeDisk([b"GPT-0"])
            ts = self._make_stub_setup(disk)
            ts.writable = True
            ts.read_only = False
            with patch.object(tablet_setup, "RUN", run_dir):
                ts._persist_session_journal(failed_error="simulated write err")
            saved = json.loads((run_dir / "last-transaction.json").read_text(encoding="utf-8"))
            self.assertFalse(saved["read_only"])
            self.assertEqual(saved["error"], "simulated write err")


if __name__ == "__main__":
    unittest.main()
