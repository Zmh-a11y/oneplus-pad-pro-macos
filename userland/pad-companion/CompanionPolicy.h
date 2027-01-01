/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）状态栏控制面板核心纯 C 策略与遥测计算模块。
 * 无框架依赖，供 PadCompanion.m 包含及主机侧 C11/C++17 单元测试直接编译验证。
 */
#ifndef OPD2404_COMPANION_POLICY_H
#define OPD2404_COMPANION_POLICY_H

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define OPD2404_ROTATE_PREFS_DOMAIN      "org.opd2404.rotated"
#define OPD2404_ROTATE_PREFS_KEY         "Locked"
#define OPD2404_ROTATE_PREFS_DEGREES_KEY "LockedDegrees"
#define OPD2404_ROTATE_NOTIFY_NAME       "org.opd2404.rotated.prefs"
#define OPD2404_ROTATE_DID_CHANGE_NOTIFY "org.opd2404.rotated.didChange"

#define OPD2404_OSK_PREFS_DOMAIN          "org.opd2404.osk"
#define OPD2404_OSK_PREFS_MODE_KEY        "OskMode"
#define OPD2404_OSK_PREFS_LAYOUT_KEY      "TouchKeyboardLayout"
#define OPD2404_OSK_PREFS_STYLE_KEY       "TouchKeyboardStyle"
#define OPD2404_OSK_PREFS_TOUCH_VIS_KEY   "TouchKeyboardRestoreVisible"
#define OPD2404_OSK_PREFS_SYS_DESIRED_KEY "SystemOskDesired"
#define OPD2404_OSK_NOTIFY_NAME           "org.opd2404.osk.prefs"
#define OPD2404_OSK_MODE_NOTIFY_NAME      "org.opd2404.osk.mode"

/* 规范化半屏触控键盘形态键值，确保与 org.opd2404.osk 权威配置域同源 */
static inline const char *opd2404_companion_normalize_osk_layout(const char *mode_key) {
    if (mode_key && strcmp(mode_key, "floating") == 0) return "floating";
    return "docked";
}

/* 与 userland/osk/OskPolicy.h 中 PadOskPresentationCommand 数值严格保持一致 */
enum PadCompanionOskPresentationCommand {
    OPD2404_OSK_CMD_TOGGLE_PRESENTATION = 0,
    OPD2404_OSK_CMD_DOCKED = 1,
    OPD2404_OSK_CMD_FLOATING = 2,
    OPD2404_OSK_CMD_TOGGLE_LAYOUT_STYLE = 3,
    OPD2404_OSK_CMD_TOGGLE_VISIBILITY = 4
};

static inline uint64_t opd2404_osk_command_for_mode_key(const char *mode_key) {
    if (!mode_key || !*mode_key) return OPD2404_OSK_CMD_DOCKED;
    if (strcmp(mode_key, "floating") == 0) return OPD2404_OSK_CMD_FLOATING;
    if (strcmp(mode_key, "layout") == 0) return OPD2404_OSK_CMD_TOGGLE_LAYOUT_STYLE;
    if (strcmp(mode_key, "toggle") == 0) return OPD2404_OSK_CMD_TOGGLE_PRESENTATION;
    /* "docked" 与 "portrait" 均切回停靠自适应态（竖屏自动底部全宽、横屏底部停靠） */
    return OPD2404_OSK_CMD_DOCKED;
}

#define OPD2404_TORCH_BIN_PATH          "/private/var/ngpu/bin/pad-torch"
#define OPD2404_SYSCTL_POGO_MAC_KEYS    "hw.opd2404_pogo_mac_mods"
#define OPD2404_SYSCTL_PANEL_AUTO_MIN   "hw.opd2404_panel_auto_min_hz"
#define OPD2404_SYSCTL_TOUCH_ROTATION   "hw.opd2404_touch_rotation"
#define OPD2404_SYSCTL_CHARGE_LIMIT_PCT     "hw.opd2404_charge_limit_pct"
#define OPD2404_SYSCTL_CHARGE_POLICY_STATUS "hw.opd2404_charge_policy_status"
#define OPD2404_SYSCTL_CRASHLOG_STATUS      "hw.opd2404_crashlog_status"
#define OPD2404_SYSCTL_PEN_STATUS           "hw.opd2404_pen_status"
#define OPD2404_SYSCTL_NIGHT_SHIFT_K        "hw.opd2404_night_shift_kelvin"
#define OPD2404_SYSCTL_PANEL_HZ             "hw.opd2404_panel_hz"
#define OPD2404_SYSCTL_BRIGHTNESS           "hw.opd2404_brightness"
#define OPD2404_SYSCTL_GPU_MAX_LEVEL        "hw.opd2404_gpu_max_level"
#define OPD2404_SYSCTL_LPM                  "hw.opd2404_lpm"

#define OPD2404_COMPANION_PREF_KEEP_AWAKE      "KeepAwake"
#define OPD2404_COMPANION_PREF_REV_MOUSE       "ReverseMouseScroll"
#define OPD2404_COMPANION_PREF_REV_TRACKPAD    "ReverseTrackpadScroll"
#define OPD2404_COMPANION_PREF_SHOW_LIVE_TEXT  "ShowMenuBarTelemetry"
#define OPD2404_COMPANION_PREF_BETA_CHANNEL    "AllowPrereleaseUpdates"
#define OPD2404_COMPANION_PREF_DISABLE_AUTO_UPDATE "DisableAutoUpdateCheck"
#define OPD2404_COMPANION_PREF_BAR_CPU         "BarShowCpu"
#define OPD2404_COMPANION_PREF_BAR_MEM         "BarShowMemory"
#define OPD2404_COMPANION_PREF_BAR_NET         "BarShowNetwork"
#define OPD2404_COMPANION_PREF_BAR_POWER       "BarShowPower"
#define OPD2404_COMPANION_PREF_BAR_TEMP        "BarShowTemp"
#define OPD2404_COMPANION_PREF_BAR_NET_DUAL    "BarNetDualRow"
#define OPD2404_COMPANION_PREF_EXPAND_DETAILS  "PanelExpandDetails"
#define OPD2404_COMPANION_PREF_REFRESH_SEC     "RefreshIntervalSec"
#define OPD2404_COMPANION_PREF_FIT_WINDOWS     "AutoFitRotatedWindows"
#define OPD2404_COMPANION_PREF_REOPEN_WINDOWS  "ReopenWindowsOnRelogin"
#define OPD2404_COMPANION_PREF_OSK_LAYOUT      "OskPreferredLayout"
#define OPD2404_COMPANION_PREF_AUTO_SLEEP_SEC  "AutoSleepDelaySec"
#define OPD2404_AUTO_SLEEP_NOTIFY_NAME         "org.opd2404.powerd.autoSleep"
#define OPD2404_AUTO_SLEEP_STATE_VALID_BIT     (1ULL << 63)
#ifndef OPD2404_AUTO_SLEEP_DEFAULT_SEC
#define OPD2404_AUTO_SLEEP_DEFAULT_SEC         0
#endif
#ifndef OPD2404_POWERD_SOCKET_PATH
#define OPD2404_POWERD_SOCKET_PATH             "/private/var/run/opd2404-powerd.sock"
#endif
#define OPD2404_COMPANION_PREF_PERF_PROFILE    "PerfProfile"
#define OPD2404_PERF_NOTIFY_NAME               "org.opd2404.powerd.perfProfile"
#define OPD2404_PERF_STATE_VALID_BIT           (1ULL << 63)
#define OPD2404_PERF_DEFAULT_PROFILE           1
#define OPD2404_COMPANION_PREF_TOUCH_MODE      "TouchMode"
#define OPD2404_TOUCH_MODE_NOTIFY_NAME         "org.opd2404.powerd.touchMode"
#define OPD2404_TOUCH_MODE_STATE_VALID_BIT     (1ULL << 63)
#define OPD2404_TOUCH_MODE_DEFAULT             0
#define OPD2404_COMPANION_PREF_POGO_PALM_MS    "PogoPalmRejectMs"
#ifndef OPD2404_POGO_PALM_NOTIFY_NAME
#define OPD2404_POGO_PALM_NOTIFY_NAME          "org.opd2404.powerd.pogoPalmMs"
#endif
#ifndef OPD2404_POGO_PALM_STATE_VALID_BIT
#define OPD2404_POGO_PALM_STATE_VALID_BIT      (1ULL << 63)
#endif
#ifndef OPD2404_POGO_PALM_DEFAULT_MS
#define OPD2404_POGO_PALM_DEFAULT_MS           300
#endif
#define OPD2404_COMPANION_PREF_TOUCH_WAKE      "TouchWakeEnabled"
#ifndef OPD2404_TOUCH_WAKE_NOTIFY_NAME
#define OPD2404_TOUCH_WAKE_NOTIFY_NAME         "org.opd2404.powerd.touchWake"
#endif
#ifndef OPD2404_TOUCH_WAKE_STATE_VALID_BIT
#define OPD2404_TOUCH_WAKE_STATE_VALID_BIT     (1ULL << 63)
#endif
#ifndef OPD2404_TOUCH_WAKE_DEFAULT
#define OPD2404_TOUCH_WAKE_DEFAULT             1
#endif

#define OPD2404_SPARKLINE_CAP                  28u

typedef struct {
    int percent;          /* 0..100, <0 表示未知 */
    bool external_power;
    bool is_charging;
    bool fully_charged;
    int voltage_mv;       /* 毫伏，<=0 未知 */
    int current_ma;       /* 毫安，正为充、负为放，0 未知 */
    int temp_deci_c;      /* 十分之一摄氏度，INT32_MIN 未知 */
} PadBatteryMetrics;

typedef struct {
    int power_deci_w;     /* 十分之一瓦（绝对值），<0 未知 */
    bool fast_charge;     /* 充电功率 >= 18.0 W */
    bool valid_temp;
    int temp_deci_c;
} PadBatteryDerived;

