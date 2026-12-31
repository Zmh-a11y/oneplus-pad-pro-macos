// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "PadChargePolicy.h"

// OPD2404 project 23926 uses SC8547A (REG_36 = 0x67) on both buses.
// REG_07 bit 2 is not set on the A revision. Bit 0 selects the slave.
enum { kScMasterOff = 0x00, kScSlaveOff = 0x01, kScMasterOn = 0x80, kScSlaveOn = 0x81 };

enum {
    kCode67W = 61, kScStartCode = 10, kScSingleCode = 30,
    kSc8547A = 0x67, kScVbatOvp = (4650-3500)/25,
    // SC8547A UCP deglitch encoding differs from SC8547. Keep the OCP trip.
    kScIbusOcp = 0x10 | ((4500-1200)/300), kScWatchdog = 0x13,
    kScMaxLegMa = 4500, kScFrameTimeoutMs = 650, kScIdentifyMs = 4000, kScMaxBatteryUa = 13500000
};
typedef struct { uint32_t vbus, ibus, vbat, dieDeciC, vsys; } PadPumpAdc;
typedef struct {
    bool wall, fresh, limitOk, dual, fault;
    int soc, tempDeciC;
    uint32_t cellMv;
    PadPumpAdc leg[2];
    bool buckReady;
} PadSvoocInputs;
enum PadSvoocPhase { PadVoocIdle, PadVoocHello, PadVoocModelHi, PadVoocModelLo,
                     PadVoocAdjust, PadVoocRun, PadVoocGiveBack };
typedef struct {
    enum PadSvoocPhase phase;
    uint8_t model, code, adjustments;
    uint16_t reply, predata, challenge, echo;
    uint8_t curveRows, echoFrames, checkTries, changePolls;
    bool curveSent, checked, buckReady, allowed, declined;
} PadSvoocState;

