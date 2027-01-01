// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define OPD2404_OSK_HID_PAGE_GENERIC_DESKTOP 0x01u
#define OPD2404_OSK_HID_USAGE_GD_KEYBOARD 0x06u
#define OPD2404_OSK_HID_PAGE_KEYBOARD 0x07u
#define OPD2404_OSK_HID_USAGE_A 0x04u
#define OPD2404_OSK_HID_PAGE_DIGITIZER 0x0Du
#define OPD2404_OSK_HID_USAGE_DIG_PEN 0x02u
#define OPD2404_OSK_HID_USAGE_DIG_STYLUS 0x20u
#define OPD2404_COVER_VENDOR_ID 0x22d9u
#define OPD2404_COVER_PRODUCT_ID 0x3869u

#define OPD2404_OSK_PREF_MODE "OskMode"
#define OPD2404_OSK_PREF_LAYOUT "TouchKeyboardLayout"
#define OPD2404_OSK_PREF_STYLE "TouchKeyboardStyle"
#define OPD2404_OSK_PREF_FLOAT_X "TouchKeyboardFloatingX"
#define OPD2404_OSK_PREF_FLOAT_Y "TouchKeyboardFloatingY"
#define OPD2404_OSK_PREF_HAS_FLOAT_POS "TouchKeyboardHasFloatingOrigin"
#define OPD2404_OSK_PREF_TOUCH_VISIBLE "TouchKeyboardRestoreVisible"
#define OPD2404_OSK_PREF_SYSTEM_DESIRED "SystemOskDesired"
#define OPD2404_OSK_NOTIFY_PREFS "org.opd2404.osk.prefs"
#define OPD2404_OSK_MODE_NOTIFY "org.opd2404.osk.mode"
#define OPD2404_ROTATED_DID_CHANGE_NOTIFY "org.opd2404.rotated.didChange"
#define OPD2404_TOUCH_KEYBOARD_VISIBLE_NOTIFY "org.opd2404.touchkeyboard.visible"
#define OPD2404_TOUCH_KEYBOARD_TOGGLE_NOTIFY "org.opd2404.touchkeyboard.toggle"

enum PadOskAction { PAD_OSK_NONE = 0, PAD_OSK_SHOW = 1, PAD_OSK_HIDE = 2 };
enum PadOskMode { PAD_OSK_MODE_ALWAYS = 0, PAD_OSK_MODE_FOCUS = 1 };
enum PadOskPresentationCommand {
    PAD_OSK_CMD_TOGGLE_PRESENTATION = 0,
    PAD_OSK_CMD_DOCKED = 1,
    PAD_OSK_CMD_FLOATING = 2,
    PAD_OSK_CMD_TOGGLE_LAYOUT_STYLE = 3,
    PAD_OSK_CMD_TOGGLE_VISIBILITY = 4
};
enum PadOskFocusQuery {
    PAD_OSK_FOCUS_NOT_TEXT = 0,
    PAD_OSK_FOCUS_TEXT_INPUT = 1,
    PAD_OSK_FOCUS_QUERY_FAILED = 2
};

typedef struct {
    bool initialized;
    unsigned coverCount;
    unsigned externalCount;
    bool lastHasKeyboard;
} PadOskPolicy;

typedef struct {
    enum PadOskAction action;
    bool hasKeyboard;
    const char *reason;
} PadOskDecision;

static inline void opd2404_osk_init(PadOskPolicy *p) {
    memset(p, 0, sizeof(*p));
}

static inline char opd2404_osk_ascii_lower(char c) {
    return (c >= 'A' && c <= 'Z') ? (char)(c + ('a' - 'A')) : c;
}

static inline bool opd2404_osk_ascii_is_alnum(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9');
}

