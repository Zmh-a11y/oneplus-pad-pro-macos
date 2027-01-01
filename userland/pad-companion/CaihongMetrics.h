/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * CaihongStatus 实时硬件遥测采集器（纯 Objective-C / Mach / IOKit / POSIX）。
 * 覆盖 CPU/四簇频率、内存与压力、实时上下行网速（getifaddrs + NET_RT_IFLIST2 差分）、
 * 整机功耗与 SUPERVOOC/VOOC/PD 电荷泵遥测、温度分级以及完整硬件参数摘要。
 */
#ifndef OPD2404_CAIHONG_METRICS_H
#define OPD2404_CAIHONG_METRICS_H

#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#import <IOKit/ps/IOPowerSources.h>
#import <IOKit/ps/IOPSKeys.h>
#include <arpa/inet.h>
#include <ifaddrs.h>
#include <mach/mach.h>
#include <mach/processor_info.h>
#include <net/if.h>
#include <net/if_dl.h>
#include <net/route.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/socket.h>
#include <sys/sysctl.h>
#include <time.h>

#include "CompanionPolicy.h"

typedef NS_ENUM(NSInteger, CaihongNetLinkKind) {
    CaihongNetLinkOffline = 0,
    CaihongNetLinkWifi = 1,
    CaihongNetLinkUsb = 2,
    CaihongNetLinkEthernet = 3
};

typedef struct {
    /* CPU 与频率 */
    int cpuTotalPct;          /* 0..100, <0 未知 */
    int cpuUserPct;
    int cpuSysPct;
    double loadAvg[3];
    bool hasLoadAvg;
    PadCpuFreqSummary cpuFreq;
    bool lowPowerMode;

    /* 温度与温控状态 */
    PadThermalSummary thermal;
    PadTempLevel cpuTempLevel;
    PadTempLevel battTempLevel;
    NSInteger osThermalState; /* NSProcessInfoThermalState */

    /* 内存与交换 */
    PadMemoryMetrics memory;

    /* 网络速率与累计统计 */
    CaihongNetLinkKind netKind;
    uint64_t rxBytesPerSec;
    uint64_t txBytesPerSec;
    uint64_t sessionRxBytes;
    uint64_t sessionTxBytes;
    uint64_t totalRxPackets;
    uint64_t totalTxPackets;
    uint64_t totalNetErrors;
    char primaryIfName[32];
    char primaryIpv4[INET_ADDRSTRLEN];
    bool wifiReady;
    PadWifiLink wifiLink;

    /* 电池、整机功耗与充电协议 */
    PadBatteryMetrics battery;
    PadChargerDetail charger;
    PadChargerTelemetryEx chargerEx;
    PadChargePolicySummary chargePolicy;
    PadPowerSummary power;
    int batteryHealthPct;     /* 0..100, <0 未知 */
    int batteryCycleCount;    /* 0 次也有效，负数表示未知 */
    bool hasBatteryCurrent;

    /* 手写笔 */
    PadPencilSummary pencil;

    /* 显示、存储与硬件控制回读 */
    int screenWidthPx;
    int screenHeightPx;
    int panelHz;
    int panelAutoMode; /* -1 未知，0 固定，1/2 自适应 */
    int panelAutoMinHz;
    bool hasPanelAutoMinHz;
    int brightnessPct;        /* 0..100, <0 未知 */
    int nightShiftKelvin;     /* 0=关, <0 不支持 */
    bool hasNightShift;
    int torchPct;             /* 0..100 */
    bool hasTorch;
    int chargeLimitPct;       /* 60..100 */
    bool hasChargeLimit;
    int pogoMacKeys;
    bool hasPogoMacKeys;
    bool hasCrashlog;
    bool crashlogHasPanic;
    char crashlogSummary[160];
    int gpuMaxLevel;
    bool hasGpuMaxLevel;
    uint64_t diskTotalBytes;
    uint64_t diskUsedBytes;
    uint64_t uptimeSec;
    char kernelRelease[64];
    char hwModel[64];
    char btSummary[64];
    char wifiSummary[64];

    /* 28 点历史波形曲线 */
    double cpuHistory[OPD2404_SPARKLINE_CAP];
    unsigned cpuHistoryCount;
    double rxHistory[OPD2404_SPARKLINE_CAP];
    unsigned rxHistoryCount;
    double txHistory[OPD2404_SPARKLINE_CAP];
    unsigned txHistoryCount;
} CaihongTelemetrySnapshot;

typedef struct {
    bool showCpu;
    bool showMemory;
    bool showNetwork;
    bool showPower;
    bool showTemp;
    bool netDualRow;
    bool liveBarEnabled;
} CaihongBarDisplayPrefs;

