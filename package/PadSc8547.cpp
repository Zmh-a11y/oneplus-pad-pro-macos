// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 Dual SC8547A Charge-Pump / VOOCPHY I2C Controller (Master SE2 @ 0x988000, Slave SE0 @ 0x980000).
// Matches stock oplus_chg_v2.ko sc8547_voocphy_hw_setting(SETTING_REASON_PDQC) and
// sc8547_slave_hw_setting(SETTING_REASON_PDQC) so PM8550B 9V PD/QC negotiation never trips SC8547A OVP
// or conflicts with VOOCPHY D+/D- lines.
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <libkern/c++/OSSharedPtr.h>
#include <libkern/libkern.h>
#include <stdint.h>
#include "GeniI2c.h"
#include "PadQupSerialVote.h"
#include "PadChargePolicy.h"
#include "PadBattery.h"
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include <IOKit/IOService.h>
#include <IOKit/pwr_mgt/RootDomain.h>
#include <kern/thread.h>
#include <kern/sched_prim.h>
#include <mach/mach_time.h>

extern "C" {
IOReturn armcpu_spi_share(uint32_t, void (*)(void *), void *) __attribute__((weak_import));
void opd2404_cpuidle_latency_hold(uint32_t);
void opd2404_cpuidle_latency_release();
bool opd2404_usb_active(void) __attribute__((weak_import));
bool opd2404_usb_device_enumerated(void) __attribute__((weak_import));
bool opd2404_dp_is_active(void) __attribute__((weak_import));
bool qcom_ucsi_power_source(void) __attribute__((weak_import));
bool qcom_ucsi_connection(uint32_t *, uint32_t *) __attribute__((weak_import));
}

extern "C" int opd2404_charge_limit_pct __attribute__((weak_import));