typedef struct {
    uint64_t user;
    uint64_t system;
    uint64_t idle;
    uint64_t nice;
    bool valid;
} PadCpuTicks;

static inline int opd2404_clamp_percent(int cur, int max_val) {
    if (max_val <= 0 || cur < 0) return -1;
    int64_t pct = ((int64_t)cur * 100) / (int64_t)max_val;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return (int)pct;
}

static inline PadBatteryDerived opd2404_derive_battery(const PadBatteryMetrics *m) {
    PadBatteryDerived out;
    out.power_deci_w = -1;
    out.fast_charge = false;
    out.valid_temp = false;
    out.temp_deci_c = 0;
    if (!m) return out;

    if (m->voltage_mv > 0 && m->current_ma != 0) {
        int64_t v = (int64_t)m->voltage_mv;
        int64_t a = (int64_t)(m->current_ma < 0 ? -(int64_t)m->current_ma : (int64_t)m->current_ma);
        /* P(0.1W) = round(V(mV) * |I(mA)| / 100000) */
        int64_t dw = (v * a + 50000) / 100000;
        if (dw > 0 && dw <= 2000) { /* 合理上限 200.0 W */
            out.power_deci_w = (int)dw;
            if (m->is_charging && dw >= 180) {
                out.fast_charge = true;
            }
        }
    }

    if (m->temp_deci_c > -400 && m->temp_deci_c < 1200) {
        out.valid_temp = true;
        out.temp_deci_c = m->temp_deci_c;
    }
    return out;
}

/* PadBattery.cpp 按 IOPMPowerSource 规范上报 deci-Kelvin: (centi_c + 27315) / 10 */
static inline int opd2404_normalize_battery_temp_deci_c(int raw_deci_k) {
    if (raw_deci_k < 2331 || raw_deci_k > 3932) return INT32_MIN;
    int centi_c = raw_deci_k * 10 - 27315;
    return (centi_c >= 0) ? ((centi_c + 5) / 10) : ((centi_c - 5) / 10);
}

/* 返回 0..100 的 CPU 占用百分比，样本无效或增量归零时返回 -1 */
static inline int opd2404_cpu_usage_percent(const PadCpuTicks *prev, const PadCpuTicks *curr) {
    if (!prev || !curr || !prev->valid || !curr->valid) return -1;
    if (curr->user < prev->user || curr->system < prev->system ||
        curr->idle < prev->idle || curr->nice < prev->nice) {
        return -1;
    }
    double du = (double)(curr->user - prev->user);
    double ds = (double)(curr->system - prev->system);
    double di = (double)(curr->idle - prev->idle);
    double dn = (double)(curr->nice - prev->nice);
    double total = du + ds + di + dn;
    if (total <= 0.0) return -1;
    double busy = du + ds + dn;
    int pct = (int)((busy * 100.0 / total) + 0.5);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return pct;
}

/* 根据发送者设备特征判断是否应反转当前滚轮事件 */
static inline bool opd2404_should_reverse_scroll(bool is_trackpad, bool reverse_mouse, bool reverse_trackpad) {
    return is_trackpad ? reverse_trackpad : reverse_mouse;
}

/* 识别触控板来源：优先匹配 HIDScrollAccelerationType 或多点触控板驱动类名，回退连续手势阶段 */
static inline bool opd2404_classify_trackpad(const char *accel_type, const char *driver_class,
                                             bool continuous_scroll, bool has_phase) {
    if (accel_type && strcmp(accel_type, "HIDTrackpadScrollAcceleration") == 0) return true;
    if (driver_class &&
        (strcmp(driver_class, "AppleMultitouchTrackpadHIDEventDriver") == 0 ||
         strcmp(driver_class, "PadPogoTrackpadHid") == 0)) {
        return true;
    }
    if (accel_type && accel_type[0] != '\0') return false;
    return continuous_scroll && has_phase;
}

typedef struct {
    bool has_cpu;
    int cpu_deci_c;         /* CPU 核心综合温度（按核心数加权平均，十分之一摄氏度） */
    bool has_cpu_hotspot;
    int cpu_hotspot_deci_c; /* CPU 各簇最高热点温度（十分之一摄氏度） */
    bool has_gpu;
    int gpu_deci_c;         /* GPU 实时温度（十分之一摄氏度） */
} PadThermalSummary;

typedef struct {
    bool present;
    bool attached;
    int soc_percent;      /* 0..100，未知为 -1 */
} PadPencilSummary;

static inline bool opd2404_parse_deci_temp_token(const char *s, int *out_deci) {
    if (!s || !out_deci || *s == '-' || *s == '\0') {
        /* 单独的 '-' 表示无效温度，但需放行负数温度如 -5.0 */
        if (!s || !out_deci || *s == '\0') return false;
        if (*s == '-' && (s[1] < '0' || s[1] > '9')) return false;
    }
    int sign = 1;
    if (*s == '-') {
        sign = -1;
        ++s;
    }
    if (*s < '0' || *s > '9') return false;
    long whole = 0;
    while (*s >= '0' && *s <= '9') {
        whole = whole * 10 + (*s - '0');
        if (whole > 200) return false;
        ++s;
    }
    long frac = 0;
    if (*s == '.') {
        ++s;
        if (*s < '0' || *s > '9') return false;
        frac = *s - '0';
        ++s;
    }
    if (*s != '/' && *s != ' ' && *s != '\n' && *s != '\0') return false;
    int deci = (int)(whole * 10 + frac) * sign;
    if (deci < -400 || deci > 1500) return false;
    *out_deci = deci;
    return true;
}

static inline bool opd2404_find_thermal_group_deci(const char *report, const char *key, int *out_deci) {
    if (!report || !key || !out_deci) return false;
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            return opd2404_parse_deci_temp_token(p + klen + 1, out_deci);
        }
        p += klen;
    }
    return false;
}

/* 解析 hw.opd2404_thermal_status 中 d0..d3/cpuss/gpu 实时温度：
 * 主 CPU 温度采用 SM8650 四簇按核数加权平均（2E+2P+1X+3P），缺失时回退 cpuss，
 * 避免单个超大核瞬时热点尖峰拉高整体显示；各簇最高热点同步保留在 cpu_hotspot_deci_c。 */
static inline bool opd2404_parse_thermal_summary(const char *report, PadThermalSummary *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!report) return false;

    static const char *const cluster_keys[4] = { "d0", "d1", "d2", "d3" };
    static const int cluster_weights[4] = { 2, 2, 1, 3 };
    int weighted_sum = 0;
    int weight_total = 0;

    for (int i = 0; i < 4; ++i) {
        int val = 0;
        if (opd2404_find_thermal_group_deci(report, cluster_keys[i], &val)) {
            weighted_sum += val * cluster_weights[i];
            weight_total += cluster_weights[i];
            if (!out->has_cpu_hotspot || val > out->cpu_hotspot_deci_c) {
                out->has_cpu_hotspot = true;
                out->cpu_hotspot_deci_c = val;
            }
        }
    }

    int cpuss_val = 0;
    bool has_cpuss = opd2404_find_thermal_group_deci(report, "cpuss", &cpuss_val);
    if (has_cpuss) {
        if (!out->has_cpu_hotspot || cpuss_val > out->cpu_hotspot_deci_c) {
            out->has_cpu_hotspot = true;
            out->cpu_hotspot_deci_c = cpuss_val;
        }
    }

    if (weight_total > 0) {
        out->has_cpu = true;
        out->cpu_deci_c = (weighted_sum >= 0)
            ? ((weighted_sum + weight_total / 2) / weight_total)
            : ((weighted_sum - weight_total / 2) / weight_total);
    } else if (has_cpuss) {
        out->has_cpu = true;
        out->cpu_deci_c = cpuss_val;
    }

    int gpu_val = 0;
    if (opd2404_find_thermal_group_deci(report, "gpu", &gpu_val)) {
        out->has_gpu = true;
        out->gpu_deci_c = gpu_val;
    }
    return out->has_cpu || out->has_gpu;
}

/* 连续采样温度一阶指数平滑，抑制瞬时毛刺跳变 */
static inline int opd2404_smooth_temp_deci_c(int prev_deci_c, bool has_prev, int raw_deci_c) {
    if (!has_prev || raw_deci_c <= -400 || raw_deci_c >= 1500) return raw_deci_c;
    int diff = raw_deci_c - prev_deci_c;
    if (diff > 250 || diff < -250) return raw_deci_c;
    int num = prev_deci_c * 6 + raw_deci_c * 4;
    return (num >= 0) ? ((num + 5) / 10) : ((num - 5) / 10);
}

static inline bool opd2404_find_int_field(const char *report, const char *key, long *out_val) {
    if (!report || !key || !out_val) return false;
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            const char *v = p + klen + 1;
            int sign = 1;
            if (*v == '-') {
                sign = -1;
                ++v;
            }
            if (*v < '0' || *v > '9') return false;
            long val = 0;
            while (*v >= '0' && *v <= '9') {
                val = val * 10 + (*v - '0');
                if (val > 1000000L) return false;
                ++v;
            }
            if (*v != ' ' && *v != '\n' && *v != '\0' && *v != '\r') return false;
            *out_val = val * sign;
            return true;
        }
        p += klen;
    }
    return false;
}

typedef struct {
    int frequency_mhz;
    int channel;
    int rssi_dbm;
    int tx_deci_mbps;
} PadWifiLink;