static inline double CaihongMonotonicSeconds(void) {
    struct timespec ts;
    memset(&ts, 0, sizeof(ts));
#ifdef CLOCK_MONOTONIC_RAW
    clock_gettime(CLOCK_MONOTONIC_RAW, &ts);
#else
    clock_gettime(CLOCK_MONOTONIC, &ts);
#endif
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static inline BOOL CaihongReadSysctlInt(const char *name, int *outVal) {
    if (!name || !outVal) return NO;
    int val = 0;
    size_t len = sizeof(val);
    if (sysctlbyname(name, &val, &len, NULL, 0) == 0 && len == sizeof(val)) {
        *outVal = val;
        return YES;
    }
    return NO;
}

static inline NSString *CaihongReadSysctlString(const char *name, size_t maxBytes) {
    if (!name || maxBytes < 2u) return nil;
    char *buf = (char *)calloc(1u, maxBytes + 1u);
    if (!buf) return nil;
    size_t outLen = maxBytes;
    NSString *result = nil;
    if (sysctlbyname(name, buf, &outLen, NULL, 0) == 0 && outLen > 0u) {
        if (outLen > maxBytes) outLen = maxBytes;
        buf[outLen] = '\0';
        result = [NSString stringWithUTF8String:buf];
    }
    free(buf);
    return result;
}

static inline BOOL CaihongInterfaceIsUsbBacked(const char *ifname) {
    if (!ifname || !ifname[0]) return NO;
    static char cachedIfName[32] = {0};
    static BOOL cachedIsUsb = NO;
    static double cachedAtSec = -1000.0;
    double nowSec = CaihongMonotonicSeconds();
    if (cachedIfName[0] != '\0' && strcmp(cachedIfName, ifname) == 0 && (nowSec - cachedAtSec) < 30.0) {
        return cachedIsUsb;
    }
    CFMutableDictionaryRef match = IOBSDNameMatching(kIOMainPortDefault, 0, ifname);
    if (!match) return NO;
    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, match);
    if (svc == IO_OBJECT_NULL) return NO;

    BOOL isUsb = NO;
    io_registry_entry_t cur = svc;
    IOObjectRetain(cur);
    for (int depth = 0; depth < 12 && cur != IO_OBJECT_NULL; ++depth) {
        if (IOObjectConformsTo(cur, "IOUSBHostDevice") ||
            IOObjectConformsTo(cur, "IOUSBHostInterface") ||
            IOObjectConformsTo(cur, "AppleUSBECMData") ||
            IOObjectConformsTo(cur, "AppleUSBNCMData")) {
            isUsb = YES;
            break;
        }
        io_registry_entry_t parent = IO_OBJECT_NULL;
        if (IORegistryEntryGetParentEntry(cur, kIOServicePlane, &parent) != KERN_SUCCESS) {
            break;
        }
        IOObjectRelease(cur);
        cur = parent;
    }
    if (cur != IO_OBJECT_NULL) IOObjectRelease(cur);
    IOObjectRelease(svc);
    strlcpy(cachedIfName, ifname, sizeof(cachedIfName));
    cachedIsUsb = isUsb;
    cachedAtSec = nowSec;
    return isUsb;
}

@interface CaihongMetricsCollector : NSObject
- (void)sampleBarMetricsInto:(CaihongTelemetrySnapshot *)snap prefs:(CaihongBarDisplayPrefs)prefs;
- (void)sampleFullPanelInto:(CaihongTelemetrySnapshot *)snap includeExpanded:(BOOL)expanded;
@end

@implementation CaihongMetricsCollector {
    PadCpuTicks _prevCpu;
    int _lastCpuTotal;
    int _lastCpuUser;
    int _lastCpuSys;

    BOOL _hasNetPrev;
    uint64_t _prevRxBytes;
    uint64_t _prevTxBytes;
    uint64_t _baseRxBytes;
    uint64_t _baseTxBytes;
    double _prevNetTime;
    uint64_t _lastRxRate, _lastTxRate;

    double _cpuHist[OPD2404_SPARKLINE_CAP];
    unsigned _cpuHistCount;
    double _rxHist[OPD2404_SPARKLINE_CAP];
    unsigned _rxHistCount;
    double _txHist[OPD2404_SPARKLINE_CAP];
    unsigned _txHistCount;

    BOOL _hasSmoothCpuTemp;
    int _smoothCpuTempDeciC;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        memset(&_prevCpu, 0, sizeof(_prevCpu));
        _lastCpuTotal = -1;
        _lastCpuUser = -1;
        _lastCpuSys = -1;
        [self sampleCpuUsageOnlyIntoTotal:NULL user:NULL sys:NULL];
    }
    return self;
}

- (PadCpuTicks)readAggregatedCpuTicks {
    PadCpuTicks ticks;
    memset(&ticks, 0, sizeof(ticks));
    mach_port_t host = mach_host_self();

    natural_t cpuCount = 0;
    processor_info_array_t infoArray = NULL;
    mach_msg_type_number_t infoCount = 0;
    kern_return_t kr = host_processor_info(host, PROCESSOR_CPU_LOAD_INFO,
                                           &cpuCount, &infoArray, &infoCount);
    if (kr == KERN_SUCCESS && infoArray != NULL && cpuCount > 0u) {
        for (natural_t i = 0; i < cpuCount; ++i) {
            size_t base = (size_t)i * (size_t)CPU_STATE_MAX;
            if (base + CPU_STATE_MAX > (size_t)infoCount) break;
            ticks.user += (uint64_t)(uint32_t)infoArray[base + CPU_STATE_USER];
            ticks.system += (uint64_t)(uint32_t)infoArray[base + CPU_STATE_SYSTEM];
            ticks.idle += (uint64_t)(uint32_t)infoArray[base + CPU_STATE_IDLE];
            ticks.nice += (uint64_t)(uint32_t)infoArray[base + CPU_STATE_NICE];
        }
        vm_deallocate(mach_task_self(), (vm_address_t)infoArray,
                      (vm_size_t)infoCount * sizeof(integer_t));
        ticks.valid = true;
    } else {
        host_cpu_load_info_data_t info;
        mach_msg_type_number_t count = HOST_CPU_LOAD_INFO_COUNT;
        if (host_statistics(host, HOST_CPU_LOAD_INFO, (host_info_t)&info, &count) == KERN_SUCCESS) {
            ticks.user = info.cpu_ticks[CPU_STATE_USER];
            ticks.system = info.cpu_ticks[CPU_STATE_SYSTEM];
            ticks.idle = info.cpu_ticks[CPU_STATE_IDLE];
            ticks.nice = info.cpu_ticks[CPU_STATE_NICE];
            ticks.valid = true;
        }
    }
    mach_port_deallocate(mach_task_self(), host);
    return ticks;
}

