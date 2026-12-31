# SPDX-License-Identifier: BSD-2-Clause-Patent
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from installer import boot_guard
from scripts import pad_boot_report as report
from scripts.read_pad_boot_trace import parse_nvram_panic

ROOT = Path(__file__).resolve().parents[1]


def image(extra="phase=5 guard_seq=12", reason=None, sample=7):
    raw = bytearray(40960)
    raw[:64] = boot_guard.encode(boot_guard.BootGuard(sequence=12, boot_bin=1, macos=1))
    def slot(index, magic, text):
        data = text.encode()
        blob = struct.pack("<8sQIIII", magic, 0x4f5044323430344c, sample, len(data), 10, 3) + data
        raw[index * 4096:index * 4096 + len(blob)] = blob
    slot(9, b"PADBTLIV", f"OPD2404 LIVE: seq=7 uptime_ms=34652 gpu_ready=1 {extra}\n"
         "OPD2404 session: WindowServer=129 loginwindow=108 Finder=0 Dock=0\n"
         "secret-test-email <script>alert(1)</script>\n")
    if reason:
        slot(3, b"PADBTPAN", "OPD2404 WATCHDOG RESET: reason=" + reason + "\n")
    return bytes(raw)


def extract(file, start, end):
    src = (ROOT/"package"/file).read_text(encoding="utf8")
    return src[src.index(start):src.index(end, src.index(start))]


def diagnosis(raw):
    return report.diagnose(raw, parse_nvram_panic(raw) or {})


