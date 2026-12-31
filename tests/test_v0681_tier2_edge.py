# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.81 第二梯队边缘反馈核验：144Hz GPU 升频、OSK 几何自愈、锁屏保护、静默更新开关与霍尔唤醒重订阅。"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)


OSK_GEOM_HARNESS = r"""
#undef NDEBUG
#include <cassert>
#include <cmath>
#include <limits>
#include "userland/osk/engine/PadKbdGeometry.h"

int main() {
    using namespace pad::osk;
    const Rect land{0.0, 0.0, 1500.0, 1060.0};
    const Rect port{0.0, 0.0, 1060.0, 1500.0};

    // 1. 合法停靠态与半形变残留停靠态校验
    const Rect docked = Geometry::dockedRect(land);
    assert(Geometry::isFiniteRect(docked));
    assert(Geometry::isValidDockedFrame(docked, land));
    const Rect pinchedHalf{120.0, 60.0, 900.0, 380.0};
    assert(!Geometry::isValidDockedFrame(pinchedHalf, land));
    const Rect healedDocked = Geometry::sanitizeFrameForMode(PresentationMode::Docked, pinchedHalf, land);
    assert(Geometry::isValidDockedFrame(healedDocked, land));
    assert(healedDocked.x == docked.x && healedDocked.y == docked.y &&
           healedDocked.width == docked.width && healedDocked.height == docked.height);

    // 2. 竖屏停靠态与旋转残留横屏矩形自愈
    assert(!Geometry::isValidDockedFrame(docked, port));
    const Rect healedPort = Geometry::sanitizeFrameForMode(PresentationMode::Portrait, docked, port);
    assert(Geometry::isValidDockedFrame(healedPort, port));

    // 3. 悬浮态越界、非方形形变与 NaN 自愈
    const Size flSize = Geometry::floatingSize(land);
    const Rect goodFloat{15.0, 120.0, flSize.width, flSize.height};
    assert(Geometry::isValidFloatingFrame(goodFloat, land));
    assert(Geometry::sanitizeFrameForMode(PresentationMode::Floating, goodFloat, land).x == goodFloat.x);

    const Rect offscreenFloat{-500.0, 2000.0, 210.0, 90.0};
    assert(!Geometry::isValidFloatingFrame(offscreenFloat, land));
    const Rect healedFloat = Geometry::sanitizeFrameForMode(PresentationMode::Floating, offscreenFloat, land);
    assert(Geometry::isValidFloatingFrame(healedFloat, land));

    const double nanVal = std::numeric_limits<double>::quiet_NaN();
    const Rect nanRect{nanVal, 0.0, 334.0, 334.0};
    assert(!Geometry::isFiniteRect(nanRect));
    const Rect healedNan = Geometry::sanitizeFrameForMode(PresentationMode::Floating, nanRect, land);
    assert(Geometry::isValidFloatingFrame(healedNan, land));

    // 4. 非法屏幕尺寸兜底回退到 OPD2404 1500x1060 停靠态
    const Rect badScreen{0.0, 0.0, 0.0, -10.0};
    const Rect fallback = Geometry::sanitizeFrameForMode(PresentationMode::Docked, docked, badScreen);
    assert(fallback.width == 1500.0 && fallback.height == Geometry::kDockedLandscapeMaxH);
    return 0;
}
"""

COMPANION_UPDATE_HARNESS = r"""
#undef NDEBUG
#include <assert.h>
#include <stdbool.h>
#include <string.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    assert(strcmp(OPD2404_COMPANION_PREF_DISABLE_AUTO_UPDATE, "DisableAutoUpdateCheck") == 0);
    assert(opd2404_should_run_silent_update_check(false) == true);
    assert(opd2404_should_run_silent_update_check(true) == false);
    return 0;
}
"""


class V0681Tier2EdgeTests(unittest.TestCase):
    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_osk_geometry_self_heal_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "osk_geom.cpp"
            exe = Path(tmp) / "osk_geom"
            src.write_text(OSK_GEOM_HARNESS, encoding="utf-8", newline="\n")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_dcvs_144hz_boost_floor_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "dcvs_policy"
            subprocess.run(
                [
                    CXX,
                    "-std=c++17",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{ROOT / 'package'}",
                    str(ROOT / "tests/pad_a750_dcvs_policy.cpp"),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "需要 C11 编译器")
    def test_companion_silent_update_opt_out_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "companion_upd.c"
            exe = Path(tmp) / "companion_upd"
            src.write_text(COMPANION_UPDATE_HARNESS, encoding="utf-8", newline="\n")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_osk_lockscreen_and_hall_wake_contracts(self):
        focus = (ROOT / "userland/osk/app/PadFocusMonitor.mm").read_text(encoding="utf-8")
        self.assertIn("isInNativeLockScreen", focus)
        self.assertIn("kCGSessionOnConsoleKey", focus)
        self.assertIn("kCGSessionLoginDoneKey", focus)
        osk_main = (ROOT / "userland/osk/app/TouchKeyboardMain.mm").read_text(encoding="utf-8")
        self.assertIn("resetKeyboardGeometry", osk_main)
        self.assertIn("sanitizeFrameForMode", osk_main)
        self.assertIn("_pinchingMorph", osk_main)
        self.assertIn("needsGeometrySelfHeal", osk_main)
        companion = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        self.assertIn("opd2404_should_run_silent_update_check", companion)
        self.assertIn("OPD2404_COMPANION_PREF_DISABLE_AUTO_UPDATE", companion)
        self.assertIn("PadReadDisableAutoUpdateCheckPref", companion)
        self.assertIn("popoverToggleAutoUpdateCheck", companion)
        popover = (ROOT / "userland/pad-companion/CaihongStatusPopover.h").read_text(encoding="utf-8")
        self.assertIn("onToggleAutoUpdateCheck:", popover)
        sensors = (ROOT / "package/PadSensors.cpp").read_text(encoding="utf-8")
        self.assertIn("wakeHallResubReq", sensors)
        self.assertIn("subscribeSensor(kSensHall, true)", sensors)


if __name__ == "__main__":
    unittest.main()
