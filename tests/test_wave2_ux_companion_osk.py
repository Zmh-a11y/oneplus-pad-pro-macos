# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 2 UX 体验升级专属单测：PadCompanion 更新回退/手电筒/CPU 频率/充电协议、OSK 手写笔过滤与按需升降、双语 README。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

COMPANION_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include <string.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    /* 1. GitHub /releases/latest 404 回退与 Pre-release 选型比对 */
    assert(opd2404_should_fallback_to_releases_list(404) == true);
    assert(opd2404_should_fallback_to_releases_list(200) == false);
    assert(opd2404_should_fallback_to_releases_list(500) == false);

    assert(opd2404_compare_release_tag("0.6.25", "v0.6.26-beta.1") == -1);
    assert(opd2404_compare_release_tag("v0.6.26-beta.1", "v0.6.26") == -1);
    assert(opd2404_compare_release_tag("v0.6.26", "v0.6.26-rc.1") == 1);
    assert(opd2404_compare_release_tag("v0.6.26-beta.1", "v0.6.26-beta.2") == -1);
    assert(opd2404_compare_release_tag("v0.6.26-beta.2", "v0.6.26-beta.2") == 0);
    assert(opd2404_compare_release_tag("v0.6.63-beta.2", "v0.6.63-beta.10") == -1);
    assert(opd2404_compare_release_tag("0.6.63-beta.1", "v0.6.63") == -1);
    assert(opd2404_compare_release_tag("0.6.25", "v0.6.26-") == -2);
    assert(opd2404_compare_release_tag("0.6.25", "v0.6.26-a..b") == -2);
    assert(opd2404_compare_release_tag("0.6.25", "v0.6.26-bad space") == -2);

    /* 保持既有 opd2404_compare_semver 严格行为不回归 */
    assert(opd2404_compare_semver("0.6.25", "v0.6.25-rc1") == -2);

    const PadReleaseCandidate list1[] = {
        { "v0.6.28", "https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/v0.6.28", true, false },
        { "nightly-bad", "https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/nightly-bad", false, true },
        { "v0.6.26-rc.1", "https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/v0.6.26-rc.1", false, true },
        { "v0.6.27-beta.1", "https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/v0.6.27-beta.1", false, true },
        { "v0.6.25", "https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/v0.6.25", false, false },
    };
    assert(opd2404_select_latest_release(list1, 5) == 3);
    assert(opd2404_select_latest_release_for_channel(list1, 5, false) == 4);
    assert(opd2404_select_latest_release_for_channel(list1, 5, true) == 3);

    const PadReleaseCandidate list2[] = {
        { "v0.6.27-rc.1", NULL, false, true },
        { "v0.6.27", NULL, false, false },
    };
    assert(opd2404_select_latest_release(list2, 2) == 1);

    const PadReleaseCandidate allDraft[] = {
        { "v0.6.28", NULL, true, false },
        { "invalid", NULL, false, false },
    };
    assert(opd2404_select_latest_release(allDraft, 2) == -1);
    assert(opd2404_select_latest_release(NULL, 0) == -1);

    /* 2. 手电筒多档亮度钳制、档位归类与一键开关目标值 */
    assert(opd2404_torch_clamp_percent(-10) == 0);
    assert(opd2404_torch_clamp_percent(0) == 0);
    assert(opd2404_torch_clamp_percent(63) == 63);
    assert(opd2404_torch_clamp_percent(180) == 100);

    assert(opd2404_torch_bucket_percent(0) == 0);
    assert(opd2404_torch_bucket_percent(20) == 25);
    assert(opd2404_torch_bucket_percent(50) == 50);
    assert(opd2404_torch_bucket_percent(75) == 75);
    assert(opd2404_torch_bucket_percent(95) == 100);

    assert(opd2404_torch_next_toggle_percent(0, 50) == 50);
    assert(opd2404_torch_next_toggle_percent(0, 0) == 50);
    assert(opd2404_torch_next_toggle_percent(25, 50) == 0);
    assert(opd2404_torch_next_toggle_percent(100, 50) == 0);

    /* 3. CPU 频率与调度状态解析 */
    const char *cpuReport =
        "OPD2404 cpufreq: mode=4 stage=3 frame_win=120 game=1 ui=0 hz=144 rot=pref:0x0,mig:0x0(chg=0)\n"
        "  d0(cpus=2): en=1 state=1804MHz vote=10@1804MHz pre=1804MHz lut=12/12(556..2265MHz) perf=10 dcvs=0x1 busy=420pm avg=1700MHz/42% chg=3 thr=0/0(min=0)\n"
        "  d1(cpus=2): en=1 state=2400MHz vote=12@2400MHz pre=2400MHz lut=14/14(691..2956MHz) perf=12 dcvs=0x1 busy=510pm avg=2300MHz/51% chg=5 thr=0/0(min=0)\n"
        "  d2(cpus=3): en=1 state=2803MHz vote=15@2803MHz pre=2803MHz lut=15/15(691..3148MHz) perf=15 dcvs=0x1 busy=610pm avg=2700MHz/61% chg=7 thr=0/0(min=0)\n"
        "  d3(cpus=1): en=1 state=3302MHz vote=18@3302MHz pre=3302MHz lut=16/16(768..3302MHz) perf=18 dcvs=0x1 busy=780pm avg=3100MHz/78% chg=9 thr=0/0(min=0)\n"
        "  L3: en=1 vote=8@1536MHz lut=10/10(300..1536MHz)\n";
    PadCpuFreqSummary cf;
    assert(opd2404_parse_cpufreq_summary(cpuReport, &cf));
    assert(cf.valid && cf.mode == 4 && cf.active_gaming == 1 && cf.ui_boost == 0);
    assert(cf.domain_mhz[0] == 1804 && cf.domain_mhz[1] == 2400 &&
           cf.domain_mhz[2] == 2803 && cf.domain_mhz[3] == 3302);
    assert(cf.min_mhz == 1804 && cf.max_mhz == 3302 && cf.l3_mhz == 1536);

    PadCpuFreqSummary cfEmpty;
    assert(!opd2404_parse_cpufreq_summary("pending\n", &cfEmpty));
    assert(!opd2404_parse_cpufreq_summary(NULL, &cfEmpty));

    /* 4. 充电协议细粒度分类与旁路/温控暂停识别 */
    assert(opd2404_charger_protocol_from_mode(6) == PAD_CHG_PROTO_PD_9V);
    assert(opd2404_charger_protocol_from_mode(8) == PAD_CHG_PROTO_QC_9V);
    assert(opd2404_charger_protocol_from_mode(3) == PAD_CHG_PROTO_USB_DCP);
    assert(opd2404_charger_protocol_from_mode(99) == PAD_CHG_PROTO_NONE);
    assert(strstr(opd2404_charger_protocol_label(PAD_CHG_PROTO_PD_9V, true), "PD 9V") != NULL);
    assert(strstr(opd2404_charger_protocol_label(PAD_CHG_PROTO_QC_9V, false), "QC 9V") != NULL);

    PadBatteryMetrics bmFull = {100, true, false, true, 8800, 0, 300};
    PadChargerDetail cdNormal = {true, PAD_CHG_PROTO_PD_9V, true, false, 9000, 2500, 22};
    assert(opd2404_charger_is_bypass_or_hold(&bmFull, &cdNormal) == true);

    PadBatteryMetrics bmCharging = {65, true, true, false, 8800, 2400, 320};
    assert(opd2404_charger_is_bypass_or_hold(&bmCharging, &cdNormal) == false);

    PadChargerDetail cdThermHold = {true, PAD_CHG_PROTO_PD_9V, true, true, 9000, 0, 0};
    assert(opd2404_charger_is_bypass_or_hold(&bmCharging, &cdThermHold) == true);

    /* 5. 日历残留进程清理判定与同源触控键盘布局规范化 */
    assert(opd2404_window_is_regular_visible(0, 800.0, 600.0) == true);
    assert(opd2404_window_is_regular_visible(0, 1.0, 1.0) == false);
    assert(opd2404_window_is_regular_visible(25, 800.0, 600.0) == false);
    assert(opd2404_should_terminate_windowless_calendar(true, false) == true);
    assert(opd2404_should_terminate_windowless_calendar(true, true) == false);
    assert(opd2404_should_terminate_windowless_calendar(false, false) == false);
    assert(strcmp(opd2404_companion_normalize_osk_layout("floating"), "floating") == 0);
    assert(strcmp(opd2404_companion_normalize_osk_layout("docked"), "docked") == 0);
    assert(strcmp(opd2404_companion_normalize_osk_layout("portrait"), "docked") == 0);
    assert(strcmp(opd2404_companion_normalize_osk_layout(NULL), "docked") == 0);
    return 0;
}
'''

OSK_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include <string.h>
#include "userland/osk/OskPolicy.h"

int main(void) {
    /* 1. 精准过滤手写笔 HID 设备（含上报 GenericDesktop/Keyboard 的蓝牙侧键接口） */
    assert(opd2404_osk_is_stylus_device("PadTouchDigitizer", NULL, 0x0Du, 0x02u) == true);
    assert(opd2404_osk_is_stylus_device("IOHIDDevice", "OnePlus Stylo 2", 0x01u, 0x06u) == true);
    assert(opd2404_osk_is_stylus_device("IOHIDDevice", "OPPO Pencil Pro", 0x01u, 0x06u) == true);
    assert(opd2404_osk_is_stylus_device("IOHIDDevice", "Active Pen", 0x01u, 0x06u) == true);
    assert(opd2404_osk_is_stylus_device("WacomStylusHID", "BT Side Button", 0x01u, 0x06u) == true);

    assert(!opd2404_osk_is_external_keyboard_ex(
        "IOHIDDevice", "OnePlus Stylo 2", false, 0x22d9u, 0x9999u, "Bluetooth", 0x01u, 0x06u));
    assert(!opd2404_osk_is_external_keyboard_ex(
        "IOHIDDevice", "OPPO Pencil", false, 0x1234u, 0x5678u, "Bluetooth", 0x01u, 0x06u));
    assert(!opd2404_osk_is_external_keyboard_ex(
        "AppleUserHIDEventDriver", "Smart Pen", false, 0x1234u, 0x5678u, "Bluetooth", 0x01u, 0x06u));

    /* 不误杀名称含 "open"/"independent" 等子串的正常外接物理键盘 */
    assert(opd2404_osk_is_stylus_device("IOHIDDevice", "OpenKey Mechanical Keyboard", 0x01u, 0x06u) == false);
    assert(opd2404_osk_is_external_keyboard_ex(
        "IOHIDDevice", "OpenKey Mechanical Keyboard", false, 0x1234u, 0x5678u, "USB", 0x01u, 0x06u) == true);
    assert(opd2404_osk_is_external_keyboard_ex(
        "IOHIDDevice", "Keychron K3", false, 0x3434u, 0x0103u, "Bluetooth", 0x01u, 0x06u) == true);

    /* 2. 模式解析与文本输入框辅助功能角色识别 */
    assert(opd2404_osk_parse_mode("focus") == PAD_OSK_MODE_FOCUS);
    assert(opd2404_osk_parse_mode("on-demand") == PAD_OSK_MODE_FOCUS);
    assert(opd2404_osk_parse_mode("always") == PAD_OSK_MODE_ALWAYS);
    assert(opd2404_osk_parse_mode(NULL) == PAD_OSK_MODE_ALWAYS);

    assert(opd2404_osk_is_text_input_role("AXTextField", NULL, false) == true);
    assert(opd2404_osk_is_text_input_role("AXTextArea", NULL, false) == true);
    assert(opd2404_osk_is_text_input_role("AXComboBox", NULL, false) == true);
    assert(opd2404_osk_is_text_input_role("AXGroup", "AXSearchField", false) == true);
    assert(opd2404_osk_is_text_input_role("AXWebArea", NULL, true) == true);
    assert(opd2404_osk_is_text_input_role("AXButton", NULL, false) == false);
    assert(opd2404_osk_is_text_input_role("AXWindow", NULL, false) == false);
    assert(opd2404_osk_is_text_input_role(NULL, NULL, false) == false);

    /* 3. 按需自动升降模式状态机（获焦唤出、失焦收起、外接键盘优先隐藏） */
    PadOskPolicy p;
    opd2404_osk_init(&p);

    /* 桌面无焦点且无键盘 -> 保持收起 */
    PadOskDecision d = opd2404_osk_evaluate_ex(&p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, true, false, false);
    assert(d.action == PAD_OSK_NONE && strcmp(d.reason, "focus-idle") == 0);

    /* 点击输入框获焦 -> 唤出软键盘 */
    d = opd2404_osk_evaluate_ex(&p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, true, true, false);
    assert(d.action == PAD_OSK_SHOW && strcmp(d.reason, "focus-text-input") == 0);

    /* 保持在输入框内且已显示 -> 不重复操作 */
    d = opd2404_osk_evaluate_ex(&p, 0, 0, true, false, PAD_OSK_MODE_FOCUS, true, true, false);
    assert(d.action == PAD_OSK_NONE && strcmp(d.reason, "focus-already-shown") == 0);

    /* 失焦 -> 自动收起 */
    d = opd2404_osk_evaluate_ex(&p, 0, 0, true, false, PAD_OSK_MODE_FOCUS, true, false, false);
    assert(d.action == PAD_OSK_HIDE && strcmp(d.reason, "focus-lost") == 0);

    /* 获焦期间接入实体键盘 -> 立即隐藏 */
    d = opd2404_osk_evaluate_ex(&p, 1, 0, true, false, PAD_OSK_MODE_FOCUS, true, true, false);
    assert(d.action == PAD_OSK_HIDE && strcmp(d.reason, "keyboard-present") == 0);

    /* Switch Control 启用时让权 */
    d = opd2404_osk_evaluate_ex(&p, 0, 0, false, true, PAD_OSK_MODE_FOCUS, true, true, false);
    assert(d.action == PAD_OSK_NONE && strcmp(d.reason, "switch-control-active") == 0);

    /* 4. 登录页或未授辅助功能权限时自动安全降级为常驻模式 */
    opd2404_osk_init(&p);
    d = opd2404_osk_evaluate_ex(&p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, true, false, true);
    assert(d.action == PAD_OSK_SHOW && strcmp(d.reason, "startup-no-keyboard") == 0);

    opd2404_osk_init(&p);
    d = opd2404_osk_evaluate_ex(&p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, false, false, false);
    assert(d.action == PAD_OSK_SHOW && strcmp(d.reason, "startup-no-keyboard") == 0);

    /* 5. 双层键盘系统键盘开关记忆与布局/风格规范化 */
    assert(strcmp(opd2404_osk_normalize_layout("floating"), "floating") == 0);
    assert(strcmp(opd2404_osk_normalize_layout("docked"), "docked") == 0);
    assert(strcmp(opd2404_osk_normalize_layout(NULL), "docked") == 0);
    assert(strcmp(opd2404_osk_normalize_style("pro"), "pro") == 0);
    assert(strcmp(opd2404_osk_normalize_style("comfort"), "comfort") == 0);
    assert(strcmp(opd2404_osk_normalize_style(NULL), "comfort") == 0);

    PadOskDualFacts sysFacts = {false, false, false, true, PAD_TOUCH_ABSENT};
    PadOskDualTarget sysOn = opd2404_osk_dual_target_ex(sysFacts, true);
    assert(sysOn.touch == PAD_OSK_DUAL_OFF && sysOn.system == PAD_OSK_DUAL_ON);
    PadOskDualTarget sysOff = opd2404_osk_dual_target_ex(sysFacts, false);
    assert(sysOff.touch == PAD_OSK_DUAL_OFF && sysOff.system == PAD_OSK_DUAL_OFF);
    /* 锁屏/登录页始终强制开启系统软键盘以便输入密码，不受桌面关闭记忆影响 */
    PadOskDualFacts lockFacts = {false, false, true, true, PAD_TOUCH_ABSENT};
    PadOskDualTarget lockTarget = opd2404_osk_dual_target_ex(lockFacts, false);
    assert(lockTarget.touch == PAD_OSK_DUAL_LEAVE && lockTarget.system == PAD_OSK_DUAL_ON);
    /* 原接口保持默认开启系统键盘向后兼容 */
    PadOskDualTarget compatTarget = opd2404_osk_dual_target(sysFacts);
    assert(compatTarget.touch == PAD_OSK_DUAL_OFF && compatTarget.system == PAD_OSK_DUAL_ON);
    return 0;
}
'''


