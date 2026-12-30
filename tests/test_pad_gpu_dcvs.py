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
        classify = cpu[cpu.index("            const bool desktopUiPressure ="):cpu.index("        const bool framing =")]
        warm = cpu[cpu.index("        const bool warmUiGpu ="):cpu.index("        const bool lpmActive =")]
        harness = r"""
#include <cassert>
#include <cstdint>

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
            subprocess.run([CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-x", "c++", "-", "-o", str(exe)],
                           input=harness, text=True, check=True)
            subprocess.run([str(exe)], check=True)
