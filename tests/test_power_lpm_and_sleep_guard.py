# SPDX-License-Identifier: BSD-2-Clause-Patent
"""低电量模式硬件降频联动与极低电量防掉电自动休眠保护测试。"""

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
from scripts import build_pad_boot_switch as switch, build_pad_powerd as powerd, stage_pad_dualmode as stage
from tests.test_boot_handoff_policy import signed_fixture
from tools import build_installer_img

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)

HARNESS = r'''
#include <assert.h>
#include "userland/powerd/PowerPolicy.h"

int main(void) {
    /* 1. 极低电量 3 次防抖（每次至少间隔 10s）+ 90s 唤醒宽限期 + 冷却防死循环休眠 */
    PadPowerGuard g;
    opd2404_power_guard_init(&g, 1000ULL);

    /* 刚唤醒 90s 宽限期内即使连续 3 次 2% 也不立即重睡 */
    for (unsigned i = 0; i < 4; ++i) {
        PadPowerSample s = {2, true, false, false, -800, 10000ULL + i * 15000ULL};
        assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);
    }

    /* 超过 90s 宽限期，确认连续达到阈值触发休眠 */
    PadPowerSample crit = {3, true, false, false, -900, 100000ULL};
    assert(opd2404_power_step(&g, &crit) == PAD_PWR_ACTION_SLEEP);

    /* 冷却 120s 内不重复触发 */
    PadPowerSample crit2 = {2, true, false, false, -900, 150000ULL};
    assert(opd2404_power_step(&g, &crit2) == PAD_PWR_ACTION_NONE);

    /* M2-005: 1 秒内连打多次高频通知不得推进超过 1 次确认计数 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample burst1 = {2, true, false, false, -800, 200000ULL};
    PadPowerSample burst2 = {2, true, false, false, -800, 200500ULL};
    PadPowerSample burst3 = {2, true, false, false, -800, 201000ULL};
    assert(opd2404_power_step(&g, &burst1) == PAD_PWR_ACTION_NONE);
    assert(opd2404_power_step(&g, &burst2) == PAD_PWR_ACTION_NONE);
    assert(opd2404_power_step(&g, &burst3) == PAD_PWR_ACTION_NONE);
    assert(g.critical_streak == 1);

    /* 插上充电器立即清零连续计数并允许恢复 */
    PadPowerSample chg = {3, true, true, true, 2500, 300000ULL};
    assert(opd2404_power_step(&g, &chg) == PAD_PWR_ACTION_NONE);
    assert(g.critical_streak == 0);

    /* 2. M2-004: 唤醒与无效采样必须清零弱充计时状态 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample w0 = {2, true, true, false, -200, 100000ULL};
    assert(opd2404_power_step(&g, &w0) == PAD_PWR_ACTION_NONE);
    assert(g.weak_drain_active);
    opd2404_power_guard_on_wake(&g, 110000ULL);
    assert(!g.weak_drain_active);

    /* 外接弱充连续净放电 >= 30s 且满 3 次间隔确认后触发休眠 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample wd0 = {2, true, true, false, -200, 100000ULL};
    assert(opd2404_power_step(&g, &wd0) == PAD_PWR_ACTION_NONE);
    PadPowerSample wd1 = {2, true, true, false, -200, 130000ULL};
    assert(opd2404_power_step(&g, &wd1) == PAD_PWR_ACTION_NONE);
    PadPowerSample wd2 = {2, true, true, false, -200, 145000ULL};
    assert(opd2404_power_step(&g, &wd2) == PAD_PWR_ACTION_NONE);
    PadPowerSample wd3 = {2, true, true, false, -200, 160000ULL};
    assert(opd2404_power_step(&g, &wd3) == PAD_PWR_ACTION_SLEEP);

    /* 3. 低电量警告仅触发一次，电量回升后复位 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample warn1 = {10, true, false, false, -600, 200000ULL};
    assert(opd2404_power_step(&g, &warn1) == PAD_PWR_ACTION_WARN);
    PadPowerSample warn2 = {9, true, false, false, -600, 215000ULL};
    assert(opd2404_power_step(&g, &warn2) == PAD_PWR_ACTION_NONE);

    /* 4. M2-002 & M2-003 & R2-01: 仅无损联动 GPU 档位，读取或写入失败时均不提交状态 */
    PadLpmState st;
    opd2404_lpm_init(&st);
    PadLpmPlan pReadFailIn = opd2404_lpm_plan(&st, true, false, 0);
    assert(pReadFailIn.defer_commit && !pReadFailIn.write_gpu);
    opd2404_lpm_commit(&st, &pReadFailIn, true);
    assert(!st.active && !st.gpu_overridden);

    PadLpmPlan p1 = opd2404_lpm_plan(&st, true, true, 0);
    assert(!p1.defer_commit && p1.write_gpu && p1.gpu_max_level == OPD2404_LPM_GPU_MAX_LEVEL);
    opd2404_lpm_commit(&st, &p1, false); /* 模拟写入失败 */
    assert(!st.active && !st.gpu_overridden);

    opd2404_lpm_commit(&st, &p1, true); /* 写入成功 */
    assert(st.active && st.gpu_overridden && st.saved_gpu_max_level == 0);

    /* 退出 LPM 时若临时读取失败，必须保留覆盖状态待后续重试 */
    PadLpmPlan pReadFailOut = opd2404_lpm_plan(&st, false, false, 0);
    assert(pReadFailOut.defer_commit && !pReadFailOut.write_gpu);
    opd2404_lpm_commit(&st, &pReadFailOut, true);
    assert(st.active && st.gpu_overridden && st.saved_gpu_max_level == 0);

    /* 退出 LPM 还原失败时保留保存状态以供重试 */
    PadLpmPlan p2 = opd2404_lpm_plan(&st, false, true, OPD2404_LPM_GPU_MAX_LEVEL);
    assert(!p2.defer_commit && p2.write_gpu && p2.gpu_max_level == 0);
    opd2404_lpm_commit(&st, &p2, false);
    assert(st.active && st.gpu_overridden);
    opd2404_lpm_commit(&st, &p2, true);
    assert(!st.active && !st.gpu_overridden);

    /* 用户原本 GPU 已锁 2 档时开启 LPM 不得反向拔高 */
    PadLpmPlan p3 = opd2404_lpm_plan(&st, true, true, 2);
    assert(!p3.write_gpu);

    /* 5. 息屏自动深睡编排：预设编解码、硬件活跃解析与防误睡守卫 */
    assert(opd2404_auto_sleep_is_valid_preset(0));
    assert(opd2404_auto_sleep_is_valid_preset(10));
    assert(opd2404_auto_sleep_is_valid_preset(30));
    assert(opd2404_auto_sleep_is_valid_preset(60));
    assert(!opd2404_auto_sleep_is_valid_preset(15));
    assert(!opd2404_auto_sleep_is_valid_preset(-1));
    assert(opd2404_auto_sleep_normalize_sec(-5) == 0);
    assert(opd2404_auto_sleep_normalize_sec(0) == 0);
    assert(opd2404_auto_sleep_normalize_sec(12) == 10);
    assert(opd2404_auto_sleep_normalize_sec(35) == 30);
    assert(opd2404_auto_sleep_normalize_sec(120) == 60);

    int unpacked = -1;
    assert(!opd2404_auto_sleep_unpack_notify(10ULL, &unpacked));
    assert(!opd2404_auto_sleep_unpack_notify(OPD2404_AUTO_SLEEP_STATE_VALID_BIT | 15ULL, &unpacked));
    assert(opd2404_auto_sleep_unpack_notify(opd2404_auto_sleep_pack_notify(30), &unpacked) && unpacked == 30);
    assert(opd2404_auto_sleep_unpack_notify(opd2404_auto_sleep_pack_notify(0), &unpacked) && unpacked == 0);

    /* DP 与 USB 主机设备状态解析：严格词边界，包含 alt(hpd=1) 握手态；纯充电器不阻塞深睡 */
    assert(OPD2404_AUTO_SLEEP_DEFAULT_SEC == 0);
    assert(!opd2404_dp_status_is_active(NULL));
    assert(!opd2404_dp_status_is_active("OPD2404 dp: stage=0\n  dpu: on=0\n  ext: conn=0\n"));
    assert(!opd2404_dp_status_is_active("  ext: conn=10\n  dpu: on=12\n  hpd=10\n  foo_hpd=1\n"));
    assert(opd2404_dp_status_is_active("  ext: conn=1 mode=1920x1080@60Hz\n"));
    assert(opd2404_dp_status_is_active("  dpu: on=1 dual=0\n"));
    assert(opd2404_dp_status_is_active("  alt(cc=1 hpd=1 irq=0)\n  dpu: on=0\n"));
    assert(!opd2404_usb_status_has_host_devices(NULL));
    assert(!opd2404_usb_status_has_host_devices("  xhci: fault=0 devs=0(none)\n"));
    assert(opd2404_usb_status_has_host_devices("  xhci: fault=0 devs=2(1234:5678,abcd:0001)\n"));
    assert(!opd2404_usb_status_has_host_devices("  role: chg=1 vbus=0 devs=0\n"));

    /* 状态机：默认 10s 满延迟触发；活跃任务重置计时；亮屏不启用高频定时器 */
    PadAutoSleepGuard ag;
    opd2404_auto_sleep_init(&ag, 0ULL);
    assert(!opd2404_auto_sleep_needs_fast_poll(&ag, true, 10u, false));
    assert(opd2404_auto_sleep_needs_fast_poll(&ag, true, 10u, true));

    /* 唤醒宽限期 30s 内不进入倒计时 */
    PadAutoSleepSample as = {true, 10u, true, false, false, false, false, 15000ULL};
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    assert(!ag.dark_tracking);

    /* 宽限期后首次采样开始计时，满 10s 触发深睡 */
    as.now_ms = 35000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    assert(ag.dark_tracking);
    as.now_ms = 44999ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    /* 中途出现阻塞任务（如外接屏/USB/断言）立即重置计时 */
    as.dp_active = true;
    as.now_ms = 45000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    assert(!ag.dark_tracking);
    as.dp_active = false;
    as.now_ms = 46000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    as.now_ms = 56000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_SLEEP);
    /* 正常触发后进入 60s 冷却 */
    opd2404_auto_sleep_on_result(&ag, 56000ULL, true);
    as.now_ms = 90000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    as.now_ms = 117000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    as.now_ms = 127000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_SLEEP);

    /* 连续失败 3 次锁定直至亮屏后复位 */
    opd2404_auto_sleep_init(&ag, 0ULL);
    for (int i = 0; i < 3; ++i) {
        uint64_t t0 = 40000ULL + (uint64_t)i * 60000ULL;
        as.now_ms = t0;
        assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
        as.now_ms = t0 + 10000ULL;
        assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_SLEEP);
        opd2404_auto_sleep_on_result(&ag, t0 + 10000ULL, false);
    }
    assert(ag.latched_until_bright);
    assert(!opd2404_auto_sleep_needs_fast_poll(&ag, true, 10u, true));
    /* 亮屏解除锁定 */
    as.display_asleep = false;
    as.now_ms = 300000ULL;
    assert(opd2404_auto_sleep_step(&ag, &as) == PAD_AUTO_SLEEP_ACTION_NONE);
    assert(!ag.latched_until_bright && ag.fail_streak == 0);

    /* 6. 三档性能与温控模式：节能/均衡/性能编解码、LPM 抢占、高温自动回退与精准还原 */
    assert(opd2404_perf_is_valid_profile(PAD_PERF_PROFILE_ECO));
    assert(opd2404_perf_is_valid_profile(PAD_PERF_PROFILE_BALANCED));
    assert(opd2404_perf_is_valid_profile(PAD_PERF_PROFILE_PERFORMANCE));
    assert(!opd2404_perf_is_valid_profile(3));
    assert(opd2404_perf_normalize_profile(-2) == PAD_PERF_PROFILE_ECO);
    assert(opd2404_perf_normalize_profile(9) == PAD_PERF_PROFILE_PERFORMANCE);
    int perf_unpacked = -1;
    assert(!opd2404_perf_unpack_notify(2ULL, &perf_unpacked));
    assert(!opd2404_perf_unpack_notify(OPD2404_PERF_STATE_VALID_BIT | 5ULL, &perf_unpacked));
    assert(opd2404_perf_unpack_notify(opd2404_perf_pack_notify(PAD_PERF_PROFILE_ECO), &perf_unpacked) &&
           perf_unpacked == PAD_PERF_PROFILE_ECO);

    PadPerfState pst;
    opd2404_perf_init(&pst);
    /* 任一 sysctl 读取失败必须 defer，绝不丢失原值 */
    PadPerfPlan pfDefer = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_ECO, false, 0,
                                            false, 0, true, 0, true, 0);
    assert(pfDefer.defer_commit && !pfDefer.write_lpm_flag && !pfDefer.write_gpu);

    /* 手动切节能模式：写 LPM=1、CPU=1600 MHz、GPU=3 */
    PadPerfPlan pfEco = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_ECO, false, 0,
                                          true, 0, true, 1800, true, 0);
    assert(!pfEco.defer_commit && pfEco.effective_profile == PAD_PERF_PROFILE_ECO);
    assert(pfEco.write_lpm_flag && pfEco.lpm_flag == 1);
    assert(pfEco.write_cpu_cap && pfEco.cpu_cap_mhz == OPD2404_PERF_ECO_CPU_CAP_MHZ);
    assert(pfEco.write_gpu && pfEco.gpu_max_level == OPD2404_PERF_ECO_GPU_MAX_LEVEL);
    opd2404_perf_commit(&pst, &pfEco, false); /* 写入失败不提交 */
    assert(!pst.active_cap && !pst.gpu_overridden);
    opd2404_perf_commit(&pst, &pfEco, true);
    assert(pst.active_cap && pst.gpu_overridden && pst.saved_cpu_cap_mhz == 1800);

    /* 性能模式遇系统 LPM 优先节能，遇高温重压自动回退均衡 */
    PadPerfPlan pfSysLpm = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_PERFORMANCE, true, 0,
                                             true, 1, true, 1600, true, 3);
    assert(pfSysLpm.effective_profile == PAD_PERF_PROFILE_ECO);
    PadPerfPlan pfHot = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_PERFORMANCE, false, 2,
                                          true, 1, true, 1600, true, 3);
    assert(pfHot.effective_profile == PAD_PERF_PROFILE_BALANCED);
    assert(pfHot.write_lpm_flag && pfHot.lpm_flag == 0);
    assert(pfHot.write_cpu_cap && pfHot.cpu_cap_mhz == 1800);
    assert(pfHot.write_gpu && pfHot.gpu_max_level == 0);
    opd2404_perf_commit(&pst, &pfHot, true);
    assert(!pst.active_cap && !pst.gpu_overridden && !pst.lpm_flag_overridden);

    /* 用户手动改写过 GPU 档位后，切回均衡不得粗暴覆盖用户手动档位 */
    opd2404_perf_init(&pst);
    PadPerfPlan pfEco2 = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_ECO, false, 0,
                                           true, 0, true, 1800, true, 0);
    opd2404_perf_commit(&pst, &pfEco2, true);
    PadPerfPlan pfKeepUser = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_BALANCED, false, 0,
                                               true, 1, true, 1600, true, 2);
    assert(!pfKeepUser.write_gpu);

    /* 部分写入失败时 opd2404_perf_commit_partial 仍记录已生效项，退出可准确回滚 */
    opd2404_perf_init(&pst);
    PadPerfPlan pfPartial = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_ECO, false, 0,
                                              true, 0, true, 1800, true, 0);
    opd2404_perf_commit_partial(&pst, &pfPartial, true, true, false);
    assert(pst.active_cap);
    assert(pst.lpm_flag_overridden && pst.cpu_cap_overridden && !pst.gpu_overridden);
    PadPerfPlan pfRecover = opd2404_perf_plan(&pst, PAD_PERF_PROFILE_BALANCED, false, 0,
                                              true, 1, true, 1600, true, 0);
    assert(pfRecover.write_lpm_flag && pfRecover.lpm_flag == 0);
    assert(pfRecover.write_cpu_cap && pfRecover.cpu_cap_mhz == 1800);
    assert(!pfRecover.write_gpu);
    opd2404_perf_commit_partial(&pst, &pfRecover, true, true, true);
    assert(!pst.lpm_flag_overridden && !pst.cpu_cap_overridden && !pst.gpu_overridden);

    /* 7. boot-switch ota-status state=running 精确解析 */
    assert(!opd2404_bootd_ota_status_is_running(NULL));
    assert(!opd2404_bootd_ota_status_is_running(""));
    assert(!opd2404_bootd_ota_status_is_running("OK state=idle percent=0 stage=idle code=0\n"));
    assert(!opd2404_bootd_ota_status_is_running("OK state=running_fake percent=10\n"));
    assert(!opd2404_bootd_ota_status_is_running("OK mystate=running percent=10\n"));
    assert(opd2404_bootd_ota_status_is_running("OK state=running percent=42 stage=download code=0\n"));
    assert(opd2404_bootd_ota_status_is_running("state=running"));

    /* 8. 打字防误触与息屏触控唤醒编解码 */
    assert(opd2404_pogo_palm_is_valid_preset(0) && opd2404_pogo_palm_is_valid_preset(300) &&
           opd2404_pogo_palm_is_valid_preset(500) && !opd2404_pogo_palm_is_valid_preset(250));
    assert(opd2404_pogo_palm_bucket_ms(-10) == 0 && opd2404_pogo_palm_bucket_ms(300) == 300 &&
           opd2404_pogo_palm_bucket_ms(800) == 500);
    int palm_unpacked = -1;
    assert(!opd2404_pogo_palm_unpack_notify(300ULL, &palm_unpacked));
    assert(!opd2404_pogo_palm_unpack_notify(OPD2404_POGO_PALM_STATE_VALID_BIT | 250ULL, &palm_unpacked));
    assert(opd2404_pogo_palm_unpack_notify(opd2404_pogo_palm_pack_notify(500), &palm_unpacked) &&
           palm_unpacked == 500);
    assert(opd2404_touch_wake_is_valid(0) && opd2404_touch_wake_is_valid(1) && !opd2404_touch_wake_is_valid(2));
    assert(opd2404_touch_wake_normalize(0) == 0 && opd2404_touch_wake_normalize(5) == 1);
    int wake_unpacked = -1;
    assert(!opd2404_touch_wake_unpack_notify(1ULL, &wake_unpacked));
    assert(opd2404_touch_wake_unpack_notify(opd2404_touch_wake_pack_notify(0), &wake_unpacked) &&
           wake_unpacked == 0);

    /* 9. 跨 UID 控制套接字单行命令协议解析 */
    PadPowerdCmd pcmd;
    assert(opd2404_powerd_parse_cmd("get", &pcmd) && pcmd.kind == PAD_POWERD_CMD_GET);
    assert(opd2404_powerd_parse_cmd("set auto_sleep 30", &pcmd) &&
           pcmd.kind == PAD_POWERD_CMD_SET_AUTO_SLEEP && pcmd.value == 30);
    assert(opd2404_powerd_parse_cmd("set perf 2", &pcmd) &&
           pcmd.kind == PAD_POWERD_CMD_SET_PERF && pcmd.value == 2);
    assert(opd2404_powerd_parse_cmd("set touch_mode 1", &pcmd) &&
           pcmd.kind == PAD_POWERD_CMD_SET_TOUCH_MODE && pcmd.value == 1);
    assert(opd2404_powerd_parse_cmd("set pogo_palm_ms 500", &pcmd) &&
           pcmd.kind == PAD_POWERD_CMD_SET_POGO_PALM && pcmd.value == 500);
    assert(opd2404_powerd_parse_cmd("set touch_wake 0", &pcmd) &&
           pcmd.kind == PAD_POWERD_CMD_SET_TOUCH_WAKE && pcmd.value == 0);
    assert(!opd2404_powerd_parse_cmd("", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set auto_sleep 15", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set perf 3", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set touch_mode 2", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set pogo_palm_ms 250", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set touch_wake 1 extra", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set touch_wake -1", &pcmd));
    assert(!opd2404_powerd_parse_cmd("set unknown 1", &pcmd));
    return 0;
}
'''


class PowerLpmAndSleepGuardTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_power_policy_c_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_power_policy.c"
            exe = Path(tmp) / "test_power_policy"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_powerd_companion_ipc_round_trip(self):
        # 两端分别编译，避免共享宏和 include guard 把其中一端的实现遮掉。
        source = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        start = source.index("static void format_control_ok(")
        formatter = source[start:source.index("\n}", start) + 2]
        topics = r'''
const char *const names[] = {
    OPD2404_AUTO_SLEEP_NOTIFY_NAME, OPD2404_PERF_NOTIFY_NAME, OPD2404_TOUCH_MODE_NOTIFY_NAME,
    OPD2404_POGO_PALM_NOTIFY_NAME, OPD2404_TOUCH_WAKE_NOTIFY_NAME, OPD2404_POWERD_SOCKET_PATH
};
'''
        companion = r'''
#include <assert.h>
#include "userland/pad-companion/CompanionPolicy.h"
''' + topics + r'''
uint64_t (*const pack[])(int) = {
    opd2404_auto_sleep_pack_notify_state, opd2404_perf_pack_notify_state,
    opd2404_touch_mode_pack_notify_state, opd2404_pogo_palm_pack_notify, opd2404_touch_wake_pack_notify
};
void check_reply(const char *reply) {
    PadPowerdStatus status;
    assert(opd2404_powerd_parse_status_reply(reply, &status));
    assert(status.has_auto_sleep && status.auto_sleep_sec == 30);
    assert(status.has_perf && status.perf_profile == 2);
    assert(status.has_touch_mode && status.touch_mode == 1);
    assert(status.has_pogo_palm && status.pogo_palm_ms == 500);
    assert(status.has_touch_wake && status.touch_wake == 0);
    assert(!opd2404_powerd_parse_status_reply("ERR perf=1", &status));
}
'''
        daemon = r'''
#include <assert.h>
#include <stdio.h>
#include "userland/powerd/PowerPolicy.h"
extern const char *const names[];
extern uint64_t (*const pack[])(int);
extern void check_reply(const char *);
static uint32_t gAutoSleepDelaySec = 30;
static int gPerfProfile = 2, gTouchMode = 1, gPogoPalmMs = 500, gTouchWakeEnabled = 0;
''' + formatter + r'''
int main(void) {
''' + topics.replace("names[]", "local_names[]") + r'''
    const char *expected[] = {
        "org.opd2404.powerd.autoSleep", "org.opd2404.powerd.perfProfile", "org.opd2404.powerd.touchMode",
        "org.opd2404.powerd.pogoPalmMs", "org.opd2404.powerd.touchWake", "/private/var/run/opd2404-powerd.sock"
    };
    for (size_t i = 0; i < sizeof(expected) / sizeof(*expected); ++i) {
        assert(strcmp(names[i], expected[i]) == 0 && strcmp(local_names[i], expected[i]) == 0);
    }
    bool (*const unpack[])(uint64_t, int *) = {
        opd2404_auto_sleep_unpack_notify, opd2404_perf_unpack_notify, opd2404_touch_mode_unpack_notify,
        opd2404_pogo_palm_unpack_notify, opd2404_touch_wake_unpack_notify
    };
    const int values[][4] = {{0,10,30,60}, {0,1,2,-1}, {0,1,-1}, {0,300,500,-1}, {0,1,-1}};
    for (size_t i = 0; i < sizeof(values) / sizeof(*values); ++i) {
        for (size_t j = 0; j < 4 && values[i][j] >= 0; ++j) {
            int out = -1, v = values[i][j];
            assert(unpack[i](pack[i](v), &out) && out == v);
            assert(!unpack[i]((uint64_t)v, &out));
        }
    }
    char reply[256];
    format_control_ok(reply, sizeof(reply));
    check_reply(reply);
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            client, server, exe = (Path(tmp) / name for name in ("companion.c", "powerd.c", "ipc"))
            client.write_text(companion, encoding="utf-8")
            server.write_text(daemon, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}",
                 str(client), str(server), "-o", str(exe)], check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_powerd_build_stage_and_compose_integration(self):
        self.assertIn("build_pad_powerd", build_installer_img.RUNTIME["scripts"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "userland/pad-powerd"
            with patch.object(switch, "IDENT", powerd.IDENT):
                data, cdhash = signed_fixture()

            def tool(cmd, *, env, check):
                if Path(cmd[0]).name == "ldid-metal":
                    Path(cmd[-1]).write_bytes(data)

            with patch.object(sys, "argv", ["build", "--output", str(out)]), \
                    patch.object(subprocess, "run", tool), patch("builtins.print"):
                powerd.main()

            files, hashes = {}, []
            report = stage.stage_powerd_into_addon(files, hashes, out, required=True)
            self.assertEqual(report["cdhash"], cdhash)
            self.assertEqual(files[powerd.BINARY][0], 0o755)
            job = plistlib.loads(files[powerd.PLIST][1])
            self.assertEqual(job["Label"], "org.opd2404.powerd")
            self.assertEqual(job["UserName"], "root")
            self.assertEqual(job["ProgramArguments"], ["/private/var/ngpu/bin/pad-powerd"])
            self.assertTrue(job["RunAtLoad"])

            # 端到端验证 assemble._compose_components 自动把可选 pad-powerd 编入 addon.bin 与 trustcache
            (root / "userland/cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, base), root)
            addon = (root / "addon.bin").read_bytes()
            self.assertIn(b"bin/pad-powerd", addon)
            self.assertIn(b"Library/LaunchDaemons/org.opd2404.powerd.plist", addon)
            cache = (root / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            self.assertIn(cdhash, [cache[i:i + 20].hex() for i in range(offset + 24, len(cache), 24)])

        batt_cpp = (ROOT / "package/PadBattery.cpp").read_text(encoding="utf-8")
        self.assertIn("setAtWarnLevel(false);", batt_cpp)
        self.assertIn("setAtCriticalLevel(false);", batt_cpp)
        powerd_m = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertNotIn("hw.opd2404_panel_hz", powerd_m)
        self.assertIn("opd2404_lpm_commit", powerd_m)
        self.assertIn("opd2404_auto_sleep_step", powerd_m)
        self.assertIn("probe_bootd_ota_running", powerd_m)
        self.assertIn("is_install_lock_held", powerd_m)
        self.assertIn("hw.opd2404_perf_profile", powerd_m)
        self.assertIn("hw.opd2404_touch_mode", powerd_m)
        self.assertIn("hw.opd2404_pogo_palm_ms", powerd_m)
        self.assertIn("hw.opd2404_touch_wake", powerd_m)
        self.assertIn("OPD2404_AUTO_SLEEP_NOTIFY_NAME", powerd_m)
        self.assertIn("OPD2404_POGO_PALM_NOTIFY_NAME", powerd_m)
        self.assertIn("OPD2404_TOUCH_WAKE_NOTIFY_NAME", powerd_m)
        self.assertIn("OPD2404_POWERD_SOCKET_PATH", powerd_m)
        self.assertIn("LOCAL_PEERCRED", powerd_m)
        self.assertIn("console_owner", powerd_m)
        self.assertIn("opd2404_powerd_parse_cmd", powerd_m)
        # 检查调用处可见声明，允许同步接口演进为返回执行结果。
        apply_cmd = powerd_m.index("apply_control_cmd_on_main(")
        for function in ("apply_lpm_state(", "poll_auto_sleep_guard("):
            self.assertIn(function, powerd_m[:apply_cmd])
        self.assertIn("cflags & ~O_NONBLOCK", powerd_m)
        self.assertIn("dispatch_source_set_cancel_handler", powerd_m)
        self.assertIn("signal(SIGPIPE, SIG_IGN);", powerd_m)
        self.assertIn("SO_RCVTIMEO", powerd_m)
        self.assertIn("gControlInFlight", powerd_m)
        once_block = powerd_m[powerd_m.index("if (once) {"):powerd_m.index("start_control_socket();")]
        self.assertNotIn("apply_lpm_state(false)", once_block)
        self.assertIn("if (gPerf.active_cap || gPerf.lpm_flag_overridden || gPerf.cpu_cap_overridden ||", powerd_m)
        self.assertIn("gControlQueue", powerd_m)
        self.assertIn("opd2404_perf_commit_partial", powerd_m)
        self.assertNotIn('write_sysctl_int("hw.opd2404_cpu_lpm_max_mhz", 0)', powerd_m)
        companion_m = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        self.assertIn("PadPowerdRequest(", companion_m)
        self.assertIn("OPD2404_POWERD_SOCKET_PATH", companion_m)
        for rel in ("userland/powerd/PowerPolicy.h", "userland/powerd/pad-powerd.m"):
            self.assertNotIn(b"\r\n", (ROOT / rel).read_bytes(), f"{rel} 不得包含 CRLF")


if __name__ == "__main__":
    unittest.main()