- (void)sampleCpuUsageOnlyIntoTotal:(int *)outTotal user:(int *)outUser sys:(int *)outSys {
    PadCpuTicks now = [self readAggregatedCpuTicks];
    if (_prevCpu.valid && now.valid &&
        now.user >= _prevCpu.user && now.system >= _prevCpu.system &&
        now.idle >= _prevCpu.idle && now.nice >= _prevCpu.nice) {
        double du = (double)(now.user - _prevCpu.user);
        double ds = (double)(now.system - _prevCpu.system);
        double di = (double)(now.idle - _prevCpu.idle);
        double dn = (double)(now.nice - _prevCpu.nice);
        double tot = du + ds + di + dn;
        if (tot > 0.0) {
            int totalPct = (int)(((du + ds + dn) * 100.0 / tot) + 0.5);
            int userPct = (int)(((du + dn) * 100.0 / tot) + 0.5);
            int sysPct = (int)((ds * 100.0 / tot) + 0.5);
            if (totalPct < 0) totalPct = 0;
            if (totalPct > 100) totalPct = 100;
            if (userPct < 0) userPct = 0;
            if (userPct > 100) userPct = 100;
            if (sysPct < 0) sysPct = 0;
            if (sysPct > 100) sysPct = 100;
            _lastCpuTotal = totalPct;
            _lastCpuUser = userPct;
            _lastCpuSys = sysPct;
            opd2404_sparkline_push(_cpuHist, OPD2404_SPARKLINE_CAP, &_cpuHistCount, (double)totalPct);
        }
    }
    if (now.valid) {
        _prevCpu = now;
    }
    if (outTotal) *outTotal = _lastCpuTotal;
    if (outUser) *outUser = _lastCpuUser;
    if (outSys) *outSys = _lastCpuSys;
}

- (PadMemoryMetrics)sampleMemory {
    uint64_t totalBytes = 0;
    size_t len = sizeof(totalBytes);
    if (sysctlbyname("hw.memsize", &totalBytes, &len, NULL, 0) != 0 || totalBytes == 0u) {
        PadMemoryMetrics empty;
        memset(&empty, 0, sizeof(empty));
        return empty;
    }

    vm_statistics64_data_t vm;
    memset(&vm, 0, sizeof(vm));
    mach_msg_type_number_t count = HOST_VM_INFO64_COUNT;
    vm_size_t pageSize = 0;
    mach_port_t host = mach_host_self();
    kern_return_t pageResult = host_page_size(host, &pageSize);
    kern_return_t kr = host_statistics64(host, HOST_VM_INFO64, (host_info64_t)&vm, &count);
    mach_port_deallocate(mach_task_self(), host);
    if (kr != KERN_SUCCESS || pageResult != KERN_SUCCESS || !pageSize) {
        PadMemoryMetrics empty;
        memset(&empty, 0, sizeof(empty));
        return empty;
    }

    int rawPressure = 0;
    CaihongReadSysctlInt("kern.memorystatus_vm_pressure_level", &rawPressure);

    uint64_t swapUsed = 0;
    struct xsw_usage xsw;
    memset(&xsw, 0, sizeof(xsw));
    size_t xswLen = sizeof(xsw);
    BOOL hasSwap = sysctlbyname("vm.swapusage", &xsw, &xswLen, NULL, 0) == 0 && xswLen == sizeof(xsw);
    if (hasSwap) {
        swapUsed = (uint64_t)xsw.xsu_used;
    }

    PadMemoryMetrics metrics = opd2404_compute_memory_metrics(
        totalBytes,
        (uint64_t)pageSize,
        (uint64_t)vm.internal_page_count,
        (uint64_t)vm.purgeable_count,
        (uint64_t)vm.active_count,
        (uint64_t)vm.wire_count,
        (uint64_t)vm.compressor_page_count,
        swapUsed,
        rawPressure);
    int availLevel = -1;
    if (CaihongReadSysctlInt("kern.memorystatus_level", &availLevel)) {
        metrics = opd2404_apply_memorystatus_level(metrics, availLevel);
        metrics.used_bytes = opd2404_memory_display_used_bytes(metrics);
    }
    metrics.has_swap_usage = hasSwap;
    return metrics;
}

