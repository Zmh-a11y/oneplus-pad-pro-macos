# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 3 UX 体验与文档分层单测：维护预检引导、滚轮权限中文引导、INSTALL.en.md 及普通玩家/开发者分层。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

MAINTENANCE_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    assert(opd2404_classify_update_state("0.6.50", NULL) == PAD_UPDATE_STATE_UNKNOWN);
    assert(opd2404_classify_update_state("0.6.50", "") == PAD_UPDATE_STATE_UNKNOWN);
    assert(opd2404_classify_update_state("0.6.50", "v0.6.51") == PAD_UPDATE_STATE_AVAILABLE);
    assert(opd2404_classify_update_state("0.6.50", "v0.6.51-beta.1") == PAD_UPDATE_STATE_AVAILABLE);
    assert(opd2404_classify_update_state("0.6.50", "v0.6.50") == PAD_UPDATE_STATE_UP_TO_DATE);
    assert(opd2404_classify_update_state("0.6.51", "v0.6.50") == PAD_UPDATE_STATE_UP_TO_DATE);
    assert(opd2404_classify_update_state("0.6.50", "not-a-version") == PAD_UPDATE_STATE_ERROR);

    PadMaintenancePreflight pfAvail = { PAD_UPDATE_STATE_AVAILABLE, true, false, true };
    PadMaintenancePreflight pfUpToDate = { PAD_UPDATE_STATE_UP_TO_DATE, true, false, true };
    PadMaintenancePreflight pfUnknown = { PAD_UPDATE_STATE_UNKNOWN, false, false, true };
    assert(opd2404_maintenance_should_suggest_upgrade(&pfAvail) == true);
    assert(opd2404_maintenance_should_suggest_upgrade(&pfUpToDate) == false);
    assert(opd2404_maintenance_should_suggest_upgrade(&pfUnknown) == false);
    assert(opd2404_maintenance_should_suggest_upgrade(NULL) == false);
    return 0;
}
'''


class Wave3UxDocsCompanionTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_maintenance_preflight_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "maint.c"
            exe = Path(tmp) / "maint"
            src.write_text(MAINTENANCE_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_maintenance_preflight_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "maint.cpp"
            exe = Path(tmp) / "maint_cpp"
            src.write_text(MAINTENANCE_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_companion_maintenance_and_scroll_permission_guide(self):
        src = "\n".join(
            (ROOT / "userland/pad-companion" / name).read_text(encoding="utf-8")
            for name in ("PadCompanion.m", "CaihongStatusPopover.h", "CaihongMetrics.h")
        )
        for token in (
            "PadMaintenancePreflight",
            "opd2404_classify_update_state",
            "opd2404_maintenance_should_suggest_upgrade",
            "actionOpenReleasesPage:",
            "actionShowMaintenanceGuide:",
            "popoverShowMaintenanceGuide",
            "onShowMaintenanceGuide:",
            "重装 / 升级维护指引",
            "当前已安装版本",
            "操作步骤：",
            "启用本控制面板的辅助功能权限",
            "PadCompanion",
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        ):
            self.assertIn(token, src)
        # 用户可见弹窗与面板文案不得外露底层路径或内部命令
        self.assertNotIn("/private/var/ngpu/bin/pad-companion", src)
        self.assertNotIn("sudo sysctl -w", src)
        self.assertNotIn("EFI/PREV", src)

    def test_bilingual_install_and_audience_layering(self):
        install_zh = (ROOT / "docs/INSTALL.md").read_text(encoding="utf-8")
        install_en = (ROOT / "docs/INSTALL.en.md").read_text(encoding="utf-8")
        faq = (ROOT / "docs/FAQ.md").read_text(encoding="utf-8")
        readme_en = (ROOT / "README.en.md").read_text(encoding="utf-8")

        self.assertIn("[English](INSTALL.en.md)", install_zh)
        self.assertIn("[简体中文](INSTALL.md)", install_en)
        self.assertIn("docs/INSTALL.en.md", readme_en)

        # 普通玩家 vs 开发者分层清晰
        self.assertIn("普通玩家", install_zh)
        self.assertIn("开发者", install_zh)
        self.assertIn("Regular Users", install_en)
        self.assertIn("Developers", install_en)
        self.assertIn("普通玩家高频问答", faq)
        self.assertIn("开发者与高级排障", faq)

        # 海外版 OnePlus Pad 2 (OPD2403) 事实对齐
        for fact in (
            "OPD2404",
            "OPD2403",
            "OnePlus Pad 2",
            "fastboot boot installer.img",
            "pad_install.py inspect",
            "baseline-check",
            "EFI/PREV/",
            "Stage 0",
            "export-undo",
            "pad_sahara_recover.py",
        ):
            self.assertIn(fact, install_en)


if __name__ == "__main__":
    unittest.main()
