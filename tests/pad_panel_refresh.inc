// SPDX-License-Identifier: BSD-2-Clause-Patent
// Single-threaded workloop with mock DSI timing, writeback and timer events.
#include <cassert>
#include <cstdint>
#include <utility>
#ifdef _MSC_VER
#define __atomic_exchange_n(p,x,o) std::exchange(*p,x)
#define __atomic_store_n(p,x,o) (*(p)=(x))
#define __atomic_load_n(p,o) (*(p))
#define __atomic_fetch_add(p,x,o) (*(p)+=(x))
#define __atomic_compare_exchange_n(p,e,d,w,a,b) (*(p)=(d),true)
#endif

using IOReturn = int;
enum { kIOReturnSuccess, kIOReturnBusy, kIOReturnNotReady, kIOReturnBadArgument, kIOReturnIOError };
@OPS@
int opd2404_panel_auto_hz = 1, opd2404_pen_120hz = 1, opd2404_idle_30hz = 1, opd2404_panel_auto_min_hz = 30;
unsigned opd2404_panel_mode[2] = {0,120}, opd2404_panel_hz_switches;
// The GPU counter is a weak import in the display driver.
#if defined(__clang__) || defined(__GNUC__)
__attribute__((weak))
#endif
volatile unsigned opd2404_gpu_busy_pct = 0;
uint64_t opd2404_panel_auto_stats[16];
struct { bool penInRange; uint64_t lastInputAbs; } padVblank;
struct OSObject {};
struct PadWbTarget {};
struct IOInterruptEventSource {};
struct IOTimerEventSource {
    unsigned delay = 0;
    void setTimeoutMS(unsigned ms) { delay = ms; }
    void cancelTimeout() { delay = 0; }
    void setTimeoutUS(unsigned) {}
};
uint64_t nowUs() { static uint64_t now; return now += 1000; }
uint64_t mach_absolute_time() { return nowUs() * 1000; }
void absolutetime_to_nanoseconds(uint64_t t, uint64_t *v) { *v = t; }
void IOSleep(int) {}
int publishedMode = -1;
void native_legacy_set_refresh_properties(OSObject *) { publishedMode = opd2404_panel_auto_hz; }
struct NativeLegacyDisplay : OSObject {
    unsigned padActivePanelHz = 30, padLastFlushMask = 0, padFrame[2] = {};
    bool padDcsAsleep = false, padBlanked = false, padChangingMode = false, padWbClosing = false;
    bool padDsiHost[2] = {true,true}, padDpu = true, padDeepAsleep = false;
    bool padWbArmed = false, padWbBusy = false, padPending = false;
    unsigned padAsyncConfirmFrames = 0, padAsyncConfirmTarget = 0;
    uint64_t padAutoLastSwapNs = 0, padAutoDtRing[12] = {};
    unsigned padAutoDtCount = 0, padAutoDtHead = 0, failHz = 0, appliedHz = 30;
    static constexpr unsigned kPadLayers = 1;
    struct { bool enabled() { return false; } } padCurVideo[kPadLayers];
    IOTimerEventSource timer, *padAutoHzTimer = &timer, *padTimer = nullptr;
    struct { int modeWaits = 0, modeTimeouts = 0, rollback = 0, rollbackFailures = 0; } padPanelDiag;
    struct Timing { unsigned hz, select; };
    const Timing *padTiming(unsigned hz) {
        static const Timing timings[] = {{30,0},{60,1},{120,2},{144,3}};
        for (const auto &t : timings) if (hz == t.hz) return &t;
        return nullptr;
    }
    bool padSameDcs(unsigned a, unsigned b) { return a == b; }
    bool padSendDcs(unsigned) { return true; }
    bool padConfirmPeriods(const Timing &t) { return failHz != t.hz; }
    void padApplyPeriods(const Timing &t) { appliedHz = t.hz; }
    void padUpdateRefresh(unsigned hz, bool notify = true) {
        padActivePanelHz = hz;
        if (notify) native_legacy_set_refresh_properties(this);
    }
    void setProperty(const char *, unsigned, int) {}
    unsigned padTimingId(unsigned hz) { return hz; }
    void padUpdateDpuPerf(bool) {}
    void padAccountHzResidency(uint64_t) {}
    void padVerifyAsyncHz() {}
    unsigned padRead(unsigned) { return 0; }
    int padColdReset() { return 0; }
    int padSetHsic(unsigned) { return 0; }
    int padSetDither(unsigned) { return 0; }
    int padSetIgc(unsigned) { return 0; }
    int padSetGamut(unsigned) { return 0; }
    int padReleaseDma45() { return 0; }
    int padSetDim(unsigned) { return 0; }
    int padSetCabc(unsigned) { return 0; }
    void padWaitForCapture() {}
    int padWbCapture(unsigned, PadWbTarget *) { return 0; }
    @DISPLAY@
    int request(unsigned hz, PadPanelOp op = PadSetRefresh) {
        return padHzAction(this, (void *)uintptr_t(hz), (void *)uintptr_t(op), nullptr, nullptr);
    }
    void fire() { timer.delay = 0; padAutoHzIdleFired(this, &timer); }
    void latch() { padPending = false; padAutoHzObserveSwap(mach_absolute_time()); }
} d;
unsigned penCommands;
int padIssuePanelCommand(PadPanelOp op, unsigned value) {
    ++penCommands;
    return d.request(value, op);
}
@PEN@

