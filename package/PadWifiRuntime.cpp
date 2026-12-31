// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IODeviceTreeSupport.h>
#include <IOKit/IOLocks.h>
#include <libkern/c++/OSData.h>
#include <libkern/c++/OSSharedPtr.h>
#include <kern/thread.h>
#include <kern/cpu_data.h>
#include <kern/task.h>
#include <pexpert/pexpert.h>
#include <sys/kern_control.h>
#include <sys/kern_control_private.h>
#include <sys/kpi_mbuf.h>
#include <sys/errno.h>
#include <stdarg.h>
#include "nw_abi.h"
#include "nw_control_endpoint.h"
#include "WifiFirmware.h"
#include "PadWifiSleep.h"
#include "PadWifiAwdlBridge.h"

extern "C" uint8_t *native_ufs_extra_va;
extern "C" volatile uint32_t native_ufs_extra_iova, native_ufs_extra_bytes;
extern "C" int native_ufs_extra_fault(uint32_t *);
extern "C" void native_wifi_logf(int, const char *, ...);
extern "C" void sheng_wifi_net_start(const uint8_t *);
extern "C" void sheng_wifi_wake(void);
extern "C" void nwk_nw_wifi_rx_state(char *, int);
extern "C" void nwk_nw_wifi_ring_state(char *, int);
extern "C" void nw_wifi_power_save(int);
extern "C" int nw_wifi_power_save_state(unsigned *, int *);
extern "C" unsigned nw_wifi_restarts(bool *);
extern "C" int opd2404_wifi_get_ready(void) __attribute__((weak_import));
extern "C" int opd2404_wifi_stall_result(uint32_t, bool);
extern "C" bool opd2404_wifi_stall_power(bool, uint32_t *);
extern "C" uint64_t opd2404_wifi_control_ready(void);
extern "C" void opd2404_wifi_net_service(void);
extern "C" bool opd2404_wifi_wake_cancelled(void);
extern "C" void opd2404_wifi_net_set_online(bool) __attribute__((weak_import));
extern "C" void opd2404_wifi_net_will_sleep(void) __attribute__((weak_import));
extern "C" void opd2404_wifi_net_did_wake(bool, bool) __attribute__((weak_import));
extern "C" int opd2404_wifi_net_wake_reconnect_step(void) __attribute__((weak_import));
extern "C" bool opd2404_wifi_net_try_fast_reconnect(void) __attribute__((weak_import));
extern "C" bool opd2404_wifi_suspend_pci(void) __attribute__((weak_import));
extern "C" bool opd2404_wifi_retrain_pci(void) __attribute__((weak_import));
extern "C" int armcpu_spi_attach(uint32_t, bool, void (*)(void *), void *, uint32_t *, uint64_t *) __attribute__((weak_import));
extern "C" int armcpu_spi_mask(uint32_t, bool) __attribute__((weak_import));

