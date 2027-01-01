// SPDX-License-Identifier: BSD-2-Clause-Patent
// 一加平板 Pro (OPD2404 / OPD2403) 双层屏幕软键盘仲裁代理：
// - 登录窗口与待机锁屏页（com.apple.screenIsLocked）：无实体键盘时自动启用系统辅助功能屏幕键盘；
// - 已解锁 Aqua 桌面：无实体键盘时默认自动启用并拉起按需弹出的 PadTouchKeyboard.app，点击任意输入框
//   从底部滑出、失焦收起；若 PadTouchKeyboard 异常不可用则自动回退系统键盘；
// - 连接官方磁吸/蓝牙双模键盘（PadPogoKeyboard）或任意可输入字母的外接键盘时自动关闭软键盘。
#import <AppKit/AppKit.h>
#import <Carbon/Carbon.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOMessage.h>
#include <IOKit/hid/IOHIDKeys.h>
#include <IOKit/hid/IOHIDUsageTables.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <notify.h>
#include <os/log.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include "OskPolicy.h"

_Static_assert(OPD2404_OSK_HID_PAGE_GENERIC_DESKTOP == kHIDPage_GenericDesktop &&
               OPD2404_OSK_HID_USAGE_GD_KEYBOARD == kHIDUsage_GD_Keyboard &&
               OPD2404_OSK_HID_PAGE_DIGITIZER == kHIDPage_Digitizer,
               "HID 键盘/数位板用法不匹配");

#define APP_ID "org.opd2404.osk"
#ifndef TOUCH_KEYBOARD_ID
#define TOUCH_KEYBOARD_ID "org.opd2404.inputmethod.touchkeyboard"
#endif
#ifndef TOUCH_KEYBOARD_PRODUCT
#define TOUCH_KEYBOARD_PRODUCT "PadTouchKeyboard"
#endif
#ifndef TOUCH_KEYBOARD_APP
#define TOUCH_KEYBOARD_APP "/Library/Input Methods/PadTouchKeyboard.app"
#endif
#ifndef kIOHIDDeviceKey
#define kIOHIDDeviceKey "IOHIDDevice"
#endif
#define COVER_CLASS "PadPogoKeyboard"
#define COVER_ATTACH_KEY "opd2404-keyboard-attached"
#define UA_DOMAIN CFSTR("com.apple.universalaccess")
#define UA_CHANGED CFSTR("UniversalAccessDomainAssistiveControlSettingsDidChangeNotification")
#define SCREEN_LOCKED CFSTR("com.apple.screenIsLocked")
#define SCREEN_UNLOCKED CFSTR("com.apple.screenIsUnlocked")
#define SCREENSAVER_STARTED CFSTR("com.apple.screensaver.didstart")
#define SCREENSAVER_STOPPED CFSTR("com.apple.screensaver.didstop")
#define COUNT(a) (sizeof(a) / sizeof((a)[0]))

extern OSStatus TISEnableInputSourceWithOptions(TISInputSourceRef source, uint32_t options);

typedef Boolean (*UaGet)(void);
typedef void (*UaSet)(Boolean, Boolean, Boolean, Boolean);
typedef void (*UaVoidFn)(void);
typedef void (*UaSetTypeFn)(long);
typedef Boolean (*TisIsRomanSwitchEnabledFn)(void);
typedef void (*TisSetRomanSwitchStateFn)(Boolean);

static struct {
    bool ready;
    UaGet isEnabled, isRunning, switchControl, outsideLoginWindow;
    UaSet setEnabled;
    UaSetTypeFn setControlType;
    UaVoidFn startStopVirtualKeyboard;
    UaVoidFn startStopAssistive;
} gUa;

static struct {
    bool attempted;
    TisIsRomanSwitchEnabledFn isRomanEnabled;
    TisSetRomanSwitchStateFn setRomanSwitch;
} gHitoolbox;

typedef struct {
    uint64_t regId;
    io_service_t service;
    io_object_t interest;
    bool isSerial;
    bool attached;
} Cover;

static Cover gCovers[8];
static uint64_t gExternals[32];
static unsigned gExternalCount;
static IONotificationPortRef gPort;
static os_log_t gLog;
static bool gStderr, gRunning;
static bool gLocked;
static bool gScreenAsleep;
static bool gSessionInactive;
static bool gLockVerifyPending;
static dispatch_source_t gLockPollTimer;
static bool gAlwaysSystemOsk;
static bool gSystemOskDesired = true;
static uint64_t gSuppressUaUntilNs;
static bool gSuppressUaValue;
static bool gPrevLoginOrLocked;
static bool gPrevKeyboard;
static enum PadTouchKeyboardState gTouchKeyboard = PAD_TOUCH_ABSENT;
static uint64_t gTouchDevice;
static enum PadOskDualState gSystemWanted = PAD_OSK_DUAL_LEAVE;
static int gPrefsNotifyToken = -1;
static int gInhibitNotifyToken = -1;

#define TOUCH_KEYBOARD_INHIBIT_NOTIFY "org.opd2404.touchkeyboard.inhibit"