namespace {

// SM8650 (OPD2404) stock FDT + gcc-pineapple.c constants for QUP I2C Hub SE2 (Master) and SE0 (Slave)
constexpr uint64_t kGcc = 0x00100000ULL;
constexpr uint64_t kTlmm = 0x0f100000ULL;
constexpr uint64_t kSe[2] = { 0x00988000ULL, 0x00980000ULL }; // [0]=Master (SE2), [1]=Slave (SE0)
constexpr uint64_t kSeSize = 0x4000ULL;
constexpr uint8_t kSc8547Addr = 0x6fu;

// GCC_QUPV3_I2C_S_AHB (BIT 7), CORE (BIT 8), S0 (BIT 10, 0x17004/0x17008), S2 (BIT 12, 0x1703c/0x17040)
constexpr uint32_t kGccVoteOff = 0x52008u;
constexpr uint32_t kGccVoteBits = (1u << 7) | (1u << 8) | (1u << 10) | (1u << 12);
constexpr uint32_t kGccRcg[2] = { 0x17040u, 0x17008u };
constexpr uint32_t kGccHalts[4] = { 0x23000u, 0x23004u, 0x1703cu, 0x17004u };

// GENI I2C Hub 400 kHz timing from stock i2c-msm-geni.ko (verified on OPD2404 PadAudio.cpp)
constexpr uint32_t kHubClkCfg = (2u << 4) | 1u;                      // 0x21
constexpr uint32_t kHubSclCounters = (7u << 20) | (10u << 10) | 24u; // 0x00702818

struct Region {
    OSSharedPtr<IOMemoryMap> keep;
    uintptr_t va = 0;
};

struct Sc8547State {
    IOLock *lock = nullptr;
    Region gcc17, gcc23, gccVote;
    Region pins[4], irqPin;
    uint32_t irqCount = 0;
    bool irqAttached = false;
    Region se[2];
    GeniI2c bus[2];
    bool initialized = false;
    bool ready = false;
    bool workerStarted = false, session = false, pumps = false, latency = false;
    bool slavePumps = false;
    bool ucpArmed[2] = {};
    uint8_t slaveLowStreak = 0;
    uint64_t slaveSettleUntil = 0;
    uint8_t armStep = 0;
    uint8_t lastR0f[2] = {};
    bool giveBack = false, stopFailed = false, routeRequested = false;
    IOPMDriverAssertionID assertion = 0;
    PadSvoocState phy{};
    PadSvoocInputs input{};
    uint64_t derateUntil = 0, gaugeUntil = 0, rxUntil = 0, adcAt = 0, feedAt = 0;
    uint32_t frames = 0, cutoffs = 0, generation = 0;
    uint32_t frameBase = 0;
    uint64_t identifyUntil = 0;
    PadVoocFault fault = PadVoocOk;
    bool present[2] = {};
    uint8_t devId[2] = {};
    uint8_t reg04[2] = {};
    uint8_t reg07[2] = {};
    uint8_t reg2b[2] = {};
    uint32_t pdqcCalls = 0;
    uint32_t i2cFail = 0;
    unsigned probeAttempts = 0, workerAttempts = 0;
    int stage = 0;
    PadChargeLimitState limitState = { false, OPD2404_CHARGE_LIMIT_DEFAULT_PCT };
    PadChargePolicyDecision lastPolicy = {};
    uint8_t activeProtocol = PAD_CHARGE_PROTO_NONE;
    uint8_t lastSessionProtocol = PAD_CHARGE_PROTO_NONE;
    uint32_t activePowerMw = 0;
    bool masterConfirmed = false, slaveConfirmed = false, rampReady = false;
    uint32_t activeSessionPeakMw = 0;
    uint32_t peakPowerMw = 0;
    uint32_t lastSessionPeakMw = 0;
    int lastSocPct = -1;
    int lastTempDeciC = 250;
};

Sc8547State gSc;

bool mapRegion(uint64_t phys, uint64_t length, Region &region)
{
    if (region.va) return true; // Each Region has one fixed board address.
    IODeviceMemory *memory = IODeviceMemory::withRange(phys, length);
    if (!memory) return false;
    region.keep = OSSharedPtr<IOMemoryMap>(memory->map(kIOMapAnywhere | kIOMapInhibitCache), OSNoRetain);
    memory->release();
    region.va = region.keep ? static_cast<uintptr_t>(region.keep->getVirtualAddress()) : 0;
    return region.va != 0;
}

inline uint32_t rd32(uintptr_t base, uint32_t reg) { return *reinterpret_cast<volatile uint32_t *>(base + reg); }
inline void wr32(uintptr_t base, uint32_t reg, uint32_t value)
{
    *reinterpret_cast<volatile uint32_t *>(base + reg) = value;
    __asm__ volatile("dsb sy" ::: "memory");
}

uint32_t ioRd(void *ctx, uint32_t reg) { return rd32(reinterpret_cast<uintptr_t>(ctx), reg); }
void ioWr(void *ctx, uint32_t reg, uint32_t value)
{
    if (reg == GENI_SE_IRQ_EN) value &= ~GENI_SE_M_IRQ_EN;
    wr32(reinterpret_cast<uintptr_t>(ctx), reg, value);
}

int geniPoll(GeniI2c &g)
{
    for (unsigned attempt = 0; attempt < 2; ++attempt) {
        for (unsigned i = 0; i < (gSc.latency ? 150u : 4000u); ++i) {
            const int r = geni_i2c_poll(&g);
            if (r == GeniDone) return 0;
            if (r == GeniFailed) { ++gSc.i2cFail; return -1; }
            IODelay(10);
        }
        if (geni_i2c_timeout(&g) == GeniDone) return 0;
    }
    ++gSc.i2cFail;
    return -2;
}

bool scReadReg(unsigned idx, uint8_t reg, uint8_t &val)
{
    if (idx >= 2 || !gSc.se[idx].va) return false;
    if (geni_i2c_start_read(&gSc.bus[idx], reg) != 0) { ++gSc.i2cFail; return false; }
    if (geniPoll(gSc.bus[idx]) != 0) return false;
    val = gSc.bus[idx].data;
    return true;
}

bool scWriteReg(unsigned idx, uint8_t reg, uint8_t val)
{
    if (idx >= 2 || !gSc.se[idx].va) return false;
    if (geni_i2c_start_write(&gSc.bus[idx], reg, val) != 0) { ++gSc.i2cFail; return false; }
    return geniPoll(gSc.bus[idx]) == 0;
}

bool scReadWord(unsigned idx, uint8_t reg, uint16_t &value)
{
    if (geni_i2c_start_read_bytes(&gSc.bus[idx], &reg, 1, 2) || geniPoll(gSc.bus[idx])) return false;
    value = uint16_t(gSc.bus[idx].rx);
    return true;
}

bool scWriteWord(uint8_t reg, uint16_t value)
{
    const uint8_t data[] = {reg, uint8_t(value), uint8_t(value >> 8)};
    return !geni_i2c_start_write_bytes(&gSc.bus[0], data, sizeof(data)) && !geniPoll(gSc.bus[0]);
}

// 原机 GPIO59 接主泵低有效中断。共享汇总线只应答本引脚，I2C 留给工作线程。
void phyInterrupt(void *)
{
    const uintptr_t pin = gSc.irqPin.va;
    if (!(rd32(pin, 12) & 1)) return;
    wr32(pin, 12, 0);
    __atomic_add_fetch(&gSc.irqCount, 1u, __ATOMIC_RELAXED);
    thread_wakeup(event_t(&gSc.session));
}

void phyInterruptEnable(bool enable)
{
    if (!gSc.irqAttached) return;
    const uintptr_t pin = gSc.irqPin.va;
    const uint32_t cfg = (rd32(pin, 8) & ~0x71fu) | (3u << 8) | (2u << 2) | (1u << 4);
    wr32(pin, 8, cfg);
    wr32(pin, 12, 0);
    if (enable) wr32(pin, 8, cfg | 1u);
}

bool setupPins()
{
    // Master SE2: gpio68 (SDA), gpio69 (SCL); Slave SE0: gpio64 (SDA), gpio65 (SCL).
    // Stock FDT: function i2chub0_se{0,2} = mux 1, 2 mA drive (0<<6), internal pull-up (3).
    const unsigned i2cPins[4] = { 68, 69, 64, 65 };
    for (unsigned i = 0; i < 4; ++i) {
        if (!mapRegion(kTlmm + static_cast<uint64_t>(i2cPins[i]) * 0x1000ULL, 0x1000, gSc.pins[i]))
            return false;
        wr32(gSc.pins[i].va, 0, (1u << 2) | 3u);
    }
    return true;
}

bool setupClocks()
{
    if (!mapRegion(kGcc + 0x17000ULL, 0x1000, gSc.gcc17) ||
        !mapRegion(kGcc + 0x23000ULL, 0x1000, gSc.gcc23) ||
        !mapRegion(kGcc + 0x52000ULL, 0x1000, gSc.gccVote))
        return false;

    for (uint32_t rcg : kGccRcg) {
        const uint32_t off = rcg & 0xfffu;
        wr32(gSc.gcc17.va, off + 4u, 0u); // 19.2 MHz BI_TCXO
        wr32(gSc.gcc17.va, off, rd32(gSc.gcc17.va, off) | 1u);
        for (unsigned i = 0; i < 1000 && (rd32(gSc.gcc17.va, off) & 1u); ++i) IODelay(5);
    }

    auto *voteReg = reinterpret_cast<volatile uint32_t *>(gSc.gccVote.va + (kGccVoteOff & 0xfffu));
    if (padUpdateQupSerialVotes(voteReg, kGccVoteBits, kGccVoteBits) == UINT32_MAX) return false;

    bool ok = false;
    for (unsigned i = 0; i < 2000 && !ok; ++i) {
        ok = true;
        for (uint32_t reg : kGccHalts) {
            const uintptr_t page = ((reg >> 12) == 0x23u) ? gSc.gcc23.va : gSc.gcc17.va;
            const uint32_t v = rd32(page, reg & 0xfffu);
            if ((v & (1u << 31)) && !(v & 2u)) ok = false;
        }
        if (!ok) IODelay(10);
    }
    return ok;
}

bool setupBus(unsigned b)
{
    if (!mapRegion(kSe[b], kSeSize, gSc.se[b])) return false;
    const uintptr_t se = gSc.se[b].va;
    const uint32_t proto = (rd32(se, GENI_FW_REVISION) >> 8) & 0xffu;
    if (proto != GENI_PROTO_I2C) return false;

    wr32(se, 0x28u, rd32(se, 0x28u) | 0x7fu);   // GENI_CGC_CTRL
    wr32(se, 0xe30u, rd32(se, 0xe30u) | 0xfu);  // SE_DMA_GENERAL_CFG
    wr32(se, 0x24u, 0x7fu);                     // GENI_OUTPUT_CTRL
    wr32(se, 0x20u, 1u);                        // GENI_FORCE_DEFAULT_REG
    wr32(se, 0xe18u, 0u);                       // SE_GSI_EVENT_EN
    wr32(se, GENI_SE_IRQ_EN, rd32(se, GENI_SE_IRQ_EN) & ~GENI_SE_M_IRQ_EN);
    wr32(se, GENI_CLK_CFG, kHubClkCfg);
    wr32(se, GENI_SCL_COUNTERS, kHubSclCounters);

    const GeniIo io = { ioRd, ioWr, reinterpret_cast<void *>(se) };
    uint32_t cfg = 0;
    return geni_i2c_prepare(&gSc.bus[b], &io, kSc8547Addr, &cfg) == 0;
}

bool refreshRegsLocked(unsigned idx)
{
    if (!gSc.present[idx]) return false;
    const bool ovp = scReadReg(idx, 0x04u, gSc.reg04[idx]);
    const bool ctrl = scReadReg(idx, 0x07u, gSc.reg07[idx]);
    const bool phy = scReadReg(idx, 0x2bu, gSc.reg2b[idx]);
    return ovp && ctrl && phy;
}

// OnePlusOSS SM8650 project 23926, sc8547{,_slave}_pdqc_hw_setting.
// REG_04 is VBUS (6 V + 50 mV/step). The DTS ovp_reg is for REG_00,
// not REG_04: 0x36 there would trip at 8.7 V on a normal 9 V contract.
constexpr uint8_t kScPdqcVbusOvp = 0x50;
bool verifyIdleLocked(unsigned i)
{
    return refreshRegsLocked(i) && gSc.reg04[i] == kScPdqcVbusOvp &&
        !(gSc.reg2b[i] & 0x80u) && (gSc.reg07[i] & 0x85u) == (i ? kScSlaveOff : kScMasterOff);
}

bool applyPdqcLocked()
{
    if (!gSc.present[0] || !gSc.present[1]) return false;
    bool safe = true;
    // Master SC8547A (oplus_chg_v2.ko sc8547_voocphy_hw_setting case 5 = SETTING_REASON_PDQC)
    if (gSc.present[0]) {
        bool ok = scWriteReg(0, 0x00u, 0x2eu) &&
                  scWriteReg(0, 0x04u, kScPdqcVbusOvp) &&
                  scWriteReg(0, 0x02u, 0x01u) &&
                  scWriteReg(0, 0x07u, kScMasterOff) &&
                  scWriteReg(0, 0x09u, 0x10u) &&
                  scWriteReg(0, 0x11u, 0x00u) &&
                  scWriteReg(0, 0x2bu, 0x00u);
        safe = verifyIdleLocked(0) && ok && safe;
    }
    // Slave SC8547A (oplus_chg_v2.ko sc8547_slave_hw_setting case 5 = SETTING_REASON_PDQC)
    if (gSc.present[1]) {
        bool ok = scWriteReg(1, 0x02u, 0x01u) &&
                  scWriteReg(1, 0x04u, kScPdqcVbusOvp) &&
                  scWriteReg(1, 0x07u, kScSlaveOff) &&
                  scWriteReg(1, 0x09u, 0x00u) &&
                  scWriteReg(1, 0x11u, 0x00u) &&
                  scWriteReg(1, 0x2bu, 0x00u);
        safe = verifyIdleLocked(1) && ok && safe;
    }
    ++gSc.pdqcCalls;
    return safe;
}

bool verifiedMask(unsigned i, uint8_t reg, uint8_t val, uint8_t mask);

void initLocked()
{
    if (gSc.initialized) return;
    gSc.initialized = true;
    // Retry only missing buses before GLINK begins negotiating. A readable
    // wrong chip, an uncertain shutdown, or a failed readback is terminal.
    bool pins = false, clocks = false;
    for (unsigned attempt = 0; attempt < 3; ++attempt) {
        if (attempt) IOSleep(20u * attempt);
        ++gSc.probeAttempts;
        if (!pins && !(pins = setupPins())) { gSc.stage = -1; continue; }
        if (!clocks && !(clocks = setupClocks())) { gSc.stage = -2; continue; }
        gSc.stage = -3;
        bool wrongId = false;
        for (unsigned i = 0; i < 2; ++i) {
            if (gSc.present[i] || !setupBus(i)) continue;
            uint8_t id = 0;
            if (!scReadReg(i, 0x36u, id)) continue;
            gSc.devId[i] = id;
            if (id != kSc8547A) { wrongId = true; continue; }
            gSc.present[i] = true;
            // Stop a known pump immediately, even if its peer is missing.
            if (!refreshRegsLocked(i) || ((gSc.reg07[i] | gSc.reg2b[i]) & 0x80u))
                gSc.giveBack = true;
            const bool off = verifiedMask(i, 0x07u, i ? kScSlaveOff : kScMasterOff, 0x85u);
            if (!verifiedMask(i, 0x2bu, 0x00u, 0x80u) || !off) gSc.stopFailed = true;
        }
        if (gSc.stopFailed) { gSc.stage = -5; return; }
        if (wrongId) { gSc.stage = -4; return; }
        if (gSc.present[0] && gSc.present[1]) break;
    }
    if (!gSc.present[0] || !gSc.present[1]) return;
    if (!applyPdqcLocked()) { gSc.stopFailed = true; gSc.stage = -5; return; }
    if (&armcpu_spi_share &&
        mapRegion(kTlmm + 59u * 0x1000u, 0x1000, gSc.irqPin) &&
        !(rd32(gSc.irqPin.va, 8) & 1u) &&
        armcpu_spi_share(240, phyInterrupt, nullptr) == kIOReturnSuccess) {
        wr32(gSc.irqPin.va, 0, (rd32(gSc.irqPin.va, 0) & ~0x3ffu) | 3u);
        gSc.irqAttached = true;
        phyInterruptEnable(false);
    }
    gSc.ready = true;
    gSc.stage = 4;
}


bool portClear()
{
    uint32_t status = 0, generation = 0;
    return &qcom_ucsi_connection && qcom_ucsi_connection(&generation,&status) &&
        padWallSink(status) && generation == gSc.generation &&
        &opd2404_usb_device_enumerated && !opd2404_usb_device_enumerated() &&
        &opd2404_dp_is_active && !opd2404_dp_is_active() &&
        &qcom_ucsi_power_source && !qcom_ucsi_power_source();
}

bool scUpdateBits(unsigned i, uint8_t reg, uint8_t mask, uint8_t val)
{
    uint8_t tmp = 0;
    return scReadReg(i, reg, tmp) &&
           scWriteReg(i, reg, uint8_t((tmp & ~mask) | (val & mask))) &&
           scReadReg(i, reg, tmp) && (tmp & mask) == (val & mask);
}

bool verifiedMask(unsigned i, uint8_t reg, uint8_t val, uint8_t mask)
{
    uint8_t rd = 0;
    return scWriteReg(i, reg, val) && scReadReg(i, reg, rd) &&
           ((rd & mask) == (val & mask));
}

bool sampleLeg(unsigned i, PadPumpAdc &adc)
{
    const bool legOn = i ? gSc.slavePumps : gSc.pumps;
    // Ignore REG_0E live levels and check REG_0F only while this leg is enabled.
    if (legOn) {
        uint8_t r0f = 0;
        if (!scReadReg(i, 0x0fu, r0f)) return false;
        gSc.lastR0f[i] = r0f;
        if (r0f & 0xf8u) return false;
    }
    uint8_t ctrl, wd;
    const uint8_t expected = i ? (legOn ? kScSlaveOn : kScSlaveOff) :
                                 (legOn ? kScMasterOn : kScMasterOff);
    if (!scReadReg(i, 0x07u, ctrl) || (ctrl & 0x85u) != expected) return false;
    if (!scReadReg(i, 0x09u, wd) || (legOn && !(wd & 0x07u))) return false;
    auto readPair = [&](uint8_t reg, uint8_t highMask, uint16_t &value) {
        // A continuous conversion can roll the high byte during a two-byte read.
        for (unsigned attempt = 0; attempt < 3; ++attempt) {
            uint16_t pair;
            uint8_t check;
            if (!scReadWord(i, reg, pair) || !scReadReg(i, reg, check)) return false;
            if ((check & highMask) == (uint8_t(pair) & highMask)) {
                value = uint16_t(((uint8_t(pair) & highMask) << 8) | uint8_t(pair >> 8));
                return true;
            }
        }
        return false;
    };
    uint16_t bus, current, cell, die, vsysRaw;
    if (!readPair(0x13u, 0x0fu, current) || !readPair(0x15u, 0x0fu, bus) ||
        !readPair(0x1bu, 0x0fu, cell)) return false;
    // A missing TDIE sample cannot be treated as a cold converter.
    if (!readPair(0x1fu, 0x01u, die)) return false;
    adc = padScAdc(bus, current, cell, die);
    if (readPair(0x19u, 0x0fu, vsysRaw)) adc.vsys = (vsysRaw * 125u + 99u) / 100u;
    return true;
}

void resetSlaveAndUcp()
{
    gSc.slavePumps = false;
    gSc.masterConfirmed = gSc.slaveConfirmed = gSc.rampReady = false;
    gSc.slaveSettleUntil = 0;
    gSc.ucpArmed[0] = gSc.ucpArmed[1] = false;
    gSc.slaveLowStreak = 0;
}

void giveBackLocked()
{
    // Never let an I2C failure on one leg skip the other leg. Stop feeding
    // both watchdogs first, even when PHY or port restoration fails.
    phyInterruptEnable(false);
    gSc.session = false;
    gSc.giveBack = true;
    gSc.activePowerMw = 0;
    if (gSc.fault == PadVoocOk) gSc.fault = PadVoocPort;
    ++gSc.cutoffs;
    padVoocAbort(&gSc.phy);
    bool off = true;
    for (unsigned i = 0; i < 2; ++i) {
        if (!gSc.present[i]) continue;
        const uint8_t disabled = i ? kScSlaveOff : kScMasterOff;
        if (!verifiedMask(i, 0x07u, disabled, 0x85u)) off = false;
        else gSc.reg07[i] = disabled;
    }
    gSc.pumps = false;
    resetSlaveAndUcp();
    if (gSc.present[0]) {
        (void)scWriteWord(0x2c, gSc.phy.reply);
        if (!verifiedMask(0, 0x2bu, 0x00u, 0x80u)) off = false;
        (void)scWriteReg(0,0x21,0xc0);
    }
    if (gSc.routeRequested && !opd2404_wcd_route_dpdm(false)) off = false;
    else gSc.routeRequested = false;
    if (off) off = applyPdqcLocked();
    gSc.stopFailed = !off;
    if (!off) gSc.fault = PadVoocStop;
    if (gSc.latency) opd2404_cpuidle_latency_release();
    gSc.latency = false;
    if (gSc.assertion) {
        if (auto *root = IOService::getPMRootDomain()) root->releasePMAssertion(gSc.assertion);
        gSc.assertion = 0;
    }
}

bool beginLocked()
{
    uint32_t status = 0;
    gSc.frameBase = gSc.frames;
    gSc.lastR0f[0] = gSc.lastR0f[1] = 0;
    gSc.slaveSettleUntil = 0;
    gSc.fault = PadVoocArm;
    gSc.armStep = 1;
    if (!&qcom_ucsi_connection || !qcom_ucsi_connection(&gSc.generation,&status) ||
        !padWallSink(status) || !portClear() || !gSc.workerStarted || !gSc.ready ||
        !gSc.present[0] || !gSc.present[1] || gSc.stopFailed) return false;
    gSc.armStep = 2;
    auto *root = IOService::getPMRootDomain();
    if (!root) return false;
    gSc.assertion = root->createPMAssertion(kIOPMDriverAssertionCPUBit,
        kIOPMDriverAssertionLevelOn, root, "SC8547A CP");
    if (!gSc.assertion) return false;
    opd2404_cpuidle_latency_hold(44);
    gSc.latency = true;
    gSc.phy = {};
    gSc.phy.challenge = uint16_t(mach_absolute_time() & 0x7f7fu);
    if (!gSc.phy.challenge) gSc.phy.challenge = 1;
    gSc.derateUntil = 0;
    gSc.pumps = false;
    resetSlaveAndUcp();
    gSc.armStep = 3;
    // REG_08 keeps its low five bits. REG_0D includes live, read-only comparator bits.
    for (unsigned i = 0; i < 2; ++i) {
        if (!verifiedMask(i, 0x07u, i ? kScSlaveOff : kScMasterOff, 0x85u) ||
            !verifiedMask(i, 0x00u, kScVbatOvp, 0xbfu) || !verifiedMask(i, 0x02u, 0x01u, 0x07u) ||
            !verifiedMask(i, 0x04u, 0x50u, 0xffu) ||
            !verifiedMask(i, 0x05u, uint8_t(0x80u | kScIbusOcp), 0xffu) ||
            !scUpdateBits(i, 0x08u, 0xe0u, 0x00u) || !scWriteReg(i, 0x0du, 0x70u) ||
            !scWriteReg(i, 0x09u, kScWatchdog) || !scWriteReg(i, 0x12u, 0x00u) ||
            (i && !scWriteReg(1, 0x3cu, 0x40u)) || !verifiedMask(i, 0x11u, 0x80u, 0x80u)) return false;
    }
    gSc.armStep = 4;
    IOSleep(25);
    for (unsigned i = 0; i < 2; ++i) {
        uint8_t latched = 0;
        if (!scReadReg(i, 0x0fu, latched)) return false;
    }
    gSc.armStep = 5;
    if (!sampleLeg(0, gSc.input.leg[0])) return false;
    gSc.armStep = 6;
    if (!sampleLeg(1, gSc.input.leg[1])) return false;
    gSc.armStep = 7;
    // Allow residual charge from 9 V QC to drain before taking ownership of DP/DM.
    for (unsigned n = 0; n < 6 && (gSc.input.leg[0].vbus > 5500 || gSc.input.leg[1].vbus > 5500); ++n) {
        IOSleep(25);
        if (!sampleLeg(0, gSc.input.leg[0]) || !sampleLeg(1, gSc.input.leg[1])) return false;
    }
    if (gSc.input.leg[0].vbus > 5600 || gSc.input.leg[1].vbus > 5600) {
        gSc.fault = PadVoocProtection;
        return false;
    }
    gSc.armStep = 8;
    if (!padVoocCeiling(&gSc.input) || !portClear()) return false;
    gSc.armStep = 9;
    gSc.routeRequested = true;
    if (!opd2404_wcd_route_dpdm(true) || !portClear()) return false;
    gSc.armStep = 10;
    uint16_t stale;
    if (!verifiedMask(0, 0x2bu, 0x00u, 0x80u) || !scWriteWord(0x31,0) ||
        !scWriteReg(0,0x3a,0x60) || !scWriteReg(0,0x21,0x21) ||
        !scWriteReg(0,0x22,0) || !scWriteReg(0,0x33,0xd1) ||
        !scWriteWord(0x2c,0) || !scWriteReg(0,0x30,0x05) ||
        !scReadWord(0,0x2e,stale)) return false;
    gSc.armStep = 11;
    phyInterruptEnable(true);
    if (!scWriteReg(0, 0x2bu, 0x81u)) return false;
    gSc.armStep = 12;
    gSc.session = true;
    gSc.fault = PadVoocOk;
    gSc.reg04[0] = gSc.reg04[1] = 0x50u;
    gSc.reg2b[0] = 0x81u;
    clock_interval_to_deadline(kScIdentifyMs,kMillisecondScale,&gSc.identifyUntil);
    gSc.rxUntil = gSc.identifyUntil;
    clock_interval_to_deadline(20,kMillisecondScale,&gSc.adcAt);
    clock_interval_to_deadline(200,kMillisecondScale,&gSc.feedAt);
    return true;
}

bool serviceLocked()
{
    const uint64_t now = mach_absolute_time();
    auto stop = [](PadVoocFault reason) { gSc.fault = reason; return false; };
    if (!portClear() || !opd2404_wcd_pump_owned() || !gSc.input.wall) return stop(PadVoocPort);
    if (now >= gSc.rxUntil || (!gSc.pumps && now >= gSc.identifyUntil)) return stop(PadVoocTimeout);
    if (now >= gSc.gaugeUntil) return stop(PadVoocGauge);
    if (gSc.phy.allowed && !gSc.input.buckReady) return stop(PadVoocBuck);
    if (!&opd2404_charge_limit_pct ||
        gSc.input.soc >= __atomic_load_n(&opd2404_charge_limit_pct,__ATOMIC_ACQUIRE)) return stop(PadVoocLimit);
    uint16_t frame;
    if (!scReadWord(0,0x2e,frame)) return stop(PadVoocIo);
    const uint8_t flags = uint8_t(frame >> 8);
    if (flags & 0x58) return stop(PadVoocFrame);
    if (now >= gSc.adcAt || (gSc.derateUntil && now >= gSc.derateUntil) ||
        ((flags & 2) && gSc.phy.allowed && !gSc.pumps)) {
        if (!sampleLeg(0,gSc.input.leg[0]) || !sampleLeg(1,gSc.input.leg[1])) return stop(PadVoocProtection);
        const auto &a = gSc.input;
        if (!padVoocCeiling(&a)) return stop(PadVoocProtection);
        const uint8_t modelCap = padVoocAdapterCap(gSc.phy.model);
        if (!gSc.phy.allowed && (a.leg[0].vbus > 5500 || a.leg[1].vbus > 5500))
            return stop(PadVoocProtection);
        const bool slaveWasOn = gSc.slavePumps;
        if (gSc.pumps) {
            const auto &master = a.leg[0];
            const auto &slave = a.leg[1];
            for (unsigned i = 0; i < (gSc.slavePumps ? 2u : 1u); ++i) {
                const auto &leg = a.leg[i];
                const uint32_t refVbat = (leg.vbat >= 500u) ? leg.vbat : master.vbat;
                if (leg.vbus + 100u < 2u * refVbat || leg.vbus > 10500u) return stop(PadVoocProtection);
                if (!gSc.ucpArmed[i] && leg.ibus > 600) {
                    if (!verifiedMask(i, 0x05u, kScIbusOcp, 0xffu) ||
                        !scUpdateBits(i, 0x08u, 0xe0u, 0xe0u)) return stop(PadVoocIo);
                    gSc.ucpArmed[i] = true;
                }
            }
            // REG07 enables a path. Only REG06 reports actual switching.
            // Permit the initial current while the master starts, then require
            // switching and an armed undercurrent monitor before raising it.
            uint8_t converter;
            if (!scReadReg(0, 0x06u, converter)) return stop(PadVoocIo);
            if (!(converter & 4u) && (gSc.masterConfirmed || now >= gSc.feedAt))
                return stop(PadVoocProtection);
            gSc.masterConfirmed = (converter & 4u) && gSc.ucpArmed[0];
            const uint32_t slaveRefVbat = (slave.vbat >= 500u) ? slave.vbat : master.vbat;
            if (gSc.masterConfirmed && !gSc.slavePumps && modelCap > kScSingleCode && master.ibus > 1400 &&
                slave.vbus + 50u >= 2u * slaveRefVbat && slave.vbus <= 10500u) {
                uint8_t stale1 = 0;
                if (!verifiedMask(1, 0x05u, uint8_t(0x80u | kScIbusOcp), 0xffu) ||
                    !scUpdateBits(1, 0x08u, 0xe0u, 0x00u) ||
                    !scWriteReg(1, 0x09u, kScWatchdog) || !scWriteReg(1, 0x11u, 0x80u) ||
                    !scReadReg(1, 0x0fu, stale1) ||
                    !verifiedMask(1, 0x07u, kScSlaveOn, 0x85u)) return stop(PadVoocIo);
                gSc.slavePumps = true;
                gSc.reg07[1] = kScSlaveOn;
                gSc.ucpArmed[1] = false;
                gSc.slaveLowStreak = 0;
                clock_interval_to_deadline(250, kMillisecondScale, &gSc.slaveSettleUntil);
            } else if (gSc.slavePumps) {
                if (master.ibus + slave.ibus >= 1100) gSc.slaveLowStreak = 0;
                else if (++gSc.slaveLowStreak >= 4) {
                    if (!verifiedMask(1, 0x07u, kScSlaveOff, 0x85u)) return stop(PadVoocIo);
                    gSc.slavePumps = false;
                    gSc.slaveConfirmed = false;
                    gSc.reg07[1] = kScSlaveOff;
                    gSc.slaveSettleUntil = 0;
                    gSc.ucpArmed[1] = false;
                    gSc.slaveLowStreak = 0;
                }
            }
            // A sample taken before enabling the slave cannot confirm it.
            if (slaveWasOn && gSc.slavePumps) {
                if (!scReadReg(1, 0x06u, converter)) return stop(PadVoocIo);
                const uint32_t m = master.ibus, s = slave.ibus;
                gSc.slaveConfirmed = (converter & 4u) && gSc.ucpArmed[1] &&
                                     m <= s + 1000 && s <= m + 1000;
                if (gSc.slaveConfirmed) gSc.slaveSettleUntil = 0;
                else if (now >= gSc.slaveSettleUntil) return stop(PadVoocProtection);
            }
            gSc.rampReady = true;
            gSc.activePowerMw = gSc.masterConfirmed ? padPumpPowerMw(a.leg) : 0;
            if (gSc.activeSessionPeakMw < gSc.activePowerMw) gSc.activeSessionPeakMw = gSc.activePowerMw;
            gSc.peakPowerMw = gSc.activeSessionPeakMw;
        }
        clock_interval_to_deadline(40,kMillisecondScale,&gSc.adcAt);
        if (now >= gSc.feedAt) {
            if (!scWriteReg(0, 0x09u, kScWatchdog) ||
                !scWriteReg(1, 0x09u, kScWatchdog)) return stop(PadVoocIo);
            clock_interval_to_deadline(200,kMillisecondScale,&gSc.feedAt);
        }
    }
    uint8_t pathCap = !gSc.masterConfirmed ? kScStartCode :
                      !gSc.slaveConfirmed ? kScSingleCode : kCode67W;
    if (gSc.pumps) {
        // A PMIC poll can lower the limit between ADC samples. Check both the
        // requested code and measured current even without another RX frame.
        uint8_t cap = padVoocCeiling(&gSc.input);
        const uint8_t modelCap = padVoocAdapterCap(gSc.phy.model);
        if (!cap || !modelCap) return stop(PadVoocProtection);
        if (cap > modelCap) cap = modelCap;
        if (cap > pathCap) cap = pathCap;
        const auto &legs = gSc.input.leg;
        if (gSc.phy.code > cap || legs[0].ibus + legs[1].ibus > cap * 100u) {
            if (!gSc.derateUntil) clock_interval_to_deadline(100,kMillisecondScale,&gSc.derateUntil);
            if (now >= gSc.derateUntil) return stop(PadVoocProtection);
        } else gSc.derateUntil = 0;
        if (!gSc.rampReady && gSc.phy.code && pathCap > gSc.phy.code) pathCap = gSc.phy.code;
    }
    if (!(flags & 2)) return true;
    gSc.phy.buckReady = gSc.input.buckReady;
    const uint8_t previousCode = gSc.phy.code;
    if (!padVoocStep(&gSc.phy,&gSc.input,uint8_t(frame),flags,pathCap)) return stop(PadVoocFrame);
    if (gSc.phy.code != previousCode) gSc.rampReady = false;
    if (!portClear() || !opd2404_wcd_pump_owned()) return stop(PadVoocPort);
    if (gSc.phy.phase == PadVoocRun && !gSc.pumps) {
        const auto &master = gSc.input.leg[0];
        if (master.vbus < 2*master.vbat + 50 || master.vbus > 2*master.vbat + 400)
            return stop(PadVoocProtection);
        uint8_t stale0 = 0;
        if (!gSc.input.buckReady || !scWriteReg(0, 0x09u, kScWatchdog) ||
            !scReadReg(0, 0x0fu, stale0) ||
            !verifiedMask(0, 0x07u, kScMasterOn, 0x85u)) return stop(PadVoocIo);
        gSc.pumps = true;
        gSc.reg07[0] = kScMasterOn;
        resetSlaveAndUcp();
        clock_interval_to_deadline(200,kMillisecondScale,&gSc.feedAt);
    }
    if (!scWriteWord(0x2c,gSc.phy.reply) || (gSc.phy.predata && !scWriteWord(0x31,gSc.phy.predata)))
        return stop(PadVoocIo);
    ++gSc.frames;
    // After a post-curve decline the adapter may ask again only a second
    // later. The absolute identification deadline and gauge checks still
    // apply, and every other frame restores the normal RX watchdog.
    if (!gSc.pumps && gSc.phy.declined) gSc.rxUntil = gSc.identifyUntil;
    else clock_interval_to_deadline(kScFrameTimeoutMs,kMillisecondScale,&gSc.rxUntil);
    return true;
}

void phyWorker(void *, wait_result_t)
{
    thread_set_thread_name(current_thread(), "opd2404-voocphy");
    for (;;) {
        IOLockLock(gSc.lock);
        while (!gSc.session) IOLockSleep(gSc.lock,&gSc.session,THREAD_UNINT);
        if (!serviceLocked()) giveBackLocked();
        if (gSc.session) {
            uint64_t deadline;
            clock_interval_to_deadline(2,kMillisecondScale,&deadline);
            IOLockSleepDeadline(gSc.lock,&gSc.session,deadline,THREAD_UNINT);
        }
        IOLockUnlock(gSc.lock);
    }
}
} // namespace

