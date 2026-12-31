// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

// Numeric values are part of the PADBTLIV / firmware picker protocol.
// A phase describes evidence, not a percentage or an inferred root cause.
struct PadBootHealth {
    uint32_t frames, latches, gpu, ready, poisoned, lost, data, session;
    uint64_t copies;

    unsigned phase() const {
        if (poisoned || lost || (data & 0x80u)) return 8;
        if (session & 4u) return 7;
        if (latches || copies) return 6;
        if ((session & 3u) == 3u) return 5;
        if (session & 1u) return 4;
        if (gpu) return 3;
        if (data == 6u) return 2;
        return ready ? 1u : 0u;
    }
};

// A delayed poll is not evidence of a continuous fault. Suspend/resume,
// recovery and a stopped clock all begin a fresh observation window.
struct PadBootFaultWindow {
    uint64_t first, last;
    bool active;

    bool expired(bool failed, uint64_t nowMs) {
        if (!failed) {
            active = false;
            return false;
        }
        if (!active || nowMs < last || nowMs - last > 8000u) first = nowMs;
        active = true;
        last = nowMs;
        return nowMs - first >= 12000u;
    }
};