/* 通过 getifaddrs 差分（并结合 NET_RT_IFLIST2 64 位字节计数防回绕）采集实时上下行网速与链路信息 */
- (void)sampleNetworkInto:(CaihongTelemetrySnapshot *)snap {
    if (!snap) return;
    uint64_t totalRx = 0, totalTx = 0;
    uint64_t totalRxPkts = 0, totalTxPkts = 0, totalErrs = 0;
    BOOL got64Bit = NO;

#ifdef NET_RT_IFLIST2
    int mib[6] = { CTL_NET, PF_ROUTE, 0, 0, NET_RT_IFLIST2, 0 };
    size_t bufLen = 0;
    if (sysctl(mib, 6, NULL, &bufLen, NULL, 0) == 0 && bufLen > 0 && bufLen <= 4u * 1024u * 1024u) {
        uint8_t *buf = (uint8_t *)malloc(bufLen);
        if (buf) {
            if (sysctl(mib, 6, buf, &bufLen, NULL, 0) == 0) {
                size_t offset = 0;
                uint16_t msglen = 0;
                uint8_t msgtype = 0;
                const uint8_t *payload = NULL;
                while (opd2404_rtmsg_next(buf, bufLen, &offset, &msglen, &msgtype, &payload)) {
                    if (msgtype != RTM_IFINFO2 || msglen < sizeof(struct if_msghdr2)) continue;
                    const struct if_msghdr2 *ifm = (const struct if_msghdr2 *)payload;
                    char ifname[32] = {0};
                    if (!opd2404_extract_rt_ifname(
                            payload, (size_t)msglen, sizeof(struct if_msghdr2),
                            offsetof(struct sockaddr_dl, sdl_family),
                            offsetof(struct sockaddr_dl, sdl_nlen),
                            offsetof(struct sockaddr_dl, sdl_data),
                            (uint8_t)AF_LINK, ifname, sizeof(ifname))) {
                        continue;
                    }
                    if (!opd2404_is_counted_net_interface(ifname)) continue;
                    totalRx += (uint64_t)ifm->ifm_data.ifi_ibytes;
                    totalTx += (uint64_t)ifm->ifm_data.ifi_obytes;
                    totalRxPkts += (uint64_t)ifm->ifm_data.ifi_ipackets;
                    totalTxPkts += (uint64_t)ifm->ifm_data.ifi_opackets;
                    totalErrs += (uint64_t)ifm->ifm_data.ifi_ierrors + (uint64_t)ifm->ifm_data.ifi_oerrors;
                    got64Bit = YES;
                }
            }
            free(buf);
        }
    }
#endif

    /* 始终使用 getifaddrs 解析主活动接口、IPv4 并在未取得 64 位计数时执行 if_data 差分回退 */
    struct ifaddrs *ifaddr = NULL;
    char chosenIf[32] = {0};
    char chosenIp[INET_ADDRSTRLEN] = {0};
    BOOL hasRunningLink = NO;

    if (getifaddrs(&ifaddr) == 0 && ifaddr != NULL) {
        uint64_t fallbackRx = 0, fallbackTx = 0;
        uint64_t fallbackRxPkts = 0, fallbackTxPkts = 0, fallbackErrs = 0;

        for (struct ifaddrs *ifa = ifaddr; ifa != NULL; ifa = ifa->ifa_next) {
            if (!ifa->ifa_name || !ifa->ifa_addr) continue;
            if (!opd2404_is_counted_net_interface(ifa->ifa_name)) continue;

            if (ifa->ifa_addr->sa_family == AF_LINK && ifa->ifa_data != NULL) {
                const struct if_data *d = (const struct if_data *)ifa->ifa_data;
                fallbackRx += (uint64_t)d->ifi_ibytes;
                fallbackTx += (uint64_t)d->ifi_obytes;
                fallbackRxPkts += (uint64_t)d->ifi_ipackets;
                fallbackTxPkts += (uint64_t)d->ifi_opackets;
                fallbackErrs += (uint64_t)d->ifi_ierrors + (uint64_t)d->ifi_oerrors;
                if ((ifa->ifa_flags & (IFF_UP | IFF_RUNNING)) == (IFF_UP | IFF_RUNNING)) {
                    hasRunningLink = YES;
                }
            } else if (ifa->ifa_addr->sa_family == AF_INET &&
                       (ifa->ifa_flags & IFF_UP) && !(ifa->ifa_flags & IFF_LOOPBACK)) {
                char ipBuf[INET_ADDRSTRLEN] = {0};
                const struct sockaddr_in *sin = (const struct sockaddr_in *)ifa->ifa_addr;
                if (inet_ntop(AF_INET, &sin->sin_addr, ipBuf, sizeof(ipBuf)) != NULL) {
                    if (strncmp(ipBuf, "169.254.", 8) != 0 && strncmp(ipBuf, "127.", 4) != 0) {
                        if (strcmp(ifa->ifa_name, "en0") == 0 || chosenIp[0] == '\0') {
                            strlcpy(chosenIf, ifa->ifa_name, sizeof(chosenIf));
                            strlcpy(chosenIp, ipBuf, sizeof(chosenIp));
                        }
                    }
                }
            }
        }
        freeifaddrs(ifaddr);

        if (!got64Bit) {
            totalRx = fallbackRx;
            totalTx = fallbackTx;
            totalRxPkts = fallbackRxPkts;
            totalTxPkts = fallbackTxPkts;
            totalErrs = fallbackErrs;
        }
    }

    double nowSec = CaihongMonotonicSeconds();
    if (!_hasNetPrev) {
        _hasNetPrev = YES;
        _prevRxBytes = totalRx;
        _prevTxBytes = totalTx;
        _baseRxBytes = totalRx;
        _baseTxBytes = totalTx;
        _prevNetTime = nowSec;
        snap->rxBytesPerSec = 0;
        snap->txBytesPerSec = 0;
    } else {
        double dt = nowSec - _prevNetTime;
        if (dt >= 0.15) {
            _lastRxRate = snap->rxBytesPerSec = opd2404_compute_net_rate(_prevRxBytes, totalRx, dt);
            _lastTxRate = snap->txBytesPerSec = opd2404_compute_net_rate(_prevTxBytes, totalTx, dt);
            _prevRxBytes = totalRx;
            _prevTxBytes = totalTx;
            _prevNetTime = nowSec;
            opd2404_sparkline_push(_rxHist, OPD2404_SPARKLINE_CAP, &_rxHistCount, (double)snap->rxBytesPerSec);
            opd2404_sparkline_push(_txHist, OPD2404_SPARKLINE_CAP, &_txHistCount, (double)snap->txBytesPerSec);
        } else {
            /* 短时间内的控件回读沿用最近一次有效采样。 */
            snap->rxBytesPerSec = _lastRxRate;
            snap->txBytesPerSec = _lastTxRate;
        }
    }

    snap->sessionRxBytes = (totalRx >= _baseRxBytes) ? (totalRx - _baseRxBytes) : 0;
    snap->sessionTxBytes = (totalTx >= _baseTxBytes) ? (totalTx - _baseTxBytes) : 0;
    snap->totalRxPackets = totalRxPkts;
    snap->totalTxPackets = totalTxPkts;
    snap->totalNetErrors = totalErrs;
    strlcpy(snap->primaryIfName, chosenIf, sizeof(snap->primaryIfName));
    strlcpy(snap->primaryIpv4, chosenIp, sizeof(snap->primaryIpv4));

    int wifiReadyInt = 0;
    snap->wifiReady = CaihongReadSysctlInt("machdep.opd2404_wifi_ready", &wifiReadyInt) && wifiReadyInt != 0;

    if (chosenIp[0] == '\0' && !hasRunningLink) {
        snap->netKind = CaihongNetLinkOffline;
    } else if (chosenIf[0] != '\0' && CaihongInterfaceIsUsbBacked(chosenIf)) {
        snap->netKind = CaihongNetLinkUsb;
    } else if (snap->wifiReady || strcmp(chosenIf, "en0") == 0) {
        snap->netKind = CaihongNetLinkWifi;
    } else if (chosenIp[0] != '\0') {
        snap->netKind = CaihongNetLinkEthernet;
    } else {
        snap->netKind = CaihongNetLinkOffline;
    }
}

