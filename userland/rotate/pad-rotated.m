/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）四向自动旋屏与触控坐标同步守护进程（pad-rotated）。
 * - 读取内核传感器状态（hw.opd2404_sensors_status）中的 ICM4x607 加速度计数据，先经
 *   一阶 IIR 低通滤波与 [0.70g, 1.35g] 模长门限过滤，再由 opd2404_accel_raw_to_panel
 *   逆时针转 90° 对齐 macOS 横屏面板轴，结合 240 ms 滞回防抖与物理有线磁吸键盘保护套
 *   状态（PadPogoKeyboard）决策屏幕方向（0° / 90° / 180° / 270°）。
 * - 支持 SkyLight（SLSSetDisplayRotation）与 MonitorPanel（MPDisplay -setOrientation:）
 *   双通道执行旋转，旋转前后自动快照并重绑匹配的 HiDPI 高刷显示模式，并守护所有
 *   USB-C 外接显示器不被连带误旋。
 * - 响应 PadCompanion 写入的 org.opd2404.rotated / Locked 与 LockedDegrees 偏好键，
 *   旋转生效后通过分布式通知 org.opd2404.rotated.didChange 通知 PadCompanion 与虚拟键盘。
 */
#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#include <CoreGraphics/CoreGraphics.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOMessage.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <math.h>
#include <notify.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <os/log.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>
#include <time.h>
#include <unistd.h>

#include "AutoRotatePolicy.h"
#include "../../package/PadTouchRotation.h"

#define PAD_COVER_CLASS           "PadPogoKeyboard"
#define PAD_COVER_ATTACH_KEY      "opd2404-keyboard-attached"
#define PAD_COVER_ATTACH_FALLBACK "pad-cover-attached"
#define PAD_TOUCH_CLASS           "PadTouchDigitizer"

/* 一加平板 Pro 内屏原生像素分辨率（3000 × 2120） */
#define OPD2404_NATIVE_LONG_PX    3000.0
#define OPD2404_NATIVE_SHORT_PX   2120.0

typedef CGError (*PadSLSSetDisplayRotationFn)(CGDirectDisplayID display, uint32_t rotation);

typedef struct {
    bool ready;
    char reason[200];
    Class mgrClass;
    Class displayClass;
    SEL sharedMgr;
    SEL displayWithID;
    SEL canChange;
    SEL getOrient;
    SEL setOrient;
    SEL notifyReconfig;
} MonitorPanelBackend;

typedef struct {
    bool ready;
    char reason[128];
    PadSLSSetDisplayRotationFn setRotation;
} SkyLightBackend;

typedef struct {
    bool valid;
    bool is_hidpi;
    double eff_scale;
    double refresh_hz;
} PadDisplayModeSnapshot;

typedef struct {
    unsigned count;
    CGDirectDisplayID ids[16];
    int rotations[16];
} PadExternalDisplaysSnapshot;

typedef enum {
    PAD_ROT_API_AUTO = 0,
    PAD_ROT_API_SLS  = 1,
    PAD_ROT_API_MP   = 2,
} PadRotateApiMode;

static os_log_t gLog;
static MonitorPanelBackend gMp;
static SkyLightBackend gSls;
static PadRotateApiMode gApiMode = PAD_ROT_API_AUTO;
static PadRotateConfig gCfg;
static PadRotateState gState;
static bool gAllowUnrotatedTouch = false;
static bool gTouchSyncReady = false;
static int gLastSyncedTouchDeg = -1;
static bool gRotationInFlight = false;
static volatile uint32_t gReconfigSeq = 0;
static PadAccelFreshness gAccelFresh;
static PadAccelFilter gAccelFilter;
static dispatch_source_t gPollTimer;
static void refresh_rotation(void);

static void display_reconfig_cb(CGDirectDisplayID display, CGDisplayChangeSummaryFlags flags, void *userInfo) {
    (void)display;
    (void)userInfo;
    if (!(flags & kCGDisplayBeginConfigurationFlag)) {
        __atomic_add_fetch(&gReconfigSeq, 1u, __ATOMIC_RELEASE);
        dispatch_async(dispatch_get_main_queue(), ^{ refresh_rotation(); });
    }
}

static IONotificationPortRef gIoPort = NULL;
static io_iterator_t gCoverMatchIter = IO_OBJECT_NULL;
static io_iterator_t gCoverTermIter = IO_OBJECT_NULL;
static io_service_t gCoverSvc = IO_OBJECT_NULL;
static io_object_t gCoverInterest = IO_OBJECT_NULL;
static io_service_t gTouchSvc = IO_OBJECT_NULL;

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static bool method_encoding_matches(Method m, const char *expected) {
    if (!m || !expected) return false;
    const char *raw = method_getTypeEncoding(m);
    if (!raw) return false;
    char stripped[64];
    size_t k = 0;
    for (const char *p = raw; *p && k + 1 < sizeof(stripped); ++p) {
        if (*p < '0' || *p > '9') stripped[k++] = *p;
    }
    stripped[k] = '\0';
    return strcmp(stripped, expected) == 0;
}

static void init_skylight_backend(void) {
    memset(&gSls, 0, sizeof(gSls));
    void *h = dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_LAZY | RTLD_LOCAL);
    if (!h) {
        snprintf(gSls.reason, sizeof(gSls.reason), "无法加载 SkyLight 框架");
        return;
    }
    gSls.setRotation = (PadSLSSetDisplayRotationFn)dlsym(h, "SLSSetDisplayRotation");
    if (!gSls.setRotation) {
        snprintf(gSls.reason, sizeof(gSls.reason), "未找到 SLSSetDisplayRotation 符号");
        return;
    }
    gSls.ready = true;
    snprintf(gSls.reason, sizeof(gSls.reason), "已就绪");
}