extern "C" bool opd2404_sc8547_init(void)
{
    if (!gSc.lock) {
        IOLock *l = IOLockAlloc();
        if (!l) return false;
        IOLock *expected = nullptr;
        if (!__atomic_compare_exchange_n(&gSc.lock, &expected, l, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            IOLockFree(l);
        }
    }
    IOLockLock(gSc.lock);
    initLocked();
    const bool ok = gSc.ready;
    while (ok && !gSc.workerStarted && gSc.workerAttempts < 3) {
        if (gSc.workerAttempts++) IOSleep(20);
        thread_t worker = THREAD_NULL;
        if (kernel_thread_start(phyWorker, nullptr, &worker) == KERN_SUCCESS) {
            gSc.workerStarted = true;
            thread_deallocate(worker);
        }
    }
    if (ok && !gSc.workerStarted) gSc.stage = -6;
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_sc8547_set_pdqc_config(void)
{
    if (!gSc.lock && !opd2404_sc8547_init()) return false;
    IOLockLock(gSc.lock);
    if (!gSc.initialized) initLocked();
    bool ok = gSc.ready && !gSc.session && !gSc.stopFailed;
    if (ok && !applyPdqcLocked()) {
        gSc.stage = -5;
        gSc.fault = PadVoocIo;
        gSc.ready = ok = false;
    }
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_sc8547_eval_policy(int socPct, int tempDeciC, uint8_t protocol,
                                           uint32_t vbusMv, uint32_t ibusMa)
{
    const int limitPct = (&opd2404_charge_limit_pct != nullptr)
        ? __atomic_load_n(&opd2404_charge_limit_pct, __ATOMIC_ACQUIRE)
        : OPD2404_CHARGE_LIMIT_DEFAULT_PCT;
    IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);
    if (l) IOLockLock(l);
    const bool dualCpReady = gSc.ready && gSc.present[0] && gSc.present[1];
    gSc.lastSocPct = socPct;
    gSc.lastTempDeciC = tempDeciC;
    gSc.activeProtocol = gSc.pumps && gSc.masterConfirmed ? uint8_t(PAD_CHARGE_PROTO_SVOOC_CP) : protocol;
    gSc.lastPolicy = opd2404_charge_policy_evaluate(
        &gSc.limitState, socPct, limitPct, tempDeciC, gSc.activeProtocol, vbusMv, dualCpReady);
    const uint32_t curPowerMw = static_cast<uint32_t>((static_cast<uint64_t>(vbusMv) * ibusMa) / 1000ULL);
    if (!gSc.pumps) gSc.activePowerMw = curPowerMw;
    if (!gSc.pumps && curPowerMw > gSc.activeSessionPeakMw) {
        gSc.activeSessionPeakMw = curPowerMw;
    }
    gSc.peakPowerMw = gSc.activeSessionPeakMw;
    const bool allowCharging = gSc.lastPolicy.allow_charging;
    if (l) IOLockUnlock(l);
    return allowCharging;
}

extern "C" void opd2404_sc8547_on_unplug(int socPct, int tempDeciC)
{
    IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);
    if (l) IOLockLock(l);
    if (gSc.activeProtocol != PAD_CHARGE_PROTO_NONE || gSc.activeSessionPeakMw > 0u) {
        gSc.lastSessionProtocol = gSc.activeProtocol;
        gSc.lastSessionPeakMw = gSc.activeSessionPeakMw;
    }
    gSc.activeProtocol = PAD_CHARGE_PROTO_NONE;
    gSc.activePowerMw = 0u;
    gSc.activeSessionPeakMw = 0u;
    gSc.peakPowerMw = 0u;
    gSc.lastSocPct = socPct;
    gSc.lastTempDeciC = tempDeciC;
    gSc.lastPolicy.allow_charging = false;
    gSc.lastPolicy.allow_charge_pump = false;
    gSc.lastPolicy.max_current_ma = 0u;
    gSc.lastPolicy.max_power_mw = 0u;
    if (l) IOLockUnlock(l);
}

extern "C" unsigned opd2404_sc8547_policy_report(char *out, size_t room)
{
    if (!out || !room) return 0;
    const int limitPct = (&opd2404_charge_limit_pct != nullptr)
        ? __atomic_load_n(&opd2404_charge_limit_pct, __ATOMIC_ACQUIRE)
        : OPD2404_CHARGE_LIMIT_DEFAULT_PCT;
    IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);
    if (l) IOLockLock(l);
    const int n = snprintf(out, room,
        "charge_policy: limit=%d%% suspended=%u allow_chg=%u allow_cp=%u tier=%u "
        "proto=%s max_ma=%u max_mw=%u cur_mw=%u peak_mw=%u last_proto=%s last_peak_mw=%u soc=%d temp_dc=%d\n",
        opd2404_charge_limit_clamp(limitPct),
        gSc.lastPolicy.suspended_by_limit ? 1u : 0u,
        gSc.lastPolicy.allow_charging ? 1u : 0u,
        gSc.lastPolicy.allow_charge_pump ? 1u : 0u,
        static_cast<unsigned>(gSc.lastPolicy.thermal_tier),
        opd2404_charge_protocol_name(gSc.activeProtocol),
        gSc.lastPolicy.max_current_ma,
        gSc.lastPolicy.max_power_mw,
        gSc.activePowerMw,
        gSc.peakPowerMw,
        opd2404_charge_protocol_name(gSc.lastSessionProtocol),
        gSc.lastSessionPeakMw,
        gSc.lastSocPct,
        gSc.lastTempDeciC);
    if (l) IOLockUnlock(l);
    return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
}