/* 读取电池、CaihongCharger（含 Track 4 SUPERVOOC 电荷泵键）与 PowerTelemetryData 字典 */
- (void)samplePowerInto:(CaihongTelemetrySnapshot *)snap includePolicy:(BOOL)includePolicy {
    if (!snap) return;
    memset(&snap->battery, 0, sizeof(snap->battery));
    snap->battery.percent = -1;
    snap->battery.temp_deci_c = INT32_MIN;
    memset(&snap->charger, 0, sizeof(snap->charger));
    memset(&snap->chargerEx, 0, sizeof(snap->chargerEx));
    memset(&snap->chargePolicy, 0, sizeof(snap->chargePolicy));
    snap->chargePolicy.limit_pct = -1;
    snap->chargePolicy.peak_deci_w = -1;
    snap->chargePolicy.last_peak_deci_w = -1;
    snap->batteryHealthPct = -1;
    snap->batteryCycleCount = -1;

    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("CaihongBattery"));
    if (!svc) svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPMPowerSource"));
    if (svc != IO_OBJECT_NULL) {
        CFMutableDictionaryRef props = NULL;
        if (IORegistryEntryCreateCFProperties(svc, &props, kCFAllocatorDefault, 0) == KERN_SUCCESS && props) {
            NSDictionary *dict = CFBridgingRelease(props);
            NSNumber *valid = dict[@"PMICSampleValid"];
            if ([valid isKindOfClass:[NSNumber class]] && !valid.boolValue) dict = nil;

            /* 1. 基础电池读数 */
            NSNumber *cur = [dict[@"CurrentCapacity"] isKindOfClass:[NSNumber class]] ? dict[@"CurrentCapacity"] : nil;
            NSNumber *max = [dict[@"MaxCapacity"] isKindOfClass:[NSNumber class]] ? dict[@"MaxCapacity"] : nil;
            if (cur && max && max.intValue > 0) {
                snap->battery.percent = opd2404_clamp_percent(cur.intValue, max.intValue);
            }
            NSNumber *ext = [dict[@"ExternalConnected"] isKindOfClass:[NSNumber class]] ? dict[@"ExternalConnected"] : nil;
            NSNumber *chg = [dict[@"IsCharging"] isKindOfClass:[NSNumber class]] ? dict[@"IsCharging"] : nil;
            NSNumber *full = [dict[@"FullyCharged"] isKindOfClass:[NSNumber class]] ? dict[@"FullyCharged"] : nil;
            NSNumber *volt = [dict[@"Voltage"] isKindOfClass:[NSNumber class]] ? dict[@"Voltage"] : nil;
            NSNumber *amp = [dict[@"InstantAmperage"] isKindOfClass:[NSNumber class]]
                ? dict[@"InstantAmperage"]
                : ([dict[@"Amperage"] isKindOfClass:[NSNumber class]] ? dict[@"Amperage"] : nil);
            NSNumber *temp = [dict[@"Temperature"] isKindOfClass:[NSNumber class]] ? dict[@"Temperature"] : nil;
            snap->battery.external_power = ext.boolValue;
            snap->battery.is_charging = chg.boolValue;
            snap->battery.fully_charged = full.boolValue;
            if (volt) snap->battery.voltage_mv = volt.intValue;
            snap->hasBatteryCurrent = amp != nil;
            if (amp) snap->battery.current_ma = amp.intValue;
            if (temp) snap->battery.temp_deci_c = opd2404_normalize_battery_temp_deci_c(temp.intValue);

            /* 电池健康度与循环次数（优雅降级，不伪造 0） */
            NSNumber *healthPct = [dict[@"MaximumCapacityPercent"] isKindOfClass:[NSNumber class]]
                ? dict[@"MaximumCapacityPercent"] : nil;
            if (healthPct && healthPct.intValue > 0 && healthPct.intValue <= 100) {
                snap->batteryHealthPct = healthPct.intValue;
            } else {
                NSNumber *nom = [dict[@"NominalChargeCapacity"] isKindOfClass:[NSNumber class]]
                    ? dict[@"NominalChargeCapacity"] : nil;
                NSNumber *des = [dict[@"DesignCapacity"] isKindOfClass:[NSNumber class]]
                    ? dict[@"DesignCapacity"] : nil;
                if (nom && des && nom.intValue > 0 && des.intValue > 0) {
                    snap->batteryHealthPct = opd2404_clamp_percent(nom.intValue, des.intValue);
                }
            }
            NSNumber *cycles = [dict[@"CycleCount"] isKindOfClass:[NSNumber class]] ? dict[@"CycleCount"] : nil;
            if (cycles && cycles.intValue >= 0) {
                snap->batteryCycleCount = cycles.intValue;
            }

            /* 2. CaihongCharger 字典（含 Track 4 SUPERVOOC/VOOC 电荷泵扩展键） */
            NSDictionary *cc = [dict[@"CaihongCharger"] isKindOfClass:[NSDictionary class]]
                ? dict[@"CaihongCharger"] : nil;
            if (cc) {
                NSNumber *mode = [cc[@"Mode"] isKindOfClass:[NSNumber class]] ? cc[@"Mode"] : nil;
                NSNumber *fastEn = [cc[@"FastChargeEnabled"] isKindOfClass:[NSNumber class]]
                    ? cc[@"FastChargeEnabled"] : nil;
                NSNumber *thermSusp = [cc[@"ThermalSuspended"] isKindOfClass:[NSNumber class]]
                    ? cc[@"ThermalSuspended"] : nil;
                NSNumber *usbMv = [cc[@"UsbVoltageMV"] isKindOfClass:[NSNumber class]] ? cc[@"UsbVoltageMV"] : nil;
                NSNumber *usbMa = [cc[@"UsbCurrentMA"] isKindOfClass:[NSNumber class]] ? cc[@"UsbCurrentMA"] : nil;
                NSNumber *pumpMv = [cc[@"PumpVbusMV"] isKindOfClass:[NSNumber class]] ? cc[@"PumpVbusMV"] : nil;
                NSNumber *pumpMa = [cc[@"PumpIbusMA"] isKindOfClass:[NSNumber class]] ? cc[@"PumpIbusMA"] : nil;
                NSNumber *ratedW = [cc[@"AdapterRatedWatts"] isKindOfClass:[NSNumber class]]
                    ? cc[@"AdapterRatedWatts"] : nil;

                if (mode) snap->charger.protocol = opd2404_charger_protocol_from_mode(mode.intValue);
                snap->charger.fast_charge_enabled = fastEn ? fastEn.boolValue : NO;
                snap->charger.thermal_suspended = thermSusp ? thermSusp.boolValue : NO;
                if (usbMv) snap->charger.usb_voltage_mv = usbMv.intValue;
                if (usbMa) snap->charger.usb_current_ma = usbMa.intValue;
                if (pumpMv && pumpMv.intValue > 0) snap->chargerEx.pump_vbus_mv = pumpMv.intValue;
                if (pumpMa && pumpMa.intValue > 0) snap->chargerEx.pump_ibus_ma = pumpMa.intValue;
                if (ratedW && ratedW.intValue > 0) snap->chargerEx.adapter_rated_watts = ratedW.intValue;
                snap->charger.valid = (snap->charger.protocol != PAD_CHG_PROTO_NONE ||
                                       snap->charger.usb_voltage_mv > 0 ||
                                       snap->chargerEx.pump_vbus_mv > 0 ||
                                       snap->charger.thermal_suspended);
            }

            /* 3. AdapterDetails 兼容回退 */
            NSDictionary *ad = [dict[@"AdapterDetails"] isKindOfClass:[NSDictionary class]]
                ? dict[@"AdapterDetails"] : nil;
            if (ad) {
                NSNumber *watts = [ad[@"Watts"] isKindOfClass:[NSNumber class]] ? ad[@"Watts"] : nil;
                NSNumber *adMv = [ad[@"AdapterVoltage"] isKindOfClass:[NSNumber class]] ? ad[@"AdapterVoltage"] : nil;
                NSNumber *adMa = [ad[@"Current"] isKindOfClass:[NSNumber class]] ? ad[@"Current"] : nil;
                if (watts && watts.intValue > 0) snap->charger.adapter_watts = watts.intValue;
                if (snap->charger.usb_voltage_mv <= 0 && adMv && adMv.intValue > 0) {
                    snap->charger.usb_voltage_mv = adMv.intValue;
                }
                if (snap->charger.usb_current_ma <= 0 && adMa && adMa.intValue > 0) {
                    snap->charger.usb_current_ma = adMa.intValue;
                }
                if (snap->charger.adapter_watts > 0 || snap->charger.usb_voltage_mv > 0) {
                    snap->charger.valid = true;
                }
            }

            /* 4. PowerTelemetryData 字典（如新版驱动发布则直接采纳，缺失时安全降级） */
            NSDictionary *ptd = [dict[@"PowerTelemetryData"] isKindOfClass:[NSDictionary class]]
                ? dict[@"PowerTelemetryData"] : nil;
            if (ptd) {
                NSNumber *sysIn = [ptd[@"SystemPowerIn"] isKindOfClass:[NSNumber class]]
                    ? ptd[@"SystemPowerIn"] : nil;
                NSNumber *sysLoad = [ptd[@"SystemLoad"] isKindOfClass:[NSNumber class]]
                    ? ptd[@"SystemLoad"] : nil;
                NSNumber *batPow = [ptd[@"BatteryPower"] isKindOfClass:[NSNumber class]]
                    ? ptd[@"BatteryPower"] : nil;
                if (sysIn) snap->chargerEx.telemetry_system_in_mw = sysIn.intValue;
                if (sysLoad) snap->chargerEx.telemetry_system_load_mw = sysLoad.intValue;
                if (batPow) snap->chargerEx.telemetry_battery_mw = batPow.intValue;
                snap->chargerEx.has_telemetry_dict = (sysIn != nil || sysLoad != nil || batPow != nil);
            }
        }
        IOObjectRelease(svc);
    }

    if (includePolicy) {
        NSString *policyRaw = CaihongReadSysctlString(OPD2404_SYSCTL_CHARGE_POLICY_STATUS, 1024);
        if (policyRaw) {
            opd2404_parse_charge_policy_summary(policyRaw.UTF8String, &snap->chargePolicy);
        }
    }

    snap->power = opd2404_summarize_power_ex(&snap->battery, &snap->charger,
                                             &snap->chargerEx,
                                             snap->chargePolicy.valid ? &snap->chargePolicy : NULL);
    snap->battTempLevel = (snap->battery.temp_deci_c > -400 && snap->battery.temp_deci_c < 1200)
        ? opd2404_classify_temp_level(snap->battery.temp_deci_c, true)
        : PAD_TEMP_LEVEL_NORMAL;
}

