# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2404 A750 frequency selection and CPU workload classification."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CXX = shutil.which("c++") or shutil.which("clang++") or shutil.which("g++")


class GpuDcvsTests(unittest.TestCase):
    def test_dcvs_uses_the_current_gmu_profile(self):
        # Run the actual staging step without constructing a full XNU tree.
        recipe = (ROOT / "scripts/build_pad_source_storage.py").read_text(encoding="utf-8")
        start = recipe.index('    shutil.copyfile(device / "package/PadA750Dcvs.inc"')
        stop = recipe.index('    shutil.copyfile(device / "package/PadA750JobPhases.inc"', start)
        stage = textwrap.dedent(recipe[start:stop])
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            generated = tree / "build/opd2404-a750-dma"
            generated.mkdir(parents=True)
            view = tree / "build/opd2404-direct-ufs/ShengUfs"
            view.mkdir(parents=True)
            header = "PadA750DcvsSource.h"
            packaged = (ROOT / "package" / header).read_text(encoding="utf-8")

            def stage_profile(enabled):
                with patch.dict(os.environ, UNIXNU_PAD_A750_GMU_FIRMWARE=str(int(enabled))):
                    exec(stage, dict(tree=tree, device=ROOT, ufs_source=view, os=os, shutil=shutil))
                # Quoted includes search the .inc directory before -I package and -I generated.
                self.assertIn(f'#include "{header}"', (view / "PadA750Dcvs.inc").read_text(encoding="utf-8"))
                return (view / header).read_text(encoding="utf-8") if (view / header).exists() else packaged

            for peak in (834, 903):
                profile = f"static constexpr unsigned padGpuMHz[] = {{0, 231, {peak}}};\n"
                (generated / header).write_text(profile)
                self.assertEqual(stage_profile(True), profile)
            (generated / header).unlink()
            with self.assertRaises(FileNotFoundError):
                stage_profile(True)
            self.assertEqual(stage_profile(False), packaged)

    @unittest.skipUnless(CXX, "requires a C++17 compiler")
    def test_stopped_dcvs_cannot_renew_gaming(self):
        cpu = (ROOT / "package/PadCpuFreq.cpp").read_text(encoding="utf-8")
        sample = cpu[cpu.index("        const bool gpuSampleValid ="):cpu.index("        const uint32_t curBeforeMiss =")]
        classify = cpu[cpu.index("            const bool desktopUiPressure ="):cpu.index("        const bool activeGaming =")]
        warm = cpu[cpu.index("        const bool warmUiGpu ="):cpu.index("        const bool lpmActive =")]
        harness = r"""
#include <cassert>
#include <cstdint>
#include "package/PadCpuFreqPolicy.h"

// Model the two weak imports and continuous submissions at an 8 ms poll interval.
#define opd2404_gpu_busy_pct (*busy)
#define native_gpu_dcvs (*worker)
struct Policy {
    uint64_t t = 0, gameEnd = 0, subWinNs = 0, coolGpuNs = 0;
    uint64_t sustainedHighGpuNs = 0, sustainedGpuNs = 0;
    uint32_t subWinCount = 0;
    bool gaming = false, warmUi = false;
    void tick(uint32_t *busy, uint32_t (*worker)[1], uint32_t displayLatchHz, bool framing = true) {
        constexpr uint64_t ns = 8000000, gameHoldAbs = 600000000;
        const bool highRefreshUi = true;
        t += ns;
        const uint64_t frameEnd = t + ns;
        ++subWinCount;
        subWinNs += ns;
""" + sample + """
        {
""" + classify + """
        const bool activeGaming = t < gameEnd;
""" + warm + r"""
        gaming = activeGaming;
        warmUi = warmUiGpu;
    }
};
int main() {
    uint32_t busy = 87, worker[] = {1};
    Policy p;
    for (int i = 0; i < 200; ++i) p.tick(&busy, &worker, 120);
    assert(p.gaming);
    worker[0] = 0;
    for (int i = 0; i < 75; ++i) p.tick(&busy, &worker, 120);
    assert(!p.gaming && p.warmUi && busy == 87);
    worker[0] = 1;
    Policy missingBusy, missingWorker;
    for (int i = 0; i < 300; ++i) {
        missingBusy.tick(nullptr, &worker, 60);
        missingWorker.tick(&busy, nullptr, 60);
    }
    assert(!missingBusy.gaming && missingBusy.warmUi);
    assert(!missingWorker.gaming && missingWorker.warmUi);
    missingWorker.tick(&busy, nullptr, 60, false);
    assert(!missingWorker.warmUi);
    busy = 70;
    Policy game, desktop;
    for (int i = 0; i < 300; ++i) {
        game.tick(&busy, &worker, 60);
        desktop.tick(&busy, &worker, 120);
    }
    assert(game.gaming && !desktop.gaming && desktop.warmUi);
    busy = 0;
    desktop.tick(&busy, &worker, 120);
    assert(!desktop.warmUi);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "policy"
            subprocess.run([CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT), "-x", "c++", "-", "-o", str(exe)],
                           input=harness, text=True, check=True)
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "requires a C++17 compiler")
    def test_screen_off_submissions_and_cpu_ddr_vote(self):
        cpu = (ROOT / "package/PadCpuFreq.cpp").read_text(encoding="utf-8")
        dp = (ROOT / "package/PadDp.cpp").read_text(encoding="utf-8")
        dp_start = dp.index("bool opd2404_dp_quiet_for_ddr(")
        quiet = dp[dp_start:dp.index("\n}", dp_start) + 2]
        submits = cpu[cpu.index("        const bool highRefreshUi ="):cpu.index("        const bool lpmMode =")]
        classify = cpu[cpu.index("        const auto quietOutputs ="):cpu.index("        __atomic_store_n(&gObsActiveGaming,")]
        ui = cpu[cpu.index("        // Instant 1st-tick boost"):cpu.index("        __atomic_store_n(&gObsUiBoost,")]
        vote = cpu[cpu.index("            if (gDdr.ready) {"):cpu.index("                if (wantDdr > gDdr.curLevel)")]
        harness = r"""
