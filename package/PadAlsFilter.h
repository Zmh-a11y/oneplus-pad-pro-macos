/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）TCS3701 环境光传感器平滑与防跳变纯 C/C++ 滤波算法。
 * 对标 OPPO Pad Mini 室内自动亮度防跳变优化：
 *   - 3 点滑动中值滤波消除单帧遮挡/闪烁尖峰；
 *   - 指数平滑（IIR）避免阶梯式亮度抖动；
 *   - 滞回阈值 + 最小推送间隔（150 ms）与大变化加速（连续 2 帧一致即快速响应）；
 *   - 心跳保活间隔 1500 ms，避免静止光照下无意义 HID 上报唤醒。
 */
#ifndef OPD2404_ALS_FILTER_H
#define OPD2404_ALS_FILTER_H

#include <stdbool.h>
#include <stdint.h>

#define OPD2404_ALS_MAX_MLUX          100000000
#define OPD2404_ALS_MIN_PUSH_MS       150ULL
#define OPD2404_ALS_KEEPALIVE_MS      1500ULL
#define OPD2404_ALS_STALE_WINDOW_MS   1500ULL
#define OPD2404_ALS_SPIKE_RATIO       4

typedef struct {
    bool initialized;
    int32_t ring[3];
    unsigned count;
    unsigned index;
    int32_t ema_mlux;
    int32_t last_pushed_mlux;
    uint64_t last_push_ms;
    uint64_t last_sample_ms;
    uint8_t step_confirm;
} PadAlsFilter;

static inline int32_t opd2404_als_clamp(int32_t mlux) {
    if (mlux < 0) return 0;
    if (mlux > OPD2404_ALS_MAX_MLUX) return OPD2404_ALS_MAX_MLUX;
    return mlux;
}

static inline int32_t opd2404_als_median3(int32_t a, int32_t b, int32_t c) {
    if (a > b) { int32_t t = a; a = b; b = t; }
    if (b > c) { int32_t t = b; b = c; c = t; }
    if (a > b) { int32_t t = a; a = b; b = t; }
    return b;
}

static inline int32_t opd2404_als_threshold(int32_t ref_mlux) {
    if (ref_mlux <= 5000) return 1200;     /* <= 5 lux：暗光区间防频闪抖动 */
    if (ref_mlux <= 25000) return 2500;    /* 5..25 lux：弱光室内稳态防跳变 */
    if (ref_mlux <= 200000) return ref_mlux / 12; /* 25..200 lux：约 8% 相对滞回 */
    return ref_mlux / 10;                  /* > 200 lux：10% 相对滞回 */
}

static inline void opd2404_als_filter_init(PadAlsFilter *f) {
    if (!f) return;
    f->initialized = false;
    f->ring[0] = f->ring[1] = f->ring[2] = 0;
    f->count = 0;
    f->index = 0;
    f->ema_mlux = 0;
    f->last_pushed_mlux = -1;
    f->last_push_ms = 0;
    f->last_sample_ms = 0;
    f->step_confirm = 0;
}

/*
 * 输入一帧原始光照度（mlux）与单调毫秒时间戳，返回 true 时写出应推送的平滑光照度 *out_mlux。
 */
static inline bool opd2404_als_filter_push(PadAlsFilter *f, int32_t raw_mlux, uint64_t now_ms, int32_t *out_mlux) {
    if (!f) return false;
    int32_t clamped = opd2404_als_clamp(raw_mlux);

    if (!f->initialized) {
        f->initialized = true;
        f->ring[0] = f->ring[1] = f->ring[2] = clamped;
        f->count = 3;
        f->index = 0;
        f->ema_mlux = clamped;
        f->last_pushed_mlux = clamped;
        f->last_push_ms = now_ms;
        f->last_sample_ms = now_ms;
        f->step_confirm = 0;
        if (out_mlux) *out_mlux = clamped;
        return true;
    }

    uint64_t sample_gap = (now_ms >= f->last_sample_ms) ? (now_ms - f->last_sample_ms) : 0ULL;
    f->last_sample_ms = now_ms;

    if (sample_gap >= OPD2404_ALS_STALE_WINDOW_MS) {
        /* 长间隔后的 on-change 单帧稳定跃迁：刷新过期的 3 点中值窗口，避免被旧值永久吞掉 */
        f->ring[0] = f->ring[1] = f->ring[2] = clamped;
        f->count = 3u;
        f->index = 0u;
        f->step_confirm = 0u;
        f->ema_mlux = clamped;
    } else {
        f->ring[f->index] = clamped;
        f->index = (f->index + 1u) % 3u;
        if (f->count < 3u) f->count++;

        int32_t med = (f->count >= 3u)
            ? opd2404_als_median3(f->ring[0], f->ring[1], f->ring[2])
            : clamped;

        /* 识别单帧剧烈跳变（如手指掠过或室内灯光瞬时反射）：要求连续 2 帧确认，否则仅沿中值缓变 */
        int32_t diff_from_ema = med >= f->ema_mlux ? (med - f->ema_mlux) : (f->ema_mlux - med);
        int32_t big_thresh = (f->ema_mlux > 10000) ? (f->ema_mlux / 2) : 10000;
        if (diff_from_ema >= big_thresh) {
            if (f->step_confirm < 2u) f->step_confirm++;
        } else {
            f->step_confirm = 0;
        }

        /* 平滑系数：确认持续大变化时加速收敛（1/2），日常波动慢速平滑（1/4） */
        int64_t next_ema = (f->step_confirm >= 2u)
            ? ((int64_t)f->ema_mlux + (int64_t)med) / 2
            : ((int64_t)f->ema_mlux * 3 + (int64_t)med) / 4;
        f->ema_mlux = opd2404_als_clamp((int32_t)next_ema);
    }

    int32_t delta = f->ema_mlux >= f->last_pushed_mlux
        ? (f->ema_mlux - f->last_pushed_mlux)
        : (f->last_pushed_mlux - f->ema_mlux);
    int32_t thresh = opd2404_als_threshold(f->last_pushed_mlux);
    uint64_t elapsed = (now_ms >= f->last_push_ms) ? (now_ms - f->last_push_ms) : 0ULL;

    bool should_push = false;
    if (delta >= thresh && elapsed >= OPD2404_ALS_MIN_PUSH_MS) {
        should_push = true;
    } else if (elapsed >= OPD2404_ALS_KEEPALIVE_MS && delta > 0) {
        should_push = true;
    }

    if (should_push) {
        f->last_pushed_mlux = f->ema_mlux;
        f->last_push_ms = now_ms;
        if (out_mlux) *out_mlux = f->ema_mlux;
        return true;
    }
    return false;
}

#endif /* OPD2404_ALS_FILTER_H */