/* 仅采信驱动快照，避免混入末尾的历史日志或上次连接的信道。 */
static inline bool opd2404_parse_wifi_link(const char *report, PadWifiLink *link) {
    if (!link) return false;
    memset(link, 0, sizeof(*link));
    const char *station = report ? strstr(report, "OPD2404 ath12k: stage=") : NULL;
    if (!station) return false;
    const char *eol = strchr(station, '\n');
    const char *freq = strstr(station, " freq=");
    const char *down = strstr(station, " linked=0 ");
    int mhz = 0;
    char end = 0;
    if (!eol || !freq || freq > eol || (down && down < eol) ||
        sscanf(freq, " freq=%4d%c", &mhz, &end) != 2 || end != ' ') return false;
    if (mhz == 2484) link->channel = 14;
    else if (mhz >= 2412 && mhz <= 2472 && (mhz - 2407) % 5 == 0) link->channel = (mhz - 2407) / 5;
    else if (mhz >= 5005 && mhz <= 5895 && mhz % 5 == 0) link->channel = (mhz - 5000) / 5;
    else if (mhz >= 5955 && mhz <= 7115 && mhz % 5 == 0) link->channel = (mhz - 5950) / 5;
    else return false;
    link->frequency_mhz = mhz;
    const char *dp = strstr(eol, "\nOPD2404 ath12k dp: ");
    const char *data = dp ? strstr(dp, " link=[freq ") : NULL;
    const char *stop = dp ? strchr(dp + 1, '\n') : NULL;
    const char *logs = strstr(eol, "\nOPD2404 radio log ");
    if (!data || !stop || data >= stop || (logs && logs < dp)) return true;
    int measured = 0, dbm = 0, whole = 0, tenth = 0, used = 0;
    if (sscanf(data, " link=[freq %4d rssi %4d tx %5d.%1d Mbps%n",
               &measured, &dbm, &whole, &tenth, &used) == 4 && used > 0 &&
        data + used <= stop && measured == mhz) {
        if (dbm < 0 && dbm >= -126) link->rssi_dbm = dbm;
        if (whole >= 0 && whole <= 50000) link->tx_deci_mbps = whole * 10 + tenth;
    }
    return true;
}

/* 解析 hw.opd2404_pen_status / hw.opd2404_pencil_status（如 present=1 ... pen=1 soc=85 或 attached=1 battery=85） */
static inline bool opd2404_parse_pencil_summary(const char *report, PadPencilSummary *out) {
    if (!out) return false;
    out->present = false;
    out->attached = false;
    out->soc_percent = -1;
    if (!report) return false;

    long pres = 0, pen = 0, soc = -1;
    bool hasPres = opd2404_find_int_field(report, "present", &pres);
    bool hasPen = opd2404_find_int_field(report, "pen", &pen) ||
                  opd2404_find_int_field(report, "attached", &pen) ||
                  opd2404_find_int_field(report, "docked", &pen);
    bool hasSoc = opd2404_find_int_field(report, "soc", &soc) ||
                  opd2404_find_int_field(report, "battery", &soc) ||
                  opd2404_find_int_field(report, "pct", &soc);
    if (!hasPres && hasPen) {
        pres = 1;
        hasPres = true;
    }
    if (!hasPres || !hasPen || !hasSoc) {
        return false;
    }
    if ((pres != 0 && pres != 1) || (pen != 0 && pen != 1)) return false;

    out->present = (pres == 1);
    out->attached = (out->present && pen == 1);
    out->soc_percent = (soc >= 0 && soc <= 100) ? (int)soc : -1;
    return out->present;
}

static inline bool opd2404_parse_semver3(const char *s, int out[3]) {
    if (!s || !out) return false;
    if (*s == 'v' || *s == 'V') ++s;
    for (int i = 0; i < 3; ++i) {
        if (*s < '0' || *s > '9') return false;
        long val = 0;
        while (*s >= '0' && *s <= '9') {
            val = val * 10 + (*s - '0');
            if (val > 999999) return false;
            ++s;
        }
        out[i] = (int)val;
        if (i < 2) {
            if (*s != '.') return false;
            ++s;
        } else if (*s != '\0') {
            return false;
        }
    }
    return true;
}

/* 仅放行本项目官方 GitHub Releases 链接，防止异常响应跳转到非预期域名 */
static inline bool opd2404_is_safe_release_url(const char *url) {
    static const char prefix[] = "https://github.com/xin1104/oneplus-pad-pro-macos/releases";
    const size_t plen = sizeof(prefix) - 1;
    if (!url || strncmp(url, prefix, plen) != 0) return false;
    char next = url[plen];
    return next == '\0' || next == '/';
}

/* 比较语义化版本号：a < b 返回 -1，a == b 返回 0，a > b 返回 1；格式无效返回 -2 */
static inline int opd2404_compare_semver(const char *a, const char *b) {
    int va[3], vb[3];
    if (!opd2404_parse_semver3(a, va) || !opd2404_parse_semver3(b, vb)) return -2;
    for (int i = 0; i < 3; ++i) {
        if (va[i] < vb[i]) return -1;
        if (va[i] > vb[i]) return 1;
    }
    return 0;
}

/* 解析支持可选预发布后缀（如 v0.6.26-beta.1）与 +build 元数据的语义化版本号 */
static inline bool opd2404_parse_release_tag(const char *s, int out[3], const char **out_pre) {
    if (!s || !out) return false;
    if (out_pre) *out_pre = NULL;
    if (*s == 'v' || *s == 'V') ++s;
    for (int i = 0; i < 3; ++i) {
        if (*s < '0' || *s > '9') return false;
        long val = 0;
        while (*s >= '0' && *s <= '9') {
            val = val * 10 + (*s - '0');
            if (val > 999999) return false;
            ++s;
        }
        out[i] = (int)val;
        if (i < 2) {
            if (*s != '.') return false;
            ++s;
        }
    }
    if (*s == '\0') return true;
    if (*s == '-') {
        ++s;
        if (*s == '\0' || *s == '+') return false;
        const char *pre = s;
        const char *seg_start = pre;
        for (; ; ++s) {
            if (*s == '.' || *s == '+' || *s == '\0') {
                if (s == seg_start) return false;
                if (*s == '+' || *s == '\0') break;
                seg_start = s + 1;
                continue;
            }
            bool ok = (*s >= '0' && *s <= '9') || (*s >= 'a' && *s <= 'z') ||
                      (*s >= 'A' && *s <= 'Z') || *s == '-';
            if (!ok) return false;
        }
        if (out_pre) *out_pre = pre;
    }
    if (*s == '+') {
        ++s;
        if (*s == '\0') return false;
        const char *seg_start = s;
        for (; ; ++s) {
            if (*s == '.' || *s == '\0') {
                if (s == seg_start) return false;
                if (*s == '\0') break;
                seg_start = s + 1;
                continue;
            }
            bool ok = (*s >= '0' && *s <= '9') || (*s >= 'a' && *s <= 'z') ||
                      (*s >= 'A' && *s <= 'Z') || *s == '-';
            if (!ok) return false;
        }
    }
    return *s == '\0';
}

static inline int opd2404_compare_prerelease_str(const char *pa, const char *pb) {
    while (*pa && *pa != '+' && *pb && *pb != '+') {
        const char *ea = pa;
        bool na = true;
        while (*ea && *ea != '.' && *ea != '+') {
            if (*ea < '0' || *ea > '9') na = false;
            ++ea;
        }
        const char *eb = pb;
        bool nb = true;
        while (*eb && *eb != '.' && *eb != '+') {
            if (*eb < '0' || *eb > '9') nb = false;
            ++eb;
        }
        size_t la = (size_t)(ea - pa);
        size_t lb = (size_t)(eb - pb);
        if (na && nb) {
            const char *za = pa;
            while (za + 1 < ea && *za == '0') ++za;
            const char *zb = pb;
            while (zb + 1 < eb && *zb == '0') ++zb;
            size_t nla = (size_t)(ea - za);
            size_t nlb = (size_t)(eb - zb);
            if (nla != nlb) return nla < nlb ? -1 : 1;
            int cmp = memcmp(za, zb, nla);
            if (cmp != 0) return cmp < 0 ? -1 : 1;
        } else if (na != nb) {
            return na ? -1 : 1;
        } else {
            size_t minl = la < lb ? la : lb;
            int cmp = memcmp(pa, pb, minl);
            if (cmp != 0) return cmp < 0 ? -1 : 1;
            if (la != lb) return la < lb ? -1 : 1;
        }
        bool end_a = (*ea == '\0' || *ea == '+');
        bool end_b = (*eb == '\0' || *eb == '+');
        if (end_a && end_b) return 0;
        if (end_a) return -1;
        if (end_b) return 1;
        pa = ea + 1;
        pb = eb + 1;
    }
    return 0;
}

/* 比较发布标签：兼容 vX.Y.Z 与 vX.Y.Z-<pre>；按 SemVer 2.0 分段比较，同三段号时正式版高于预发布版 */
static inline int opd2404_compare_release_tag(const char *a, const char *b) {
    int va[3], vb[3];
    const char *pa = NULL, *pb = NULL;
    if (!opd2404_parse_release_tag(a, va, &pa) || !opd2404_parse_release_tag(b, vb, &pb)) {
        return -2;
    }
    for (int i = 0; i < 3; ++i) {
        if (va[i] < vb[i]) return -1;
        if (va[i] > vb[i]) return 1;
    }
    if (!pa && !pb) return 0;
    if (!pa && pb) return 1;
    if (pa && !pb) return -1;
    return opd2404_compare_prerelease_str(pa, pb);
}

/* 当 GitHub /releases/latest 返回 404（例如仓库仅有 Pre-release 时）需要回退请求 /releases 列表 */
static inline bool opd2404_should_fallback_to_releases_list(int latest_http_status) {
    return latest_http_status == 404;
}

typedef struct {
    const char *tag_name;
    const char *html_url;
    bool draft;
    bool prerelease;
} PadReleaseCandidate;

/* 从 GitHub /releases 列表中挑选最新有效非草稿版本下标，无有效项返回 -1 */
static inline int opd2404_select_latest_release(const PadReleaseCandidate *items, size_t count) {
    if (!items || count == 0) return -1;
    int best = -1;
    for (size_t i = 0; i < count; ++i) {
        if (items[i].draft || !items[i].tag_name) continue;
        if (opd2404_compare_release_tag(items[i].tag_name, items[i].tag_name) != 0) continue;
        if (best < 0) {
            best = (int)i;
            continue;
        }
        int cmp = opd2404_compare_release_tag(items[i].tag_name, items[best].tag_name);
        if (cmp > 0) {
            best = (int)i;
        }
    }
    return best;
}

