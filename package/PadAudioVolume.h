/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * OnePlus Pad Pro (OPD2404) Apple 原生 17 节点（16 粗格 / 64 微步，-72.0 .. 0.0 dB）
 * 音量曲线映射头文件。
 *
 * 特点：
 *   - 零内核依赖，同时兼容 -std=c11 与 -std=c++17（-Wall -Wextra -Werror 零警告）
 *   - 内核态（PadAudioDsp.c）仅使用纯 64 位整数定点运算（零浮点 / 零 NEON 指令）
 *   - 用户态 CoreAudio HAL（PadAudioPlugIn.c）与内核 DSP 共享同一套 17 节点曲线真值源
 */
#ifndef PAD_AUDIO_VOLUME_H
#define PAD_AUDIO_VOLUME_H

#include <stdbool.h>
#include <stdint.h>

#if !defined(KERNEL) && !defined(XNU_KERNEL_PRIVATE)
#include <math.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define PAD_AUDIO_VOL_STEPS      16u
#define PAD_AUDIO_VOL_NODES      17u
#define PAD_AUDIO_VOL_RAW_MAX    64u
#define PAD_AUDIO_VOL_MIN_DB_INT (-72)
#define PAD_AUDIO_VOL_MIN_DB     (-72.0f)
#define PAD_AUDIO_VOL_UNITY_Q24  (1u << 24)
#define PAD_AUDIO_VOL_UNITY_Q30  (1073741824)

/*
 * Apple 原生 17 节点音量曲线（单位：1/8 dB，确保每个 1/4 微步精确为整数）：
 *   [-72.0, -51.0, -48.5, -46.0, -43.5, -40.5, -37.5, -34.5,
 *    -31.0, -27.5, -24.0, -20.0, -16.0, -12.0,  -8.0,  -4.0, 0.0] dB
 */
static const int16_t kPadAudioVolStepDb8[PAD_AUDIO_VOL_NODES] = {
    -576, -408, -388, -368, -348, -324, -300, -276,
    -248, -220, -192, -160, -128,  -96,  -64,  -32, 0
};

/* 64 档微步（0..64）到 1/8 dB 的精确分段线性映射 */
static inline int32_t pad_audio_vol_raw_db8(uint32_t raw) {
    if (raw >= PAD_AUDIO_VOL_RAW_MAX) return 0;
    const uint32_t step = raw >> 2;
    const uint32_t quarter = raw & 3u;
    const int32_t lo = (int32_t)kPadAudioVolStepDb8[step];
    const int32_t hi = (int32_t)kPadAudioVolStepDb8[step + 1u];
    return lo + ((hi - lo) * (int32_t)quarter) / 4;
}

/* 64 档微步（0..64）到 Q24 线性增益（0 或 mute 时严格数字零静音） */
static inline uint32_t pad_audio_vol_raw_gain_q24(uint32_t raw, bool mute) {
    if (mute || raw == 0u) return 0u;
    if (raw >= PAD_AUDIO_VOL_RAW_MAX) return PAD_AUDIO_VOL_UNITY_Q24;
    uint64_t g = 1ULL << 32;
    for (int32_t k = pad_audio_vol_raw_db8(raw); k < 0; ++k) {
        /* round(2^31 * 10^(-1/160)) = 2116800189 */
        g = (g * 2116800189ULL + (1ULL << 30)) >> 31;
    }
    return (uint32_t)((g + 128ULL) >> 8);
}

/* 整数千分比标量 volume_milli (0..1000) -> 有符号 Q8 分贝值（1 dB = 256） */
static inline int32_t pad_audio_vol_milli_to_db_q8(uint32_t volume_milli) {
    if (volume_milli == 0u) return (int32_t)kPadAudioVolStepDb8[0] * 32;
    if (volume_milli >= 1000u) return 0;
    const uint32_t pos = volume_milli * PAD_AUDIO_VOL_STEPS; /* 0..16000 */
    const uint32_t idx = pos / 1000u;                        /* 0..15 */
    const uint32_t rem = pos % 1000u;                        /* 0..999 */
    const int32_t lo_q8 = (int32_t)kPadAudioVolStepDb8[idx] * 32;
    const int32_t hi_q8 = (int32_t)kPadAudioVolStepDb8[idx + 1u] * 32;
    return lo_q8 + (int32_t)(((int64_t)(hi_q8 - lo_q8) * (int64_t)rem) / 1000LL);
}

