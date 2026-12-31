// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <cassert>
#include <cstdint>
#include <initializer_list>

using OriginalLegacySwapRequest = int;
using Swap = const OriginalLegacySwapRequest *;
static int head, nextHead, depth, queries, kicks, drops, armed, notifications, latches, asyncHzChecks;
static uint32_t panel, submitted, complete;
static uint64_t now = 1;
static bool busy, exact = true, live = true;
static int provider = 1;
static uint64_t mach_absolute_time() { return now; }
static void absolutetime_to_nanoseconds(uint64_t value, uint64_t *ns) { *ns = value; }
static bool opd2404_dpu_bus_live_fast() { return live; }
static int IOSimpleLockLockDisableInterrupt(int) { assert(!depth); return ++depth; }
static void IOSimpleLockUnlockEnableInterrupt(int, int) { assert(depth == 1); --depth; }
static int opd2404_frame_fences(uint32_t *issued, uint32_t *retired) {
    assert(!depth); ++queries; *issued = submitted; *retired = complete; return provider;
}
static void padDpuCount(uint32_t &v) { ++v; }
static uint32_t opd2404_gpu_fence_wakeups[2], opd2404_gpu_fence_snapshots;
static uint64_t opd2404_fence_dispatch[3];
static struct {
    unsigned timeout;
    void setTimeoutUS(unsigned usec) { assert(!depth); timeout = usec; }
    void cancelTimeout() { timeout = 0; }
    void interruptOccurred(void *, void *, int) { ++notifications; }
} timer;
static struct {
    int lock;
    Swap fenceOwner;
    decltype(timer) *fenceTimer, *fenceSource;
    uint64_t activeWait, nextWait, readyAt;
    bool snapshotReady, targetKnown, suspended;
    uint32_t issued, retired, fenceTarget, readyFrame[2], *regs;
} padVblank;
static struct {
    uint32_t idleWake, resolvedWake, shortWake, global, pendingGlobal, globalWake, resolvedTimer;
    uint32_t deferred, noSnapshot;
} padDpuPerf;
static constexpr int kIOReturnTimeout = -1;
static void native_legacy_transfer_observed(int status, Swap req, int) {
    assert(status == kIOReturnTimeout && req == &head);
}

// 板级等待、票据、查询与超时函数由测试从实际编译输入中插入。
@GLOBALS@
struct Display {
    bool padUseSlots = true, padReady = true, padVblankSource = true, padFenceSource = true;
    bool padHaveDirectCounter = true, padBlanked = false, padInFenceAction = false;
    Swap padPending = nullptr;
    bool gpuRequest = false, latchRequest = false, transferred = true;
    bool padWbArmed = false, padWbDeferredKick = false;
    bool fenceCaptured = false, fenceSlow = false;
    uint32_t fenceTarget = 9;
    uint64_t fenceSince = 0;
    Swap fenceFor = &head, padDeferredFence = nullptr, padReservedFor = nullptr, pending = &head;
    uint32_t padLastCounter[2]{}, padActivePanelHz = 120, padVblankMisses = 0;
    decltype(timer) *fenceTimer = &timer;
    bool allowLatch = false, latchClearsPending = true;
    uint64_t padEffectivePeriod() { return 1000000000ull / padActivePanelHz; }
    void padLatch() {
        assert(allowLatch);
        ++latches;
        if (latchClearsPending && padPending) {
            padPending = nullptr;
            padVerifyAsyncHz();
        }
    }
    void padVerifyAsyncHz() {
        assert(!padPending);
        ++asyncHzChecks;
    }
    void padArmVblank() { ++armed; }
    void padUpdateLiveDiag(unsigned) {}
    void padReleaseReservations() { padReservedFor = nullptr; }
    bool queryOnKick = false;
    void kickSwapQueue() {
        ++kicks;
        if (!queryOnKick || !fenceFor || padDeferForWriteback()) return;
        uint32_t issued, retired;
        if (padQuerySwapFences(fenceFor, &issued, &retired) == 1 && int32_t(retired - 9) >= 0)
            padForgetSwapFence(fenceFor);
    }
    void finishTransfer(Swap req, bool forced) { assert(req == pending && forced); ++drops; }
    bool isValidated(Swap req) { return req == &head; }
    bool padDisplayBusLive() { return live; }
    unsigned padRead(unsigned) { return panel; }
    Swap pendingSwapRequest() { return pending; }
    bool padProducerFences(Swap, uint32_t *issued, uint32_t *retired, bool &blocked) {
        assert(!depth); blocked = busy;
        if (busy || !exact) return false;
        *issued = 9;
        *retired = complete;
        return true;
    }
@DISPLAY@
};