- (void)sampleThermalInto:(CaihongTelemetrySnapshot *)snap {
    if (!snap) return;
    memset(&snap->thermal, 0, sizeof(snap->thermal));
    NSString *thermalRaw = CaihongReadSysctlString("hw.opd2404_thermal_status", 2048);
    if (thermalRaw) {
        opd2404_parse_thermal_summary(thermalRaw.UTF8String, &snap->thermal);
    }
    if (snap->thermal.has_cpu) {
        int smoothed = opd2404_smooth_temp_deci_c(
            _smoothCpuTempDeciC, _hasSmoothCpuTemp ? true : false, snap->thermal.cpu_deci_c);
        _smoothCpuTempDeciC = smoothed;
        _hasSmoothCpuTemp = YES;
        snap->thermal.cpu_deci_c = smoothed;
    }
    snap->cpuTempLevel = snap->thermal.has_cpu
        ? opd2404_classify_temp_level(snap->thermal.cpu_deci_c, false)
        : PAD_TEMP_LEVEL_NORMAL;
    snap->osThermalState = (NSInteger)[NSProcessInfo processInfo].thermalState;
}

- (void)copyHistoriesInto:(CaihongTelemetrySnapshot *)snap {
    memcpy(snap->cpuHistory, _cpuHist, sizeof(_cpuHist));
    snap->cpuHistoryCount = _cpuHistCount;
    memcpy(snap->rxHistory, _rxHist, sizeof(_rxHist));
    snap->rxHistoryCount = _rxHistCount;
    memcpy(snap->txHistory, _txHist, sizeof(_txHist));
    snap->txHistoryCount = _txHistCount;
}