static inline bool opd2404_osk_contains_ci(const char *haystack, const char *needle) {
    if (!haystack || !needle || !*needle) return false;
    size_t nlen = strlen(needle);
    for (const char *p = haystack; *p; ++p) {
        size_t i = 0;
        while (i < nlen && p[i] &&
               opd2404_osk_ascii_lower(p[i]) == opd2404_osk_ascii_lower(needle[i])) {
            ++i;
        }
        if (i == nlen) return true;
    }
    return false;
}

static inline bool opd2404_osk_contains_word_ci(const char *haystack, const char *word) {
    if (!haystack || !word || !*word) return false;
    size_t wlen = strlen(word);
    for (const char *p = haystack; *p; ++p) {
        if (p != haystack && opd2404_osk_ascii_is_alnum(p[-1])) continue;
        size_t i = 0;
        while (i < wlen && p[i] &&
               opd2404_osk_ascii_lower(p[i]) == opd2404_osk_ascii_lower(word[i])) {
            ++i;
        }
        if (i == wlen && !opd2404_osk_ascii_is_alnum(p[wlen])) return true;
    }
    return false;
}

/* 精准识别主动/蓝牙/数位板手写笔，避免其侧键或快捷键 HID 接口被误判为外接物理键盘 */
static inline bool opd2404_osk_is_stylus_device(const char *ioClass, const char *productName,
                                                uint32_t primaryUsagePage, uint32_t primaryUsage) {
    (void)primaryUsage;
    if (primaryUsagePage == OPD2404_OSK_HID_PAGE_DIGITIZER) {
        return true;
    }
    if (ioClass) {
        if (opd2404_osk_contains_ci(ioClass, "stylus") ||
            opd2404_osk_contains_ci(ioClass, "pencil") ||
            opd2404_osk_contains_ci(ioClass, "digitizer") ||
            opd2404_osk_contains_ci(ioClass, "wacom")) {
            return true;
        }
    }
    if (productName) {
        if (opd2404_osk_contains_ci(productName, "stylus") ||
            opd2404_osk_contains_ci(productName, "pencil") ||
            opd2404_osk_contains_ci(productName, "stylo") ||
            opd2404_osk_contains_ci(productName, "digitizer") ||
            opd2404_osk_contains_word_ci(productName, "pen")) {
            return true;
        }
    }
    return false;
}

static inline bool opd2404_osk_is_cover_keyboard(const char *ioClass, uint32_t vendorId,
                                                  uint32_t productId, bool hasAttachProp,
                                                  bool attachPropValue) {
    // 有线和蓝牙服务断开时均会终止，旧驱动无需发布附着属性。
    return ((ioClass && strcmp(ioClass, "PadPogoKeyboard") == 0) ||
            (vendorId == OPD2404_COVER_VENDOR_ID && productId == OPD2404_COVER_PRODUCT_ID)) &&
           (!hasAttachProp || attachPropValue);
}

static inline bool opd2404_osk_cover_is_attached(const char *transport, bool hasAttachProp,
                                                 bool attachPropValue) {
    // 明确发布物理附着属性时以属性为准；属性缺失时仅 Pogo 有线(Serial)计为物理吸合，
    // 脱离磁吸底座后的蓝牙(Bluetooth)待机连接不抑制屏幕软键盘自动弹出。
    if (hasAttachProp) {
        return attachPropValue;
    }
    return transport && strcmp(transport, "Serial") == 0;
}

static inline bool opd2404_osk_is_external_keyboard_ex(const char *ioClass, const char *productName,
                                                        bool builtIn, uint32_t vendorId,
                                                        uint32_t productId, const char *transport,
                                                        uint32_t primaryUsagePage,
                                                        uint32_t primaryUsage) {
    if (opd2404_osk_is_stylus_device(ioClass, productName, primaryUsagePage, primaryUsage)) {
        return false;
    }
    return !builtIn && !opd2404_osk_is_cover_keyboard(ioClass, vendorId, productId, false, false) &&
           primaryUsagePage == OPD2404_OSK_HID_PAGE_GENERIC_DESKTOP &&
           primaryUsage == OPD2404_OSK_HID_USAGE_GD_KEYBOARD &&
           (!transport || strcmp(transport, "Virtual") != 0);
}

