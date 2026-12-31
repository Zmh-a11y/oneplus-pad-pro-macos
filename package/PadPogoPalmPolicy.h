/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）官方磁吸键盘双模打字防误触策略（纯 C11/C++17）。
 * 仅在普通主键盘打字键边沿按下后开启可配置的短窗口，抑制新落下的误触掌接触；
 * 绝不干扰 Cmd/Opt/Ctrl 快捷键组合、打字前已开始的拖拽，或主动按下物理机械按键。
 * 零外部依赖，兼容内核（-mgeneral-regs-only）与主机侧 C11/C++17 单元测试。
 */
#ifndef OPD2404_PAD_POGO_PALM_POLICY_H
#define OPD2404_PAD_POGO_PALM_POLICY_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

#ifndef OPD2404_POGO_PALM_DEFAULT_MS
#define OPD2404_POGO_PALM_DEFAULT_MS 300
#endif
#define OPD2404_POGO_PALM_MAX_MS     1000u

typedef struct {
    uint8_t prev_keys[6];
} PadPogoPalmKeyTracker;

typedef struct {
    bool suppressing_touch;
} PadPogoPalmState;

static inline int opd2404_pogo_palm_clamp_ms(int ms) {
    if (ms <= 0) return 0;
    if (ms > (int)OPD2404_POGO_PALM_MAX_MS) return (int)OPD2404_POGO_PALM_MAX_MS;
    return ms;
}

static inline bool opd2404_pogo_palm_is_typing_usage(uint8_t usage) {
    /* 覆盖主键盘字母、数字、Enter、Backspace、Tab、Space 与标点；不拦截 Esc、Caps Lock、F1-F12、方向与翻页键 */
    return (usage >= 0x04u && usage <= 0x28u) ||
           (usage >= 0x2au && usage <= 0x38u) ||
           usage == 0x64u;
}

static inline bool opd2404_pogo_palm_had_key(const uint8_t prev[6], uint8_t usage) {
    for (unsigned i = 0; i < 6u; ++i) {
        if (prev[i] == usage) return true;
    }
    return false;
}

static inline bool opd2404_pogo_palm_note_keys(PadPogoPalmKeyTracker *tr, const uint8_t keys[8]) {
    if (!tr || !keys) return false;
    /* 含 Control / Option / Command（bit 0,2,3,4,6,7 -> 0xDD）时不触发防误触，保证 Cmd+点击 等组合键顺畅 */
    if ((keys[0] & 0xDDu) != 0u) {
        memcpy(tr->prev_keys, keys + 2, 6u);
        return false;
    }
    bool triggered = false;
    for (unsigned i = 2u; i < 8u; ++i) {
        const uint8_t usage = keys[i];
        if (usage != 0u &&
            opd2404_pogo_palm_is_typing_usage(usage) &&
            !opd2404_pogo_palm_had_key(tr->prev_keys, usage)) {
            triggered = true;
        }
    }
    memcpy(tr->prev_keys, keys + 2, 6u);
    return triggered;
}

static inline bool opd2404_pogo_palm_should_suppress_with_button(PadPogoPalmState *st,
                                                                 bool had_active_contacts,
                                                                 unsigned next_contacts,
                                                                 bool had_button,
                                                                 uint8_t next_button,
                                                                 uint64_t now_ms,
                                                                 uint64_t last_typing_ms,
                                                                 uint32_t window_ms) {
    if (!st || window_ms == 0u) {
        if (st) st->suppressing_touch = false;
        return false;
    }
    /* 物理机械按键处于按下态或发生状态变化（尤其是 had_button && !next_button 释放边沿）时
     * 无条件优先放行并解除抑制，杜绝按键粘滞或拖拽无法松开。 */
    if (had_button || next_button != 0u) {
        st->suppressing_touch = false;
        return false;
    }
    if (next_contacts == 0u) {
        const bool was = st->suppressing_touch;
        st->suppressing_touch = false;
        return was;
    }
    const bool in_window = (last_typing_ms > 0ULL &&
                            now_ms >= last_typing_ms &&
                            (now_ms - last_typing_ms) < (uint64_t)window_ms);
    if (st->suppressing_touch) {
        if (in_window) return true;
        st->suppressing_touch = false;
        return false;
    }
    if (!had_active_contacts && in_window) {
        st->suppressing_touch = true;
        return true;
    }
    return false;
}

static inline bool opd2404_pogo_palm_should_suppress(PadPogoPalmState *st,
                                                     bool had_active_contacts,
                                                     unsigned next_contacts,
                                                     uint8_t next_button,
                                                     uint64_t now_ms,
                                                     uint64_t last_typing_ms,
                                                     uint32_t window_ms) {
    return opd2404_pogo_palm_should_suppress_with_button(
        st, had_active_contacts, next_contacts, false, next_button,
        now_ms, last_typing_ms, window_ms);
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_PAD_POGO_PALM_POLICY_H */
