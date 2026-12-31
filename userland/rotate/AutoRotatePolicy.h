/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）四向自动旋屏与传感器解析纯 C 策略引擎。
 * 无框架依赖，C11 / C++17 通用，供 pad-rotated.m 与主机单元测试共用。
 */
#ifndef OPD2404_AUTO_ROTATE_POLICY_H
#define OPD2404_AUTO_ROTATE_POLICY_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

#define OPD2404_ROTATE_APP_ID        "org.opd2404.rotated"
#define OPD2404_ROTATE_LOCK_KEY      "Locked"
#define OPD2404_ROTATE_DEGREES_KEY   "LockedDegrees"
#define OPD2404_ROTATE_NOTIFY        "org.opd2404.rotated.prefs"
#define OPD2404_ROTATE_DID_CHANGE    "org.opd2404.rotated.didChange"

#define OPD2404_ROTATE_SETTLE_MS     240ULL
#define OPD2404_ROTATE_INTERVAL_MS   550ULL
#define OPD2404_ROTATE_DETACH_MS     1500ULL
#define OPD2404_ACCEL_STALE_MS       3000ULL
/* 保持既有 10 Hz 重力采样。静止状态仅按一次传感器过期窗口校验显示与触控。 */
#define OPD2404_ROTATE_SAMPLE_MS     100ULL
#define OPD2404_ROTATE_IDLE_MS       OPD2404_ACCEL_STALE_MS

/* 重力方向分类阈值（毫 m/s^2，1g ≈ 9810） */
#define OPD2404_ACCEL_G_MILLI        9810
#define OPD2404_ACCEL_NORM_MIN_MILLI 6867   /* 0.70g：过滤失重/自由落体 */
#define OPD2404_ACCEL_NORM_MAX_MILLI 13244  /* 1.35g：过滤剧烈摇晃/撞击 */
#define OPD2404_ACCEL_FLAT_Z_MILLI   7800   /* 接近水平时，即使桌面敲击增大平面分量也不旋转 */
#define OPD2404_ACCEL_MIN_AXIS_MILLI 5800   /* 倾斜约 36° 以上即触发主轴旋转，改善手持跟手度 */
#define OPD2404_ACCEL_HYST_RATIO_NUM 14     /* 主轴需大于次轴的 1.4 倍（45° 对角死区防抖） */
#define OPD2404_ACCEL_HYST_RATIO_DEN 10

enum PadUpEdge {
    PAD_EDGE_NONE   = -1,
    PAD_EDGE_TOP    = 0,   /* 默认横屏（顶部朝上） */
    PAD_EDGE_LEFT   = 1,   /* 左侧朝上 */
    PAD_EDGE_BOTTOM = 2,   /* 倒置横屏（底部朝上） */
    PAD_EDGE_RIGHT  = 3,   /* 右侧朝上 */
};

typedef struct {
    bool valid;
    unsigned suid;
    unsigned events;
    int32_t x_milli;
    int32_t y_milli;
    int32_t z_milli;
    unsigned status;
} PadAccelReading;

typedef struct {
    bool valid;
    unsigned started;
    unsigned reports;
    unsigned errors;
    unsigned last_mlux;
} PadAlsReading;

typedef struct {
    uint16_t edge_degrees[4];   /* TOP, LEFT, BOTTOM, RIGHT 对应的 CGDisplayRotation 度数 */
    uint64_t settle_ms;
    uint64_t min_interval_ms;
    uint64_t detach_hold_ms;
} PadRotateConfig;

typedef struct {
    bool has_sample;
    unsigned last_events;
    uint64_t last_update_ms;
} PadAccelFreshness;

static inline void opd2404_accel_freshness_init(PadAccelFreshness *f) {
    if (!f) return;
    memset(f, 0, sizeof(*f));
}

/*
 * 加速度计事件新鲜度守卫：仅当事件计数递增或处于短时防抖窗口内（<= stale_ms）视为有效；
 * 当传感器停止上报超过 stale_ms 时返回 false，调用方维持当前屏幕方向不乱跳。
 */
