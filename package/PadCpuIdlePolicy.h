// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

namespace pad_cpuidle {

// Live OPD2404 hw.opd2404_cpu_idle telemetry showed P-cores (cpu2..7) averaging
// only 3.0-6.1 ms per C4 cold collapse despite kMinResidencyNs = 7.48-7.95 ms
// and 1.05-1.35 ms exit penalties. Extend active-burst WFI hold from 16 ms to
// 40 ms (covering 30/48/60 Hz cadences) and hold P-cores in WFI during the
// 200 ms human-input window (matching PadCpuFreqPolicy.h), while leaving E-cores
// (cpu0..1) free to enter C4.
inline constexpr uint64_t kActiveBurstMs = 40u;
inline constexpr uint64_t kInputWfiHoldMs = 200u;
inline constexpr uint64_t kWfiNudgeMs = 32u;

inline constexpr bool isPerfCore(uint32_t cpu) {
    return cpu >= 2u && cpu < 8u;
}

inline constexpr bool isInputHoldActive(uint32_t cpu, uint64_t nowCnt,
                                        uint64_t lastInputCnt, uint64_t inputHoldTicks) {
    return isPerfCore(cpu) && inputHoldTicks != 0ull && lastInputCnt != 0ull &&
           nowCnt >= lastInputCnt && (nowCnt - lastInputCnt) < inputHoldTicks;
}

inline constexpr bool shouldStayInWfi(uint32_t cpu, uint64_t nowCnt,
                                      uint64_t lastWakeCnt, uint64_t lastInputCnt,
                                      uint64_t emaTicks, uint64_t minResTicks,
                                      uint32_t shortStreak, uint64_t activeBurstTicks,
                                      uint64_t inputHoldTicks) {
    if (isInputHoldActive(cpu, nowCnt, lastInputCnt, inputHoldTicks)) {
        return true;
    }
    if (minResTicks != 0ull) {
        const bool recentBurst = (lastWakeCnt != 0ull) &&
                                 (nowCnt >= lastWakeCnt) &&
                                 ((nowCnt - lastWakeCnt) < activeBurstTicks);
        if (shortStreak >= 2u || (recentBurst && emaTicks < minResTicks)) {
            return true;
        }
    }
    return false;
}

} // namespace pad_cpuidle