static void init_monitor_panel_backend(void) {
    memset(&gMp, 0, sizeof(gMp));
    if (!dlopen("/System/Library/PrivateFrameworks/MonitorPanel.framework/MonitorPanel", RTLD_LAZY | RTLD_LOCAL)) {
        snprintf(gMp.reason, sizeof(gMp.reason), "无法加载 MonitorPanel 框架");
        return;
    }
    gMp.mgrClass = objc_getClass("MPDisplayMgr");
    gMp.displayClass = objc_getClass("MPDisplay");
    gMp.sharedMgr = sel_registerName("sharedMgr");
    gMp.displayWithID = sel_registerName("displayWithID:");
    gMp.canChange = sel_registerName("canChangeOrientation");
    gMp.getOrient = sel_registerName("orientation");
    gMp.setOrient = sel_registerName("setOrientation:");
    gMp.notifyReconfig = sel_registerName("notifyReconfigure");

    const char *missing = NULL;
    if (!gMp.mgrClass) missing = "MPDisplayMgr 类";
    else if (!gMp.displayClass) missing = "MPDisplay 类";
    else if (!method_encoding_matches(class_getClassMethod(gMp.mgrClass, gMp.sharedMgr), "@@:")) missing = "sharedMgr";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.mgrClass, gMp.displayWithID), "@@:i")) missing = "displayWithID:";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.displayClass, gMp.canChange), "B@:")) missing = "canChangeOrientation";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.displayClass, gMp.getOrient), "i@:")) missing = "orientation";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.displayClass, gMp.setOrient), "v@:i")) missing = "setOrientation:";

    if (missing) {
        snprintf(gMp.reason, sizeof(gMp.reason), "MonitorPanel 缺少或签名不匹配：%s", missing);
        return;
    }
    if (!method_encoding_matches(class_getInstanceMethod(gMp.mgrClass, gMp.notifyReconfig), "v@:")) {
        gMp.notifyReconfig = NULL;
    }
    gMp.ready = true;
    snprintf(gMp.reason, sizeof(gMp.reason), "已就绪");
}

static void refresh_monitor_panel_cache(void) {
    if (!gMp.ready || !gMp.notifyReconfig) return;
    id mgr = ((id (*)(Class, SEL))objc_msgSend)(gMp.mgrClass, gMp.sharedMgr);
    if (!mgr) return;
    /* macOS 27 arm64e 下私有方法 -[MPDisplayMgr _refreshDisplays] 会触发 EXC_ARM_PAC_FAIL，仅使用安全的 notifyReconfigure。 */
    ((void (*)(id, SEL))objc_msgSend)(mgr, gMp.notifyReconfig);
}

static CGDirectDisplayID builtin_panel_display(void) {
    CGDirectDisplayID ids[16];
    uint32_t count = 0;
    if (CGGetOnlineDisplayList(16, ids, &count) != kCGErrorSuccess) return kCGNullDirectDisplay;
    for (uint32_t i = 0; i < count; ++i) {
        if (CGDisplayIsBuiltin(ids[i])) return ids[i];
    }
    return kCGNullDirectDisplay;
}

static int read_display_degrees(CGDirectDisplayID d) {
    if (!d) return -1;
    /* 优先读取 MonitorPanel 实时方向角：macOS 27 下 CGDisplayRotation(d) 在无硬件旋转属性时恒返回 0° */
    if (gMp.ready) {
        id mgr = ((id (*)(Class, SEL))objc_msgSend)(gMp.mgrClass, gMp.sharedMgr);
        id disp = mgr ? ((id (*)(id, SEL, int))objc_msgSend)(mgr, gMp.displayWithID, (int)d) : nil;
        if (disp) {
            int orient = ((int (*)(id, SEL))objc_msgSend)(disp, gMp.getOrient);
            if (opd2404_rot_valid_deg(orient)) return orient;
        }
    }
    int deg = (((int)(CGDisplayRotation(d) + 0.5)) % 360 + 360) % 360;
    return opd2404_rot_valid_deg(deg) ? deg : -1;
}

static bool session_is_on_console(void) {
    CFDictionaryRef dict = CGSessionCopyCurrentDictionary();
    if (!dict) {
        /* LoginWindow 阶段可能无会话字典，按当前控制台处理 */
        return true;
    }
    CFBooleanRef onConsole = (CFBooleanRef)CFDictionaryGetValue(dict, kCGSessionOnConsoleKey);
    bool active = (onConsole != NULL && CFGetTypeID(onConsole) == CFBooleanGetTypeID() &&
                   CFBooleanGetValue(onConsole));
    CFRelease(dict);
    return active;
}

/* 旋转前快照内屏等效逻辑缩放因子、HiDPI 状态与当前刷新率（144/120/60 Hz） */
static void snapshot_display_mode(CGDirectDisplayID d, PadDisplayModeSnapshot *out) {
    if (!out) return;
    memset(out, 0, sizeof(*out));
    if (!d) return;
    CGDisplayModeRef cur = CGDisplayCopyDisplayMode(d);
    if (!cur) return;
    size_t w = CGDisplayModeGetWidth(cur);
    size_t h = CGDisplayModeGetHeight(cur);
    size_t pw = CGDisplayModeGetPixelWidth(cur);
    size_t ph = CGDisplayModeGetPixelHeight(cur);
    double hz = CGDisplayModeGetRefreshRate(cur);
    CGDisplayModeRelease(cur);
    size_t shortPt = (w < h) ? w : h;
    if (shortPt > 0) {
        out->eff_scale = OPD2404_NATIVE_SHORT_PX / (double)shortPt;
        out->is_hidpi = ((w > 0 && pw == w * 2) || (h > 0 && ph == h * 2));
        out->refresh_hz = (hz > 0.0 && isfinite(hz)) ? hz : 0.0;
        out->valid = (out->eff_scale > 0.5 && out->eff_scale <= 6.0);
    }
}