static inline bool opd2404_accel_sample_is_fresh(PadAccelFreshness *f, unsigned events,
                                                 uint64_t now_ms, uint64_t stale_ms) {
    if (!f || events == 0u) return false;
    if (!f->has_sample || events != f->last_events) {
        f->has_sample = true;
        f->last_events = events;
        f->last_update_ms = now_ms;
        return true;
    }
    if (now_ms < f->last_update_ms) return false;
    return (now_ms - f->last_update_ms) <= stale_ms;
}

typedef struct {
    bool initialized;
    int32_t x_milli;
    int32_t y_milli;
    int32_t z_milli;
} PadAccelFilter;

typedef struct {
    int current_degrees;        /* 当前已显示角度（0/90/180/270），未知为 -1 */
    int last_requested;         /* 最近一次请求切换的角度，未知为 -1 */
    int pending_edge;           /* 正在防抖确认的边缘 */
    uint64_t pending_since_ms;
    bool has_changed;
    uint64_t last_change_ms;
    bool cover_attached;
    bool detach_hold_active;
    uint64_t detach_until_ms;
    bool locked;
    int locked_degrees;         /* 锁定时指定的目标角度（0/90/180/270），未指定为 -1 */
    bool startup_landscape_pending;
} PadRotateState;

static inline bool opd2404_rot_valid_deg(int deg) {
    return deg == 0 || deg == 90 || deg == 180 || deg == 270;
}

static inline void opd2404_rotate_default_config(PadRotateConfig *cfg) {
    if (!cfg) return;
    /* 依据 CoreGraphics CGDisplayRotation() 顺时针语义（与 PadTouchRotation.h 一致）：
     *   - 90°  时桌面顶栏位于物理左边缘（无 USB-C 侧），对应 PAD_EDGE_LEFT（接口朝下）；
     *   - 270° 时桌面顶栏位于物理右边缘（USB-C 侧），对应 PAD_EDGE_RIGHT（接口朝上）。 */
    cfg->edge_degrees[PAD_EDGE_TOP]    = 0u;
    cfg->edge_degrees[PAD_EDGE_LEFT]   = 90u;
    cfg->edge_degrees[PAD_EDGE_BOTTOM] = 180u;
    cfg->edge_degrees[PAD_EDGE_RIGHT]  = 270u;
    cfg->settle_ms = OPD2404_ROTATE_SETTLE_MS;
    cfg->min_interval_ms = OPD2404_ROTATE_INTERVAL_MS;
    cfg->detach_hold_ms = OPD2404_ROTATE_DETACH_MS;
}

static inline bool opd2404_rotate_parse_map(const char *spec, uint16_t out_deg[4]) {
    if (!spec || !out_deg) return false;
    int vals[4];
    const char *p = spec;
    for (int i = 0; i < 4; ++i) {
        if (*p < '0' || *p > '9') return false;
        char *end = NULL;
        long v = strtol(p, &end, 10);
        if (end == p || !opd2404_rot_valid_deg((int)v)) return false;
        vals[i] = (int)v;
        if (i < 3) {
            if (*end != ',') return false;
            p = end + 1;
        } else {
            if (*end != '\0') return false;
        }
    }
    for (int i = 0; i < 4; ++i) out_deg[i] = (uint16_t)vals[i];
    return true;
}

static inline void opd2404_rotate_init(PadRotateState *st) {
    if (!st) return;
    memset(st, 0, sizeof(*st));
    st->current_degrees = -1;
    st->last_requested = -1;
    st->pending_edge = PAD_EDGE_NONE;
    st->locked = true;
    st->locked_degrees = -1;
    st->startup_landscape_pending = true;
}

/* 通知会立即触发检查。自动旋转和拆键盘防抖仍需连续采样，
 * 未完成的强制归位按原有重试间隔复查，避免节流推迟触控对齐。 */