static void note(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void note(const char *fmt, ...) {
    char line[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    if (gLog) os_log(gLog, "%{public}s", line);
    if (gStderr) fprintf(stderr, "pad-osk: %s\n", line);
}

static bool loadUa(void) {
    const char *libraries[] = {
        "/System/Library/PrivateFrameworks/UniversalAccess.framework/Frameworks/UniversalAccessCore.framework/UniversalAccessCore",
        "/System/Library/PrivateFrameworks/UniversalAccess.framework/UniversalAccess",
        "/usr/lib/libUniversalAccess.dylib",
    };
    memset(&gUa, 0, sizeof(gUa));
    for (size_t i = 0; i < COUNT(libraries); ++i) {
        void *handle = dlopen(libraries[i], RTLD_LAZY | RTLD_LOCAL);
        if (!handle) continue;
        gUa.isEnabled = (UaGet)dlsym(handle, "UAVirtualKeyboardIsEnabled");
        gUa.setEnabled = (UaSet)dlsym(handle, "UAVirtualKeyboardSetEnabled");
        if (gUa.isEnabled && gUa.setEnabled) {
            gUa.isRunning = (UaGet)dlsym(handle, "_UniversalAccessAssistiveControlIsRunning");
            gUa.switchControl = (UaGet)dlsym(handle, "UASwitchControlIsEnabled");
            gUa.outsideLoginWindow = (UaGet)dlsym(handle, "UAIsRunningOutsideLoginWindowSession");
            gUa.setControlType = (UaSetTypeFn)dlsym(handle, "UAAssistiveSetControlType");
            gUa.startStopVirtualKeyboard = (UaVoidFn)dlsym(handle, "UAVirtualKeyboardStartStopProcessesAsNeeded");
            gUa.startStopAssistive = (UaVoidFn)dlsym(handle, "UAStartStopAssistiveControlProcessAsNeeded");
            gUa.ready = true;
            return true;
        }
        dlclose(handle);
    }
    note("无法加载 UniversalAccessCore 键盘接口");
    return false;
}

static void loadHitoolboxRomanSwitch(void) {
    if (gHitoolbox.attempted) return;
    gHitoolbox.attempted = true;
    gHitoolbox.isRomanEnabled = (TisIsRomanSwitchEnabledFn)dlsym(RTLD_DEFAULT, "TISIsRomanSwitchEnabled");
    gHitoolbox.setRomanSwitch = (TisSetRomanSwitchStateFn)dlsym(RTLD_DEFAULT, "TISSetRomanSwitchState");
    if (gHitoolbox.isRomanEnabled && gHitoolbox.setRomanSwitch) return;
    static void *sHitoolboxHandle;
    if (!sHitoolboxHandle) {
        sHitoolboxHandle = dlopen(
            "/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox",
            RTLD_LAZY | RTLD_LOCAL);
    }
    if (!sHitoolboxHandle) return;
    if (!gHitoolbox.isRomanEnabled) {
        gHitoolbox.isRomanEnabled = (TisIsRomanSwitchEnabledFn)dlsym(sHitoolboxHandle, "TISIsRomanSwitchEnabled");
    }
    if (!gHitoolbox.setRomanSwitch) {
        gHitoolbox.setRomanSwitch = (TisSetRomanSwitchStateFn)dlsym(sHitoolboxHandle, "TISSetRomanSwitchState");
    }
}

static uint64_t monotonicNowNs(void) {
    return clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
}

/* 仅对与刚写入/强制态同向的滞后 UA 通知做短窗单向抑制，绝不吞掉用户反向的手动关窗操作。 */
static void armUaEchoSuppression(bool expectedEchoValue) {
    gSuppressUaValue = expectedEchoValue;
    gSuppressUaUntilNs = monotonicNowNs() + 600000000ULL;
}

static bool isSystemVirtualKeyboardRunning(void) {
    if (gUa.isRunning) return (bool)gUa.isRunning();
    NSArray<NSRunningApplication *> *apps =
        [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.AssistiveControl"];
    return apps.count > 0;
}

static void ensureSystemVirtualKeyboardProcess(void) {
    if (gUa.switchControl && gUa.switchControl()) return;
    if (gUa.setControlType) gUa.setControlType(2);
    if (gUa.startStopVirtualKeyboard) {
        gUa.startStopVirtualKeyboard();
    } else if (gUa.startStopAssistive) {
        gUa.startStopAssistive();
    }
}

static bool atLoginWindow(void) {
    if (geteuid() < 500) return true;
    NSDictionary *session = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    if ([session isKindOfClass:[NSDictionary class]]) {
        id loginDone = session[(__bridge NSString *)kCGSessionLoginDoneKey];
        if ([loginDone respondsToSelector:@selector(boolValue)]) {
            return ![loginDone boolValue];
        }
        id uidNum = session[@"kCGSSessionUserIDKey"];
        if ([uidNum respondsToSelector:@selector(unsignedIntValue)]) {
            return [uidNum unsignedIntValue] < 500;
        }
    }
    return gUa.outsideLoginWindow && !gUa.outsideLoginWindow();
}

static bool readSessionLockState(void) {
    NSDictionary *session = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    const bool prevLocked = gLocked;
    const bool prevInactive = gSessionInactive;
    if ([session isKindOfClass:[NSDictionary class]]) {
        gLocked = [session[@"CGSSessionScreenIsLocked"] boolValue];
        id onConsole = session[(__bridge NSString *)kCGSessionOnConsoleKey];
        if ([onConsole isKindOfClass:[NSNumber class]]) {
            gSessionInactive = ![(NSNumber *)onConsole boolValue];
        }
    }
    return prevLocked != gLocked || prevInactive != gSessionInactive;
}

static bool readAlwaysSystemPref(void) {
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    id val = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR(OPD2404_OSK_PREF_MODE), CFSTR(APP_ID)));
    return [val isKindOfClass:[NSString class]] && [(NSString *)val isEqualToString:@"always"];
}

static bool readSystemOskDesiredPref(void) {
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    Boolean valid = false;
    Boolean desired = CFPreferencesGetAppBooleanValue(CFSTR(OPD2404_OSK_PREF_SYSTEM_DESIRED),
                                                      CFSTR(APP_ID), &valid);
    return !valid || desired;
}

static void writeSystemOskDesiredPref(bool desired, bool postNotify) {
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_SYSTEM_DESIRED),
                             desired ? kCFBooleanTrue : kCFBooleanFalse,
                             CFSTR(APP_ID));
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    if (postNotify) notify_post(OPD2404_OSK_NOTIFY_PREFS);
}

static void writeLayoutPref(const char *layout) {
    const char *norm = opd2404_osk_normalize_layout(layout);
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_LAYOUT),
                             strcmp(norm, "floating") == 0 ? CFSTR("floating") : CFSTR("docked"),
                             CFSTR(APP_ID));
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    notify_post(OPD2404_OSK_NOTIFY_PREFS);
}

