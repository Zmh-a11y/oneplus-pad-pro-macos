// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
#include <stddef.h>

namespace pad_a750 {

// Parallel read-clean thread_call worker thresholds (PadA750CacheRanges.inc).
// On SM8650 (Cortex-A720/X4), dc cvac sweeps at ~15-30 GB/s per core, so a
// 512 KiB buffer completes on the caller in ~17-34 us — faster than waking a
// thread_call worker (~25-60 us IPI + scheduler latency). Live telemetry on
// OPD2404 v0.6.67 showed 73.4% of dispatched worker bytes (277.6 GB / 378.3 GB)
// were canceled via thread_call_cancel_wait() before executing.
// Raising thresholds to 4 MiB (2-way) and 8 MiB (3-way) keeps small/medium
// UI frame buffers lock-free on the calling core while parallelizing large
// textures and compute buffers where worker wakeup amortizes cleanly.
inline constexpr size_t kReadClean2WayMinBytes = 4u * 1024u * 1024u;
inline constexpr size_t kReadClean3WayMinBytes = 8u * 1024u * 1024u;

inline unsigned selectReadCleanWays(size_t bytes, bool hasWorker0, bool hasWorker1) {
    if (!hasWorker0 || bytes < kReadClean2WayMinBytes) return 1u;
    if (hasWorker1 && bytes >= kReadClean3WayMinBytes) return 3u;
    return 2u;
}

// Human input sources matching opd2404_display_input_activity(sourceMask):
//   bit 0: touchscreen / stylus
//   bit 1: pogo keyboard / trackpad
//   bit 2: GPU submit wakeup (MUST NOT trigger GPU human-input boost)
inline constexpr uint32_t kGpuInputHumanMask = 0x3u;
inline constexpr uint64_t kGpuInputBoostDurationNs = 250000000ull; // 250 ms

// Thread-safe atomic monotonic deadline window for human-input GPU boost.
struct GpuInputBoostWindow {
    uint64_t untilNs = 0ull;

    static constexpr uint64_t satAdd(uint64_t a, uint64_t b) {
        return (b > UINT64_MAX - a) ? UINT64_MAX : (a + b);
    }

