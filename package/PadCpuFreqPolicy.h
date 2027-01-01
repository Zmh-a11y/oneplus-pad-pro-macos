// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

namespace pad_cpufreq {

// Human input sources matching opd2404_display_input_activity(sourceMask):
//   bit 0: touchscreen / stylus
//   bit 1: pogo keyboard / trackpad
//   bit 2: GPU submit wakeup (MUST NOT trigger CPU input boost)
inline constexpr uint32_t kInputSourceHumanMask = 0x3u;
inline constexpr uint64_t kInputBoostDurationNs = 200000000ull; // 200 ms (Linux cpu-boost / erhai)

// Wall-clock P-core rotation hysteresis (fixes live v0.6.67 rot chg=1996 ping-pong).
inline constexpr uint64_t kRotEnterNs = 350000000ull;       // 350 ms enter avoid
inline constexpr uint64_t kRotExitNs = 2000000000ull;       // 2.0 s cooldown before returning to X4/d1
inline constexpr uint64_t kRotMinDwellNs = 1500000000ull;   // 1.5 s minimum dwell after transition
inline constexpr uint64_t kRotPrefEnterNs = 500000000ull;   // 500 ms enter d1-over-d3 preference
inline constexpr uint64_t kRotPrefExitNs = 1500000000ull;   // 1.5 s exit d1-over-d3 preference

// Thread-safe atomic monotonic deadline window for human-input CPU boost.
// Strictly ignores GPU submit wakeups (bit 2) so GPU-bound 3D scenes never burn
// unnecessary CPU power or push the adjacent die into thermal throttling.
struct InputBoostWindow {
    uint64_t untilNs = 0ull;

    static constexpr uint64_t satAdd(uint64_t a, uint64_t b) {
        return (b > UINT64_MAX - a) ? UINT64_MAX : (a + b);
    }

    // Returns true iff sourceMask carried a human input event and extended the window.
    bool onActivity(uint32_t sourceMask, uint64_t nowNs) {
        if ((sourceMask & kInputSourceHumanMask) == 0u) return false;
        const uint64_t until = satAdd(nowNs ? nowNs : 1ull, kInputBoostDurationNs);
        uint64_t prev = __atomic_load_n(&untilNs, __ATOMIC_RELAXED);
        while (until > prev &&
               !__atomic_compare_exchange_n(&untilNs, &prev, until, true,
                                            __ATOMIC_RELEASE, __ATOMIC_RELAXED)) {
        }
        return true;
    }

    bool isActive(uint64_t nowNs) const {
        const uint64_t until = __atomic_load_n(&untilNs, __ATOMIC_ACQUIRE);
        return until != 0ull && nowNs < until;
    }
};

// Efficiency-knee landing floor (%) for human input boost on SM8650 clusters.
// Subordinate to thermal cap, LPM cap, and active gaming caps at the caller.
inline constexpr unsigned inputBoostFloorPct(unsigned domain, int32_t domTempMc) {
    switch (domain) {
    case 3: // A720-high (cpu2..4)
        return (domTempMc >= 90000) ? 68u : 75u;
    case 2: // X4 Prime (cpu7)
        return (domTempMc >= 89000) ? 60u : 72u;
    case 1: // A720-low (cpu5..6)
        return (domTempMc >= 89000) ? 64u : 72u;
    default: // E A520 (cpu0..1): stay cool
        return 0u;
    }
}

// Storage IOWait boost (matching erhai Governor.h boostStorage() / Linux schedutil):
// modest 40 ms P-cluster + L3/DDR floor on concurrent UFS bursts (>= 2 in-flight ops),
// throttled so sustained sequential reads only renew/wake the governor every >= 10 ms.
inline constexpr uint64_t kStorageBoostDurationNs = 40000000ull; // 40 ms
inline constexpr uint64_t kStorageRenewMarginNs = 10000000ull;   // 10 ms

struct StorageIowaitWindow {
    uint64_t untilNs = 0ull;