/* 旋转后检测并重绑与旋转前等效缩放和刷新率最匹配的 HiDPI 高刷显示模式（避免无意义二次提交打断 WindowServer）。 */
static void restore_display_hidpi_mode(CGDirectDisplayID d, const PadDisplayModeSnapshot *snap,
                                       int actualDeg) {
    if (!d || !snap || !snap->valid || snap->eff_scale <= 0.5) return;
    CGDisplayModeRef cur = CGDisplayCopyDisplayMode(d);
    if (!cur) return;
    size_t cw = CGDisplayModeGetWidth(cur);
    size_t ch = CGDisplayModeGetHeight(cur);
    size_t cpw = CGDisplayModeGetPixelWidth(cur);
    double curHz = CGDisplayModeGetRefreshRate(cur);
    CGDisplayModeRelease(cur);

    bool landscape = (actualDeg == 0 || actualDeg == 180);
    double desiredHz = (snap->refresh_hz > 0.0 && isfinite(snap->refresh_hz))
        ? snap->refresh_hz
        : ((curHz > 0.0 && isfinite(curHz)) ? curHz : 0.0);

    size_t shortTarget = (size_t)llround(OPD2404_NATIVE_SHORT_PX / snap->eff_scale);
    size_t longTarget  = (size_t)llround(OPD2404_NATIVE_LONG_PX / snap->eff_scale);
    size_t tw = landscape ? longTarget : shortTarget;
    size_t th = landscape ? shortTarget : longTarget;

    bool curIsHiDpi = (cw > 0 && cpw == cw * 2);
    double curDiff = fabs((double)cw - (double)tw) + fabs((double)ch - (double)th);
    bool hzMatches = (desiredHz <= 0.0) || (curHz > 0.0 && isfinite(curHz) && fabs(curHz - desiredHz) <= 0.5);
    if ((!snap->is_hidpi || curIsHiDpi) && curDiff <= 4.0 && hzMatches) {
        return;
    }

    NSDictionary *opts = @{(__bridge NSString *)kCGDisplayShowDuplicateLowResolutionModes: @YES};
    CFArrayRef modes = CGDisplayCopyAllDisplayModes(d, (__bridge CFDictionaryRef)opts);
    if (!modes) return;

    CGDisplayModeRef best = NULL;
    double bestDiff = 1e9;
    double bestHzDiff = 1e9;
    double bestHz = -1.0;

    for (CFIndex i = 0; i < CFArrayGetCount(modes); ++i) {
        CGDisplayModeRef m = (CGDisplayModeRef)CFArrayGetValueAtIndex(modes, i);
        size_t w = CGDisplayModeGetWidth(m);
        size_t h = CGDisplayModeGetHeight(m);
        size_t pw = CGDisplayModeGetPixelWidth(m);
        if (snap->is_hidpi && pw != w * 2) continue;
        if ((landscape && w <= h) || (!landscape && h <= w)) continue;
        double diff = fabs((double)w - (double)tw) + fabs((double)h - (double)th);
        double hz = CGDisplayModeGetRefreshRate(m);
        double hzDiff = (desiredHz > 0.0 && hz > 0.0 && isfinite(hz)) ? fabs(hz - desiredHz) : 0.0;
        bool better = false;
        if (!best || diff < bestDiff - 0.01) {
            better = true;
        } else if (fabs(diff - bestDiff) <= 0.01) {
            if (desiredHz > 0.0) {
                if (hzDiff < bestHzDiff - 0.01 ||
                    (fabs(hzDiff - bestHzDiff) <= 0.01 && hz > bestHz)) {
                    better = true;
                }
            } else if (hz > bestHz) {
                better = true;
            }
        }
        if (better) {
            bestDiff = diff;
            bestHzDiff = hzDiff;
            bestHz = hz;
            best = m;
        }
    }

    if (best && bestDiff <= 8.0) {
        CGDisplayConfigRef cfg = NULL;
        if (CGBeginDisplayConfiguration(&cfg) == kCGErrorSuccess && cfg) {
            CGConfigureDisplayWithDisplayMode(cfg, d, best, NULL);
            CGError err = CGCompleteDisplayConfiguration(cfg, kCGConfigureForSession);
            if (err == kCGErrorSuccess) {
                os_log(gLog, "旋屏后已重绑 HiDPI 模式：%zux%zu pt @ %.1f Hz",
                       CGDisplayModeGetWidth(best), CGDisplayModeGetHeight(best),
                       CGDisplayModeGetRefreshRate(best));
            } else {
                os_log_error(gLog, "旋屏后重绑 HiDPI 模式失败：err=%d", (int)err);
            }
        }
    }
    CFRelease(modes);
}

static bool apply_rotation_via_sls(CGDirectDisplayID d, int deg, char *errBuf, size_t errCap) {
    if (!gSls.ready || !gSls.setRotation) {
        snprintf(errBuf, errCap, "%s", gSls.reason[0] ? gSls.reason : "SkyLight 不可用");
        return false;
    }
    CGError err = gSls.setRotation(d, (uint32_t)deg);
    if (err != kCGErrorSuccess) {
        snprintf(errBuf, errCap, "SLSSetDisplayRotation 返回错误 %d", (int)err);
        return false;
    }
    snprintf(errBuf, errCap, "已通过 SkyLight 提交旋转");
    return true;
}

static bool apply_rotation_via_mp(CGDirectDisplayID d, int deg, char *errBuf, size_t errCap) {
    if (!gMp.ready) {
        snprintf(errBuf, errCap, "%s", gMp.reason);
        return false;
    }
    id mgr = ((id (*)(Class, SEL))objc_msgSend)(gMp.mgrClass, gMp.sharedMgr);
    id disp = mgr ? ((id (*)(id, SEL, int))objc_msgSend)(mgr, gMp.displayWithID, (int)d) : nil;
    if (!disp) {
        snprintf(errBuf, errCap, "未在 MonitorPanel 中找到显示器对象 0x%x", d);
        return false;
    }
    BOOL can = ((BOOL (*)(id, SEL))objc_msgSend)(disp, gMp.canChange);
    if (!can) {
        snprintf(errBuf, errCap, "当前显示器不支持旋转（canChangeOrientation=NO）");
        return false;
    }
    ((void (*)(id, SEL, int))objc_msgSend)(disp, gMp.setOrient, deg);
    snprintf(errBuf, errCap, "已通过 MonitorPanel 提交旋转");
    return true;
}

