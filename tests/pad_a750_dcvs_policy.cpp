// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "PadA750DcvsPolicy.h"

int main() {
    // 1. Read-clean worker threshold selection (eliminating 73.4% cancel storm on <4 MiB).
    assert(pad_a750::selectReadCleanWays(0, true, true) == 1u);
    assert(pad_a750::selectReadCleanWays(512u * 1024u, true, true) == 1u);
    assert(pad_a750::selectReadCleanWays(1024u * 1024u, true, true) == 1u);
    assert(pad_a750::selectReadCleanWays(3u * 1024u * 1024u + 4096u, true, true) == 1u);
    assert(pad_a750::selectReadCleanWays(4u * 1024u * 1024u, true, true) == 2u);
    assert(pad_a750::selectReadCleanWays(4u * 1024u * 1024u, false, true) == 1u);
    assert(pad_a750::selectReadCleanWays(7u * 1024u * 1024u, true, true) == 2u);
    assert(pad_a750::selectReadCleanWays(8u * 1024u * 1024u, true, true) == 3u);
    assert(pad_a750::selectReadCleanWays(8u * 1024u * 1024u, true, false) == 2u);

    // 2. BusMeterBackoff: transient failures back off and recover instead of killing meter.
    {
        pad_a750::BusMeterBackoff bm{};
        assert(bm.canRetry(0));
        assert(bm.onFailure(1000ull));
        assert(!bm.permanentlyDisabled);
        assert(!bm.canRetry(1000ull + 249999999ull));
        assert(bm.canRetry(1000ull + 250000000ull));
        assert(bm.onFailure(2000ull));
        assert(bm.retryAfterNs == 2000ull + 500000000ull);
        bm.onSuccess();
        assert(bm.consecutiveFailures == 0u);
        assert(bm.retryAfterNs == 0ull);
        assert(bm.canRetry(2000ull));
        for (unsigned i = 0; i < pad_a750::BusMeterBackoff::kMaxConsecutiveFailures - 1u; ++i) {
            assert(bm.onFailure(10000ull));
            assert(!bm.permanentlyDisabled);
        }
        assert(!bm.onFailure(10000ull));
        assert(bm.permanentlyDisabled);
        assert(!bm.canRetry(UINT64_MAX));
    }
    // 2b. BusMeterBackoff: nowNs==0 and UINT64_MAX saturation safety.
    {
        pad_a750::BusMeterBackoff bm{};
        assert(bm.onFailure(0ull));
        assert(bm.retryAfterNs == pad_a750::BusMeterBackoff::kBaseCooldownNs);
        assert(!bm.canRetry(pad_a750::BusMeterBackoff::kBaseCooldownNs - 1ull));
        assert(bm.canRetry(pad_a750::BusMeterBackoff::kBaseCooldownNs));
        assert(bm.onFailure(UINT64_MAX - 10ull));
        assert(bm.retryAfterNs == UINT64_MAX);
        assert(!bm.canRetry(UINT64_MAX - 1ull));
        assert(bm.canRetry(UINT64_MAX));
    }

    // 3. GovernorVoteBackoff: transient failures stay alive with backoff & resync.
    {
        pad_a750::GovernorVoteBackoff vb{};
        for (unsigned i = 1; i <= 3; ++i) {
            auto act = vb.onFailure(true);
            assert(!act.shouldExit);
            assert(!act.triggerResync);
            assert(act.sleepMs == 10u);
        }
        auto a4 = vb.onFailure(true);
        assert(!a4.shouldExit && a4.triggerResync && a4.sleepMs == 25u);
        for (unsigned i = 5; i <= 7; ++i) assert(!vb.onFailure(true).shouldExit);
        auto a8 = vb.onFailure(true);
        assert(!a8.shouldExit && a8.triggerResync && a8.sleepMs == 50u);
        for (unsigned i = 9; i <= 11; ++i) assert(!vb.onFailure(true).shouldExit);
        auto a12 = vb.onFailure(true);
        assert(!a12.shouldExit && a12.triggerResync && a12.sleepMs == 50u);
        for (unsigned i = 13; i <= 15; ++i) assert(!vb.onFailure(true).shouldExit);
        auto a16 = vb.onFailure(true);
        assert(!a16.shouldExit && a16.triggerResync && a16.sleepMs == 100u);
        vb.onSuccess();
        assert(vb.consecutiveFailures == 0u);
        auto dead = vb.onFailure(false);
        assert(dead.shouldExit);
        vb.onSuccess();
        for (unsigned i = 1; i < pad_a750::GovernorVoteBackoff::kMaxConsecutiveFailures; ++i) {
            auto a = vb.onFailure(true);
            assert(!a.shouldExit);
            if (i == 60u) assert(a.triggerResync && a.sleepMs == 100u);
        }
        assert(vb.onFailure(true).shouldExit);
    }

    // 4. GovernorVoteBackoff: automatic dynamicMaxLevel step-down on repeated same-level or hard reject.
    {
        pad_a750::GovernorVoteBackoff vb{};
        assert(vb.clampTarget(12u) == 12u);
        auto f1 = vb.onFailure(true, 12u, false);
        assert(!f1.shouldExit && !f1.triggerResync && vb.dynamicMaxLevel == 0u);
        auto f2 = vb.onFailure(true, 12u, false);
        assert(!f2.shouldExit && !f2.triggerResync && vb.dynamicMaxLevel == 0u);
        auto f3 = vb.onFailure(true, 12u, false);
        assert(!f3.shouldExit && f3.triggerResync && f3.sleepMs == 10u);
        assert(vb.dynamicMaxLevel == 11u);
        assert(vb.consecutiveFailures == 0u);
        assert(vb.clampTarget(12u) == 11u);
        assert(vb.clampTarget(8u) == 8u);
        // Hard reject immediately steps down 11 -> 10.
        auto fh = vb.onFailure(true, 11u, true);
        assert(!fh.shouldExit && fh.triggerResync && vb.dynamicMaxLevel == 10u);
        assert(vb.clampTarget(12u) == 10u);
        // Level 1 cannot step below 1.
        vb.onFailure(true, 1u, true);
        assert(vb.dynamicMaxLevel == 10u);
        // onSuccess does not clear dynamicMaxLevel immediately, but 32 consecutive successes at cap step back up.
        vb.onSuccess(10u, 12u);
        assert(vb.dynamicMaxLevel == 10u);
        assert(vb.clampTarget(12u) == 10u);
        for (unsigned i = 1; i < pad_a750::GovernorVoteBackoff::kCapProbeStepUpSuccesses; ++i) {
            vb.onSuccess(10u, 12u);
        }
        assert(vb.dynamicMaxLevel == 11u);
        for (unsigned i = 0; i < pad_a750::GovernorVoteBackoff::kCapProbeStepUpSuccesses; ++i) {
            vb.onSuccess(11u, 12u);
        }
        assert(vb.dynamicMaxLevel == 0u);
        assert(vb.clampTarget(12u) == 12u);
    }

    // 5. GpuInputBoostWindow & gpuInputBoostFloorLevel: bits 0/1 boost 250 ms, bit 2 ignored.
    {
        pad_a750::GpuInputBoostWindow gw{};
        assert(!gw.isActive(0ull));
        assert(!gw.onActivity(1u << 2, 1000000ull)); // GPU submit ignored
        assert(!gw.isActive(1000000ull));
        assert(gw.onActivity(1u << 0, 1000000ull));
        assert(gw.isActive(1000000ull));
        assert(gw.isActive(1000000ull + pad_a750::kGpuInputBoostDurationNs - 1ull));
        assert(!gw.isActive(1000000ull + pad_a750::kGpuInputBoostDurationNs));
        assert(gw.onActivity(0x5u, 500000000ull)); // mixed touch + GPU submit
        assert(gw.isActive(500000000ull + 1000ull));
        assert(gw.onActivity(1u << 1, UINT64_MAX - 5ull));
        assert(gw.untilNs == UINT64_MAX);
        assert(gw.isActive(UINT64_MAX - 1ull));
        assert(!gw.isActive(UINT64_MAX));

        // 144 Hz floor: 734 MHz (lvl 9) cool, 578 MHz (lvl 6) at >=78C, 0 at >=85C.
        // 120 Hz floor: 680 MHz (lvl 8) cool, 578 MHz (lvl 6) at >=78C, 0 at >=85C.
        assert(pad_a750::gpuInputBoostFloorLevel(144, 500, 12u) == 9u);
        assert(pad_a750::gpuInputBoostFloorLevel(120, 779, 12u) == 8u);
        assert(pad_a750::gpuInputBoostFloorLevel(144, 780, 12u) == 6u);
        assert(pad_a750::gpuInputBoostFloorLevel(144, 849, 12u) == 6u);
        assert(pad_a750::gpuInputBoostFloorLevel(144, 850, 12u) == 0u);
        assert(pad_a750::gpuInputBoostFloorLevel(144, 500, 7u) == 7u);
        assert(pad_a750::gpuInputBoostFloorLevel(144, 500, 5u) == 0u);
        // 60 Hz floor: 578 MHz (lvl 6) when cool/warm, 0 at >=85C.
        assert(pad_a750::gpuInputBoostFloorLevel(60, 500, 12u) == 6u);
        assert(pad_a750::gpuInputBoostFloorLevel(60, 850, 12u) == 0u);
    }

    // 6. IFPC collapsed IRQ classification: normal collapse deassertion must never trip storm mask.
    {
        constexpr uint32_t kMask = (1u << 20) | (1u << 8) | (1u << 1);
        // Normal collapse: GX power/clock off (bits 0/1) and unmasked status cleared.
        for (unsigned i = 0; i < 100u; ++i) {
            assert(pad_a750::isIfpcCollapsedAndDeasserted(true, 0x3u, true, 0u, kMask));
            assert(!pad_a750::isGpuIrqLineStillAsserted(true, 0u, kMask));
        }
        // Any non-zero unmasked bit fails closed for IFPC deassertion so SPI storm fuse cannot be bypassed.
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(true, 0x2u, true, (1u << 31), kMask));
        assert(!pad_a750::isGpuIrqLineStillAsserted(true, (1u << 31), kMask));
        // Still-asserted line or GX awake must enter deferred protection.
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(true, 0x0u, true, 0u, kMask));
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(true, 0x3u, true, (1u << 20), kMask));
        assert(pad_a750::isGpuIrqLineStillAsserted(true, (1u << 20), kMask));
        assert(pad_a750::isGpuIrqLineStillAsserted(true, (1u << 8), kMask));
        // Read errors / UINT32_MAX fail closed (treated as asserted so protection runs).
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(false, 0x3u, true, 0u, kMask));
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(true, UINT32_MAX, true, 0u, kMask));
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(true, 0x3u, false, 0u, kMask));
        assert(!pad_a750::isIfpcCollapsedAndDeasserted(true, 0x3u, true, UINT32_MAX, kMask));
        assert(pad_a750::isGpuIrqLineStillAsserted(false, 0u, kMask));
        assert(pad_a750::isGpuIrqLineStillAsserted(true, UINT32_MAX, kMask));
    }

    puts("PASS: pad_a750_dcvs_policy");
    return 0;
}