static void writeModePref(enum PadOskMode mode) {
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_MODE),
                             mode == PAD_OSK_MODE_FOCUS ? CFSTR("focus") : CFSTR("always"),
                             CFSTR(APP_ID));
    if (mode == PAD_OSK_MODE_ALWAYS) {
        CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_SYSTEM_DESIRED), kCFBooleanTrue, CFSTR(APP_ID));
    }
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    notify_post(OPD2404_OSK_NOTIFY_PREFS);
}

static unsigned coverCount(void) {
    unsigned count = 0;
    for (size_t i = 0; i < COUNT(gCovers); ++i) count += gCovers[i].attached;
    return count;
}

static PadOskDualFacts currentFacts(void) {
    return (PadOskDualFacts){
        .switchControl = gUa.switchControl && gUa.switchControl(),
        .keyboard = coverCount() > 0 || gExternalCount > 0,
        .loginOrLocked = gLocked || gScreenAsleep || gSessionInactive || atLoginWindow(),
        .alwaysSystemOsk = gAlwaysSystemOsk,
        .touchKeyboard = gTouchKeyboard,
    };
}

static void migrateCapsLockSwitchPreferenceOnce(void);
static void migrateLiquidGlassDefaultOnce(void);
static void reconcile(const char *trigger);

static void scheduleTouchKeyboardRetry(void) {
    /* 保留系统辅助键盘兜底，5 秒后解除粘性失败以允许后续自愈重启 */
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{
        if (gTouchKeyboard == PAD_TOUCH_FAILED && gTouchDevice == 0) {
            gTouchKeyboard = PAD_TOUCH_ABSENT;
            reconcile("touch-retry");
        }
    });
}

static void touchKeyboardFailed(const char *trigger) {
    gTouchKeyboard = PAD_TOUCH_FAILED;
    reconcile(trigger);
    scheduleTouchKeyboardRetry();
}

static void startTouchKeyboard(void) {
    NSURL *appUrl = [NSURL fileURLWithPath:@TOUCH_KEYBOARD_APP];
    if (![[NSFileManager defaultManager] fileExistsAtPath:appUrl.path]) {
        note("未找到触控键盘包 %s，回退系统键盘", TOUCH_KEYBOARD_APP);
        touchKeyboardFailed("missing-app");
        return;
    }
    NSWorkspaceOpenConfiguration *how = [NSWorkspaceOpenConfiguration configuration];
    how.activates = NO;
    how.addsToRecentItems = NO;
    [NSWorkspace.sharedWorkspace openApplicationAtURL:appUrl
                                        configuration:how
                                    completionHandler:^(NSRunningApplication *app, NSError *error) {
        if (error) note("启动 %s 失败: %s", TOUCH_KEYBOARD_APP, error.localizedDescription.UTF8String);
        dispatch_async(dispatch_get_main_queue(), ^{
            if (error || !app) {
                touchKeyboardFailed("not-started");
                return;
            }
            static dispatch_source_t exits;
            if (exits) dispatch_source_cancel(exits);
            exits = dispatch_source_create(DISPATCH_SOURCE_TYPE_PROC, (uintptr_t)app.processIdentifier,
                                           DISPATCH_PROC_EXIT, dispatch_get_main_queue());
            if (!exits) return;
            dispatch_source_set_event_handler(exits, ^{
                dispatch_source_cancel(exits);
                if (gTouchKeyboard == PAD_TOUCH_STARTING) touchKeyboardFailed("exited");
            });
            dispatch_activate(exits);
        });
    }];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 8 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{
        if (gTouchKeyboard == PAD_TOUCH_STARTING) {
            note("等待 %s 启动超时，回退系统屏幕键盘", TOUCH_KEYBOARD_APP);
            touchKeyboardFailed("start-timeout");
        }
    });
}

static void setTouchKeyboard(bool on) {
    NSDictionary *ours = @{(__bridge id)kTISPropertyBundleID: @TOUCH_KEYBOARD_ID};
    NSArray *sources = CFBridgingRelease(TISCreateInputSourceList((__bridge CFDictionaryRef)ours, true));
    if (!sources.count && on) {
        const OSStatus regErr = TISRegisterInputSource((__bridge CFURLRef)[NSURL fileURLWithPath:@TOUCH_KEYBOARD_APP]);
        if (regErr) note("注册 %s 返回 %d", TOUCH_KEYBOARD_APP, (int)regErr);
        sources = CFBridgingRelease(TISCreateInputSourceList((__bridge CFDictionaryRef)ours, true));
    }
    TISInputSourceRef source = (__bridge TISInputSourceRef)sources.firstObject;
    if (!source && on) {
        // TIS 首次注册可能暂时失败，不提前锁死为失败状态，允许继续由 NSWorkspace 拉起应用并由 HID 就绪后补注册
        note("暂未在 TIS 列表找到 %s，继续尝试直接拉起应用", TOUCH_KEYBOARD_ID);
        return;
    }
    if (!source) return;
    CFBooleanRef selectedRef = TISGetInputSourceProperty(source, kTISPropertyInputSourceIsSelected);
    const bool isSelected = selectedRef && CFBooleanGetValue(selectedRef);
    if (isSelected == on) return;
    OSStatus err = on ? TISEnableInputSourceWithOptions(source, 2) : TISDeselectInputSource(source);
    if (on && !err) err = TISSelectInputSource(source);
    note("touch keyboard %s: %d", on ? "on" : "off", (int)err);
}

static bool isLockOrWakeTrigger(const char *trigger) {
    if (!trigger) return false;
    return !strcmp(trigger, "screen-locked") ||
           !strcmp(trigger, "screens-did-sleep") ||
           !strcmp(trigger, "will-sleep") ||
           !strcmp(trigger, "screens-did-wake") ||
           !strcmp(trigger, "did-wake") ||
           !strcmp(trigger, "session-resigned") ||
           !strcmp(trigger, "lock-poll") ||
           !strcmp(trigger, "startup") ||
           !strcmp(trigger, "lock-verify") ||
           !strcmp(trigger, "wake-recheck") ||
           !strcmp(trigger, "screensaver-start");
}

