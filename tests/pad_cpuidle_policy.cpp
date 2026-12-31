// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "PadCpuIdlePolicy.h"

int main() {
    constexpr uint64_t kFreq = 19200000ull; // 19.2 MHz
    constexpr uint64_t kBurst = (kFreq * pad_cpuidle::kActiveBurstMs) / 1000ull;
    constexpr uint64_t kInput = (kFreq * pad_cpuidle::kInputWfiHoldMs) / 1000ull;
    constexpr uint64_t kMinRes = (kFreq * 7951ull) / 1000000ull;

    // 1. E-cores (cpu0..1) are never held by human input; P-cores (cpu2..7) are held for 200 ms.
    assert(!pad_cpuidle::isPerfCore(0));
    assert(!pad_cpuidle::isPerfCore(1));
    for (uint32_t c = 2; c < 8; ++c) assert(pad_cpuidle::isPerfCore(c));
    assert(!pad_cpuidle::isPerfCore(8));

    const uint64_t t0 = 100000000ull;
    assert(!pad_cpuidle::shouldStayInWfi(0, t0 + 1000, 0, t0, kMinRes, kMinRes, 0, kBurst, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(1, t0 + 1000, 0, t0, kMinRes, kMinRes, 0, kBurst, kInput));
    for (uint32_t c = 2; c < 8; ++c) {
        assert(pad_cpuidle::shouldStayInWfi(c, t0 + kInput - 1, 0, t0, kMinRes, kMinRes, 0, kBurst, kInput));
        assert(!pad_cpuidle::shouldStayInWfi(c, t0 + kInput, 0, t0, kMinRes, kMinRes, 0, kBurst, kInput));
    }

    // 2. lastInputCnt == 0, inputHoldTicks == 0, or clock rewind fail open.
    assert(!pad_cpuidle::isInputHoldActive(0, t0 + 1000, t0, kInput));
    assert(pad_cpuidle::isInputHoldActive(2, t0 + kInput - 1, t0, kInput));
    assert(!pad_cpuidle::isInputHoldActive(2, t0 + kInput, t0, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(3, t0 + 1000, 0, 0, kMinRes, kMinRes, 0, kBurst, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(3, t0 + 1000, 0, t0, kMinRes, kMinRes, 0, kBurst, 0));
    assert(!pad_cpuidle::shouldStayInWfi(3, t0 - 1, 0, t0, kMinRes, kMinRes, 0, kBurst, kInput));
    // Clock rewind on lastWakeCnt with emaTicks < minResTicks also fails open.
    assert(!pad_cpuidle::shouldStayInWfi(4, t0 - 1, t0, 0, kMinRes - 1, kMinRes, 0, kBurst, kInput));

    // 3. 40 ms active-burst predictor boundary with emaTicks < minResTicks vs >= minResTicks.
    assert(pad_cpuidle::shouldStayInWfi(4, t0 + kBurst - 1, t0, 0, kMinRes - 1, kMinRes, 0, kBurst, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(4, t0 + kBurst, t0, 0, kMinRes - 1, kMinRes, 0, kBurst, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(4, t0 + kBurst - 1, t0, 0, kMinRes, kMinRes, 0, kBurst, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(4, t0 + 1000, 0, 0, kMinRes - 1, kMinRes, 0, kBurst, kInput));

    // 4. shortStreak >= 2 stays in WFI whenever minResTicks != 0, regardless of burst window.
    assert(pad_cpuidle::shouldStayInWfi(0, t0 + kBurst * 10, t0, 0, kMinRes, kMinRes, 2, kBurst, kInput));
    assert(!pad_cpuidle::shouldStayInWfi(0, t0 + kBurst * 10, t0, 0, kMinRes, 0, 2, kBurst, kInput));

    puts("PASS: pad_cpuidle_policy");
    return 0;
}