/* 4 阶极小极大逼近 2^x (frac_q24 in [0, 1<<24)) -> Q30（误差 < 2e-6，纯整数） */
static inline int64_t pad_audio_vol_pow2_frac_q30(int64_t frac_q24) {
    const int64_t x = frac_q24;
    const int64_t x2 = (x * x) >> 24;
    const int64_t x3 = (x2 * x) >> 24;
    const int64_t x4 = (x2 * x2) >> 24;
    const int64_t res = 16777216LL
        + ((11629080LL * x)  >> 24)
        + (( 4030332LL * x2) >> 24)
        + ((  931204LL * x3) >> 24)
        + ((  161365LL * x4) >> 24);
    return res << 6;
}

/* 有符号 Q8 分贝值 -> Q30 线性增益（纯整数，[-96, +24] dB） */
static inline int32_t pad_audio_vol_db_q8_to_gain_q30(int32_t db_q8) {
    if (db_q8 <= -96 * 256) return 0;
    if (db_q8 > 24 * 256) db_q8 = 24 * 256;
    const int64_t exp_q24 = ((int64_t)db_q8 * 2786635LL) >> 8;
    int32_t whole = (int32_t)(exp_q24 >> 24);
    int64_t frac = exp_q24 - ((int64_t)whole * 16777216LL);
    if (frac < 0) {
        frac += 16777216LL;
        whole -= 1;
    }
    int64_t g = pad_audio_vol_pow2_frac_q30(frac);
    if (whole >= 0) {
        if (whole >= 3) return 0x7fffffff;
        g <<= whole;
    } else {
        const int32_t sh = -whole;
        if (sh >= 31) return 0;
        g >>= sh;
    }
    if (g > 0x7fffffffLL) g = 0x7fffffffLL;
    return (int32_t)g;
}

/* volume_milli (0..1000) -> Q30 线性增益（0 严格返回数字零静音，1000 返回 1<<30） */
static inline int32_t pad_audio_vol_milli_to_gain_q30(uint32_t volume_milli) {
    if (volume_milli == 0u) return 0;
    if (volume_milli >= 1000u) return PAD_AUDIO_VOL_UNITY_Q30;
    return pad_audio_vol_db_q8_to_gain_q30(pad_audio_vol_milli_to_db_q8(volume_milli));
}

#if !defined(KERNEL) && !defined(XNU_KERNEL_PRIVATE)
/* 用户态 CoreAudio HAL 浮点映射：scalar [0.0..1.0] <-> dB [-72.0..0.0] <-> gain [0.0..1.0] */
static inline float pad_audio_vol_scalar_to_db(float scalar) {
    if (scalar <= 0.0f) return PAD_AUDIO_VOL_MIN_DB;
    if (scalar >= 1.0f) return 0.0f;
    const float scaled = scalar * (float)PAD_AUDIO_VOL_STEPS;
    uint32_t idx = (uint32_t)scaled;
    if (idx >= PAD_AUDIO_VOL_STEPS) return 0.0f;
    const float frac = scaled - (float)idx;
    const float lo = (float)kPadAudioVolStepDb8[idx] * 0.125f;
    const float hi = (float)kPadAudioVolStepDb8[idx + 1u] * 0.125f;
    return lo + (hi - lo) * frac;
}

static inline float pad_audio_vol_db_to_scalar(float db) {
    if (db <= PAD_AUDIO_VOL_MIN_DB) return 0.0f;
    if (db >= 0.0f) return 1.0f;
    for (uint32_t i = 0u; i < PAD_AUDIO_VOL_STEPS; ++i) {
        const float lo = (float)kPadAudioVolStepDb8[i] * 0.125f;
        const float hi = (float)kPadAudioVolStepDb8[i + 1u] * 0.125f;
        if (db <= hi || i + 1u == PAD_AUDIO_VOL_STEPS) {
            const float span = hi - lo;
            const float frac = span > 0.0f ? (db - lo) / span : 0.0f;
            float s = ((float)i + frac) / (float)PAD_AUDIO_VOL_STEPS;
            if (s < 0.0f) s = 0.0f;
            if (s > 1.0f) s = 1.0f;
            return s;
        }
    }
    return 1.0f;
}

static inline float pad_audio_vol_scalar_to_gain(float scalar) {
    if (scalar <= 0.0f) return 0.0f;
    if (scalar >= 1.0f) return 1.0f;
    return powf(10.0f, pad_audio_vol_scalar_to_db(scalar) / 20.0f);
}