/* 按渠道挑选最新有效非草稿版本：关闭预览版渠道时严格排除 prerelease 及含预发布后缀的标签 */
static inline int opd2404_select_latest_release_for_channel(const PadReleaseCandidate *items,
                                                            size_t count,
                                                            bool allow_prerelease) {
    if (!items || count == 0) return -1;
    int best = -1;
    for (size_t i = 0; i < count; ++i) {
        if (items[i].draft || !items[i].tag_name) continue;
        int parsed[3];
        const char *pre = NULL;
        if (!opd2404_parse_release_tag(items[i].tag_name, parsed, &pre)) continue;
        if (!allow_prerelease && (items[i].prerelease || pre != NULL)) continue;
        if (best < 0) {
            best = (int)i;
            continue;
        }
        if (opd2404_compare_release_tag(items[i].tag_name, items[best].tag_name) > 0) {
            best = (int)i;
        }
    }
    return best;
}

/* 手电筒多档亮度钳制、档位归类（0/25/50/75/100）与一键开关目标值 */
static inline int opd2404_torch_clamp_percent(int pct) {
    if (pct < 0) return 0;
    if (pct > 100) return 100;
    return pct;
}

static inline int opd2404_torch_bucket_percent(int current_pct) {
    int p = opd2404_torch_clamp_percent(current_pct);
    if (p == 0) return 0;
    if (p <= 37) return 25;
    if (p <= 62) return 50;
    if (p <= 87) return 75;
    return 100;
}

static inline int opd2404_torch_next_toggle_percent(int current_pct, int default_on_pct) {
    if (current_pct > 0) return 0;
    if (default_on_pct <= 0) return 50;
    return opd2404_torch_clamp_percent(default_on_pct);
}

/* CPU 频率与调度状态解析（对应 hw.opd2404_cpufreq_status） */
typedef struct {
    bool valid;
    int mode;
    int active_gaming;
    int ui_boost;
    int min_mhz;
    int max_mhz;
    int domain_mhz[4];
    int l3_mhz;
} PadCpuFreqSummary;

static inline bool opd2404_parse_uint_prefix(const char *s, int *out_val, const char **out_end) {
    if (!s || !out_val || *s < '0' || *s > '9') return false;
    long val = 0;
    while (*s >= '0' && *s <= '9') {
        val = val * 10 + (*s - '0');
        if (val > 100000L) return false;
        ++s;
    }
    *out_val = (int)val;
    if (out_end) *out_end = s;
    return true;
}

static inline bool opd2404_parse_cpufreq_summary(const char *report, PadCpuFreqSummary *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    for (int i = 0; i < 4; ++i) out->domain_mhz[i] = -1;
    out->l3_mhz = -1;
    if (!report) return false;

    long v = 0;
    if (opd2404_find_int_field(report, "mode", &v)) out->mode = (int)v;
    if (opd2404_find_int_field(report, "game", &v)) out->active_gaming = (int)v;
    if (opd2404_find_int_field(report, "ui", &v)) out->ui_boost = (int)v;

    int found_domains = 0;
    for (int d = 0; d < 4; ++d) {
        char tag[8] = { ' ', 'd', (char)('0' + d), '(', '\0' };
        const char *line = strstr(report, tag);
        if (!line) continue;
        const char *eol = strchr(line, '\n');
        const char *st = strstr(line, "state=");
        if (!st || (eol && st > eol)) continue;
        int mhz = 0;
        const char *end = NULL;
        if (opd2404_parse_uint_prefix(st + 6, &mhz, &end) && end && strncmp(end, "MHz", 3) == 0 && mhz > 0) {
            out->domain_mhz[d] = mhz;
            if (found_domains == 0 || mhz < out->min_mhz) out->min_mhz = mhz;
            if (found_domains == 0 || mhz > out->max_mhz) out->max_mhz = mhz;
            ++found_domains;
        }
    }

    const char *l3 = strstr(report, "L3:");
    if (l3) {
        const char *eol = strchr(l3, '\n');
        const char *at = strchr(l3, '@');
        if (at && (!eol || at < eol)) {
            int mhz = 0;
            const char *end = NULL;
            if (opd2404_parse_uint_prefix(at + 1, &mhz, &end) && end && strncmp(end, "MHz", 3) == 0 && mhz > 0) {
                out->l3_mhz = mhz;
            }
        }
    }

    out->valid = (found_domains > 0);
    return out->valid;
}

/* 充电协议与细粒度状态分类（对应 PadBattery.cpp CaihongCharger.Mode 与 AdapterDetails） */
typedef enum {
    PAD_CHG_PROTO_NONE = 0,
    PAD_CHG_PROTO_USB_HOST = 1,
    PAD_CHG_PROTO_USB_CDP = 2,
    PAD_CHG_PROTO_USB_DCP = 3,
    PAD_CHG_PROTO_USBC = 4,
    PAD_CHG_PROTO_PD_5V = 5,
    PAD_CHG_PROTO_PD_9V = 6,
    PAD_CHG_PROTO_QC_5V = 7,
    PAD_CHG_PROTO_QC_9V = 8,
    PAD_CHG_PROTO_SUPERVOOC = 9,
    PAD_CHG_PROTO_VOOC = 10
} PadChargerProtocol;

typedef struct {
    bool valid;
    PadChargerProtocol protocol;
    bool fast_charge_enabled;
    bool thermal_suspended;
    int usb_voltage_mv;
    int usb_current_ma;
    int adapter_watts;
} PadChargerDetail;

static inline PadChargerProtocol opd2404_charger_protocol_from_mode(int mode) {
    if (mode >= (int)PAD_CHG_PROTO_USB_HOST && mode <= (int)PAD_CHG_PROTO_VOOC) {
        return (PadChargerProtocol)mode;
    }
    return PAD_CHG_PROTO_NONE;
}

static inline bool opd2404_charger_protocol_is_supervooc(PadChargerProtocol proto) {
    return proto == PAD_CHG_PROTO_SUPERVOOC || proto == PAD_CHG_PROTO_VOOC;
}

static inline bool opd2404_charger_protocol_is_fast(PadChargerProtocol proto) {
    return proto == PAD_CHG_PROTO_PD_9V ||
           proto == PAD_CHG_PROTO_QC_9V ||
           proto == PAD_CHG_PROTO_SUPERVOOC ||
           proto == PAD_CHG_PROTO_VOOC;
}

static inline const char *opd2404_charger_protocol_label(PadChargerProtocol proto, bool chinese) {
    switch (proto) {
        case PAD_CHG_PROTO_SUPERVOOC:
            return chinese ? "SUPERVOOC 闪充" : "SUPERVOOC Fast";
        case PAD_CHG_PROTO_VOOC:
            return chinese ? "VOOC 闪充" : "VOOC Fast";
        case PAD_CHG_PROTO_PD_9V:
            return chinese ? "USB-C PD 9V 快充" : "USB-C PD 9V Fast";
        case PAD_CHG_PROTO_PD_5V:
            return chinese ? "USB-C PD" : "USB-C PD";
        case PAD_CHG_PROTO_QC_9V:
            return chinese ? "QC 9V 快充" : "QC 9V Fast";
        case PAD_CHG_PROTO_QC_5V:
            return chinese ? "QC 充电" : "Quick Charge";
        case PAD_CHG_PROTO_USBC:
            return chinese ? "USB-C 电源" : "USB-C Power";
        case PAD_CHG_PROTO_USB_DCP:
            return chinese ? "USB 墙充" : "USB Wall";
        case PAD_CHG_PROTO_USB_CDP:
            return chinese ? "USB CDP 接口" : "USB CDP";
        case PAD_CHG_PROTO_USB_HOST:
            return chinese ? "USB 主机供电" : "USB Host";
        case PAD_CHG_PROTO_NONE:
        default:
            return chinese ? "外接电源" : "External Power";
    }
}

/* 识别满电/高温旁路供电或温控暂停充电状态 */
static inline bool opd2404_charger_is_bypass_or_hold(const PadBatteryMetrics *m,
                                                     const PadChargerDetail *chg) {
    if (!m || !m->external_power) return false;
    if (chg && chg->thermal_suspended) return true;
    return !m->is_charging && (m->fully_charged || m->percent >= 99);
}

/* 重装 / 升级维护引导预检状态 */
typedef enum {
    PAD_UPDATE_STATE_UNKNOWN = 0,
    PAD_UPDATE_STATE_UP_TO_DATE = 1,
    PAD_UPDATE_STATE_AVAILABLE = 2,
    PAD_UPDATE_STATE_ERROR = 3
} PadUpdateState;

typedef struct {
    PadUpdateState state;
    bool has_remote_tag;
    bool remote_is_prerelease;
    bool can_reboot_to_menu;
} PadMaintenancePreflight;

static inline PadUpdateState opd2404_classify_update_state(const char *current_ver, const char *remote_tag) {
    if (!current_ver || !remote_tag || !*remote_tag) return PAD_UPDATE_STATE_UNKNOWN;
    int cmp = opd2404_compare_semver(current_ver, remote_tag);
    if (cmp == -2) {
        cmp = opd2404_compare_release_tag(current_ver, remote_tag);
    }
    if (cmp == -1) return PAD_UPDATE_STATE_AVAILABLE;
    if (cmp == 0 || cmp == 1) return PAD_UPDATE_STATE_UP_TO_DATE;
    return PAD_UPDATE_STATE_ERROR;
}

static inline bool opd2404_maintenance_should_suggest_upgrade(const PadMaintenancePreflight *pf) {
    return pf && pf->state == PAD_UPDATE_STATE_AVAILABLE;
}

/* 键盘 Mac 键位归位与屏幕空闲降频 / 提笔防断触策略 */
static inline bool opd2404_panel_idle_drop_is_enabled(int auto_min_hz) {
    return auto_min_hz > 0 && auto_min_hz < 120;
}

