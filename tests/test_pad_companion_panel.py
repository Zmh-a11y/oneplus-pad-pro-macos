# SPDX-License-Identifier: BSD-2-Clause-Patent
"""PadCompanion 状态栏控制面板纯 C 遥测/滚动策略编译实测与 Objective-C 契约测试。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)

HARNESS = r'''
#include <assert.h>
#include <limits.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    /* 1. 电量百分比钳制 */
    assert(opd2404_clamp_percent(0, 100) == 0);
    assert(opd2404_clamp_percent(50, 100) == 50);
    assert(opd2404_clamp_percent(120, 100) == 100);
    assert(opd2404_clamp_percent(10, 0) == -1);
    assert(opd2404_clamp_percent(-5, 100) == -1);

    /* 2. 电池功率与快充识别（8.8V * 3.0A = 26.4W -> 快充） */
    PadBatteryMetrics m = {72, true, true, false, 8800, 3000, 315};
    PadBatteryDerived d = opd2404_derive_battery(&m);
    assert(d.power_deci_w == 264);
    assert(d.fast_charge == true);
    assert(d.valid_temp == true);
    assert(d.temp_deci_c == 315);

    /* 放电功耗（7.7V * -1.2A = 9.2W，非快充） */
    PadBatteryMetrics dis = {54, false, false, false, 7700, -1200, INT32_MIN};
    PadBatteryDerived dd = opd2404_derive_battery(&dis);
    assert(dd.power_deci_w == 92);
    assert(dd.fast_charge == false);
    assert(dd.valid_temp == false);

    /* 温度单位归一化：IOPMPowerSource 标准 deci-Kelvin，对齐 PadBattery.cpp (v + 27315) / 10 */
    assert(opd2404_normalize_battery_temp_deci_c(2961) == 230);
    assert(opd2404_normalize_battery_temp_deci_c(2982) == 251);
    assert(opd2404_normalize_battery_temp_deci_c(3044) == 313);
    assert(opd2404_normalize_battery_temp_deci_c(0) == INT32_MIN);
    assert(opd2404_normalize_battery_temp_deci_c(5000) == INT32_MIN);

    /* 3. CPU 占用率差分与回绕防御 */
    PadCpuTicks t0 = {100, 50, 850, 0, true};
    PadCpuTicks t1 = {130, 70, 900, 0, true};
    /* busy=50, idle=50, total=100 -> 50% */
    assert(opd2404_cpu_usage_percent(&t0, &t1) == 50);
    assert(opd2404_cpu_usage_percent(&t1, &t0) == -1);
    assert(opd2404_cpu_usage_percent(&t0, &t0) == -1);

    /* 4. 鼠标与触控板独立反转滚动分类 */
    assert(opd2404_classify_trackpad("HIDTrackpadScrollAcceleration", NULL, false, false) == true);
    assert(opd2404_classify_trackpad(NULL, "PadPogoTrackpadHid", false, false) == true);
    assert(opd2404_classify_trackpad("HIDMouseScrollAcceleration", NULL, true, true) == false);
    assert(opd2404_classify_trackpad(NULL, NULL, true, true) == true);
    assert(opd2404_classify_trackpad(NULL, NULL, false, false) == false);

    assert(opd2404_should_reverse_scroll(true, false, true) == true);
    assert(opd2404_should_reverse_scroll(false, false, true) == false);
    assert(opd2404_should_reverse_scroll(false, true, false) == true);

    /* 5. SoC/GPU 温度摘要解析（CPU 核心加权均温 + 热点保留 + cpuss 回退 + 平滑滤波） */
    const char *thermReport =
        "OPD2404 thermal: stage=2 n=15 d0=41.2/55.0 d1=42.0/58.1 d2=46.8/63.0 "
        "d3=43.1/60.2 cpuss=42.8/59.0 gpu=39.4/52.0 modem=-/- other=38.0/45.0 valid=1,1,1\n";
    PadThermalSummary ts;
    assert(opd2404_parse_thermal_summary(thermReport, &ts));
    /* (2*412 + 2*420 + 1*468 + 3*431 + 4) / 8 = 3429 / 8 = 428 */
    assert(ts.has_cpu && ts.cpu_deci_c == 428);
    assert(ts.has_cpu_hotspot && ts.cpu_hotspot_deci_c == 468);
    assert(ts.has_gpu && ts.gpu_deci_c == 394);

    PadThermalSummary tsFallback;
    assert(opd2404_parse_thermal_summary("OPD2404 thermal: stage=2 cpuss=51.5/60.0 gpu=-/-", &tsFallback));
    assert(tsFallback.has_cpu && tsFallback.cpu_deci_c == 515);
    assert(tsFallback.has_cpu_hotspot && tsFallback.cpu_hotspot_deci_c == 515);

    assert(opd2404_smooth_temp_deci_c(0, false, 500) == 500);
    assert(opd2404_smooth_temp_deci_c(500, true, 600) == 540);
    assert(opd2404_smooth_temp_deci_c(500, true, 800) == 800);

    PadThermalSummary tsEmpty;
    assert(!opd2404_parse_thermal_summary("OPD2404 thermal: stage=1 d0=-/- gpu=-/-", &tsEmpty));

    /* 6. 磁吸手写笔电量解析 */
    const char *penReport =
        "OPD2404 pencil-cps8601: stage=3 present=1 hboost_rc=0 id=0x8601 pen=1 soc=85 vin=5780mV\n";
    PadPencilSummary ps;
    assert(opd2404_parse_pencil_summary(penReport, &ps));
    assert(ps.present && ps.attached && ps.soc_percent == 85);

    const char *penDetached =
        "OPD2404 pencil-cps8601: stage=3 present=1 pen=0 soc=-1 vin=0mV\n";
    assert(opd2404_parse_pencil_summary(penDetached, &ps));
    assert(ps.present && !ps.attached && ps.soc_percent == -1);

    /* 7. 语义化版本号安全比较与官方 Release URL 白名单 */
    assert(opd2404_compare_semver("0.6.25", "v0.6.26") == -1);
    assert(opd2404_compare_semver("0.6.25", "v0.6.25") == 0);
    assert(opd2404_compare_semver("0.7.0", "v0.6.99") == 1);
    assert(opd2404_compare_semver("0.6.25", "latest") == -2);
    assert(opd2404_compare_semver("0.6", "0.6.25") == -2);
    assert(opd2404_compare_semver("0.6.25", "v0.6.26-") == -2);
    assert(opd2404_compare_semver("0.6.25", "v0.6.25-rc1") == -2);

    assert(!opd2404_parse_pencil_summary("notpresent=1 pen=1 soc=85abc", &ps));
    assert(!opd2404_parse_pencil_summary("present=2 pen=1 soc=85", &ps));
    assert(opd2404_is_safe_release_url("https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/v0.6.25"));
    assert(!opd2404_is_safe_release_url("https://evil.example.com/releases/tag/v0.6.25"));
    assert(!opd2404_is_safe_release_url("https://github.com/xin1104/oneplus-pad-pro-macos/releases.evil.com"));
    return 0;
}
'''


class PadCompanionPanelTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_companion_policy_c_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_companion_policy.c"
            exe = Path(tmp) / "test_companion_policy"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_companion_source_features_and_cleanup_contracts(self):
        src = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        # 硬件遥测、保持唤醒断言与退出释放、独立滚动反转、自动旋屏锁、软键盘与双系统协议
        for token in (
            "CompanionPolicy.h",
            "IOPMAssertionCreateWithName",
            "IOPMAssertionRelease",
            "applicationWillTerminate:",
            "CGEventTapCreate",
            "teardownScrollTap",
            "AXIsProcessTrusted",
            "OPD2404_ROTATE_PREFS_DOMAIN",
            "OPD2404_ROTATE_NOTIFY_NAME",
            "hw.opd2404_panel_hz",
            "lowPowerModeEnabled",
            "PAD_OSK_BIN_PATH",
            "/private/var/run/opd2404-boot.sock",
            "mach_port_deallocate",
            "hw.opd2404_thermal_status",
            "hw.opd2404_pencil_status",
            "hw.opd2404_torch",
            "actionExportDiagnostics:",
            "actionCheckUpdates:",
            "actionToggleBetaChannel:",
            "OPD2404_COMPANION_PREF_BETA_CHANNEL",
            "PadGithubCheckLatestForChannel",
            "ota-start --prerelease",
            "PadGithubCompareVersions",
        ):
            self.assertIn(token, src)
        # 禁止 Objective-C 结构体属性左值赋值编译错误
        self.assertNotIn("self.scrollCtx.", src)


if __name__ == "__main__":
    unittest.main()