static inline uint64_t opd2404_rotate_poll_ms(const PadRotateState *st, const PadRotateConfig *cfg) {
    if (!st->cover_attached && (!st->locked || st->detach_hold_active))
        return OPD2404_ROTATE_SAMPLE_MS;
    int desired = st->cover_attached ? (int)cfg->edge_degrees[PAD_EDGE_TOP] :
                  st->startup_landscape_pending ? 0 : st->locked_degrees;
    if (desired >= 0 && desired != st->current_degrees)
        return cfg->min_interval_ms;
    return OPD2404_ROTATE_IDLE_MS;
}

static inline const char *opd2404_edge_name(int edge) {
    switch (edge) {
        case PAD_EDGE_TOP:    return "top";
        case PAD_EDGE_LEFT:   return "left";
        case PAD_EDGE_BOTTOM: return "bottom";
        case PAD_EDGE_RIGHT:  return "right";
        default:              return "none";
    }
}

static inline int32_t opd2404_abs_i32(int32_t v) {
    return v < 0 ? (v == INT32_MIN ? INT32_MAX : -v) : v;
}

/*
 * 解析 hw.opd2404_sensors_status 中如下格式的加速度计行：
 *   accel(icm4x607): suid=1 ev=42 m_s2_milli=(120,-9750,800) st=0
 */
static inline bool opd2404_is_docked_cover_transport(const char *transport,
                                                     bool has_attach_prop,
                                                     bool attach_prop) {
    if (has_attach_prop) return attach_prop;
    return transport != NULL && strcmp(transport, "Serial") == 0;
}

static inline void opd2404_rotate_notify_failed(PadRotateState *st, uint64_t now_ms) {
    if (!st) return;
    st->last_requested = st->current_degrees;
    st->has_changed = true;
    st->last_change_ms = now_ms;
}

static inline bool opd2404_parse_accel_status(const char *report, PadAccelReading *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!report) return false;

    /* 若传感器服务离线（ssc 未就绪或 stage < 3），拒绝消费冻结的陈旧样本 */
    if (strstr(report, "ssc(0x190): found=0") != NULL) return false;
    const char *stage_p = strstr(report, "OPD2404 sensors: stage=");
    if (stage_p) {
        char *stage_end = NULL;
        long stg = strtol(stage_p + 23, &stage_end, 10);
        if (stage_end != stage_p + 23 && stg < 3) return false;
    }

    const char *p = strstr(report, "accel(");
    if (!p) return false;
    const char *suid_p = strstr(p, "suid=");
    const char *ev_p = strstr(p, "ev=");
    const char *vec_p = strstr(p, "m_s2_milli=(");
    if (!suid_p || !ev_p || !vec_p) return false;

    /* 避免跨行误匹配后续传感器 */
    const char *nl = strchr(p, '\n');
    if (nl && (suid_p > nl || ev_p > nl || vec_p > nl)) return false;

    char *end = NULL;
    unsigned long suid = strtoul(suid_p + 5, &end, 10);
    if (end == suid_p + 5) return false;
    unsigned long ev = strtoul(ev_p + 3, &end, 10);
    if (end == ev_p + 3) return false;

    const char *q = vec_p + 12;
    long x = strtol(q, &end, 10);
    if (end == q || *end != ',') return false;
    q = end + 1;
    long y = strtol(q, &end, 10);
    if (end == q || *end != ',') return false;
    q = end + 1;
    long z = strtol(q, &end, 10);
    if (end == q || *end != ')') return false;

    unsigned long st = 0;
    const char *st_p = strstr(end, "st=");
    if (st_p && (!nl || st_p < nl)) {
        st = strtoul(st_p + 3, NULL, 10);
    }

    out->suid = (unsigned)suid;
    out->events = (unsigned)ev;
    out->x_milli = (int32_t)x;
    out->y_milli = (int32_t)y;
    out->z_milli = (int32_t)z;
    out->status = (unsigned)st;
    out->valid = (out->suid != 0u && out->events > 0u);
    return out->valid;
}

/*
 * 解析 hw.opd2404_sensors_status 中 ALS HID 诊断行：
 *   als_hid: started=1 reports=12 errors=0 feat_get=1 feat_set=1 last_mlux=125000
 */
