// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "PadCpuFreqPolicy.h"

int main() {
    // 1. InputBoostWindow: human input (bits 0/1) boosts 200 ms; GPU bit 2 never boosts.
    {
        pad_cpufreq::InputBoostWindow ib{};
        assert(!ib.isActive(0));
        assert(!ib.isActive(1000));
        assert(!ib.onActivity(1u << 2, 1000000ull)); // GPU submit ignored
        assert(!ib.isActive(1000000ull));
        assert(!ib.onActivity(0u, 1000000ull));
        // Mixed mask (touch bit 0 + GPU bit 2) MUST still boost.
        assert(ib.onActivity(0x5u, 1000000ull));
        assert(ib.isActive(1000000ull));
        assert(ib.isActive(1000000ull + pad_cpufreq::kInputBoostDurationNs - 1ull));
        assert(!ib.isActive(1000000ull + pad_cpufreq::kInputBoostDurationNs));
        // Keyboard/trackpad (bit 1) extends window monotonically; earlier timestamp never shrinks it.
        assert(ib.onActivity(1u << 1, 500000000ull));
        const uint64_t expected = 500000000ull + pad_cpufreq::kInputBoostDurationNs;
        assert(ib.untilNs == expected);
        assert(ib.onActivity(1u << 0, 100000000ull));
        assert(ib.untilNs == expected);
        // Saturation safety near UINT64_MAX.
        assert(ib.onActivity(1u << 0, UINT64_MAX - 10ull));
        assert(ib.untilNs == UINT64_MAX);
        assert(ib.isActive(UINT64_MAX - 1ull));
        assert(!ib.isActive(UINT64_MAX));
    }

    // 2. inputBoostFloorPct: E cluster stays 0; P clusters ease down when warm.
    {
        assert(pad_cpufreq::inputBoostFloorPct(0, 40000) == 0u);
        assert(pad_cpufreq::inputBoostFloorPct(1, 50000) == 72u);
        assert(pad_cpufreq::inputBoostFloorPct(1, 89000) == 64u);
        assert(pad_cpufreq::inputBoostFloorPct(2, 50000) == 72u);
        assert(pad_cpufreq::inputBoostFloorPct(2, 89000) == 60u);
        assert(pad_cpufreq::inputBoostFloorPct(3, 50000) == 75u);
        assert(pad_cpufreq::inputBoostFloorPct(3, 90000) == 68u);
    }

    // 3. pureCpuThermalCapPct: monotonic non-increasing with temperature; d1 steps earlier than d3
    //    and restores the 30% emergency cap at >= 102 C.
    {
        for (unsigned d = 0; d < 4; ++d) {
            unsigned prev = 100u;
            for (int32_t t = 40000; t <= 105000; t += 1000) {
                const unsigned cur = pad_cpufreq::pureCpuThermalCapPct(d, t);
                assert(cur <= prev);
                assert(cur >= 30u && cur <= 100u);
                prev = cur;
            }
        }
        assert(pad_cpufreq::pureCpuThermalCapPct(2, 86000) == 100u);
        assert(pad_cpufreq::pureCpuThermalCapPct(2, 87000) == 86u);
        assert(pad_cpufreq::pureCpuThermalCapPct(3, 86000) == 100u);
        assert(pad_cpufreq::pureCpuThermalCapPct(3, 87000) == 94u);
        assert(pad_cpufreq::pureCpuThermalCapPct(1, 85000) == 92u);
        assert(pad_cpufreq::pureCpuThermalCapPct(1, 88000) < pad_cpufreq::pureCpuThermalCapPct(3, 88000));
        assert(pad_cpufreq::pureCpuThermalCapPct(1, 102000) == 30u);
        assert(pad_cpufreq::pureCpuThermalCapPct(3, 102000) == 30u);
        assert(pad_cpufreq::pureCpuThermalCapPct(0, 102000) == 30u);
    }

    // 4. HysteresisLatch: boot transition has no artificial dwell delay; minDwellNs runs
    //    concurrently with exitHoldNs (total = max(1.5s, 2.0s) == 2.0s, NOT 3.5s).
    {
        pad_cpufreq::HysteresisLatch h{};
        // Zero dt does nothing.
        assert(!h.update(true, false, 0ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        // 200 ms hot spike resets when cooled (flicker immunity).
        assert(!h.update(true, false, 200000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        assert(!h.update(false, true, 16000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        // Immediate first enter right after boot completes in exactly 350 ms.
        assert(!h.update(true, false, 200000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        assert(h.update(true, false, 150000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        // Concurrent dwell + exit: 1.9 s cool is NOT enough; +0.1 s = 2.0 s total exits!
        assert(h.update(false, true, 1900000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        assert(!h.update(false, true, 100000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        // Immediately after exit, re-enter is held by minDwellNs=1.5s even after 350ms hot.
        assert(!h.update(true, false, 500000000ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        assert(!h.update(true, false, 999999999ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        assert(h.update(true, false, 1ull, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
        // reset() clears active state and restores boot saturation for prompt next enter.
        h.reset();
        assert(!h.active && h.enterNs == 0ull && h.exitNs == 0ull && h.dwellNs == UINT64_MAX);
        assert(h.update(true, false, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotEnterNs, pad_cpufreq::kRotExitNs, pad_cpufreq::kRotMinDwellNs));
    }

    // 5. StorageIowaitWindow: throttles wakeups inside 10 ms margin, expires cleanly at 40 ms.
    {
        pad_cpufreq::StorageIowaitWindow sb{};
        assert(!sb.isActive(1000ull));
        assert(sb.onBurst(1000000ull));
        assert(sb.isActive(1000000ull));
        assert(sb.isActive(1000000ull + pad_cpufreq::kStorageBoostDurationNs - 1ull));
        assert(!sb.isActive(1000000ull + pad_cpufreq::kStorageBoostDurationNs));
        // Burst 5 ms later extends deadline silently without requesting another wakeup.
        assert(!sb.onBurst(1000000ull + 5000000ull));
        assert(sb.untilNs == 1000000ull + 5000000ull + pad_cpufreq::kStorageBoostDurationNs);
        // Burst 15 ms later (>= 10 ms margin) wakes governor again.
        assert(sb.onBurst(1000000ull + 15000000ull));
        // Earlier timestamp never shrinks deadline or wakes.
        const uint64_t saved = sb.untilNs;
        assert(!sb.onBurst(1000000ull));
        assert(sb.untilNs == saved);
        // Post-expiry re-burst with non-zero prev wakes immediately.
        assert(sb.onBurst(saved + 1000ull));
        // nowNs == 0 initializes cleanly to base=1.
        pad_cpufreq::StorageIowaitWindow sb0{};
        assert(sb0.onBurst(0ull));
        assert(sb0.untilNs == 1ull + pad_cpufreq::kStorageBoostDurationNs);
        // UINT64_MAX saturation safety (base >= prev wakes, prev == UINT64_MAX never wakes).
        pad_cpufreq::StorageIowaitWindow sbMax{};
        assert(sbMax.onBurst(UINT64_MAX - 1ull));
        assert(sbMax.untilNs == UINT64_MAX);
        assert(!sbMax.onBurst(UINT64_MAX - 1ull));
        assert(!sbMax.onBurst(UINT64_MAX));
        // Storage floors: E=0, P eased when warm.
        assert(pad_cpufreq::storageBoostFloorPct(0, 40000) == 0u);
        assert(pad_cpufreq::storageBoostFloorPct(1, 50000) == 60u);
        assert(pad_cpufreq::storageBoostFloorPct(1, 89000) == 54u);
        assert(pad_cpufreq::storageBoostFloorPct(2, 50000) == 60u);
        assert(pad_cpufreq::storageBoostFloorPct(2, 89000) == 52u);
        assert(pad_cpufreq::storageBoostFloorPct(3, 50000) == 65u);
        assert(pad_cpufreq::storageBoostFloorPct(3, 90000) == 58u);
    }

    // 6. BootBoost: active inside 45s cold-boot window when cool and not in eco/LPM mode.
    {
        assert(pad_cpufreq::bootBoostActive(0ull, 0, false));
        assert(pad_cpufreq::bootBoostActive(10000000000ull, 65000, false));
        assert(pad_cpufreq::bootBoostActive(pad_cpufreq::kBootBoostWindowNs - 1ull, 84999, false));
        assert(!pad_cpufreq::bootBoostActive(pad_cpufreq::kBootBoostWindowNs, 50000, false));
        assert(!pad_cpufreq::bootBoostActive(1000000000ull, 85000, false));
        assert(!pad_cpufreq::bootBoostActive(1000000000ull, 40000, true));
        assert(pad_cpufreq::bootBoostClusterFloorPct(0) == 70u);
        assert(pad_cpufreq::bootBoostClusterFloorPct(1) == 80u);
        assert(pad_cpufreq::bootBoostClusterFloorPct(2) == 80u);
        assert(pad_cpufreq::bootBoostClusterFloorPct(3) == 85u);
        assert(pad_cpufreq::bootBoostClusterFloorPct(4) == 0u);
    }

    puts("PASS: pad_cpufreq_policy");
    return 0;
}