class BootReportTests(unittest.TestCase):
    def test_stalled_session_is_not_a_gpu_diagnosis(self):
        d = diagnosis(image("data_stage=6 phase=5 guard_seq=12"))
        self.assertIn("未确认画面", d["title"])
        self.assertEqual([flag for _, flag in d["seen"]], [True] * 5 + [False] * 2)
        self.assertEqual(d["attempts"], 1)
        for extra in ("desktop=1 copies=100", "desktop=1 latches=50"):
            self.assertIn("桌面或设置向导", diagnosis(image(extra + " guard_seq=12"))["title"])

    def test_exclude_other_boot_and_invalid_records(self):
        self.assertFalse(diagnosis(image("ufs_l=1 guard_seq=11"))["data"])
        self.assertFalse(diagnosis(image(sample=9))["data"])
        self.assertFalse(diagnosis(image("guard_seq=12 guard_seq=13"))["data"])
        self.assertFalse(diagnosis(image("guard_seq=12", "old-fault guard_seq=11"))["reason"])
        self.assertIsNone(diagnosis(bytes(4096))["sequence"])
        self.assertIn("未核对", diagnosis(image("phase=3"))["scope"])
        self.assertIn("存储异常", diagnosis(image("data_stage=133 guard_seq=12"))["title"])
        self.assertIn("等待设备枚举", "".join(diagnosis(image("data_stage=133 guard_seq=12"))["notes"]))
        raw = image(reason="ufs-write-refused-boot guard_seq=12")
        self.assertEqual(diagnosis(raw)["reason"], "ufs-write-refused-boot")
        raw = bytearray(raw)
        raw[60] ^= 0x10
        self.assertIsNone(diagnosis(raw)["reason"])

    def test_incomplete_or_untrusted_heartbeat(self):
        raw = bytearray(image())
        raw[9 * 4096 + 8] ^= 1
        self.assertFalse(diagnosis(raw)["data"])
        for size in (image().index(b"\n", 9 * 4096 + 32) - (9 * 4096 + 32), 4096 - 32):
            raw = bytearray(image())
            struct.pack_into("<I", raw, 9 * 4096 + 20, size)
            self.assertFalse(diagnosis(raw)["data"])
        for extra in ("guard_seq=x guard_seq=12", "guard_seq=12 phase=999", "desktop=9", "phase=2\x00"):
            self.assertFalse(diagnosis(image(extra))["data"])
        raw = bytearray(image())
        raw[:64] = boot_guard.encode(boot_guard.BootGuard(sequence=12, boot_bin=255, macos=255))
        self.assertFalse(diagnosis(raw)["data"])

    def test_no_raw_logs_in_html(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "snapshot.bin"
            for data in (image(), bytes(40960)):
                src.write_bytes(data)
                result = subprocess.run([sys.executable, "-X", "utf8", "-B", ROOT/"scripts/read_pad_boot_trace.py",
                                         "--nvram-panic", src, "--output", td], check=True, capture_output=True)
                self.assertEqual(json.loads(result.stdout)["present"], any(data))
                page = (Path(td) / "boot-report.html").read_text(encoding="utf8")
                self.assertNotIn("secret-test-email", page)
                self.assertNotIn("<script", page)
                self.assertIn("启动信号", page)

    def test_read_only_bound_serial_and_exact_size(self):
        with patch("scripts.pad_device_identity.bound_serial", return_value="MOCK_PAD"), \
                patch.object(report.subprocess, "run") as run:
            run.return_value.stdout = bytes(40959)
            with self.assertRaises(ValueError):
                report.read_bound_nvram()
            run.return_value.stdout = image()
            self.assertEqual(report.read_bound_nvram(), image())
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[:4], ["adb", "-s", "MOCK_PAD", "exec-out"])
            self.assertIn("count=10", cmd[-1])
            self.assertNotIn("of=", cmd[-1])

    def test_kernel_clock_and_handoff(self):
        body = (ROOT/"tests/pad_boot_health.cpp").read_text(encoding="utf8")
        body = body.replace("/* GUARD */", extract("PadBootControl.cpp", "int guardRead(", "} // namespace"))
        body = body.replace("/* LID */", extract("PadTouchGpio.inc", "static bool padTouchLidBlocked(", "\n}") + "\n}")
        body = body.replace("/* HEALTH */", extract("PadUfsBootTrace.inc",
                            'extern "C" unsigned opd2404_boot_health_report(', "static void padWriteNvramLiveHeartbeat("))
        self.run_probe(body)

    def test_board_power_and_radio_transitions(self):
        body = (ROOT/"tests/pad_runtime_policies.cpp").read_text(encoding="utf8")
        body = body.replace("/* RATE */", extract("PadA750Dcvs.inc", "static bool padHighRateWindow(", "\n}") + "\n}")
        body = body.replace("/* RETRY */", extract("PadWifiAwdl.cpp", "struct AwdlRetry {", "AwdlRetry gAwdlRetry;"))
        body = body.replace("/* TSF */", extract("PadWifiAwdl.cpp", 'extern "C" void opd2404_ath12k_awdl_tsf(', "\n}") + "\n}")
        body = body.replace("/* WATTS */", extract("PadSvoocProto.h", "static inline uint8_t padVoocAdapterWatts(", "\n}") + "\n}")
        self.run_probe(body)
        self.assertIn("out->adapterRatedWatts = padVoocAdapterWatts(gSc.phy.model);",
                      (ROOT/"package/PadSc8547.cpp").read_text(encoding="utf8"))
        self.assertIn("online && !pump && ratedW == 0u", (ROOT/"package/PadBattery.cpp").read_text(encoding="utf8"))
        self.assertIn("gAwdlRetry.reset()", extract("PadWifiAwdl.cpp", "void opd2404_wifi_awdl_sleep_quiesce(", "\n}"))

    def run_probe(self, body):
        cc = shutil.which("clang++") or shutil.which("g++") or shutil.which("cl")
        if not cc:
            self.skipTest("requires C++17")
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "test.cpp"
            src.write_text(body, encoding="utf8")
            out = Path(td) / "probe.exe"
            if Path(cc).stem == "cl":
                cmd = [cc, "/nologo", "/std:c++17", "/utf-8", "/I" + str(ROOT), src, "/Fe:" + str(out)]
            else:
                cmd = [cc, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", ROOT, src, "-o", out]
            subprocess.run(cmd, cwd=td, check=True)
            subprocess.run([out], cwd=td, check=True, timeout=10)