static inline bool opd2404_osk_is_external_keyboard(const char *ioClass, bool builtIn,
                                                     uint32_t vendorId, uint32_t productId,
                                                     const char *transport, uint32_t primaryUsagePage,
                                                     uint32_t primaryUsage) {
    return opd2404_osk_is_external_keyboard_ex(ioClass, NULL, builtIn, vendorId, productId,
                                               transport, primaryUsagePage, primaryUsage);
}

static inline enum PadOskMode opd2404_osk_parse_mode(const char *modeStr) {
    if (!modeStr) return PAD_OSK_MODE_ALWAYS;
    if (strcmp(modeStr, "focus") == 0 || strcmp(modeStr, "on-demand") == 0) {
        return PAD_OSK_MODE_FOCUS;
    }
    return PAD_OSK_MODE_ALWAYS;
}

/* 判断当前辅助功能焦点元素是否属于可编辑文本输入控件 */
static inline bool opd2404_osk_is_text_input_role(const char *axRole, const char *axSubrole,
                                                  bool editable) {
    if (editable) return true;
    if (axRole) {
        if (strcmp(axRole, "AXTextField") == 0 ||
            strcmp(axRole, "AXTextArea") == 0 ||
            strcmp(axRole, "AXComboBox") == 0 ||
            strcmp(axRole, "AXSearchField") == 0 ||
            strcmp(axRole, "AXSecureTextField") == 0) {
            return true;
        }
    }
    if (axSubrole) {
        if (strcmp(axSubrole, "AXSearchField") == 0 ||
            strcmp(axSubrole, "AXSecureTextField") == 0) {
            return true;
        }
    }
    return false;
}

static inline PadOskDecision opd2404_osk_evaluate(PadOskPolicy *p, unsigned coverCount,
                                                  unsigned externalCount, bool oskEnabled,
                                                  bool switchControlActive) {
    const bool hasKeyboard = coverCount || externalCount;
    const bool wasInit = p->initialized;
    const bool changed = !wasInit || p->lastHasKeyboard != hasKeyboard;
    PadOskDecision out = {PAD_OSK_NONE, hasKeyboard, "unchanged"};
    p->initialized = true;
    p->coverCount = coverCount;
    p->externalCount = externalCount;
    p->lastHasKeyboard = hasKeyboard;

    if (switchControlActive) {
        out.reason = "switch-control-active";
    } else if (!hasKeyboard && !oskEnabled) {
        out.action = PAD_OSK_SHOW;
        out.reason = !wasInit ? "startup-no-keyboard" : changed ? "keyboard-removed" : "closed-without-keyboard";
    } else if (changed && hasKeyboard && oskEnabled) {
        out.action = PAD_OSK_HIDE;
        out.reason = wasInit ? "keyboard-present" : "startup-keyboard-present";
    } else if (changed) {
        if (hasKeyboard) out.reason = wasInit ? "already-hidden" : "startup-already-hidden";
        else out.reason = wasInit ? "already-shown" : "startup-already-shown";
    }
    return out;
}

/*
 * 焦点感知扩展评估策略（Codex-R2-32）：
 * - 严格区分 AX 焦点查询临时失败（PAD_OSK_FOCUS_QUERY_FAILED -> 保持现状）与真实失焦；
 * - 焦点模式同样遵守用户的手动隐藏意图（manualHidden），不被轮询强弹；
 * - 在登录窗口或辅助功能不可用时自动安全降级为常驻模式。
 */
