// SPDX-License-Identifier: BSD-2-Clause-Patent
// 一加平板 Pro（OPD2404 / 3000×2120 144Hz）Liquid Glass 三形态多点虚拟键盘主控（IMK Palette + 非激活悬浮面板）。
// 支持：横屏停靠（Comfort / Pro）、悬浮迷你（334×334 自由拖拽、磁吸贴边、拖入底中回坞、焦点避让）、竖屏底部全宽，
// 144 Hz 弹簧形变动画、6KRO Rollover、Key Flicks、空格 2D 光标触控板、6 上下文智能顶栏与离线 QuickType。
// 严格遵守视觉红线：100% 原生 SF Symbols，零 Emoji。
#import <AppKit/AppKit.h>
#import <Carbon/Carbon.h>
#import <CoreGraphics/CoreGraphics.h>
#import <InputMethodKit/InputMethodKit.h>
#import <QuartzCore/QuartzCore.h>
#include <notify.h>
#include <unistd.h>
#include <cmath>
#include <string>
#include <vector>

#include "../OskPolicy.h"
#include "../engine/PadKbdEngine.h"
#include "../engine/PadKbdGeometry.h"
#include "../engine/PadKbdLayout.h"
#include "../engine/PadKbdQuickType.h"
#import "PadFocusMonitor.h"
#import "PadHidInjector.h"
#import "PadLiquidGlass.h"
#import "PadMultiTouchView.h"
#import "PadTopBarView.h"

#ifndef TOUCH_KEYBOARD_ID
#define TOUCH_KEYBOARD_ID "org.opd2404.inputmethod.touchkeyboard"
#endif
#ifndef TOUCH_KEYBOARD_PRODUCT
#define TOUCH_KEYBOARD_PRODUCT "PadTouchKeyboard"
#endif
#ifndef TOUCH_KEYBOARD_INHIBIT_NOTIFICATION
#define TOUCH_KEYBOARD_INHIBIT_NOTIFICATION "org.opd2404.touchkeyboard.inhibit"
#endif
#define OPD2404_OSK_PREFS_DOMAIN_STR "org.opd2404.osk"
#define OPD2404_LEGACY_COMPANION_DOMAIN_STR "org.opd2404.companion"

using namespace pad::osk;

namespace {

static NSScreen *resolveBuiltinScreen(void) {
    for (NSScreen *s in NSScreen.screens) {
        NSNumber *num = s.deviceDescription[@"NSScreenNumber"];
        if (num && CGDisplayIsBuiltin(num.unsignedIntValue)) return s;
    }
    return NSScreen.mainScreen ?: NSScreen.screens.firstObject;
}

static pad::osk::Rect rectFromNSRect(NSRect r) {
    return {r.origin.x, r.origin.y, r.size.width, r.size.height};
}

static NSRect nsRectFromRect(const pad::osk::Rect &r) {
    return NSMakeRect(r.x, r.y, r.width, r.height);
}

static BOOL isSystemDarkAppearance(void) {
    NSAppearance *app = NSApp.effectiveAppearance ?: [NSAppearance currentDrawingAppearance];
    NSAppearanceName best = [app bestMatchFromAppearancesWithNames:@[NSAppearanceNameDarkAqua, NSAppearanceNameAqua]];
    return [best isEqualToString:NSAppearanceNameDarkAqua];
}

static BOOL queryNativeLockScreen(BOOL *outLocked) {
    NSDictionary *session = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    if (![session isKindOfClass:[NSDictionary class]]) return NO;
    BOOL locked = [session[@"CGSSessionScreenIsLocked"] boolValue];
    if (!locked) {
        NSNumber *onConsole = session[(__bridge NSString *)kCGSessionOnConsoleKey];
        if (onConsole != nil && !onConsole.boolValue) locked = YES;
    }
    if (!locked) {
        NSNumber *loginDone = session[(__bridge NSString *)kCGSessionLoginDoneKey];
        if (loginDone != nil && !loginDone.boolValue) locked = YES;
    }
    if (outLocked) *outLocked = locked;
    return YES;
}

}  // namespace

@class PadTouchKeyboardCoordinator;
static PadTouchKeyboardCoordinator *gCoordinator = nil;

#pragma mark - IMKInputController（零 TCC 原生唤起入口）

@interface TouchKeyboardController : IMKInputController
@end

@interface PadTouchKeyboardCoordinator : NSObject <
    PadMultiTouchViewDelegate,
    PadTopBarViewDelegate,
    PadFocusMonitorDelegate
>
- (void)imkEnter:(id)controller client:(id<IMKTextInput>)client;
- (void)imkLeave:(id)controller;
- (void)toggleVisibility;
@end

@implementation TouchKeyboardController

- (void)activateServer:(id)sender {
    [gCoordinator imkEnter:self client:sender];
}

- (void)deactivateServer:(id)sender {
    (void)sender;
    [gCoordinator imkLeave:self];
}

@end

#pragma mark - 主控协调器

@implementation PadTouchKeyboardCoordinator {
    IMKServer *_imkServer;
    PadHidInjector *_hid;
    PadFocusMonitor *_focus;

    PadNonActivatingPanel *_panel;
    PadLiquidGlassBackdropView *_backdrop;
    PadTopBarView *_topBar;
    PadMultiTouchView *_keyView;

    PadKeyCalloutPanel *_callout;
    PadVariantsPopoverPanel *_variantsPanel;
    PadModeMenuPanel *_modeMenu;

    // 形态与状态
    PresentationMode _preferredMode;
    PresentationMode _effectiveMode;
    LandscapeStyle _landscapeStyle;
    InputContextKind _contextKind;
    NSRect _floatingFrame;
    BOOL _hasUserFloatingOrigin;
    NSRect _focusedFrameInScreen;
    BOOL _restoreVisibleOnLaunch;
    BOOL _pendingLaunchRestore;
    BOOL _userPinnedVisible;

    BOOL _shown;
    int _visibleToken;
    BOOL _locked;
    BOOL _inhibitedByOskAgent;
    BOOL _inhibitedByExternalKbd;
    BOOL _manualForceShow;
    CFTimeInterval _lastManualShowSec;
    CFTimeInterval _lastManualDismissSec;
    BOOL _isDark;
    __weak id _activeImkController;

    // 144 Hz 弹簧形变动画状态（0.0 = Floating, 1.0 = Docked）
    BOOL _animatingMorph;
    BOOL _pinchingMorph;
    double _morphProgress;
    double _morphVelocity;
    double _morphTarget;
    pad::osk::Rect _morphFloatingStart;
    pad::osk::Rect _morphDockedEnd;
    NSRect _morphScreenRect;
    CFTimeInterval _lastAnimTimestamp;
    CADisplayLink *_displayLink;
    dispatch_source_t _fallbackTimer;

    // Darwin notify tokens
    int _toggleToken;
    int _inhibitToken;
    int _modeToken;
    int _rotatedToken;
}

