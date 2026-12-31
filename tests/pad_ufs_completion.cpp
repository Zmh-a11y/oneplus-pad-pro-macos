// SPDX-License-Identifier: BSD-2-Clause-Patent
// Deterministic scheduler for test_pad_ufs_completion.py. No wall-clock sleeps.
#include <cassert>
#include <cstdint>
#include <initializer_list>

struct { uint32_t residual, sense; } gRootDiagnostic;
static uint32_t loadBe32 (const uint8_t *p) {
    return uint32_t (p[0]) << 24 | uint32_t (p[1]) << 16 | uint32_t (p[2]) << 8 | p[3];
}
static int hostProtocolError (int reason) { return reason; }
// Another command overwrites the diagnostic before the status check.
#define __atomic_store_n(p, value, order) (*(p) = (value) ? 0U : 4096U)
static int syncStatus (const uint8_t *rsp) {
    uint32_t value = rsp[7], *scsiStatus = &value;
#include "Sync.inc"
    return 0;
}
static int asyncStatus (const uint8_t *rsp) {
    constexpr int kIOReturnSuccess = 0;
    int status = kIOReturnSuccess;
    const uint32_t scsi = rsp[7];
#include "Async.inc"
    return status;
}
#undef __atomic_store_n

// Only one scheduler drives these mocks. Real atomics run in pad_ufs_recover.cpp.
#if defined(_MSC_VER) && !defined(__clang__)
#define __atomic_load_n(p, order) (*(p))
#define __atomic_store_n(p, value, order) (*(p) = (value))
#define __atomic_fetch_add(p, value, order) (*(p) += (value))
#define __atomic_and_fetch(p, value, order) (*(p) &= (value))
#define __atomic_exchange_n(p, value, order) exchangeValue (p, value)
#define __atomic_compare_exchange_n(p, old, value, ...) (*(p) == *(old) && ((*(p) = (value)), true))
template<typename T> T exchangeValue (volatile T *p, T v) { T old = *p; *p = v; return old; }
static unsigned __builtin_ctz (unsigned n) { return n == 1 || n == 3 ? 0 : 1; }
#endif

#include "State.inc"
using event_t = void *;
using wait_result_t = int;
enum { THREAD_UNINT, THREAD_WAITING, THREAD_AWAKENED, THREAD_CONTINUE_NULL, NSEC_PER_USEC = 1000 };
constexpr unsigned kSlots = 2;
struct PadAsyncReq {
    uint32_t state;
    struct { uint32_t bit; } slot;
    uint64_t deadline;
} gPadAsyncReqs[kSlots];
struct { uint32_t hc = 1; } gHost;
static uint32_t gOutstanding, opd2404_ufs_async_rescues;
static uint64_t gSlotIssuedAt[kSlots];
static uint32_t read32 (uint32_t, uint32_t) { return 0; }
static uint32_t padUfsReadOcs (const decltype(PadAsyncReq::slot) &) { return 0; }
static uint32_t padUfsRecoverGeneration () { return 1; }
static bool padUfsRecoverRequest (uint32_t, uint32_t) { return false; }

enum Scenario { Early, Late, FullQueue, Legacy, Expired, IrqBeforeBlock };
static Scenario scenario;
static uint64_t now, waitUntil;
static unsigned wakes, sweeps, cleared, completed[kSlots];
static bool submitted;
struct Finished {};
static uint64_t mach_absolute_time () { return now; }
static void clock_interval_to_deadline (uint32_t n, uint32_t scale, uint64_t *deadline) {
    *deadline = now + uint64_t (n) * scale;
}
static void padUfsNotifyAsyncSubmit ();
static void thread_wakeup (event_t) { ++wakes; }
static int current_thread () { return 0; }
static void clear_wait (int, int) { ++cleared; }
static bool padMcqActive () { return scenario != Legacy; }
static void complete (unsigned s) {
    gOutstanding &= ~(1U << s);
    gPadAsyncReqs[s].state = 2;
    gPadAsyncDoneMask |= 1U << s;
}
static void padMcqPollAllCqs () {
    assert (++sweeps == 1 && now == 2000000);
    if (scenario != Expired) complete (0);
}
static void submit () {
    submitted = true;
    // Slot 1 has a reservation but stalls before issue. Slot 0 succeeds first.
    gPadAsyncInFlight = 2;
    gOutstanding = 1;
    gPadAsyncReqs[0] = {1, {1}, scenario == Expired ? 2000000U : 5000000U};
    padUfsNotifyAsyncSubmit ();
    --gPadAsyncInFlight;  // slot 1 then fails before ringing the doorbell
}
static int assert_wait (event_t, int) {
    assert (!gPadAsyncInFlight && !gPadAsyncDoneMask);
    if (submitted) throw Finished {};
    waitUntil = 0;
    if (scenario == Early) submit ();  // before publication of the idle flag
    return THREAD_WAITING;
}
static int assert_wait_deadline (event_t, int, uint64_t deadline) {
    assert (gPadAsyncInFlight && deadline == 2000000);
    waitUntil = deadline;
    if (scenario == IrqBeforeBlock) complete (0);
    return THREAD_WAITING;
}
static void flood () {
    now += 200000;
    assert (now <= 2000000);
    ++gPadAsyncInFlight;
    complete (1);
}
static void thread_block (int) {
    if (!waitUntil) {
        assert (!submitted && gPadAsyncIdleWait);
        submit ();
        assert (wakes == 1);
    } else if (scenario == FullQueue) flood ();
    else now = waitUntil; // slot 0 never raised its interrupt
}
static void padUfsAsyncFinishSlot (unsigned s, bool timedOut) {
    assert (timedOut == (scenario == Expired));
    ++completed[s];
    --gPadAsyncInFlight;
    gPadAsyncReqs[s].state = 0;
    if (s == 1 && now < 2000000) flood (); // no opportunity to sleep between IRQs
}
#include "Worker.inc"

int main () {
    for (auto status : {syncStatus, asyncStatus}) {
        uint8_t rsp[64] = {};
        assert (status (rsp) == 0 && gRootDiagnostic.residual == 4096);
        rsp[14] = 16;
        assert (status (rsp) == 6 && gRootDiagnostic.residual == 0);
        rsp[14] = 0;
        rsp[1] = 0x20;
        assert (status (rsp) == 6);
        rsp[7] = 8;
        assert (status (rsp) == 0); // BUSY must reach retry policy
    }
    for (Scenario s : {Early, Late, FullQueue, Legacy, Expired, IrqBeforeBlock}) {
        scenario = s;
        submitted = false;
        now = wakes = sweeps = cleared = completed[0] = completed[1] = 0;
        try { padUfsCompletionThread (nullptr, 0); }
        catch (Finished &) {}
        assert (completed[0] == 1 && completed[1] == (s == FullQueue ? 10U : 0U));
        assert (wakes == (s == Early ? 0U : 1U));
        assert (cleared == (s == Early || s == IrqBeforeBlock ? 1U : 0U));
        assert (sweeps == (s == Legacy || s == IrqBeforeBlock ? 0U : 1U));
        assert (!gPadAsyncIdleWait && !gPadAsyncDoneMask && !gPadAsyncInFlight);
    }
    assert (opd2404_ufs_async_rescues == 1);
}
