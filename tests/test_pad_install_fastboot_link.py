# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证 Fastboot 暖复位异常序列号（????????????）与 no link 链路的跨入口识别与恢复指引。"""

from types import SimpleNamespace
import subprocess
import unittest
from unittest.mock import patch

from installer.host import HostTransport
from scripts import pad_device_identity, pad_install


class _FakeCompleted:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class FastbootLinkDiagnosticsTests(unittest.TestCase):
    def test_is_broken_fastboot_serial(self):
        self.assertTrue(pad_install._is_broken_fastboot_serial("????????????"))
        self.assertTrue(pad_install._is_broken_fastboot_serial("????"))
        self.assertFalse(pad_install._is_broken_fastboot_serial("???"))
        self.assertFalse(pad_install._is_broken_fastboot_serial("MOCKPAD01"))
        self.assertFalse(pad_install._is_broken_fastboot_serial("MOCKPAD02"))
        self.assertFalse(pad_install._is_broken_fastboot_serial(""))

    def test_transient_broken_serial_recovers_without_false_positive(self):
        outputs = [
            "????????????\tfastboot\n",
            "????????????\tfastboot\n",
            "MOCKPAD01\tfastboot\n",
        ]
        calls = []

        def fake_probe(cmd, **kwargs):
            calls.append(cmd)
            return _FakeCompleted(stdout=outputs[len(calls) - 1])

        clock = {"t": 0.0}

        def fake_monotonic():
            clock["t"] += 1.0
            return clock["t"]

        pad_install._wait_for_fastboot_device(
            "MOCKPAD01",
            subprocess.run,
            timeout=30.0,
            run_probe=fake_probe,
            sleep=lambda _: None,
            monotonic=fake_monotonic,
        )
        self.assertEqual(len(calls), 3)

    def test_consecutive_broken_serial_fails_fast_with_guidance(self):
        calls = []

        def fake_probe(cmd, **kwargs):
            calls.append(cmd)
            return _FakeCompleted(stdout="????????????\tfastboot\n")

        clock = {"t": 0.0}

        def fake_monotonic():
            clock["t"] += 1.0
            return clock["t"]

        with self.assertRaises(pad_install.FastbootLinkError) as ctx:
            pad_install._wait_for_fastboot_device(
                "MOCKPAD01",
                subprocess.run,
                timeout=75.0,
                run_probe=fake_probe,
                sleep=lambda _: None,
                monotonic=fake_monotonic,
            )
        self.assertEqual(len(calls), 3)
        msg = str(ctx.exception)
        self.assertIn("????????????", msg)
        self.assertIn("Fastboot", msg)
        self.assertIn("音量下键 + 电源键", msg)

    def test_baseline_broken_device_does_not_false_positive_other_tablet(self):
        outputs = [
            "????????????\tfastboot\n",
            "????????????\tfastboot\n",
            "????????????\tfastboot\n",
            "????????????\tfastboot\nMOCKPAD01\tfastboot\n",
        ]
        calls = []

        def fake_probe(cmd, **kwargs):
            calls.append(cmd)
            return _FakeCompleted(stdout=outputs[len(calls) - 1])

        clock = {"t": 0.0}

        def fake_monotonic():
            clock["t"] += 1.0
            return clock["t"]

        pad_install._wait_for_fastboot_device(
            "MOCKPAD01",
            subprocess.run,
            timeout=30.0,
            run_probe=fake_probe,
            sleep=lambda _: None,
            monotonic=fake_monotonic,
            baseline_broken_count=1,
        )
        self.assertEqual(len(calls), 4)

    def test_tool_fastboot_no_link_raises_guided_runtime_error(self):
        def fake_runner(cmd, **kwargs):
            raise subprocess.CalledProcessError(
                1,
                cmd,
                output="",
                stderr="FAILED (Write to device failed (no link))\nfastboot: error: Command failed\n",
            )

        with self.assertRaises(pad_install.FastbootLinkError) as ctx:
            pad_install._tool("fastboot", fake_runner, "MOCKPAD01", "getvar", "current-slot")
        msg = str(ctx.exception)
        self.assertIn("no link", msg.lower())
        self.assertIn("Fastboot", msg)
        self.assertIn("音量下键 + 电源键", msg)

    def test_fastboot_info_surfaces_no_link_on_first_getvar(self):
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            raise subprocess.CalledProcessError(
                1,
                cmd,
                output="",
                stderr="FAILED (Write to device failed (no link))\n",
            )

        with self.assertRaises(pad_install.FastbootLinkError):
            pad_install._fastboot_info("MOCKPAD01", fake_runner)
        self.assertEqual(len(calls), 1)

    def test_preflight_bootstrap_detects_broken_fastboot_directly(self):
        args = SimpleNamespace(serial=None, dry_run=True, cache_dir=None)

        def fake_adb(cmd, **kwargs):
            return _FakeCompleted(stdout="List of devices attached\n\n")

        def fake_fb(cmd, **kwargs):
            return _FakeCompleted(stdout="????????????\tfastboot\n")

        with patch.object(pad_device_identity, "resolve_serial", return_value=None):
            with self.assertRaises(pad_install.FastbootLinkError) as ctx:
                pad_install.preflight_bootstrap(args, adb=fake_adb, fastboot=fake_fb)
        self.assertIn("????????????", str(ctx.exception))

    def test_discover_fastboot_ignores_no_permissions_line(self):
        fake = _FakeCompleted(stdout="????????????\tno permissions (missing udev rules)\n")
        with patch.object(pad_device_identity.subprocess, "run", return_value=fake):
            self.assertEqual(pad_device_identity.discover_usb_serials("fastboot"), [])
            self.assertFalse(pad_device_identity.has_only_broken_fastboot("MOCKPAD01"))

    def test_host_transport_fastboot_state_detects_broken_serial_on_timeout(self):
        tr = HostTransport.__new__(HostTransport)
        tr.serial = "MOCKPAD01"

        def fail_timeout(tool, *args, **kwargs):
            raise subprocess.TimeoutExpired([tool, "-s", tr.serial, *args], timeout=10)

        tr._run = fail_timeout
        with patch.object(pad_device_identity, "has_only_broken_fastboot", return_value=True):
            with self.assertRaises(pad_device_identity.FastbootLinkError) as ctx:
                tr._fastboot_state()
        self.assertIn("????????????", str(ctx.exception))

    def test_host_transport_fastboot_state_translates_no_link(self):
        tr = HostTransport.__new__(HostTransport)
        tr.serial = "MOCKPAD01"

        def fail_run(tool, *args, **kwargs):
            raise subprocess.CalledProcessError(
                1,
                [tool, "-s", tr.serial, *args],
                output=b"",
                stderr=b"FAILED (Write to device failed (no link))\n",
            )

        tr._run = fail_run
        with patch.object(pad_device_identity, "has_only_broken_fastboot", return_value=False):
            with self.assertRaises(pad_device_identity.FastbootLinkError) as ctx:
                tr._fastboot_state()
        self.assertIn("no link", str(ctx.exception).lower())

    def test_tool_fastboot_other_error_preserves_called_process_error(self):
        def fake_runner(cmd, **kwargs):
            raise subprocess.CalledProcessError(
                1,
                cmd,
                output="",
                stderr="FAILED (remote: 'unknown command')\n",
            )

        with self.assertRaises(subprocess.CalledProcessError):
            pad_install._tool("fastboot", fake_runner, "MOCKPAD01", "getvar", "foo")


if __name__ == "__main__":
    unittest.main()