static inline int opd2404_panel_idle_drop_toggle_target(int current_auto_min_hz) {
    return opd2404_panel_idle_drop_is_enabled(current_auto_min_hz) ? 120 : 30;
}

static inline int opd2404_pogo_mac_keys_toggle_target(int current_val) {
    return current_val ? 0 : 1;
}

static inline bool opd2404_sysctl_key_is_allowed_write(const char *key) {
    if (!key) return false;
    return strcmp(key, OPD2404_SYSCTL_POGO_MAC_KEYS) == 0 ||
           strcmp(key, OPD2404_SYSCTL_PANEL_HZ) == 0 ||
           strcmp(key, OPD2404_SYSCTL_PANEL_AUTO_MIN) == 0 ||
           strcmp(key, OPD2404_SYSCTL_CHARGE_LIMIT_PCT) == 0 ||
           strcmp(key, OPD2404_SYSCTL_NIGHT_SHIFT_K) == 0;
}

/* 硬件级夜览暖色温（0=关闭，2700..6500K；UI 提供 0/4800/3800/3000 四档） */
static inline bool opd2404_should_run_silent_update_check(bool disableAutoUpdatePref) {
    return !disableAutoUpdatePref;
}

static inline int opd2404_night_shift_clamp_kelvin(int kelvin) {
    if (kelvin <= 0) return 0;
    if (kelvin < 2700) return 2700;
    if (kelvin > 6500) return 6500;
    return kelvin;
}

static inline int opd2404_night_shift_bucket_kelvin(int kelvin) {
    int k = opd2404_night_shift_clamp_kelvin(kelvin);
    if (k == 0) return 0;
    if (k <= 3400) return 3000;
    if (k <= 4300) return 3800;
    return 4800;
}

static inline bool opd2404_night_shift_is_valid_preset(int kelvin) {
    return kelvin == 0 || kelvin == 3000 || kelvin == 3800 || kelvin == 4800;
}

/* 电池养护上限（60..100%，UI 提供 80/90/100 三档）与充电策略摘要解析 */
static inline int opd2404_charge_limit_clamp_pct(int pct) {
    if (pct <= 0) return 100;
    if (pct < 60) return 60;
    if (pct > 100) return 100;
    return pct;
}

static inline int opd2404_charge_limit_bucket_pct(int pct) {
    int c = opd2404_charge_limit_clamp_pct(pct);
    if (c <= 85) return 80;
    if (c <= 95) return 90;
    return 100;
}

static inline bool opd2404_charge_limit_is_valid_preset(int pct) {
    return pct == 80 || pct == 90 || pct == 100;
}

typedef struct {
    bool valid;
    int limit_pct;          /* 60..100，未知为 -1 */
    int peak_deci_w;        /* 十分之一瓦，未知为 -1 */
    bool holding;           /* 达到养护上限保持/旁路中 */
    char last_proto[32];    /* 拔线后保留的上次充电协议名（"none" 视为空） */
    int last_peak_deci_w;   /* 上次充电峰值功率（十分之一瓦），未知为 -1 */
} PadChargePolicySummary;

static inline bool opd2404_find_token_field(const char *report, const char *key,
                                            char *out_buf, size_t out_cap) {
    if (!report || !key || !out_buf || out_cap < 2) return false;
    out_buf[0] = '\0';
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            const char *v = p + klen + 1;
            size_t n = 0;
            while (v[n] && v[n] != ' ' && v[n] != '\n' && v[n] != '\r' && v[n] != '\t') {
                if (n + 1 >= out_cap) break;
                out_buf[n] = v[n];
                ++n;
            }
            out_buf[n] = '\0';
            return n > 0;
        }
        p += klen;
    }
    return false;
}

static inline bool opd2404_find_int_or_pct_field(const char *report, const char *key, long *out_val) {
    if (opd2404_find_int_field(report, key, out_val)) return true;
    if (!report || !key || !out_val) return false;
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            const char *v = p + klen + 1;
            if (*v < '0' || *v > '9') return false;
            long val = 0;
            while (*v >= '0' && *v <= '9') {
                val = val * 10 + (*v - '0');
                if (val > 1000000L) return false;
                ++v;
            }
            if (*v == '%' && (v[1] == ' ' || v[1] == '\n' || v[1] == '\0' || v[1] == '\r')) {
                *out_val = val;
                return true;
            }
            return false;
        }
        p += klen;
    }
    return false;
}

static inline bool opd2404_parse_charge_policy_summary(const char *report, PadChargePolicySummary *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    out->limit_pct = -1;
    out->peak_deci_w = -1;
    out->last_peak_deci_w = -1;
    if (!report || !*report) return false;

    long v = 0;
    if (opd2404_find_int_or_pct_field(report, "limit_pct", &v) ||
        opd2404_find_int_or_pct_field(report, "limit", &v)) {
        if (v >= 60 && v <= 100) {
            out->limit_pct = (int)v;
            out->valid = true;
        }
    }
    if (opd2404_find_int_field(report, "peak_mw", &v) && v > 0 && v <= 200000L) {
        out->peak_deci_w = (int)((v + 50L) / 100L);
        out->valid = true;
    } else if (opd2404_find_int_field(report, "peak_w", &v) && v > 0 && v <= 200L) {
        out->peak_deci_w = (int)(v * 10L);
        out->valid = true;
    }
    if ((opd2404_find_int_field(report, "holding", &v) && v != 0) ||
        (opd2404_find_int_field(report, "capped", &v) && v != 0) ||
        (opd2404_find_int_field(report, "bypass", &v) && v != 0) ||
        (opd2404_find_int_field(report, "suspended", &v) && v != 0)) {
        out->holding = true;
        out->valid = true;
    }

    char protoBuf[32] = {0};
    if (opd2404_find_token_field(report, "last_proto", protoBuf, sizeof(protoBuf)) &&
        strcmp(protoBuf, "none") != 0 && strcmp(protoBuf, "-") != 0 &&
        strcmp(protoBuf, "battery") != 0) {
        memcpy(out->last_proto, protoBuf, sizeof(out->last_proto));
        out->valid = true;
    }
    if (opd2404_find_int_field(report, "last_peak_mw", &v) && v > 0 && v <= 200000L) {
        out->last_peak_deci_w = (int)((v + 50L) / 100L);
        out->valid = true;
    }
    return out->valid;
}

/* 管理员授权子进程执行结果分类（Codex-R2-34 / Codex-R3-D09：核验启动、退出码与配置回读） */
typedef enum {
    PAD_PRIV_OK = 0,
    PAD_PRIV_CANCELLED = 1,
    PAD_PRIV_LAUNCH_FAILED = 2,
    PAD_PRIV_EXEC_FAILED = 3,
    PAD_PRIV_VERIFY_MISMATCH = 4,
    PAD_PRIV_VERIFY_READ_FAILED = 5
} PadPrivExecOutcome;

static inline PadPrivExecOutcome opd2404_classify_priv_exec_ex(
    bool launched, int exit_status, bool user_cancelled,
    bool verify_requested, bool has_readback, int expected_val, int actual_val) {
    if (!launched) return PAD_PRIV_LAUNCH_FAILED;
    if (exit_status != 0) {
        return user_cancelled ? PAD_PRIV_CANCELLED : PAD_PRIV_EXEC_FAILED;
    }
    if (verify_requested) {
        if (!has_readback) return PAD_PRIV_VERIFY_READ_FAILED;
        if (actual_val != expected_val) return PAD_PRIV_VERIFY_MISMATCH;
    }
    return PAD_PRIV_OK;
}

static inline PadPrivExecOutcome opd2404_classify_priv_exec(
    bool launched, int exit_status, bool user_cancelled,
    bool has_readback, int expected_val, int actual_val) {
    return opd2404_classify_priv_exec_ex(
        launched, exit_status, user_cancelled,
        has_readback, has_readback, expected_val, actual_val);
}

/* ============================================================================
 * CaihongStatus Bento 面板纯 C11 / C++17 遥测算法、格式化与渲染守卫
 * ============================================================================ */

/* 1. 内存压力等级与汇总计算 */
typedef enum {
    PAD_MEM_PRESSURE_NORMAL = 0,
    PAD_MEM_PRESSURE_WARN = 1,
    PAD_MEM_PRESSURE_CRITICAL = 2
} PadMemoryPressureLevel;

typedef struct {
    uint64_t total_bytes;
    uint64_t used_bytes;
    uint64_t display_used_bytes;
    uint64_t app_bytes;
    uint64_t wired_bytes;
    uint64_t compressed_bytes;
    uint64_t swap_used_bytes;
    bool has_swap_usage;
    int used_percent;
    bool used_percent_from_memorystatus;
    int pressure_level;   /* PadMemoryPressureLevel */
    bool pressure_from_kernel;
    bool valid;
} PadMemoryMetrics;