extern "C" unsigned opd2404_sc8547_report(char *out, size_t room)
{
    if (!out || !room) return 0;
    if (!gSc.lock) {
        const int n = snprintf(out, room, "sc8547=uninit");
        return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
    }
    IOLockLock(gSc.lock);
    const int n = snprintf(out, room,
        "sc8547: st=%d m=%u(id=0x%02x,r04=0x%02x,r07=0x%02x,r2b=0x%02x) "
        "s=%u(id=0x%02x,r04=0x%02x,r07=0x%02x,r2b=0x%02x) pdqc=%u fail=%u "
        "phy=%u code=%u pumps=%u frames=%u cutoffs=%u off_err=%u reason=%u model=%#x irq=%u/%u"
        " arm=%u slv=%u vb=%u/%u vc=%u/%u ib=%u/%u f=0x%02x/0x%02x"
        " probe=%u worker=%u session=%u valid_frames=%u confirmed=%u/%u die_dc=%u/%u rated_w=%u input_mw=%u",
        gSc.stage,
        gSc.present[0] ? 1u : 0u, gSc.devId[0], gSc.reg04[0], gSc.reg07[0], gSc.reg2b[0],
        gSc.present[1] ? 1u : 0u, gSc.devId[1], gSc.reg04[1], gSc.reg07[1], gSc.reg2b[1],
        gSc.pdqcCalls, gSc.i2cFail, unsigned(gSc.phy.phase), unsigned(gSc.phy.code),
        gSc.pumps ? 1u : 0u, gSc.frames, gSc.cutoffs, gSc.stopFailed ? 1u : 0u,
        unsigned(gSc.fault), unsigned(gSc.phy.model), unsigned(gSc.irqAttached),
        __atomic_load_n(&gSc.irqCount, __ATOMIC_RELAXED),
        gSc.armStep, gSc.slavePumps ? 1u : 0u,
        gSc.input.leg[0].vbus, gSc.input.leg[1].vbus,
        gSc.input.leg[0].vbat, gSc.input.leg[1].vbat,
        gSc.input.leg[0].ibus, gSc.input.leg[1].ibus,
        gSc.lastR0f[0], gSc.lastR0f[1],
        gSc.probeAttempts, gSc.workerAttempts, unsigned(gSc.session), gSc.frames - gSc.frameBase,
        unsigned(gSc.masterConfirmed), unsigned(gSc.slaveConfirmed),
        gSc.input.leg[0].dieDeciC, gSc.input.leg[1].dieDeciC,
        gSc.session && padVoocIdentified(&gSc.phy) ? unsigned(padVoocAdapterWatts(gSc.phy.model)) : 0u,
        gSc.session && gSc.pumps && gSc.masterConfirmed ? gSc.activePowerMw : 0u);
    IOLockUnlock(gSc.lock);
    return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
}