namespace {
constexpr uint32_t kPcie0DbiBase = 0x60000000u;
constexpr uint32_t kMsiAddrLo = 0x820u;
constexpr uint32_t kMsiAddrHi = 0x824u;
constexpr uint32_t kMsiEnable0 = 0x828u;
constexpr uint32_t kMsiMask0 = 0x82cu;
constexpr uint32_t kMsiStatus0 = 0x830u;
constexpr uint32_t kMsiSpi = 141u;

volatile uint32_t *gCfg;
volatile uint32_t *gMsiDbi;
volatile uint32_t *bootRegs;
unsigned bhiOffset;
volatile uint32_t gMsiCount, gMsiBits;
bool gMsiLineAttached;
int gMsiAttachRc = -1;
uint32_t gMsiResumeCount = 0;
uint32_t gLastObservedEe = 2u;
unsigned runtimeStage, logGeneration, dpSnapGen;
nw_wifi_status reportStation{};
nw_control_stats reportControl{};
unsigned wakePending, wakeSignals, idlePolls, activePolls;
unsigned linkedShortTimeouts, linkedLongTimeouts;
// Keep one transaction per carrier generation. No allocation, logging or
// callbacks while holding this lock (input and output can run concurrently).
IOSimpleLock *leaseLock;
struct LeaseProgress {
    bool up, acknowledged, pending, offered, ipv4;
    uint32_t operation, xid, request, attempts;
    uint64_t since, last;
} lease;
unsigned dhcpDiscovers;
unsigned dhcpRequests, dhcpRenewRequests, dhcpAcks, dhcpNaks;
uint64_t dhcpLastRenewMs, dhcpLastAckMs, inputAccounted;
unsigned inputHanded, inputStalls;
unsigned apiRequests[2], apiScans, apiAccepted, apiRejected;
unsigned countryGetsOk, countryGetsFailed, countryGetLength;
int apiJoinError;
int runtimeResult;
char startupMessage[144];
char dpRxState[240], dpTxReasons[160], dpRingState[200], dpLinkState[128];
char dpFailDump[640], dpStallDump[640];
unsigned stallRecoveries, bootRetries;
volatile uint32_t gWorkerActive;
// A single atomic snapshot publishes the request number and the target.
volatile uint32_t gSleepRequest; // low bit set while asleep
volatile uint32_t gCompletedSleep;
uint32_t reportEe, reportBhi;
volatile uint32_t gSleepAck;     // same generation, low bit signals failure
static bool sleepRequested() {
    return (__atomic_load_n(&gSleepRequest, __ATOMIC_ACQUIRE) & 1u) != 0;
}
// Only the worker can touch ath12k across PCIe teardown. Readers get a snapshot.
int powerSaveState = -1, powerSaveResult, powerSaveRequest = -1;
unsigned powerSaveLost, firmwareRestarts;
unsigned sleepCycles, suspendFailures, wakeRecoveries, wakeAuthOk, wakeDhcpOk, fwFaultRecoveries;
unsigned reconnectTimeouts;
// Allow all four scan slots (22 s), three joins (30 s), worker polling
// and a final lease observation. Never extend this on a busy poll.
constexpr uint64_t kReconnectWindowMs = 4 * 22000ULL + 3 * 30000ULL + 30000ULL;
constexpr unsigned kBootMsgCap = 256;
struct BootMessage { unsigned seq; char line[128]; };
BootMessage bootMessages[kBootMsgCap]{};
unsigned bootCount, nextMessage = 1;
#include "PadAth12kCallbacks.inc"

void pLog(int level, const char *line) {
    const bool startup = __atomic_load_n(&runtimeStage, __ATOMIC_RELAXED) < 4 || nw_wifi_stats.stage < 4;
    const bool joinProgress = !strncmp(line, "wifi-net: auto join ", sizeof("wifi-net: auto join ") - 1) ||
        !strncmp(line, "wifi-net: no Ethernet controller", sizeof("wifi-net: no Ethernet controller") - 1);
    const bool runtimeEvent = level <= 4 ||
        !strncmp(line, "wifi-net: join", 14) ||
        !strncmp(line, "wifi-net: link", 14) ||
        !strncmp(line, "wifi-net: leave", 15) ||
        !strncmp(line, "wifi-net: power", 15) ||
        !strncmp(line, "wifi-net: dhcp", 14) ||
        !strncmp(line, "wifi-net: switching", 19) ||
        !strncmp(line, "wifi-net: ignore", 16) ||
        !strncmp(line, "wifi-net: disconnect", 20) ||
        !strncmp(line, "wifi-net: explicit", 18) ||
        !strncmp(line, "wifi-net: transmit", 18) ||
        !strncmp(line, "wifi: radio", 11) ||
        !strncmp(line, "wifi: rx", 8) ||
        !strncmp(line, "wifi: fw", 8);
    if (level <= 6 && (startup || joinProgress)) {
        // Record startup diagnostics before the station can be given a network.
        __atomic_add_fetch(&logGeneration, 1u, __ATOMIC_ACQ_REL);
        strlcpy(startupMessage, line, sizeof(startupMessage));
        __atomic_add_fetch(&logGeneration, 1u, __ATOMIC_RELEASE);
    }
    const bool srngDumpSpam = !strncmp(line, "dst srng id ", 12) ||
        !strncmp(line, "src srng id ", 12) ||
        !strncmp(line, "CE_id ", 6) ||
        !strncmp(line, "group_id ", 9);
    if (!srngDumpSpam && (runtimeEvent || (startup && (joinProgress || !strncmp(line, "wifi: Data firmware", 19) ||
        !strncmp(line, "chip_id", 7) || !strncmp(line, "qmi ", 4) || !strncmp(line, "firmware", 8))))) {
        const unsigned seq = __atomic_add_fetch(&bootCount, 1u, __ATOMIC_RELAXED);
        auto &record = bootMessages[(seq - 1) % kBootMsgCap];
        __atomic_store_n(&record.seq, 0u, __ATOMIC_RELEASE);
        strlcpy(record.line, line, sizeof(record.line));
        if (char *end = strchr(record.line, '\n')) *end = 0;
        __atomic_store_n(&record.seq, seq, __ATOMIC_RELEASE);
    }
}
void setStage(unsigned stage) {
    if (stage == 4 && leaseLock) {
        auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
        reportStation = {};
        reportControl = {};
        IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
    }
    __atomic_store_n(&runtimeStage, stage, __ATOMIC_RELEASE);
}

void snapshotDpState(const nw_wifi_status &station) {
    char rx[sizeof(dpRxState)]{};
    char tx[sizeof(dpTxReasons)]{};
    char ring[sizeof(dpRingState)]{};
    char link[sizeof(dpLinkState)]{};
    nwk_nw_wifi_rx_state(rx, sizeof(rx));
    nw_wifi_tx_reasons(tx, sizeof(tx));
    nwk_nw_wifi_ring_state(ring, sizeof(ring));
    nw_wifi_link_state(link, sizeof(link));
    unsigned lost = 0;
    int result = 0;
    const int saving = nw_wifi_power_save_state(&lost, &result);
    __atomic_store_n(&powerSaveLost, lost, __ATOMIC_RELAXED);
    __atomic_store_n(&powerSaveResult, result, __ATOMIC_RELAXED);
    __atomic_store_n(&powerSaveState, saving, __ATOMIC_RELEASE);
    // Only the worker may acquire the driver's locks across teardown.
    nw_control_stats control{};
    nw_wifi_control_stats_get(&control);
    auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
    reportStation = station;
    reportControl = control;
    IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
    __atomic_add_fetch(&dpSnapGen, 1u, __ATOMIC_ACQ_REL);
    memcpy(dpRxState, rx, sizeof(dpRxState));
    memcpy(dpTxReasons, tx, sizeof(dpTxReasons));
    memcpy(dpRingState, ring, sizeof(dpRingState));
    memcpy(dpLinkState, link, sizeof(dpLinkState));
    __atomic_add_fetch(&dpSnapGen, 1u, __ATOMIC_RELEASE);
}

unsigned waitForRadio(unsigned maxMs) {
    const unsigned ms = nw_wifi_wait_ms(maxMs);
    if (!ms || __atomic_exchange_n(&wakePending, 0u, __ATOMIC_ACQUIRE)) return 0;
    if (assert_wait_timeout(event_t(&wakePending), THREAD_UNINT, ms, NSEC_PER_MSEC) != THREAD_WAITING) return 0;
    if (__atomic_exchange_n(&wakePending, 0u, __ATOMIC_ACQUIRE)) {
        clear_wait(current_thread(), THREAD_AWAKENED);
        return 0;
    }
    return thread_block(THREAD_CONTINUE_NULL) == THREAD_TIMED_OUT ? ms : 0;
}

void msiIrq(void *) {
    if (!gMsiDbi) {
        if (armcpu_spi_mask) armcpu_spi_mask(32u + kMsiSpi, true);
        return;
    }
    const uint32_t status = gMsiDbi[kMsiStatus0 / 4];
    if (status == 0xffffffffu) {
        // Link/DBI read fault: mask SPI 141 permanently and fall back to polling.
        if (armcpu_spi_mask) armcpu_spi_mask(32u + kMsiSpi, true);
        __atomic_store_n(&gMsiState, kMsiStormMuted, __ATOMIC_RELEASE);
        sheng_wifi_wake();
        return;
    }
    if (status) {
        gMsiDbi[kMsiStatus0 / 4] = status;
        __asm__ volatile("dsb sy" ::: "memory");
    }
    __atomic_add_fetch(&gMsiCount, 1u, __ATOMIC_RELEASE);
    __atomic_fetch_or(&gMsiBits, status, __ATOMIC_RELAXED);
    if (status) __atomic_fetch_or(&gMsiPending, status, __ATOMIC_RELEASE);
    static uint32_t empty;
    empty = status ? 0u : empty + 1u;
    if (empty > 100000u) {
        gMsiDbi[kMsiEnable0 / 4] = 0u;
        __asm__ volatile("dsb sy" ::: "memory");
        if (armcpu_spi_mask) armcpu_spi_mask(32u + kMsiSpi, true);
        __atomic_store_n(&gMsiState, kMsiStormMuted, __ATOMIC_RELEASE);
    }
    sheng_wifi_wake();
}

void msiProgramAndAttach() {
    uint32_t enableMsi = 1u;
    PE_parse_boot_argn("wifi-msi", &enableMsi, sizeof(enableMsi));
    if (!enableMsi || !gMsiDbi || __atomic_load_n(&gMsiState, __ATOMIC_ACQUIRE) == kMsiStormMuted) return;
    gMsiDbi[kMsiAddrLo / 4] = static_cast<uint32_t>(gArena.iova);
    gMsiDbi[kMsiAddrHi / 4] = static_cast<uint32_t>(gArena.iova >> 32);
    gMsiDbi[kMsiMask0 / 4] = 0u;
    gMsiDbi[kMsiEnable0 / 4] = 0xffffffffu;
    __asm__ volatile("dsb sy" ::: "memory");
    if (!gMsiLineAttached) {
        if (!armcpu_spi_attach) {
            gMsiAttachRc = -78;
            return;
        }
        gMsiAttachRc = armcpu_spi_attach(32u + kMsiSpi, false, msiIrq, nullptr, nullptr, nullptr);
        gMsiLineAttached = (gMsiAttachRc == 0);
    } else if (armcpu_spi_mask) {
        (void)armcpu_spi_mask(32u + kMsiSpi, false);
    }
}

void msiSuspendAndMask() {
    if (gMsiDbi) {
        gMsiDbi[kMsiEnable0 / 4] = 0u;
        gMsiDbi[kMsiMask0 / 4] = 0xffffffffu;
        __asm__ volatile("dsb sy" ::: "memory");
    }
    if (gMsiLineAttached && armcpu_spi_mask) {
        (void)armcpu_spi_mask(32u + kMsiSpi, true);
    }
    uint32_t attached = kMsiAttached;
    __atomic_compare_exchange_n(&gMsiState, &attached, kMsiIdle, false,
                                __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE);
}

void maybeActivateMsiMode() {
    if (!gMsiLineAttached || __atomic_load_n(&gMsiState, __ATOMIC_ACQUIRE) != kMsiIdle) return;
    if (__atomic_load_n(&reportEe, __ATOMIC_ACQUIRE) != 2u) return;
    const uint32_t msiNow = __atomic_load_n(&gMsiCount, __ATOMIC_ACQUIRE);
    if (msiNow - gMsiResumeCount < 4u) return;
    // 仅在准备切换至 iMSI 模式的瞬间先核验本地 Root Port LTSSM 仍处于 L0，再确认 MHI 执行环境，避免掉线后访问 BAR0 触发 NOC 挂死。
    if (gMsiDbi) {
        const uint32_t dbg = gMsiDbi[0x728 / 4];
        if (dbg == 0xffffffffu || (dbg & 0x3fu) != 0x11u) return;
    }
    if (bootRegs && bootRegs[(bhiOffset + 0x28) / 4] != 2u) return;
    // 仅允许从 kMsiIdle(0) 原子跃迁至 kMsiAttached(1)；若 msiIrq() 已置 kMsiStormMuted(2) 则拒绝覆盖。
    uint32_t expected = kMsiIdle;
    if (!__atomic_compare_exchange_n(&gMsiState, &expected, kMsiAttached, false,
                                     __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        return;
    }
    nw_wifi_irq_mode(1);
    if (__atomic_load_n(&gMsiState, __ATOMIC_ACQUIRE) != kMsiAttached) {
        nw_wifi_irq_mode(0);
        return;
    }
    native_wifi_logf(6, "wifi: DWC iMSI SPI %u active (count=%u bits=0x%x)",
                     kMsiSpi, msiNow,
                     __atomic_load_n(&gMsiBits, __ATOMIC_RELAXED));
}
}
extern "C" void opd2404_wifi_link_transition(bool up, uint32_t operation) {
    if (!leaseLock) return;
    auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
    if (!up || !lease.up || operation != lease.operation) {
        lease = {};
        lease.up = up;
        lease.operation = operation;
    }
    IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
}
extern "C" void opd2404_wifi_ipv4_observed(uint32_t operation, bool configured) {
    if (!leaseLock) return;
    auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
    if (lease.up && operation == lease.operation) lease.ipv4 = configured;
    IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
}
static LeaseProgress leaseSnapshot() {
    auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
    const LeaseProgress copy = lease;
    IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
    return copy;
}
static bool leaseStalled(const LeaseProgress &l, uint64_t now) {
    // A renewal with a usable ciaddr, a single probe, static and IPv6-only
    // configurations provide no evidence that IPv4 acquisition is stuck.
    return l.up && l.pending && l.attempts >= 2 && l.since && now >= l.last &&
           now - l.since >= 15000 && now - l.last < 30000;
}
extern "C" bool opd2404_wifi_dhcp_stalled(uint32_t operation) {
    const auto current = leaseSnapshot();
    return operation == current.operation && leaseStalled(current, pNow());
}
extern "C" void opd2404_wifi_dhcp(bool out, unsigned type, bool hasAddress, uint32_t xid) {
    if (!leaseLock) return;
    const uint64_t now = pNow();
    auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
    if (lease.up && out && (type == 1 || type == 3)) {
        __atomic_add_fetch(type == 1 ? &dhcpDiscovers : &dhcpRequests, 1u, __ATOMIC_RELAXED);
        if (hasAddress) {
            __atomic_store_n(&dhcpLastRenewMs, now, __ATOMIC_RELAXED);
            __atomic_add_fetch(&dhcpRenewRequests, 1u, __ATOMIC_RELAXED);
            lease.since = 0;
            lease.attempts = 0;
        } else {
            if (!lease.since || now - lease.last >= 30000 || (type == 3 && lease.request == 1)) {
                lease.since = now;
                lease.attempts = 0;
                lease.offered = false;
            }
            ++lease.attempts;
        }
        lease.last = now;
        lease.acknowledged = false;
        lease.pending = true;
        lease.request = type;
        lease.xid = xid;
    } else if (lease.up && !out && lease.pending && xid == lease.xid) {
        if (type == 2 && lease.request == 1 && !lease.offered) {
            lease.offered = true;
            lease.since = now;
            lease.attempts = 0;
        } else if ((type == 5 || type == 6) && lease.request == 3) {
            lease.pending = false;
            lease.acknowledged = type == 5;
            lease.attempts = 0;
            lease.since = 0;
            if (type == 5) __atomic_store_n(&dhcpLastAckMs, now, __ATOMIC_RELAXED);
            __atomic_add_fetch(type == 5 ? &dhcpAcks : &dhcpNaks, 1u, __ATOMIC_RELAXED);
        }
    }
    IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
}
extern "C" void opd2404_wifi_input_progress(unsigned handed, uint64_t accounted, bool beginStall) {
    __atomic_store_n(&inputHanded, handed, __ATOMIC_RELAXED);
    __atomic_store_n(&inputAccounted, accounted, __ATOMIC_RELAXED);
    if (beginStall) __atomic_add_fetch(&inputStalls, 1u, __ATOMIC_RELAXED);
}
extern "C" void native_wifi_logf(int level, const char *fmt, ...) {
    char line[160];
    va_list args; va_start(args, fmt); vsnprintf(line, sizeof(line), fmt, args); va_end(args);
    pLog(level, line);
}
extern "C" void sheng_wifi_wake(void) {
    if (!__atomic_exchange_n(&wakePending, 1u, __ATOMIC_RELEASE)) {
        __atomic_add_fetch(&wakeSignals, 1u, __ATOMIC_RELAXED);
        thread_wakeup(event_t(&wakePending));
    }
}
extern "C" void opd2404_wifi_country_get(unsigned length, int error) {
    __atomic_store_n(&countryGetLength, length, __ATOMIC_RELAXED);
    __atomic_add_fetch(error ? &countryGetsFailed : &countryGetsOk, 1u, __ATOMIC_RELAXED);
}
extern "C" void opd2404_wifi_request_observed(bool userClient, bool scan, bool join, int error) {
    __atomic_add_fetch(&apiRequests[userClient ? 1 : 0], 1u, __ATOMIC_RELAXED);
    if (scan) __atomic_add_fetch(&apiScans, 1u, __ATOMIC_RELAXED);
    if (join) {
        __atomic_store_n(&apiJoinError, error, __ATOMIC_RELAXED);
        __atomic_add_fetch(error ? &apiRejected : &apiAccepted, 1u, __ATOMIC_RELAXED);
    }
}
extern "C" int sheng_wifi_file(const char *name, const uint8_t **data, size_t *size) {
    return pFwGet(name, data, size);
}
extern "C" int opd2404_wifi_is_up(void) {
    if (__atomic_load_n(&runtimeStage, __ATOMIC_ACQUIRE) < 4) return 0;
    return opd2404_wifi_get_ready && opd2404_wifi_get_ready() && leaseSnapshot().up ? 1 : 0;
}
extern "C" int opd2404_wifi_ps_get(void) {
    return __atomic_load_n(&runtimeStage, __ATOMIC_ACQUIRE) >= 4
        ? __atomic_load_n(&powerSaveState, __ATOMIC_ACQUIRE) : -1;
}
extern "C" int opd2404_wifi_ps_set(int on) {
    if (on != 0 && on != 1) return EINVAL;
    if (__atomic_load_n(&runtimeStage, __ATOMIC_ACQUIRE) < 4) return ENODEV;
    __atomic_store_n(&powerSaveRequest, on, __ATOMIC_RELEASE);
    sheng_wifi_wake();
    return 0;
}
// The power thread owns the radio before the driver can publish its endpoint.
// Pair the two sequentially consistent checks so sleep cannot miss that handoff.
extern "C" bool opd2404_wifi_begin_power(void) {
    __atomic_store_n(&gWorkerActive, 1u, __ATOMIC_SEQ_CST);
    if (!(__atomic_load_n(&gSleepRequest, __ATOMIC_SEQ_CST) & 1u)) return true;
    __atomic_store_n(&gWorkerActive, 0u, __ATOMIC_SEQ_CST);
    return false;
}
extern "C" bool opd2404_wifi_sleep_pending(void) { return sleepRequested(); }
extern "C" void opd2404_wifi_end_power(bool stopped) {
    __atomic_store_n(&gWorkerActive, stopped ? 0u : 2u, __ATOMIC_SEQ_CST);
}
static const char opd2404_runtime_abi[] __attribute__((used)) = "opd2404-wifi-v3-runtime";
extern "C" int opd2404_wifi_system_will_sleep(void) {
    uint32_t current = __atomic_load_n(&gSleepRequest, __ATOMIC_ACQUIRE);
    uint32_t request;
    do {
        request = ((current & ~1u) + 2u) | 1u;
    } while (!__atomic_compare_exchange_n(&gSleepRequest, &current, request, false,
                                          __ATOMIC_SEQ_CST, __ATOMIC_ACQUIRE));
    if (!__atomic_load_n(&gWorkerActive, __ATOMIC_SEQ_CST)) return 0;
    thread_wakeup(event_t(&gSleepRequest));
    sheng_wifi_wake();
    for (unsigned waited = 0; waited < 5000; waited += 5) {
        const uint32_t worker = __atomic_load_n(&gWorkerActive, __ATOMIC_SEQ_CST);
        if (worker != 1u) return worker == 0u ? 0 : 1;
        const uint32_t ack = __atomic_load_n(&gSleepAck, __ATOMIC_ACQUIRE);
        if ((ack >> 1) == (request >> 1)) return int(ack & 1u);
        IOSleep(5);
    }
    IOLog("OPD2404 ath12k: suspend timeout (gen=%u)\n", request >> 1);
    return -1;
}
extern "C" void opd2404_wifi_system_did_wake(bool slept) {
    uint32_t request = __atomic_load_n(&gSleepRequest, __ATOMIC_ACQUIRE);
    if (!(request & 1u)) return;
    __atomic_store_n(&gCompletedSleep, slept ? request : 0u, __ATOMIC_RELEASE);
    const uint32_t awake = request & ~1u;
    if (!__atomic_compare_exchange_n(&gSleepRequest, &request, awake, false,
                                     __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return;
    thread_wakeup(event_t(&gSleepRequest));
    sheng_wifi_wake();
}
static unsigned formatWifiReport(char *text, size_t room, bool consumeLogs, unsigned maxRecentLogs) {
    const unsigned stage = __atomic_load_n(&runtimeStage, __ATOMIC_ACQUIRE);
    if (!stage) return 0;
    char message[sizeof(startupMessage)]{};
    unsigned before = __atomic_load_n(&logGeneration, __ATOMIC_ACQUIRE);
    if (!(before & 1)) memcpy(message, startupMessage, sizeof(message));
    if (before != __atomic_load_n(&logGeneration, __ATOMIC_ACQUIRE)) message[0] = 0;
    char rx[sizeof(dpRxState)]{}, tx[sizeof(dpTxReasons)]{}, ring[sizeof(dpRingState)]{}, link[sizeof(dpLinkState)]{};
    char failDump[sizeof(dpFailDump)]{}, stallDump[sizeof(dpStallDump)]{};
    unsigned dpBefore = __atomic_load_n(&dpSnapGen, __ATOMIC_ACQUIRE);
    if (!(dpBefore & 1)) {
        memcpy(rx, dpRxState, sizeof(rx));
        memcpy(tx, dpTxReasons, sizeof(tx));
        memcpy(ring, dpRingState, sizeof(ring));
        memcpy(link, dpLinkState, sizeof(link));
        memcpy(failDump, dpFailDump, sizeof(failDump));
        memcpy(stallDump, dpStallDump, sizeof(stallDump));
    }
    if (dpBefore != __atomic_load_n(&dpSnapGen, __ATOMIC_ACQUIRE)) { rx[0] = tx[0] = ring[0] = link[0] = failDump[0] = stallDump[0] = 0; }
    nw_wifi_status station{};
    nw_control_stats control{};
    unsigned configuredIPv4 = 0;
    if (stage >= 4 && leaseLock) {
        auto irq = IOSimpleLockLockDisableInterrupt(leaseLock);
        station = reportStation;
        control = reportControl;
        configuredIPv4 = lease.ipv4 ? 1u : 0u;
        IOSimpleLockUnlockEnableInterrupt(leaseLock, irq);
    }
    uint32_t fault[10]{}, ee = 0, bhi = 0;
    if (stage >= 3) {
        native_ufs_extra_fault(fault);
        // Only the worker may touch BAR0. A diagnostic reader can outlive
        // the stage it sampled and race with power collapse.
        ee = __atomic_load_n(&reportEe, __ATOMIC_ACQUIRE);
        bhi = __atomic_load_n(&reportBhi, __ATOMIC_ACQUIRE);
    }
    const int n = snprintf(text, room,
        "OPD2404 ath12k: stage=%u start=%d driver=%u err=%d scans=%u bss=%u frames=%u station=%u dma_kib=%u fail=%u ee=%x bhi=%x gfsr=%x fsr=%x far=%x:%08x control=%llu:%llu result=%d freq=%u linked=%u dispatch=%llu:%llu op=%u:%u"
        " ioctl=%u userclient=%u api_scans=%u assoc_ok=%u assoc_err=%u assoc_errno=%d wakes=%u idle_polls=%u active_polls=%u country_ok=%u country_err=%u country_len=%u"
        " linked_short=%u linked_long=%u dhcp_discover=%u dhcp_request=%u dhcp_renew_rebind=%u dhcp_ack=%u dhcp_nak=%u"
        " last_renew_ms=%llu last_ack_ms=%llu input_handed=%u input_accounted=%llu input_stalls=%u stall_rec=%u boot_retries=%u"
        " msi=(att=%u mode=%u cnt=%u bits=%#x rc=%d storm=%u)"
        " sleep=(cyc=%u susp_err=%u wake_ok=%u wake_auth=%u wake_dhcp_ack=%u ipv4_configured=%u fw_rec=%u retry_expired=%u)\n"
        "OPD2404 ath12k link: power_save=%d lost=%u result=%d restarts=%u\n"
        "OPD2404 ath12k dp: rx=[%s] tx=[%s] ring=[%s] link=[%s]\n"
        "%s%s"
        "OPD2404 ath12k startup: %s\n", stage, runtimeResult, nw_wifi_stats.stage, nw_wifi_stats.last_err,
        nw_wifi_stats.scans, nw_wifi_stats.bss_seen, nw_wifi_stats.frames, station.state,
        unsigned(gArena.peak / 1024), gArena.failures, ee, bhi, fault[0], fault[2], fault[4], fault[3],
        (unsigned long long)control.connections, (unsigned long long)control.active_session, station.result, station.freq_mhz,
        station.state == NW_STA_UP ? 1u : 0u,
        (unsigned long long)control.dispatched, (unsigned long long)control.accepted, control.last_operation, control.last_status,
        __atomic_load_n(&apiRequests[0], __ATOMIC_RELAXED), __atomic_load_n(&apiRequests[1], __ATOMIC_RELAXED),
        __atomic_load_n(&apiScans, __ATOMIC_RELAXED), __atomic_load_n(&apiAccepted, __ATOMIC_RELAXED),
        __atomic_load_n(&apiRejected, __ATOMIC_RELAXED), __atomic_load_n(&apiJoinError, __ATOMIC_RELAXED),
        __atomic_load_n(&wakeSignals, __ATOMIC_RELAXED), __atomic_load_n(&idlePolls, __ATOMIC_RELAXED),
        __atomic_load_n(&activePolls, __ATOMIC_RELAXED), __atomic_load_n(&countryGetsOk, __ATOMIC_RELAXED),
        __atomic_load_n(&countryGetsFailed, __ATOMIC_RELAXED), __atomic_load_n(&countryGetLength, __ATOMIC_RELAXED),
        __atomic_load_n(&linkedShortTimeouts, __ATOMIC_RELAXED), __atomic_load_n(&linkedLongTimeouts, __ATOMIC_RELAXED),
        __atomic_load_n(&dhcpDiscovers, __ATOMIC_RELAXED),
        __atomic_load_n(&dhcpRequests, __ATOMIC_RELAXED), __atomic_load_n(&dhcpRenewRequests, __ATOMIC_RELAXED),
        __atomic_load_n(&dhcpAcks, __ATOMIC_RELAXED), __atomic_load_n(&dhcpNaks, __ATOMIC_RELAXED),
        (unsigned long long)__atomic_load_n(&dhcpLastRenewMs, __ATOMIC_RELAXED),
        (unsigned long long)__atomic_load_n(&dhcpLastAckMs, __ATOMIC_RELAXED),
        __atomic_load_n(&inputHanded, __ATOMIC_RELAXED),
        (unsigned long long)__atomic_load_n(&inputAccounted, __ATOMIC_RELAXED),
        __atomic_load_n(&inputStalls, __ATOMIC_RELAXED),
        __atomic_load_n(&stallRecoveries, __ATOMIC_RELAXED),
        __atomic_load_n(&bootRetries, __ATOMIC_RELAXED),
        gMsiLineAttached ? 1u : 0u,
        __atomic_load_n(&gMsiState, __ATOMIC_ACQUIRE) == kMsiAttached ? 1u : 0u,
        __atomic_load_n(&gMsiCount, __ATOMIC_RELAXED),
        __atomic_load_n(&gMsiBits, __ATOMIC_RELAXED),
        gMsiAttachRc,
        __atomic_load_n(&gMsiState, __ATOMIC_ACQUIRE) == kMsiStormMuted ? 1u : 0u,
        __atomic_load_n(&sleepCycles, __ATOMIC_RELAXED),
        __atomic_load_n(&suspendFailures, __ATOMIC_RELAXED),
        __atomic_load_n(&wakeRecoveries, __ATOMIC_RELAXED),
        __atomic_load_n(&wakeAuthOk, __ATOMIC_RELAXED),
        __atomic_load_n(&wakeDhcpOk, __ATOMIC_RELAXED),
        configuredIPv4,
        __atomic_load_n(&fwFaultRecoveries, __ATOMIC_RELAXED),
        __atomic_load_n(&reconnectTimeouts, __ATOMIC_RELAXED),
        opd2404_wifi_ps_get(), __atomic_load_n(&powerSaveLost, __ATOMIC_RELAXED),
        __atomic_load_n(&powerSaveResult, __ATOMIC_RELAXED), __atomic_load_n(&firmwareRestarts, __ATOMIC_RELAXED),
        rx, tx, ring, link, failDump, stallDump, message);
    if (n <= 0 || size_t(n) >= room) return 0;
    unsigned used = n;
    const unsigned count = __atomic_load_n(&bootCount, __ATOMIC_ACQUIRE);
    if (consumeLogs) {
        if (count >= kBootMsgCap && nextMessage <= count - kBootMsgCap) nextMessage = count - (kBootMsgCap - 1);
        for (unsigned i = 0; nextMessage <= count && i < 8; ++i) {
            const auto &record = bootMessages[(nextMessage - 1) % kBootMsgCap];
            if (__atomic_load_n(&record.seq, __ATOMIC_ACQUIRE) != nextMessage) break;
            char copy[sizeof(record.line)]; memcpy(copy, record.line, sizeof(copy)); copy[sizeof(copy) - 1] = 0;
            if (__atomic_load_n(&record.seq, __ATOMIC_ACQUIRE) != nextMessage) break;
            const int bytes = snprintf(text + used, room - used, "OPD2404 radio log %u %s\n", nextMessage, copy);
            if (bytes <= 0 || size_t(bytes) >= room - used) break;
            used += bytes; ++nextMessage;
        }
    } else if (count) {
        unsigned start = count > maxRecentLogs ? count - maxRecentLogs + 1 : 1;
        if (count >= kBootMsgCap && start <= count - kBootMsgCap) start = count - (kBootMsgCap - 1);
        for (unsigned seq = start; seq <= count; ++seq) {
            const auto &record = bootMessages[(seq - 1) % kBootMsgCap];
            if (__atomic_load_n(&record.seq, __ATOMIC_ACQUIRE) != seq) continue;
            char copy[sizeof(record.line)]; memcpy(copy, record.line, sizeof(copy)); copy[sizeof(copy) - 1] = 0;
            if (__atomic_load_n(&record.seq, __ATOMIC_ACQUIRE) != seq) continue;
            const int bytes = snprintf(text + used, room - used, "OPD2404 radio log %u %s\n", seq, copy);
            if (bytes <= 0 || size_t(bytes) >= room - used) break;
            used += bytes;
        }
    }
    return used;
}
extern "C" unsigned opd2404_wifi_report(char *text, size_t room) {
    return formatWifiReport(text, room, true, 0);
}
extern "C" unsigned opd2404_wifi_sysctl_report(char *text, size_t room) {
    return formatWifiReport(text, room, false, 24);
}
extern "C" void opd2404_wifi_start(bool trained) {
    setStage(1);
    if (!leaseLock) leaseLock = IOSimpleLockAlloc();
    if (!leaseLock) return;
    auto map = [](uint32_t address, unsigned bytes) -> IOMemoryMap * {
        auto *region = IODeviceMemory::withRange(address, bytes);
        auto *mapping = region ? region->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
        OSSafeReleaseNULL(region); return mapping;
    };
    OSSharedPtr<IOMemoryMap> dbi(map(kPcie0DbiBase, 0x1000), OSNoRetain);
    OSSharedPtr<IOMemoryMap> config(map(0x60100000, 0x1000), OSNoRetain);
    OSSharedPtr<IOMemoryMap> bar(map(0x60400000, 0x200000), OSNoRetain);
    if (!config || !bar) {
        IOLog("OPD2404 ath12k: failed to map PCIe config/BAR0\n");
        return;
    }
    if (dbi) {
        gMsiDbi = reinterpret_cast<volatile uint32_t *>(dbi->getVirtualAddress());
    }
    gCfg = reinterpret_cast<volatile uint32_t *>(config->getVirtualAddress());
    auto *registers = reinterpret_cast<volatile uint32_t *>(bar->getVirtualAddress());
    bootRegs = registers;
    publishMac();
    setStage(2);
    static const lx_platform platform = {pNow, pSleep, pPoll, pLog, pHalt, hAlloc, hFree, pDmaAlloc,
        pDmaFree, pDmaMap, pDmaSync, pFwGet, pNowNs, pBootNs, pBusyDelayUs, _disable_preemption, _enable_preemption};
    static nw_board board{};
    board.bar = reinterpret_cast<void *>(bar->getVirtualAddress());
    board.bar_len = 0x200000; board.device_id = 0x1107; board.irq_base = 1000;
    board.cfg_read = pCfgRead; board.cfg_write = pCfgWrite; board.msi_target = pMsiTarget;
    nw_wifi_set_platform(&platform);
    // cfg80211 binds its nl80211 dispatch during nw_wifi_start. The
    // Darwin control endpoint must already provide its send callback.
    runtimeResult = controlStart();
    if (runtimeResult) {
        native_wifi_logf(3, "wifi: control endpoint registration failed: %d", runtimeResult);
        IOLog("OPD2404 ath12k: control endpoint registration failed: %d\n", runtimeResult);
        gMsiDbi = nullptr;
        gCfg = nullptr;
        bootRegs = nullptr;
        return;
    }
    // Only the running worker holds boot-lifetime MMIO references.
    if (dbi) dbi->retain();
    bar->retain();

    constexpr unsigned kMaxBootAttempts = 3;
    constexpr uint64_t kBootTimeoutMs = 25000;
    bool netAttached = false;
    uint8_t radioMac[6]{};

    auto tryAttachNetwork = [&]() -> bool {
        if (netAttached) return true;
        sheng_wifi_net_start(radioMac);
        netAttached = !opd2404_wifi_get_ready || opd2404_wifi_get_ready() != 0;
        return netAttached;
    };

    uint64_t controlSession = 0, nextControlCheck = 0;
    auto controlReady = [&]() -> uint64_t {
        nw_control_stats stats{};
        nw_wifi_control_stats_get(&stats);
        return stats.active_session && stats.active_session == opd2404_wifi_control_ready()
            ? stats.active_session : 0;
    };
    bool pciReady = trained;
    bool teardownPending = false;
    bool resetWindow = true, physicalWake = false;
    auto pcieLinkInL0 = [&]() -> bool {
        if (!gMsiDbi) return true;
        const uint32_t dbg = gMsiDbi[0x728 / 4];
        return dbg != 0xffffffffu && (dbg & 0x3fu) == 0x11u;
    };
    auto suspendPci = [&]() {
        teardownPending = !opd2404_wifi_suspend_pci || !opd2404_wifi_suspend_pci();
        if (teardownPending) __atomic_add_fetch(&suspendFailures, 1u, __ATOMIC_RELAXED);
        return !teardownPending;
    };
    auto adoptNetwork = [&]() {
        if (!netAttached) return;
        if (opd2404_wifi_net_did_wake) opd2404_wifi_net_did_wake(resetWindow, physicalWake);
        opd2404_wifi_awdl_wake();
        resetWindow = physicalWake = false;
    };
    int powerSave = 1;
    PE_parse_boot_argn("opd2404-wifi-ps", &powerSave, sizeof(powerSave));
    unsigned restartsSeen = 0;
    uint64_t restartSince = 0;
    bool resetAwdl = false;
    auto bringUpRadio = [&](bool isResume) -> bool {
        // Mapping, LTSSM and GDSC failures all require another teardown
        // pass. Reuse the existing worker's backoff, never retrain first.
        if (sleepRequested()) return false;
        if (teardownPending && (!suspendPci() || sleepRequested())) return false;
        const uint8_t *image = nullptr;
        size_t bytes = 0;
        const unsigned waits = isResume ? 4u : 360u;
        for (unsigned i = 0; i < waits; ++i) {
            if (sleepRequested()) return false;
            if (!pFwGet("amss.bin", &image, &bytes) && image && bytes) break;
            image = nullptr;
            IOSleep(250);
        }
        if (!image || !bytes) {
            IOLog("OPD2404 ath12k: amss.bin unavailable, deferring radio startup\n");
            return false;
        }
        bool ready = false;
        for (unsigned attempt = 1; attempt <= kMaxBootAttempts && !ready; ++attempt) {
            if (sleepRequested()) {
                return false;
            }
            if (isResume || attempt > 1) {
                if (attempt > 1) __atomic_add_fetch(&bootRetries, 1u, __ATOMIC_RELAXED);
                setStage(2); // Keep sysctl off BAR0 while PCIe0 resets/retrains.
                if (pciReady && pcieLinkInL0()) {
                    const uint32_t ep = gCfg[0];
                    if (ep == 0x110717cbu) {
                        gCfg[1] = (gCfg[1] & 0xffffu) & ~4u;
                        __asm__ volatile("dsb sy" ::: "memory");
                    }
                }
                pciReady = opd2404_wifi_retrain_pci && opd2404_wifi_retrain_pci();
                if (!pciReady) {
                    IOLog("OPD2404 ath12k: %s attempt %u PCIe retrain failed\n",
                          isResume ? "resume" : "boot", attempt);
                    continue;
                }
            }
            if (!arenaInit() || gCfg[0] != 0x110717cb || (gCfg[4] & ~15u) != 0x60400000 ||
                (gCfg[1] & 6) != 2 || !findCaps()) {
                IOLog("OPD2404 ath12k: %s attempt %u preflight failed ep=%08x bar=%08x cmd=%04x\n",
                      isResume ? "resume" : "boot", attempt, gCfg[0], gCfg[4], gCfg[1] & 0xffff);
                continue;
            }
            bhiOffset = registers[0x28 / 4];
            if (!bhiOffset || (bhiOffset & 3) || bhiOffset > 0x200000 - 0x40) {
                IOLog("OPD2404 ath12k: %s attempt %u invalid bhiOffset=0x%x\n",
                      isResume ? "resume" : "boot", attempt, bhiOffset);
                continue;
            }
            // Stage 18 of board bring-up owns a 128 MiB stage-1 DMA window. All MSI
            // writes land in the reserved first page while the driver polls its rings.
            gCfg[1] = (gCfg[1] & 0xffff) | 6;
            __asm__ volatile("dsb sy" ::: "memory");
            if ((gCfg[1] & 6) != 6) {
                IOLog("OPD2404 ath12k: %s attempt %u failed to enable bus master cmd=%04x\n",
                      isResume ? "resume" : "boot", attempt, gCfg[1] & 0xffff);
                continue;
            }
            board.msi_cap = gMsiCap;
            __atomic_store_n(&gMsiState, kMsiIdle, __ATOMIC_RELEASE);
            gMsiResumeCount = 0u;
            gLastObservedEe = 2u;
            __atomic_store_n(&gMsiCount, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gMsiBits, 0u, __ATOMIC_RELAXED);
            __atomic_store_n(&gMsiPending, 0u, __ATOMIC_RELEASE);
            nw_wifi_stats.stage = 0;
            nw_wifi_stats.last_err = 0;
            __atomic_store_n(&reportEe, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&reportBhi, 0u, __ATOMIC_RELEASE);
            setStage(3);
            runtimeResult = nw_wifi_start(&platform, &board);
            if (runtimeResult) {
                controlKickClient();
                gCfg[1] = (gCfg[1] & 0xffff) & ~4u;
                __asm__ volatile("dsb sy" ::: "memory");
                IOLog("OPD2404 ath12k: %s attempt %u nw_wifi_start failed err=%d ee=%x bhi=%x\n",
                      isResume ? "resume" : "boot", attempt, runtimeResult,
                      bootRegs[(bhiOffset + 0x28) / 4], bootRegs[(bhiOffset + 0x2c) / 4]);
                continue;
            }
            // nw_mainline_init clears its settings on each cold start and S2idle resume.
            nw_wifi_power_save(powerSave != 0);
            __atomic_store_n(&powerSaveState, -1, __ATOMIC_RELEASE);
            restartsSeen = 0;
            resetAwdl = false;
            restartSince = 0;
            setStage(4);
            nw_wifi_irq_mode(0);
            const uint64_t bootStartMs = pNow();
            uint64_t nextBootEeCheck = bootStartMs + 5000;
            while (!ready) {
                if (sleepRequested()) {
                    nw_wifi_stop();
                    controlKickClient();
                    gCfg[1] = (gCfg[1] & 0xffff) & ~4u;
                    __asm__ volatile("dsb sy" ::: "memory");
                    setStage(2);
                    return false;
                }
                const int busy = nw_wifi_step();
                if (nw_wifi_stats.stage >= 4) {
                    nw_wifi_status st{}; nw_wifi_status_get(&st);
                    memcpy(radioMac, st.mac, sizeof(radioMac));
                    msiProgramAndAttach();
                    gMsiResumeCount = __atomic_load_n(&gMsiCount, __ATOMIC_ACQUIRE);
                    gLastObservedEe = 2u;
                    controlSession = controlReady();
                    if (!controlSession) {
                        // launchd may still be restarting the old process.
                        // Publish only after the new session has attached.
                        nextControlCheck = 0;
                    } else if (!netAttached) {
                        (void)tryAttachNetwork();
                    } else {
                        adoptNetwork();
                    }
                    ready = true;
                    IOLog("OPD2404 ath12k: %s on attempt %u (%llu ms) mac=%02x:%02x:%02x:%02x:%02x:%02x net=%d\n",
                          isResume ? "resumed" : "published", attempt,
                          (unsigned long long)(pNow() - bootStartMs),
                          st.mac[0], st.mac[1], st.mac[2], st.mac[3], st.mac[4], st.mac[5],
                          netAttached ? 1 : 0);
                    break;
                }
                const uint64_t nowMs = pNow();
                const uint64_t elapsed = nowMs - bootStartMs;
                uint32_t curEe = 2u;
                bool fwDead = false;
                if (elapsed >= 5000 && nowMs >= nextBootEeCheck) {
                    nextBootEeCheck = nowMs + 100;
                    curEe = bootRegs[(bhiOffset + 0x28) / 4];
                    // MHI EE 3 = RDDM (crash dump), EE >= 8 = dead/unmapped link (0xffffffff).
                    fwDead = (curEe == 3u || curEe >= 8u);
                }
                if (elapsed >= kBootTimeoutMs || fwDead) {
                    if (!fwDead) curEe = bootRegs[(bhiOffset + 0x28) / 4];
                    const uint32_t curBhi = curEe < 8u ? bootRegs[(bhiOffset + 0x2c) / 4] : 0xffffffffu;
                    IOLog("OPD2404 ath12k: %s attempt %u bringup %s after %llu ms (driver=%u err=%d ee=%x bhi=%x)\n",
                          isResume ? "resume" : "boot", attempt, fwDead ? "firmware fault" : "timed out",
                          (unsigned long long)elapsed, nw_wifi_stats.stage, nw_wifi_stats.last_err,
                          curEe, curBhi);
                    nw_wifi_stop();
                    controlKickClient();
                    gCfg[1] = (gCfg[1] & 0xffff) & ~4u;
                    __asm__ volatile("dsb sy" ::: "memory");
                    setStage(2);
                    break;
                }
                if (busy) {
                    thread_yield_to_preemption();
                } else {
                    __atomic_add_fetch(&activePolls, 1u, __ATOMIC_RELAXED);
                    waitForRadio(1);
                }
            }
        }
        if (!ready) setStage(2);
        return ready;
    };

    bool published = trained && bringUpRadio(false);
    uint64_t nextRetryAt = 0;
    unsigned retryBackoffTries = 0;
    if (!published) {
        if (opd2404_wifi_net_set_online) opd2404_wifi_net_set_online(false);
        IOLog("OPD2404 ath12k: initial publish deferred (stage=%u driver=%u err=%d); worker stays active for recovery\n",
              __atomic_load_n(&runtimeStage, __ATOMIC_ACQUIRE),
              nw_wifi_stats.stage, nw_wifi_stats.last_err);
        nextRetryAt = pNow() + 10000;
    }

    constexpr uint64_t kNetAttachFastMs = 25;
    constexpr unsigned kNetAttachFastLimit = 40;
    constexpr uint64_t kNetAttachSlowMs = 500;
    unsigned netAttachFastTries = 0;
    auto scheduleNetAttach = [&](bool resetTries) -> uint64_t {
        if (netAttached) {
            netAttachFastTries = 0;
            return 0;
        }
        if (resetTries) netAttachFastTries = 0;
        const uint64_t delayMs = netAttachFastTries < kNetAttachFastLimit ? kNetAttachFastMs : kNetAttachSlowMs;
        if (netAttachFastTries < kNetAttachFastLimit) ++netAttachFastTries;
        return pNow() + delayMs;
    };

    uint64_t quietSince = 0;
    uint64_t nextDpSnap = 0;
    uint64_t nextNetAttachAt = published ? scheduleNetAttach(true) : 0;
    uint32_t quietState = UINT32_MAX;
    unsigned lastWake = 0;
    unsigned stallBudgetUsed = 0, lastAck = 0;
    uint64_t stallWindow = 0;
    unsigned stallStage = 0;
    uint64_t stallDeadline = 0;
    uint64_t postWakeReconnectAt = 0;
    uint64_t postWakeDeadlineMs = 0, linkedSince = 0;
    bool recoveryClosed = false;
    uint32_t stallToken = 0;
    bool realWakePending = false, wakeCycleActive = false, wakeAuthCounted = false;

    unsigned consecutiveDeadEe = 0;
    int prevResult = 0;

    bool faultPending = false;
    uint64_t nextFaultAttempt = 0;
    auto armWakeTracking = [&]() {
        if (faultPending) {
            __atomic_add_fetch(&fwFaultRecoveries, 1u, __ATOMIC_RELAXED);
            faultPending = false;
        }
        const uint64_t now = pNow();
        if (postWakeDeadlineMs && !realWakePending) return;
        wakeCycleActive = realWakePending;
        if (realWakePending) __atomic_add_fetch(&wakeRecoveries, 1u, __ATOMIC_RELAXED);
        realWakePending = false;
        wakeAuthCounted = false;

        recoveryClosed = false;
        linkedSince = 0;
        postWakeReconnectAt = now + 2500;
        if (!postWakeDeadlineMs) postWakeDeadlineMs = now + kReconnectWindowMs;
    };

    for (;;) {
        const uint32_t request = __atomic_load_n(&gSleepRequest, __ATOMIC_ACQUIRE);
        if (request & 1u) {
            const uint32_t activeGen = request >> 1;
            wakeCycleActive = false;
            IOLog("OPD2404 ath12k: suspending wireless stack and PCIe0 for system sleep (gen=%u)\n", activeGen);
            setStage(2);
            postWakeReconnectAt = postWakeDeadlineMs = linkedSince = 0;
            resetWindow = true;
            if (opd2404_wifi_net_will_sleep) opd2404_wifi_net_will_sleep();
            pciReady = false;
            if (published) {
                if (restartSince) opd2404_wifi_awdl_sleep_quiesce(false);
                else opd2404_wifi_awdl_sleep_quiesce(true);
                msiSuspendAndMask();
                nw_wifi_stop();
                controlKickClient();
                published = false;
            }
            const bool suspendOk = suspendPci();
            if (!suspendOk) {
                IOLog("OPD2404 ath12k: PCIe0 suspend sequence reported incomplete teardown (gen=%u)\n", activeGen);
            }
            __atomic_add_fetch(&sleepCycles, 1u, __ATOMIC_RELAXED);
            __atomic_store_n(&gSleepAck, (request & ~1u) | (suspendOk ? 0u : 1u), __ATOMIC_RELEASE);
            while (__atomic_load_n(&gSleepRequest, __ATOMIC_ACQUIRE) == request) {
                assert_wait_timeout(event_t(&gSleepRequest), THREAD_UNINT, 250, NSEC_PER_MSEC);
                if (__atomic_load_n(&gSleepRequest, __ATOMIC_ACQUIRE) != request) {
                    clear_wait(current_thread(), THREAD_AWAKENED);
                    break;
                }
                thread_block(THREAD_CONTINUE_NULL);
            }

            if (sleepRequested()) {
                // Another sleep cycle arrived before wake completed.
                continue;
            }

            IOLog("OPD2404 ath12k: resuming wireless stack and retraining PCIe0 after wake (gen=%u)\n", activeGen);
            stallStage = 0;

            consecutiveDeadEe = 0;
            retryBackoffTries = 0;
            realWakePending = __atomic_load_n(&gCompletedSleep, __ATOMIC_ACQUIRE) == request;
            physicalWake = realWakePending;
            postWakeDeadlineMs = pNow() + kReconnectWindowMs;
            recoveryClosed = false;
            postWakeReconnectAt = pNow() + 2500;
            published = bringUpRadio(true);
            if (published) {
                nextRetryAt = 0;
                nextNetAttachAt = scheduleNetAttach(true);
                armWakeTracking();
            } else {
                if (opd2404_wifi_net_set_online) opd2404_wifi_net_set_online(false);
                nextRetryAt = pNow() + 10000;
                IOLog("OPD2404 ath12k: post-wake bringup did not complete; scheduled retry in 10s\n");
            }
            quietSince = 0;
            nextDpSnap = 0;
            continue;
        }

        if (!published) {
            const uint64_t nowIdle = pNow();
            if (nextRetryAt && nowIdle >= nextRetryAt) {
                ++retryBackoffTries;
                IOLog("OPD2404 ath12k: background radio recovery retry %u\n", retryBackoffTries);
                published = bringUpRadio(true);
                if (published) {
                    nextRetryAt = 0;
                    retryBackoffTries = 0;
                    nextNetAttachAt = scheduleNetAttach(true);
                    armWakeTracking();
                } else {
                    if (opd2404_wifi_net_set_online) opd2404_wifi_net_set_online(false);
                    nextRetryAt = pNow() + (retryBackoffTries < 3u ? 30000u : 120000u);
                }
                continue;
            }
            waitForRadio(250);
            continue;
        }

        if (!restartSince) maybeActivateMsiMode();
        const int requested = __atomic_exchange_n(&powerSaveRequest, -1, __ATOMIC_ACQ_REL);
        if (requested >= 0) {
            powerSave = requested;
            nw_wifi_power_save(powerSave);
        }
        bool awdlActive = false;
        const int busy = nw_wifi_step();
        if (published) {
            const uint64_t nowSnap = pNow();
            bool restarting = false;
            const unsigned restarts = nw_wifi_restarts(&restarting);
            if (restarts != restartsSeen || (restarting && !restartSince)) {
                // 固件重启后旧虚拟接口已失效，只在完整移除后释放其描述符。
                if (!restartSince && netAttached) {
                    resetAwdl = opd2404_wifi_awdl_running();
                    opd2404_wifi_awdl_sleep_quiesce(false);
                    if (controlSession && opd2404_wifi_net_will_sleep) opd2404_wifi_net_will_sleep();
                }
                controlSession = 0;
                restartsSeen = restarts;
                __atomic_store_n(&firmwareRestarts, restarts, __ATOMIC_RELAXED);
                restartSince = nowSnap;
                linkedSince = 0;
                stallStage = 0;
            }
            // Let ath12k pump its own recovery before probing peer tables or
            // touching the network. A wedged restart uses the existing PCIe backoff.
            if (restarting && nowSnap - restartSince < kBootTimeoutMs) {
                uint32_t attached = kMsiAttached;
                if (__atomic_compare_exchange_n(&gMsiState, &attached, kMsiIdle, false,
                                                __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
                    gMsiResumeCount = __atomic_load_n(&gMsiCount, __ATOMIC_ACQUIRE);
                }
                nw_wifi_irq_mode(0);
                if (busy) thread_yield_to_preemption();
                else waitForRadio(1);
                continue;
            }
            if (resetAwdl) {
                restarting = true;
                nextDpSnap = 0;
                consecutiveDeadEe = 1;
            } else if (restartSince && !restarting) {
                restartSince = 0;
                nextControlCheck = 0;
                nextDpSnap = 0;
                msiProgramAndAttach();
                gMsiResumeCount = __atomic_load_n(&gMsiCount, __ATOMIC_ACQUIRE);
            }
            if (!restarting && nowSnap >= nextControlCheck) {
                nextControlCheck = nowSnap + 500;
                const uint64_t session = controlReady();
                if (session != controlSession) {
                    if (controlSession && netAttached) {
                        opd2404_wifi_awdl_sleep_quiesce(true);
                        if (opd2404_wifi_net_will_sleep) opd2404_wifi_net_will_sleep();
                    }
                    controlSession = session;
                    stallStage = 0;
                    linkedSince = 0;
                    // Start the timer on loss, not on each replacement INFO.
                    if (!postWakeDeadlineMs) {
                        resetWindow = true;
                        recoveryClosed = false;
                        postWakeDeadlineMs = nowSnap + kReconnectWindowMs;
                        postWakeReconnectAt = nowSnap + 2500;
                    }
                    if (session) {
                        if (netAttached) adoptNetwork();
                        else {
                            netAttachFastTries = 0;
                            nextNetAttachAt = nowSnap;
                        }
                    }
                }
                if (!session) controlKickClient();
                else if (netAttached && !stallStage) opd2404_wifi_net_service();
            }
            if (!restarting && controlSession && !netAttached && nextNetAttachAt && nowSnap >= nextNetAttachAt) {
                if (tryAttachNetwork()) {
                    nextNetAttachAt = 0;
                    netAttachFastTries = 0;
                } else {
                    nextNetAttachAt = scheduleNetAttach(false);
                }
            }
            if (postWakeReconnectAt && nowSnap >= postWakeDeadlineMs) {
                postWakeReconnectAt = 0;
                recoveryClosed = true;
                __atomic_add_fetch(&reconnectTimeouts, 1u, __ATOMIC_RELAXED);
                IOLog("OPD2404 ath12k: reconnect deadline expired\n");
            }
            if (!restarting && controlSession && netAttached && !stallStage && postWakeReconnectAt &&
                nowSnap >= postWakeReconnectAt) {
                const int step = opd2404_wifi_net_wake_reconnect_step ?
                    opd2404_wifi_net_wake_reconnect_step() : kOpdWifiWakeDone;
                if (step != kOpdWifiWakeLinked) linkedSince = 0;
                if (step == kOpdWifiWakeLinked) {
                    if (!linkedSince) linkedSince = nowSnap;
                    // Do not require DHCP on static, IPv6 or retained leases.
                    if (leaseSnapshot().acknowledged || nowSnap - linkedSince >= 15000) {
                        IOLog("OPD2404 ath12k: reconnect stable\n");
                        postWakeReconnectAt = 0;
                        recoveryClosed = true;
                    } else postWakeReconnectAt = nowSnap + 500;
                } else if (step == kOpdWifiWakeExhausted || step == kOpdWifiWakeCancelled ||
                           step == kOpdWifiWakeDone) {
                    IOLog("OPD2404 ath12k: reconnect %s\n",
                          step == kOpdWifiWakeExhausted ? "attempts exhausted" : "cancelled or no profile");
                    postWakeReconnectAt = 0;
                    recoveryClosed = true;
                } else postWakeReconnectAt = nowSnap + (step == kOpdWifiWakeNeedScan ? 3000 : 1000);
            }
            if (nowSnap >= nextDpSnap) {
                nextDpSnap = nowSnap + 500;
                const bool l0Now = pcieLinkInL0();
                const uint32_t liveEe = l0Now ? bootRegs[(bhiOffset + 0x28) / 4] : 0xffffffffu;
                __atomic_store_n(&reportEe, liveEe, __ATOMIC_RELEASE);
                if (liveEe < 8u && liveEe != 3u)
                    __atomic_store_n(&reportBhi, bootRegs[(bhiOffset + 0x2c) / 4], __ATOMIC_RELEASE);
                if (liveEe != 2u) {
                    uint32_t attached = kMsiAttached;
                    if (__atomic_compare_exchange_n(&gMsiState, &attached, kMsiIdle, false,
                                                    __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
                        nw_wifi_irq_mode(0);
                        gMsiResumeCount = __atomic_load_n(&gMsiCount, __ATOMIC_ACQUIRE);
                        if (liveEe < 8u) msiProgramAndAttach();
                    }
                    if (liveEe != gLastObservedEe) {
                        const bool linkMapped = liveEe < 8u;
                        const uint32_t bhiVal = linkMapped ? bootRegs[(bhiOffset + 0x2c) / 4] : 0xffffffffu;
                        const uint32_t errVal = linkMapped ? bootRegs[(bhiOffset + 0x30) / 4] : 0xffffffffu;
                        const uint32_t dbg1   = linkMapped ? bootRegs[(bhiOffset + 0x34) / 4] : 0xffffffffu;
                        const uint32_t dbg2   = linkMapped ? bootRegs[(bhiOffset + 0x38) / 4] : 0xffffffffu;
                        const uint32_t dbg3   = linkMapped ? bootRegs[(bhiOffset + 0x3c) / 4] : 0xffffffffu;
                        IOLog("OPD2404 ath12k: runtime ee transition %x -> %x (bhi=%08x err=%08x dbg=%08x %08x %08x arena=%zuK/%u/%u)\n",
                              gLastObservedEe, liveEe, bhiVal, errVal, dbg1, dbg2, dbg3,
                              gArena.used / 1024, gArena.count, gArena.failures);
                        gLastObservedEe = liveEe;
                    }
                } else if (gLastObservedEe != 2u) {
                    gMsiResumeCount = __atomic_load_n(&gMsiCount, __ATOMIC_ACQUIRE);
                    IOLog("OPD2404 ath12k: runtime ee recovered %x -> 2 (msi=%u/%u)\n",
                          gLastObservedEe, __atomic_load_n(&gMsiCount, __ATOMIC_RELAXED), gMsiResumeCount);
                    gLastObservedEe = 2u;
                }
                if (restarting || liveEe == 3u || liveEe >= 8u) {
                    if (++consecutiveDeadEe >= 2u) {
                        IOLog("OPD2404 ath12k: runtime firmware/link fault (ee=0x%x), self-healing\n", liveEe);
                        consecutiveDeadEe = 0;
                        gLastObservedEe = 2u;
                        setStage(2);
                        // Preserve the deadline and pending retry across firmware
                        // resets, but never count downtime as stable carrier.
                        linkedSince = 0;
                        stallStage = 0;
                        if (opd2404_wifi_net_will_sleep) opd2404_wifi_net_will_sleep();
                        pciReady = false;
                        opd2404_wifi_awdl_sleep_quiesce(false);
                        msiSuspendAndMask();
                        nw_wifi_stop();
                        controlKickClient();
                        published = false;
                        (void)suspendPci();
                        if (!postWakeDeadlineMs) resetWindow = true;
                        faultPending = true;
                        if (opd2404_wifi_net_set_online) opd2404_wifi_net_set_online(false);
                        if (nowSnap < nextFaultAttempt || sleepRequested()) {
                            nextRetryAt = nextFaultAttempt ? nextFaultAttempt : nowSnap + 10000;
                            continue;
                        }
                        nextFaultAttempt = nowSnap + 30000;
                        IOSleep(50);
                        published = bringUpRadio(true);
                        if (published) {
                            nextRetryAt = 0;
                            retryBackoffTries = 0;
                            nextNetAttachAt = scheduleNetAttach(true);
                            armWakeTracking();
                        } else {
                            if (opd2404_wifi_net_set_online) opd2404_wifi_net_set_online(false);
                            nextRetryAt = pNow() + 10000;
                        }
                        stallStage = 0;

                        continue;
                    }
                    // Avoid a data-path snapshot on a suspect endpoint.
                    waitForRadio(250);
                    continue;
                } else {
                    consecutiveDeadEe = 0;
                }
                nw_wifi_status st{}; nw_wifi_status_get(&st);
                snapshotDpState(st);
                if (wakeCycleActive && (nowSnap >= postWakeDeadlineMs || opd2404_wifi_wake_cancelled()))
                    wakeCycleActive = false;
                const auto progress = leaseSnapshot();
                if (wakeCycleActive && controlSession && progress.up && st.state == NW_STA_UP) {
                    if (!wakeAuthCounted) {
                        wakeAuthCounted = true;
                        __atomic_add_fetch(&wakeAuthOk, 1u, __ATOMIC_RELAXED);
                    }
                    if (progress.acknowledged) {
                        __atomic_add_fetch(&wakeDhcpOk, 1u, __ATOMIC_RELAXED);
                        wakeCycleActive = false;
                    }
                }
                if (st.result != 0 && st.result != prevResult && !dpFailDump[0]) {
                    char buf[sizeof(dpFailDump)]{};
                    snprintf(buf, sizeof(buf),
                        "OPD2404 ath12k fail: res=%d assoc_ok=%u rx=[%s] tx=[%s] ring=[%s]\n",
                        st.result, __atomic_load_n(&apiAccepted, __ATOMIC_RELAXED),
                        dpRxState, dpTxReasons, dpRingState);
                    __atomic_add_fetch(&dpSnapGen, 1u, __ATOMIC_ACQ_REL);
                    memcpy(dpFailDump, buf, sizeof(dpFailDump));
                    __atomic_add_fetch(&dpSnapGen, 1u, __ATOMIC_RELEASE);
                }
                prevResult = st.result;
                // A fresh, stable link permits a future independent recovery.
                // A process restart alone never replenishes an exhausted window.
                if (recoveryClosed && postWakeDeadlineMs && !postWakeReconnectAt) {
                    if (!progress.up) linkedSince = 0;
                    else if (!linkedSince) linkedSince = nowSnap;
                    else if (progress.acknowledged || nowSnap - linkedSince >= 15000) {
                        postWakeDeadlineMs = 0;
                        recoveryClosed = false;
                    }
                }
                const unsigned ack = __atomic_load_n(&dhcpAcks, __ATOMIC_RELAXED);
                if (ack != lastAck || nowSnap - stallWindow >= 300000) {
                    lastAck = ack;
                    stallBudgetUsed = 0;
                    stallWindow = nowSnap;
                }
                if (controlSession && st.state == NW_STA_UP && stallStage == 0 &&
                    stallBudgetUsed < 3 && leaseStalled(progress, nowSnap)) {
                    const unsigned curDhcp = progress.attempts;
                    char buf[sizeof(dpStallDump)]{};
                    snprintf(buf, sizeof(buf),
                        "OPD2404 ath12k stall: assoc_ok=%u attempts=%u total_ack=%u rx=[%s] tx=[%s] ring=[%s] link=[%s]\n",
                        __atomic_load_n(&apiAccepted, __ATOMIC_RELAXED),
                        curDhcp, __atomic_load_n(&dhcpAcks, __ATOMIC_RELAXED),
                        dpRxState, dpTxReasons, dpRingState, dpLinkState);
                    __atomic_add_fetch(&dpSnapGen, 1u, __ATOMIC_ACQ_REL);
                    memcpy(dpStallDump, buf, sizeof(dpStallDump));
                    __atomic_add_fetch(&dpSnapGen, 1u, __ATOMIC_RELEASE);
                    stallToken = progress.operation;
                    if (opd2404_wifi_stall_power(false, &stallToken)) {
                        linkedSince = 0;
                        stallStage = 2;
                        stallDeadline = nowSnap + 1000;
                        ++stallBudgetUsed;
                        wakeCycleActive = false;
                    }
                } else if (stallStage == 2 && nowSnap >= stallDeadline) {
                    if (opd2404_wifi_stall_power(true, &stallToken)) {
                        stallStage = 3;
                        stallDeadline = nowSnap + 20000;
                    } else stallStage = 0;
                } else if (stallStage == 3) {
                    const int applied = opd2404_wifi_stall_result(stallToken, !postWakeDeadlineMs);
                    if (applied > 0) {
                        __atomic_add_fetch(&stallRecoveries, 1u, __ATOMIC_RELAXED);
                        if (!postWakeDeadlineMs) {
                            postWakeDeadlineMs = nowSnap + kReconnectWindowMs;
                            recoveryClosed = false;
                        }
                        if (!recoveryClosed) postWakeReconnectAt = nowSnap + 2500;
                    }
                    if (applied || nowSnap >= stallDeadline) stallStage = 0;
                }
            }
        }
        if (published && netAttached && controlSession && !restartSince &&
            !consecutiveDeadEe && !sleepRequested()) {
            awdlActive = opd2404_wifi_awdl_step(pNow());
        }
        if (busy) {
            quietSince = 0;
            thread_yield_to_preemption();
        } else {
            nw_wifi_status station{};
            if (published) nw_wifi_status_get(&station);
            const bool idle = published && (station.state == NW_STA_IDLE || station.state == NW_STA_OFF);
            const bool linked = published && station.state == NW_STA_UP && leaseSnapshot().up;
            const bool msiAttached = __atomic_load_n(&gMsiState, __ATOMIC_ACQUIRE) == kMsiAttached;
            unsigned maxMs = msiAttached ? 250u : (idle ? 4u : 1u);
            if (!msiAttached && (linked || idle)) {
                const unsigned wake = __atomic_load_n(&wakeSignals, __ATOMIC_RELAXED);
                const uint64_t now = pNow();
                if (!quietSince || wake != lastWake || quietState != station.state) quietSince = now;
                lastWake = wake;
                quietState = station.state;
                // An unassociated station has no inbound IP traffic. Once
                // quiet, let scan/control work or its timer end the longer wait.
                // Preserve the receive latency of an associated station.
                if (idle && now - quietSince >= 128) maxMs = 16;
                if (linked && now - quietSince >= 32) maxMs = 4;
            } else {
                quietSince = 0;
            }
            __atomic_add_fetch(idle ? &idlePolls : &activePolls, 1u, __ATOMIC_RELAXED);
            if (published && controlSession && !netAttached && nextNetAttachAt && maxMs > kNetAttachFastMs)
                maxMs = static_cast<unsigned>(kNetAttachFastMs);
            if (awdlActive && maxMs > 5u) maxMs = 5u;
            const unsigned timedOut = waitForRadio(maxMs);
            if (linked && timedOut)
                __atomic_add_fetch(timedOut == 1 ? &linkedShortTimeouts : &linkedLongTimeouts, 1u, __ATOMIC_RELAXED);
        }
    }
}