static bool apply_display_rotation_raw(CGDirectDisplayID d, int deg, char *errBuf, size_t errCap) {
    if (!d || !opd2404_rot_valid_deg(deg)) {
        snprintf(errBuf, errCap, "无效的显示器或目标角度 %d", deg);
        return false;
    }
    if (gApiMode == PAD_ROT_API_SLS) {
        return apply_rotation_via_sls(d, deg, errBuf, errCap);
    }
    if (gApiMode == PAD_ROT_API_MP) {
        return apply_rotation_via_mp(d, deg, errBuf, errCap);
    }
    /* 双通道自动回退：优先 MonitorPanel（与 macOS 系统设置一致），失败或不可用时回退 SkyLight */
    char mpErr[200] = {0};
    if (gMp.ready && apply_rotation_via_mp(d, deg, mpErr, sizeof(mpErr))) {
        snprintf(errBuf, errCap, "%s", mpErr);
        return true;
    }
    char slsErr[128] = {0};
    if (gSls.ready && apply_rotation_via_sls(d, deg, slsErr, sizeof(slsErr))) {
        snprintf(errBuf, errCap, "%s", slsErr);
        return true;
    }
    snprintf(errBuf, errCap, "双通道旋转均失败（MP: %s; SLS: %s）",
             mpErr[0] ? mpErr : gMp.reason, slsErr[0] ? slsErr : gSls.reason);
    return false;
}

/* 快照所有非内屏（USB-C 外接显示器）的当前旋转角度 */
static void snapshot_external_displays(PadExternalDisplaysSnapshot *snap) {
    if (!snap) return;
    memset(snap, 0, sizeof(*snap));
    CGDirectDisplayID ids[16];
    uint32_t count = 0;
    if (CGGetOnlineDisplayList(16, ids, &count) != kCGErrorSuccess) return;
    for (uint32_t i = 0; i < count && snap->count < 16; ++i) {
        if (CGDisplayIsBuiltin(ids[i])) continue;
        int rot = read_display_degrees(ids[i]);
        if (rot >= 0) {
            snap->ids[snap->count] = ids[i];
            snap->rotations[snap->count] = rot;
            snap->count++;
        }
    }
}

/* 旋屏后核查所有非内屏外接显示器，防止被连带误旋 */
static void guard_external_displays(const PadExternalDisplaysSnapshot *snap) {
    if (!snap || snap->count == 0) return;
    for (unsigned i = 0; i < snap->count; ++i) {
        int cur = read_display_degrees(snap->ids[i]);
        if (cur >= 0 && cur != snap->rotations[i]) {
            char fixErr[160] = {0};
            os_log(gLog, "检测到外接显示器 0x%x 被连带旋转（%d° -> %d°），正在恢复原方向",
                   snap->ids[i], snap->rotations[i], cur);
            (void)apply_display_rotation_raw(snap->ids[i], snap->rotations[i], fixErr, sizeof(fixErr));
        }
    }
}

static bool apply_display_rotation(CGDirectDisplayID d, int deg, char *errBuf, size_t errCap) {
    if (gRotationInFlight) {
        snprintf(errBuf, errCap, "已有旋转事务正在进行");
        return false;
    }
    gRotationInFlight = true;
    const uint32_t seqBefore = __atomic_load_n(&gReconfigSeq, __ATOMIC_ACQUIRE);
    PadDisplayModeSnapshot modeSnap;
    PadExternalDisplaysSnapshot extSnap;
    snapshot_display_mode(d, &modeSnap);
    snapshot_external_displays(&extSnap);

    if (!apply_display_rotation_raw(d, deg, errBuf, errCap)) {
        gRotationInFlight = false;
        return false;
    }

    /* 通过泵 RunLoop 并刷新 MonitorPanel 缓存等待 WindowServer 异步完成方向切换 */
    int actual = -1;
    for (int i = 0; i < 24; ++i) {
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.05, true);
        refresh_monitor_panel_cache();
        actual = read_display_degrees(d);
        const uint32_t seqNow = __atomic_load_n(&gReconfigSeq, __ATOMIC_ACQUIRE);
        if (actual == deg && seqNow != seqBefore) {
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.05, true);
            refresh_monitor_panel_cache();
            actual = read_display_degrees(d);
            break;
        }
        if (actual == deg && i >= 6) {
            break;
        }
    }
    for (int retry = 0; actual != deg && retry < 3; ++retry) {
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.05, true);
        refresh_monitor_panel_cache();
        actual = read_display_degrees(d);
    }
    if (actual == deg) {
        restore_display_hidpi_mode(d, &modeSnap, actual);
    }
    guard_external_displays(&extSnap);
    gRotationInFlight = false;
    return true;
}

static void post_rotation_did_change(int degrees) {
    if (!opd2404_rot_valid_deg(degrees)) return;
    [[NSDistributedNotificationCenter defaultCenter]
        postNotificationName:@OPD2404_ROTATE_DID_CHANGE
                      object:nil
                    userInfo:@{ @"degrees": @(degrees) }
          deliverImmediately:YES];
}

static void refresh_touch_service(void) {
    if (gTouchSvc != IO_OBJECT_NULL) {
        IOObjectRelease(gTouchSvc);
        gTouchSvc = IO_OBJECT_NULL;
    }
    gTouchSyncReady = false;
    gLastSyncedTouchDeg = -1;

    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(PAD_TOUCH_CLASS));
    if (svc == IO_OBJECT_NULL) return;
    CFTypeRef prop = IORegistryEntryCreateCFProperty(svc, CFSTR(OPD2404_TOUCH_ROTATION_PROPERTY),
                                                     kCFAllocatorDefault, 0);
    if (prop) {
        gTouchSyncReady = (CFGetTypeID(prop) == CFNumberGetTypeID());
        CFRelease(prop);
    }
    gTouchSvc = svc;
}

static bool push_touch_rotation_once(int deg) {
    if (gTouchSvc == IO_OBJECT_NULL || !gTouchSyncReady) return false;

    CFNumberRef num = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &deg);
    if (!num) return false;
    kern_return_t kr = IORegistryEntrySetCFProperty(gTouchSvc, CFSTR(OPD2404_TOUCH_ROTATION_PROPERTY), num);
    CFRelease(num);
    if (kr == KERN_SUCCESS) {
        gLastSyncedTouchDeg = deg;
        return true;
    }
    return false;
}

/* 只同步 CGDisplayRotation 的回读值。首次启动、服务迟到或写入失败后都需重新同步。 */
static bool sync_shown_rotation(int shown) {
    if (!opd2404_rot_valid_deg(shown)) return false;
    opd2404_rotate_note_shown(&gState, shown);
    if (!gTouchSyncReady) refresh_touch_service();
    if (!gTouchSyncReady) return shown == 0;
    if (gLastSyncedTouchDeg == shown || push_touch_rotation_once(shown)) return true;
    /* 驱动可能已重启，重新匹配后重试一次。 */
    refresh_touch_service();
    return push_touch_rotation_once(shown);
}

