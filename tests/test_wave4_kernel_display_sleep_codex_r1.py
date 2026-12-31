# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 4A 内核显示、休眠策略与 Codex R1 可靠性修复自动化回归测试。"""
import plistlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Wave4KernelDisplaySleepCodexR1Tests(unittest.TestCase):
    def test_codex_r1_15_backlight_applied_level_and_bounded_retry(self):
        src = (ROOT / "package/PadBacklightService.cpp").read_text(encoding="utf-8")
        self.assertIn("appliedLevel", src)
        self.assertIn("targetLevel", src)
        self.assertIn("kMaxHwRetries", src)
        self.assertIn("if (rc == 0)", src)
        self.assertIn("appliedLevel = next;", src)
        self.assertIn("if (self->retryCount < kMaxHwRetries)", src)
        self.assertIn("from = appliedLevel;", src)

    def test_codex_r1_16_audio_hal_seqlock_init_and_fallback(self):
        src = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("PadAudioClkSnapshot", src)
        self.assertIn("gLastValidClk[PadAudioClkCount]", src)
        clock = (ROOT / "package/PadAudioClock.h").read_text(encoding="utf-8")
        self.assertIn("if (seq & 1u) continue;", clock)
        self.assertIn("if (seq != __atomic_load_n(&ce->seq, __ATOMIC_RELAXED)) continue;", clock)
        self.assertIn("padAudioDmaStamp(entry, anchor)", src)
        self.assertIn("padAudioAdvance(last, dma, offset, mach_absolute_time(), period)", src)

    def test_codex_r1_13_boot_healthy_same_pid_and_clear_retry(self):
        plist_path = ROOT / "userland/boot-switch/org.opd2404.boot-healthy.plist"
        data = plistlib.loads(plist_path.read_bytes())
        args = data["ProgramArguments"]
        self.assertEqual(args[:2], ["/bin/sh", "-c"])
        script = args[2]
        self.assertIn("pid1=$(/usr/bin/pgrep -x WindowServer | /usr/bin/head -n 1)", script)
        self.assertIn("pid2=$(/usr/bin/pgrep -x WindowServer | /usr/bin/head -n 1)", script)
        self.assertIn('[ "$pid1" = "$pid2" ]', script)
        self.assertIn("[ -x /private/var/ngpu/bin/boot-switch ]", script)
        self.assertIn("/private/var/ngpu/bin/boot-switch clear-attempts", script)
        self.assertIn('while [ "$r" -lt 3 ]', script)
        self.assertNotIn("/usr/local/bin", script)

    @unittest.skipUnless(shutil.which("cc") or shutil.which("clang"), "C compiler required")
    def test_codex_r1_20_and_38_power_policy_sleep_retry_and_lpm_retry(self):
        cc = shutil.which("clang") or shutil.which("cc")
        harness = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include "userland/powerd/PowerPolicy.h"