static inline bool opd2404_parse_als_hid_status(const char *report, PadAlsReading *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!report) return false;

    const char *p = strstr(report, "als_hid:");
    if (!p) return false;
    const char *nl = strchr(p, '\n');

    const char *s_p = strstr(p, "started=");
    const char *r_p = strstr(p, "reports=");
    const char *e_p = strstr(p, "errors=");
    const char *m_p = strstr(p, "last_mlux=");
    if (!s_p || !r_p || !e_p || !m_p) return false;
    if (nl && (s_p > nl || r_p > nl || e_p > nl || m_p > nl)) return false;

    char *end = NULL;
    out->started = (unsigned)strtoul(s_p + 8, &end, 10);
    if (end == s_p + 8) return false;
    out->reports = (unsigned)strtoul(r_p + 8, &end, 10);
    if (end == r_p + 8) return false;
    out->errors = (unsigned)strtoul(e_p + 7, &end, 10);
    if (end == e_p + 7) return false;
    out->last_mlux = (unsigned)strtoul(m_p + 10, &end, 10);
    if (end == m_p + 10) return false;
    out->valid = true;
    return true;
}

/*
 * 校验加速度矢量模长是否处于静止/平稳握持门限 [0.70g, 1.35g] 内，
 * 自动过滤自由落体失重与剧烈摇晃引起的瞬间加速度畸变。
 */
static inline bool opd2404_accel_norm_valid(int32_t x_milli, int32_t y_milli, int32_t z_milli) {
    int64_t x = (int64_t)x_milli;
    int64_t y = (int64_t)y_milli;
    int64_t z = (int64_t)z_milli;
    int64_t norm2 = x * x + y * y + z * z;
    const int64_t min2 = (int64_t)OPD2404_ACCEL_NORM_MIN_MILLI * (int64_t)OPD2404_ACCEL_NORM_MIN_MILLI;
    const int64_t max2 = (int64_t)OPD2404_ACCEL_NORM_MAX_MILLI * (int64_t)OPD2404_ACCEL_NORM_MAX_MILLI;
    return norm2 >= min2 && norm2 <= max2;
}

/*
 * 将 ICM4x607 原始竖屏传感器轴逆时针旋转 90° 映射至 macOS 原生横屏面板轴：
 *   panel_x = -raw_y （+X 指向右侧 USB-C 边）
 *   panel_y =  raw_x （+Y 指向顶部前摄边）
 *   panel_z =  raw_z （+Z 垂直屏幕向外）
 */
static inline void opd2404_accel_raw_to_panel(int32_t raw_x, int32_t raw_y, int32_t raw_z,
                                              int32_t *panel_x, int32_t *panel_y, int32_t *panel_z) {
    int32_t px = (raw_y == INT32_MIN) ? INT32_MAX : -raw_y;
    int32_t py = raw_x;
    int32_t pz = raw_z;
    if (panel_x) *panel_x = px;
    if (panel_y) *panel_y = py;
    if (panel_z) *panel_z = pz;
}

static inline void opd2404_accel_filter_init(PadAccelFilter *f) {
    if (!f) return;
    memset(f, 0, sizeof(*f));
}

/*
 * 一阶 IIR 低通滤波（alpha = 0.5）：
 * 仅接受模长位于 [0.70g, 1.35g] 的有效重力样本；失重或剧烈摇晃直接丢弃且不污染滤波状态。
 */
static inline bool opd2404_accel_filter_update(PadAccelFilter *f,
                                               int32_t raw_x, int32_t raw_y, int32_t raw_z,
                                               int32_t *out_x, int32_t *out_y, int32_t *out_z) {
    if (!f) return false;
    if (!opd2404_accel_norm_valid(raw_x, raw_y, raw_z)) {
        return false;
    }
    if (!f->initialized) {
        f->x_milli = raw_x;
        f->y_milli = raw_y;
        f->z_milli = raw_z;
        f->initialized = true;
    } else {
        f->x_milli = (int32_t)(((int64_t)f->x_milli + (int64_t)raw_x) / 2);
        f->y_milli = (int32_t)(((int64_t)f->y_milli + (int64_t)raw_y) / 2);
        f->z_milli = (int32_t)(((int64_t)f->z_milli + (int64_t)raw_z) / 2);
    }
    if (out_x) *out_x = f->x_milli;
    if (out_y) *out_y = f->y_milli;
    if (out_z) *out_z = f->z_milli;
    return true;
}

