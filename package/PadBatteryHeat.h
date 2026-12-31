// SPDX-License-Identifier: BSD-2-Clause-Patent
// 原厂级电池高温安全关机判定，对齐 oplus_chg_v2.ko 中的 oplus_comm_tbatt_power_off_kthread：
// 每 5 秒采样一次；超过紧急阈值（77.0 °C）连续 6 次，或超过高温阈值（72.0 °C）连续 18 次，
// 触发安全关机。任意一次读数回落至阈值及以下即清零对应计数。
#pragma once
#include <stdint.h>

struct PadBatteryHeat {
    static constexpr int32_t kHigh = 720;       // live.dts: oplus_spec,poweroff_high_batt_temp = 0x2d0 (0.1 °C)
    static constexpr int32_t kEmergency = 770;  // live.dts: oplus_spec,poweroff_emergency_batt_temp = 0x302 (0.1 °C)
    static constexpr unsigned kHighLooks = 18, kEmergencyLooks = 6, kPauseMs = 5000;
    uint64_t next = 0;
    uint64_t last = 0;
    bool hasLast = false;
    unsigned high = 0, emergency = 0;

    void reset() {
        next = 0;
        last = 0;
        hasLast = false;
        high = 0;
        emergency = 0;
    }

    // centi 为 0.01 °C 单位电池温度，pause 为与 now 同单位的 5 秒节流间隔。
    // 充电期高频采样时，未到节流点的读数直接忽略不计入连续次数；
    // 两次采样间隔超过 6 * pause 时先清零旧高温连续计数，再计本次样本。
    bool look(uint64_t now, uint64_t pause, int32_t centi) {
        if (now < next) return false;
        if (hasLast && pause > 0 && now >= last && pause <= UINT64_MAX / 6ULL && (now - last) > 6ULL * pause) {
            high = 0;
            emergency = 0;
        }
        last = now;
        hasLast = true;
        next = now + pause;
        const int32_t t = centi / 10;
        emergency = t > kEmergency ? emergency + 1 : 0;
        high = t > kHigh ? high + 1 : 0;
        return high >= kHighLooks || emergency >= kEmergencyLooks;
    }
};
