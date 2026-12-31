# SPDX-License-Identifier: BSD-2-Clause-Patent
"""回归检查触控固件唤醒、读包和失败重试。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOUCH = ROOT / "package/PadTouchGpio.inc"
CXX = shutil.which("clang++") or shutil.which("g++") or shutil.which("c++")


def resume_block(text: str) -> str:
    start = text.index("if ((resumePending")
    end = text.index("const int online = __atomic_load_n(&padTouchCharger", start)
    return text[start:end]


def normal_modes_source(text: str) -> str:
    end = text.index("static void padRunTouchWire(")
    name_pos = text.index("padTouchNormalModes(nvt_chip &chip, int &appliedPower,")
    start = text.rindex("static ", 0, name_pos)
    return text[start:end]


class TouchWakeRecoveryTests(unittest.TestCase):
    def test_source_has_no_retry_cap_or_starving_continue(self):
        block = resume_block(TOUCH.read_text(encoding="utf-8"))
        self.assertNotIn("failedReloads < 3", block, "resume retries must never be permanently capped")
        self.assertNotIn("IOSleep(50); continue;", block, "resumePending must not starve packet reads")

    def test_source_removes_fixed_500ms_wake_gate(self):
        text = TOUCH.read_text(encoding="utf-8")
        self.assertNotIn("clock_interval_to_deadline(500, kMillisecondScale, &nextReload)", text,
                         "wake must not wait a fixed 500 ms after gop_asleep clears")

    def test_source_fast_bulk_write_keeps_clock_timing_and_sleep_abort(self):
        text = TOUCH.read_text(encoding="utf-8")
        self.assertIn("wire.loading != nullptr && !rx && bytes > 255", text,
                      "barrier removal must be scoped to bulk SRAM writes only")
        self.assertIn("padTouchHalfPeriod(bulk)", text, "SPI clock half period must be unchanged")
        self.assertIn("padTouchResumeLoading", text, "re-sleep abort must guard only resume downloads")

    def test_resume_has_one_deadline_and_restores_event_page_and_irq(self):
        text = TOUCH.read_text(encoding="utf-8")
        block = resume_block(text).split("if (!eventPage)")[0]
        self.assertEqual(block.count("clock_interval_to_deadline("), 1)
        self.assertNotIn("IOSleep", block)
        self.assertNotIn("break;", block)
        self.assertIn("mach_absolute_time() >= nextResume", block)
        self.assertLess(block.index("nvt_set_page"), block.index("memset(scratch"))
        self.assertLess(block.index("padTouchForward(wire, true)"), block.index("if (padDisplayAsleep()) continue"))
        self.assertIn("resumePending && ready && eventPage", block)
        self.assertIn("if (!ready || !eventPage || pendingModes)", block)
        self.assertIn("if (ready && (init || pendingModes)", block)
        self.assertIn("running && !gestureMode", block)
        self.assertIn("asleep || resumePending || failedReloads", text)
        xfer = text.split("static int padTouchXfer(")[1].split("static bool padTouchTakePins")[0]
        self.assertLess(xfer.index("padDisplayAsleep()"), xfer.index("padGpiTransfer"))
        self.assertLess(xfer.index("padGpiTransfer"), xfer.index("bulkWrite"))
        self.assertIn("wire.loading->dl_stage == 4 && timerHz == 19200000", xfer)
        self.assertIn("padTouchPin(wire, 3, true)", xfer)

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_normal_modes_waits_for_a3_and_sends_independently(self):
        text = TOUCH.read_text(encoding="utf-8")
        backoff = text[text.index("static inline uint32_t padTouchResumeBackoffMs"):text.index('extern "C" IOReturn armcpu_spi_share')]
        func = backoff + normal_modes_source(text)
        harness = r"""
#include <cstdint>
#include <cstring>
#include <vector>
#include <cassert>

struct nvt_chip { int unused; };
static uint32_t padTouchModeAcks = 0, padTouchControllerState = 0;
static int padTouchCharger = 1;
static int cmdCalls = 0, readCalls = 0, sawA3ReadCount = 0;
static int cmdCallsBeforeA3 = 0, firstFailIndex = -1;
static std::vector<int> cmdFirstBytes;
static int statusMode = 0; // 0 表示停留在引导阶段，1 表示就绪