// Serialized with the PHY worker. The GLINK owner alone issues and verifies
// USB ICL commands. No calls into GLINK from the pump lock.
extern "C" bool opd2404_svooc_update(const PadSvoocInputs *in, PadChargerState *out)
{
    if (!gSc.lock) return false;
    IOLockLock(gSc.lock);
    if (!in || !in->wall || !in->fresh || !in->limitOk) {
        if (gSc.session || gSc.stopFailed) giveBackLocked();
    } else if (!gSc.giveBack) {
        PadPumpAdc cached[2] = {gSc.input.leg[0],gSc.input.leg[1]};
        gSc.input = *in;
        gSc.input.leg[0] = cached[0];
        gSc.input.leg[1] = cached[1];
        clock_interval_to_deadline(900,kMillisecondScale,&gSc.gaugeUntil);
        if (!gSc.session && !beginLocked()) giveBackLocked();
        IOLockWakeup(gSc.lock,&gSc.session,false);
    }
    if (out) {
        out->voocIdentified = gSc.session && padVoocIdentified(&gSc.phy);
        out->voocSessionFrames = gSc.frames - gSc.frameBase;
        out->voocFault = gSc.fault;
        out->voocPhase = gSc.phy.phase;
        out->voocCode = gSc.phy.code;
        out->voocModel = gSc.phy.model;
    }
    if (out && gSc.pumps && gSc.session && gSc.masterConfirmed && gSc.input.buckReady) {
        const auto &a = gSc.input.leg;
        out->mode = PadModeSupervooc;
        out->pumpVbusMv = (a[0].vbus + a[1].vbus)/2;
        out->pumpIbusMa = a[0].ibus + a[1].ibus;
        out->pumpPowerMw = padPumpPowerMw(a);
        out->adapterRatedWatts = padVoocAdapterWatts(gSc.phy.model);
    } else if (out && out->mode == PadModeSupervooc) {
        out->mode = 0;
        out->pumpVbusMv = out->pumpIbusMa = out->pumpPowerMw = out->adapterRatedWatts = 0;
    }
    bool active = gSc.session;
    IOLockUnlock(gSc.lock);
    return active;
}