- (instancetype)init {
    self = [super init];
    if (!self) return nil;

    _visibleToken = -1;
    if (notify_register_check(OPD2404_TOUCH_KEYBOARD_VISIBLE_NOTIFY, &_visibleToken) == NOTIFY_STATUS_OK) {
        notify_set_state(_visibleToken, (uint64_t)getpid() << 1);
    }
    _toggleToken = -1;
    _inhibitToken = -1;
    _modeToken = -1;
    _rotatedToken = -1;

    _preferredMode = PresentationMode::Docked;
    _effectiveMode = PresentationMode::Docked;
    _landscapeStyle = LandscapeStyle::Comfort;
    _contextKind = InputContextKind::Normal;
    _isDark = isSystemDarkAppearance();
    _morphProgress = 1.0;
    [self loadPersistedSettings];

    _imkServer = [[IMKServer alloc] initWithName:@TOUCH_KEYBOARD_ID "_Connection"
                                bundleIdentifier:@TOUCH_KEYBOARD_ID];
    if (!_imkServer) {
        NSLog(@"PadTouchKeyboard: IMKServer 初始化失败");
        exit(1);
    }

    _hid = [PadHidInjector new];
    if (![_hid start]) {
        NSLog(@"PadTouchKeyboard: 虚拟 HID 设备启动失败");
        exit(1);
    }

    __weak __typeof__(self) weakSelf = self;
    _hid.onCapsLockChanged = ^(BOOL lit) {
        __strong __typeof__(weakSelf) strong = weakSelf;
        if (!strong) return;
        strong->_keyView.capsLockOn = lit;
    };
    _hid.onExternalKeyboardChanged = ^(BOOL connected) {
        __strong __typeof__(weakSelf) strong = weakSelf;
        if (!strong) return;
        strong->_inhibitedByExternalKbd = connected;
        if (connected) {
            strong->_manualForceShow = NO;
            [strong hidePanelAnimated:NO];
        } else {
            [strong tryRestorePinnedOrLaunchVisible];
            [strong->_focus refreshContextAsync];
        }
    };
    _inhibitedByExternalKbd = _hid.hasExternalHardwareKeyboard;
    {
        BOOL initLocked = NO;
        if (queryNativeLockScreen(&initLocked)) {
            _locked = initLocked;
        }
    }

    [self setupPanels];
    [self setupFocusMonitor];
    [self setupObservers];
    [self syncAppearanceAndInputSource];
    [self layoutForCurrentModeAnimated:NO];
    if (_pendingLaunchRestore) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(250 * NSEC_PER_MSEC)),
                       dispatch_get_main_queue(), ^{
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong) return;
            [strong tryRestorePinnedOrLaunchVisible];
        });
    }
    return self;
}

- (void)tryRestorePinnedOrLaunchVisible {
    if ((!_pendingLaunchRestore && !_userPinnedVisible) || ![self canShowNow]) return;
    _pendingLaunchRestore = NO;
    _userPinnedVisible = YES;
    _manualForceShow = YES;
    _lastManualShowSec = CACurrentMediaTime();
    if (!_shown) {
        [self showPanelAnimated:NO];
    }
}

#pragma mark - 偏好跨重启持久化

- (void)loadPersistedSettings {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    id rawLayout = CFBridgingRelease(CFPreferencesCopyAppValue(
        CFSTR(OPD2404_OSK_PREF_LAYOUT), CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR)));
    NSString *layoutStr = [rawLayout isKindOfClass:[NSString class]] ? (NSString *)rawLayout : nil;
    if (!layoutStr.length) {
        for (NSString *legacyDomain in @[@OPD2404_LEGACY_COMPANION_DOMAIN_STR, @"pad-companion"]) {
            CFStringRef domRef = (__bridge CFStringRef)legacyDomain;
            CFPreferencesAppSynchronize(domRef);
            id legacyLayout = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR("OskPreferredLayout"), domRef));
            if ([legacyLayout isKindOfClass:[NSString class]] && ((NSString *)legacyLayout).length > 0) {
                layoutStr = (NSString *)legacyLayout;
                const char *migrated = opd2404_osk_normalize_layout(layoutStr.UTF8String);
                CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_LAYOUT),
                                         strcmp(migrated, "floating") == 0 ? CFSTR("floating") : CFSTR("docked"),
                                         CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
                CFPreferencesAppSynchronize(CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
                break;
            }
        }
    }
    const char *normLayout = opd2404_osk_normalize_layout(layoutStr.UTF8String);
    _preferredMode = (strcmp(normLayout, "floating") == 0) ? PresentationMode::Floating : PresentationMode::Docked;
    _effectiveMode = _preferredMode;

    id rawStyle = CFBridgingRelease(CFPreferencesCopyAppValue(
        CFSTR(OPD2404_OSK_PREF_STYLE), CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR)));
    NSString *styleStr = [rawStyle isKindOfClass:[NSString class]] ? (NSString *)rawStyle : nil;
    const char *normStyle = opd2404_osk_normalize_style(styleStr.UTF8String);
    _landscapeStyle = (strcmp(normStyle, "pro") == 0) ? LandscapeStyle::Pro : LandscapeStyle::Comfort;

    Boolean hasFloatValid = false;
    Boolean hasFloat = CFPreferencesGetAppBooleanValue(
        CFSTR(OPD2404_OSK_PREF_HAS_FLOAT_POS), CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR), &hasFloatValid);
    if (hasFloatValid && hasFloat) {
        id rx = CFBridgingRelease(CFPreferencesCopyAppValue(
            CFSTR(OPD2404_OSK_PREF_FLOAT_X), CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR)));
        id ry = CFBridgingRelease(CFPreferencesCopyAppValue(
            CFSTR(OPD2404_OSK_PREF_FLOAT_Y), CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR)));
        if ([rx isKindOfClass:[NSNumber class]] && [ry isKindOfClass:[NSNumber class]]) {
            const double fx = [(NSNumber *)rx doubleValue];
            const double fy = [(NSNumber *)ry doubleValue];
            if (std::isfinite(fx) && std::isfinite(fy)) {
                NSScreen *scr = resolveBuiltinScreen();
                const pad::osk::Rect scrRect = scr ? rectFromNSRect(scr.frame) : pad::osk::Rect{0, 0, 1500, 1060};
                const pad::osk::Size flSz = Geometry::floatingSize(scrRect);
                const pad::osk::Rect candidate = {fx, fy, flSz.width, flSz.height};
                if (Geometry::isValidFloatingFrame(candidate, scrRect)) {
                    _floatingFrame = nsRectFromRect(candidate);
                    _hasUserFloatingOrigin = YES;
                }
            }
        }
    }

    Boolean visValid = false;
    Boolean restoreVis = CFPreferencesGetAppBooleanValue(
        CFSTR(OPD2404_OSK_PREF_TOUCH_VISIBLE), CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR), &visValid);
    _restoreVisibleOnLaunch = (visValid && restoreVis) ? YES : NO;
    _pendingLaunchRestore = _restoreVisibleOnLaunch;
}