static void scheduleLockVerify(void) {
    if (gLockVerifyPending) return;
    gLockVerifyPending = true;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(600 * NSEC_PER_MSEC)), dispatch_get_main_queue(), ^{
        gLockVerifyPending = false;
        readSessionLockState();
        const PadOskDualFacts f = currentFacts();
        if (f.loginOrLocked && !f.keyboard && gUa.ready && !gUa.isEnabled()) {
            reconcile("lock-verify");
        }
    });
}

static void reconcile(const char *trigger) {
    if (!gRunning || !gUa.ready) return;
    static bool sAquaMigrated;
    if (!sAquaMigrated && !atLoginWindow()) {
        sAquaMigrated = true;
        migrateCapsLockSwitchPreferenceOnce();
        migrateLiquidGlassDefaultOnce();
        gAlwaysSystemOsk = readAlwaysSystemPref();
        gSystemOskDesired = readSystemOskDesiredPref();
    }
    const enum PadOskDualState touch = opd2404_osk_dual_target_ex(currentFacts(), gSystemOskDesired).touch;
    if (touch != PAD_OSK_DUAL_LEAVE) setTouchKeyboard(touch == PAD_OSK_DUAL_ON);
    if (opd2404_osk_starts_touch(&gTouchKeyboard, touch == PAD_OSK_DUAL_ON)) startTouchKeyboard();

    const PadOskDualFacts now = currentFacts();
    if (gInhibitNotifyToken >= 0) {
        const uint64_t inhibit = (now.keyboard || now.loginOrLocked || now.alwaysSystemOsk) ? 1ULL : 0ULL;
        notify_set_state(gInhibitNotifyToken, inhibit);
        notify_post(TOUCH_KEYBOARD_INHIBIT_NOTIFY);
    }
    const PadOskDualTarget target = opd2404_osk_dual_target_ex(now, gSystemOskDesired);
    if (gPrevLoginOrLocked && !now.loginOrLocked && !gSystemOskDesired) {
        armUaEchoSuppression(true);
    } else if (gPrevKeyboard && !now.keyboard && gSystemOskDesired) {
        armUaEchoSuppression(false);
    }
    gPrevLoginOrLocked = now.loginOrLocked;
    gPrevKeyboard = now.keyboard;
    const bool enabled = gUa.isEnabled();
    const bool uaRunning = gUa.isRunning ? (bool)gUa.isRunning() : enabled;
    const bool running = gUa.isRunning ? uaRunning : isSystemVirtualKeyboardRunning();
    const bool lockTrigger = isLockOrWakeTrigger(trigger);
    const bool startupOrPrefsTrigger = trigger &&
        (!strcmp(trigger, "startup") || !strcmp(trigger, "prefs-changed") || !strcmp(trigger, "once"));
    if (opd2404_osk_dual_switches_state(&gSystemWanted, target.system, enabled, running)) {
        const bool turnOn = (target.system == PAD_OSK_DUAL_ON);
        if (turnOn && gUa.setControlType && !(gUa.switchControl && gUa.switchControl())) {
            gUa.setControlType(2);
        }
        armUaEchoSuppression(turnOn);
        gUa.setEnabled(target.system == PAD_OSK_DUAL_ON, false, true, true);
        if (turnOn) ensureSystemVirtualKeyboardProcess();
        const bool afterRunning = isSystemVirtualKeyboardRunning();
        note("trigger=%s keyboard=%d login-or-locked=%d touch=%d -> system=%d (enabled=%d->%d running=%d->%d)",
             trigger, now.keyboard, now.loginOrLocked, (int)now.touchKeyboard,
             (int)target.system, enabled, gUa.isEnabled(), running, afterRunning);
    } else if (target.system == PAD_OSK_DUAL_ON && enabled &&
               (!running || (now.loginOrLocked && lockTrigger) || startupOrPrefsTrigger)) {
        ensureSystemVirtualKeyboardProcess();
    }
    if (now.loginOrLocked && !now.keyboard && lockTrigger) {
        scheduleLockVerify();
    }
}

static NSNumber *numberProp(io_service_t service, CFStringRef key) {
    id value = CFBridgingRelease(IORegistryEntryCreateCFProperty(service, key, NULL, 0));
    return [value isKindOfClass:[NSNumber class]] ? value : nil;
}

static NSString *stringProp(io_service_t service, CFStringRef key, bool searchParents) {
    CFTypeRef raw = searchParents
        ? IORegistryEntrySearchCFProperty(service, kIOServicePlane, key, NULL,
                                          kIORegistryIterateRecursively | kIORegistryIterateParents)
        : IORegistryEntryCreateCFProperty(service, key, NULL, 0);
    id value = CFBridgingRelease(raw);
    return [value isKindOfClass:[NSString class]] ? value : nil;
}

static void releaseCover(Cover *cover) {
    if (cover->interest) IOObjectRelease(cover->interest);
    if (cover->service) IOObjectRelease(cover->service);
    *cover = (Cover){0};
}

static void coverChanged(void *context, io_service_t service, natural_t message, void *argument) {
    (void)argument;
    @autoreleasepool {
        Cover *cover = (Cover *)context;
        if (!cover->service || !IOObjectIsEqualTo(service, cover->service)) return;
        if (message == kIOMessageServiceIsTerminated) {
            releaseCover(cover);
        } else if (message == kIOMessageServicePropertyChange) {
            NSNumber *value = numberProp(service, CFSTR(COVER_ATTACH_KEY));
            cover->attached = opd2404_osk_cover_is_attached(
                cover->isSerial ? "Serial" : "Bluetooth", value != nil, value.boolValue);
        } else {
            return;
        }
        reconcile("cover-changed");
    }
}

