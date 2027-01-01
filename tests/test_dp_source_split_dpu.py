# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for SM8650 4K DP Source-Split DPU pipeline and external UBWC safety."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DP_SRC = (ROOT / "package/PadDp.cpp").read_text(encoding="utf-8")
EXT_SRC = (ROOT / "package/PadExternalDisplay.cpp").read_text(encoding="utf-8")
CXX = os.environ.get("CXX", "c++")


def extract_section(source: str, start_marker: str, end_marker: str) -> str:
    a = source.index(start_marker)
    b = source.index(end_marker, a)
    return source[a:b]


class DpSourceSplitDpuTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which(CXX), "需要 C++17 编译器")
    def test_dp_dpu_source_split_stop_and_cleanup_flush(self):
        dp_dpu_code = extract_section(
            DP_SRC,
            "void dpDpuProgramSspp(",
            "bool dpDpuStartTestBarsLocked()",
        )
        harness = r"""
#include <cassert>
#include <cstdint>
#include <unordered_map>
#include <vector>
#include "PadDpuColor.h"

struct PadDpTiming {
    uint32_t pixelClockKhz;
    uint16_t hActive, hBlank, hFrontPorch, hSyncWidth;
    uint16_t vActive, vBlank, vFrontPorch, vSyncWidth;
    uint8_t refreshHz, hSyncNeg, vSyncNeg, preferred;
};

constexpr uint32_t kDpuVig0     = 0x05000u;
constexpr uint32_t kDpuCtl1     = 0x17000u;
constexpr uint32_t kDpuDma4     = 0x2d000u;
constexpr uint32_t kDpuDma5     = 0x2f000u;
constexpr uint32_t kDpuIntf0    = 0x35000u;
constexpr uint32_t kDpuLm4      = 0x49000u;
constexpr uint32_t kDpuLm5      = 0x4a000u;
constexpr uint32_t kDpuMerge3d2 = 0x51000u;
constexpr uint32_t kDpuPp4      = 0x6e000u;
constexpr uint32_t kDpuPp5      = 0x6f000u;
constexpr uint32_t kDpStateCtrl     = 0x008u;
constexpr uint32_t kDpMainlinkReady = 0x040u;
constexpr uint32_t OPD2404_DPU_CLIENT_DP = 1u << 1;

struct RegWrite { uint32_t bank; uint32_t off; uint32_t val; };
static std::unordered_map<uint32_t, uint32_t> gMdssRegs, gLinkRegs;
static std::vector<RegWrite> gWrites;

static bool gBusLive = true;
static bool gPowerRefResult = true;
static bool gConcurrentLift = false;
static uint32_t gLiftGen = 0;
static bool gAutoClearDetachFlush = true;
static int gSmmuRearmCalls = 0, gVbifInitCalls = 0, gQosInvCalls = 0;
static int gPerfCalls = 0, gRmAcqCalls = 0, gRmRelCalls = 0, gAudioPrepCalls = 0;
static unsigned gLastPerfLayers = 0;
static bool gLastPerfDpActive = false;
static uint32_t gLastQosPipe[10] = {};
static bool gLastQosUbwc[10] = {};

static uint32_t rd32(uintptr_t base, uint32_t off) {
    auto &m = (base == 1u) ? gMdssRegs : gLinkRegs;
    auto it = m.find(off);
    return it != m.end() ? it->second : 0u;
}

static void wr32(uintptr_t base, uint32_t off, uint32_t val) {
    gWrites.push_back({static_cast<uint32_t>(base), off, val});
    auto &m = (base == 1u) ? gMdssRegs : gLinkRegs;
    m[off] = val;
    if (base == 1u && off == kDpuCtl1 + 0x018u && gAutoClearDetachFlush &&
        gMdssRegs[kDpuIntf0 + 0x000u] != 0u) {
        // Hardware VSYNC latches and clears CTL_FLUSH while INTF_0 is still running.
        m[off] = 0u;
    }
}

static void IODelay(unsigned) {}
static void IOSleep(unsigned) {}
static bool waitMask(uintptr_t base, uint32_t off, uint32_t mask, uint32_t expect, unsigned, unsigned) {
    return (rd32(base, off) & mask) == expect;
}

struct Region { uintptr_t va = 0; };
struct DpState {
    Region mdss{1u}, dpLink{2u};
    bool trained = true, linkClkOn = true, pixelClkOn = true, mainlinkReady = true;
    uint32_t mainlinkReadyRaw = 1u;
    uint32_t linkRateKhz = 540000u;
    uint8_t linkLanes = 4u, altOri = 0u;
    uint8_t dpcd[16] = {0x12, 0x14, 0xc4};
    bool dpcdOk = true;
    bool dpuActive = false, dpuRestarting = false, dpuDual = false, dpuNeedDualCleanup = false;
    uint32_t dpuWidth = 0, dpuHeight = 0, dpuIova = 0, dpuStride = 0, dpuFlips = 0;
    bool audioEnabled = false;
    uint32_t audioChannels = 2u;
} gDp;

static bool ensureMapped() { return true; }
static bool dpDpuEnsureMapped() { return true; }
static uint32_t bwCodeToLinkRate(uint8_t c) { return c == 0x14 ? 540000u : 270000u; }
static uint32_t chooseLinkRateForMode(const PadDpTiming &, uint8_t, uint32_t maxRate) { return maxRate; }
static bool dpTrainAt(uint32_t rate, uint8_t lanes, bool) {
    gDp.linkRateKhz = rate;
    gDp.linkLanes = lanes;
    gDp.trained = true;
    return true;
}
static void dpProgramStream(const PadDpTiming &, bool, bool = true) { gDp.pixelClkOn = true; }
static bool dpAudioPrepareLocked(uint32_t) { ++gAudioPrepCalls; return true; }
static void opd2404_ext_vblank_enable(bool) {}
static bool opd2404_dpu_bus_live() { return gBusLive; }
static uint32_t opd2404_dpu_lift_gen() { return gLiftGen; }
static bool opd2404_dpu_power_ref(uint32_t, bool on) {
    if (on && !gPowerRefResult) return false;
    if (on && (!gBusLive || gConcurrentLift)) {
        gBusLive = true;
        gConcurrentLift = false;
        ++gLiftGen;
    }
    return true;
}
static bool native_ufs_dpu_smmu_rearm() { ++gSmmuRearmCalls; return true; }
static bool opd2404_dpu_vbif_init() { ++gVbifInitCalls; return true; }
static void opd2404_dpu_invalidate_qos_cache() { ++gQosInvCalls; }
static void opd2404_dpu_update_perf(unsigned, unsigned layers, bool, bool, bool dpActive, bool) {
    ++gPerfCalls;
    gLastPerfLayers = layers;
    gLastPerfDpActive = dpActive;
}
static bool opd2404_dpu_rm_acquire_dp() { ++gRmAcqCalls; return true; }
static void opd2404_dpu_rm_release_dp() { ++gRmRelCalls; }
static void opd2404_dpu_setup_pipe_qos(unsigned pipeIdx, bool isUbwc, bool, bool, bool) {
    assert(pipeIdx < 10u);
    gLastQosPipe[pipeIdx]++;
    gLastQosUbwc[pipeIdx] = isUbwc;
}
""" + dp_dpu_code + r"""
static int findWrite(uint32_t off, uint32_t val, int after = 0) {
    for (int i = after; i < static_cast<int>(gWrites.size()); ++i) {
        if (gWrites[i].bank == 1u && gWrites[i].off == off && gWrites[i].val == val) return i;
    }
    return -1;
}

static size_t mdssWriteCount() {
    size_t n = 0;
    for (const auto &w : gWrites) {
        if (w.bank == 1u) ++n;
    }
    return n;
}

int main() {
    const PadDpTiming mode1440{241500, 2560, 160, 48, 32, 1440, 41, 3, 5, 60, 0, 0, 0};
    const PadDpTiming mode4k{533250, 3840, 160, 48, 32, 2160, 62, 3, 5, 60, 0, 0, 1};
    const PadDpTiming modeOdd{148500, 1921, 280, 88, 44, 1080, 45, 4, 5, 60, 0, 0, 0};
    const PadDpTiming modeHuge{533250, 5122, 160, 48, 32, 2160, 62, 3, 5, 60, 0, 0, 0};

    // Seed VIG0 with UBWC CDP=0xf and UBWC fetch bits to prove dpDpuProgramSspp never copies QoS/CDP from VIG0.
    gMdssRegs[kDpuVig0 + 0x048u] = 0x87u | (3u << 18);
    gMdssRegs[kDpuVig0 + 0x060u] = 0xdead0001u;
    gMdssRegs[kDpuVig0 + 0x134u] = 0xfu;
    gMdssRegs[kDpuVig0 + 0x330u] = 0u; // simulate zeroed VIG0 CLK_CTRL -> must fall back to 0x4
    gLinkRegs[kDpMainlinkReady] = 1u;

    // 1. Odd width & width > 5120 must be rejected cleanly before touching DPU or DP link.
    assert(!dpDpuStartLocked(modeOdd, 0x30000000u, 7680u, false));
    assert(!dpDpuStartLocked(modeHuge, 0x30000000u, 20488u, false));
    assert(gWrites.empty());

    // 2. Power ref failure must abort without touching DPU MMIO (bank 1).
    gPowerRefResult = false;
    assert(!dpDpuStartLocked(mode1440, 0x30000000u, 10240u, false));
    assert(mdssWriteCount() == 0u);
    gPowerRefResult = true;

    // 3. Cold boot straight into dual=0 (2560x1440) after MDSS deep sleep:
    //    must rearm SMMU/VBIF/QoS and NOT flush MERGE_3D_2/LM_5/DMA5 (no CTL_FLUSH[23] stuck risk).
    gBusLive = false;
    gDp.dpuNeedDualCleanup = true;
    gWrites.clear();
    assert(dpDpuStartLocked(mode1440, 0x30000000u, 10240u, false));
    assert(gSmmuRearmCalls == 1 && gVbifInitCalls == 1 && gQosInvCalls == 1);
    assert(gPerfCalls == 1 && gLastPerfLayers == 1u && gLastPerfDpActive);
    assert(gMdssRegs[kDpuDma4 + 0x010u] == 0u);
    assert(gMdssRegs[kDpuDma4 + 0x048u] == 0x87u);
    assert(gMdssRegs[kDpuDma4 + 0x330u] == 0x4u);
    assert(gMdssRegs[kDpuDma4 + 0x060u] == 0u);
    assert(gMdssRegs[kDpuDma4 + 0x134u] == 0u);
    assert(gMdssRegs[kDpuDma4 + 0x108u] == ((1440u << 16) | 2560u));
    assert(gMdssRegs[kDpuCtl1 + 0x0c8u] == 2u);
    assert(gMdssRegs[kDpuCtl1 + 0x0ccu] == 0u);
    assert(gMdssRegs[kDpuCtl1 + 0x100u] == 0u);
    const uint32_t expectedColdFlush = (1u << 13) | (1u << 10) | (1u << 31) | (1u << 30) | (1u << 17);
    assert(findWrite(kDpuCtl1 + 0x018u, expectedColdFlush) >= 0);

    // 4. Switch to 4K 3840x2160 (dual=1) with DP audio enabled:
    //    verify SM8650 Source-Split registers AND audio restore after link retrain.
    gDp.audioEnabled = true;
    gWrites.clear();
    assert(dpDpuStartLocked(mode4k, 0x30000000u, 15360u, false));
    assert(gDp.dpuDual);
    assert(gLastPerfLayers == 2u && gLastPerfDpActive);
    assert(gAudioPrepCalls == 1);
    assert(gMdssRegs[kDpuDma4 + 0x010u] == 0u);
    assert(gMdssRegs[kDpuDma5 + 0x010u] == 1920u);
    assert(gMdssRegs[kDpuLm5 + 0x000u] == (1u << 31));
    assert(gMdssRegs[kDpuCtl1 + 0x0c8u] == 0x22u);
    assert(gMdssRegs[kDpuCtl1 + 0x0ccu] == 0x22u);
    assert(gMdssRegs[kDpuMerge3d2 + 0x000u] == 0u);
    assert(gMdssRegs[kDpuMerge3d2 + 0x004u] == 3u);
    assert(gMdssRegs[kDpuCtl1 + 0x0e4u] == (1u << 2));
    assert(gMdssRegs[kDpuCtl1 + 0x100u] == (1u << 2));
    const uint32_t expectedDualFlush = expectedColdFlush | (1u << 14) | (1u << 20) | (1u << 23);
    assert(findWrite(kDpuCtl1 + 0x018u, expectedDualFlush) >= 0);

    // 5. Flip in dual=1 with hFlip=1 and solidBlack=1:
    //    verify OUT_XY stays 0/1920, hFlip swaps sx cleanly, solidBlack disables UBWC.
    assert(dpDpuFlipLocked(0x34000000u, 15360u, 3840u, 2160u, false, 0x42475241u, 0u, false, 0u, 0u, 0u, 1u));
    assert(gMdssRegs[kDpuDma4 + 0x008u] == 1920u && gMdssRegs[kDpuDma4 + 0x010u] == 0u);
    assert(gMdssRegs[kDpuDma5 + 0x008u] == 0u && gMdssRegs[kDpuDma5 + 0x010u] == 1920u);
    assert(dpDpuFlipLocked(0x34000000u, 15360u, 3840u, 2160u, true, 0x42475241u, 0u, true, 4096u, 256u, 0u, 1u));
    assert(gMdssRegs[kDpuDma4 + 0x038u] == 0x80400000u);
    assert(gMdssRegs[kDpuDma4 + 0x048u] == 0x87u);
    assert(!gLastQosUbwc[8] && !gLastQosUbwc[9]);

    // 6. Stop dual=1 -> verify two-phase detach flushes BEFORE stopping INTF_0,
    //    then transition back to dual=0 (2560x1440) -> verify cleanupDual clears LM_5 and flushes MERGE_3D_2!
    gWrites.clear();
    dpDpuStopLocked();
    const uint32_t detachFlush = (1u << 13) | (1u << 10) | (1u << 17) | (1u << 14) | (1u << 20);
    const int idxDetach = findWrite(kDpuCtl1 + 0x018u, detachFlush);
    const int idxIntfOff = findWrite(kDpuIntf0 + 0x000u, 0u);
    assert(idxDetach >= 0 && idxIntfOff > idxDetach);
    assert(gDp.dpuNeedDualCleanup);
    assert(gMdssRegs[kDpuLm5 + 0x000u] == 0u);
    assert(gMdssRegs[kDpuMerge3d2 + 0x004u] == 0u);

    gWrites.clear();
    assert(dpDpuStartLocked(mode1440, 0x30000000u, 10240u, false));
    assert(!gDp.dpuDual);
    assert(!gDp.dpuNeedDualCleanup);
    assert(gMdssRegs[kDpuLm5 + 0x000u] == 0u);
    assert(gMdssRegs[kDpuMerge3d2 + 0x004u] == 0u);
    assert(gMdssRegs[kDpuCtl1 + 0x100u] == (1u << 2));
    assert(findWrite(kDpuCtl1 + 0x018u, expectedDualFlush) >= 0);

    // 7. Subsequent dual=0 -> dual=0 switch no longer triggers cleanupDual.
    gWrites.clear();
    assert(dpDpuStartLocked(mode1440, 0x30000000u, 10240u, false));
    assert(gMdssRegs[kDpuCtl1 + 0x100u] == 0u);
    assert(findWrite(kDpuCtl1 + 0x018u, expectedColdFlush) >= 0);

    // 8. Mode-switch failure leaves gDp.trained=false while dpuRestarting=true: rollback MUST retrain and recover!
    dpDpuStopLocked();
    gDp.dpuRestarting = true;
    gDp.trained = false;
    assert(dpDpuStartLocked(mode1440, 0x30000000u, 10240u, false));
    assert(gDp.trained && gDp.dpuActive);

    // 9. Concurrent MDSS collapse/lift between bus_live() and power_ref() detected via lift_gen -> rearm SMMU/VBIF!
    gBusLive = true;
    gConcurrentLift = true;
    const int rearmBefore = gSmmuRearmCalls;
    const int vbifBefore = gVbifInitCalls;
    const int qosBefore = gQosInvCalls;
    assert(dpDpuStartLocked(mode1440, 0x30000000u, 10240u, false));
    assert(gSmmuRearmCalls == rearmBefore + 1);
    assert(gVbifInitCalls == vbifBefore + 1);
    assert(gQosInvCalls == qosBefore + 1);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "dp_dpu_test"
            subprocess.run(
                [CXX, "-std=c++17", "-Wall", "-Wextra", "-Wno-address", "-Werror",
                 "-I", str(ROOT / "package"), "-x", "c++", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], cwd=td, check=True, timeout=5)

    def test_external_display_ubwc_companion_and_4k_contracts(self):
        self.assertIn('#include "PadDpuUbwc.h"', EXT_SRC)
        self.assertIn("opd2404_dpu_ubwc_ready()", EXT_SRC)
        self.assertIn("opd2404_retain_ubwc_companion(", EXT_SRC)
        self.assertIn("opd2404_ubwc_companion_matches(", EXT_SRC)
        self.assertIn("pad_dpu::ubwcCovers(", EXT_SRC)
        self.assertIn("if (s.ubwcActive && !useUbwc)", EXT_SRC)
        self.assertIn("if (slotIdx == -2)", EXT_SRC)
        self.assertIn("if (!started)", EXT_SRC)
        self.assertIn("stride <= 0xffffu && (stride & 3u) == 0u", EXT_SRC)
        self.assertIn("extIsHalf(fmt, planes) ? 8u : 4u", EXT_SRC)
        self.assertIn("isTen ? fmt : 0u", EXT_SRC)
        self.assertIn("!(cur.hActive & 1u)", EXT_SRC)


if __name__ == "__main__":
    unittest.main()