- (void)sampleBarMetricsInto:(CaihongTelemetrySnapshot *)snap prefs:(CaihongBarDisplayPrefs)prefs {
    @synchronized (self) {
    if (!snap) return;
    memset(snap, 0, sizeof(*snap));
    snap->cpuTotalPct = -1;
    snap->cpuUserPct = -1;
    snap->cpuSysPct = -1;
    snap->battery.percent = -1;
    snap->battery.temp_deci_c = INT32_MIN;
    snap->batteryHealthPct = -1;
    snap->batteryCycleCount = -1;
    snap->brightnessPct = -1;
    snap->nightShiftKelvin = -1;

    if (prefs.showCpu) {
        [self sampleCpuUsageOnlyIntoTotal:&snap->cpuTotalPct
                                     user:&snap->cpuUserPct
                                      sys:&snap->cpuSysPct];
    }
    if (prefs.showMemory) {
        snap->memory = [self sampleMemory];
    }
    if (prefs.showNetwork) {
        [self sampleNetworkInto:snap];
    }
    if (prefs.showPower) {
        [self samplePowerInto:snap includePolicy:NO];
    }
    if (prefs.showTemp) {
        [self sampleThermalInto:snap];
    }
    [self copyHistoriesInto:snap];
    }
}

- (void)sampleFullPanelInto:(CaihongTelemetrySnapshot *)snap includeExpanded:(BOOL)expanded {
    @synchronized (self) {
    if (!snap) return;
    memset(snap, 0, sizeof(*snap));
    snap->cpuTotalPct = -1;
    snap->cpuUserPct = -1;
    snap->cpuSysPct = -1;
    snap->battery.percent = -1;
    snap->battery.temp_deci_c = INT32_MIN;
    snap->batteryHealthPct = -1;
    snap->batteryCycleCount = -1;
    snap->brightnessPct = -1;
    snap->nightShiftKelvin = -1;

    /* 核心四卡指标 */
    [self sampleCpuUsageOnlyIntoTotal:&snap->cpuTotalPct
                                 user:&snap->cpuUserPct
                                  sys:&snap->cpuSysPct];
    if (getloadavg(snap->loadAvg, 3) == 3) {
        snap->hasLoadAvg = true;
    }
    NSString *freqRaw = CaihongReadSysctlString("hw.opd2404_cpufreq_status", 2048);
    if (freqRaw) {
        opd2404_parse_cpufreq_summary(freqRaw.UTF8String, &snap->cpuFreq);
    }
    int lpmVal = 0;
    BOOL sysctlLpm = CaihongReadSysctlInt(OPD2404_SYSCTL_LPM, &lpmVal) && lpmVal != 0;
    snap->lowPowerMode = sysctlLpm || [NSProcessInfo processInfo].lowPowerModeEnabled;

    [self sampleThermalInto:snap];
    snap->memory = [self sampleMemory];
    [self sampleNetworkInto:snap];
    [self samplePowerInto:snap includePolicy:YES];

    /* 手写笔与常用控制项状态回读 */
    NSString *penRaw = CaihongReadSysctlString(OPD2404_SYSCTL_PEN_STATUS, 1024);
    if (!opd2404_parse_pencil_summary(penRaw.UTF8String, &snap->pencil)) {
        penRaw = CaihongReadSysctlString("hw.opd2404_pencil_status", 1024);
        opd2404_parse_pencil_summary(penRaw.UTF8String, &snap->pencil);
    }

    int val = 0;
    if (CaihongReadSysctlInt("hw.opd2404_torch", &val)) {
        snap->hasTorch = true;
        snap->torchPct = opd2404_torch_clamp_percent(val);
    }
    if (CaihongReadSysctlInt(OPD2404_SYSCTL_NIGHT_SHIFT_K, &val)) {
        snap->hasNightShift = true;
        snap->nightShiftKelvin = opd2404_night_shift_clamp_kelvin(val);
    }
    if (CaihongReadSysctlInt(OPD2404_SYSCTL_CHARGE_LIMIT_PCT, &val)) {
        snap->hasChargeLimit = true;
        snap->chargeLimitPct = opd2404_charge_limit_clamp_pct(val);
    }
    if (CaihongReadSysctlInt(OPD2404_SYSCTL_PANEL_AUTO_MIN, &val)) {
        snap->hasPanelAutoMinHz = true;
        snap->panelAutoMinHz = val;
    }
    if (CaihongReadSysctlInt(OPD2404_SYSCTL_POGO_MAC_KEYS, &val)) {
        snap->hasPogoMacKeys = true;
        snap->pogoMacKeys = val;
    }
    if (CaihongReadSysctlInt(OPD2404_SYSCTL_PANEL_HZ, &val) && val > 0) {
        snap->panelHz = val;
    }

    NSString *crashRaw = CaihongReadSysctlString(OPD2404_SYSCTL_CRASHLOG_STATUS, 512);
    if (crashRaw.length > 0) {
        snap->hasCrashlog = true;
        const char *cs = crashRaw.UTF8String;
        if (strstr(cs, "state=valid") != NULL || strstr(cs, "state=corrupt_") != NULL) {
            snap->crashlogHasPanic = true;
            const char *sumStart = strstr(cs, "summary=\"");
            if (sumStart) {
                sumStart += 9;
                const char *sumEnd = strchr(sumStart, '"');
                size_t copyLen = sumEnd ? (size_t)(sumEnd - sumStart) : strlen(sumStart);
                if (copyLen >= sizeof(snap->crashlogSummary)) {
                    copyLen = sizeof(snap->crashlogSummary) - 1;
                }
                if (copyLen > 0) {
                    memcpy(snap->crashlogSummary, sumStart, copyLen);
                    snap->crashlogSummary[copyLen] = '\0';
                }
            }
            if (snap->crashlogSummary[0] == '\0') {
                const char *reasonPtr = strstr(cs, "reboot_reason=");
                const char *statePtr = strstr(cs, "state=corrupt_");
                if (statePtr) {
                    strlcpy(snap->crashlogSummary,
                            strstr(cs, "corrupt_crc") ? "记录校验异常" : "记录长度异常",
                            sizeof(snap->crashlogSummary));
                } else if (reasonPtr) {
                    char reasonBuf[32] = {0};
                    size_t ri = 0;
                    for (const char *p = reasonPtr + 14; *p && *p != ' ' && *p != '\n' && ri + 1 < sizeof(reasonBuf); ++p) {
                        reasonBuf[ri++] = *p;
                    }
                    snprintf(snap->crashlogSummary, sizeof(snap->crashlogSummary), "重启原因 %s", reasonBuf);
                }
            }
        }
    }

    snap->panelAutoMode = -1;
    NSString *pacing = CaihongReadSysctlString("hw.opd2404_display_pacing", 2048);
    const char *mode = pacing ? strstr(pacing.UTF8String, "(auto=") : NULL;
    if (mode && mode[6] >= '0' && mode[6] <= '2' && mode[7] == ',') {
        snap->panelAutoMode = mode[6] - '0';
    }

    if (expanded) {
        /* 展开「全部硬件参数」抽屉时再采集较重或变化缓慢的硬件信息；仅在主线程读取 AppKit 屏幕对象 */
        if ([NSThread isMainThread]) {
            NSScreen *mainScreen = [NSScreen mainScreen];
            if (mainScreen.backingScaleFactor > 0.0) {
                CGFloat scale = mainScreen.backingScaleFactor;
                snap->screenWidthPx = (int)(mainScreen.frame.size.width * scale + 0.5);
                snap->screenHeightPx = (int)(mainScreen.frame.size.height * scale + 0.5);
            }
        }
        if (CaihongReadSysctlInt(OPD2404_SYSCTL_BRIGHTNESS, &val)) {
            snap->brightnessPct = opd2404_brightness_raw_to_percent(val, 2047);
        }
        if (CaihongReadSysctlInt(OPD2404_SYSCTL_GPU_MAX_LEVEL, &val)) {
            snap->hasGpuMaxLevel = true;
            snap->gpuMaxLevel = val;
        }

        struct statfs st;
        memset(&st, 0, sizeof(st));
        if (statfs("/System/Volumes/Data", &st) == 0 || statfs("/", &st) == 0) {
            uint64_t bsize = (uint64_t)st.f_bsize;
            snap->diskTotalBytes = (uint64_t)st.f_blocks * bsize;
            uint64_t avail = (uint64_t)st.f_bavail * bsize;
            snap->diskUsedBytes = (snap->diskTotalBytes > avail) ? (snap->diskTotalBytes - avail) : 0;
        }

        struct timeval boottime;
        memset(&boottime, 0, sizeof(boottime));
        size_t btLen = sizeof(boottime);
        if (sysctlbyname("kern.boottime", &boottime, &btLen, NULL, 0) == 0 && boottime.tv_sec > 0) {
            time_t nowT = time(NULL);
            if (nowT > boottime.tv_sec) {
                snap->uptimeSec = (uint64_t)(nowT - boottime.tv_sec);
            }
        }

        NSString *osrel = CaihongReadSysctlString("kern.osrelease", 64);
        if (osrel) strlcpy(snap->kernelRelease, osrel.UTF8String, sizeof(snap->kernelRelease));

        NSString *model = CaihongReadSysctlString("hw.model", 64);
        if (model) strlcpy(snap->hwModel, model.UTF8String, sizeof(snap->hwModel));

        NSString *btRaw = CaihongReadSysctlString("hw.opd2404_bluetooth_status", 1024);
        if (btRaw.length && ![btRaw hasPrefix:@"pending"]) {
            long stage = 0, error = 0;
            BOOL active = opd2404_find_int_field(btRaw.UTF8String, "stage", &stage) && stage == 6 &&
                          opd2404_find_int_field(btRaw.UTF8String, "error", &error) && !error;
            strlcpy(snap->btSummary, active ? "WCN7850 · Active" : "WCN7850", sizeof(snap->btSummary));
        }

        NSString *wifiRaw = CaihongReadSysctlString("hw.opd2404_wifi_status", 4096);
        if (snap->wifiReady && opd2404_parse_wifi_link(wifiRaw.UTF8String, &snap->wifiLink)) {
            snprintf(snap->wifiSummary, sizeof(snap->wifiSummary), "%d MHz · Ch %d",
                     snap->wifiLink.frequency_mhz, snap->wifiLink.channel);
        } else if (snap->wifiReady) {
            strlcpy(snap->wifiSummary, "WCN7850 · Ready", sizeof(snap->wifiSummary));
        }
    }

    [self copyHistoriesInto:snap];
    }
}

@end

#endif /* OPD2404_CAIHONG_METRICS_H */