static void trackCover(io_service_t service, uint64_t regId) {
    Cover *slot = NULL;
    for (size_t i = 0; i < COUNT(gCovers); ++i) {
        if (gCovers[i].regId == regId) return;
        if (!gCovers[i].service) slot = &gCovers[i];
    }
    if (!slot) return;
    IOObjectRetain(service);
    slot->regId = regId;
    slot->service = service;
    IOServiceAddInterestNotification(gPort, service, kIOGeneralInterest, coverChanged, slot, &slot->interest);
    NSString *transport = stringProp(service, CFSTR(kIOHIDTransportKey), true);
    slot->isSerial = transport && [transport isEqualToString:@"Serial"];
    NSNumber *value = numberProp(service, CFSTR(COVER_ATTACH_KEY));
    slot->attached = opd2404_osk_cover_is_attached(
        slot->isSerial ? "Serial" : "Bluetooth", value != nil, value.boolValue);
}

static bool isOwnTouchKeyboardDevice(NSString *productName, NSString *serial) {
    if (!productName || ![productName isEqualToString:@TOUCH_KEYBOARD_PRODUCT]) return false;
    NSString *uidStr = [NSString stringWithFormat:@"%u", (unsigned)getuid()];
    return serial && [serial isEqualToString:uidStr];
}

static bool hidDeviceTypesLetters(io_service_t service) {
    CFTypeRef desc = IORegistryEntryCreateCFProperty(service, CFSTR(kIOHIDReportDescriptorKey), NULL, 0);
    if (!desc) return true;
    bool ok = false;
    if (CFGetTypeID(desc) == CFDataGetTypeID()) {
        ok = opd2404_osk_types_letters(CFDataGetBytePtr((CFDataRef)desc), (size_t)CFDataGetLength((CFDataRef)desc));
    }
    CFRelease(desc);
    return ok;
}

static bool matched(io_service_t service, uint64_t regId) {
    io_name_t cls = {0};
    IOObjectGetClass(service, cls);
    uint32_t vendor = numberProp(service, CFSTR(kIOHIDVendorIDKey)).unsignedIntValue;
    uint32_t product = numberProp(service, CFSTR(kIOHIDProductIDKey)).unsignedIntValue;
    NSString *productName = stringProp(service, CFSTR(kIOHIDProductKey), false);
    NSString *serial = stringProp(service, CFSTR(kIOHIDSerialNumberKey), false);

    if (isOwnTouchKeyboardDevice(productName, serial)) {
        gTouchDevice = regId;
        gTouchKeyboard = PAD_TOUCH_THERE;
        if (gRunning && !atLoginWindow() && !gLocked && !gAlwaysSystemOsk && !coverCount() && !gExternalCount) {
            setTouchKeyboard(true);
        }
        return true;
    }
    if (opd2404_osk_is_cover_keyboard(cls, vendor, product, false, false)) {
        trackCover(service, regId);
        return true;
    }
    NSString *transport = stringProp(service, CFSTR(kIOHIDTransportKey), true);
    NSString *anyProduct = productName ?: stringProp(service, CFSTR(kIOHIDProductKey), true);
    if (!opd2404_osk_is_external_keyboard_ex(cls, anyProduct.UTF8String,
                                             numberProp(service, CFSTR(kIOHIDBuiltInKey)).boolValue,
                                             vendor, product, transport.UTF8String,
                                             numberProp(service, CFSTR(kIOHIDPrimaryUsagePageKey)).unsignedIntValue,
                                             numberProp(service, CFSTR(kIOHIDPrimaryUsageKey)).unsignedIntValue)) {
        return false;
    }
    if (!hidDeviceTypesLetters(service)) return false;
    for (unsigned i = 0; i < gExternalCount; ++i)
        if (gExternals[i] == regId) return false;
    if (gExternalCount < COUNT(gExternals)) {
        gExternals[gExternalCount++] = regId;
        return true;
    }
    return false;
}

static bool terminated(uint64_t regId) {
    if (regId == gTouchDevice && gTouchDevice != 0) {
        gTouchDevice = 0;
        touchKeyboardFailed("touch-hid-terminated");
        return true;
    }
    for (size_t i = 0; i < COUNT(gCovers); ++i) {
        if (gCovers[i].regId == regId) {
            releaseCover(&gCovers[i]);
            return true;
        }
    }
    for (unsigned i = 0; i < gExternalCount; ++i) {
        if (gExternals[i] == regId) {
            gExternals[i] = gExternals[--gExternalCount];
            return true;
        }
    }
    return false;
}

static void drain(void *removing, io_iterator_t iterator) {
    @autoreleasepool {
        bool changed = false;
        for (io_service_t s; (s = IOIteratorNext(iterator));) {
            uint64_t regId = 0;
            if (IORegistryEntryGetRegistryEntryID(s, &regId) == KERN_SUCCESS && regId) {
                changed |= removing ? terminated(regId) : matched(s, regId);
            }
            IOObjectRelease(s);
        }
        if (changed) reconcile(removing ? "hid-removed" : "hid-added");
    }
}

static void uaChanged(CFNotificationCenterRef center, void *observer, CFNotificationName name,
                      const void *object, CFDictionaryRef userInfo) {
    (void)center; (void)observer; (void)name; (void)object;
    @autoreleasepool {
        id pid = ((__bridge NSDictionary *)userInfo)[@"pid"];
        if ([pid respondsToSelector:@selector(intValue)] && [pid intValue] == getpid()) return;
        CFPreferencesAppSynchronize(UA_DOMAIN);
        readSessionLockState();
        const PadOskDualFacts f = currentFacts();
        if (gUa.ready && !f.switchControl && !f.keyboard && !f.loginOrLocked && f.alwaysSystemOsk) {
            const bool curEnabled = gUa.isEnabled();
            const bool isSuppressedEcho = (monotonicNowNs() < gSuppressUaUntilNs &&
                                           curEnabled == gSuppressUaValue);
            if (!isSuppressedEcho && curEnabled != gSystemOskDesired) {
                gSystemOskDesired = curEnabled;
                writeSystemOskDesiredPref(curEnabled, false);
            }
        }
        reconcile("ua-changed");
    }
}