enum PadVoocFault {
    PadVoocOk, PadVoocPort, PadVoocTimeout, PadVoocGauge, PadVoocLimit,
    PadVoocIo, PadVoocProtection, PadVoocFrame, PadVoocBuck, PadVoocStop, PadVoocArm
};
static inline const char *padVoocFaultName(unsigned fault) {
    static const char *const names[] = {
        "ok", "port", "timeout", "gauge", "limit", "i2c", "protection", "frame", "buck", "stop", "arm"
    };
    return fault < sizeof(names) / sizeof(names[0]) ? names[fault] : "unknown";
}
static inline const char *padVoocPhaseName(unsigned phase) {
    static const char *const names[] = {"idle", "hello", "model-hi", "model-lo", "adjust", "run", "exit"};
    return phase < sizeof(names) / sizeof(names[0]) ? names[phase] : "unknown";
}
static inline uint16_t padScAdc12(uint8_t hi, uint8_t lo) {
    return (uint16_t)(((hi & 15u) << 8) | lo);
}
static inline PadPumpAdc padScAdc(uint16_t bus, uint16_t current, uint16_t cell, uint16_t die) {
    PadPumpAdc a = {bus*375u/100u, (current*1875u+999u)/1000u,
                    (cell*125u+99u)/100u, die*5u, 0};
    return a;
}
static inline uint32_t padPumpPowerMw(const PadPumpAdc *a) {
    return (uint32_t)(((uint64_t)a[0].vbus*a[0].ibus + (uint64_t)a[1].vbus*a[1].ibus)/1000u);
}
// OnePlusOSS oplus_chg_vooc.c adapter_id_table. Model ratings are independent
// of the OPD2404 current ceiling (100 mA units at 11 V).
static inline uint8_t padVoocAdapterWatts(uint8_t id) {
    static const struct { uint8_t first, last, watts; } ratings[] = {
        {0x11, 0x12, 50}, {0x14, 0x14, 65}, {0x1a, 0x1b, 33}, {0x1c, 0x1c, 45}, {0x1d, 0x1e, 44},
        {0x21, 0x21, 50}, {0x22, 0x22, 44}, {0x23, 0x23, 50}, {0x24, 0x27, 55}, {0x28, 0x28, 65},
        {0x2a, 0x2a, 65}, {0x2b, 0x2b, 66}, {0x2c, 0x2e, 67}, {0x31, 0x31, 50}, {0x32, 0x32, 120},
        {0x33, 0x33, 50}, {0x35, 0x35, 65}, {0x36, 0x36, 66}, {0x37, 0x3a, 88}, {0x3b, 0x3e, 100},
        {0x47, 0x48, 120}, {0x49, 0x4a, 33}, {0x4b, 0x4e, 80}, {0x51, 0x51, 125}, {0x61, 0x61, 33},
        {0x62, 0x62, 50}, {0x63, 0x63, 65}, {0x64, 0x64, 66}, {0x65, 0x65, 80}, {0x66, 0x66, 65},
        {0x67, 0x68, 125}, {0x69, 0x6a, 100}, {0x6b, 0x6b, 120}, {0x6c, 0x6d, 67}, {0x6e, 0x6e, 65},
    };
    for (unsigned i = 0; i < sizeof(ratings)/sizeof(ratings[0]); ++i)
        if (id >= ratings[i].first && id <= ratings[i].last) return ratings[i].watts;
    return 0;
}
static inline uint8_t padVoocAdapterCap(uint8_t id) {
    const unsigned watts = padVoocAdapterWatts(id);
    if (!watts) return 0;
    if (watts >= 67) return kCode67W;
    return (uint8_t)((watts * 10u) / 11u);
}
static inline bool padVoocAdapter67(uint8_t id) {
    return padVoocAdapterWatts(id) == 67;
}
static inline bool padVoocIdentified(const PadSvoocState *s) {
    return s->checked && s->curveSent && padVoocAdapterCap(s->model) > 0 &&
           !s->echoFrames && !s->curveRows && s->phase != PadVoocIdle && s->phase != PadVoocGiveBack;
}
// Conservative envelope of oplus-chg-23926.dtsi svooc_charge_strategy.
// Use gauge voltage, never the remote pump pin, for the battery curve.
// Intersect it with the existing thermal, user, model and per-leg gates.
static inline uint8_t padVoocCellCap(int soc, int deciC, uint32_t cellMv) {
    if (soc < 0 || soc >= 90 || cellMv < 3404 || cellMv >= opd2404_charge_float_mv(deciC)) return 0;
    unsigned cap = opd2404_charge_request_code(deciC);
    unsigned band = deciC <= 160 ? 40u : deciC < 180 || deciC >= 350 ? 50u : 61u;
    if (soc >= 85) band = deciC < 180 ? 20u : 30u;
    else if (soc >= 75) band = deciC <= 160 ? 25u : deciC < 180 ? 30u : 40u;
    if (deciC >= 420 && band > 20u) band = 20u;
    if (deciC <= 160 && cellMv >= 4180 && band > 25u) band = 25u;
    if (deciC < 180 && cellMv >= 4200 && band > 30u) band = 30u;
    if (cellMv >= 4250 && band > 40u) band = 40u;
    if (cellMv >= 4400 && band > 30u) band = 30u;
    return (uint8_t)(cap < band ? cap : band);
}

static inline uint8_t padVoocCeiling(const PadSvoocInputs *p) {
    if (!p || !p->fresh || !p->wall || !p->limitOk || !p->dual || p->fault) return 0;
    unsigned code = padVoocCellCap(p->soc, p->tempDeciC, p->cellMv);
    if (!code) return 0;
    // Pump pins can read above the gauge cell voltage under direct-charge load.
    const uint32_t pinLimitMv = p->tempDeciC >= 450 ? 4300u : 4550u;
    for (unsigned i = 0; i < 2; ++i) {
        const PadPumpAdc *a = &p->leg[i];
        if (a->dieDeciC >= 950 || a->vbus < 4000 || a->vbus > 11000) return 0;
        if (a->dieDeciC >= 850 && code > 30) code = 30;
        if (a->ibus > kScMaxLegMa) return 0; // no grace period on an overloaded leg
        // 3500 mA is the software balancing threshold, not the hardware OCP.
        if (a->ibus > 3500 && code > 30) code = 30;
        // On OPD2404 only the master has remote VBATSNS.
        if (i == 1 && a->vbat < 500u) continue;
        if (a->vbat < 3100u || a->vbat >= pinLimitMv ||
            a->vbat > p->cellMv + 450u || a->vbat + 450u < p->cellMv) return 0;
        if (a->vbat >= 4460u && code > 15) code = 15;
    }
    if (p->leg[0].vbus > p->leg[1].vbus + 600u || p->leg[1].vbus > p->leg[0].vbus + 600u ||
        p->leg[0].ibus+p->leg[1].ibus > 6100 || padPumpPowerMw(p->leg) > 67000) return 0;
    return (uint8_t)(code > kCode67W ? (unsigned)kCode67W : code);
}