int main() {
    // Failed sync transitions keep both the prior policy and prior timing.
    d.padWbBusy = true;
    assert(d.request(120) == kIOReturnBusy && opd2404_panel_auto_hz == 1);
    d.padWbBusy = false;
    d.padPending = true;
    assert(d.request(120) == kIOReturnBusy && opd2404_panel_auto_hz == 1);
    assert(d.padPanelDiag.modeTimeouts == 1);
    d.padPending = false;
    d.failHz = 120;
    assert(d.request(120) == kIOReturnIOError && d.appliedHz == 30);
    assert(opd2404_panel_auto_hz == 1 && publishedMode == -1);
    d.failHz = 0;
    d.padAutoWakeFired(&d, nullptr, 0);
    assert(d.padActivePanelHz == 120);
    const unsigned switches = opd2404_panel_hz_switches;
    assert(!d.request(120) && publishedMode == 0 && !d.timer.delay);
    assert(!d.request(0) && publishedMode == 1 && d.timer.delay);
    assert(opd2404_panel_hz_switches == switches);
    assert(!d.request(60));
    d.padWbArmed = true;
    assert(d.request(0) == kIOReturnBusy && !opd2404_panel_auto_hz);
    d.padWbArmed = false;

    // Duplicate packets don't enter the command gate. Latch and timer both
    // exercise the real nonblocking switch for entry and restoration.
    for (unsigned hz : {60u, 144u}) {
        assert(!d.request(hz));
        penCommands = 0;
        d.padPending = true;
        for (int n = 0; n < 100; ++n) opd2404_panel_pen_activity(true);
        assert(penCommands == 1 && d.padPenSavedHz == hz && d.timer.delay == 16);
        d.latch();
        assert(d.padActivePanelHz == 120);
        d.padPending = true;
        for (int n = 0; n < 100; ++n) opd2404_panel_pen_activity(false);
        assert(penCommands == 2 && d.padPenSavedHz == hz && d.timer.delay == 16);
        if (hz == 60u) {
            d.padPending = false;
            d.fire();
        } else {
            for (int n = 0; d.timer.delay; ++n) { assert(n < 8); d.fire(); }
            d.latch();
        }
        assert(d.padActivePanelHz == hz && !d.padPenSavedHz && !d.padPenTargetHz);
    }

    // Successful manual changes supersede both active and pending overrides.
    opd2404_panel_pen_activity(true);
    assert(!d.request(60));
    opd2404_panel_pen_activity(true);
    opd2404_panel_pen_activity(false);
    assert(d.padActivePanelHz == 60);
    opd2404_panel_pen_activity(true);
    d.padWbBusy = true;
    opd2404_panel_pen_activity(false);
    assert(d.request(144) == kIOReturnBusy && d.padPenSavedHz == 60);
    for (int n = 0; d.timer.delay; ++n) { assert(n < 8); d.fire(); }
    d.padWbBusy = false;
    d.padResumePenRefresh();
    d.fire();
    assert(d.padActivePanelHz == 60);
    opd2404_panel_pen_activity(true);
    d.padPending = true;
    opd2404_panel_pen_activity(false);
    assert(!d.request(120) && !d.padPenTargetHz);
    d.latch();
    assert(d.padActivePanelHz == 120);

    // Re-enter during a deferred restore. Sleep blocks every register access
    // until wake, even when the pen option was disabled during the stroke.
    assert(!d.request(144));
    opd2404_panel_pen_activity(true);
    d.padPending = true;
    opd2404_panel_pen_activity(false);
    opd2404_panel_pen_activity(true);
    d.latch();
    assert(d.padPenSavedHz == 144 && d.padActivePanelHz == 120);
    d.padBlanked = true;
    opd2404_pen_120hz = 0;
    opd2404_panel_pen_activity(true);
    d.fire();
    assert(d.padPenTargetHz == 144 && d.padActivePanelHz == 120);
    d.padBlanked = false;
    d.padResumePenRefresh();
    d.fire();
    assert(d.padActivePanelHz == 144 && !d.padPenSavedHz);
    opd2404_pen_120hz = 1;
    opd2404_panel_pen_activity(true);
    assert(!d.request(0) && publishedMode == 2);
    d.fire();
    assert(d.padActivePanelHz == 120);
    opd2404_panel_pen_activity(false);
    assert(d.timer.delay && !d.padPenTargetHz && opd2404_panel_auto_hz == 2);
    d.fire();
    assert(d.padActivePanelHz == 60);
    assert(!d.request(0) && publishedMode == 2);
    assert(!d.request(60));
    d.padDsiHost[1] = false;
    opd2404_panel_pen_activity(true);
    assert(d.timer.delay == 16 && d.padActivePanelHz == 60);
    d.padDsiHost[1] = true;
    d.fire();
    assert(d.padActivePanelHz == 120);
    opd2404_panel_pen_activity(false);
    assert(d.padActivePanelHz == 60);
}
