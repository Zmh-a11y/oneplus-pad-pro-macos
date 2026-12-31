// SPDX-License-Identifier: BSD-2-Clause-Patent
// OnePlus Pad Pro (OPD2404) Track 2 音频 17 节点原生音量曲线与独立时钟页布局单测。
#include <cassert>
#include <cmath>
#include <cstdint>
#include <cstdio>

#include "PadAudioClock.h"
#include "PadAudioDsp.h"
#include "PadAudioVolume.h"

static_assert(sizeof(PadAudioClockEntry) == 48u, "PadAudioClockEntry ABI size must remain 48B");
static_assert(1536u + 4u * sizeof(PadAudioClockEntry) <= 1728u,
              "4 clock slots (Speaker/DP/HPH/Mic) must fit in control page before DSP offset 1728");

// Exercise the actual DSP paths, including negative samples and exact zero,
// independently of the volume curve's approximation to dB.
static void checkSignedSamples(uint32_t volume) {
    PadAudioDsp dsp{};
    pad_audio_dsp_init(&dsp);
    PadAudioDspParams p = dsp.params;
    p.preset = PAD_DSP_PRESET_OFF;
    p.mic_hpf = p.mic_ns = 0;
    p.spin_deg = 0;
    pad_audio_dsp_set_params(&dsp, &p);
    const PadAudioDspRuntime rt{volume, 0, 0, 500, 0, 0};
    const double gain = double(pad_audio_dsp_volume_gain_q30(volume)) / (1u << 30);
    for (int base = -32768; base < 32768; base += 256) {
        int32_t in[512], out[2048];
        int16_t mic[512];
        for (int i = 0; i < 256; ++i) {
            const int sample = base + i;
            in[2*i] = sample * 8192;
            in[2*i+1] = (-sample - 1) * 8192;
            mic[2*i] = mic[2*i+1] = static_cast<int16_t>(sample);
        }
        pad_audio_dsp_process_speaker(&dsp, in, out, 256, &rt, 0, 0);
        pad_audio_dsp_process_mic(&dsp, mic, 256, &rt);
        for (int i = 0; i < 256; ++i) {
            for (int ch = 0; ch < 2; ++ch) {
                const double q27 = 0.5 * in[2*i+ch] * gain;
                const double q31 = 16.0 * std::round(q27);
                const auto expected = static_cast<int32_t>(std::fmax(-2147483647.0, q31));
                assert(out[8*i+ch] == expected);
                assert(out[8*i+2+ch] == expected);
                assert(out[8*i+6-ch] == expected);
                // Outside the microphone limiter's soft knee, unity is exact.
                if (std::abs(base + i) <= 27587) assert(mic[2*i+ch] == base + i);
            }
        }
    }
}

int main() {
    // 1) 验证 Apple 17 节点 (-72..0 dB) 16 格粗步精确落点
    const float expectedNodes[17] = {
        -72.0f, -51.0f, -48.5f, -46.0f, -43.5f, -40.5f, -37.5f, -34.5f,
        -31.0f, -27.5f, -24.0f, -20.0f, -16.0f, -12.0f,  -8.0f,  -4.0f, 0.0f
    };
    for (unsigned step = 0u; step <= 16u; ++step) {
        const float scalar = float(step) / 16.0f;
        const float db = pad_audio_vol_scalar_to_db(scalar);
        assert(std::fabs(db - expectedNodes[step]) < 1e-4f);
        const float rt = pad_audio_vol_db_to_scalar(db);
        assert(std::fabs(rt - scalar) < 1e-4f);
    }

    // 2) 验证 64 微步整数映射严格单调且零静音精确为 0
    assert(pad_audio_vol_raw_gain_q24(0u, false) == 0u);
    assert(pad_audio_vol_raw_gain_q24(32u, true) == 0u);
    assert(pad_audio_vol_raw_gain_q24(64u, false) == PAD_AUDIO_VOL_UNITY_Q24);
    int32_t prevDb8 = -10000;
    uint32_t prevG24 = 0u;
    for (uint32_t raw = 0u; raw <= PAD_AUDIO_VOL_RAW_MAX; ++raw) {
        const int32_t db8 = pad_audio_vol_raw_db8(raw);
        const uint32_t g24 = pad_audio_vol_raw_gain_q24(raw, false);
        assert(db8 > prevDb8);
        if (raw > 0u) assert(g24 > prevG24);
        prevDb8 = db8;
        prevG24 = g24;
    }

    // 3) 验证连续标量全域单调性、往返精度 < 1e-4、以及与内核 DSP pad_audio_dsp_volume_gain_q30 一致性
    assert(pad_audio_vol_scalar_to_gain(0.0f) == 0.0f);
    assert(pad_audio_dsp_volume_gain_q30(0u) == 0);
    assert(pad_audio_dsp_volume_gain_q30(1000u) == PAD_AUDIO_VOL_UNITY_Q30);

    float prevDb = -100.0f;
    int32_t prevQ30 = -1;
    for (uint32_t m = 1u; m <= 1000u; ++m) {
        const float s = float(m) / 1000.0f;
        const float db = pad_audio_vol_scalar_to_db(s);
        assert(db > prevDb);
        prevDb = db;

        const float back = pad_audio_vol_db_to_scalar(db);
        assert(std::fabs(back - s) < 1e-4f);

        const int32_t dspQ30 = pad_audio_dsp_volume_gain_q30(m);
        const int32_t hdrQ30 = pad_audio_vol_milli_to_gain_q30(m);
        assert(dspQ30 == hdrQ30);
        assert(dspQ30 >= prevQ30);
        prevQ30 = dspQ30;

        const float halGain = pad_audio_vol_scalar_to_gain(s);
        const float dspGain = float(dspQ30) / float(PAD_AUDIO_VOL_UNITY_Q30);
        const float relErr = std::fabs(halGain - dspGain) / (halGain > 1e-5f ? halGain : 1e-5f);
        assert(relErr < 0.005f);
    }

    // 4) 验证夜间极低音量区存在（-72..-51 dB）且 50% 对应 -31 dB，75% 对应 -16 dB
    assert(std::fabs(pad_audio_vol_scalar_to_db(0.03125f) - (-61.5f)) < 1e-3f);
    assert(std::fabs(pad_audio_vol_scalar_to_db(0.5f) - (-31.0f)) < 1e-3f);
    assert(std::fabs(pad_audio_vol_scalar_to_db(0.75f) - (-16.0f)) < 1e-3f);

    checkSignedSamples(1000);
    checkSignedSamples(500);
    checkSignedSamples(1);
    checkSignedSamples(0);
    std::printf("pad_audio_volume_hal_test: ALL PASSED\n");
    return 0;
}
