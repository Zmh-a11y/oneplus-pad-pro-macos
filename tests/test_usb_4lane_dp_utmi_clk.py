# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for SM8650 4-lane DisplayPort QSCRATCH UTMI-as-PIPE clock fallback."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DP_SRC = (ROOT / "package/PadDp.cpp").read_text(encoding="utf-8")
USB_SRC = (ROOT / "package/PadUsbDwc3.cpp").read_text(encoding="utf-8")
CXX = os.environ.get("CXX", "c++")


def extract_section(source: str, start_marker: str, end_marker: str) -> str:
    a = source.index(start_marker)
    b = source.index(end_marker, a)
    return source[a:b]


class Usb4LaneDpUtmiClkTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which(CXX), "需要 C++17 编译器")
    def test_usb_qmp_4lane_dp_utmi_clock_fallback_and_restore(self):
        utmi_helpers = extract_section(
            USB_SRC,
            "static bool gUtmiPipeSelected = false;",
            "void vbusOverride(",
        )
        set_dp_mode = extract_section(
            USB_SRC,
            'extern "C" void qcom_qmp_set_dp_mode(',
            'extern "C" void qcom_dwc3_orientation(',
        )
        harness = r"""
#include <cassert>
#include <cstdint>
#include <vector>

constexpr uint64_t kQmpPhy = 0x088e8000ULL;
constexpr uint32_t kPadQmpComMode      = 0x0000;
constexpr uint32_t kPadQmpComReset     = 0x0004;
constexpr uint32_t kPadQmpComPower     = 0x0008;
constexpr uint32_t kPadQmpComSwi       = 0x000c;
constexpr uint32_t kPadQmpComTypec     = 0x0010;
constexpr uint32_t kPadQmpComResetOvrd = 0x001c;
constexpr uint32_t kPadQmpStatus       = 0x1c14;

struct DummyMap { void release() {} } gDummyMap;
struct Region { DummyMap *map = nullptr; volatile uint32_t *va = nullptr; };

static uint32_t gScratchMem[16] = {};
static uint32_t gQmpMem[0x3000 / 4] = {};
static uint32_t gGccMem[4] = {};
static uint32_t native_usb_stats[54] = {};
static Region gScratch{&gDummyMap, gScratchMem};
static Region gGcc{&gDummyMap, gGccMem};
static bool gSuperSpeed = true;
static int gOrientation = 0;
static bool gDpPhyActive = false;
static bool gQmpInitShouldSucceed = true;
static int gQmpInitCalls = 0;
static std::vector<uint32_t> gOrderLog;

static bool opd2404_dp_phy_active() { return gDpPhyActive; }
static void barrier() {
    static uint32_t lastScratch = 0, lastComMode = 0;
    if (gScratchMem[2] != lastScratch) {
        lastScratch = gScratchMem[2];
        if ((lastScratch & 0x109u) == 0x9u) gOrderLog.push_back(1u);
        if ((lastScratch & 0x109u) == 0x0u) gOrderLog.push_back(2u);
    }
    if (gQmpMem[0] != lastComMode) {
        lastComMode = gQmpMem[0];
        gOrderLog.push_back(0x100u | lastComMode);
    }
}
static void IOSleep(unsigned) {}
static bool mapRegion(Region &r, uint64_t pa, uint64_t) {
    assert(pa == kQmpPhy);
    r.map = &gDummyMap;
    r.va = gQmpMem;
    return true;
}
struct IOLock { int held = 0; };
static IOLock gFakeQmpLock;
static IOLock *IOLockAlloc() { return &gFakeQmpLock; }
static void IOLockFree(IOLock *) {}
static void IOLockLock(IOLock *l) { assert(l->held == 0); l->held = 1; }
static void IOLockUnlock(IOLock *l) { assert(l->held == 1); l->held = 0; }
static bool qmpInitLocked(bool, bool) {
    ++gQmpInitCalls;
    return gQmpInitShouldSucceed;
}
""" + utmi_helpers + set_dp_mode + r"""
int main() {
    gUsbClocksReady = true;
    // 1. 2-lane DP + USB3 (fourLane=false): must keep PIPE clock (no UTMI fallback) and sync orientation cache.
    gDpPhyActive = true;
    qcom_qmp_set_dp_mode(true, false, true);
    assert(!gUtmiPipeSelected);
    assert((gScratchMem[2] & 0x109u) == 0u);
    assert(gQmpMem[kPadQmpComMode / 4] == 3u);
    assert(native_usb_stats[34] == 1u);

    // 1b. Unplugging 2-lane DP (no UTMI fallback active) invalidates orientation cache to sentinel 3.
    gDpPhyActive = false;
    qcom_qmp_set_dp_mode(false, false, false);
    assert(native_usb_stats[34] == 3u);
    gDpPhyActive = true;

    // 2. 4-lane DP (Pin C/E, fourLane=true): MUST switch QSCRATCH to UTMI BEFORE setting COM_MODE=2 and clear gSuperSpeed!
    gOrderLog.clear();
    qcom_qmp_set_dp_mode(true, true, false);
    assert(gUtmiPipeSelected);
    assert(!gSuperSpeed);
    assert(native_usb_stats[34] == 0u);
    assert((gScratchMem[2] & 0x109u) == 0x9u);
    assert(gQmpMem[kPadQmpComMode / 4] == 2u);
    assert(gOrderLog.size() >= 2 && gOrderLog[0] == 1u && gOrderLog[1] == (0x100u | 2u));

    // 2b. Switch 4-lane DP -> 2-lane DP+USB3 when USB3 PCS reinit fails: MUST stay on UTMI clock!
    gQmpInitShouldSucceed = false;
    qcom_qmp_set_dp_mode(true, false, false);
    assert(gQmpInitCalls == 1);
    assert(!gSuperSpeed);
    assert(gUtmiPipeSelected);
    assert((gScratchMem[2] & 0x109u) == 0x9u);

    // 2c. Switch back to 4-lane DP then 2-lane DP+USB3 when pre-reinit PHYSTATUS bit 6 is STILL HIGH:
    // qmpInitLocked() succeeds -> must refresh usb3Ready and restore PIPE clock!
    qcom_qmp_set_dp_mode(true, true, false);
    gQmpMem[kPadQmpStatus / 4] = (1u << 6);
    gQmpInitShouldSucceed = true;
    qcom_qmp_set_dp_mode(true, false, false);
    assert(gQmpInitCalls == 2);
    assert(gSuperSpeed);
    assert(!gUtmiPipeSelected);
    assert((gScratchMem[2] & 0x109u) == 0u);
    gQmpMem[kPadQmpStatus / 4] = 0u;

    // Enter 4-lane DP again to verify unplug restore paths.
    qcom_qmp_set_dp_mode(true, true, false);
    assert(gUtmiPipeSelected && !gSuperSpeed);

    // 3. Unplug 4-lane DP when qmpInit fails: must stay safely on UTMI clock (never switch to dead PIPE).
    gDpPhyActive = false;
    gQmpInitShouldSucceed = false;
    qcom_qmp_set_dp_mode(false, false, false);
    assert(gQmpInitCalls == 3);
    assert(!gSuperSpeed);
    assert(gUtmiPipeSelected);
    assert((gScratchMem[2] & 0x109u) == 0x9u);

    // 4. Unplug 4-lane DP when qmpInit succeeds: restores COM_MODE=1 and switches QSCRATCH back to PIPE!
    gQmpInitShouldSucceed = true;
    qcom_qmp_set_dp_mode(false, false, false);
    assert(gQmpInitCalls == 4);
    assert(gSuperSpeed);
    assert(!gUtmiPipeSelected);
    assert((gScratchMem[2] & 0x109u) == 0u);
    assert(gFakeQmpLock.held == 0);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "usb_utmi_test"
            subprocess.run(
                [CXX, "-std=c++17", "-Wall", "-Wextra", "-Wno-address", "-Werror",
                 "-x", "c++", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], cwd=td, check=True, timeout=5)

    def test_dp_teardown_restores_qmp_usb_mode(self):
        ensure_fn = extract_section(DP_SRC, "void phyEnsureComDpMode(", "bool phyAuxInit(")
        teardown_fn = extract_section(DP_SRC, "void dpTeardownLocked()", "void dpBringUpLocked(")
        active_fn = extract_section(DP_SRC, "bool opd2404_dp_phy_active(", "uint32_t opd2404_dp_dpu_frame_count(")
        self.assertIn("__atomic_store_n(&gDp.phyComDpMode, true, __ATOMIC_RELEASE);", ensure_fn)
        self.assertIn("__atomic_store_n(&gDp.phyAuxReady, false, __ATOMIC_RELEASE);", teardown_fn)
        self.assertIn("qcom_qmp_set_dp_mode(false, false, false);", teardown_fn)
        self.assertIn("__atomic_load_n(&gDp.phyComDpMode, __ATOMIC_ACQUIRE)", active_fn)


if __name__ == "__main__":
    unittest.main()