static inline PadOskDecision opd2404_osk_evaluate_focus(PadOskPolicy *p, unsigned coverCount,
                                                        unsigned externalCount, bool oskEnabled,
                                                        bool switchControlActive,
                                                        enum PadOskMode mode, bool focusCapable,
                                                        enum PadOskFocusQuery focusQuery,
                                                        bool manualHidden, bool inLoginWindow) {
    if (mode != PAD_OSK_MODE_FOCUS || inLoginWindow || !focusCapable) {
        return opd2404_osk_evaluate(p, coverCount, externalCount, oskEnabled, switchControlActive);
    }

    const bool hasKeyboard = coverCount || externalCount;
    const bool wasInit = p->initialized;
    const bool changed = !wasInit || p->lastHasKeyboard != hasKeyboard;
    PadOskDecision out = {PAD_OSK_NONE, hasKeyboard, "unchanged"};
    p->initialized = true;
    p->coverCount = coverCount;
    p->externalCount = externalCount;
    p->lastHasKeyboard = hasKeyboard;

    if (switchControlActive) {
        out.reason = "switch-control-active";
    } else if (hasKeyboard) {
        if (oskEnabled) {
            out.action = PAD_OSK_HIDE;
            out.reason = wasInit ? "keyboard-present" : "startup-keyboard-present";
        } else if (changed) {
            out.reason = wasInit ? "already-hidden" : "startup-already-hidden";
        }
    } else if (focusQuery == PAD_OSK_FOCUS_QUERY_FAILED) {
        /* 临时查询失败保持现状，绝不误判为真实失焦 */
        out.reason = "focus-query-failed";
    } else if (focusQuery == PAD_OSK_FOCUS_TEXT_INPUT) {
        if (!oskEnabled) {
            if (manualHidden) {
                out.reason = "focus-manual-hidden";
            } else {
                out.action = PAD_OSK_SHOW;
                out.reason = "focus-text-input";
            }
        } else {
            out.reason = "focus-already-shown";
        }
    } else {
        if (oskEnabled) {
            out.action = PAD_OSK_HIDE;
            out.reason = "focus-lost";
        } else {
            out.reason = "focus-idle";
        }
    }
    return out;
}

/*
 * 扩展评估策略：支持按需自动升降（PAD_OSK_MODE_FOCUS）。
 * 在登录窗口或辅助功能焦点不可用时自动安全降级为常驻模式，防止登录页或未授权环境下无法输入。
 */
static inline PadOskDecision opd2404_osk_evaluate_ex(PadOskPolicy *p, unsigned coverCount,
                                                     unsigned externalCount, bool oskEnabled,
                                                     bool switchControlActive,
                                                     enum PadOskMode mode, bool focusCapable,
                                                     bool textInputFocused, bool inLoginWindow) {
    return opd2404_osk_evaluate_focus(
        p, coverCount, externalCount, oskEnabled, switchControlActive,
        mode, focusCapable,
        textInputFocused ? PAD_OSK_FOCUS_TEXT_INPUT : PAD_OSK_FOCUS_NOT_TEXT,
        false, inLoginWindow);
}

/* 解析 HID Report Descriptor (HID 1.11, 6.2.2) 判断设备是否具备字母 'a' 输入能力，排除手写笔侧键/遥控器。 */
static inline bool opd2404_osk_types_letters(const uint8_t *d, size_t length) {
    if (!d || length == 0) return false;
    uint32_t page = 0, first = 0;
    bool letter = false;
    for (size_t i = 0; i < length;) {
        const uint8_t item = d[i++];
        const size_t size = (item & 3u) == 3u ? 4u : item & 3u;
        if (size > length - i) return false;
        uint32_t value = 0;
        for (size_t k = 0; k < size; ++k) value |= (uint32_t)d[i + k] << (8u * k);
        i += size;
        switch (item & 0xfcu) {
            case 0x04: page = value; break;
            case 0x08: letter |= (value == OPD2404_OSK_HID_USAGE_A); break;
            case 0x18: first = value; break;
            case 0x28: letter |= (first <= OPD2404_OSK_HID_USAGE_A && value >= OPD2404_OSK_HID_USAGE_A); break;
            case 0x80:
                if (letter && page == OPD2404_OSK_HID_PAGE_KEYBOARD) return true;
                letter = false;
                first = 0;
                break;
            case 0x90: case 0xa0: case 0xb0: case 0xc0:
                letter = false;
                first = 0;
                break;
            default: break;
        }
    }
    return false;
}