int main() {
    padVblank.lock = 1;
    padVblank.fenceSource = &timer;
    Display d;
    uint32_t target = 0, retired = 0;
    submitted = 50;
    complete = 9;
    assert(d.padQuerySwapFences(&head, &target, &retired) == 1);
    ++panel;
    d.padMarkReadyFence(&head);
    assert(d.padMissStage == Display::WaitingForFence && d.padFenceSample == PadFirstReady);
    panel = 0;
    busy = true;
    assert(d.padQuerySwapFences(&head, &target, &retired) == 0 && queries == 0);
    d.fenceSince = now;
    d.padWaitForGpu(&head, false, 0);
    assert(timer.timeout == 200 && d.padFenceSample == PadQueryDeferred);
    // 唤醒时生产者查询仍忙，不能捕获无关的队尾 50。
    padVblank.snapshotReady = true;
    padVblank.issued = 50;
    padVblank.retired = 9;
    assert(!d.padQuerySwapFences(&head, &target, &retired));
    assert(d.padDeferredFence == &head && !padDpuPerf.pendingGlobal && !queries);
    busy = false;
    assert(d.padQuerySwapFences(&head, &target, &retired) == 1 && target == 9 && retired == 9);
    assert(padDpuPerf.resolvedTimer == 1);
    const auto stale = padVblank.activeWait;
    d.padEndGpuWait();
    // 登记期间完成，原票据失效，仅新票据可提交快照。覆盖 32 位回绕。
    complete = 1;
    d.fenceCaptured = true;
    d.padWaitForGpu(&head, true, UINT32_MAX);
    assert(queries == 1 && notifications == 1 && padVblank.snapshotReady && padFenceArmHits == 1);
    opd2404_display_gpu_completed_irq(stale, 10, 9);
    assert(notifications == 1 && padVblank.retired == 1);
    d.padEndGpuWait();
    d.padWaitForGpu(&head, true, 9);
    const auto current = padVblank.activeWait;
    assert(timer.timeout == 1000 && !padVblank.snapshotReady && current);
    opd2404_display_gpu_completed_irq(current, 50, 8);
    assert(!padVblank.snapshotReady);
    now += d.padEffectivePeriod();
    d.padWaitForGpu(&head, true, 9);
    assert(queries == 2 && padVblank.activeWait == current && d.padRetryOnVblank && armed == 1);
    assert(timer.timeout == 1250000u / 120 && d.padFenceSample == PadGlobalPending);
    d.refresh();
    assert(kicks == 1 && !drops && padFenceVblankRetries == 1 && latches == 0 && asyncHzChecks == 1);
    now += 10000000000ull;
    d.queryOnKick = true;
    d.fenceTarget = 10;
    d.fenceTick();
    assert(!drops && kicks == 1 && padVblank.activeWait == current);
    d.fenceTarget = 9;
    d.fenceTick();
    assert(drops == 1 && kicks == 2 && queries == 3 && padFenceTimeouts == 1 && !padVblank.activeWait);
    assert(!d.fenceFor && !d.padRetryOnVblank && !timer.timeout);
    opd2404_display_gpu_completed_irq(current, 50, 50);
    assert(notifications == 1);
    // 先到的完成快照无需重查。没有通知时允许一次非阻塞查询。
    for (int irq = 1; irq >= 0; --irq) {
        d.fenceFor = &head;
        d.fenceSince = now;
        d.fenceCaptured = true;
        complete = 8;
        d.padWaitForGpu(&head, true, 9);
        if (irq) opd2404_display_gpu_completed_irq(padVblank.activeWait, 50, 9);
        else complete = 9;
        const int before = queries;
        now += 10000000000ull;
        d.fenceTick();
        assert(queries == before + !irq && !d.fenceFor && !padVblank.activeWait);
        assert(drops == 1 && padFenceTimeouts == 1);
    }
    // 队首更换、息屏和无中断时只清理或定时重试。
    d.fenceFor = &head;
    d.fenceSince = now;
    d.pending = &nextHead;
    d.fenceTick();
    assert(!d.fenceFor && drops == 1 && kicks == 5);
    d.padVblankSource = false;
    d.padWaitForGpu(&head, true, 9);
    assert(timer.timeout == 200 && queries == 6);
    d.fenceFor = &head;
    d.padBlanked = true;
    d.fenceTick();
    assert(!d.fenceFor && !timer.timeout && !depth && drops == 1);

    // 到期时截帧占用队列，GPU 已完成但没有 IRQ 快照。排空后才查询原票据。
    d.padBlanked = false;
    d.pending = &head;
    for (bool irqSource : {true, false}) {
        d.padVblankSource = irqSource;
        d.fenceFor = d.padReservedFor = &head;
        d.fenceSince = now;
        d.fenceCaptured = true;
        complete = 8;
        d.padWaitForGpu(&head, true, 9);
        const auto ticket = padVblank.activeWait;
        assert(bool(ticket) == irqSource && !padVblank.snapshotReady);
        const int before = queries;
        complete = 9;
        d.padWbArmed = true;
        now += 10000000000ull;
        d.fenceTick();
        assert(d.padWbDeferredKick && !d.transferred && queries == before);
        assert(d.fenceFor == &head && d.padReservedFor == &head && padVblank.activeWait == ticket);
        d.padWbArmed = d.padWbDeferredKick = false;
        d.kickSwapQueue();
        assert(queries == before + 1 && !d.fenceFor && !d.padReservedFor && !padVblank.activeWait);
        assert(drops == 1 && padFenceTimeouts == 1 && !depth);
    }

    // R4-144: 充实 padPending 与 padVerifyAsyncHz() 锁存与刷新率校验分支覆盖。
    {
        const int beforeHz = asyncHzChecks;
        const int beforeLatches = latches;
        const uint32_t beforeRetries = padFenceVblankRetries;

        // 1) padPending 非空时即使存在等待重查的围栏，也优先进入 padLatch()；
        //    锁存完成清空 padPending 并内部完成一次 padVerifyAsyncHz()，外层因 hadPending 不重复校验。
        d.padPending = &head;
        d.padRetryOnVblank = true;
        d.fenceFor = &head;
        d.fenceSince = now;
        d.fenceCaptured = true;
        d.allowLatch = true;
        d.latchClearsPending = true;
        d.refresh();
        assert(latches == beforeLatches + 1);
        assert(padFenceVblankRetries == beforeRetries);
        assert(d.padPending == nullptr);
        assert(asyncHzChecks == beforeHz + 1);

        // 2) padPending 非空且锁存未完成（padPending 保持非空）时，不得触发 padVerifyAsyncHz()。
        d.padPending = &head;
        d.latchClearsPending = false;
        d.refresh();
        assert(latches == beforeLatches + 2);
        assert(d.padPending == &head);
        assert(asyncHzChecks == beforeHz + 1);

        // 3) 无 pending 且无围栏重试的常规 VBlank 边沿：padLatch() 后由外层触发一次 padVerifyAsyncHz()。
        d.padPending = nullptr;
        d.padRetryOnVblank = false;
        d.fenceFor = nullptr;
        d.latchClearsPending = true;
        d.refresh();
        assert(latches == beforeLatches + 3);
        assert(d.padPending == nullptr);
        assert(asyncHzChecks == beforeHz + 2);
        d.allowLatch = false;
    }
}