static inline PadMemoryMetrics opd2404_compute_memory_metrics(
    uint64_t total_bytes, uint64_t page_size,
    uint64_t internal_pages, uint64_t purgeable_pages,
    uint64_t active_pages, uint64_t wire_pages, uint64_t compressor_pages,
    uint64_t swap_used_bytes, int raw_pressure) {
    PadMemoryMetrics out;
    memset(&out, 0, sizeof(out));
    if (total_bytes == 0u || page_size == 0u) {
        return out;
    }

    uint64_t app_pages = 0u;
    if (internal_pages > 0u) {
        app_pages = (internal_pages > purgeable_pages) ? (internal_pages - purgeable_pages) : 0u;
    } else {
        app_pages = active_pages;
    }

    out.total_bytes = total_bytes;
    out.app_bytes = app_pages * page_size;
    out.wired_bytes = wire_pages * page_size;
    out.compressed_bytes = compressor_pages * page_size;
    out.swap_used_bytes = swap_used_bytes;

    uint64_t used = out.app_bytes + out.wired_bytes + out.compressed_bytes;
    if (used > total_bytes) {
        used = total_bytes;
    }
    out.used_bytes = used;
    out.display_used_bytes = used;
    out.used_percent_from_memorystatus = false;

    uint64_t pct = (used * 100u + total_bytes / 2u) / total_bytes;
    if (pct > 100u) pct = 100u;
    out.used_percent = (int)pct;

    /* kern.memorystatus_vm_pressure_level: 1=Normal, 2=Warn, 4=Critical */
    if (raw_pressure >= 4) {
        out.pressure_level = (int)PAD_MEM_PRESSURE_CRITICAL;
        out.pressure_from_kernel = true;
    } else if (raw_pressure >= 2) {
        out.pressure_level = (int)PAD_MEM_PRESSURE_WARN;
        out.pressure_from_kernel = true;
    } else if (raw_pressure == 1) {
        out.pressure_level = (int)PAD_MEM_PRESSURE_NORMAL;
        out.pressure_from_kernel = true;
    } else {
        /* 无法读取内核压力级别时按占比阈值安全降级 */
        out.pressure_from_kernel = false;
        if (out.used_percent >= 88) {
            out.pressure_level = (int)PAD_MEM_PRESSURE_CRITICAL;
        } else if (out.used_percent >= 74) {
            out.pressure_level = (int)PAD_MEM_PRESSURE_WARN;
        } else {
            out.pressure_level = (int)PAD_MEM_PRESSURE_NORMAL;
        }
    }
    out.valid = true;
    return out;
}

/* 将显示百分比与 macOS memory_pressure（100 - kern.memorystatus_level）对齐，并同步对齐展示用字节口径 */
static inline PadMemoryMetrics opd2404_apply_memorystatus_level(PadMemoryMetrics m, int avail_level_pct) {
    if (!m.valid || avail_level_pct < 0 || avail_level_pct > 100) {
        return m;
    }
    int used_pct = 100 - avail_level_pct;
    if (used_pct < 0) used_pct = 0;
    if (used_pct > 100) used_pct = 100;
    m.used_percent = used_pct;
    m.used_percent_from_memorystatus = true;
    uint64_t q = m.total_bytes / 100u;
    uint64_t r = m.total_bytes % 100u;
    uint64_t aligned = q * (uint64_t)used_pct + (r * (uint64_t)used_pct + 50u) / 100u;
    if (aligned > m.total_bytes) aligned = m.total_bytes;
    m.display_used_bytes = aligned;
    if (!m.pressure_from_kernel) {
        if (m.used_percent >= 88) {
            m.pressure_level = (int)PAD_MEM_PRESSURE_CRITICAL;
        } else if (m.used_percent >= 74) {
            m.pressure_level = (int)PAD_MEM_PRESSURE_WARN;
        } else {
            m.pressure_level = (int)PAD_MEM_PRESSURE_NORMAL;
        }
    }
    return m;
}

static inline uint64_t opd2404_memory_display_used_bytes(PadMemoryMetrics m) {
    if (!m.valid || m.total_bytes == 0u) return 0u;
    if (m.used_percent_from_memorystatus) return m.display_used_bytes;
    return m.used_bytes;
}

/* 按对齐后的 used_percent 计算胶囊进度条总长，并保持活跃+联动与压缩内存的内部构成比例一致 */
static inline void opd2404_memory_bar_fractions(
    PadMemoryMetrics m, double *out_primary, double *out_secondary) {
    if (!out_primary || !out_secondary) return;
    *out_primary = 0.0;
    *out_secondary = 0.0;
    if (!m.valid || m.total_bytes == 0u || m.used_percent <= 0) {
        return;
    }
    double target_total = (double)m.used_percent / 100.0;
    if (target_total > 1.0) target_total = 1.0;
    uint64_t active_wired = m.app_bytes + m.wired_bytes;
    uint64_t raw_sum = active_wired + m.compressed_bytes;
    if (raw_sum == 0u) {
        *out_primary = target_total;
        return;
    }
    *out_primary = target_total * ((double)active_wired / (double)raw_sum);
    *out_secondary = target_total * ((double)m.compressed_bytes / (double)raw_sum);
}

static inline const char *opd2404_format_memory_gb(uint64_t bytes, char *buf, size_t cap) {
    if (!buf || cap < 2u) return "";
    double gib = (double)bytes / (1024.0 * 1024.0 * 1024.0);
    if (gib < 0.0) gib = 0.0;
    if (gib >= 100.0) {
        snprintf(buf, cap, "%.0f GB", gib);
    } else {
        snprintf(buf, cap, "%.1f GB", gib);
    }
    return buf;
}

/* 2. 温度安全阈值分级与格式化 */
typedef enum {
    PAD_TEMP_LEVEL_NORMAL = 0,
    PAD_TEMP_LEVEL_WARM = 1,
    PAD_TEMP_LEVEL_HOT = 2,
    PAD_TEMP_LEVEL_CRITICAL = 3
} PadTempLevel;

static inline PadTempLevel opd2404_classify_temp_level(int temp_deci_c, bool is_battery) {
    if (is_battery) {
        if (temp_deci_c >= 450) return PAD_TEMP_LEVEL_CRITICAL;
        if (temp_deci_c >= 400) return PAD_TEMP_LEVEL_HOT;
        if (temp_deci_c >= 350) return PAD_TEMP_LEVEL_WARM;
        return PAD_TEMP_LEVEL_NORMAL;
    }
    if (temp_deci_c >= 850) return PAD_TEMP_LEVEL_CRITICAL;
    if (temp_deci_c >= 700) return PAD_TEMP_LEVEL_HOT;
    if (temp_deci_c >= 550) return PAD_TEMP_LEVEL_WARM;
    return PAD_TEMP_LEVEL_NORMAL;
}

static inline const char *opd2404_format_temp_deci_c(int temp_deci_c, char *buf, size_t cap) {
    if (!buf || cap < 2u) return "";
    if (temp_deci_c <= -400 || temp_deci_c >= 1500) {
        snprintf(buf, cap, "--");
        return buf;
    }
    int abs_d = temp_deci_c < 0 ? -temp_deci_c : temp_deci_c;
    snprintf(buf, cap, "%s%d.%d°C", temp_deci_c < 0 ? "-" : "", abs_d / 10, abs_d % 10);
    return buf;
}

/* 3. 网络路由表安全步进、物理网口过滤与网速差分/格式化 */
static inline bool opd2404_rtmsg_next(const uint8_t *buf, size_t len, size_t *offset,
                                      uint16_t *out_msglen, uint8_t *out_type,
                                      const uint8_t **out_payload) {
    if (!buf || !offset || *offset + 4u > len) return false;
    const uint8_t *p = buf + *offset;
    uint16_t msglen = 0u;
    memcpy(&msglen, p, sizeof(msglen));
    if (msglen < 4u || *offset + (size_t)msglen > len) return false;
    if (out_msglen) *out_msglen = msglen;
    if (out_type) *out_type = p[3];
    if (out_payload) *out_payload = p;
    *offset += (size_t)msglen;
    return true;
}

static inline bool opd2404_extract_rt_ifname(const uint8_t *msg, size_t msglen,
                                             size_t hdr_size,
                                             size_t sdl_family_off,
                                             size_t sdl_nlen_off,
                                             size_t sdl_data_off,
                                             uint8_t af_link_val,
                                             char *out_name, size_t out_cap) {
    if (!msg || !out_name || out_cap < 2u) return false;
    out_name[0] = '\0';
    if (msglen <= hdr_size) return false;
    const uint8_t *sdl = msg + hdr_size;
    size_t rem = msglen - hdr_size;
    if (sdl_family_off >= rem || sdl_nlen_off >= rem || sdl_data_off > rem) return false;
    if (sdl[sdl_family_off] != af_link_val) return false;
    size_t nlen = (size_t)sdl[sdl_nlen_off];
    if (nlen == 0u || sdl_data_off + nlen > rem) return false;
    size_t copy_len = nlen < (out_cap - 1u) ? nlen : (out_cap - 1u);
    memcpy(out_name, sdl + sdl_data_off, copy_len);
    out_name[copy_len] = '\0';
    return copy_len > 0u;
}

static inline bool opd2404_is_counted_net_interface(const char *ifname) {
    if (!ifname || ifname[0] == '\0') return false;
    /* 排除环回、隧道、AirDrop 虚拟口、桥接及包捕获接口，仅统计真实物理/USB/蜂窝接口 */
    static const char *const kExcludedPrefixes[] = {
        "lo", "utun", "awdl", "llw", "anpi", "bridge", "gif", "stf",
        "ap", "ipsec", "pktap", "feth", "vmenet", "XHC", "iptap", "ppp"
    };
    for (size_t i = 0u; i < sizeof(kExcludedPrefixes) / sizeof(kExcludedPrefixes[0]); ++i) {
        size_t plen = strlen(kExcludedPrefixes[i]);
        if (strncmp(ifname, kExcludedPrefixes[i], plen) == 0) {
            return false;
        }
    }
    return strncmp(ifname, "en", 2u) == 0 ||
           strncmp(ifname, "pdp_ip", 6u) == 0 ||
           strncmp(ifname, "usb", 3u) == 0;
}

static inline uint64_t opd2404_compute_net_rate(uint64_t prev_bytes, uint64_t cur_bytes, double dt_sec) {
    if (dt_sec <= 0.05 || cur_bytes <= prev_bytes) return 0u;
    double delta = (double)(cur_bytes - prev_bytes);
    double rate = delta / dt_sec;
    if (rate < 0.0) return 0u;
    /* 上限防异常尖峰（> 100 GB/s 视为计数器异常） */
    if (rate > 1e11) return 0u;
    return (uint64_t)(rate + 0.5);
}