static bool read_sensors_status_text(char *buf, size_t cap) {
    if (!buf || cap < 2) return false;
    size_t len = cap - 1;
    if (sysctlbyname("hw.opd2404_sensors_status", buf, &len, NULL, 0) != 0) {
        buf[0] = '\0';
        return false;
    }
    if (len >= cap) len = cap - 1;
    buf[len] = '\0';
    return true;
}

static void load_boot_arg_map(void) {
    char args[2048];
    size_t len = sizeof(args) - 1;
    if (sysctlbyname("kern.bootargs", args, &len, NULL, 0) != 0) return;
    if (len >= sizeof(args)) len = sizeof(args) - 1;
    args[len] = '\0';

    const char *key = "opd2404-rotate-map=";
    size_t klen = strlen(key);
    const char *p = strstr(args, key);
    if (!p) return;
    if (p != args && p[-1] != ' ') return;
    p += klen;
    char spec[64];
    size_t i = 0;
    while (p[i] && p[i] != ' ' && i + 1 < sizeof(spec)) {
        spec[i] = p[i];
        ++i;
    }
    spec[i] = '\0';
    uint16_t mapped[4];
    if (opd2404_rotate_parse_map(spec, mapped)) {
        memcpy(gCfg.edge_degrees, mapped, sizeof(mapped));
    }
}

static bool read_lock_pref(bool initialize) {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_APP_ID));
    Boolean valid = false;
    Boolean locked = CFPreferencesGetAppBooleanValue(CFSTR(OPD2404_ROTATE_LOCK_KEY),
                                                     CFSTR(OPD2404_ROTATE_APP_ID), &valid);
    if (valid) return locked;
    /* 伴侣应用直接读取同一键。首次启动写入默认值，让菜单首次点击即可解锁。 */
    if (initialize) {
        CFPreferencesSetAppValue(CFSTR(OPD2404_ROTATE_LOCK_KEY), kCFBooleanTrue,
                                 CFSTR(OPD2404_ROTATE_APP_ID));
        if (!CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_APP_ID))) {
            os_log_error(gLog, "无法保存默认方向锁定偏好");
        }
    }
    return true;
}

static int read_locked_degrees_pref(void) {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_APP_ID));
    Boolean valid = false;
    CFIndex deg = CFPreferencesGetAppIntegerValue(CFSTR(OPD2404_ROTATE_DEGREES_KEY),
                                                  CFSTR(OPD2404_ROTATE_APP_ID), &valid);
    if (valid && opd2404_rot_valid_deg((int)deg)) {
        return (int)deg;
    }
    return -1;
}

static bool query_cover_attached_from_service(io_service_t svc) {
    if (svc == IO_OBJECT_NULL) return false;
    bool hasAttach = false;
    bool attachVal = false;
    CFTypeRef v = IORegistryEntryCreateCFProperty(svc, CFSTR(PAD_COVER_ATTACH_KEY), kCFAllocatorDefault, 0);
    if (!v) {
        v = IORegistryEntryCreateCFProperty(svc, CFSTR(PAD_COVER_ATTACH_FALLBACK), kCFAllocatorDefault, 0);
    }
    if (v) {
        if (CFGetTypeID(v) == CFBooleanGetTypeID()) {
            hasAttach = true;
            attachVal = CFBooleanGetValue((CFBooleanRef)v);
        } else if (CFGetTypeID(v) == CFNumberGetTypeID()) {
            long num = 0;
            if (CFNumberGetValue((CFNumberRef)v, kCFNumberLongType, &num)) {
                hasAttach = true;
                attachVal = (num != 0);
            }
        }
        CFRelease(v);
    }

    char transportBuf[32] = {0};
    const char *transport = NULL;
    CFTypeRef tv = IORegistryEntryCreateCFProperty(svc, CFSTR("Transport"), kCFAllocatorDefault, 0);
    if (tv) {
        if (CFGetTypeID(tv) == CFStringGetTypeID() &&
            CFStringGetCString((CFStringRef)tv, transportBuf, sizeof(transportBuf), kCFStringEncodingUTF8)) {
            transport = transportBuf;
        }
        CFRelease(tv);
    }
    return opd2404_is_docked_cover_transport(transport, hasAttach, attachVal);
}

static bool scan_any_docked_cover(void) {
    io_iterator_t iter = IO_OBJECT_NULL;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching(PAD_COVER_CLASS), &iter) != KERN_SUCCESS) {
        return false;
    }
    bool docked = false;
    io_service_t svc;
    while ((svc = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (!docked && query_cover_attached_from_service(svc)) {
            docked = true;
        }
        IOObjectRelease(svc);
    }
    IOObjectRelease(iter);
    return docked;
}

static void release_cover_watch(void) {
    if (gCoverInterest != IO_OBJECT_NULL) {
        IOObjectRelease(gCoverInterest);
        gCoverInterest = IO_OBJECT_NULL;
    }
    if (gCoverSvc != IO_OBJECT_NULL) {
        IOObjectRelease(gCoverSvc);
        gCoverSvc = IO_OBJECT_NULL;
    }
}

/* 所有定时器与工作区通知均在主 RunLoop 串行执行。 */
static bool gPanelAsleep;
static bool gParked;
static uint64_t gWakeGraceUntil;
/* PadPowerButton.cpp 可能直接唤醒面板；休眠期降为 0.5 Hz 低频兜底检测唤醒。 */
static const uint64_t kMissedWakeRetryMs = 2000ULL;

static bool driver_says_asleep(void) {
    int off = -1;
    size_t n = sizeof off;
    return sysctlbyname("hw.opd2404_display_sleep", &off, &n, NULL, 0) == 0 &&
           n == sizeof off && off == 1;
}

static bool can_park(bool cgAsleep, uint64_t now, uint64_t graceUntil) {
    return cgAsleep && now >= graceUntil && driver_says_asleep();
}