/*
 * 由已对齐到 macOS 原生横屏面板轴的三轴重力加速度分类朝上边缘（PAD_EDGE_*）。
 */
static inline int opd2404_classify_panel_gravity_edge(int32_t panel_x, int32_t panel_y, int32_t panel_z) {
    if (!opd2404_accel_norm_valid(panel_x, panel_y, panel_z)) return PAD_EDGE_NONE;

    int32_t ax = opd2404_abs_i32(panel_x);
    int32_t ay = opd2404_abs_i32(panel_y);
    int32_t az = opd2404_abs_i32(panel_z);

    if (az >= OPD2404_ACCEL_FLAT_Z_MILLI) return PAD_EDGE_NONE;

    if (ay >= OPD2404_ACCEL_MIN_AXIS_MILLI &&
        (int64_t)ay * OPD2404_ACCEL_HYST_RATIO_DEN >= (int64_t)ax * OPD2404_ACCEL_HYST_RATIO_NUM) {
        return panel_y > 0 ? PAD_EDGE_TOP : PAD_EDGE_BOTTOM;
    }

    if (ax >= OPD2404_ACCEL_MIN_AXIS_MILLI &&
        (int64_t)ax * OPD2404_ACCEL_HYST_RATIO_DEN >= (int64_t)ay * OPD2404_ACCEL_HYST_RATIO_NUM) {
        return panel_x > 0 ? PAD_EDGE_RIGHT : PAD_EDGE_LEFT;
    }

    return PAD_EDGE_NONE;
}

/*
 * 由 ICM4x607 原始三轴毫 m/s^2 重力加速度分类哪条边朝上（返回 PAD_EDGE_*）。
 * 分类前统一通过 opd2404_accel_raw_to_panel 逆时针转 90° 到 macOS 横屏面板轴，
 * 并校验 [0.70g, 1.35g] 模长门限、水平平放及 45° 对角死区。
 */
static inline int opd2404_classify_gravity_edge(int32_t raw_x, int32_t raw_y, int32_t raw_z) {
    int32_t px = 0, py = 0, pz = 0;
    opd2404_accel_raw_to_panel(raw_x, raw_y, raw_z, &px, &py, &pz);
    return opd2404_classify_panel_gravity_edge(px, py, pz);
}

static inline void opd2404_rotate_set_cover(PadRotateState *st, bool attached,
                                            const PadRotateConfig *cfg, uint64_t now_ms) {
    if (!st || !cfg) return;
    if (st->cover_attached && !attached) {
        st->detach_hold_active = (cfg->detach_hold_ms > 0ULL);
        st->detach_until_ms = now_ms + cfg->detach_hold_ms;
        st->pending_edge = PAD_EDGE_NONE;
    } else if (attached) {
        st->detach_hold_active = false;
        st->pending_edge = PAD_EDGE_NONE;
        /* 物理吸合磁吸键盘瞬间立即归位横屏，不受此前重力旋转冷却限制 */
        if (!st->cover_attached) st->has_changed = false;
    }
    st->cover_attached = attached;
}

static inline void opd2404_rotate_set_locked_degrees(PadRotateState *st, bool locked, int locked_degrees) {
    if (!st) return;
    st->locked = locked;
    if (locked) {
        st->pending_edge = PAD_EDGE_NONE;
        if (opd2404_rot_valid_deg(locked_degrees)) {
            st->locked_degrees = locked_degrees;
            st->startup_landscape_pending = false;
            st->detach_hold_active = false;
            if (st->current_degrees != locked_degrees) {
                st->last_requested = -1;
                st->has_changed = false;
            }
        } else {
            st->locked_degrees = -1;
        }
    } else {
        /* 解锁后再手动锁定时保留当前方向，不重复执行启动归位。 */
        st->locked_degrees = -1;
        st->startup_landscape_pending = false;
    }
}