static void lockChanged(CFNotificationCenterRef center, void *observer, CFNotificationName name,
                        const void *object, CFDictionaryRef userInfo) {
    (void)center; (void)observer; (void)object; (void)userInfo;
    if (CFEqual(name, SCREEN_LOCKED)) {
        gLocked = true;
        reconcile("screen-locked");
    } else if (CFEqual(name, SCREEN_UNLOCKED)) {
        gLocked = false;
        readSessionLockState();
        reconcile("screen-unlocked");
    } else if (CFEqual(name, SCREENSAVER_STARTED)) {
        readSessionLockState();
        reconcile("screensaver-start");
    } else if (CFEqual(name, SCREENSAVER_STOPPED)) {
        readSessionLockState();
        reconcile("screensaver-stop");
    }
}

static bool watchKeyboards(void) {
    static io_iterator_t added, removed;
    gPort = IONotificationPortCreate(kIOMainPortDefault);
    if (!gPort) return false;
    IONotificationPortSetDispatchQueue(gPort, dispatch_get_main_queue());
    if (IOServiceAddMatchingNotification(gPort, kIOTerminatedNotification, IOServiceMatching(kIOHIDDeviceKey),
                                         drain, &removed, &removed) != KERN_SUCCESS) return false;
    drain(&removed, removed);
    if (IOServiceAddMatchingNotification(gPort, kIOFirstMatchNotification, IOServiceMatching(kIOHIDDeviceKey),
                                         drain, NULL, &added) != KERN_SUCCESS) return false;
    drain(NULL, added);
    return true;
}

static bool hasSimplifiedChineseScimInputSource(void) {
    CFPreferencesAppSynchronize(CFSTR("com.apple.HIToolbox"));
    id sources = CFBridgingRelease(
        CFPreferencesCopyAppValue(CFSTR("AppleEnabledInputSources"), CFSTR("com.apple.HIToolbox")));
    if (![sources isKindOfClass:[NSArray class]]) return false;
    for (id item in (NSArray *)sources) {
        if (![item isKindOfClass:[NSDictionary class]]) continue;
        id bundleId = ((NSDictionary *)item)[@"Bundle ID"];
        if ([bundleId isKindOfClass:[NSString class]] &&
            [(NSString *)bundleId isEqualToString:@"com.apple.inputmethod.SCIM"]) {
            return true;
        }
    }
    return false;
}

static void migrateCapsLockSwitchWithRetry(unsigned attempt);

static void migrateCapsLockSwitchPreferenceOnce(void) {
    migrateCapsLockSwitchWithRetry(0);
}

static void migrateCapsLockSwitchWithRetry(unsigned attempt) {
    if (atLoginWindow()) return;
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    id done = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR("CapsLockSwitchMigratedV2"), CFSTR(APP_ID)));
    if ([done isKindOfClass:[NSNumber class]] && [(NSNumber *)done boolValue]) return;
    loadHitoolboxRomanSwitch();
    const bool romanActiveBefore = gHitoolbox.isRomanEnabled && gHitoolbox.isRomanEnabled();
    if (!hasSimplifiedChineseScimInputSource() && !romanActiveBefore) return;
    bool ok = true;
    if (!CFPreferencesAppValueIsForced(CFSTR("TISRomanSwitchState"), kCFPreferencesAnyApplication)) {
        CFPreferencesSetValue(CFSTR("TISRomanSwitchState"), (__bridge CFNumberRef)@0,
                              kCFPreferencesAnyApplication, kCFPreferencesCurrentUser, kCFPreferencesAnyHost);
        if (!CFPreferencesSynchronize(kCFPreferencesAnyApplication, kCFPreferencesCurrentUser, kCFPreferencesAnyHost)) {
            ok = false;
        }
    }
    if (!CFPreferencesAppValueIsForced(CFSTR("UseCapsLockSwitchToRomanMode"), CFSTR("com.apple.inputmethod.SCIM"))) {
        CFPreferencesSetAppValue(CFSTR("UseCapsLockSwitchToRomanMode"), kCFBooleanFalse,
                                 CFSTR("com.apple.inputmethod.SCIM"));
        if (!CFPreferencesAppSynchronize(CFSTR("com.apple.inputmethod.SCIM"))) {
            ok = false;
        }
    }
    if (gHitoolbox.setRomanSwitch &&
        !CFPreferencesAppValueIsForced(CFSTR("TISRomanSwitchState"), kCFPreferencesAnyApplication)) {
        gHitoolbox.setRomanSwitch(false);
    }
    CFNotificationCenterPostNotification(CFNotificationCenterGetDistributedCenter(),
                                         CFSTR("com.apple.HIToolbox.TISRomanSwitchStateChanged"),
                                         NULL, NULL, TRUE);
    const bool romanStillOn = gHitoolbox.isRomanEnabled && gHitoolbox.isRomanEnabled();
    if (romanStillOn) {
        if (attempt < 5) {
            note("关闭 Caps Lock 输入源切换尚未生效，准备第 %u 次重试", attempt + 1);
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{
                migrateCapsLockSwitchWithRetry(attempt + 1);
            });
        } else {
            note("关闭 Caps Lock 输入源切换在重试上限后仍未生效，保留未迁移状态");
        }
        return;
    }
    if (!ok) return;
    CFPreferencesSetAppValue(CFSTR("CapsLockSwitchMigratedV2"), kCFBooleanTrue, CFSTR(APP_ID));
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    note("已通过 HIToolbox SPI 执行简体中文 Caps Lock 默认大小写切换 V2 迁移");
}

static void enabledInputSourcesChanged(CFNotificationCenterRef center, void *observer, CFNotificationName name,
                                       const void *object, CFDictionaryRef userInfo) {
    (void)center; (void)observer; (void)name; (void)object; (void)userInfo;
    migrateCapsLockSwitchPreferenceOnce();
}

