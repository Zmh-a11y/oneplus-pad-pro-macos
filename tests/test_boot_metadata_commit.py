# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Boot metadata failure injection on in-memory devices only."""
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from installer import assemble, boot_guard, host, tablet_setup


class FaultDisk(io.BytesIO):
    def __init__(self, content, *, short=None, corrupt=None):
        super().__init__(content)
        self.short, self.corrupt = short, corrupt
        self.writes, self.reads = [], []

    def fileno(self):
        return -1  # fsync is intercepted

    def write(self, data):
        self.writes.append(self.tell())
        if self.short == len(self.writes):
            data = data[:-1]
        return super().write(data)

    def read(self, count=-1):
        self.reads.append(self.tell())
        data = super().read(count)
        if self.corrupt == len(self.reads):
            return bytes([data[0] ^ 1]) + data[1:]
        return data


class BootMetadataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        windows, pins = [], {}
        for i, name in enumerate(("OS", "SystemOS", "App"), 1):
            path = self.folder / name
            data = name.encode()
            path.write_bytes(data)
            pins[name.lower() + "_image_sha256"] = hashlib.sha256(data).hexdigest()
            windows.append(assemble.RootWindow(name, path, i * assemble.MIB, len(data)))
        self.plan = SimpleNamespace(windows=windows)
        self.enterContext(patch.dict(assemble.BOARD["root"], pins))
        self.enterContext(patch.object(assemble, "_guard_target"))
        self.sync = self.enterContext(patch.object(assemble.os, "fsync"))
        self.target = Mock()
        self.target.is_block_device.return_value = True

    def root(self, disk):
        self.target.open.return_value = nullcontext(disk)
        assemble._stage_windows(self.plan, self.target, self.folder)

    def test_block_index_invalidate_and_publish_readback(self):
        data = b"x" * (4 * assemble.MIB)
        disk = FaultDisk(data)
        self.root(disk)
        self.assertEqual(disk.writes, [0, assemble.MIB, 2 * assemble.MIB, 3 * assemble.MIB, 0])
        self.assertEqual(disk.reads, [0, 0])
        self.assertEqual(self.sync.call_count, 3)
        self.assertEqual(disk.getvalue()[:8], b"SHNGROOT")
        for index, stage in ((1, 1), (2, 5)):
            disk = FaultDisk(data, corrupt=index)
            with self.assertRaisesRegex(OSError, "回读"):
                self.root(disk)
            self.assertEqual(len(disk.writes), stage)

    def test_short_root_write_stops_at_failed_stage(self):
        for index in (1, 2, 3, 4, 5):
            with self.subTest(write=index):
                disk = FaultDisk(bytes(4 * assemble.MIB), short=index)
                with self.assertRaisesRegex(OSError, "写入不完整"):
                    self.root(disk)
                self.assertEqual(len(disk.writes), index)

    def test_invalid_range_keeps_previous_index(self):
        disk = FaultDisk(b"p" * (4 * assemble.MIB))
        self.plan.windows[1] = replace(self.plan.windows[1], offset=0)
        with self.assertRaisesRegex(ValueError, "边界"):
            self.root(disk)
        self.assertEqual(disk.writes, [])

    def test_gpt_short_write_rejected_even_when_old_tail_matches(self):
        sector = bytes(assemble.SECTOR)
        disk = tablet_setup.LocalDisk()
        disk.gpt_progress = Mock()
        with patch.object(tablet_setup, "DISK", self.target):
            for index in (1, 2):
                raw = FaultDisk(sector * 4, short=index)
                self.target.open.return_value = nullcontext(raw)
                with self.assertRaisesRegex(OSError, "写入不完整"):
                    disk.write_gpt(sector, sector)
                self.assertEqual(len(raw.writes), index)
            raw = FaultDisk(sector)
            self.target.open.return_value = nullcontext(raw)
            with self.assertRaisesRegex(ValueError, "范围"):
                disk.write_gpt(sector, sector)
            self.assertFalse(raw.writes)

    def test_recovery_rejects_invalid_gpt_before_unmount(self):
        transport = Mock(total=2)
        sector = bytes(assemble.SECTOR)
        for backup in (b"", b"x", sector * 2):
            with self.assertRaisesRegex(ValueError, "范围"):
                host.HostTransport.write_gpt(transport, sector, backup)
        transport._text.assert_not_called()
        transport._shell.assert_not_called()


class TrialTests(unittest.TestCase):
    def test_only_the_expected_handoff_and_clear_pair_count(self):
        disk = bytearray(boot_guard.initial_image(2 * boot_guard.SLOT_BYTES))
        before = boot_guard.load(disk)

        def record(attempt):
            for state in (attempt, boot_guard.clear(attempt)):
                start = state.slot * boot_guard.SLOT_BYTES
                disk[start:start + boot_guard.RECORD_BYTES] = boot_guard.encode(state)
            return boot_guard.confirmed_trial(disk, before)

        first = boot_guard.note(before, "macos")
        self.assertTrue(record(first))
        second = boot_guard.note(first, "macos")
        self.assertFalse(record(second))
        self.assertFalse(record(boot_guard.note(second, "macos", used_prev=True)))
        self.assertFalse(record(boot_guard.note(before, "macos", used_prev=True)))
        self.assertFalse(record(replace(first, linux_os=1)))

    def test_invalid_guard_does_not_start_a_trial(self):
        transport = Mock()
        transport.read_partition.return_value = bytes(8192)
        with self.assertRaisesRegex(RuntimeError, "启动计数记录无效"):
            host.HostTransport.trial_boot(transport, "mock.img")
        transport._adb.assert_not_called()
        transport._run.assert_not_called()