static inline const char *opd2404_format_net_rate(uint64_t bytes_per_sec, char *buf, size_t cap) {
    if (!buf || cap < 2u) return "";
    if (bytes_per_sec < 512u) {
        snprintf(buf, cap, "0 KB/s");
        return buf;
    }
    double kb = (double)bytes_per_sec / 1024.0;
    if (kb < 999.5) {
        snprintf(buf, cap, "%.0f KB/s", kb);
        return buf;
    }
    double mb = kb / 1024.0;
    if (mb < 99.95) {
        snprintf(buf, cap, "%.1f MB/s", mb);
        return buf;
    }
    if (mb < 999.5) {
        snprintf(buf, cap, "%.0f MB/s", mb);
        return buf;
    }
    double gb = mb / 1024.0;
    snprintf(buf, cap, "%.2f GB/s", gb);
    return buf;
}

static inline const char *opd2404_format_bytes_short(uint64_t bytes, char *buf, size_t cap) {
    if (!buf || cap < 2u) return "";
    if (bytes < 1024u) {
        snprintf(buf, cap, "%llu B", (unsigned long long)bytes);
        return buf;
    }
    double kb = (double)bytes / 1024.0;
    if (kb < 1024.0) {
        snprintf(buf, cap, "%.0f KB", kb);
        return buf;
    }
    double mb = kb / 1024.0;
    if (mb < 1024.0) {
        snprintf(buf, cap, "%.1f MB", mb);
        return buf;
    }
    double gb = mb / 1024.0;
    if (gb < 1024.0) {
        snprintf(buf, cap, "%.2f GB", gb);
        return buf;
    }
    double tb = gb / 1024.0;
    snprintf(buf, cap, "%.2f TB", tb);
    return buf;
}

/* 4. 28 点 Sparkline 历史曲线缓冲与峰值归一化 */
static inline void opd2404_sparkline_push(double *buf, unsigned cap, unsigned *count, double value) {
    if (!buf || !count || cap == 0u) return;
    if (value < 0.0) value = 0.0;
    if (*count < cap) {
        buf[*count] = value;
        *count += 1u;
    } else {
        if (cap > 1u) {
            memmove(buf, buf + 1u, (size_t)(cap - 1u) * sizeof(double));
        }
        buf[cap - 1u] = value;
    }
}

static inline double opd2404_sparkline_peak(const double *buf, unsigned count, double floor_val) {
    double peak = floor_val > 0.0 ? floor_val : 1.0;
    if (!buf) return peak;
    for (unsigned i = 0u; i < count; ++i) {
        if (buf[i] > peak) peak = buf[i];
    }
    return peak;
}

/* 5. 整机功耗 / SUPERVOOC 电荷泵遥测汇总、定宽瓦数与背光/刷新率辅助 */
typedef struct {
    int pump_vbus_mv;             /* CaihongCharger.PumpVbusMV（毫伏） */
    int pump_ibus_ma;             /* CaihongCharger.PumpIbusMA（毫安） */
    int adapter_rated_watts;      /* CaihongCharger.AdapterRatedWatts（瓦） */
    int telemetry_system_in_mw;   /* PowerTelemetryData.SystemPowerIn（毫瓦） */
    int telemetry_system_load_mw; /* PowerTelemetryData.SystemLoad（毫瓦） */
    int telemetry_battery_mw;     /* PowerTelemetryData.BatteryPower（毫瓦，正充负放） */
    bool has_telemetry_dict;
} PadChargerTelemetryEx;

typedef struct {
    int input_deci_w;       /* 外部输入功率（0.1W），<0 未知 */
    int load_deci_w;        /* 整机实时负载功耗（0.1W），<0 未知 */
    int battery_deci_w;     /* 电芯净功率（0.1W，绝对值），<0 未知 */
    int rated_watts;        /* 适配器额定功率（W），<=0 未知 */
    bool fast_charging;     /* 达到快充（>=18W 或 HV/SUPERVOOC/VOOC 协议） */
    bool supervooc_active;  /* SUPERVOOC / VOOC 闪充协议激活 */
    bool bypass_active;     /* 满电旁路直供或养护上限保持中 */
} PadPowerSummary;

static inline int opd2404_mw_to_deci_w(int64_t mw) {
    int64_t abs_mw = mw < 0 ? -mw : mw;
    if (abs_mw <= 0 || abs_mw > 250000) return -1;
    int64_t dw = (abs_mw + 50) / 100;
    return (dw > 0 && dw <= 2500) ? (int)dw : -1;
}

static inline int opd2404_vi_to_deci_w(int mv, int ma) {
    if (mv <= 0 || ma == 0) return -1;
    int64_t a = ma < 0 ? -(int64_t)ma : (int64_t)ma;
    int64_t dw = ((int64_t)mv * a + 50000) / 100000;
    return (dw > 0 && dw <= 2500) ? (int)dw : -1;
}

static inline PadPowerSummary opd2404_summarize_power_ex(
    const PadBatteryMetrics *bat,
    const PadChargerDetail *chg,
    const PadChargerTelemetryEx *ext,
    const PadChargePolicySummary *pol) {
    PadPowerSummary out;
    memset(&out, 0, sizeof(out));
    out.input_deci_w = -1;
    out.load_deci_w = -1;
    out.battery_deci_w = -1;

    PadBatteryDerived bd = opd2404_derive_battery(bat);
    out.battery_deci_w = bd.power_deci_w;

    if (ext && ext->adapter_rated_watts > 0) {
        out.rated_watts = ext->adapter_rated_watts;
    }

    bool ext_power = (bat && bat->external_power);
    bool is_charging = (bat && bat->is_charging);

    if (ext && ext->has_telemetry_dict) {
        if (ext->telemetry_system_in_mw > 0) {
            out.input_deci_w = opd2404_mw_to_deci_w(ext->telemetry_system_in_mw);
        }
        if (ext->telemetry_system_load_mw > 0) {
            out.load_deci_w = opd2404_mw_to_deci_w(ext->telemetry_system_load_mw);
        }
        if (out.battery_deci_w < 0 && ext->telemetry_battery_mw != 0) {
            out.battery_deci_w = opd2404_mw_to_deci_w(ext->telemetry_battery_mw);
        }
    }

    if (ext_power) {
        int pump_dw = (ext && ext->pump_vbus_mv > 0 && ext->pump_ibus_ma > 0)
            ? opd2404_vi_to_deci_w(ext->pump_vbus_mv, ext->pump_ibus_ma) : -1;
        int usb_dw = (chg && chg->usb_voltage_mv > 0 && chg->usb_current_ma > 0)
            ? opd2404_vi_to_deci_w(chg->usb_voltage_mv, chg->usb_current_ma) : -1;
        int adp_dw = (chg && chg->adapter_watts > 0) ? (chg->adapter_watts * 10) : -1;

        if (pump_dw > out.input_deci_w) {
            out.input_deci_w = pump_dw;
        }
        if (out.input_deci_w < 0 && usb_dw > 0) {
            out.input_deci_w = usb_dw;
        }
        if (out.input_deci_w < 0 && bd.power_deci_w > 0 && is_charging) {
            out.input_deci_w = bd.power_deci_w;
        }
        if (out.input_deci_w < 0 && adp_dw > 0) {
            out.input_deci_w = adp_dw;
        }
        if (out.load_deci_w < 0 && out.input_deci_w > 0) {
            if (is_charging && out.battery_deci_w > 0 && out.input_deci_w > out.battery_deci_w) {
                out.load_deci_w = out.input_deci_w - out.battery_deci_w;
            } else if (!is_charging) {
                int supplement_dw = 0;
                if (ext && ext->has_telemetry_dict && ext->telemetry_battery_mw < 0) {
                    supplement_dw = opd2404_mw_to_deci_w(-ext->telemetry_battery_mw);
                } else if (bat && bat->current_ma < 0 && out.battery_deci_w > 0) {
                    supplement_dw = out.battery_deci_w;
                }
                out.load_deci_w = out.input_deci_w + (supplement_dw > 0 ? supplement_dw : 0);
            }
        }
    } else {
        /* 电池放电时，电芯功率即整机实时负载功耗 */
        if (out.load_deci_w < 0 && out.battery_deci_w > 0) {
            out.load_deci_w = out.battery_deci_w;
        }
    }

    if (chg && opd2404_charger_protocol_is_supervooc(chg->protocol) && ext_power) {
        out.supervooc_active = true;
    }
    if (ext_power && is_charging) {
        if (out.supervooc_active ||
            (chg && opd2404_charger_protocol_is_fast(chg->protocol)) ||
            out.input_deci_w >= 180 ||
            out.battery_deci_w >= 180) {
            out.fast_charging = true;
        }
    }
    if (ext_power && ((pol && pol->holding) || opd2404_charger_is_bypass_or_hold(bat, chg))) {
        out.bypass_active = true;
    }
    return out;
}

static inline PadPowerSummary opd2404_summarize_power(
    const PadBatteryMetrics *bat,
    const PadChargerDetail *chg,
    const PadChargePolicySummary *pol) {
    return opd2404_summarize_power_ex(bat, chg, NULL, pol);
}

/* 定宽紧凑瓦数格式化：<10.0W 输出一位小数（如 "2.5 W"），>=10.0W 四舍五入取整（如 "26 W"） */
static inline const char *opd2404_format_watts_compact(int deci_w, char *buf, size_t cap) {
    if (!buf || cap < 2u) return "";
    if (deci_w < 0) {
        snprintf(buf, cap, "-- W");
        return buf;
    }
    if (deci_w < 100) {
        snprintf(buf, cap, "%d.%d W", deci_w / 10, deci_w % 10);
    } else {
        int rounded = (deci_w + 5) / 10;
        snprintf(buf, cap, "%d W", rounded);
    }
    return buf;
}

/* 背光原始级别（hw.opd2404_brightness 0..2047）转换为 0..100% */
static inline int opd2404_brightness_raw_to_percent(int raw_level, int max_level) {
    if (max_level <= 0 || raw_level < 0) return -1;
    if (raw_level > max_level) raw_level = max_level;
    int pct = (int)(((int64_t)raw_level * 100 + max_level / 2) / max_level);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return pct;
}

/* 固定刷新率与自适应模式的空闲下限是两个不同的控制项。 */
static inline bool opd2404_panel_min_hz_is_valid_preset(int hz) {
    return hz == 30 || hz == 60 || hz == 120;
}