static void scheduleWakeRechecks(void) {
    for (NSNumber *delayMs in @[@350, @1000]) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(delayMs.longLongValue * NSEC_PER_MSEC)),
                       dispatch_get_main_queue(), ^{
            if (readSessionLockState()) reconcile("wake-recheck");
        });
    }
}

static void migrateLiquidGlassDefaultOnce(void) {
    if (atLoginWindow()) return;
    if (![[NSFileManager defaultManager] fileExistsAtPath:@TOUCH_KEYBOARD_APP]) return;
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    id done = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR("LiquidGlassDefaultMigratedV1"), CFSTR(APP_ID)));
    if ([done isKindOfClass:[NSNumber class]] && [(NSNumber *)done boolValue]) return;
    if (!CFPreferencesAppValueIsForced(CFSTR(OPD2404_OSK_PREF_MODE), CFSTR(APP_ID))) {
        id cur = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR(OPD2404_OSK_PREF_MODE), CFSTR(APP_ID)));
        if (!cur || ([cur isKindOfClass:[NSString class]] && [(NSString *)cur isEqualToString:@"always"])) {
            CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_MODE), CFSTR("focus"), CFSTR(APP_ID));
            CFPreferencesAppSynchronize(CFSTR(APP_ID));
            gAlwaysSystemOsk = false;
        }
    }
    CFPreferencesSetAppValue(CFSTR("LiquidGlassDefaultMigratedV1"), kCFBooleanTrue, CFSTR(APP_ID));
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    note("已执行 Liquid Glass 默认按需触控键盘一次性迁移");
}

static void ensureTouchKeyboardAppLaunched(void) {
    if (atLoginWindow() || gLocked || gAlwaysSystemOsk) return;
    if (![[NSFileManager defaultManager] fileExistsAtPath:@TOUCH_KEYBOARD_APP]) return;
    NSArray<NSRunningApplication *> *running =
        [NSRunningApplication runningApplicationsWithBundleIdentifier:@TOUCH_KEYBOARD_ID];
    if (running.count) return;
    setTouchKeyboard(true);
    NSWorkspaceOpenConfiguration *how = [NSWorkspaceOpenConfiguration configuration];
    how.activates = NO;
    how.addsToRecentItems = NO;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    [NSWorkspace.sharedWorkspace openApplicationAtURL:[NSURL fileURLWithPath:@TOUCH_KEYBOARD_APP]
                                        configuration:how
                                    completionHandler:^(NSRunningApplication *app, NSError *err) {
                                        (void)app;
                                        (void)err;
                                        dispatch_semaphore_signal(sem);
                                    }];
    (void)dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1500 * NSEC_PER_MSEC)));
    for (int attempt = 0; attempt < 10; ++attempt) {
        NSArray<NSRunningApplication *> *launched =
            [NSRunningApplication runningApplicationsWithBundleIdentifier:@TOUCH_KEYBOARD_ID];
        if (launched.count && launched.firstObject.finishedLaunching) {
            usleep(120000);
            break;
        }
        usleep(50000);
    }
}

static void postPresentationCommand(uint64_t cmd) {
    int token = -1;
    if (notify_register_check(OPD2404_OSK_MODE_NOTIFY, &token) == NOTIFY_STATUS_OK && token >= 0) {
        notify_set_state(token, cmd);
        notify_post(OPD2404_OSK_MODE_NOTIFY);
        notify_cancel(token);
    } else {
        notify_post(OPD2404_OSK_MODE_NOTIFY);
    }
}