extern "C" bool opd2404_svooc_retry()
{
    if (!gSc.lock) return false;
    IOLockLock(gSc.lock);
    const bool ok = gSc.giveBack && !gSc.session && !gSc.stopFailed &&
                    (gSc.fault == PadVoocTimeout || gSc.fault == PadVoocArm);
    if (ok) gSc.giveBack = false;
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_svooc_available()
{
    if (!gSc.lock) return false;
    IOLockLock(gSc.lock);
    const bool ok = gSc.ready && gSc.workerStarted && !gSc.stopFailed &&
                    !gSc.session && !gSc.giveBack && gSc.present[0] && gSc.present[1];
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_svooc_stopped(bool detached)
{
    if (!gSc.lock) return true;
    IOLockLock(gSc.lock);
    const bool ok = !gSc.session && !gSc.stopFailed;
    if (detached && ok) gSc.giveBack = false;
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" void opd2404_svooc_irq()
{
    // PMIC port notification. The worker also checks PHY RX_DONE every
    // 2 ms during negotiation, so a missing notification cannot strand it.
    if (!gSc.lock) return;
    IOLockLock(gSc.lock);
    if (gSc.session) IOLockWakeup(gSc.lock,&gSc.session,false);
    IOLockUnlock(gSc.lock);
}