static uint64_t step_rotation_once(void) {
    uint64_t now = monotonic_ms();
    CGDirectDisplayID disp = builtin_panel_display();
    gPanelAsleep = disp && CGDisplayIsAsleep(disp);
    if (!disp || gPanelAsleep || !session_is_on_console()) {
        /* 唤醒或切回本会话时，其他会话可能已经改写触控服务；同时重置低通滤波状态。 */
        gLastSyncedTouchDeg = -1;
        opd2404_accel_filter_init(&gAccelFilter);
        return OPD2404_ROTATE_IDLE_MS;
    }
    int shown = read_display_degrees(disp);
    if (shown < 0) return gCfg.min_interval_ms;
    bool synced = sync_shown_rotation(shown);

    int edge = PAD_EDGE_NONE;
    if (!gState.cover_attached && !gState.locked &&
        (gAllowUnrotatedTouch || (gTouchSyncReady && synced))) {
        char status[2048];
        if (read_sensors_status_text(status, sizeof(status))) {
            PadAccelReading accel;
            if (opd2404_parse_accel_status(status, &accel) &&
                opd2404_accel_sample_is_fresh(&gAccelFresh, accel.events, now, OPD2404_ACCEL_STALE_MS)) {
                int32_t fx = 0, fy = 0, fz = 0;
                if (opd2404_accel_filter_update(&gAccelFilter, accel.x_milli, accel.y_milli, accel.z_milli,
                                                &fx, &fy, &fz)) {
                    edge = opd2404_classify_gravity_edge(fx, fy, fz);
                }
            }
        }
    }

    int target = opd2404_rotate_step(&gState, &gCfg, edge, now);
    if (target < 0) {
        return (!synced && !gAllowUnrotatedTouch) ? gCfg.min_interval_ms : opd2404_rotate_poll_ms(&gState, &gCfg);
    }
    if (target != 0 && !gAllowUnrotatedTouch && (!gTouchSyncReady || !synced)) {
        opd2404_rotate_notify_failed(&gState, now);
        return gCfg.min_interval_ms;
    }

    char errBuf[200];
    if (!apply_display_rotation(disp, target, errBuf, sizeof(errBuf))) {
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
        os_log(gLog, "自动旋屏请求失败（目标 %d°）：%{public}s", target, errBuf);
        return gCfg.min_interval_ms;
    }

    int actual = read_display_degrees(disp);
    if (actual < 0) {
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
        return gCfg.min_interval_ms;
    }
    if (!sync_shown_rotation(actual) && !gAllowUnrotatedTouch) {
        if (actual != shown) {
            os_log(gLog, "触控旋转同步失败，尝试回退内屏至 %d°", shown);
            (void)apply_display_rotation(disp, shown, errBuf, sizeof(errBuf));
            (void)sync_shown_rotation(read_display_degrees(disp));
        }
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
        return gCfg.min_interval_ms;
    }
    if (actual != target) {
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
    }
    if (actual != shown) {
        post_rotation_did_change(actual);
    }
    os_log(gLog, "自动旋屏：目标 %d° -> 实际 %d°", target, actual);
    return opd2404_rotate_poll_ms(&gState, &gCfg);
}

/* All policy, display and timer state lives on the main run loop. A rotation
 * pumps that loop while waiting for WindowServer, so coalesce nested events. */
static bool gPendingSessionReset = false;

static void refresh_rotation(void) {
    static uint64_t intervalMs;
    static bool recheck;
    if (!gPollTimer) return;
    if (gRotationInFlight) {
        recheck = true;
        return;
    }
    if (gPendingSessionReset) {
        gPendingSessionReset = false;
        gLastSyncedTouchDeg = -1;
        opd2404_accel_filter_init(&gAccelFilter);
    }
    @autoreleasepool {
        if (gParked && driver_says_asleep()) {
            if (intervalMs != kMissedWakeRetryMs) {
                intervalMs = kMissedWakeRetryMs;
                uint64_t ns = intervalMs * NSEC_PER_MSEC;
                dispatch_source_set_timer(gPollTimer, dispatch_time(DISPATCH_TIME_NOW, (int64_t)ns),
                                          ns, ns / 10);
            }
            return;
        }
        const bool wasParked = gParked;
        gParked = false;
        uint64_t next = step_rotation_once();
        if (!gPanelAsleep && !gPendingSessionReset) gWakeGraceUntil = 0;
        uint64_t nowMs = monotonic_ms();
        if (wasParked && gPanelAsleep && gWakeGraceUntil == 0) {
            gWakeGraceUntil = nowMs + 1500ULL;
        }
        if (!gRotationInFlight && gPanelAsleep && nowMs < gWakeGraceUntil) {
            next = OPD2404_ROTATE_SAMPLE_MS;
        } else if (!gRotationInFlight && can_park(gPanelAsleep, nowMs, gWakeGraceUntil)) {
            gParked = true;
            next = kMissedWakeRetryMs;
        }
        if (next != intervalMs) {
            intervalMs = next;
            uint64_t ns = next * NSEC_PER_MSEC;
            dispatch_source_set_timer(gPollTimer, dispatch_time(DISPATCH_TIME_NOW, (int64_t)ns),
                                      ns, (gParked || next >= OPD2404_ROTATE_IDLE_MS) ? ns / 10 : 0);
        }
        if (recheck || gPendingSessionReset) {
            recheck = false;
            dispatch_async(dispatch_get_main_queue(), ^{ refresh_rotation(); });
        }
    }
}

static void cover_interest_cb(void *refCon, io_service_t service, natural_t messageType, void *messageArgument) {
    (void)refCon;
    (void)service;
    (void)messageArgument;
    if (messageType == kIOMessageServiceIsTerminated) {
        release_cover_watch();
        opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
        refresh_rotation();
    } else if (messageType == kIOMessageServicePropertyChange) {
        opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
        refresh_rotation();
    }
}

