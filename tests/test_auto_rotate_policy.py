# SPDX-License-Identifier: BSD-2-Clause-Patent
import json
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from installer import assemble
from scripts import build_pad_boot_switch as switch
from scripts import build_pad_release, build_pad_rotated, stage_pad_dualmode as stage
from tests.test_touch_wizard_and_companion import signed_fixture
from tools import build_installer_img

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")


HARNESS = r'''
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include "package/PadTouchRotation.h"
#include "userland/rotate/AutoRotatePolicy.h"
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    /* 1. 触控坐标四向旋转与逆变换严格可逆 */
    const uint32_t angles[4] = {0u, 90u, 180u, 270u};
    const int32_t pts[4][2] = {{0, 0}, {29999, 0}, {0, 21199}, {12345, 6789}};
    for (int a = 0; a < 4; ++a) {
        for (int p = 0; p < 4; ++p) {
            PadRotatedPoint r = opd2404_touch_rotate(angles[a], pts[p][0], pts[p][1],
                                                     OPD2404_PANEL_LOGICAL_W, OPD2404_PANEL_LOGICAL_H);
            PadRotatedPoint u = opd2404_touch_unrotate(angles[a], r.x, r.y,
                                                       OPD2404_PANEL_LOGICAL_W, OPD2404_PANEL_LOGICAL_H);
            assert(u.x == pts[p][0] && u.y == pts[p][1]);
        }
    }

    /* 2. 坐标工具自身的顺时针变换与锁存。诊断鼠标 PadTouchPointer 使用逆角。 */
    uint32_t mx = 0, my = 0;
    opd2404_touch_map_scaled(90u, 0, 21199, 30000, 21200, 32767u, 32767u, &mx, &my);
    assert(mx == 0u && my == 0u);
    opd2404_touch_map_scaled(90u, 29999, 0, 30000, 21200, 32767u, 32767u, &mx, &my);
    assert(mx == 32767u && my == 32767u);

    PadTouchRotationState rst;
    opd2404_touch_rot_init(&rst);
    assert(opd2404_touch_rot_request(&rst, 90u) == 1);
    assert(opd2404_touch_rot_request(&rst, 45u) == 0); /* 非法角度被拒 */
    assert(opd2404_touch_rot_latch(&rst, 0) == 0u);    /* 拖拽中不切换 */
    assert(opd2404_touch_rot_latch(&rst, 1) == 90u);   /* 松手/新按下锁存生效 */
    assert(rst.changes == 1u);

    int tx = 0, ty = 0;
    opd2404_pen_rotate_tilt(90u, 15, -20, &tx, &ty);
    assert(tx == 20 && ty == 15);

    /* 3. ICM4x607 原始竖屏轴逆时针转 90° 到 macOS 原生横屏面板轴 */
    int32_t px = 0, py = 0, pz = 0;
    opd2404_accel_raw_to_panel(9600, -120, 450, &px, &py, &pz);
    assert(px == 120 && py == 9600 && pz == 450);
    opd2404_accel_raw_to_panel(-120, -9600, 300, &px, &py, &pz);
    assert(px == 9600 && py == -120 && pz == 300);

    /* sensors_status 文本解析（加速度计 + ALS HID），原始竖屏轴自然横屏为 +X≈+9600 */
    const char *sample =
        "OPD2404 sensors: stage=3 hall_gpio66=(cfg=0x1)\n"
        "  als(tcs3701): suid=1 ev=12 mlux=240000 raw=120 st=0\n"
        "  accel(icm4x607): suid=1 ev=88 m_s2_milli=(9600,-120,450) st=0\n"
        "  als_hid: started=1 reports=12 errors=0 feat_get=2 feat_set=1 last_mlux=240000\n";
    PadAccelReading ar;
    assert(opd2404_parse_accel_status(sample, &ar));
    assert(ar.events == 88u && ar.x_milli == 9600 && ar.y_milli == -120 && ar.z_milli == 450);
    assert(opd2404_classify_gravity_edge(ar.x_milli, ar.y_milli, ar.z_milli) == PAD_EDGE_TOP);

    PadAlsReading als;
    assert(opd2404_parse_als_hid_status(sample, &als));
    assert(als.started == 1u && als.reports == 12u && als.last_mlux == 240000u);

    /* 4. 失重/剧烈摇晃门限 [0.70g, 1.35g]、平放、对角死区与一阶 IIR 低通滤波 */
    assert(!opd2404_accel_norm_valid(1000, 1000, 1000));   /* 失重 < 0.70g */
    assert(!opd2404_accel_norm_valid(15000, 4000, 1000));  /* 剧烈摇晃 > 1.35g */
    assert(opd2404_accel_norm_valid(9700, 100, 200));      /* 正常 1g */
    assert(opd2404_classify_gravity_edge(2000, 0, 0) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(16000, 0, 0) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(300, -200, 9800) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(100, -5600, 7900) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(-7400, 0, -7800) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(0, -5799, 6500) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(6500, -7200, 500) == PAD_EDGE_NONE);
    assert(opd2404_classify_gravity_edge(5800, 0, 7700) == PAD_EDGE_TOP);

    PadAccelFilter filt;
    opd2404_accel_filter_init(&filt);
    int32_t fx = 0, fy = 0, fz = 0;
    assert(!opd2404_accel_filter_update(&filt, 100, 100, 100, &fx, &fy, &fz));
    assert(opd2404_accel_filter_update(&filt, 9800, 0, 0, &fx, &fy, &fz));
    assert(fx == 9800 && fy == 0 && fz == 0);
    /* 剧烈摇晃样本被拒绝且不污染当前滤波值 */
    assert(!opd2404_accel_filter_update(&filt, 0, -22000, 0, &fx, &fy, &fz));
    assert(filt.x_milli == 9800 && filt.y_milli == 0);
    /* 切到右侧朝上（原始 -Y）时平滑收敛 */
    assert(opd2404_accel_filter_update(&filt, 0, -9800, 0, &fx, &fy, &fz));
    assert(fx == 4900 && fy == -4900);
    assert(opd2404_accel_filter_update(&filt, 0, -9800, 0, &fx, &fy, &fz));
    assert(fx == 2450 && fy == -7350);
    assert(opd2404_classify_gravity_edge(fx, fy, fz) == PAD_EDGE_RIGHT);

    /* 5. 四向原始轴分类、240ms 防抖、550ms 冷却、指定角度锁定与 Pogo 磁吸键盘最高优先 0° */
    PadRotateConfig cfg;
    opd2404_rotate_default_config(&cfg);
    assert(cfg.settle_ms == 240ULL);
    assert(cfg.min_interval_ms == 550ULL);
    /* 原始竖屏传感器读数四向 -> 0° TOP, 90° LEFT（接口朝下）, 180° BOTTOM, 270° RIGHT（接口朝上） */
    const int raw_axes[][3] = {
        {9700, -100, PAD_EDGE_TOP},
        {-100, 9700, PAD_EDGE_LEFT},
        {-9700, 100, PAD_EDGE_BOTTOM},
        {100, -9700, PAD_EDGE_RIGHT}
    };
    for (int a = 0; a < 4; ++a) {
        int edge = opd2404_classify_gravity_edge(raw_axes[a][0], raw_axes[a][1], 200);
        assert(edge == raw_axes[a][2] && cfg.edge_degrees[edge] == angles[a]);

        /* 首次锁定启动，等到有真实回读才归位，不受重力或重映射影响。 */
        PadRotateState boot;
        opd2404_rotate_init(&boot);
        assert(boot.locked && boot.locked_degrees == -1);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 0) == -1);
        opd2404_rotate_note_shown(&boot, (int)angles[a]);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 10) == (a ? 0 : -1));
        opd2404_rotate_note_shown(&boot, 0);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 2000) == -1);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 3000) == -1);

        /* 偏好明确为 false 时不强制横屏，四个方向经 240ms 防抖均可正常旋转。 */
        opd2404_rotate_init(&boot);
        opd2404_rotate_set_locked(&boot, false);
        opd2404_rotate_note_shown(&boot, (int)angles[(a + 1) % 4]);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 10) == -1);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 240) == -1);
        assert(opd2404_rotate_step(&boot, &cfg, edge, 250) == (int)angles[a]);
    }

    PadRotateState st;
    opd2404_rotate_init(&st);
    opd2404_rotate_note_shown(&st, 0);
    opd2404_rotate_set_locked(&st, false);

    /* 240ms 驻留防抖（LEFT=90°, RIGHT=270°） */
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_LEFT, 1000ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_LEFT, 1230ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_LEFT, 1240ULL) == 90);
    opd2404_rotate_note_shown(&st, 90);

    /* 550ms 冷却期内不立刻反转 */
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_RIGHT, 1500ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_RIGHT, 1780ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_RIGHT, 1790ULL) == 270);
    opd2404_rotate_note_shown(&st, 270);

    /* 吸上键盘强制归 0° */
    opd2404_rotate_set_cover(&st, true, &cfg, 3000ULL);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_RIGHT, 3000ULL) == 0);
    opd2404_rotate_note_shown(&st, 0);

    /* 拆下键盘后 1500ms 内防误转，之后恢复 */
    opd2404_rotate_set_cover(&st, false, &cfg, 4000ULL);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_LEFT, 5400ULL) == -1);
    int upright = opd2404_classify_gravity_edge(9600, -120, 450);
    assert(upright == PAD_EDGE_TOP);
    assert(opd2404_rotate_step(&st, &cfg, upright, 5600ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_LEFT, 6000ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_LEFT, 6380ULL) == 90);
    opd2404_rotate_note_shown(&st, 90);

    /* 锁定至指定角度（90° / 180° / 270°），且磁吸键盘吸合仍最高优先归 0° */
    opd2404_rotate_set_locked_degrees(&st, true, 270);
    assert(st.locked && st.locked_degrees == 270);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_BOTTOM, 7000ULL) == 270);
    opd2404_rotate_note_shown(&st, 270);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_BOTTOM, 8000ULL) == -1);
    /* 吸合键盘覆盖指定竖屏锁定，强制回到 0° */
    opd2404_rotate_set_cover(&st, true, &cfg, 9000ULL);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_RIGHT, 9000ULL) == 0);
    opd2404_rotate_note_shown(&st, 0);
    /* 拆下键盘并过 1500ms 防抖后恢复用户锁定的 270° */
    opd2404_rotate_set_cover(&st, false, &cfg, 10000ULL);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_TOP, 11400ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_TOP, 11600ULL) == 270);
    opd2404_rotate_note_shown(&st, 270);

    /* 旋转锁开启（未指定角度）后忽略重力变化 */
    opd2404_rotate_set_locked(&st, true);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_BOTTOM, 13000ULL) == -1);
    assert(opd2404_rotate_step(&st, &cfg, PAD_EDGE_BOTTOM, 14000ULL) == -1);

    /* 自定义角度映射解析 */
    uint16_t mapped[4];
    assert(opd2404_rotate_parse_map("0,270,180,90", mapped));
    assert(mapped[1] == 270u && mapped[3] == 90u);
    assert(!opd2404_rotate_parse_map("0,45,180,90", mapped));
    assert(!opd2404_rotate_parse_map("0,90,180", mapped));

    /* M4-02: 仅物理 Pogo 有线 Serial 算吸合，拆离后的 Bluetooth 无线键盘不锁横屏 */
    assert(opd2404_is_docked_cover_transport("Serial", false, false) == true);
    assert(opd2404_is_docked_cover_transport("Bluetooth", false, false) == false);
    assert(opd2404_is_docked_cover_transport(NULL, false, false) == false);
    assert(opd2404_is_docked_cover_transport("Bluetooth", true, true) == true);
    assert(opd2404_is_docked_cover_transport("Serial", true, false) == false);

    /* M4-03: 磁吸归位请求失败时冷却 1 秒后允许自动重试 */
    PadRotateState rfail;
    opd2404_rotate_init(&rfail);
    opd2404_rotate_set_locked(&rfail, false);
    opd2404_rotate_note_shown(&rfail, 90);
    opd2404_rotate_set_cover(&rfail, true, &cfg, 10000ULL);
    assert(opd2404_rotate_step(&rfail, &cfg, PAD_EDGE_LEFT, 10000ULL) == 0);
    opd2404_rotate_notify_failed(&rfail, 10000ULL);
    assert(opd2404_rotate_step(&rfail, &cfg, PAD_EDGE_LEFT, 10500ULL) == -1);
    assert(opd2404_rotate_step(&rfail, &cfg, PAD_EDGE_LEFT, 11000ULL) == 0);

    /* M4-04: ADSP 传感器断链离线（ssc found=0 或 stage < 3）时拒绝消费冻结样本 */
    const char *offlineSample =
        "OPD2404 sensors: stage=2 hall_gpio66=(cfg=0x1)\n"
        "  ssc(0x190): found=0(0:0)\n"
        "  accel(icm4x607): suid=1 ev=88 m_s2_milli=(-9600,120,450) st=0\n";
    PadAccelReading arOff;
    assert(!opd2404_parse_accel_status(offlineSample, &arOff));

    /* 6. PadCompanion 旋屏越界窗口几何收拢计算 */
    PadRectD vis = {0.0, 25.0, 1060.0, 1475.0}; /* 竖屏可见区 */
    PadRectD inside = {100.0, 100.0, 800.0, 600.0};
    PadRectD outRect = {0};
    assert(!opd2404_fit_window_rect(vis, inside, &outRect));

    PadRectD tooWideAndOff = {900.0, 1200.0, 1200.0, 700.0};
    assert(opd2404_fit_window_rect(vis, tooWideAndOff, &outRect));
    assert(fabs(outRect.width - 1060.0) < 0.5 && fabs(outRect.height - 700.0) < 0.5);
    assert(fabs(outRect.x - 0.0) < 0.5 && fabs(outRect.y - 800.0) < 0.5);
    return 0;
}
'''


class AutoRotatePolicyTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_daemon_start_lock_and_display_readback(self):
        # 使用守护进程实际的偏好、回读和轮询路径，只模拟平台 API。
        src = (ROOT / "userland/rotate/pad-rotated.m").read_text(encoding="utf-8")
        probe = src[src.index("static int run_probe("):src.index("static int run_set_degrees(")]
        self.assertIn("read_lock_pref(false)", probe)
        self.assertIn("read_locked_degrees_pref()", probe)
        self.assertIn("opd2404_rotate_set_locked_degrees(&gState, read_lock_pref(true), read_locked_degrees_pref())",
                      src[src.index("int main("):])
        functions = []
        for signature in ("static bool read_lock_pref(", "static int read_locked_degrees_pref(",
                          "static bool driver_says_asleep(", "static bool can_park(",
                          "static bool sync_shown_rotation(", "static uint64_t step_rotation_once("):
            start = src.index(signature)
            functions.append(src[start:src.index("\n}", start) + 2])
        harness = r"""
#include <assert.h>
#include "userland/rotate/AutoRotatePolicy.h"
typedef bool Boolean;
typedef long CFIndex;
typedef unsigned CGDirectDisplayID;
static bool validPref, pref, validDegPref, service, asleep, gTouchSyncReady, gAllowUnrotatedTouch;
static CFIndex prefDeg = -1;
static int shown = 90, lastTarget = -1, pushes[16], pushCount, gLastSyncedTouchDeg = -1;
static int notifyCount, lastNotifiedDeg = -1;
static int refused = -1;
static uint64_t timeNow;
static PadRotateConfig gCfg;
static PadRotateState gState;
static PadAccelFreshness gAccelFresh;
static PadAccelFilter gAccelFilter;
static bool gPanelAsleep;
static int driverSleep, readError, driverReads;
static size_t driverSize = sizeof(int);
static int sysctlbyname(const char *name, void *out, size_t *len, void *in, size_t size) {
    assert(!strcmp(name, "hw.opd2404_display_sleep") && !in && !size && *len == sizeof(int));
    ++driverReads;
    *(int *)out = driverSleep;
    *len = driverSize;
    return readError;
}
#define CFSTR(s) (s)
#define kCFBooleanTrue true
static bool CFPreferencesAppSynchronize(const char *app) { return strcmp(app, "org.opd2404.rotated") == 0; }
#define CFPreferencesGetAppBooleanValue(key, app, valid) (*(valid) = validPref, pref)
#define CFPreferencesGetAppIntegerValue(key, app, valid) (*(valid) = validDegPref, prefDeg)
#define CFPreferencesSetAppValue(key, value, app) (pref = (value), validPref = true)
#define os_log(...) ((void)0)
#define os_log_error(...) ((void)0)
#define monotonic_ms() timeNow
#define builtin_panel_display() 1
#define session_is_on_console() true
#define CGDisplayIsAsleep(d) asleep
static int read_display_degrees(unsigned d) { return d ? shown : -1; }
static void refresh_touch_service(void) {
    gTouchSyncReady = service;
    gLastSyncedTouchDeg = -1;
}
static bool push_touch_rotation_once(int deg) {
    assert(deg == shown && service);
    if (deg == refused) return false;
    pushes[pushCount++] = gLastSyncedTouchDeg = deg;
    return true;
}
static void post_rotation_did_change(int deg) {
    ++notifyCount;
    lastNotifiedDeg = deg;
}
static bool read_sensors_status_text(char *s, size_t size) {
    assert(size > 100);
    /* 原始竖屏轴 -Y≈-9600 -> 逆时针转 90° 到面板 +X -> PAD_EDGE_RIGHT (270°) */
    strcpy(s, "accel(icm4x607): suid=1 ev=88 m_s2_milli=(120,-9600,450) st=0\n");
    return true;
}
static bool apply_display_rotation(unsigned d, int target, char *err, size_t cap) {
    assert(d && err && cap);
    lastTarget = target;
    if (timeNow >= 1000) shown = target; /* 首次请求延迟生效 */
    return true;
}
""" + "\n".join(functions) + r"""
int main(void) {
    opd2404_rotate_default_config(&gCfg);
    opd2404_rotate_init(&gState);
    opd2404_accel_filter_init(&gAccelFilter);
    assert(read_lock_pref(false) && !validPref); /* --probe 只读 */
    assert(read_locked_degrees_pref() == -1);
    opd2404_rotate_set_locked_degrees(&gState, read_lock_pref(true), read_locked_degrees_pref());
    assert(validPref && pref && gState.locked);
    asleep = true;
    assert(step_rotation_once() == OPD2404_ROTATE_IDLE_MS);
    assert(lastTarget == -1 && gPanelAsleep);
    /* 唤醒通知早于显示状态更新时保持轮询。两端一致且读数有效才可降频。 */
    assert(!can_park(gPanelAsleep, 1499, 1500) && driverReads == 0);
    assert(!can_park(gPanelAsleep, 1500, 1500)); /* 驱动已醒 */
    driverSleep = 1;
    assert(can_park(gPanelAsleep, 1500, 1500));
    readError = -1;
    assert(!can_park(gPanelAsleep, 1500, 1500));
    readError = 0;
    driverSize = 0;
    assert(!can_park(gPanelAsleep, 1500, 1500));
    driverSize = sizeof(int);
    driverSleep = 2;
    assert(!can_park(gPanelAsleep, 1500, 1500));
    driverSleep = 1;
    asleep = false;
    service = true;
    step_rotation_once();
    int reads = driverReads;
    assert(!can_park(gPanelAsleep, 1600, 1500) && driverReads == reads);
    assert(lastTarget == 0 && pushCount == 1 && pushes[0] == 90);
    timeNow = 500;
    assert(step_rotation_once() == OPD2404_ROTATE_INTERVAL_MS);
    assert(pushCount == 1);
    timeNow = 1000;
    step_rotation_once();
    assert(shown == 0 && pushCount == 2 && pushes[1] == 0 && notifyCount == 1 && lastNotifiedDeg == 0);
    assert(step_rotation_once() == OPD2404_ROTATE_IDLE_MS);
    shown = 180; /* 外部改变显示角度，锁定也同步 */
    step_rotation_once();
    assert(shown == 180 && pushCount == 3 && pushes[2] == 180);

    /* 通过 LockedDegrees=90 直接锁定到竖屏 90° */
    validDegPref = true;
    prefDeg = 90;
    opd2404_rotate_set_locked_degrees(&gState, read_lock_pref(true), read_locked_degrees_pref());
    timeNow = 1500;
    step_rotation_once();
    assert(shown == 90 && lastNotifiedDeg == 90);

    /* 解锁后自动跟随重力旋转至 270°（240ms 防抖） */
    pref = false;
    validDegPref = false;
    prefDeg = -1;
    opd2404_rotate_set_locked_degrees(&gState, read_lock_pref(true), read_locked_degrees_pref());
    assert(!pref && !gState.locked);
    timeNow = 2000;
    step_rotation_once();
    timeNow = 2400;
    refused = 270;
    step_rotation_once();
    assert(shown == 90 && pushes[pushCount - 1] == 90); /* 写入失败，回退并重新同步 */
    refused = -1;
    timeNow = 3500;
    step_rotation_once();
    timeNow = 3900;
    step_rotation_once();
    assert(shown == 270 && pushes[pushCount - 1] == 270 && lastNotifiedDeg == 270);
    assert(step_rotation_once() == OPD2404_ROTATE_SAMPLE_MS);
    opd2404_rotate_set_cover(&gState, true, &gCfg, timeNow);
    assert(step_rotation_once() == OPD2404_ROTATE_IDLE_MS && shown == 0);
    opd2404_rotate_set_cover(&gState, false, &gCfg, timeNow);
    assert(step_rotation_once() == OPD2404_ROTATE_SAMPLE_MS);

    opd2404_rotate_init(&gState);
    service = false;
    refresh_touch_service();
    step_rotation_once();
    assert(shown == 0); /* 无旋转属性仍可安全归位 */
    int before = pushCount;
    service = true;
    step_rotation_once();
    assert(pushCount == before + 1 && pushes[before] == 0);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "rotation_daemon"
            subprocess.run(
                [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                 "-x", "c", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_auto_rotate_and_touch_rotation_c_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_auto_rotate.c"
            exe = Path(tmp) / "test_auto_rotate"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src),
                 *([] if sys.platform == "win32" else ["-lm"]), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_idle_rotation_wakes_on_display_preferences_and_session_events(self):
        source = (ROOT / "userland/rotate/pad-rotated.m").read_text(encoding="utf-8")
        for event in ("NSWorkspaceScreensDidWakeNotification", "NSWorkspaceSessionDidBecomeActiveNotification",
                      "display_reconfig_cb", "OPD2404_ROTATE_NOTIFY", "cover_interest_cb"):
            start = source.index(event)
            self.assertIn("refresh_rotation();", source[start:start + 700])
        self.assertIn("dispatch_source_set_timer(gPollTimer", source)
        self.assertNotIn("scheduledTimerWithTimeInterval:0.10", source)
        self.assertIn("gPanelAsleep && nowMs < gWakeGraceUntil", source)
        self.assertIn("next = OPD2404_ROTATE_SAMPLE_MS;", source)
        self.assertIn("else { gWakeGraceUntil = 0; }", source)

    def test_rotated_build_stage_compose_and_kernel_contracts(self):
        self.assertIn("build_pad_rotated", build_installer_img.RUNTIME["scripts"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "userland/pad-rotated"
            with patch.object(switch, "IDENT", build_pad_rotated.IDENT):
                data, cdhash = signed_fixture()

            def tool(cmd, *, env, check):
                if Path(cmd[0]).name == "clang":
                    self.assertIn(("-framework", "AppKit"), list(zip(cmd, cmd[1:])))
                if Path(cmd[0]).name == "ldid-metal":
                    Path(cmd[-1]).write_bytes(data)

            with patch.object(sys, "argv", ["build", "--output", str(out)]), \
                    patch.object(subprocess, "run", tool), patch("builtins.print"):
                build_pad_rotated.main()

            files, hashes = {}, []
            report = stage.stage_rotated_into_addon(files, hashes, out, required=True)
            self.assertEqual(report["cdhash"], cdhash)
            self.assertEqual(files[build_pad_rotated.BINARY][0], 0o755)
            job = plistlib.loads(files[build_pad_rotated.PLIST][1])
            self.assertEqual(job["Label"], "org.opd2404.rotated")
            self.assertEqual(job["LimitLoadToSessionType"], ["Aqua", "LoginWindow"])
            self.assertEqual(job["ProgramArguments"], ["/private/var/ngpu/bin/pad-rotated"])
            self.assertTrue(job["RunAtLoad"])

            (root / "userland/cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, base), root)
            addon = (root / "addon.bin").read_bytes()
            self.assertIn(b"bin/pad-rotated", addon)
            self.assertIn(b"Library/LaunchAgents/org.opd2404.rotated.plist", addon)
            cache = (root / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            self.assertIn(cdhash, [cache[i:i + 20].hex() for i in range(offset + 24, len(cache), 24)])

            opt_labels = {label for label, _ in build_pad_release.OPTIONAL_USERLAND_PACKAGES}
            self.assertIn("pad-rotated", opt_labels)

        # 验证内核触控/手写笔旋转属性、默认停止二次旋转（Issue #7-2 根治）与 GPI DMA / 跨底包通用固件保护
        digitizer_inc = (ROOT / "package/PadTouchDigitizer.inc").read_text(encoding="utf-8")
        self.assertIn("OPD2404_TOUCH_ROTATION_PROPERTY", digitizer_inc)
        self.assertIn("setProperties(", digitizer_inc)
        self.assertIn("setProperty(OPD2404_TOUCH_ROTATION_PROPERTY, 0ULL, 32u)", digitizer_inc)
        self.assertIn("num->unsigned64BitValue() > 270u", digitizer_inc)
        self.assertIn("opd2404_touch_rot_valid(deg)", digitizer_inc)
        self.assertIn("opd2404_touch_set_rotation(static_cast<int>(deg))", digitizer_inc)

        touch_cpp = (ROOT / "package/PadTouchHid.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_touch_set_rotation", touch_cpp)
        self.assertIn("OPD2404_KERNEL_TOUCH_ROTATE_ARG", touch_cpp)
        self.assertIn("kernelTouchRotateEnabledMask()", touch_cpp)
        self.assertIn("opd2404_touch_rot_mask_matches", touch_cpp)
        self.assertIn("padPointer != nullptr", touch_cpp)

        pen_inc = (ROOT / "package/PadPanelPen.inc").read_text(encoding="utf-8")
        self.assertIn("displayUUID", pen_inc)
        self.assertIn("panelPenTipDown", pen_inc)
        self.assertIn("padPanelPenKernelRotateMask()", pen_inc)
        self.assertIn("opd2404_touch_rot_mask_matches", pen_inc)

        gpio_inc = (ROOT / "package/PadTouchGpio.inc").read_text(encoding="utf-8")
        self.assertIn("PadTouchGpiWire.inc", gpio_inc)
        self.assertIn("isb\\n\\tmrs", gpio_inc)
        self.assertNotIn("isb; mrs", gpio_inc)
        self.assertIn("padTouchReloadsSpared", gpio_inc)
        self.assertIn("fw->count >= 2 && fw->count <= NVT_MAX_PARTITIONS", gpio_inc)
        self.assertNotIn("version = 0x1d", gpio_inc)

        kernel_c = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("opd2404_touch_rotation", kernel_c)

        rotated_m = (ROOT / "userland/rotate/pad-rotated.m").read_text(encoding="utf-8")
        for token in (
            "OPD2404_TOUCH_ROTATION_PROPERTY",
            "gTouchSyncReady",
            "SLSSetDisplayRotation",
            "MonitorPanel",
            "restore_display_hidpi_mode",
            "gRotationInFlight",
            "display_reconfig_cb",
            "NSWorkspaceScreensDidWakeNotification",
            "NSWorkspaceDidWakeNotification",
            "guard_external_displays",
            "OPD2404_ROTATE_DEGREES_KEY",
            "OPD2404_ROTATE_DID_CHANGE",
        ):
            self.assertIn(token, rotated_m)

        companion_h = (ROOT / "userland/pad-companion/CompanionPolicy.h").read_text(encoding="utf-8")
        for token in (
            "org.opd2404.rotated",
            "OPD2404_ROTATE_PREFS_DEGREES_KEY",
            "OPD2404_COMPANION_PREF_FIT_WINDOWS",
            "OPD2404_OSK_MODE_NOTIFY_NAME",
            "opd2404_fit_window_rect",
        ):
            self.assertIn(token, companion_h)

        mp_pos = rotated_m.index("if (gMp.ready && apply_rotation_via_mp(")
        sls_pos = rotated_m.index("if (gSls.ready && apply_rotation_via_sls(")
        self.assertLess(mp_pos, sls_pos)

        companion_m = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        popover_h = (ROOT / "userland/pad-companion/CaihongStatusPopover.h").read_text(encoding="utf-8")
        self.assertIn("imageWithSystemSymbolName:", popover_h)
        for token in (
            "OPD2404_ROTATE_DID_CHANGE_NOTIFY",
            "AXUIElementSetMessagingTimeout",
            "axQueue",
            "OPD2404_OSK_MODE_NOTIFY_NAME",
            "OPD2404_COMPANION_PREF_BETA_CHANNEL",
        ):
            self.assertIn(token, companion_m)


if __name__ == "__main__":
    unittest.main()