static void IOSleep(int) {}
static int nvt_read(nvt_chip *, uint32_t addr, uint8_t *out, size_t) {
    if (addr == 0x125860) {
        ++readCalls;
        *out = (statusMode == 1) ? 0xa3 : 0xa0;
        if (*out >= 0xa3 && *out <= 0xaf) sawA3ReadCount = readCalls;
    }
    return 0;
}
static bool padTouchCommand(nvt_chip &, const uint8_t *bytes, unsigned) {
    int idx = cmdCalls++;
    cmdFirstBytes.push_back(bytes[0]);
    if (sawA3ReadCount == 0) cmdCallsBeforeA3++;
    if (idx == firstFailIndex) return false;
    return true;
}

""" + func + r"""

int main() {
    assert(padTouchResumeBackoffMs(1) == 200 && padTouchResumeBackoffMs(2) == 500);
    assert(padTouchResumeBackoffMs(3) == 1000 && padTouchResumeBackoffMs(4) == 2000);
    assert(padTouchResumeBackoffMs(9999) == 2000);
    nvt_chip chip{};
    // 引导阶段禁止发送模式命令。
    padTouchCharger = 1; statusMode = 0; cmdCalls = 0; readCalls = 0; sawA3ReadCount = 0; cmdCallsBeforeA3 = 0;
    firstFailIndex = -1; cmdFirstBytes.clear(); int appliedPower = 1;
    uint32_t pending = 0;
    assert(!padTouchNormalModes(chip, appliedPower, pending));
    assert(appliedPower == -1 && padTouchModeAcks == 0);
    assert(cmdCalls == 0 && "commands sent before controller reached 0xA3");

    // 首条命令未确认时仍要尝试剩余命令。
    padTouchCharger = 1; statusMode = 1; cmdCalls = 0; readCalls = 0; sawA3ReadCount = 0; cmdCallsBeforeA3 = 0;
    firstFailIndex = 0; cmdFirstBytes.clear();
    assert(padTouchNormalModes(chip, appliedPower, pending) && pending == 1);
    assert(cmdCalls == 7 && "a single NACK skipped subsequent normalModes commands");
    assert(cmdCallsBeforeA3 == 0 && "commands sent before observing 0xA3");
    bool saw7e = false, sawPower = false;
    for (int b : cmdFirstBytes) { if (b == 0x7e) saw7e = true; if (b == 0x53 || b == 0x51) sawPower = true; }
    assert(saw7e && sawPower);
    assert(padTouchModeAcks == 6 && appliedPower == 1);
    // 固件已就绪，连续 NACK 只应重发未完成的那一条。
    for (unsigned round = 0; round < 4; ++round) {
        firstFailIndex = cmdCalls;
        assert(padTouchNormalModes(chip, appliedPower, pending) && pending == 1);
        assert(cmdCalls == firstFailIndex + 1 && cmdFirstBytes.back() == 0x7c);
    }
    assert(padTouchNormalModes(chip, appliedPower, pending) && !pending);
    assert(padTouchModeAcks == 7 && appliedPower == 1);

    // 充电状态未知时只跳过电源命令。
    padTouchCharger = -1; cmdCalls = 0; readCalls = 0; sawA3ReadCount = 0; cmdCallsBeforeA3 = 0;
    firstFailIndex = 0; cmdFirstBytes.clear();
    assert(padTouchNormalModes(chip, appliedPower, pending) && pending == 1);
    assert(cmdCalls == 6);
    firstFailIndex = -1;
    assert(padTouchNormalModes(chip, appliedPower, pending) && !pending && cmdCalls == 7);
    assert(appliedPower == -1 && padTouchModeAcks == 6);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test.cpp"
            exe = Path(tmp) / "test"
            src.write_text(harness, encoding="utf-8")
            subprocess.run([CXX, "-std=c++17", "-Wall", "-Wextra", str(src), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