int main(void) {
    PadPowerGuard g;
    opd2404_power_guard_init(&g, 0ULL);

    PadPowerSample s = {0};
    s.battery_present = true;
    s.percent = 2;
    s.external_power = false;
    s.is_charging = false;

    /* 唤醒宽限期后连续 3 次极低电量样本触发首次睡眠请求 */
    s.now_ms = 100000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);
    s.now_ms = 115000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);
    s.now_ms = 130000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_SLEEP);
    assert(g.sleep_pending_commit);

    /* 若 IOPMSleepSystem 失败，采用 15s 短退避重试而非 120s 冷却 */
    opd2404_power_on_sleep_result(&g, 130000ULL, false);
    assert(!g.sleep_pending_commit);
    assert(g.sleep_fail_streak == 1);

    s.now_ms = 140000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);
    s.now_ms = 145000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_SLEEP);

    /* 连续失败达到重试上限（3 次）后自动转入 120s 冷却防忙等 */
    opd2404_power_on_sleep_result(&g, 145000ULL, false);
    s.now_ms = 160000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_SLEEP);
    opd2404_power_on_sleep_result(&g, 160000ULL, false);
    assert(g.sleep_fail_streak == OPD2404_PWR_SLEEP_MAX_RETRIES);
    s.now_ms = 175000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);

    /* 成功后清零失败计数并进入 120s 冷却 */
    opd2404_power_on_sleep_result(&g, 175000ULL, true);
    assert(g.sleep_fail_streak == 0);
    s.now_ms = 200000ULL; assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);

    /* Codex-R1-38: LPM 延迟提交后应识别需要重试，提交成功后清除 */
    PadLpmState lpm;
    opd2404_lpm_init(&lpm);
    PadLpmPlan p1 = opd2404_lpm_plan(&lpm, true, false, 0);
    opd2404_lpm_commit(&lpm, &p1, false);
    assert(opd2404_lpm_needs_retry(&lpm, true));
    PadLpmPlan p2 = opd2404_lpm_plan(&lpm, true, true, 7);
    opd2404_lpm_commit(&lpm, &p2, true);
    assert(!opd2404_lpm_needs_retry(&lpm, true));
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "test_power_r1"
            subprocess.run(
                [cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                 "-x", "c", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], check=True)

        daemon_src = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertIn("static bool trigger_protective_sleep", daemon_src)
        self.assertIn("opd2404_power_on_sleep_result(&gGuard, monotonic_ms(), ok);", daemon_src)
        self.assertIn("opd2404_lpm_needs_retry(&gLpm, wantEco)", daemon_src)

    def test_wave4a_hidpi_5_modes_in_legacy_display(self):
        src = (ROOT / "package/PadLegacyDisplay.cpp").read_text(encoding="utf-8")
        self.assertIn("kPad3kHiDpiModes[5]", src)
        for token in (
            "{ 150u, 2000u, 1413u, 4000u, 2826u, false }",
            "{ 175u, 1714u, 1211u, 3428u, 2422u, false }",
            "{ 200u, 1500u, 1060u, 3000u, 2120u, true  }",
            "{ 225u, 1333u,  942u, 2666u, 1884u, false }",
            "{ 250u, 1200u,  848u, 2400u, 1696u, false }",
        ):
            self.assertIn(token, src)
        self.assertIn('"scale-resolutions"', src)
        self.assertIn('"DefaultHiDPIScale"', src)
        self.assertIn('"OPD2404HiDPIModes"', src)

    def test_wave4a_idle_30hz_and_pen_120hz_sysctls_and_hooks(self):
        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("int opd2404_idle_30hz = 1;", ks)
        self.assertIn("int opd2404_pen_120hz = 1;", ks)
        for name in ("opd2404_idle_30hz", "opd2404_pen_120hz", "opd2404_panel_auto_min_hz"):
            self.assertIn(f"SYSCTL_PROC(_hw, OID_AUTO, {name},", ks)
        # 确认两个新增 sysctl 均包含超级用户权限检查且与 opd2404_panel_auto_min_hz 双向同步
        idle_block = ks[ks.index("pad_idle_30hz SYSCTL_HANDLER_ARGS"):ks.index("pad_pen_120hz SYSCTL_HANDLER_ARGS")]
        self.assertIn("proc_suser(current_proc()) != 0", idle_block)
        self.assertIn("opd2404_panel_auto_min_hz", idle_block)
        pen_block = ks[ks.index("pad_pen_120hz SYSCTL_HANDLER_ARGS"):ks.index("SYSCTL_PROC(_hw, OID_AUTO, opd2404_pen_120hz")]
        self.assertIn("proc_suser(current_proc()) != 0", pen_block)
        min_hz_block = ks[ks.index("pad_panel_auto_min_hz SYSCTL_HANDLER_ARGS"):ks.index("SYSCTL_PROC(_hw, OID_AUTO, opd2404_panel_auto_min_hz")]
        self.assertIn("opd2404_idle_30hz", min_hz_block)

        panel = (ROOT / "package/PadDpuPanel.inc").read_text(encoding="utf-8")
        self.assertIn("padResolveIdleMinHz", panel)
        self.assertIn("padResolvePenCapHz", panel)
        self.assertIn("padObservePenActivity", panel)

        pen = (ROOT / "package/PadPanelPen.inc").read_text(encoding="utf-8")
        self.assertIn("padPanelPenSetRange(1u);", pen)
        self.assertIn("padPanelPenSetRange(0u);", pen)
        self.assertIn("opd2404_panel_pen_activity(next != 0u);", pen)

        vblank = (ROOT / "package/PadDpuVblank.inc").read_text(encoding="utf-8")
        self.assertIn("padVblank.penInRange", vblank)
        self.assertIn("opd2404_panel_pen_activity", vblank)

    def test_wave4a_sleep_charger_wake_usb_filter_and_clamshell(self):
        sleep_src = (ROOT / "package/PadSleep.cpp").read_text(encoding="utf-8")
        self.assertIn("kWakeCharger", sleep_src)
        self.assertIn("gChargerOnlineAtSleep", sleep_src)
        self.assertIn("gChargerWakes", sleep_src)
        self.assertIn("OPD2404 Charger Plug", sleep_src)
        self.assertIn("gSpuriousUsb", sleep_src)
        self.assertIn("opd2404_usb_active", sleep_src)
        self.assertIn("opd2404_clamshell_eligible", sleep_src)
        self.assertIn("opd2404_handle_lid_state", sleep_src)
        self.assertIn("opd2404_internal_panel_sleep_request(true)", sleep_src)

        disp_src = (ROOT / "package/PadLegacyDisplay.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_internal_panel_sleep_request", disp_src)

        sens_src = (ROOT / "package/PadSensors.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_handle_lid_state(closed)", sens_src)


if __name__ == "__main__":
    unittest.main()
