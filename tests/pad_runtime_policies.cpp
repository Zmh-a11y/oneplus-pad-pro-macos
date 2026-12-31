// SPDX-License-Identifier: BSD-2-Clause-Patent
// Compiled with the actual functions inserted by test_boot_report.py.
#include <cassert>
#include <cstdint>
/* RATE */
/* RETRY */
/* WATTS */
static int gRxLock;
static bool want, cancelAtLock, locked;
static uint64_t gTsfSample, gTsfTicks;
static bool started() { return true; }
static bool radioWanted() { return want; }
static void IOSimpleLockLock(int) {
    assert(!locked);
    locked = true;
    if (cancelAtLock) want = false;
}
static void IOSimpleLockUnlock(int) { assert(locked); locked = false; }
static uint64_t counterTicks() { assert(locked); return 456; }
/* TSF */
int main() {
    assert(!padHighRateWindow(60, 8, 64000000, 80, true));
    assert(!padHighRateWindow(120, 4, 64000000, 15, false));
    assert(!padHighRateWindow(144, 6, 80000000, 15, false));
    assert(padHighRateWindow(120, 8, 64000000, 15, false));
    assert(padHighRateWindow(120, 4, 64000000, 35, false));
    assert(padHighRateWindow(120, 4, 64000000, 15, true));
    assert(padHighRateWindow(120, 4, 32000000, 15, false));
    assert(padHighRateWindow(120, 4, 320000000, 15, false));
    assert(!padHighRateWindow(120, 3, 64000000, 35, false));
    AwdlRetry r{};
    for (unsigned i = 0; i < 20; ++i) assert(r.failed() == (i < 4 ? (250u << i) : 4000u));
    r.reset();
    assert(r.failed() == 250u);
    opd2404_ath12k_awdl_tsf(1);
    assert(!gTsfSample && !gTsfTicks);
    want = true;
    opd2404_ath12k_awdl_tsf(123);
    assert(gTsfSample == 123 && gTsfTicks == 456 && !locked);
    cancelAtLock = true;
    opd2404_ath12k_awdl_tsf(124);
    assert(!want && gTsfSample == 123 && !locked);
    assert(!padVoocAdapterWatts(0x6f) && !padVoocAdapterWatts(0));
    assert(padVoocAdapterWatts(0x2c) == 67);
    assert(padVoocAdapterWatts(0x28) == 65);
}