/* 双层触控软键盘（PadTouchKeyboard.app + 系统辅助功能键盘）协同状态机。 */
enum PadTouchKeyboardState {
    PAD_TOUCH_ABSENT = 0,
    PAD_TOUCH_STARTING = 1,
    PAD_TOUCH_THERE = 2,
    PAD_TOUCH_FAILED = 3,
};

enum PadOskDualState {
    PAD_OSK_DUAL_LEAVE = 0,
    PAD_OSK_DUAL_ON = 1,
    PAD_OSK_DUAL_OFF = 2,
};

typedef struct {
    bool switchControl;
    bool keyboard;
    bool loginOrLocked;
    bool alwaysSystemOsk;
    enum PadTouchKeyboardState touchKeyboard;
} PadOskDualFacts;

typedef struct {
    enum PadOskDualState touch;
    enum PadOskDualState system;
} PadOskDualTarget;

static inline const char *opd2404_osk_normalize_layout(const char *layout) {
    if (layout && strcmp(layout, "floating") == 0) return "floating";
    return "docked";
}

static inline const char *opd2404_osk_normalize_style(const char *style) {
    if (style && strcmp(style, "pro") == 0) return "pro";
    return "comfort";
}

static inline bool opd2404_osk_starts_touch(enum PadTouchKeyboardState *touch, bool wanted) {
    if (!touch || !wanted || *touch != PAD_TOUCH_ABSENT) return false;
    *touch = PAD_TOUCH_STARTING;
    return true;
}

static inline PadOskDualTarget opd2404_osk_dual_target_ex(PadOskDualFacts now, bool systemOskDesired) {
    PadOskDualTarget target = {PAD_OSK_DUAL_LEAVE, PAD_OSK_DUAL_LEAVE};
    if (now.switchControl) return target;
    if (now.keyboard) {
        target.touch = PAD_OSK_DUAL_OFF;
        target.system = PAD_OSK_DUAL_OFF;
    } else if (now.loginOrLocked) {
        target.touch = PAD_OSK_DUAL_LEAVE;
        target.system = PAD_OSK_DUAL_ON;
    } else if (now.alwaysSystemOsk) {
        target.touch = PAD_OSK_DUAL_OFF;
        target.system = systemOskDesired ? PAD_OSK_DUAL_ON : PAD_OSK_DUAL_OFF;
    } else {
        target.touch = PAD_OSK_DUAL_ON;
        /* 仅在 PadTouchKeyboard 确认就绪（IMK + 虚拟 HID 均上线）后才关闭系统兜底键盘，避免启动空窗期无键盘 */
        target.system = (now.touchKeyboard == PAD_TOUCH_THERE) ? PAD_OSK_DUAL_OFF : PAD_OSK_DUAL_ON;
    }
    return target;
}

static inline PadOskDualTarget opd2404_osk_dual_target(PadOskDualFacts now) {
    return opd2404_osk_dual_target_ex(now, true);
}

/* 根据偏好开关（enabled）与 Assistive Control 进程存活状态（running）综合判断是否需要切换系统软键盘。 */
static inline bool opd2404_osk_dual_switches_state(enum PadOskDualState *last, enum PadOskDualState wanted,
                                                   bool enabled, bool running) {
    if (!last) return false;
    const bool changed = (wanted != *last);
    *last = wanted;
    return wanted == PAD_OSK_DUAL_ON ? !(enabled && running)
                                     : (wanted == PAD_OSK_DUAL_OFF && (enabled || running) && changed);
}

static inline bool opd2404_osk_dual_switches(enum PadOskDualState *last, enum PadOskDualState wanted, bool enabled) {
    return opd2404_osk_dual_switches_state(last, wanted, enabled, enabled);
}