    // Returns true iff the window extended meaningfully and the caller should wake the governor.
    bool onBurst(uint64_t nowNs) {
        const uint64_t base = nowNs ? nowNs : 1ull;
        const uint64_t until = InputBoostWindow::satAdd(base, kStorageBoostDurationNs);
        uint64_t prev = __atomic_load_n(&untilNs, __ATOMIC_RELAXED);
        for (;;) {
            if (prev != 0ull && prev >= until) return false;
            const bool shouldWake = (prev == 0ull || base >= prev || (until - prev) >= kStorageRenewMarginNs);
            if (__atomic_compare_exchange_n(&untilNs, &prev, until, true,
                                            __ATOMIC_RELEASE, __ATOMIC_RELAXED)) {
                return shouldWake;
            }
        }
    }

    bool isActive(uint64_t nowNs) const {
        const uint64_t until = __atomic_load_n(&untilNs, __ATOMIC_ACQUIRE);
        return until != 0ull && nowNs < until;
    }
};

inline constexpr unsigned storageBoostFloorPct(unsigned domain, int32_t domTempMc) {
    switch (domain) {
    case 3: // A720-high
        return (domTempMc >= 90000) ? 58u : 65u;
    case 2: // X4 Prime
        return (domTempMc >= 89000) ? 52u : 60u;
    case 1: // A720-low
        return (domTempMc >= 89000) ? 54u : 60u;
    default:
        return 0u;
    }
}

// 冷启动助推窗口：开机前 45 秒内为 LaunchDaemons（如代理/网络核心）与系统服务并发启动
// 提供 CPU/L3/DDR 响应下限，避免固件遗留 480/499 MHz 导致后台服务冷启动超时。
inline constexpr uint64_t kBootBoostWindowNs = 45000000000ull;
inline constexpr int32_t kBootBoostTempLimitMc = 85000;
inline constexpr unsigned kBootBoostL3Pct = 75u;
inline constexpr unsigned kBootBoostMinDdrLevel = 5u;

inline constexpr bool bootBoostActive(uint64_t uptimeNs, int32_t maxCpuTempMc, bool ecoMode) {
    return !ecoMode &&
           uptimeNs < kBootBoostWindowNs &&
           (maxCpuTempMc <= 0 || maxCpuTempMc < kBootBoostTempLimitMc);
}

inline constexpr unsigned bootBoostClusterFloorPct(unsigned domain) {
    switch (domain) {
    case 3: // A720-high
        return 85u;
    case 2: // X4 Prime
        return 80u;
    case 1: // A720-low
        return 80u;
    case 0: // A520 E cluster
        return 70u;
    default:
        return 0u;
    }
}

// Smooth pre-LMh thermal cap curve (%) for pure-CPU workloads (!activeGaming && !warmUiGpu).
// Gives A720-low (d1) its own earlier curve matching its lower SM8650 LMh cliff relative
// to A720-high (d3), and glides X4 (d2) and d3 gently before bang-bang 480-729 MHz droop
// (live v0.6.67 7zz 8T hit d1=33.1%, d2=23.0%, d3=37.5% throttling).
inline constexpr unsigned pureCpuThermalCapPct(unsigned domain, int32_t effTempMc) {
    if (domain == 2u) {
        if (effTempMc >= 100000) return 38u;
        if (effTempMc >= 96000) return 56u;
        if (effTempMc >= 93000) return 66u;
        if (effTempMc >= 90000) return 76u;
        if (effTempMc >= 87000) return 86u;
        return 100u;
    }
    if (domain == 3u) {
        if (effTempMc >= 102000) return 30u;
        if (effTempMc >= 99000) return 54u;
        if (effTempMc >= 96000) return 68u;
        if (effTempMc >= 93000) return 78u;
        if (effTempMc >= 90000) return 86u;
        if (effTempMc >= 87000) return 94u;
        return 100u;
    }
    if (domain == 1u) {
        if (effTempMc >= 102000) return 30u;
        if (effTempMc >= 101000) return 36u;
        if (effTempMc >= 97000) return 54u;
        if (effTempMc >= 94000) return 66u;
        if (effTempMc >= 91000) return 76u;
        if (effTempMc >= 88000) return 85u;
        if (effTempMc >= 85000) return 92u;
        return 100u;
    }
    // Domain 0 (A520 E cores)
    if (effTempMc >= 102000) return 30u;
    if (effTempMc >= 100000) return 52u;
    if (effTempMc >= 97500) return 68u;
    if (effTempMc >= 95000) return 80u;
    if (effTempMc >= 92000) return 88u;
    if (effTempMc >= 89000) return 95u;
    return 100u;
}

// Asymmetric wall-clock hysteresis with minimum dwell running concurrently with
// enter/exit hold timers: effective hold is max(minDwellNs, holdNs), not their sum.
// Starts with dwellNs saturated so the first transition after boot is never delayed.
struct HysteresisLatch {
    bool active = false;
    uint64_t enterNs = 0ull;
    uint64_t exitNs = 0ull;
    uint64_t dwellNs = UINT64_MAX;