/* 内置扬声器音量/静音持久化状态编解码（16 字节定长小端，含魔数、版本与异或校验） */
#define PAD_AUDIO_STATE_MAGIC   0x50414456u /* 'PADV' */
#define PAD_AUDIO_STATE_VERSION 1u
#define PAD_AUDIO_STATE_BYTES   16u

typedef struct {
    float volume;
    float volume_l;
    float volume_r;
    uint32_t mute;
} PadAudioPersistedState;

static inline uint16_t pad_audio_clamp_scalar_milli(float v) {
    if (isnan(v)) return 1000u; /* NaN 回退安全默认 */
    if (v <= 0.0f) return 0u;
    if (v >= 1.0f) return 1000u;
    return (uint16_t)(v * 1000.0f + 0.5f);
}

static inline void pad_audio_state_encode(const PadAudioPersistedState *st, uint8_t out[PAD_AUDIO_STATE_BYTES]) {
    if (!st || !out) return;
    const uint16_t vm = pad_audio_clamp_scalar_milli(st->volume);
    const uint16_t vl = pad_audio_clamp_scalar_milli(st->volume_l);
    const uint16_t vr = pad_audio_clamp_scalar_milli(st->volume_r);
    const uint16_t flags = (st->mute ? 1u : 0u);
    const uint32_t w0 = PAD_AUDIO_STATE_MAGIC;
    const uint32_t w1 = ((uint32_t)PAD_AUDIO_STATE_VERSION) | ((uint32_t)flags << 16);
    const uint32_t w2 = ((uint32_t)vm) | ((uint32_t)vl << 16);
    const uint32_t acc = w0 ^ w1 ^ w2 ^ (uint32_t)vr;
    const uint16_t chk = (uint16_t)((acc ^ (acc >> 16)) & 0xffffu);
    const uint32_t w3 = ((uint32_t)vr) | ((uint32_t)chk << 16);
    const uint32_t words[4] = { w0, w1, w2, w3 };
    for (unsigned i = 0u; i < 4u; ++i) {
        out[i * 4u + 0u] = (uint8_t)(words[i] & 0xffu);
        out[i * 4u + 1u] = (uint8_t)((words[i] >> 8) & 0xffu);
        out[i * 4u + 2u] = (uint8_t)((words[i] >> 16) & 0xffu);
        out[i * 4u + 3u] = (uint8_t)((words[i] >> 24) & 0xffu);
    }
}

static inline bool pad_audio_state_decode(const uint8_t *buf, uint32_t len, PadAudioPersistedState *out) {
    if (!buf || !out || len != PAD_AUDIO_STATE_BYTES) return false;
    uint32_t words[4];
    for (unsigned i = 0u; i < 4u; ++i) {
        words[i] = ((uint32_t)buf[i * 4u + 0u]) |
                   ((uint32_t)buf[i * 4u + 1u] << 8) |
                   ((uint32_t)buf[i * 4u + 2u] << 16) |
                   ((uint32_t)buf[i * 4u + 3u] << 24);
    }
    const uint32_t w0 = words[0], w1 = words[1], w2 = words[2], w3 = words[3];
    if (w0 != PAD_AUDIO_STATE_MAGIC || (w1 & 0xffffu) != PAD_AUDIO_STATE_VERSION) return false;
    const uint16_t flags = (uint16_t)(w1 >> 16);
    if ((flags & ~1u) != 0u) return false;
    const uint16_t vm = (uint16_t)(w2 & 0xffffu);
    const uint16_t vl = (uint16_t)(w2 >> 16);
    const uint16_t vr = (uint16_t)(w3 & 0xffffu);
    const uint16_t chk = (uint16_t)(w3 >> 16);
    const uint32_t acc = w0 ^ w1 ^ w2 ^ (uint32_t)vr;
    const uint16_t expect = (uint16_t)((acc ^ (acc >> 16)) & 0xffffu);
    if (chk != expect || vm > 1000u || vl > 1000u || vr > 1000u) return false;
    out->volume = (float)vm / 1000.0f;
    out->volume_l = (float)vl / 1000.0f;
    out->volume_r = (float)vr / 1000.0f;
    out->mute = (flags & 1u) ? 1u : 0u;
    return true;
}
#endif /* !KERNEL && !XNU_KERNEL_PRIVATE */

#ifdef __cplusplus
}
#endif

#endif /* PAD_AUDIO_VOLUME_H */