// 按线上传输顺序反转十位，低字节先写入 0x2c。
static inline uint16_t padVoocWire(unsigned bits, bool shifted) {
    unsigned raw = 1u | ((bits & 127u) << 3);
    unsigned wire = 0;
    for (unsigned i = 0; i < 10; ++i) wire = (wire << 1) | ((raw >> i) & 1u);
    if (shifted) wire >>= 1;
    return (uint16_t)(((wire & 255u) << 8) | (wire >> 8));
}
static inline unsigned padVoocBits(unsigned value) {
    unsigned bits = 0;
    for (unsigned i = 0; i < 7; ++i) bits = (bits << 1) | ((value >> i) & 1u);
    return bits;
}
// 通信检查分两帧发出，后四帧按高位在前核对回显。
static inline unsigned padVoocCheckBits(uint16_t value, unsigned part) {
    static const uint8_t order[2][7] = {{6,4,14,0,8,12,2}, {3,13,5,9,10,1,11}};
    unsigned bits = 0;
    for (unsigned i = 0; i < 7; ++i) bits |= ((value >> order[part][i]) & 1u) << i;
    return bits;
}
static inline bool padVoocAbort(PadSvoocState *s) {
    s->phase = PadVoocGiveBack;
    s->code = 0;
    s->allowed = false;
    s->declined = false;
    s->changePolls = 0;
    s->reply = padVoocWire(0, false);
    s->predata = false;
    return false;
}
static inline bool padVoocStep(PadSvoocState *s, const PadSvoocInputs *p, uint8_t rx,
                               uint8_t flags, uint8_t pathCap) {
    if (!s) return false;
    uint8_t cap = padVoocCeiling(p);
    if (!cap || !pathCap || (flags & 0x58u) || !(flags & 2u) || s->phase == PadVoocGiveBack)
        return padVoocAbort(s);
    bool shifted = false;
    const bool syncing = s->phase < PadVoocRun;
    if ((rx >> 5) != 4 && !(syncing && (rx >> 5) == 5)) {
        const unsigned head = (rx >> 4) & 7u;
        if (head != 4 && !(syncing && head == 5)) return padVoocAbort(s);
        shifted = true;
    }
    const unsigned cmd = (rx >> (shifted ? 0 : 1)) & 15u;
    unsigned bits = 0;
    s->predata = 0;
    s->declined = false;
    if (s->phase == PadVoocRun) {
        const uint8_t modelCap = padVoocAdapterCap(s->model);
        if (!modelCap) return padVoocAbort(s);
        if (cap > modelCap) cap = modelCap;
        if (cap > pathCap) cap = pathCap;
    }
    if (s->echoFrames) {
        if (--s->echoFrames == 4) bits = padVoocCheckBits(s->challenge, 1);
        else {
            s->echo = (uint16_t)((s->echo << 4) | cmd);
            if (!s->echoFrames) {
                if ((s->echo & 0xfefeu) != ((s->challenge & 0x7f7fu) << 1)) return padVoocAbort(s);
                s->checked = true;
            }
            bits = 4;
        }
    } else if (s->curveRows) {
        // OPD2404 原机 svooc_batt_sys_curve，每行七位，末行先发。
        static const uint8_t curve[] = {10, 15, 44, 15, 104, 15};
        // OnePlus project 23926 checks the six continuation commands
        // once the model and communication check have both completed.
        static const uint8_t commands[] = {1, 1, 2, 2, 3, 3};
        if (s->curveRows > sizeof(curve) ||
            (s->checked && s->model && cmd != commands[sizeof(curve)-s->curveRows]))
            return padVoocAbort(s);
        bits = curve[--s->curveRows];
        if (!s->curveRows) s->curveSent = true;
    } else if (s->phase == PadVoocModelHi) {
        s->model = (uint8_t)(cmd << 4);
        s->phase = PadVoocModelLo;
        bits = 4;
    } else if (s->phase == PadVoocModelLo) {
        s->model = (uint8_t)((s->model | cmd) & 0x7f);
        if (!padVoocAdapterCap(s->model)) return padVoocAbort(s);
        s->phase = PadVoocAdjust;
        bits = 4;
    } else if (cmd == 4 && s->phase < PadVoocRun) {
        if (s->phase == PadVoocIdle) s->phase = PadVoocHello;
        s->allowed = padVoocIdentified(s) && s->buckReady;
        s->declined = padVoocIdentified(s) && !s->buckReady;
        bits = s->allowed ? 7 : 6;
        if (s->allowed) s->predata = 0x2002;
    } else if (cmd == 5 && s->phase != PadVoocIdle && s->phase < PadVoocRun && !s->allowed) {
        // A different model must never inherit the grant sent to a previous one.
        s->model = 0;
        s->phase = PadVoocModelHi;
        bits = 10;
    } else if (cmd == 12 && s->phase != PadVoocIdle && s->phase < PadVoocRun &&
               !s->allowed && s->checkTries < 3) {
        ++s->checkTries;
        s->checked = false;
        s->echoFrames = 5;
        s->echo = 0;
        bits = padVoocCheckBits(s->challenge, 0);
    } else if (cmd == 13 && s->phase != PadVoocIdle && !s->allowed) {
        s->curveRows = 6;
        s->curveSent = false;
        bits = 12;
    } else if (cmd == 1 && s->phase != PadVoocIdle) {
        const PadPumpAdc *master = &p->leg[0];
        int32_t mv = (int32_t)(master->vbat >= 3300 ? master->vbat : p->cellMv);
        if (s->phase == PadVoocRun && master->vbus >= 6000) {
            const int32_t vsys = (int32_t)(master->vsys >= 3000 ? master->vsys : master->vbat);
            const int32_t ibusTot = (int32_t)(master->ibus + p->leg[1].ibus);
            mv = (int32_t)(master->vbus / 2u) - (vsys - (int32_t)master->vbat) / 4 -
                 (ibusTot * 75) / 1000;
        }
        if (mv < 3404) mv = 3404;
        if (mv > 4654) mv = 4654;
        // Some adapters keep polling voltage until explicitly asked for a
        // new current query. Never send this marker before confirmed delivery.
        if (s->phase == PadVoocRun && s->allowed && s->buckReady &&
            padVoocIdentified(s) && s->code && pathCap > kScStartCode &&
            s->code != cap && s->changePolls < 5) {
            ++s->changePolls;
            bits = 0x7fu;
        } else bits = padVoocBits((uint32_t)(mv - 3404) / 10u);
        s->predata = padVoocWire(bits, shifted);
    } else if (cmd == 2 && padVoocIdentified(s) && s->allowed && s->buckReady && s->phase < PadVoocRun) {
        s->phase = PadVoocAdjust;
        int delta = (int)p->leg[0].vbus - (int)p->leg[0].vbat*2;
        if (++s->adjustments > 80) return padVoocAbort(s);
        if (delta < 100) bits = 4;
        else if (delta > 200) bits = 2;
        else {
            s->phase = PadVoocRun;
            bits = 6;
        }
    } else if (cmd == 3 && s->phase == PadVoocRun && s->allowed && s->buckReady) {
        s->changePolls = 0;
        unsigned ramp = s->code ? s->code + 3u : (unsigned)kScStartCode;
        s->code = (uint8_t)(ramp < cap ? ramp : cap);
        bits = padVoocBits(s->code);
    } else if (cmd != 10 || s->phase == PadVoocIdle) return padVoocAbort(s);
    s->reply = padVoocWire(bits, shifted);
    return true;
}
