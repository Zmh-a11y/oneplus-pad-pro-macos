# SPDX-License-Identifier: BSD-2-Clause-Patent
"""纯平板虚拟触控板模式策略引擎（C11/C++17）与全链路契约回归测试。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include <stdint.h>
#include "package/PadTouchTrackpadPolicy.h"

int main(void) {
    PadTouchTpState st;
    PadTouchTpOutput out;
    opd2404_touch_tp_init(&st);

    /* 1. 单指 Make -> Touch -> Lift 协议帧字节与 0 指清空帧 */
    int ids1[1] = {3};
    int xs1[1] = {15000};
    int ys1[1] = {10600};
    int ws1[1] = {80};
    opd2404_touch_tp_step(&st, 0u, 1u, ids1, xs1, ys1, ws1, 1000ULL, true, &out);
    assert(out.frame_count == 1u);
    assert(out.lens[0] == 12u + 9u);
    assert(out.frames[0][0] == 0x02u && out.frames[0][7] == 0x01u && out.frames[0][8] == 0x31u);
    assert(((out.frames[0][12u + 3u] >> 5) & 0x07u) == OPD2404_TOUCH_TP_STATE_MAKE);

    /* 持续移动 -> Touch */
    xs1[0] = 18000;
    opd2404_touch_tp_step(&st, 0u, 1u, ids1, xs1, ys1, ws1, 1010ULL, true, &out);
    assert(out.frame_count == 1u);
    assert(((out.frames[0][12u + 3u] >> 5) & 0x07u) == OPD2404_TOUCH_TP_STATE_TOUCH);

    /* 抬手归零 -> Lift 帧 + 0 指清空帧 */
    opd2404_touch_tp_step(&st, 0u, 0u, NULL, NULL, NULL, NULL, 1020ULL, true, &out);
    assert(out.frame_count == 2u);
    assert(out.lens[0] == 12u + 9u);
    assert(((out.frames[0][12u + 3u] >> 5) & 0x07u) == OPD2404_TOUCH_TP_STATE_LIFT);
    assert(out.lens[1] == 12u);
    assert(st.count == 0u);

    /* 2. 手掌误触过滤（直径 >= 220 滤除） */
    int idsP[2] = {1, 2};
    int xsP[2] = {1000, 20000};
    int ysP[2] = {1000, 10000};
    int wsP[2] = {OPD2404_TOUCH_TP_PALM_DIAMETER, 80};
    opd2404_touch_tp_step(&st, 0u, 2u, idsP, xsP, ysP, wsP, 1100ULL, true, &out);
    assert(out.frame_count == 1u && out.lens[0] == 12u + 9u);
    assert(st.count == 1u && st.active[0].id == 2u);

    /* 3. 超过 5 指截断上限 */
    int ids6[6] = {1, 2, 3, 4, 5, 6};
    int xs6[6] = {1000, 4000, 8000, 12000, 16000, 20000};
    int ys6[6] = {5000, 5000, 5000, 5000, 5000, 5000};
    int ws6[6] = {80, 80, 80, 80, 80, 80};
    opd2404_touch_tp_init(&st);
    opd2404_touch_tp_step(&st, 0u, 6u, ids6, xs6, ys6, ws6, 1200ULL, true, &out);
    assert(out.frame_count == 1u && out.lens[0] == 12u + 5u * 9u);
    assert(st.count == 5u);

    /* 4. reset 清场 */
    opd2404_touch_tp_reset(&st, 1250ULL, true, &out);
    assert(out.frame_count == 2u && out.lens[0] == 12u + 5u * 9u && out.lens[1] == 12u);
    assert(st.count == 0u);

    /* 5. 四向逆旋 + 1:1 等比居中投影验证（消除 180° 方向颠倒与 2.4x 比例畸变） */
    int idR[1] = {4};
    int xR[1] = {29999}, yR[1] = {0}, wR[1] = {80};
    opd2404_touch_tp_step(&st, 90u, 1u, idR, xR, yR, wR, 1300ULL, true, &out);
    assert(st.count == 1u);
    uint16_t p90_tl_x = st.active[0].x, p90_tl_y = st.active[0].y;
    assert(p90_tl_y == 0u);
    assert(p90_tl_x > 700u && p90_tl_x < 900u);

    xR[0] = 29999; yR[0] = 21199;
    opd2404_touch_tp_step(&st, 90u, 1u, idR, xR, yR, wR, 1310ULL, true, &out);
    uint16_t p90_tr_x = st.active[0].x, p90_tr_y = st.active[0].y;
    assert(p90_tr_y == 0u && p90_tr_x > p90_tl_x);

    xR[0] = 0; yR[0] = 0;
    opd2404_touch_tp_step(&st, 90u, 1u, idR, xR, yR, wR, 1320ULL, true, &out);
    uint16_t p90_bl_x = st.active[0].x, p90_bl_y = st.active[0].y;
    assert(p90_bl_x == p90_tl_x && p90_bl_y == OPD2404_TOUCH_TP_RAW_MAX_Y);

    /* 校验横纵单位物理位移严格等比（误差 <= 2%） */
    double sx90 = (double)(p90_tr_x - p90_tl_x) / 21199.0;
    double sy90 = (double)(p90_bl_y - p90_tl_y) / 29999.0;
    double ratio90 = sx90 / sy90;
    assert(ratio90 >= 0.98 && ratio90 <= 1.02);

    /* 校验 0° 横屏中心对齐与等比 */
    uint32_t cx0 = 0, cy0 = 0, rx0 = 0, ry0 = 0, bx0 = 0, by0 = 0;
    opd2404_touch_tp_map_isotropic(0u, 0, 0, &cx0, &cy0);
    opd2404_touch_tp_map_isotropic(0u, 29999, 0, &rx0, &ry0);
    opd2404_touch_tp_map_isotropic(0u, 0, 21199, &bx0, &by0);
    assert(cy0 == 0u && ry0 == 0u && bx0 == cx0 && by0 == OPD2404_TOUCH_TP_RAW_MAX_Y);
    double sx0 = (double)(rx0 - cx0) / 29999.0;
    double sy0 = (double)(by0 - cy0) / 21199.0;
    double ratio0 = sx0 / sy0;
    assert(ratio0 >= 0.98 && ratio0 <= 1.02);

    /* 校验 180° 与 270° 方向与 0°/90° 严格对偶 */
    uint32_t p180_x = 0, p180_y = 0, p270_x = 0, p270_y = 0;
    opd2404_touch_tp_map_isotropic(180u, 29999, 21199, &p180_x, &p180_y);
    assert(p180_x == cx0 && p180_y == cy0);
    opd2404_touch_tp_map_isotropic(270u, 0, 21199, &p270_x, &p270_y);
    assert(p270_x == p90_tl_x && p270_y == p90_tl_y);

    /* 6. MT 未 leash 前相对鼠标位移回退与 [-127, 127] 限幅 */
    opd2404_touch_tp_init(&st);
    int xM[1] = {1000}, yM[1] = {1000};
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xM, yM, wR, 1400ULL, false, &out);
    assert(out.frame_count == 0u);
    xM[0] = 29999; yM[0] = 1000;
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xM, yM, wR, 1410ULL, false, &out);
    assert(out.frame_count == 1u && out.lens[0] == 8u);
    assert((int8_t)out.frames[0][2] == 127);
    assert((int8_t)out.frames[0][3] == 0);
    opd2404_touch_tp_reset(&st, 1420ULL, false, &out);
    assert(out.frame_count == 1u && out.lens[0] == 8u);
    assert(st.count == 0u && !st.have_prev1 && !st.fallback_tap_candidate);

    /* 7. 回退模式短按轻点（<=220ms 且小位移）抬起产生左键按下/释放 2 帧 */
    opd2404_touch_tp_init(&st);
    int xT[1] = {10000}, yT[1] = {10000};
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 2000ULL, false, &out);
    assert(out.frame_count == 0u && st.fallback_tap_candidate);
    xT[0] = 10050; yT[0] = 10020;
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 2080ULL, false, &out);
    opd2404_touch_tp_step(&st, 0u, 0u, NULL, NULL, NULL, NULL, 2120ULL, false, &out);
    assert(out.frame_count == 2u);
    assert(out.lens[0] == 8u && out.frames[0][0] == 0x02u && out.frames[0][1] == 0x01u);
    assert(out.lens[1] == 8u && out.frames[1][0] == 0x02u && out.frames[1][1] == 0x00u);
    assert(!st.fallback_tap_candidate && !st.fallback_tap_moved);

    /* 8. 回退模式拖动（位移 >48）抬起不触发点击 */
    opd2404_touch_tp_init(&st);
    xT[0] = 10000; yT[0] = 10000;
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 2200ULL, false, &out);
    xT[0] = 12000; yT[0] = 10000;
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 2240ULL, false, &out);
    assert(!st.fallback_tap_candidate && st.fallback_tap_moved);
    opd2404_touch_tp_step(&st, 0u, 0u, NULL, NULL, NULL, NULL, 2280ULL, false, &out);
    assert(out.frame_count == 0u);

    /* 9. 回退模式长按（>220ms）抬起不触发点击 */
    opd2404_touch_tp_init(&st);
    xT[0] = 10000; yT[0] = 10000;
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 2400ULL, false, &out);
    opd2404_touch_tp_step(&st, 0u, 0u, NULL, NULL, NULL, NULL, 2650ULL, false, &out);
    assert(out.frame_count == 0u);

    /* 9b. 回退模式仅手掌接触滤除后清空待点击候选，防止误触发左键点击 */
    opd2404_touch_tp_init(&st);
    xT[0] = 10000; yT[0] = 10000;
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 2700ULL, false, &out);
    assert(st.fallback_tap_candidate);
    int wPalm[1] = {OPD2404_TOUCH_TP_PALM_DIAMETER};
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wPalm, 2750ULL, false, &out);
    assert(out.frame_count == 0u && !st.fallback_tap_candidate);

    /* 10. MT 模式下短按不置鼠标左键位，避免双击冲突 */
    opd2404_touch_tp_init(&st);
    opd2404_touch_tp_step(&st, 0u, 1u, idR, xT, yT, wR, 3000ULL, true, &out);
    assert(out.frame_count == 1u && out.frames[0][1] == 0x00u);
    opd2404_touch_tp_step(&st, 0u, 0u, NULL, NULL, NULL, NULL, 3080ULL, true, &out);
    assert(out.frame_count == 2u && out.frames[0][1] == 0x00u && out.frames[1][1] == 0x00u);
    assert(!st.fallback_tap_candidate);

    /* 11. 合盖与息屏触控唤醒策略全 8 组合真值表 */
    for (int lid = 0; lid <= 1; ++lid) {
        for (int en = 0; en <= 1; ++en) {
            for (int slp = 0; slp <= 1; ++slp) {
                bool expected = (!lid && en && !slp);
                assert(opd2404_touch_wake_allowed(lid != 0, en != 0, slp != 0) == expected);
            }
        }
    }
    assert(opd2404_touch_lid_blocks_input(true) == true);
    assert(opd2404_touch_lid_blocks_input(false) == false);
    return 0;
}
'''


class TouchTrackpadModeTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_trackpad_policy_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "tp.c"
            exe = Path(tmp) / "tp"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_trackpad_policy_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "tp.cpp"
            exe = Path(tmp) / "tp_cpp"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_kernel_and_userland_wiring_contracts(self):
        pogo = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        for token in (
            "configureIdentity",
            "0x02000003u",
            "OnePlus Pad Pro Screen Trackpad",
            "opd2404_screen_trackpad_register_provider",
            "opd2404_screen_trackpad_ensure_started",
            "opd2404_screen_trackpad_start",
            "opd2404_screen_trackpad_mt_enabled",
            "opd2404_screen_trackpad_report",
        ):
            self.assertIn(token, pogo)
        report_fn = pogo.split("opd2404_screen_trackpad_report(", 1)[1]
        self.assertNotIn("opd2404_display_input_activity", report_fn)

        touch = (ROOT / "package/PadTouchHid.cpp").read_text(encoding="utf-8")
        for token in (
            '#include "PadTouchTrackpadPolicy.h"',
            "opd2404_touch_get_mode",
            "opd2404_touch_set_mode",
            "opd2404_screen_trackpad_register_provider(provider);",
            "opd2404_screen_trackpad_request_start();",
            "__atomic_store_n(&touchMode, mode, __ATOMIC_SEQ_CST);",
            "__atomic_load_n(&touchMode, __ATOMIC_SEQ_CST)",
            "opd2404_touch_tp_step(",
            "opd2404_touch_tp_reset(",
            "touch_mode=%d tp_frames=%u tp_mt=%u",
            "if (pointerId)",
            "screenTpState.fallback_tap_candidate",
            "opd2404_sensors_hall_closed",
            "opd2404_touch_get_wake",
            "opd2404_touch_set_wake",
            "opd2404_touch_wake_allowed",
            "opd2404_touch_lid_blocks_input",
            "lid_drops=%u",
        ):
            self.assertIn(token, touch)

        companion = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        for token in (
            "PadEnsureTrackpadTapToClickEnabled",
            "com.apple.AppleMultitouchTrackpad",
            "com.apple.driver.AppleBluetoothMultitouch.trackpad",
            "com.apple.mouse.tapBehavior",
            "activateSettings",
        ):
            self.assertIn(token, companion)

        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("SYSCTL_PROC(_hw, OID_AUTO, opd2404_touch_mode,", ks)
        self.assertIn("SYSCTL_PROC(_hw, OID_AUTO, opd2404_touch_wake,", ks)

        diag = (ROOT / "userland/pad-companion/pad-diag.sh").read_text(encoding="utf-8")
        self.assertIn("hw.opd2404_touch_wake", diag)
        self.assertIn('"touch_wake":', diag)

        for rel in (
            "package/PadTouchTrackpadPolicy.h",
            "package/PadPogoHid.inc",
            "package/PadTouchHid.cpp",
            "package/KernelSupport.c",
            "userland/pad-companion/PadCompanion.m",
            "userland/pad-companion/pad-diag.sh",
        ):
            self.assertNotIn(b"\r\n", (ROOT / rel).read_bytes(), f"{rel} 不得包含 CRLF")


if __name__ == "__main__":
    unittest.main()