class Wave2UxCompanionOskTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_companion_policy_wave2_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "companion_wave2.c"
            exe = Path(tmp) / "companion_wave2"
            src.write_text(COMPANION_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_companion_policy_wave2_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "companion_wave2.cpp"
            exe = Path(tmp) / "companion_wave2_cpp"
            src.write_text(COMPANION_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_osk_policy_wave2_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "osk_wave2.c"
            exe = Path(tmp) / "osk_wave2"
            src.write_text(OSK_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_osk_policy_wave2_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "osk_wave2.cpp"
            exe = Path(tmp) / "osk_wave2_cpp"
            src.write_text(OSK_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_pad_companion_wave2_source_contracts(self):
        src = "\n".join(
            (ROOT / "userland/pad-companion" / name).read_text(encoding="utf-8")
            for name in ("PadCompanion.m", "CaihongStatusPopover.h", "CaihongMetrics.h")
        )
        for token in (
            "PadGithubCheckLatest",
            "ota-start",
            "ota-status",
            "releases?per_page=10",
            "opd2404_select_latest_release",
            "opd2404_compare_release_tag",
            "OPD2404_TORCH_BIN_PATH",
            "popoverSetTorchPercent:",
            "onSegTorchChanged:",
            "opd2404_torch_bucket_percent",
            "hw.opd2404_cpufreq_status",
            "opd2404_parse_cpufreq_summary",
            "CaihongCharger",
            "AdapterDetails",
            "opd2404_charger_protocol_label",
            "actionToggleOskFocusMode:",
            "OPD2404_OSK_NOTIFY_NAME",
            "OPD2404_OSK_PREFS_LAYOUT_KEY",
            "OPD2404_OSK_PREFS_SYS_DESIRED_KEY",
            "OPD2404_COMPANION_PREF_REOPEN_WINDOWS",
            "PadTerminateWindowlessCalendarIfNeeded",
            "半屏触控键盘",
            "errno == EINTR",
            "totalWritten < payload.length",
            "totalRead < sizeof(buf) - 1",
        ):
            self.assertIn(token, src)

    def test_pad_rotated_cover_attach_property_alignment(self):
        rot = (ROOT / "userland/rotate/pad-rotated.m").read_text(encoding="utf-8")
        osk = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        self.assertIn('#define COVER_ATTACH_KEY "opd2404-keyboard-attached"', osk)
        self.assertIn('#define PAD_COVER_ATTACH_KEY      "opd2404-keyboard-attached"', rot)
        self.assertIn("PAD_COVER_ATTACH_FALLBACK", rot)

    def test_pad_osk_wave2_source_contracts(self):
        src = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        hdr = (ROOT / "userland/osk/OskPolicy.h").read_text(encoding="utf-8")
        touch_main = (ROOT / "userland/osk/app/TouchKeyboardMain.mm").read_text(encoding="utf-8")
        for token in (
            "kIOHIDProductKey",
            "opd2404_osk_is_external_keyboard_ex",
            "opd2404_osk_dual_target_ex",
            "OPD2404_OSK_PREF_SYSTEM_DESIRED",
            "OPD2404_OSK_NOTIFY_PREFS",
            "--mode",
        ):
            self.assertIn(token, src)
        for token in ("opd2404_osk_evaluate_ex", "opd2404_osk_is_text_input_role",
                      "opd2404_osk_dual_target_ex", "OPD2404_OSK_PREF_TOUCH_VISIBLE"):
            self.assertIn(token, hdr)
        for token in ("loadPersistedSettings", "savePersistedSettingsPostNotify:",
                      "savePersistedRestoreVisible:", "NSWorkspaceWillPowerOffNotification",
                      "OPD2404_OSK_PREF_TOUCH_VISIBLE"):
            self.assertIn(token, touch_main)

    def test_bilingual_readme_alignment(self):
        zh = (ROOT / "README.md").read_text(encoding="utf-8")
        en = (ROOT / "README.en.md").read_text(encoding="utf-8")
        self.assertIn("[English](README.en.md)", zh)
        self.assertIn("[简体中文](README.md)", en)
        for fact in (
            "OPD2404",
            "OPD2403",
            "OnePlus Pad 2",
            "SM8650",
            "16 KiB",
            "Adreno 750",
            "Metal 3",
            "UBWC 4.0",
            "3000×2120",
            "144 Hz",
            "pad-osk",
            "PadCompanion",
            "pad-rotated",
            "pad-torch",
            "SUPERVOOC",
            "FileVault",
            "AirDrop",
            "BSD-2-Clause-Patent",
        ):
            self.assertIn(fact, zh)
            self.assertIn(fact, en)


if __name__ == "__main__":
    unittest.main()