static inline void opd2404_rotate_set_locked(PadRotateState *st, bool locked) {
    opd2404_rotate_set_locked_degrees(st, locked, -1);
}

static inline void opd2404_rotate_note_shown(PadRotateState *st, int shown_deg) {
    if (!st || !opd2404_rot_valid_deg(shown_deg)) return;
    st->current_degrees = shown_deg;
}

/*
 * 单步旋屏决策：返回应切换的目标角度（0/90/180/270），或返回 -1 表示维持现状。
 */
static inline int opd2404_rotate_step(PadRotateState *st, const PadRotateConfig *cfg,
                                      int edge, uint64_t now_ms) {
    if (!st || !cfg) return -1;

    /* 1. 最高优先：物理有线 Pogo 磁吸键盘吸合时始终保持 0° 横屏；或首次启动锁定归位 0°。 */
    if (st->current_degrees == 0) st->startup_landscape_pending = false;
    if (st->cover_attached || st->startup_landscape_pending) {
        if (st->current_degrees < 0) return -1;
        int dock_deg = st->cover_attached ? (int)cfg->edge_degrees[PAD_EDGE_TOP] : 0;
        if (st->current_degrees != dock_deg && st->last_requested != dock_deg) {
            if (st->has_changed && now_ms >= st->last_change_ms &&
                (now_ms - st->last_change_ms) < cfg->min_interval_ms) {
                return -1;
            }
            st->last_requested = dock_deg;
            st->has_changed = true;
            st->last_change_ms = now_ms;
            return dock_deg;
        }
        return -1;
    }

    /* 2. 拆下磁吸键盘后的短时防抖窗口，防止拔下瞬间的晃动触发误旋转 */
    if (st->detach_hold_active) {
        if (now_ms < st->detach_until_ms) {
            return -1;
        }
        st->detach_hold_active = false;
    }

    /* 3. 用户在状态栏锁定了自动旋屏：若指定了目标角度（0/90/180/270）则主动对齐，否则维持当前方向 */
    if (st->locked) {
        if (opd2404_rot_valid_deg(st->locked_degrees) && st->current_degrees >= 0) {
            int want = st->locked_degrees;
            if (st->current_degrees != want && st->last_requested != want) {
                if (st->has_changed && now_ms >= st->last_change_ms &&
                    (now_ms - st->last_change_ms) < cfg->min_interval_ms) {
                    return -1;
                }
                st->last_requested = want;
                st->has_changed = true;
                st->last_change_ms = now_ms;
                return want;
            }
        }
        return -1;
    }

    /* 4. 平放、失重/摇晃或对角死区保持当前方向 */
    if (edge < PAD_EDGE_TOP || edge > PAD_EDGE_RIGHT) {
        st->pending_edge = PAD_EDGE_NONE;
        return -1;
    }

    int target_deg = (int)cfg->edge_degrees[edge];
    if (target_deg == st->current_degrees) {
        st->pending_edge = PAD_EDGE_NONE;
        st->last_requested = target_deg;
        return -1;
    }

    /* 5. 连续稳定驻留防抖（默认 380 ms） */
    if (st->pending_edge != edge) {
        st->pending_edge = edge;
        st->pending_since_ms = now_ms;
        return -1;
    }
    if (now_ms < st->pending_since_ms || (now_ms - st->pending_since_ms) < cfg->settle_ms) {
        return -1;
    }

    /* 6. 两次旋转最小冷却间隔（默认 1000 ms） */
    if (st->has_changed && now_ms >= st->last_change_ms &&
        (now_ms - st->last_change_ms) < cfg->min_interval_ms) {
        return -1;
    }

    st->last_requested = target_deg;
    st->has_changed = true;
    st->last_change_ms = now_ms;
    st->pending_edge = PAD_EDGE_NONE;
    return target_deg;
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_AUTO_ROTATE_POLICY_H */