    void reset() {
        active = false;
        enterNs = 0ull;
        exitNs = 0ull;
        dwellNs = UINT64_MAX;
    }

    bool update(bool wantEnter, bool canExit, uint64_t dtNs,
                uint64_t enterHoldNs, uint64_t exitHoldNs, uint64_t minDwellNs) {
        dwellNs = InputBoostWindow::satAdd(dwellNs, dtNs);
        if (!active) {
            exitNs = 0ull;
            if (wantEnter && !canExit) {
                enterNs = InputBoostWindow::satAdd(enterNs, dtNs);
                if (enterNs >= enterHoldNs && dwellNs >= minDwellNs) {
                    active = true;
                    enterNs = 0ull;
                    dwellNs = 0ull;
                }
            } else {
                enterNs = 0ull;
            }
        } else {
            enterNs = 0ull;
            if (canExit) {
                exitNs = InputBoostWindow::satAdd(exitNs, dtNs);
                if (exitNs >= exitHoldNs && dwellNs >= minDwellNs) {
                    active = false;
                    exitNs = 0ull;
                    dwellNs = 0ull;
                }
            } else {
                exitNs = 0ull;
            }
        }
        return active;
    }
};

// Disjoint hysteresis thresholds for preferring d1 (A720-low) over d3 (A720-high)
// while d2 (X4) is avoided. Enter requires d1 <= 88.5 C and d3 >= 91.0 C with d3 - d1 > 2.5 C;
// exit triggers at d1 >= 91.0 C, d3 <= 87.0 C, or d1 - d3 > 1.5 C, guaranteeing
// d1PreferableOverD3 and d1StopPrefer can never be simultaneously true.
inline constexpr int32_t kD1PrefEnterD3MinMc = 91000;
inline constexpr int32_t kD1PrefEnterD1MaxMc = 88500;
inline constexpr int32_t kD1PrefEnterDeltaMc = 2500;
inline constexpr int32_t kD1PrefExitD1MinMc = 91000;
inline constexpr int32_t kD1PrefExitD3MaxMc = 87000;
inline constexpr int32_t kD1PrefExitDeltaMc = 1500;

inline constexpr bool isD1PreferableOverD3(bool d2Avoided, bool d1Avoided,
                                           int32_t d1TempMc, int32_t d3TempMc,
                                           uint32_t d1EffCapKHz, uint64_t d3Score) {
    return d2Avoided && !d1Avoided &&
           d3TempMc >= kD1PrefEnterD3MinMc &&
           d1TempMc <= kD1PrefEnterD1MaxMc &&
           d1TempMc + kD1PrefEnterDeltaMc < d3TempMc &&
           (d1EffCapKHz == 0u ||
            static_cast<uint64_t>(d1EffCapKHz) * 105u >= d3Score * 100u);
}

inline constexpr bool shouldStopPreferD1OverD3(bool d2Avoided, bool d1Avoided,
                                               int32_t d1TempMc, int32_t d3TempMc,
                                               uint32_t d1EffCapKHz, uint64_t d3Score) {
    return !d2Avoided || d1Avoided ||
           d1TempMc >= kD1PrefExitD1MinMc ||
           d3TempMc <= kD1PrefExitD3MaxMc ||
           d3TempMc + kD1PrefExitDeltaMc < d1TempMc ||
           (d1EffCapKHz > 0u &&
            static_cast<uint64_t>(d1EffCapKHz) * 110u < d3Score * 100u);
}

} // namespace pad_cpufreq