static void drain_cover_matched(void *refCon, io_iterator_t iter) {
    (void)refCon;
    io_service_t svc;
    while ((svc = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (query_cover_attached_from_service(svc)) {
            release_cover_watch();
            gCoverSvc = svc;
            (void)IOServiceAddInterestNotification(gIoPort, gCoverSvc, kIOGeneralInterest,
                                                   cover_interest_cb, NULL, &gCoverInterest);
        } else {
            IOObjectRelease(svc);
        }
    }
    opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
    refresh_rotation();
}

static void drain_cover_terminated(void *refCon, io_iterator_t iter) {
    (void)refCon;
    io_service_t svc;
    bool any = false;
    while ((svc = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        any = true;
        if (gCoverSvc != IO_OBJECT_NULL && IOObjectIsEqualTo(svc, gCoverSvc)) {
            release_cover_watch();
        }
        IOObjectRelease(svc);
    }
    if (any) {
        opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
        refresh_rotation();
    }
}

static void install_signal_source(int sig, dispatch_source_t *outSrc) {
    void (*prev)(int) = signal(sig, SIG_IGN);
    dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)sig, 0,
                                                   dispatch_get_main_queue());
    if (src) {
        dispatch_source_set_event_handler(src, ^{
            CFRunLoopStop(CFRunLoopGetMain());
        });
        dispatch_resume(src);
    } else {
        signal(sig, prev);
    }
    if (outSrc) *outSrc = src;
}

static int run_probe(void) {
    CGDirectDisplayID disp = builtin_panel_display();
    int shown = read_display_degrees(disp);
    refresh_touch_service();

    bool coverAttached = scan_any_docked_cover();
    bool lockedPref = read_lock_pref(false);
    int lockedDeg = read_locked_degrees_pref();

    char status[2048];
    bool hasStatus = read_sensors_status_text(status, sizeof(status));
    PadAccelReading accel;
    PadAlsReading als;
    bool hasAccel = hasStatus && opd2404_parse_accel_status(status, &accel);
    bool hasAls = hasStatus && opd2404_parse_als_hid_status(status, &als);
    int32_t px = 0, py = 0, pz = 0;
    if (hasAccel) {
        opd2404_accel_raw_to_panel(accel.x_milli, accel.y_milli, accel.z_milli, &px, &py, &pz);
    }
    int edge = hasAccel ? opd2404_classify_gravity_edge(accel.x_milli, accel.y_milli, accel.z_milli) : PAD_EDGE_NONE;

    printf("一加平板 Pro 自动旋屏与传感器自检：\n");
    printf("  内屏显示：ID=0x%x，当前角度=%d°，SkyLight=%s，MonitorPanel=%s\n",
           disp, shown, gSls.reason, gMp.reason);
    printf("  触控坐标同步：%s\n",
           gTouchSyncReady ? "已支持（内核已导出 opd2404-touch-rotation）"
                           : "未就绪（旧内核或驱动未启动，仅允许归位横屏）");
    if (lockedPref && lockedDeg >= 0) {
        printf("  旋转锁定偏好：已锁定至 %d°\n", lockedDeg);
    } else {
        printf("  旋转锁定偏好：%s\n", lockedPref ? "已锁定" : "未锁定（允许自动旋转）");
    }
    printf("  磁吸键盘状态：%s\n", coverAttached ? "已吸合（强制横屏 0°）" : "未吸合");
    if (hasAccel) {
        printf("  加速度计：事件=%u，原始=(%d, %d, %d)，面板轴=(%d, %d, %d) mm/s^2，判定朝上边=%s\n",
               accel.events, accel.x_milli, accel.y_milli, accel.z_milli,
               px, py, pz, opd2404_edge_name(edge));
    } else {
        printf("  加速度计：暂未读取到有效样本\n");
    }
    if (hasAls) {
        printf("  自动亮度 ALS HID：started=%u，reports=%u，errors=%u，last_mlux=%u\n",
               als.started, als.reports, als.errors, als.last_mlux);
    } else {
        printf("  自动亮度 ALS HID：暂未读取到状态\n");
    }
    return 0;
}

static int run_set_degrees(int deg) {
    if (!opd2404_rot_valid_deg(deg)) {
        fprintf(stderr, "错误：角度仅支持 0、90、180 或 270。\n");
        return 2;
    }
    refresh_touch_service();
    if (deg != 0 && !gTouchSyncReady && !gAllowUnrotatedTouch) {
        fprintf(stderr, "错误：当前内核未导出触控旋转同步接口，为防止触控错位已拒绝旋转（如确需强制测试请附加 --allow-unrotated-touch）。\n");
        return 1;
    }
    CGDirectDisplayID disp = builtin_panel_display();
    int prevDeg = read_display_degrees(disp);
    if (prevDeg < 0) prevDeg = 0;
    char errBuf[200];
    if (!apply_display_rotation(disp, deg, errBuf, sizeof(errBuf))) {
        fprintf(stderr, "错误：设置屏幕旋转失败（%s）。\n", errBuf);
        return 1;
    }
    int actual = read_display_degrees(disp);
    /* --set 没有常驻轮询，给 WindowServer 留出异步切换时间。 */
    for (int i = 0; i < 30 && actual != deg; ++i) {
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.1, false);
        actual = read_display_degrees(disp);
    }
    if (actual >= 0 && !sync_shown_rotation(actual) && !gAllowUnrotatedTouch) {
        if (actual != prevDeg) {
            char revertErr[200];
            (void)apply_display_rotation(disp, prevDeg, revertErr, sizeof(revertErr));
            (void)sync_shown_rotation(read_display_degrees(disp));
        }
        fprintf(stderr, "错误：触控坐标旋转同步失败，已回退内屏方向以防坐标错位。\n");
        return 1;
    }
    if (actual == deg && actual != prevDeg) {
        post_rotation_did_change(actual);
    }
    printf("屏幕当前旋转角度：%d°\n", actual);
    return (actual == deg) ? 0 : 1;
}

static void print_usage(FILE *out) {
    fprintf(out,
            "用法: pad-rotated [--probe] [--set <0|90|180|270>] [--api=auto|sls|mp] [--allow-unrotated-touch]\n"
            "\n"
            "选项:\n"
            "  --probe                 只读输出显示器、加速度计、ALS 自动亮度与触控同步状态\n"
            "  --set <0|90|180|270>    手动将内屏旋转到指定角度并同步触控坐标\n"
            "  --api=auto|sls|mp       指定旋屏后端通道（默认 auto：SkyLight 优先并回退 MonitorPanel）\n"
            "  --allow-unrotated-touch 允许在未检测到触控旋转属性时仍执行屏幕旋转（仅调试用）\n"
            "  -h, --help              显示此帮助信息\n");
}