int main(int argc, char **argv) {
    @autoreleasepool {
        bool probe = false, once = false, toggle = false;
        const char *setModeArg = NULL;
        const char *presentArg = NULL;
        for (int i = 1; i < argc; ++i) {
            if (!strcmp(argv[i], "--stderr")) gStderr = true;
            else if (!strcmp(argv[i], "--probe")) probe = true;
            else if (!strcmp(argv[i], "--once")) once = true;
            else if (!strcmp(argv[i], "--toggle")) toggle = true;
            else if (!strcmp(argv[i], "--mode") && i + 1 < argc) setModeArg = argv[++i];
            else if (!strcmp(argv[i], "--present") && i + 1 < argc) presentArg = argv[++i];
            else return 2;
        }
        if (probe + once + toggle + (setModeArg != NULL) + (presentArg != NULL) > 1) return 2;
        gLog = os_log_create(APP_ID, "agent");

        if (setModeArg) {
            if (strcmp(setModeArg, "always") != 0 && strcmp(setModeArg, "focus") != 0 &&
                strcmp(setModeArg, "on-demand") != 0) {
                return 2;
            }
            writeModePref(opd2404_osk_parse_mode(setModeArg));
            return 0;
        }

        const bool ready = loadUa();
        gAlwaysSystemOsk = readAlwaysSystemPref();
        gSystemOskDesired = readSystemOskDesiredPref();
        readSessionLockState();

        if (presentArg) {
            uint64_t cmd = PAD_OSK_CMD_TOGGLE_PRESENTATION;
            if (!strcmp(presentArg, "docked")) {
                cmd = PAD_OSK_CMD_DOCKED;
                writeLayoutPref("docked");
            } else if (!strcmp(presentArg, "floating")) {
                cmd = PAD_OSK_CMD_FLOATING;
                writeLayoutPref("floating");
            } else if (!strcmp(presentArg, "layout")) cmd = PAD_OSK_CMD_TOGGLE_LAYOUT_STYLE;
            else if (!strcmp(presentArg, "toggle")) cmd = PAD_OSK_CMD_TOGGLE_PRESENTATION;
            else return 2;
            ensureTouchKeyboardAppLaunched();
            postPresentationCommand(cmd);
            return 0;
        }

        if (toggle) {
            if (!atLoginWindow() && !gLocked && !gAlwaysSystemOsk &&
                [[NSFileManager defaultManager] fileExistsAtPath:@TOUCH_KEYBOARD_APP]) {
                ensureTouchKeyboardAppLaunched();
                /* 仅通过单一 Darwin notify 通道发送，避免与分布式通知双重投递导致“刚弹出瞬间又关闭” */
                if (![NSRunningApplication runningApplicationsWithBundleIdentifier:@TOUCH_KEYBOARD_ID].count) return 1;
                return notify_post(OPD2404_TOUCH_KEYBOARD_TOGGLE_NOTIFY) == NOTIFY_STATUS_OK ? 0 : 1;
            }
            if (!ready) return 1;
            const bool hasPhysKbd = watchKeyboards() && (coverCount() > 0 || gExternalCount > 0);
            if (hasPhysKbd) return 0;
            const bool next = !gUa.isEnabled();
            if (!atLoginWindow() && !gLocked && gAlwaysSystemOsk) {
                writeSystemOskDesiredPref(next, true);
            }
            if (next && gUa.setControlType && !(gUa.switchControl && gUa.switchControl())) {
                gUa.setControlType(2);
            }
            gUa.setEnabled(next, false, true, true);
            if (next) ensureSystemVirtualKeyboardProcess();
            return 0;
        }

        if (!ready && !probe) return 1;
        if (!watchKeyboards()) return 1;

        if (probe) {
            const PadOskDualFacts f = currentFacts();
            const PadOskDualTarget t = opd2404_osk_dual_target_ex(f, gSystemOskDesired);
            printf("session=%s locked=%d covers=%u external=%u touch=%d always_sys=%d sys_desired=%d target_touch=%d target_sys=%d ua=%d running=%d\n",
                   atLoginWindow() ? "loginwindow" : "aqua", gLocked, coverCount(), gExternalCount,
                   (int)gTouchKeyboard, gAlwaysSystemOsk, gSystemOskDesired, (int)t.touch, (int)t.system,
                   ready ? (int)gUa.isEnabled() : -1,
                   (ready && gUa.isRunning) ? (int)gUa.isRunning() : -1);
            return ready ? 0 : 1;
        }

        gRunning = true;
        if (once) {
            reconcile("once");
            return 0;
        }

        CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), NULL, uaChanged, UA_CHANGED,
                                        NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
        CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), NULL, lockChanged, SCREEN_LOCKED,
                                        NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
        CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), NULL, lockChanged, SCREEN_UNLOCKED,
                                        NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
        CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), NULL, lockChanged, SCREENSAVER_STARTED,
                                        NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
        CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), NULL, lockChanged, SCREENSAVER_STOPPED,
                                        NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
        CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), NULL, enabledInputSourcesChanged,
                                        kTISNotifyEnabledKeyboardInputSourcesChanged, NULL,
                                        CFNotificationSuspensionBehaviorDeliverImmediately);
        NSNotificationCenter *ws = NSWorkspace.sharedWorkspace.notificationCenter;
        NSOperationQueue *mainQueue = NSOperationQueue.mainQueue;
        [ws addObserverForName:NSWorkspaceScreensDidSleepNotification object:nil queue:mainQueue
                    usingBlock:^(NSNotification *noteObj) {
            (void)noteObj;
            gScreenAsleep = true;
            reconcile("screens-did-sleep");
        }];
        [ws addObserverForName:NSWorkspaceWillSleepNotification object:nil queue:mainQueue
                    usingBlock:^(NSNotification *noteObj) {
            (void)noteObj;
            gScreenAsleep = true;
            reconcile("will-sleep");
        }];
        [ws addObserverForName:NSWorkspaceScreensDidWakeNotification object:nil queue:mainQueue
                    usingBlock:^(NSNotification *noteObj) {
            (void)noteObj;
            gScreenAsleep = false;
            readSessionLockState();
            reconcile("screens-did-wake");
            scheduleWakeRechecks();
        }];
        [ws addObserverForName:NSWorkspaceDidWakeNotification object:nil queue:mainQueue
                    usingBlock:^(NSNotification *noteObj) {
            (void)noteObj;
            gScreenAsleep = false;
            readSessionLockState();
            reconcile("did-wake");
            scheduleWakeRechecks();
        }];
        [ws addObserverForName:NSWorkspaceSessionDidResignActiveNotification object:nil queue:mainQueue
                    usingBlock:^(NSNotification *noteObj) {
            (void)noteObj;
            gSessionInactive = true;
            readSessionLockState();
            reconcile("session-resigned");
        }];
        [ws addObserverForName:NSWorkspaceSessionDidBecomeActiveNotification object:nil queue:mainQueue
                    usingBlock:^(NSNotification *noteObj) {
            (void)noteObj;
            gSessionInactive = false;
            readSessionLockState();
            reconcile("session-active");
        }];
        gLockPollTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        if (gLockPollTimer) {
            dispatch_source_set_timer(gLockPollTimer,
                                      dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1500 * NSEC_PER_MSEC)),
                                      (uint64_t)(1500 * NSEC_PER_MSEC),
                                      (uint64_t)(300 * NSEC_PER_MSEC));
            dispatch_source_set_event_handler(gLockPollTimer, ^{
                if (readSessionLockState()) reconcile("lock-poll");
            });
            dispatch_activate(gLockPollTimer);
        }
        notify_register_dispatch(OPD2404_OSK_NOTIFY_PREFS, &gPrefsNotifyToken, dispatch_get_main_queue(), ^(int token) {
            (void)token;
            gAlwaysSystemOsk = readAlwaysSystemPref();
            gSystemOskDesired = readSystemOskDesiredPref();
            reconcile("prefs-changed");
        });
        notify_register_check(TOUCH_KEYBOARD_INHIBIT_NOTIFY, &gInhibitNotifyToken);
        migrateCapsLockSwitchPreferenceOnce();
        migrateLiquidGlassDefaultOnce();
        readSessionLockState();
        reconcile("startup");
        CFRunLoopRun();
    }
    return 0;
}
