/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）纯平板虚拟触控板模式纯 C/C++ 协议与状态机。
 * 复用 Apple Magic Trackpad 2 / Trackpad HID Bridge（MTCompactV7, 0x31）报告格式，
 * 将 NT36532 触控屏 1~5 指坐标经四向旋屏对齐与手掌误触过滤后，映射为原生多点触控板事件
 * （原生光标加速、轻点左键、双指右键、双指平滑滚动/缩放及三指/四指桌面手势）。
 * 零外部依赖，兼容内核（-mgeneral-regs-only）与主机侧 C11/C++17 单元测试。
 */
#ifndef OPD2404_PAD_TOUCH_TRACKPAD_POLICY_H
#define OPD2404_PAD_TOUCH_TRACKPAD_POLICY_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include "PadTouchRotation.h"

#ifdef __cplusplus
extern "C" {
#endif

#define OPD2404_TOUCH_MODE_DIRECT       0
#define OPD2404_TOUCH_MODE_TRACKPAD     1

#define OPD2404_TOUCH_TP_MAX_FINGERS    5u
#define OPD2404_TOUCH_TP_RAW_MAX_X      2764
#define OPD2404_TOUCH_TP_RAW_MAX_Y      1630
#define OPD2404_TOUCH_TP_MT_SPAN_X      8134
#define OPD2404_TOUCH_TP_MT_SPAN_Y      5206
#define OPD2404_TOUCH_TP_PALM_DIAMETER  220
#define OPD2404_TOUCH_TP_FALLBACK_TAP_MAX_MS   220ULL
#define OPD2404_TOUCH_TP_FALLBACK_TAP_MAX_MOVE 48

#define OPD2404_TOUCH_TP_STATE_MAKE     3u
#define OPD2404_TOUCH_TP_STATE_TOUCH    4u
#define OPD2404_TOUCH_TP_STATE_LIFT     7u
#define OPD2404_TOUCH_TP_FRAME_BYTES    (12u + 10u * 9u)

typedef struct {
    uint8_t id;
    uint16_t x;
    uint16_t y;
} PadTouchTpPoint;

typedef struct {
    PadTouchTpPoint active[OPD2404_TOUCH_TP_MAX_FINGERS];
    unsigned count;
    /* 独立维护已发布至 MT 触控板通道的活跃接触集，与回退鼠标模式彻底解耦 */
    PadTouchTpPoint mt_active[OPD2404_TOUCH_TP_MAX_FINGERS];
    unsigned mt_count;
    bool last_mt_enabled;
    uint64_t start_ms;
    uint64_t last_ms;
    bool have_last_ms;
    bool have_prev1;
    uint8_t prev1_id;
    int32_t prev1_x;
    int32_t prev1_y;
    bool fallback_tap_candidate;
    bool fallback_tap_moved;
    bool fallback_button_down;
    uint8_t fallback_tap_id;
    uint64_t fallback_tap_down_ms;
    int32_t fallback_tap_start_x;
    int32_t fallback_tap_start_y;
} PadTouchTpState;

typedef struct {
    uint8_t frames[2][OPD2404_TOUCH_TP_FRAME_BYTES];
    size_t lens[2];
    unsigned frame_count;
} PadTouchTpOutput;

static inline void opd2404_touch_tp_init(PadTouchTpState *st) {
    if (!st) return;
    memset(st, 0, sizeof(*st));
}

static inline int8_t opd2404_touch_tp_clamp8(int32_t v) {
    if (v > 127) return 127;
    if (v < -127) return -127;
    return (int8_t)v;
}

static inline bool opd2404_touch_tp_contains(const PadTouchTpPoint *pts, unsigned n, uint8_t id) {
    for (unsigned i = 0; i < n; ++i) {
        if (pts[i].id == id) return true;
    }
    return false;
}

static inline void opd2404_touch_tp_pack_finger(uint8_t out[9], PadTouchTpPoint pt, uint8_t state) {
    int32_t sx = ((int32_t)pt.x * OPD2404_TOUCH_TP_MT_SPAN_X) / OPD2404_TOUCH_TP_RAW_MAX_X -
                 (OPD2404_TOUCH_TP_MT_SPAN_X / 2);
    int32_t sy = (OPD2404_TOUCH_TP_MT_SPAN_Y / 2) -
                 ((int32_t)pt.y * OPD2404_TOUCH_TP_MT_SPAN_Y) / OPD2404_TOUCH_TP_RAW_MAX_Y;
    if (sx < -4095) sx = -4095;
    else if (sx > 4095) sx = 4095;
    if (sy < -4095) sy = -4095;
    else if (sy > 4095) sy = 4095;

    const uint32_t ux = (uint32_t)sx & 0x1FFFu;
    const uint32_t uy = (uint32_t)sy & 0x1FFFu;
    const uint8_t finger_type = 2u; /* 食指 */
    const bool lifted = (state == OPD2404_TOUCH_TP_STATE_LIFT);

    out[0] = (uint8_t)(ux & 0xFFu);
    out[1] = (uint8_t)(((ux >> 8) & 0x1Fu) | ((uy & 0x07u) << 5));
    out[2] = (uint8_t)((uy >> 3) & 0xFFu);
    out[3] = (uint8_t)(((uy >> 11) & 0x03u) | ((finger_type & 0x07u) << 2) | ((state & 0x07u) << 5));
    out[4] = lifted ? 0u : 20u;
    out[5] = lifted ? 0u : 20u;
    out[6] = lifted ? 0u : 10u;
    out[7] = lifted ? 0u : 5u;
    out[8] = (uint8_t)((((pt.id % 15u) + 1u) & 0x0Fu) | (4u << 5));
}

static inline void opd2404_touch_tp_build_frame(PadTouchTpState *st,
                                                const uint8_t *fingers,
                                                unsigned finger_count,
                                                uint64_t now_ms,
                                                uint64_t min_step_ms,
                                                uint8_t out[OPD2404_TOUCH_TP_FRAME_BYTES],
                                                size_t *out_len) {
    memset(out, 0, OPD2404_TOUCH_TP_FRAME_BYTES);
    if (!st->have_last_ms) {
        st->start_ms = (now_ms > 10ULL) ? (now_ms - 10ULL) : 0ULL;
    }
    uint64_t ms = (now_ms >= st->start_ms) ? (now_ms - st->start_ms) : 0ULL;
    if (st->have_last_ms && ms < st->last_ms + min_step_ms) {
        ms = st->last_ms + min_step_ms;
    }
    st->last_ms = ms;
    st->have_last_ms = true;

    if (finger_count > 10u) finger_count = 10u;
    out[0] = 0x02u;
    out[1] = 0x00u;
    out[7] = 0x01u;
    out[8] = 0x31u;
    out[9] = (uint8_t)((ms << 3) & 0xF8u);
    out[10] = (uint8_t)((ms >> 5) & 0xFFu);
    out[11] = (uint8_t)((ms >> 13) & 0xFFu);
    if (fingers && finger_count > 0u) {
        memcpy(out + 12u, fingers, (size_t)finger_count * 9u);
    }
    if (out_len) {
        *out_len = 12u + (size_t)finger_count * 9u;
    }
}

static inline void opd2404_touch_tp_reset(PadTouchTpState *st,
                                          uint64_t now_ms,
                                          bool mt_enabled,
                                          PadTouchTpOutput *out) {
    if (!st || !out) return;
    memset(out, 0, sizeof(*out));
    st->have_prev1 = false;
    st->fallback_tap_candidate = false;
    st->fallback_tap_moved = false;

    if (mt_enabled) {
        if (st->mt_count > 0u) {
            uint8_t lift_buf[OPD2404_TOUCH_TP_MAX_FINGERS * 9u];
            for (unsigned i = 0; i < st->mt_count; ++i) {
                opd2404_touch_tp_pack_finger(lift_buf + (size_t)i * 9u,
                                             st->mt_active[i],
                                             OPD2404_TOUCH_TP_STATE_LIFT);
            }
            opd2404_touch_tp_build_frame(st, lift_buf, st->mt_count, now_ms, 1ULL,
                                         out->frames[0], &out->lens[0]);
            opd2404_touch_tp_build_frame(st, NULL, 0u, now_ms, 10ULL,
                                         out->frames[1], &out->lens[1]);
            out->frame_count = 2u;
        } else if (st->fallback_button_down) {
            out->frames[0][0] = 0x02u;
            out->frames[0][1] = 0x00u;
            out->lens[0] = 8u;
            out->frame_count = 1u;
        }
    } else if (st->count > 0u || st->fallback_button_down) {
        out->frames[0][0] = 0x02u;
        out->frames[0][1] = 0x00u;
        out->lens[0] = 8u;
        out->frame_count = 1u;
    }
    st->count = 0u;
    memset(st->active, 0, sizeof(st->active));
    st->mt_count = 0u;
    memset(st->mt_active, 0, sizeof(st->mt_active));
    st->last_mt_enabled = false;
    st->fallback_button_down = false;
}

/*
 * 将 NT36532 面板逻辑坐标按显示旋转角逆旋对齐桌面方向，并以 1:1 等比居中缩放投影至
 * 虚拟触控板坐标域 [0..RAW_MAX_X] x [0..RAW_MAX_Y]，消除竖屏方向颠倒与横纵比例拉伸畸变。
 */
static inline void opd2404_touch_tp_map_isotropic(uint32_t rotation_deg, int32_t x, int32_t y,
                                                  uint32_t *out_x, uint32_t *out_y) {
    uint32_t norm_rot = opd2404_touch_rot_valid(rotation_deg) ? rotation_deg : 0u;
    uint32_t inverse = (360u - norm_rot) % 360u;
    PadRotatedPoint p = opd2404_touch_rotate(inverse, x, y,
                                             OPD2404_PANEL_LOGICAL_W,
                                             OPD2404_PANEL_LOGICAL_H);
    uint64_t dw = (p.width > 1) ? (uint64_t)(p.width - 1) : 1ULL;
    uint64_t dh = (p.height > 1) ? (uint64_t)(p.height - 1) : 1ULL;
    uint32_t used_w = 0u;
    uint32_t used_h = 0u;
    if ((uint64_t)OPD2404_TOUCH_TP_RAW_MAX_X * dh <= (uint64_t)OPD2404_TOUCH_TP_RAW_MAX_Y * dw) {
        used_w = OPD2404_TOUCH_TP_RAW_MAX_X;
        used_h = (uint32_t)(((uint64_t)OPD2404_TOUCH_TP_RAW_MAX_X * dh + dw / 2ULL) / dw);
    } else {
        used_h = OPD2404_TOUCH_TP_RAW_MAX_Y;
        used_w = (uint32_t)(((uint64_t)OPD2404_TOUCH_TP_RAW_MAX_Y * dw + dh / 2ULL) / dh);
    }
    uint32_t off_x = (OPD2404_TOUCH_TP_RAW_MAX_X - used_w) / 2u;
    uint32_t off_y = (OPD2404_TOUCH_TP_RAW_MAX_Y - used_h) / 2u;
    uint32_t tx = off_x + (uint32_t)(((uint64_t)(uint32_t)p.x * (uint64_t)used_w + dw / 2ULL) / dw);
    uint32_t ty = off_y + (uint32_t)(((uint64_t)(uint32_t)p.y * (uint64_t)used_h + dh / 2ULL) / dh);
    if (tx > OPD2404_TOUCH_TP_RAW_MAX_X) tx = OPD2404_TOUCH_TP_RAW_MAX_X;
    if (ty > OPD2404_TOUCH_TP_RAW_MAX_Y) ty = OPD2404_TOUCH_TP_RAW_MAX_Y;
    if (out_x) *out_x = tx;
    if (out_y) *out_y = ty;
}

static inline void opd2404_touch_tp_step(PadTouchTpState *st,
                                         uint32_t rotation_deg,
                                         unsigned raw_count,
                                         const int *ids,
                                         const int *xs,
                                         const int *ys,
                                         const int *ws,
                                         uint64_t now_ms,
                                         bool mt_enabled,
                                         PadTouchTpOutput *out) {
    if (!st || !out) return;
    memset(out, 0, sizeof(*out));

    if (st->fallback_button_down) {
        /* 兼容鼠标模式短按释放帧上次发送失败：本帧优先补发 btn=0 解除卡键 */
        out->frames[0][0] = 0x02u;
        out->frames[0][1] = 0x00u;
        out->lens[0] = 8u;
        out->frame_count = 1u;
        st->fallback_button_down = false;
        st->have_prev1 = false;
        st->fallback_tap_candidate = false;
        st->fallback_tap_moved = false;
        st->count = 0u;
        memset(st->active, 0, sizeof(st->active));
        return;
    }

    PadTouchTpPoint next[OPD2404_TOUCH_TP_MAX_FINGERS];
    unsigned n = 0u;
    bool filtered_palm = false;
    for (unsigned i = 0; i < raw_count && n < OPD2404_TOUCH_TP_MAX_FINGERS; ++i) {
        if (ws && ws[i] >= OPD2404_TOUCH_TP_PALM_DIAMETER) {
            /* 滤除大面积手掌误触 */
            filtered_palm = true;
            continue;
        }
        uint32_t tx = 0u, ty = 0u;
        opd2404_touch_tp_map_isotropic(rotation_deg, xs[i], ys[i], &tx, &ty);
        next[n].id = (uint8_t)(ids[i] & 0xFF);
        next[n].x = (uint16_t)tx;
        next[n].y = (uint16_t)ty;
        ++n;
    }

    if (mt_enabled) {
        /* 回退模式切换或初始化完成进入 MT 的瞬间，重置 MT 接触生命周期以确保首段手势发送 STATE_MAKE */
        if (!st->last_mt_enabled) {
            st->mt_count = 0u;
            memset(st->mt_active, 0, sizeof(st->mt_active));
        }
        uint8_t fingers[10u * 9u];
        unsigned out_count = 0u;
        for (unsigned i = 0; i < n && out_count < 10u; ++i) {
            uint8_t state = opd2404_touch_tp_contains(st->mt_active, st->mt_count, next[i].id)
                                ? OPD2404_TOUCH_TP_STATE_TOUCH
                                : OPD2404_TOUCH_TP_STATE_MAKE;
            opd2404_touch_tp_pack_finger(fingers + (size_t)out_count * 9u, next[i], state);
            ++out_count;
        }
        for (unsigned i = 0; i < st->mt_count && out_count < 10u; ++i) {
            if (opd2404_touch_tp_contains(next, n, st->mt_active[i].id)) continue;
            opd2404_touch_tp_pack_finger(fingers + (size_t)out_count * 9u,
                                         st->mt_active[i],
                                         OPD2404_TOUCH_TP_STATE_LIFT);
            ++out_count;
        }
        if (out_count > 0u) {
            opd2404_touch_tp_build_frame(st, fingers, out_count, now_ms, 1ULL,
                                         out->frames[0], &out->lens[0]);
            out->frame_count = 1u;
            if (n == 0u) {
                opd2404_touch_tp_build_frame(st, NULL, 0u, now_ms, 10ULL,
                                             out->frames[1], &out->lens[1]);
                out->frame_count = 2u;
            }
        }
        st->mt_count = n;
        for (unsigned i = 0; i < n; ++i) {
            st->mt_active[i] = next[i];
        }
        st->last_mt_enabled = true;
        st->have_prev1 = false;
        st->fallback_tap_candidate = false;
        st->fallback_tap_moved = false;
    } else {
        /* 切离 MT 进入回退模式时清空 MT 活跃接触集，避免后续恢复 MT 时缺失 STATE_MAKE */
        if (st->last_mt_enabled) {
            st->mt_count = 0u;
            memset(st->mt_active, 0, sizeof(st->mt_active));
            st->have_prev1 = false;
            st->fallback_tap_candidate = false;
            st->fallback_tap_moved = false;
        }
        st->last_mt_enabled = false;
        /* MT 尚未 leash 前的相对鼠标位移回退与轻点左键合成 */
        if (n == 1u) {
            if (st->have_prev1 && st->prev1_id == next[0].id) {
                int32_t total_dx = (int32_t)next[0].x - st->fallback_tap_start_x;
                int32_t total_dy = (int32_t)next[0].y - st->fallback_tap_start_y;
                if (total_dx < 0) total_dx = -total_dx;
                if (total_dy < 0) total_dy = -total_dy;
                if (total_dx + total_dy > OPD2404_TOUCH_TP_FALLBACK_TAP_MAX_MOVE) {
                    st->fallback_tap_moved = true;
                    st->fallback_tap_candidate = false;
                }
                int32_t dx = ((int32_t)next[0].x - st->prev1_x) / 2;
                int32_t dy = ((int32_t)next[0].y - st->prev1_y) / 2;
                if (dx != 0 || dy != 0) {
                    int8_t cdx = opd2404_touch_tp_clamp8(dx);
                    int8_t cdy = opd2404_touch_tp_clamp8(dy);
                    out->frames[0][0] = 0x02u;
                    out->frames[0][1] = 0x00u;
                    out->frames[0][2] = (uint8_t)cdx;
                    out->frames[0][3] = (uint8_t)cdy;
                    out->lens[0] = 8u;
                    out->frame_count = 1u;
                    st->prev1_x += (int32_t)cdx * 2;
                    st->prev1_y += (int32_t)cdy * 2;
                }
            } else {
                st->have_prev1 = true;
                st->prev1_id = next[0].id;
                st->prev1_x = (int32_t)next[0].x;
                st->prev1_y = (int32_t)next[0].y;
                if (st->count == 0u) {
                    st->fallback_tap_candidate = true;
                    st->fallback_tap_moved = false;
                    st->fallback_tap_id = next[0].id;
                    st->fallback_tap_down_ms = now_ms;
                    st->fallback_tap_start_x = (int32_t)next[0].x;
                    st->fallback_tap_start_y = (int32_t)next[0].y;
                } else {
                    st->fallback_tap_candidate = false;
                    st->fallback_tap_moved = false;
                }
            }
        } else if (n == 0u) {
            if (filtered_palm) {
                st->fallback_tap_candidate = false;
                st->fallback_tap_moved = true;
            }
            if (st->fallback_tap_candidate && !st->fallback_tap_moved &&
                now_ms >= st->fallback_tap_down_ms &&
                (now_ms - st->fallback_tap_down_ms) <= OPD2404_TOUCH_TP_FALLBACK_TAP_MAX_MS) {
                out->frames[0][0] = 0x02u;
                out->frames[0][1] = 0x01u;
                out->lens[0] = 8u;
                out->frames[1][0] = 0x02u;
                out->frames[1][1] = 0x00u;
                out->lens[1] = 8u;
                out->frame_count = 2u;
            }
            st->have_prev1 = false;
            st->fallback_tap_candidate = false;
            st->fallback_tap_moved = false;
        } else {
            st->have_prev1 = false;
            st->fallback_tap_candidate = false;
            st->fallback_tap_moved = false;
        }
    }

    st->count = n;
    for (unsigned i = 0; i < n; ++i) {
        st->active[i] = next[i];
    }
}

static inline bool opd2404_touch_wake_allowed(bool lid_closed, bool wake_enabled, bool sleep_in_progress) {
    return !lid_closed && wake_enabled && !sleep_in_progress;
}

static inline bool opd2404_touch_lid_blocks_input(bool lid_closed) {
    return lid_closed;
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_PAD_TOUCH_TRACKPAD_POLICY_H */