- (void)savePersistedSettingsPostNotify:(BOOL)postNotify {
    CFStringRef layoutVal = (_preferredMode == PresentationMode::Floating) ? CFSTR("floating") : CFSTR("docked");
    CFStringRef styleVal = (_landscapeStyle == LandscapeStyle::Pro) ? CFSTR("pro") : CFSTR("comfort");
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_LAYOUT), layoutVal, CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_STYLE), styleVal, CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_HAS_FLOAT_POS),
                             _hasUserFloatingOrigin ? kCFBooleanTrue : kCFBooleanFalse,
                             CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    if (_hasUserFloatingOrigin && std::isfinite(_floatingFrame.origin.x) && std::isfinite(_floatingFrame.origin.y)) {
        CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_FLOAT_X),
                                 (__bridge CFNumberRef)@((double)_floatingFrame.origin.x),
                                 CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
        CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_FLOAT_Y),
                                 (__bridge CFNumberRef)@((double)_floatingFrame.origin.y),
                                 CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    }
    CFPreferencesAppSynchronize(CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    if (postNotify) notify_post(OPD2404_OSK_NOTIFY_PREFS);
}

- (void)savePersistedRestoreVisible:(BOOL)visible {
    _restoreVisibleOnLaunch = visible;
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_TOUCH_VISIBLE),
                             visible ? kCFBooleanTrue : kCFBooleanFalse,
                             CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
    CFPreferencesAppSynchronize(CFSTR(OPD2404_OSK_PREFS_DOMAIN_STR));
}

- (void)handleWillPowerOff {
    /* 仅落盘最新形态/风格/坐标；不以可能被菜单栏点击暂时收起的瞬时 _shown 覆盖用户显式开关偏好 */
    [self savePersistedSettingsPostNotify:NO];
}

- (void)dealloc {
    [self stopMorphAnimator];
    [_focus stop];
    [_hid stop];
    if (_visibleToken >= 0) {
        notify_set_state(_visibleToken, 0);
        notify_cancel(_visibleToken);
    }
    if (_toggleToken >= 0) notify_cancel(_toggleToken);
    if (_inhibitToken >= 0) notify_cancel(_inhibitToken);
    if (_modeToken >= 0) notify_cancel(_modeToken);
    if (_rotatedToken >= 0) notify_cancel(_rotatedToken);
}

#pragma mark - 界面初始化

- (void)setupPanels {
    NSScreen *scr = resolveBuiltinScreen();
    const pad::osk::Rect scrRect = scr ? rectFromNSRect(scr.frame) : pad::osk::Rect{0, 0, 1500, 1060};
    const pad::osk::Rect initDocked = Geometry::dockedRect(scrRect);

    _panel = [[PadNonActivatingPanel alloc] initWithContentRect:nsRectFromRect(initDocked)
                                                      styleMask:0
                                                        backing:NSBackingStoreBuffered
                                                          defer:NO];

    _backdrop = [[PadLiquidGlassBackdropView alloc] initWithFrame:NSMakeRect(0, 0, initDocked.width, initDocked.height)];
    _backdrop.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    _panel.contentView = _backdrop;

    _topBar = [[PadTopBarView alloc] initWithFrame:NSMakeRect(0, initDocked.height - Geometry::kDockedTopBarH,
                                                              initDocked.width, Geometry::kDockedTopBarH)];
    _topBar.delegate = self;
    [_backdrop addContentSubview:_topBar];

    _keyView = [[PadMultiTouchView alloc] initWithFrame:NSMakeRect(0, 0, initDocked.width,
                                                                   initDocked.height - Geometry::kDockedTopBarH)];
    _keyView.delegate = self;
    [_backdrop addContentSubview:_keyView];

    _callout = [PadKeyCalloutPanel new];
    _variantsPanel = [PadVariantsPopoverPanel new];
    _modeMenu = [PadModeMenuPanel new];

    __weak __typeof__(self) weakSelf = self;
    _modeMenu.onChoosePresentation = ^(PresentationMode mode) {
        [weakSelf switchPresentationTo:mode animated:YES];
    };
    _modeMenu.onToggleLandscapeStyle = ^{
        [weakSelf toggleLandscapeStyle];
    };
    _modeMenu.onDismissKeyboard = ^{
        [weakSelf manualDismiss];
    };
}

- (void)setupFocusMonitor {
    _focus = [PadFocusMonitor new];
    _focus.delegate = self;
    [_focus start];
}