#include <cassert>
#include <cstdint>
#include "package/PadCpuFreqPolicy.h"

struct IOLock { bool held = false; } lock;
IOLock *gDdrDpLock = &lock;
bool IOLockTryLock(IOLock *p) { if (p->held) return false; p->held = true; return true; }
void IOLockUnlock(IOLock *p) { assert(p->held); p->held = false; }
struct {
    bool altHpd, dirty, ctrlCmd, phyAuxReady, phyPowered, trained, wcdLastOri, dpuActive, dpuRestarting;
} gDp;
""" + quiet + r"""

// Model the weak imports and one 37 ms tick closing a 250 ms submit window.
struct Probe {
    uint64_t value = 1;
    bool present = true;
    bool operator&() const { return present; }
    uint64_t operator()() const { assert(present); return value; }
};
auto dpQuiet = &opd2404_dp_quiet_for_ddr;
#define opd2404_dp_quiet_for_ddr (*dpQuiet)
#define native_adreno_method_stats (*statsPtr)
struct Tick {
    Probe opd2404_gop_asleep, opd2404_dpu_collapsed, opd2404_display_last_input_abs{0};
    Probe opd2404_display_cadence, opd2404_direct_latches;
    bool dispAsleep = true, gpuSampleValid = true, demand = true, hotplug = false;
    bool humanInputBoost = false, storageIowaitBoost = false, lpmActive = false;
    uint32_t gCpuDemand = 0, gpuBusyPct = 2, jobs = 1, subWinCount = 0, latchDelta = 0;
    uint64_t gameEnd = 0, busPBusy = 840, sumBusyEwma[4] = {0, 0, 0, 280};
    void check(bool expectedFrame, unsigned expectedLevel) {
        uint32_t stats[22][4] = {};
        stats[5][0] = jobs;
        auto statsPtr = &stats;
        uint32_t submits = 0, recent = 0, displayLatchHz = 0, beforeMissDelta = 0, untilMissDelta = 0;
        uint64_t subWinNs = 213000000, frameEnd = 0, uiBoostEnd = 0;
        uint64_t sustainedHighGpuNs = 0, sustainedGpuNs = 0, coolGpuNs = 0;
        const uint64_t t = 1000, ns = 37000000, frameAbs = 300, gameHoldAbs = 600, uiBoostHoldAbs = 400;
        const int activePanelHz = 120, autoPanelHz = 0;
        const uint64_t busy[] = {0, 0, 0, 280}, ewmaBusy[] = {0, 0, 0, 280};
        const unsigned kDdrLevels = 10, maxPBusy = 280;
        const int maxCpuTempMc = 43000, domTempMc[] = {0, 0, 0, 43000};
        const bool heavyCpuGaming = false, gpuSaturated = false, ecoMode = false;
        const bool warmUiGpu = false, perfBoost = false, bootBoost = false;
        struct { bool ready; } gDdr{true};
""" + submits + classify + ui + r"""
        assert(framing == expectedFrame && subWinCount == 0);
        if (hotplug) gDp.dirty = true;
""" + vote + r"""
                assert(wantDdr == expectedLevel);
            }
        gDp.dirty = false;
    }
};
int main() {
    Tick{}.check(false, 2); // One busy core, not three equally busy siblings.
    Tick all; all.sumBusyEwma[3] = 840; all.check(false, 9);
    all.lpmActive = true; all.check(false, 4);
    Tick display; display.dispAsleep = false; display.check(true, 9);
    Tick wake; wake.opd2404_gop_asleep.value = 0; wake.check(true, 9);
    Tick missing; missing.opd2404_dpu_collapsed.present = false; missing.check(true, 9);
    Tick pending; pending.gCpuDemand = 1; pending.check(true, 9);
    Tick latch; latch.latchDelta = 1; latch.check(true, 9);
    Tick game; game.gameEnd = 1001; game.check(true, 4);
    Tick input; input.opd2404_display_last_input_abs.value = 601; input.check(true, 9);
    input.opd2404_display_last_input_abs.value = 600; input.check(false, 2);
    Tick io; io.storageIowaitBoost = true; io.busPBusy = 0; io.check(true, 3);
    Tick human; human.humanInputBoost = true; human.busPBusy = 0; human.check(true, 3);
    Tick gpu; gpu.gpuBusyPct = 0; gpu.check(true, 9);
    gpu.gpuBusyPct = 10; gpu.check(true, 9);
    gpu.gpuBusyPct = 9; gpu.check(false, 2);
    gpu.gpuSampleValid = false; gpu.check(true, 9);
    Tick burst; burst.jobs = 4; burst.subWinCount = 12; burst.check(false, 2);
    burst.subWinCount = 13; burst.check(true, 9);
    burst.jobs = 5; burst.check(true, 9);
    burst.jobs = 0; burst.check(true, 9); // Demand alone.
    lock.held = true; Tick{}.check(true, 9); assert(lock.held); lock.held = false;
    gDp.altHpd = true; Tick{}.check(true, 9); gDp.altHpd = false;
    Tick plug; plug.hotplug = true; plug.check(false, 9);
    assert(!lock.held);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "screen-off"
            subprocess.run([CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT), "-x", "c++", "-", "-o", str(exe)],
                           input=harness, text=True, check=True)
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "requires a C++17 compiler")
    def test_high_refresh_fence_miss_policy(self):
        harness = r"""
#include <cassert>
#include "package/PadA750DcvsPolicy.h"

int main() {
    using pad_a750::highRefreshFenceMissTarget;
    // 60 Hz、高温 (>=75C)、低电量/节能模式或无 fenceMiss 时不触发高刷提频
    assert(highRefreshFenceMissTarget(60, 480, false, 6, 12, 1, 2, 0, 25) == 0u);
    assert(highRefreshFenceMissTarget(144, 750, false, 6, 12, 1, 2, 0, 25) == 0u);
    assert(highRefreshFenceMissTarget(144, 480, true, 6, 12, 1, 2, 0, 25) == 0u);
    assert(highRefreshFenceMissTarget(144, 480, false, 6, 12, 0, 0, 0, 25) == 0u);
    // 90/120/144 Hz 凉机首次 fenceMiss 立即拉升至 9 档（734 MHz）
    assert(highRefreshFenceMissTarget(90, 520, false, 6, 12, 1, 1, 0, 18) == 9u);
    assert(highRefreshFenceMissTarget(144, 520, false, 6, 12, 1, 1, 0, 18) == 9u);
    assert(highRefreshFenceMissTarget(120, 520, false, 6, 12, 0, 1, 0, 18) == 9u);
    // 连续 fenceMiss 先平滑升至 10 档；无新丢帧（fenceMissDelta==0）严禁凭旧计数直接飙 12 档
    assert(highRefreshFenceMissTarget(144, 520, false, 8, 12, 1, 2, 0, 25) == 10u);
    assert(highRefreshFenceMissTarget(144, 520, false, 10, 12, 0, 3, 0, 25) == 10u);
    assert(highRefreshFenceMissTarget(144, 520, false, 9, 12, 1, 3, 0, 15) == 10u);
    // 已在 >=10 档且当前 tick 仍有新丢帧（fenceMissDelta>=1）才继续升至顶频（12 档 903 MHz）
    assert(highRefreshFenceMissTarget(144, 520, false, 10, 12, 1, 2, 0, 25) == 12u);
    assert(highRefreshFenceMissTarget(144, 520, false, 10, 12, 1, 3, 0, 15) == 12u);
    // 受 ceiling 钳制不越界
    assert(highRefreshFenceMissTarget(144, 520, false, 6, 8, 1, 3, 1, 30) == 8u);
    return 0;
}
"""
        dcvs_src = (ROOT / "package/PadA750Dcvs.inc").read_text(encoding="utf-8")
        self.assertIn("const bool ceilingExpanded = (ceiling < effTopLevel);", dcvs_src)
        self.assertIn("pad_a750::highRefreshFenceMissTarget(", dcvs_src)
        self.assertIn("if (hrTarget > 0u && fenceMissDelta >= 1u)", dcvs_src)
        self.assertIn("now < hrFenceHold10Until", dcvs_src)
        self.assertIn("now < hrFenceHold8Until", dcvs_src)
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "hr-dcvs"
            subprocess.run([CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT), "-x", "c++", "-", "-o", str(exe)],
                           input=harness, text=True, check=True)
            subprocess.run([str(exe)], check=True)