    bool onActivity(uint32_t sourceMask, uint64_t nowNs) {
        if ((sourceMask & kGpuInputHumanMask) == 0u) return false;
        const uint64_t until = satAdd(nowNs ? nowNs : 1ull, kGpuInputBoostDurationNs);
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

// GPU floor OPP level during human input interaction.
// Subordinate to thermal cooling/emergency and LPM at the caller.
inline constexpr unsigned gpuInputBoostFloorLevel(int activePanelHz, int tempDeciC, unsigned ceiling) {
    if (tempDeciC >= 850 || ceiling < 6u) return 0u;
    if (activePanelHz >= 140) {
        if (tempDeciC >= 780) return 6u; // 578 MHz
        return (ceiling >= 9u) ? 9u : ceiling; // 734 MHz for 144 Hz (6.94 ms frame budget)
    }
    if (activePanelHz >= 120) {
        if (tempDeciC >= 780) return 6u; // 578 MHz
        return (ceiling >= 8u) ? 8u : ceiling; // 680 MHz
    }
    return 6u; // 578 MHz
}

// High-refresh (90/120/144 Hz) cool-die GPU target when DPU misses VSync waiting on GPU fence.
// Prevents Maps / Electron / WebKit workloads with 5-7.9 ms frame times (avgPct < 42%,
// sumOver8 == 0) from stalling at 680-770 MHz or sawtoothing between 578 and 720 MHz.
// Escalation beyond level 10 to ceiling requires a fresh fenceMissDelta >= 1 so stale
// ring-buffer counts from lower clocks cannot slam 903 MHz on tick 2 with zero new misses.
inline constexpr unsigned highRefreshFenceMissTarget(int activePanelHz, int tempDeciC, bool ecoOrLpm,
                                                     unsigned currentLevel, unsigned ceiling,
                                                     uint32_t fenceMissDelta, uint32_t sumFenceMiss,
                                                     uint32_t sumOver8, unsigned avgPct) {
    if (activePanelHz < 90 || tempDeciC >= 750 || ecoOrLpm || ceiling == 0u) return 0u;
    if (fenceMissDelta == 0u && sumFenceMiss == 0u) return 0u;
    if (fenceMissDelta >= 1u && currentLevel >= 10u &&
        (sumFenceMiss >= 3u || (sumFenceMiss >= 2u && (avgPct >= 20u || sumOver8 >= 1u)))) {
        return ceiling;
    }
    if (sumFenceMiss >= 2u || sumOver8 >= 1u) {
        return (ceiling >= 10u) ? 10u : ceiling;
    }
    return (ceiling >= 9u) ? 9u : ceiling;
}

// Bounded retry backoff for the GBIF average bandwidth meter.
// Replaces permanently locking padBusMeterState = 3 on the very first rejected
// measured HFI vote (observed on live OPD2404 v0.6.67, collapsing BusAppliedMBps
// to 2671 MB/s permanently after a single transient error).
struct BusMeterBackoff {
    static constexpr unsigned kMaxConsecutiveFailures = 6u;
    static constexpr uint64_t kBaseCooldownNs = 250000000ull;  // 250 ms
    static constexpr uint64_t kMaxCooldownNs = 4000000000ull;  // 4 s

    unsigned consecutiveFailures = 0u;
    uint64_t retryAfterNs = 0ull;
    bool permanentlyDisabled = false;
    bool awaitingVoteSuccess = false;

    void onSuccess() {
        consecutiveFailures = 0u;
        retryAfterNs = 0ull;
        awaitingVoteSuccess = false;
    }

    // Reset failure streak when the meter produces a fresh valid bandwidth window,
    // unless the streak came from an HFI measured-BW vote rejection that still
    // needs a successful measured HFI vote to verify recovery.
    void onSampleSuccess() {
        if (!awaitingVoteSuccess) {
            onSuccess();
        }
    }

    // Returns true if the meter should enter cooldown (state 2 / retry later),
    // or false if it should be permanently disabled (state 3).
    bool onFailure(uint64_t nowNs, bool fromVote = false) {
        if (fromVote) awaitingVoteSuccess = true;
        if (++consecutiveFailures >= kMaxConsecutiveFailures) {
            permanentlyDisabled = true;
            retryAfterNs = 0ull;
            return false;
        }
        uint64_t delay = kBaseCooldownNs;
        for (unsigned i = 1u; i < consecutiveFailures && delay < kMaxCooldownNs; ++i) {
            delay = (delay > kMaxCooldownNs / 2ull) ? kMaxCooldownNs : (delay * 2ull);
        }
        retryAfterNs = (delay > UINT64_MAX - nowNs) ? UINT64_MAX : (nowNs + delay);
        return true;
    }

    bool canRetry(uint64_t nowNs) const {
        return !permanentlyDisabled && nowNs >= retryAfterNs;
    }
};

// Bounded backoff, resync, and per-level step-down policy for HFI vote errors.
// Prevents padGovernA750() from hammering a rejected top OPP level 64 times
// and exiting (stranding the GPU at 231 MHz).
struct GovernorVoteBackoff {
    static constexpr unsigned kResyncThreshold = 4u;
    static constexpr unsigned kSameLevelStepDownThreshold = 3u;
    static constexpr unsigned kMaxConsecutiveFailures = 64u;
    static constexpr unsigned kBaseBackoffMs = 10u;
    static constexpr unsigned kMaxBackoffMs = 100u;

    unsigned consecutiveFailures = 0u;
    unsigned dynamicMaxLevel = 0u;
    unsigned lastFailedLevel = 0u;
    unsigned sameLevelFailures = 0u;
    unsigned capProbeSuccesses = 0u;
    static constexpr unsigned kCapProbeStepUpSuccesses = 32u;

    bool onStableCycle(unsigned appliedLevel, unsigned effTopLevel, bool clampedByDynamicCap) {
        if (dynamicMaxLevel == 0u || !clampedByDynamicCap || appliedLevel < dynamicMaxLevel) {
            capProbeSuccesses = 0u;
            return false;
        }
        if (++capProbeSuccesses < kCapProbeStepUpSuccesses) {
            return false;
        }
        capProbeSuccesses = 0u;
        ++dynamicMaxLevel;
        if (effTopLevel > 0u && dynamicMaxLevel >= effTopLevel) {
            dynamicMaxLevel = 0u;
        }
        return true;
    }

    void onSuccess(unsigned appliedLevel = 0u, unsigned effTopLevel = 0u) {
        consecutiveFailures = 0u;
        sameLevelFailures = 0u;
        lastFailedLevel = 0u;
        (void)onStableCycle(appliedLevel, effTopLevel, true);
    }

    unsigned clampTarget(unsigned target) const {
        return (dynamicMaxLevel > 0u && target > dynamicMaxLevel) ? dynamicMaxLevel : target;
    }

    static constexpr unsigned clampSafeExitLevel(bool cooling, bool sleeping,
                                                 unsigned ceiling, unsigned tableTop,
                                                 unsigned dynamicMaxLevel, int userMaxLevel) {
        if (cooling || sleeping) return 1u;
        unsigned lvl = (ceiling >= 5u) ? 5u : ceiling;
        if (tableTop > 0u && lvl > tableTop) lvl = tableTop;
        if (dynamicMaxLevel > 0u && lvl > dynamicMaxLevel) lvl = dynamicMaxLevel;
        if (userMaxLevel >= 1 && static_cast<unsigned>(userMaxLevel) < lvl) {
            lvl = static_cast<unsigned>(userMaxLevel);
        }
        return (lvl < 1u) ? 1u : lvl;
    }

    struct Action {
        bool shouldExit;
        bool triggerResync;
        unsigned sleepMs;
    };

    Action onFailure(bool hfiHealthy, unsigned attemptedLevel = 0u, bool hardReject = false) {
        if (!hfiHealthy) {
            ++consecutiveFailures;
            return {true, false, 0u};
        }
        if (attemptedLevel > 1u) {
            if (attemptedLevel == lastFailedLevel) {
                ++sameLevelFailures;
            } else {
                lastFailedLevel = attemptedLevel;
                sameLevelFailures = 1u;
            }
            if (hardReject || sameLevelFailures >= kSameLevelStepDownThreshold) {
                dynamicMaxLevel = attemptedLevel - 1u;
                sameLevelFailures = 0u;
                lastFailedLevel = 0u;
                consecutiveFailures = 0u;
                capProbeSuccesses = 0u;
                return {false, true, kBaseBackoffMs};
            }
        }
        ++consecutiveFailures;
        if (consecutiveFailures >= kMaxConsecutiveFailures) {
            return {true, false, 0u};
        }
        const bool resync = (consecutiveFailures % kResyncThreshold == 0u);
        unsigned sleepMs = kBaseBackoffMs;
        if (consecutiveFailures >= 16u) sleepMs = kMaxBackoffMs;
        else if (consecutiveFailures >= 8u) sleepMs = 50u;
        else if (consecutiveFailures >= 4u) sleepMs = 25u;
        return {false, resync, sleepMs};
    }
};

// Classify an IRQ taken while GMU_AO_AHB_FENCE_CTRL != 0 under IFPC:
// - Stock Gen7 CX register GMU_RBBM_INT_UNMASKED_STATUS (0x23b15) mirrors the raw RBBM
//   interrupt status safely across GX power collapse, and GMU_GFX_PWR_CLK_STATUS (0x1f8d0)
//   bits [1:0] report GX_GDSC_POWER_OFF | GX_CLK_OFF.
// - When a short submit updates the DDR fence and immediately collapses into IFPC, GX power
//   turns off and deasserts SPI 332 naturally (unmasked & gpuIrqMask == 0). That normal
//   collapse completion must NOT mask SPI 332, sleep 4 ms in a deferred worker, or advance
//   the storm streak counter (which would otherwise permanently kill GPU IRQs after 65 blinks).
inline constexpr bool isIfpcCollapsedAndDeasserted(bool pwrClkReadOk, uint32_t pwrClkStatus,
                                                   bool unmaskedReadOk, uint32_t unmaskedStatus,
                                                   uint32_t gpuIrqMask) {
    (void)gpuIrqMask;
    return pwrClkReadOk && pwrClkStatus != UINT32_MAX && (pwrClkStatus & 3u) != 0u &&
           unmaskedReadOk && unmaskedStatus == 0u;
}

inline constexpr bool isGpuIrqLineStillAsserted(bool unmaskedReadOk, uint32_t unmaskedStatus,
                                                uint32_t gpuIrqMask) {
    if (!unmaskedReadOk || unmaskedStatus == UINT32_MAX) return true;
    return (unmaskedStatus & gpuIrqMask) != 0u;
}

} // namespace pad_a750