- (void)setupObservers {
    NSNotificationCenter *nc = NSNotificationCenter.defaultCenter;
    [nc addObserver:self selector:@selector(handleScreenChanged)
               name:NSApplicationDidChangeScreenParametersNotification object:nil];

    NSNotificationCenter *ws = NSWorkspace.sharedWorkspace.notificationCenter;
    [ws addObserver:self selector:@selector(handleSleepOrResign) name:NSWorkspaceWillSleepNotification object:nil];
    [ws addObserver:self selector:@selector(handleSleepOrResign) name:NSWorkspaceSessionDidResignActiveNotification object:nil];
    [ws addObserver:self selector:@selector(handleWillPowerOff) name:NSWorkspaceWillPowerOffNotification object:nil];
    [ws addObserver:self selector:@selector(syncLockState) name:NSWorkspaceScreensDidWakeNotification object:nil];
    [ws addObserver:self selector:@selector(syncLockState) name:NSWorkspaceDidWakeNotification object:nil];
    [ws addObserver:self selector:@selector(syncLockState) name:NSWorkspaceSessionDidBecomeActiveNotification object:nil];

    NSDistributedNotificationCenter *dnc = NSDistributedNotificationCenter.defaultCenter;
    [dnc addObserver:self selector:@selector(handleInputSourceChanged)
                name:(__bridge NSString *)kTISNotifySelectedKeyboardInputSourceChanged
              object:nil
  suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    [dnc addObserver:self selector:@selector(handleScreenLocked)
                name:@"com.apple.screenIsLocked"
              object:nil
  suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    [dnc addObserver:self selector:@selector(handleScreenUnlocked)
                name:@"com.apple.screenIsUnlocked"
              object:nil
  suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    [dnc addObserver:self selector:@selector(handleAppearanceChanged)
                name:@"AppleInterfaceThemeChangedNotification"
              object:nil
  suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    [dnc addObserver:self selector:@selector(handleScreenChanged)
                name:@OPD2404_ROTATED_DID_CHANGE_NOTIFY
              object:nil
  suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    [dnc addObserver:self selector:@selector(handleDistributedModeNotification:)
                name:@OPD2404_OSK_MODE_NOTIFY
              object:nil
  suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];

    __weak __typeof__(self) weakSelf = self;
    notify_register_dispatch(OPD2404_TOUCH_KEYBOARD_TOGGLE_NOTIFY, &_toggleToken, dispatch_get_main_queue(), ^(int token) {
        (void)token;
        [weakSelf toggleVisibility];
    });
    notify_register_dispatch(TOUCH_KEYBOARD_INHIBIT_NOTIFICATION, &_inhibitToken, dispatch_get_main_queue(), ^(int token) {
        uint64_t val = 0;
        if (notify_get_state(token, &val) == NOTIFY_STATUS_OK) {
            [weakSelf applyAgentInhibit:(val != 0)];
        }
    });
    {
        uint64_t val = 0;
        if (_inhibitToken >= 0 && notify_get_state(_inhibitToken, &val) == NOTIFY_STATUS_OK) {
            _inhibitedByOskAgent = (val != 0);
        }
    }
    notify_register_dispatch(OPD2404_ROTATED_DID_CHANGE_NOTIFY, &_rotatedToken, dispatch_get_main_queue(), ^(int token) {
        (void)token;
        [weakSelf handleScreenChanged];
    });
    notify_register_dispatch(OPD2404_OSK_MODE_NOTIFY, &_modeToken, dispatch_get_main_queue(), ^(int token) {
        uint64_t cmd = 0;
        if (notify_get_state(token, &cmd) != NOTIFY_STATUS_OK) {
            cmd = PAD_OSK_CMD_TOGGLE_PRESENTATION;
        }
        [weakSelf handleRemoteModeCommand:cmd];
    });
}

#pragma mark - 外部通知与形态切换

- (void)handleDistributedModeNotification:(NSNotification *)note {
    NSString *modeKey = nil;
    id raw = note.userInfo[@"mode"];
    if ([raw isKindOfClass:[NSString class]]) {
        modeKey = (NSString *)raw;
    } else if ([note.object isKindOfClass:[NSString class]]) {
        modeKey = (NSString *)note.object;
    }
    if (!modeKey.length) return;
    if ([modeKey isEqualToString:@"floating"]) {
        [self handleRemoteModeCommand:PAD_OSK_CMD_FLOATING];
    } else if ([modeKey isEqualToString:@"reset"]) {
        [self resetKeyboardGeometry];
    } else if ([modeKey isEqualToString:@"docked"] || [modeKey isEqualToString:@"portrait"]) {
        [self handleRemoteModeCommand:PAD_OSK_CMD_DOCKED];
    } else if ([modeKey isEqualToString:@"layout"]) {
        [self handleRemoteModeCommand:PAD_OSK_CMD_TOGGLE_LAYOUT_STYLE];
    } else if ([modeKey isEqualToString:@"toggle"]) {
        [self handleRemoteModeCommand:PAD_OSK_CMD_TOGGLE_PRESENTATION];
    }
}

- (void)handleRemoteModeCommand:(uint64_t)cmd {
    switch (cmd) {
        case PAD_OSK_CMD_DOCKED:
            [self stopMorphAnimator];
            [self switchPresentationTo:PresentationMode::Docked animated:NO postNotify:NO];
            if (!_shown && [self canShowNow]) {
                _manualForceShow = YES;
                _lastManualShowSec = CACurrentMediaTime();
                [self showPanelAnimated:YES];
            }
            break;
        case PAD_OSK_CMD_FLOATING:
            [self switchPresentationTo:PresentationMode::Floating animated:YES postNotify:NO];
            if (!_shown && [self canShowNow]) {
                _manualForceShow = YES;
                _lastManualShowSec = CACurrentMediaTime();
                [self showPanelAnimated:YES];
            }
            break;
        case PAD_OSK_CMD_TOGGLE_LAYOUT_STYLE:
            [self toggleLandscapeStyle];
            if (!_shown && [self canShowNow]) {
                _manualForceShow = YES;
                _lastManualShowSec = CACurrentMediaTime();
                [self showPanelAnimated:YES];
            }
            break;
        case PAD_OSK_CMD_TOGGLE_VISIBILITY:
            [self toggleVisibility];
            break;
        case PAD_OSK_CMD_TOGGLE_PRESENTATION:
        default: {
            const PresentationMode next = (_preferredMode == PresentationMode::Floating)
                ? PresentationMode::Docked
                : PresentationMode::Floating;
            [self switchPresentationTo:next animated:YES postNotify:YES];
            if (!_shown && [self canShowNow]) {
                _manualForceShow = YES;
                _lastManualShowSec = CACurrentMediaTime();
                [self showPanelAnimated:YES];
            }
            break;
        }
    }
}

- (void)applyAgentInhibit:(BOOL)inhibited {
    if (_inhibitedByOskAgent == inhibited) return;
    _inhibitedByOskAgent = inhibited;
    if (inhibited) {
        _manualForceShow = NO;
        [self hidePanelAnimated:NO];
    } else {
        [self tryRestorePinnedOrLaunchVisible];
        [_focus refreshContextAsync];
    }
}

- (BOOL)needsGeometrySelfHeal {
    if (_animatingMorph || _pinchingMorph) return YES;
    if (!_panel) return NO;
    NSScreen *scr = resolveBuiltinScreen();
    if (!scr) return NO;
    const pad::osk::Rect scrRect = rectFromNSRect(scr.frame);
    const pad::osk::Rect curRect = rectFromNSRect(_panel.frame);
    return (_effectiveMode == PresentationMode::Floating)
        ? !Geometry::isValidFloatingFrame(curRect, scrRect)
        : !Geometry::isValidDockedFrame(curRect, scrRect);
}

- (void)resetKeyboardGeometry {
    _pinchingMorph = NO;
    [self stopMorphAnimator];
    [_keyView resetAllTouches];
    [_hid releaseAllKeys];
    _hasUserFloatingOrigin = NO;
    _floatingFrame = NSZeroRect;
    _preferredMode = PresentationMode::Docked;
    [self savePersistedSettingsPostNotify:YES];
    [self layoutForCurrentModeAnimated:NO];
}

- (void)handleScreenChanged {
    _pinchingMorph = NO;
    [self stopMorphAnimator];
    [_keyView resetAllTouches];
    [_hid releaseAllKeys];
    NSScreen *scr = resolveBuiltinScreen();
    if (scr && _hasUserFloatingOrigin) {
        const pad::osk::Rect scrRect = rectFromNSRect(scr.frame);
        if (!Geometry::isValidFloatingFrame(rectFromNSRect(_floatingFrame), scrRect)) {
            _hasUserFloatingOrigin = NO;
            _floatingFrame = NSZeroRect;
        }
    }
    [self layoutForCurrentModeAnimated:NO];
}

- (void)handleSleepOrResign {
    const BOOL needHeal = [self needsGeometrySelfHeal];
    _pinchingMorph = NO;
    [self stopMorphAnimator];
    [_keyView resetAllTouches];
    [_hid releaseAllKeys];
    [_callout hide];
    [_variantsPanel hide];
    [_modeMenu hide];
    if (needHeal) {
        [self layoutForCurrentModeAnimated:NO];
    }
}

- (void)handleScreenLocked {
    _locked = YES;
    _manualForceShow = NO;
    [self handleSleepOrResign];
    [self hidePanelAnimated:NO];
}

- (void)handleScreenUnlocked {
    _locked = NO;
    [self tryRestorePinnedOrLaunchVisible];
    [_focus refreshContextAsync];
}

- (void)syncLockState {
    BOOL nowLocked = NO;
    if (!queryNativeLockScreen(&nowLocked)) return;
    if (nowLocked == _locked) return;
    _locked = nowLocked;
    if (_locked) {
        _manualForceShow = NO;
        [self handleSleepOrResign];
        [self hidePanelAnimated:NO];
    } else {
        [self tryRestorePinnedOrLaunchVisible];
        [_focus refreshContextAsync];
    }
}

- (void)handleAppearanceChanged {
    _isDark = isSystemDarkAppearance();
    [self syncAppearanceAndInputSource];
}

- (void)handleInputSourceChanged {
    [self clearQuickTypeContext];
    [self syncAppearanceAndInputSource];
    [_focus refreshContextAsync];
}

- (void)clearQuickTypeContext {
    [_keyView clearEngineBuffer];
    [_topBar setQuickTypeCandidates:{}];
}

- (void)syncAppearanceAndInputSource {
    const BOOL zh = [_hid isChineseInputSourceActive];
    NSString *imeName = [_hid currentInputSourceName];
    _topBar.isDarkAppearance = _isDark;
    _topBar.imeBadgeLabel = imeName;
    _keyView.isDarkAppearance = _isDark;
    _keyView.isChineseActive = zh;
    const BOOL isFloating = (_effectiveMode == PresentationMode::Floating);
    [_backdrop configureDark:_isDark
                    floating:isFloating
                cornerRadius:isFloating ? Geometry::kFloatingCornerRadius : Geometry::kDockedCornerRadius];
}

- (void)switchPresentationTo:(PresentationMode)target animated:(BOOL)animated {
    [self switchPresentationTo:target animated:animated postNotify:YES];
}

- (void)switchPresentationTo:(PresentationMode)target animated:(BOOL)animated postNotify:(BOOL)postNotify {
    const BOOL changed = (_preferredMode != target);
    _preferredMode = target;
    if (changed || postNotify) {
        [self savePersistedSettingsPostNotify:postNotify];
    }
    NSScreen *scr = resolveBuiltinScreen();
    const pad::osk::Rect scrRect = scr ? rectFromNSRect(scr.frame) : pad::osk::Rect{0, 0, 1500, 1060};
    const PresentationMode nextEff = Geometry::resolveEffectiveMode(_preferredMode, scrRect);
    if (!animated || !_shown || nextEff == _effectiveMode) {
        _effectiveMode = nextEff;
        [self layoutForCurrentModeAnimated:NO];
        return;
    }

    const pad::osk::Rect dockedR = Geometry::dockedRect(scrRect);
    const pad::osk::Size flSz = Geometry::floatingSize(scrRect);
    pad::osk::Rect flR = rectFromNSRect(_floatingFrame);
    if (!_hasUserFloatingOrigin || !Geometry::isValidFloatingFrame(flR, scrRect)) {
        const pad::osk::Rect vis = scr ? rectFromNSRect(scr.visibleFrame) : scrRect;
        const pad::osk::Point orig = Geometry::planFloatingOriginAvoidFocus(
            rectFromNSRect(_focusedFrameInScreen), flSz, vis);
        flR = {orig.x, orig.y, flSz.width, flSz.height};
        _floatingFrame = nsRectFromRect(flR);
        _hasUserFloatingOrigin = NO;
    }

    _morphFloatingStart = flR;
    _morphDockedEnd = dockedR;
    _morphProgress = (_effectiveMode == PresentationMode::Floating) ? 0.0 : 1.0;
    _morphTarget = (nextEff == PresentationMode::Floating) ? 0.0 : 1.0;
    _morphVelocity = 0.0;
    _effectiveMode = nextEff;
    [self startMorphAnimator];
}

- (void)toggleLandscapeStyle {
    _landscapeStyle = (_landscapeStyle == LandscapeStyle::Pro) ? LandscapeStyle::Comfort : LandscapeStyle::Pro;
    _topBar.landscapeStyle = _landscapeStyle;
    _keyView.landscapeStyle = _landscapeStyle;
    [self savePersistedSettingsPostNotify:YES];
    [_keyView rebuildKeyplane];
}

- (void)layoutForCurrentModeAnimated:(BOOL)animated {
    (void)animated;
    _pinchingMorph = NO;
    [self stopMorphAnimator];
    NSScreen *scr = resolveBuiltinScreen();
    if (!scr) return;
    const pad::osk::Rect scrRect = rectFromNSRect(scr.frame);
    const pad::osk::Rect visRect = rectFromNSRect(scr.visibleFrame);
    _effectiveMode = Geometry::resolveEffectiveMode(_preferredMode, scrRect);

    pad::osk::Rect targetFrame;
    CGFloat cornerRadius;
    if (_effectiveMode == PresentationMode::Floating) {
        const pad::osk::Size flSz = Geometry::floatingSize(scrRect);
        const pad::osk::Rect curFl = rectFromNSRect(_floatingFrame);
        if (!_hasUserFloatingOrigin || !Geometry::isValidFloatingFrame(curFl, scrRect)) {
            const pad::osk::Point orig = Geometry::planFloatingOriginAvoidFocus(
                rectFromNSRect(_focusedFrameInScreen), flSz, visRect);
            targetFrame = {orig.x, orig.y, flSz.width, flSz.height};
            _hasUserFloatingOrigin = NO;
        } else {
            targetFrame = Geometry::clampAndSnapFloating(
                {curFl.x, curFl.y, flSz.width, flSz.height}, scrRect, true);
        }
        _floatingFrame = nsRectFromRect(targetFrame);
        cornerRadius = Geometry::kFloatingCornerRadius;
        _morphProgress = 0.0;
    } else {
        targetFrame = Geometry::dockedRect(scrRect);
        cornerRadius = Geometry::kDockedCornerRadius;
        _morphProgress = 1.0;
    }

    targetFrame = Geometry::sanitizeFrameForMode(_effectiveMode, targetFrame, scrRect);
    [self applyPanelFrame:targetFrame cornerRadius:cornerRadius];
}

- (void)applyPanelFrame:(const pad::osk::Rect &)frame cornerRadius:(CGFloat)cornerRadius {
    [_panel setFrame:nsRectFromRect(frame) display:YES];
    const BOOL isFloating = (_effectiveMode == PresentationMode::Floating);
    [_backdrop configureDark:_isDark floating:isFloating cornerRadius:cornerRadius];

    // AppKit NSView 默认 bottom-left 原点：顶栏位于面板顶部，键面位于其下方
    const CGFloat topH = isFloating
        ? std::round(Geometry::kFloatingTopBarH * (frame.height / Geometry::kFloatingSide))
        : std::round(std::min(Geometry::kDockedTopBarH, frame.height * 0.22));
    const CGFloat keysH = MAX(10.0, frame.height - topH);

    _topBar.frame = NSMakeRect(0, keysH, frame.width, topH);
    _keyView.frame = NSMakeRect(0, 0, frame.width, keysH);

    _topBar.presentationMode = _effectiveMode;
    _topBar.landscapeStyle = _landscapeStyle;
    _topBar.contextKind = _contextKind;

    _keyView.presentationMode = _effectiveMode;
    _keyView.landscapeStyle = _landscapeStyle;
    _keyView.contextKind = _contextKind;
    [_keyView rebuildKeyplane];
}

#pragma mark - 144 Hz CADisplayLink 弹簧形变动画

- (void)startMorphAnimator {
    [self stopMorphAnimator];
    _animatingMorph = YES;
    _lastAnimTimestamp = CACurrentMediaTime();

    NSScreen *scr = resolveBuiltinScreen();
    _morphScreenRect = scr ? scr.frame : NSZeroRect;
    if (scr && [scr respondsToSelector:@selector(displayLinkWithTarget:selector:)]) {
        _displayLink = [scr displayLinkWithTarget:self selector:@selector(onMorphDisplayLink:)];
        if (_displayLink) {
            if (@available(macOS 14.0, *)) {
                _displayLink.preferredFrameRateRange = CAFrameRateRangeMake(60, 144, 144);
            }
            [_displayLink addToRunLoop:NSRunLoop.mainRunLoop forMode:NSRunLoopCommonModes];
            return;
        }
    }

    // 兜底 144 Hz 定时器（约 6.94 ms）
    _fallbackTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(_fallbackTimer, dispatch_time(DISPATCH_TIME_NOW, 0),
                              (uint64_t)(NSEC_PER_SEC / 144), 1 * NSEC_PER_MSEC);
    __weak __typeof__(self) weakSelf = self;
    dispatch_source_set_event_handler(_fallbackTimer, ^{
        [weakSelf stepMorphAnimation];
    });
    dispatch_activate(_fallbackTimer);
}

- (void)stopMorphAnimator {
    _animatingMorph = NO;
    _morphVelocity = 0.0;
    if (_displayLink) {
        [_displayLink invalidate];
        _displayLink = nil;
    }
    if (_fallbackTimer) {
        dispatch_source_cancel(_fallbackTimer);
        _fallbackTimer = nil;
    }
}

- (void)onMorphDisplayLink:(CADisplayLink *)link {
    (void)link;
    [self stepMorphAnimation];
}

- (void)stepMorphAnimation {
    if (!_animatingMorph) return;
    NSScreen *scr = resolveBuiltinScreen();
    if (scr && !NSEqualRects(_morphScreenRect, NSZeroRect) && !NSEqualRects(scr.frame, _morphScreenRect)) {
        [self stopMorphAnimator];
        [self layoutForCurrentModeAnimated:NO];
        return;
    }
    const CFTimeInterval now = CACurrentMediaTime();
    const double dt = std::max(0.002, now - _lastAnimTimestamp);
    _lastAnimTimestamp = now;

    // 144 Hz 弹性阻尼参数（干脆回弹，约 220 ms 收敛）
    const bool done = Geometry::springStep(_morphProgress, _morphVelocity, _morphTarget, 380.0, 34.0, dt);
    const pad::osk::Rect frame = Geometry::interpolateRect(_morphFloatingStart, _morphDockedEnd, _morphProgress);
    const CGFloat radius = (CGFloat)Geometry::interpolateCornerRadius(_morphProgress);
    [self applyPanelFrame:frame cornerRadius:radius];
    if (done) {
        [self stopMorphAnimator];
        [self layoutForCurrentModeAnimated:NO];
    }
}

#pragma mark - 显隐控制

- (BOOL)canShowNow {
    return !_locked && !_inhibitedByOskAgent && !_inhibitedByExternalKbd;
}

- (void)showPanelAnimated:(BOOL)animated {
    BOOL liveLocked = NO;
    if (_locked || (queryNativeLockScreen(&liveLocked) && liveLocked)) {
        _locked = YES;
        return;
    }
    if (![self canShowNow] && !_manualForceShow) return;
    [self layoutForCurrentModeAnimated:NO];
    if (_shown) {
        [_panel orderFrontRegardless];
        return;
    }
    _shown = YES;
    if (_visibleToken >= 0) notify_set_state(_visibleToken, ((uint64_t)getpid() << 1) | 1u);
    _panel.alphaValue = animated ? 0.0 : 1.0;
    [_panel orderFrontRegardless];
    if (animated) {
        [NSAnimationContext runAnimationGroup:^(NSAnimationContext *ctx) {
            ctx.duration = 0.16;
            ctx.timingFunction = [CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseOut];
            self->_panel.animator.alphaValue = 1.0;
        }];
    }
}

- (void)hidePanelAnimated:(BOOL)animated {
    const BOOL needHeal = [self needsGeometrySelfHeal];
    _pinchingMorph = NO;
    [self stopMorphAnimator];
    [_callout hide];
    [_variantsPanel hide];
    [_modeMenu hide];
    [_keyView resetAllTouches];
    [self clearQuickTypeContext];
    [_hid releaseAllKeys];
    if (needHeal) {
        [self layoutForCurrentModeAnimated:NO];
    }
    if (!_shown) return;
    _shown = NO;
    if (_visibleToken >= 0) notify_set_state(_visibleToken, (uint64_t)getpid() << 1);
    if (!animated) {
        [_panel orderOut:nil];
        return;
    }
    [NSAnimationContext runAnimationGroup:^(NSAnimationContext *ctx) {
        ctx.duration = 0.14;
        ctx.timingFunction = [CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseIn];
        self->_panel.animator.alphaValue = 0.0;
    } completionHandler:^{
        if (!self->_shown) {
            [self->_panel orderOut:nil];
            self->_panel.alphaValue = 1.0;
        }
    }];
}

- (void)manualDismiss {
    _userPinnedVisible = NO;
    _pendingLaunchRestore = NO;
    _manualForceShow = NO;
    _lastManualDismissSec = CACurrentMediaTime();
    [self savePersistedRestoreVisible:NO];
    [_focus notifyManualDismiss];
    [self hidePanelAnimated:YES];
}

- (void)toggleVisibility {
    if (_shown) {
        [self manualDismiss];
    } else {
        if (![self canShowNow]) return;
        _userPinnedVisible = YES;
        _pendingLaunchRestore = NO;
        _manualForceShow = YES;
        _lastManualShowSec = CACurrentMediaTime();
        [self savePersistedRestoreVisible:YES];
        [self showPanelAnimated:YES];
    }
}

#pragma mark - IMKInputController 桥接

- (void)imkEnter:(id)controller client:(id<IMKTextInput>)client {
    _activeImkController = controller;
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self->_activeImkController != controller) return;
        const BOOL takesText = (client.length != INT_MAX) &&
                               ![client.validAttributesForMarkedText containsObject:@"__NSUsesFloatingInputWindow"];
        NSRect caret = NSZeroRect;
        [client attributesForCharacterIndex:0 lineHeightRectangle:&caret];
        if (!NSEqualRects(caret, NSZeroRect) && caret.size.height > 0.0 &&
            caret.size.width >= 0.0 && caret.size.width < 2.0) {
            caret.size.width = 2.0;
        }
        [self->_focus notifyIMKActivatedTakesText:takesText caretRect:caret];
    });
}

- (void)imkLeave:(id)controller {
    if (_activeImkController != controller) return;
    _activeImkController = nil;
    [_focus notifyIMKDeactivated];
}

#pragma mark - PadFocusMonitorDelegate

- (BOOL)focusMonitor:(PadFocusMonitor *)monitor pointIsInsideKeyboard:(NSPoint)screenPoint {
    (void)monitor;
    if (!_shown) return NO;
    if (NSPointInRect(screenPoint, _panel.frame)) return YES;
    return _modeMenu.isVisible;
}

- (BOOL)focusMonitorIsChineseInputActive:(PadFocusMonitor *)monitor {
    (void)monitor;
    return [_hid isChineseInputSourceActive];
}

- (BOOL)focusMonitorIsKeyboardVisible:(PadFocusMonitor *)monitor {
    (void)monitor;
    return _shown;
}

- (BOOL)focusMonitorCanAutoDismissOnExternalTap:(PadFocusMonitor *)monitor {
    (void)monitor;
    return _shown && !_userPinnedVisible && ((CACurrentMediaTime() - _lastManualShowSec) >= 0.35);
}

- (void)focusMonitorDidDetectCursorOrFocusInvalidation:(PadFocusMonitor *)monitor {
    (void)monitor;
    [self clearQuickTypeContext];
}

- (void)focusMonitor:(PadFocusMonitor *)monitor
    didUpdateEditable:(BOOL)editable
              context:(InputContextKind)context
         focusedFrame:(NSRect)focusedFrameInScreen
          forceReopen:(BOOL)forceReopen {
    (void)monitor;
    const BOOL ctxChanged = (_contextKind != context);
    _contextKind = context;
    _topBar.contextKind = context;
    _keyView.contextKind = context;

    if (context == InputContextKind::Password) {
        [_keyView clearEngineBuffer];
        [_topBar setQuickTypeCandidates:{}];
    }

    if (!NSEqualRects(focusedFrameInScreen, NSZeroRect) &&
        focusedFrameInScreen.size.height > 0.0 && focusedFrameInScreen.size.width >= 0.0) {
        NSRect normFrame = focusedFrameInScreen;
        if (normFrame.size.width < 2.0) normFrame.size.width = 2.0;
        _focusedFrameInScreen = normFrame;
        // 若处于悬浮迷你态且未由用户手工拖动定位，根据输入框矩形自动避让象限
        if (_effectiveMode == PresentationMode::Floating && !_hasUserFloatingOrigin) {
            [self layoutForCurrentModeAnimated:NO];
        }
    }
    if (ctxChanged) {
        [_keyView rebuildKeyplane];
        [_topBar rebuildItems];
    }

    if (editable) {
        if (!forceReopen && !_shown && (CACurrentMediaTime() - _lastManualDismissSec) < 0.65) {
            return;
        }
        if (forceReopen) {
            _manualForceShow = NO;
            _lastManualShowSec = CACurrentMediaTime();
        }
        [self showPanelAnimated:YES];
    } else {
        if (_userPinnedVisible) {
            return;
        }
        if (!_manualForceShow || (CACurrentMediaTime() - _lastManualShowSec) >= 0.35) {
            _manualForceShow = NO;
            [self hidePanelAnimated:YES];
        }
    }
}

#pragma mark - PadTopBarViewDelegate

- (void)topBarView:(PadTopBarView *)bar didTriggerComboMods:(uint8_t)mods usage:(uint8_t)usage {
    (void)bar;
    [self clearQuickTypeContext];
    [_hid pulseKeyUsage:usage modifiers:mods];
}

- (void)topBarView:(PadTopBarView *)bar didInsertLiteralText:(NSString *)text {
    (void)bar;
    [self clearQuickTypeContext];
    [_hid injectUnicodeText:text];
}

- (void)topBarView:(PadTopBarView *)bar didAcceptQuickTypeCandidate:(NSString *)word {
    (void)bar;
    if (!word.length || _contextKind == InputContextKind::Password) return;
    const size_t backCount = QuickTypeEngine::trailingWordLength(_keyView.engine.typedBuffer());
    if (backCount > 0) {
        [_hid emitBackspaces:backCount];
    }
    [_hid injectUnicodeText:[word stringByAppendingString:@" "]];
    [_keyView replaceTrailingWordInEngine:word];
}

- (void)topBarViewDidRequestClearField:(PadTopBarView *)bar {
    (void)bar;
    [_hid pulseKeyUsage:HidKey::kA modifiers:HidMod::kCmd];
    [_hid pulseKeyUsage:HidKey::kBackspace modifiers:0];
    [_keyView clearEngineBuffer];
}

- (void)topBarViewDidRequestTogglePresentation:(PadTopBarView *)bar {
    (void)bar;
    const PresentationMode next = (_preferredMode == PresentationMode::Floating)
        ? PresentationMode::Docked
        : PresentationMode::Floating;
    [self switchPresentationTo:next animated:YES];
}

- (void)topBarViewDidRequestToggleLandscapeStyle:(PadTopBarView *)bar {
    (void)bar;
    [self toggleLandscapeStyle];
}

- (void)topBarViewDidRequestDismiss:(PadTopBarView *)bar {
    (void)bar;
    [self manualDismiss];
}

#pragma mark - PadMultiTouchViewDelegate

- (void)multiTouchView:(PadMultiTouchView *)view didEmitEngineActions:(const std::vector<EngineAction> &)actions {
    (void)view;
    for (const auto &a : actions) {
        switch (a.kind) {
            case EngineActionKind::EmitHidKey:
                [_hid pulseKeyUsage:a.usage modifiers:a.mods];
                break;
            case EngineActionKind::EmitUnicode:
                if (!a.text.empty()) {
                    [_hid injectUnicodeText:[NSString stringWithUTF8String:a.text.c_str()] ?: @""];
                }
                break;
            case EngineActionKind::EmitSpace:
                [_hid pulseKeyUsage:HidKey::kSpace modifiers:a.mods];
                break;
            case EngineActionKind::EmitDoubleSpacePeriod:
                [_hid pulseKeyUsage:HidKey::kBackspace modifiers:0];
                [_hid injectUnicodeText:@". "];
                break;
            case EngineActionKind::EmitBackspace: {
                const uint8_t bsMods = a.mods ? a.mods : (a.wordLevel ? HidMod::kOpt : 0);
                [_hid pulseKeyUsage:HidKey::kBackspace modifiers:bsMods];
                break;
            }
            case EngineActionKind::EmitReturn:
                [_hid pulseKeyUsage:HidKey::kEnter modifiers:a.mods];
                break;
            case EngineActionKind::EmitCursorStep: {
                [self clearQuickTypeContext];
                const uint8_t mods = a.shiftSelection ? HidMod::kShift : 0;
                const int dx = a.cursorDx;
                const int dy = a.cursorDy;
                for (int i = 0; i < std::abs(dx); ++i) {
                    [_hid pulseKeyUsage:(dx > 0 ? HidKey::kRightArrow : HidKey::kLeftArrow) modifiers:mods];
                }
                for (int i = 0; i < std::abs(dy); ++i) {
                    [_hid pulseKeyUsage:(dy > 0 ? HidKey::kDownArrow : HidKey::kUpArrow) modifiers:mods];
                }
                break;
            }
            case EngineActionKind::ToggleGlobe:
                [self clearQuickTypeContext];
                [_hid cycleInputSource];
                [self syncAppearanceAndInputSource];
                break;
            case EngineActionKind::RequestDismiss:
                [self manualDismiss];
                break;
            case EngineActionKind::ToggleCapsLock:
                [_hid pulseCapsLockKey];
                break;
            case EngineActionKind::ModifiersChanged:
                [_hid setHeldModifiers:_keyView.engine.modifiers.heldMask];
                break;
            case EngineActionKind::ShowVariants: {
                const NSRect inWin = [_keyView convertRect:nsRectFromRect(a.anchorRect) toView:nil];
                const NSRect inScreen = [_panel convertRectToScreen:inWin];
                [_variantsPanel showVariants:a.variants selectedIndex:a.variantIndex isDark:_isDark anchorInScreen:inScreen];
                break;
            }
            case EngineActionKind::UpdateVariantIndex:
                [_variantsPanel updateSelectedIndex:a.variantIndex];
                break;
            case EngineActionKind::HideVariants:
                [_variantsPanel hide];
                break;
            case EngineActionKind::CursorTrackpadBegan:
                [self clearQuickTypeContext];
                break;
            case EngineActionKind::SwitchLayer:
            case EngineActionKind::CursorTrackpadEnded:
                break;
        }
    }
}

- (void)multiTouchView:(PadMultiTouchView *)view didUpdateTypedBuffer:(const std::string &)buffer {
    (void)view;
    // 密码框硬熔断：QuickTypeEngine::suggest 内部返回空数组，同时这里二次防护
    if (_contextKind == InputContextKind::Password) {
        [_topBar setQuickTypeCandidates:{}];
        return;
    }
    const auto cands = QuickTypeEngine::suggest(buffer, _contextKind, 3);
    [_topBar setQuickTypeCandidates:cands];
}

- (void)multiTouchView:(PadMultiTouchView *)view
 didRequestCalloutText:(NSString *)text
               isFlick:(BOOL)isFlick
        anchorInScreen:(NSRect)anchorRect {
    (void)view;
    if (!text.length) {
        [_callout hide];
    } else {
        [_callout showText:text isFlick:isFlick isDark:_isDark anchorInScreen:anchorRect];
    }
}

- (void)multiTouchView:(PadMultiTouchView *)view didRequestModeMenuAtScreenRect:(NSRect)anchorRect {
    (void)view;
    [_modeMenu showForMode:_effectiveMode landscapeStyle:_landscapeStyle isDark:_isDark anchorInScreen:anchorRect];
}

- (void)multiTouchView:(PadMultiTouchView *)view
  didDragFloatingDelta:(NSPoint)deltaScreen
                 ended:(BOOL)ended
             cancelled:(BOOL)cancelled {
    (void)view;
    if (_effectiveMode != PresentationMode::Floating) return;
    NSScreen *scr = resolveBuiltinScreen();
    if (!scr) return;
    const pad::osk::Rect scrRect = rectFromNSRect(scr.frame);

    if (!ended) {
        NSRect next = _panel.frame;
        next.origin.x += deltaScreen.x;
        next.origin.y += deltaScreen.y;
        const pad::osk::Rect clamped = Geometry::clampAndSnapFloating(rectFromNSRect(next), scrRect, false);
        _floatingFrame = nsRectFromRect(clamped);
        _hasUserFloatingOrigin = YES;
        [_panel setFrame:_floatingFrame display:YES];
        return;
    }

    if (cancelled) return;
    const pad::osk::Rect cur = rectFromNSRect(_panel.frame);
    // 拖入屏幕底部中央松手自动展开回坞
    if (Geometry::inDockingRegion(cur, scrRect)) {
        _hasUserFloatingOrigin = NO;
        [self switchPresentationTo:PresentationMode::Docked animated:YES];
        return;
    }
    // 距左右边缘 <= 15 pt 自动磁吸贴边
    const pad::osk::Rect snapped = Geometry::clampAndSnapFloating(cur, scrRect, true);
    _floatingFrame = nsRectFromRect(snapped);
    _hasUserFloatingOrigin = YES;
    [self savePersistedSettingsPostNotify:NO];
    [_panel setFrame:_floatingFrame display:YES];
}

- (void)multiTouchView:(PadMultiTouchView *)view
         didPinchScale:(CGFloat)scale
                 ended:(BOOL)ended
             cancelled:(BOOL)cancelled {
    (void)view;
    NSScreen *scr = resolveBuiltinScreen();
    if (!scr) return;
    const pad::osk::Rect scrRect = rectFromNSRect(scr.frame);
    const pad::osk::Rect dockedR = Geometry::dockedRect(scrRect);
    const pad::osk::Size flSz = Geometry::floatingSize(scrRect);
    pad::osk::Rect flR = rectFromNSRect(_floatingFrame);
    if (!Geometry::isValidFloatingFrame(flR, scrRect)) {
        const pad::osk::Point orig = Geometry::planFloatingOriginAvoidFocus(
            rectFromNSRect(_focusedFrameInScreen), flSz, rectFromNSRect(scr.visibleFrame));
        flR = {orig.x, orig.y, flSz.width, flSz.height};
        _floatingFrame = nsRectFromRect(flR);
        _hasUserFloatingOrigin = NO;
    }

    const BOOL fromFloating = (_effectiveMode == PresentationMode::Floating);
    const double prog = Geometry::pinchProgress(scale, fromFloating, dockedR.width);

    if (!ended) {
        _pinchingMorph = YES;
        [self stopMorphAnimator];
        _morphFloatingStart = flR;
        _morphDockedEnd = dockedR;
        _morphProgress = prog;
        const pad::osk::Rect interp = Geometry::interpolateRect(flR, dockedR, prog);
        [self applyPanelFrame:interp cornerRadius:(CGFloat)Geometry::interpolateCornerRadius(prog)];
        return;
    }

    _pinchingMorph = NO;
    if (cancelled) {
        [self layoutForCurrentModeAnimated:NO];
        return;
    }
    const PresentationMode next = (prog < 0.55) ? PresentationMode::Floating : PresentationMode::Docked;
    _preferredMode = next;
    _effectiveMode = Geometry::resolveEffectiveMode(next, scrRect);
    [self savePersistedSettingsPostNotify:YES];
    _morphFloatingStart = flR;
    _morphDockedEnd = dockedR;
    _morphTarget = (_effectiveMode == PresentationMode::Floating) ? 0.0 : 1.0;
    _morphVelocity = 0.0;
    [self startMorphAnimator];
}

- (void)multiTouchViewDidRequestGlobeCycle:(PadMultiTouchView *)view {
    (void)view;
    [self clearQuickTypeContext];
    [_hid cycleInputSource];
    [self syncAppearanceAndInputSource];
}

- (void)multiTouchViewDidRequestDismiss:(PadMultiTouchView *)view {
    (void)view;
    [self manualDismiss];
}

- (void)multiTouchViewDidCancelActiveModifiers:(PadMultiTouchView *)view {
    (void)view;
    [_hid releaseAllKeys];
}

@end

#pragma mark - 命令行 --layout 诊断输出

static int printLayoutDiagnostics(void) {
    NSScreen *scr = resolveBuiltinScreen();
    if (scr) {
        const NSRect r = scr.frame;
        printf("display %g %g %g %g\n", r.origin.x, r.origin.y, r.size.width, r.size.height);
        const pad::osk::Rect sr = rectFromNSRect(r);
        const pad::osk::Rect docked = Geometry::dockedRect(sr);
        const pad::osk::Size fl = Geometry::floatingSize(sr);
        printf("docked %g %g %g %g\n", docked.x, docked.y, docked.width, docked.height);
        printf("floating %g %g\n", fl.width, fl.height);
        return 0;
    }
    puts("display unavailable");
    return 1;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc == 2 && strcmp(argv[1], "--layout") == 0) {
            return printLayoutDiagnostics();
        }
        [NSApplication sharedApplication];
        gCoordinator = [PadTouchKeyboardCoordinator new];
        [NSApp run];
    }
    return 0;
}