static inline bool opd2404_panel_hz_is_valid_preset(int hz) {
    return hz == 0 || hz == 144 || opd2404_panel_min_hz_is_valid_preset(hz);
}

static inline int opd2404_panel_min_hz_bucket(int hz) {
    if (hz <= 0) return 30;
    if (hz <= 45) return 30;
    if (hz <= 90) return 60;
    return 120;
}

/* 6. 状态栏离屏渲染去重与弹出面板高度限幅 */
typedef struct {
    double width;
    double scale;
    bool committed;
} PadBarRenderState;

static inline bool opd2404_bar_should_render(const PadBarRenderState *st,
                                             bool sig_equal,
                                             bool appearance_equal,
                                             double scale) {
    if (!st || !st->committed) return true;
    if (!sig_equal || !appearance_equal) return true;
    double diff = st->scale - scale;
    if (diff < 0.0) diff = -diff;
    return diff > 0.01;
}

static inline bool opd2404_bar_commit_needs_resize(PadBarRenderState *st,
                                                   double new_width_pt,
                                                   double scale) {
    if (!st) return true;
    double wdiff = st->width - new_width_pt;
    if (wdiff < 0.0) wdiff = -wdiff;
    bool needs = (!st->committed || wdiff > 0.5);
    st->width = new_width_pt;
    st->scale = scale;
    st->committed = true;
    return needs;
}

static inline double opd2404_popover_max_height(double visible_screen_height) {
    if (visible_screen_height <= 0.0) return 640.0;
    double avail = visible_screen_height - 56.0;
    if (avail < 360.0) avail = 360.0;
    if (avail > 860.0) avail = 860.0;
    return avail;
}

/* 屏幕方向角度校验与旋屏后越界窗口几何收拢计算（AX 左上角坐标系） */
typedef struct {
    double x;
    double y;
    double width;
    double height;
} PadRectD;

static inline bool opd2404_rotate_deg_is_valid(int deg) {
    return deg == 0 || deg == 90 || deg == 180 || deg == 270;
}

static inline bool opd2404_fit_window_rect(PadRectD vis, PadRectD win, PadRectD *out) {
    if (!out || vis.width <= 1.0 || vis.height <= 1.0 || win.width <= 1.0 || win.height <= 1.0) {
        return false;
    }
    double nw = win.width > vis.width ? vis.width : win.width;
    double nh = win.height > vis.height ? vis.height : win.height;
    double nx = win.x;
    double ny = win.y;
    if (nx + nw > vis.x + vis.width) nx = vis.x + vis.width - nw;
    if (nx < vis.x) nx = vis.x;
    if (ny + nh > vis.y + vis.height) ny = vis.y + vis.height - nh;
    if (ny < vis.y) ny = vis.y;

    double dx = nx - win.x; if (dx < 0.0) dx = -dx;
    double dy = ny - win.y; if (dy < 0.0) dy = -dy;
    double dw = nw - win.width; if (dw < 0.0) dw = -dw;
    double dh = nh - win.height; if (dh < 0.0) dh = -dh;
    if (dx <= 1.0 && dy <= 1.0 && dw <= 1.0 && dh <= 1.0) {
        return false;
    }
    out->x = nx;
    out->y = ny;
    out->width = nw;
    out->height = nh;
    return true;
}

#ifndef OPD2404_AUTO_SLEEP_IS_VALID_PRESET_DEFINED
#define OPD2404_AUTO_SLEEP_IS_VALID_PRESET_DEFINED
static inline bool opd2404_auto_sleep_is_valid_preset(int sec) {
    return sec == 0 || sec == 10 || sec == 30 || sec == 60;
}
#endif

static inline int opd2404_auto_sleep_bucket_sec(int sec) {
    if (sec <= 0) return 0;
    if (sec <= 20) return 10;
    if (sec <= 45) return 30;
    return 60;
}

static inline uint64_t opd2404_auto_sleep_pack_notify_state(int sec) {
    return OPD2404_AUTO_SLEEP_STATE_VALID_BIT | (uint64_t)(uint32_t)opd2404_auto_sleep_bucket_sec(sec);
}

static inline bool opd2404_perf_profile_is_valid(int profile) {
    return profile == 0 || profile == 1 || profile == 2;
}

static inline int opd2404_perf_profile_bucket(int profile) {
    if (profile <= 0) return 0;
    if (profile >= 2) return 2;
    return 1;
}

static inline uint64_t opd2404_perf_pack_notify_state(int profile) {
    return OPD2404_PERF_STATE_VALID_BIT | (uint64_t)(uint32_t)opd2404_perf_profile_bucket(profile);
}

#ifndef OPD2404_TOUCH_MODE_IS_VALID_DEFINED
#define OPD2404_TOUCH_MODE_IS_VALID_DEFINED
static inline bool opd2404_touch_mode_is_valid(int mode) {
    return mode == 0 || mode == 1;
}
#endif

static inline int opd2404_touch_mode_bucket(int mode) {
    return mode ? 1 : 0;
}

static inline uint64_t opd2404_touch_mode_pack_notify_state(int mode) {
    return OPD2404_TOUCH_MODE_STATE_VALID_BIT | (uint64_t)(uint32_t)opd2404_touch_mode_bucket(mode);
}

#ifndef OPD2404_POGO_PALM_SHARED_HELPERS_DEFINED
#define OPD2404_POGO_PALM_SHARED_HELPERS_DEFINED
static inline bool opd2404_pogo_palm_is_valid_preset(int ms) {
    return ms == 0 || ms == 300 || ms == 500;
}

static inline int opd2404_pogo_palm_bucket_ms(int ms) {
    if (ms <= 0) return 0;
    if (ms <= 400) return 300;
    return 500;
}

static inline uint64_t opd2404_pogo_palm_pack_notify(int ms) {
    return OPD2404_POGO_PALM_STATE_VALID_BIT | (uint64_t)(uint32_t)opd2404_pogo_palm_bucket_ms(ms);
}

static inline bool opd2404_pogo_palm_unpack_notify(uint64_t raw, int *out_ms) {
    if ((raw & OPD2404_POGO_PALM_STATE_VALID_BIT) == 0ULL) return false;
    uint32_t val = (uint32_t)(raw & 0xFFFFFFFFULL);
    if (!opd2404_pogo_palm_is_valid_preset((int)val)) return false;
    if (out_ms) *out_ms = (int)val;
    return true;
}
#endif

#ifndef OPD2404_TOUCH_WAKE_SHARED_HELPERS_DEFINED
#define OPD2404_TOUCH_WAKE_SHARED_HELPERS_DEFINED
static inline bool opd2404_touch_wake_is_valid(int en) {
    return en == 0 || en == 1;
}

static inline int opd2404_touch_wake_normalize(int en) {
    return en ? 1 : 0;
}

static inline uint64_t opd2404_touch_wake_pack_notify(int en) {
    return OPD2404_TOUCH_WAKE_STATE_VALID_BIT | (uint64_t)(uint32_t)opd2404_touch_wake_normalize(en);
}

static inline bool opd2404_touch_wake_unpack_notify(uint64_t raw, int *out_en) {
    if ((raw & OPD2404_TOUCH_WAKE_STATE_VALID_BIT) == 0ULL) return false;
    uint32_t val = (uint32_t)(raw & 0xFFFFFFFFULL);
    if (!opd2404_touch_wake_is_valid((int)val)) return false;
    if (out_en) *out_en = (int)val;
    return true;
}
#endif

typedef struct {
    bool has_auto_sleep;
    int auto_sleep_sec;
    bool has_perf;
    int perf_profile;
    bool has_touch_mode;
    int touch_mode;
    bool has_pogo_palm;
    int pogo_palm_ms;
    bool has_touch_wake;
    int touch_wake;
} PadPowerdStatus;

/* 解析 pad-powerd 控制套接字返回的 "OK auto_sleep=... perf=... touch_mode=... pogo_palm_ms=... touch_wake=..." */
static inline bool opd2404_powerd_parse_status_reply(const char *reply, PadPowerdStatus *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!reply || strncmp(reply, "OK ", 3) != 0) return false;
    const char *body = reply + 3;
    long v = 0;
    bool any = false;
    if (opd2404_find_int_field(body, "auto_sleep", &v) && opd2404_auto_sleep_is_valid_preset((int)v)) {
        out->has_auto_sleep = true;
        out->auto_sleep_sec = (int)v;
        any = true;
    }
    if (opd2404_find_int_field(body, "perf", &v) && opd2404_perf_profile_is_valid((int)v)) {
        out->has_perf = true;
        out->perf_profile = (int)v;
        any = true;
    }
    if (opd2404_find_int_field(body, "touch_mode", &v) && opd2404_touch_mode_is_valid((int)v)) {
        out->has_touch_mode = true;
        out->touch_mode = (int)v;
        any = true;
    }
    if (opd2404_find_int_field(body, "pogo_palm_ms", &v) && opd2404_pogo_palm_is_valid_preset((int)v)) {
        out->has_pogo_palm = true;
        out->pogo_palm_ms = (int)v;
        any = true;
    }
    if (opd2404_find_int_field(body, "touch_wake", &v) && opd2404_touch_wake_is_valid((int)v)) {
        out->has_touch_wake = true;
        out->touch_wake = (int)v;
        any = true;
    }
    return any;
}
/* 判断窗口是否为应用常规可见窗口（排除菜单栏、状态浮窗与 1x1 占位窗口） */
static inline bool opd2404_window_is_regular_visible(int layer, double width, double height) {
    return layer == 0 && width >= 80.0 && height >= 80.0;
}

/* 仅清理已关闭所有可见窗口、仅在后台残留的系统日历进程，避免下次登录被 TAL 误拉起并弹出空白主窗 */
static inline bool opd2404_should_terminate_windowless_calendar(bool is_running, bool has_visible_window) {
    return is_running && !has_visible_window;
}

#endif /* OPD2404_COMPANION_POLICY_H */