int main(int argc, char **argv) {
    @autoreleasepool {
        bool probe = false;
        int setDeg = -1;
        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--probe") == 0) {
                probe = true;
            } else if (strcmp(argv[i], "--allow-unrotated-touch") == 0) {
                gAllowUnrotatedTouch = true;
            } else if (strcmp(argv[i], "--api=sls") == 0) {
                gApiMode = PAD_ROT_API_SLS;
            } else if (strcmp(argv[i], "--api=mp") == 0) {
                gApiMode = PAD_ROT_API_MP;
            } else if (strcmp(argv[i], "--api=auto") == 0) {
                gApiMode = PAD_ROT_API_AUTO;
            } else if (strcmp(argv[i], "--set") == 0 && i + 1 < argc) {
                char *end = NULL;
                long v = strtol(argv[++i], &end, 10);
                if (end == argv[i] || *end != '\0' || !opd2404_rot_valid_deg((int)v)) {
                    fprintf(stderr, "错误：--set 参数必须为 0、90、180 或 270。\n");
                    return 2;
                }
                setDeg = (int)v;
            } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
                print_usage(stdout);
                return 0;
            } else {
                fprintf(stderr, "错误：未知参数 %s。\n\n", argv[i]);
                print_usage(stderr);
                return 2;
            }
        }

        gLog = os_log_create(OPD2404_ROTATE_APP_ID, "agent");
        opd2404_rotate_default_config(&gCfg);
        load_boot_arg_map();
        opd2404_rotate_init(&gState);
        opd2404_accel_freshness_init(&gAccelFresh);
        opd2404_accel_filter_init(&gAccelFilter);
        init_skylight_backend();
        init_monitor_panel_backend();
        CGDisplayRegisterReconfigurationCallback(display_reconfig_cb, NULL);

        if (probe) return run_probe();
        if (setDeg >= 0) return run_set_degrees(setDeg);

        opd2404_rotate_set_locked_degrees(&gState, read_lock_pref(true), read_locked_degrees_pref());

        gIoPort = IONotificationPortCreate(kIOMainPortDefault);
        if (gIoPort) {
            CFRunLoopAddSource(CFRunLoopGetMain(), IONotificationPortGetRunLoopSource(gIoPort),
                               kCFRunLoopCommonModes);
            if (IOServiceAddMatchingNotification(gIoPort, kIOFirstMatchNotification,
                                                 IOServiceMatching(PAD_COVER_CLASS),
                                                 drain_cover_matched, NULL, &gCoverMatchIter) == KERN_SUCCESS) {
                drain_cover_matched(NULL, gCoverMatchIter);
            }
            if (IOServiceAddMatchingNotification(gIoPort, kIOTerminatedNotification,
                                                 IOServiceMatching(PAD_COVER_CLASS),
                                                 drain_cover_terminated, NULL, &gCoverTermIter) == KERN_SUCCESS) {
                drain_cover_terminated(NULL, gCoverTermIter);
            }
        }

        int prefsToken = NOTIFY_TOKEN_INVALID;
        (void)notify_register_dispatch(OPD2404_ROTATE_NOTIFY, &prefsToken, dispatch_get_main_queue(), ^(int token) {
            (void)token;
            opd2404_rotate_set_locked_degrees(&gState, read_lock_pref(true), read_locked_degrees_pref());
            refresh_rotation();
        });

        dispatch_source_t sigTerm = nil, sigInt = nil;
        install_signal_source(SIGTERM, &sigTerm);
        install_signal_source(SIGINT, &sigInt);

        gPollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        if (!gPollTimer) return 1;
        dispatch_source_set_timer(gPollTimer, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
        dispatch_source_set_event_handler(gPollTimer, ^{ refresh_rotation(); });
        dispatch_resume(gPollTimer);

        /* 初始化无界面 AppKit 连接，确保 NSWorkspace 睡眠/唤醒与会话切换通知稳定投递 */
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
        NSNotificationCenter *workspace = NSWorkspace.sharedWorkspace.notificationCenter;
        NSMutableArray *observers = [NSMutableArray array];
        void (^onWorkspaceEvent)(bool) = ^(bool isWake) {
            if (isWake) { gParked = false; gWakeGraceUntil = monotonic_ms() + 1500ULL; }
            else { gWakeGraceUntil = 0; }
            if (gRotationInFlight) gPendingSessionReset = true;
            else { gLastSyncedTouchDeg = -1; opd2404_accel_filter_init(&gAccelFilter); }
        };
        for (NSString *name in @[NSWorkspaceScreensDidSleepNotification, NSWorkspaceScreensDidWakeNotification,
                                 NSWorkspaceDidWakeNotification, NSWorkspaceSessionDidResignActiveNotification,
                                 NSWorkspaceSessionDidBecomeActiveNotification]) {
            bool isWake = [name hasSuffix:@"WakeNotification"] ||
                          [name isEqualToString:NSWorkspaceSessionDidBecomeActiveNotification];
            id token = [workspace addObserverForName:name object:nil queue:NSOperationQueue.mainQueue
                                          usingBlock:^(NSNotification *note) {
                (void)note;
                onWorkspaceEvent(isWake);
                refresh_rotation();
            }];
            [observers addObject:token];
        }

        refresh_rotation();
        CFRunLoopRun();

        for (id token in observers) [workspace removeObserver:token];
        dispatch_source_cancel(gPollTimer);
        gPollTimer = nil;
        CGDisplayRemoveReconfigurationCallback(display_reconfig_cb, NULL);
        if (sigTerm) dispatch_source_cancel(sigTerm);
        if (sigInt) dispatch_source_cancel(sigInt);
        if (prefsToken != NOTIFY_TOKEN_INVALID) notify_cancel(prefsToken);
        release_cover_watch();
        if (gCoverMatchIter != IO_OBJECT_NULL) IOObjectRelease(gCoverMatchIter);
        if (gCoverTermIter != IO_OBJECT_NULL) IOObjectRelease(gCoverTermIter);
        if (gTouchSvc != IO_OBJECT_NULL) IOObjectRelease(gTouchSvc);
        if (gIoPort) {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), IONotificationPortGetRunLoopSource(gIoPort),
                                  kCFRunLoopCommonModes);
            IONotificationPortDestroy(gIoPort);
            gIoPort = NULL;
        }
    }
    return 0;
}
