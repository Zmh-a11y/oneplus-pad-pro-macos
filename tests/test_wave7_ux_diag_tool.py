# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 7 UX 终检单测：免 sudo 只读诊断脚本 pad-diag.sh 与六份中英文核心文档全量无死链校验。"""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DIAG_SH = ROOT / "userland/pad-companion/pad-diag.sh"
SH = shutil.which("sh")

CORE_DOCS = (
    ROOT / "README.md",
    ROOT / "README.en.md",
    ROOT / "docs/INSTALL.md",
    ROOT / "docs/INSTALL.en.md",
    ROOT / "docs/FAQ.md",
    ROOT / "docs/FAQ.en.md",
)

MOCK_SYSCTL = r'''#!/bin/sh
case "$2" in
  hw.opd2404_pen_status) echo 'OPD2404 pen: attached=1 battery=88' ;;
  hw.opd2404_panel_hz) echo '144' ;;
  hw.opd2404_panel_auto_min_hz) echo '30' ;;
  hw.opd2404_charge_limit_pct) echo '80' ;;
  hw.opd2404_charge_policy_status) echo 'OPD2404 sc8547: limit=80 peak_mw=24500 suspended=1' ;;
  hw.opd2404_thermal_pressure) echo '0' ;;
  hw.opd2404_thermal_status) echo 'd0=41.2/55.0 gpu=39.4/52.0' ;;
  hw.opd2404_cpufreq_status) echo 'mode=4 d3=3302MHz' ;;
  hw.opd2404_touch_rotation) echo '90' ;;
  hw.opd2404_touch_mode) echo '1' ;;
  hw.opd2404_pogo_mac_mods) echo '1' ;;
  hw.opd2404_torch) echo '50' ;;
  hw.opd2404_crashlog_status) echo 'state=clean "quoted" ok' ;;
  *) exit 1 ;;
esac
'''

MOCK_DEFAULTS = r'''#!/bin/sh
if [ "$2" = "org.opd2404.rotated" ] && [ "$3" = "Locked" ]; then
  echo "1"
elif [ "$2" = "org.opd2404.osk" ] && [ "$3" = "OskMode" ]; then
  echo "focus"
elif [ "$2" = "org.opd2404.companion" ] && [ "$3" = "AutoSleepDelaySec" ]; then
  echo "30"
elif [ "$2" = "org.opd2404.companion" ] && [ "$3" = "PerfProfile" ]; then
  echo "2"
else
  exit 1
fi
'''


class Wave7UxDiagToolTests(unittest.TestCase):
    def test_pad_diag_lf_and_no_sudo(self):
        raw = DIAG_SH.read_bytes()
        self.assertNotIn(b"\r\n", raw, "pad-diag.sh 必须使用 LF 换行")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith('"'):
                continue
            self.assertNotRegex(stripped, r"\bsudo\b")

    @unittest.skipUnless(SH and os.name != "nt", "需要 POSIX sh 环境")
    def test_pad_diag_sh_syntax_and_execution(self):
        subprocess.run([SH, "-n", str(DIAG_SH)], check=True)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_sysctl = tmp_path / "sysctl"
            mock_defaults = tmp_path / "defaults"
            mock_sysctl.write_text(MOCK_SYSCTL, encoding="utf-8", newline="\n")
            mock_defaults.write_text(MOCK_DEFAULTS, encoding="utf-8", newline="\n")
            mock_sysctl.chmod(mock_sysctl.stat().st_mode | stat.S_IXUSR)
            mock_defaults.chmod(mock_defaults.stat().st_mode | stat.S_IXUSR)

            env = dict(os.environ)
            env["PAD_DIAG_SYSCTL_BIN"] = str(mock_sysctl)
            env["PAD_DIAG_DEFAULTS_BIN"] = str(mock_defaults)

            # 1. 人类可读文本模式
            res_txt = subprocess.run([SH, str(DIAG_SH)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("attached=1 battery=88", res_txt.stdout)
            self.assertIn("144 Hz (auto_min_hz=30)", res_txt.stdout)
            self.assertIn("Charge Limit:        80%", res_txt.stdout)
            self.assertIn("OSK Mode:            focus", res_txt.stdout)
            self.assertIn("state=clean", res_txt.stdout)

            # 2. --json 模式与引号转义验证
            res_json = subprocess.run(
                [SH, str(DIAG_SH), "--json"], env=env, capture_output=True, text=True, check=True
            )
            data = json.loads(res_json.stdout)
            self.assertTrue(data["read_only"])
            self.assertEqual(data["panel_hz"], "144")
            self.assertEqual(data["panel_auto_min_hz"], "30")
            self.assertEqual(data["charge_limit_pct"], "80")
            self.assertEqual(data["touch_rotation_deg"], "90")
            self.assertEqual(data["auto_rotate_locked"], "1")
            self.assertEqual(data["osk_mode"], "focus")
            self.assertEqual(data["auto_sleep_delay_sec"], "30")
            self.assertEqual(data["perf_profile"], "2")
            self.assertEqual(data["touch_mode"], "1")
            self.assertEqual(data["pogo_mac_mods"], "1")
            self.assertEqual(data["torch_pct"], "50")
            self.assertEqual(data["crashlog_status"], 'state=clean "quoted" ok')

            # 3. 缺省/旧内核安全回退
            env_empty = dict(os.environ)
            env_empty["PAD_DIAG_SYSCTL_BIN"] = "/bin/false"
            env_empty["PAD_DIAG_DEFAULTS_BIN"] = "/bin/false"
            res_fb = subprocess.run(
                [SH, str(DIAG_SH), "--json"], env=env_empty, capture_output=True, text=True, check=True
            )
            fb = json.loads(res_fb.stdout)
            self.assertEqual(fb["pen_status"], "unavailable")
            self.assertEqual(fb["osk_mode"], "always")
            self.assertEqual(fb["auto_sleep_delay_sec"], "0")
            self.assertEqual(fb["perf_profile"], "1")
            self.assertEqual(fb["touch_mode"], "0")
            self.assertEqual(fb["auto_rotate_locked"], "1")

            # 3a. 验证 json_escape 正确转义 < 0x20 控制字符，产出合法 JSON
            ctrl_sysctl = tmp_path / "sysctl_ctrl"
            ctrl_sysctl.write_text(
                '#!/bin/sh\n'
                'case "$2" in\n'
                '  hw.opd2404_crashlog_status) printf "ctrl\\001\\007\\033end\\n" ;;\n'
                '  *) exit 1 ;;\n'
                'esac\n',
                encoding="utf-8",
                newline="\n",
            )
            ctrl_sysctl.chmod(ctrl_sysctl.stat().st_mode | stat.S_IXUSR)
            env_ctrl = dict(os.environ)
            env_ctrl["PAD_DIAG_SYSCTL_BIN"] = str(ctrl_sysctl)
            env_ctrl["PAD_DIAG_DEFAULTS_BIN"] = "/bin/false"
            res_ctrl = subprocess.run(
                [SH, str(DIAG_SH), "--json"], env=env_ctrl, capture_output=True, text=True, check=True
            )
            ctrl_data = json.loads(res_ctrl.stdout)
            self.assertEqual(ctrl_data["crashlog_status"], "ctrl\x01\x07\x1bend")

            # 3b. 验证 hw.opd2404_perf_profile 与 /Library/Preferences/org.opd2404.powerd 优先于伴侣域
            prio_sysctl = tmp_path / "sysctl_prio"
            prio_defaults = tmp_path / "defaults_prio"
            prio_sysctl.write_text(
                '#!/bin/sh\ncase "$2" in hw.opd2404_perf_profile) echo 0 ;; *) exit 1 ;; esac\n',
                encoding="utf-8",
                newline="\n",
            )
            prio_defaults.write_text(
                '#!/bin/sh\n'
                'if [ "$2" = "/Library/Preferences/org.opd2404.powerd" ] && [ "$3" = "AutoSleepDelaySec" ]; then echo 60\n'
                'elif [ "$2" = "org.opd2404.companion" ] && [ "$3" = "AutoSleepDelaySec" ]; then echo 10\n'
                'elif [ "$2" = "org.opd2404.companion" ] && [ "$3" = "PerfProfile" ]; then echo 2\n'
                'else exit 1; fi\n',
                encoding="utf-8",
                newline="\n",
            )
            prio_sysctl.chmod(prio_sysctl.stat().st_mode | stat.S_IXUSR)
            prio_defaults.chmod(prio_defaults.stat().st_mode | stat.S_IXUSR)
            env_prio = dict(os.environ)
            env_prio["PAD_DIAG_SYSCTL_BIN"] = str(prio_sysctl)
            env_prio["PAD_DIAG_DEFAULTS_BIN"] = str(prio_defaults)
            res_prio = subprocess.run(
                [SH, str(DIAG_SH), "--json"], env=env_prio, capture_output=True, text=True, check=True
            )
            prio = json.loads(res_prio.stdout)
            self.assertEqual(prio["auto_sleep_delay_sec"], "60")
            self.assertEqual(prio["perf_profile"], "0")

            # 4. --help 与非法参数
            res_help = subprocess.run([SH, str(DIAG_SH), "--help"], capture_output=True, text=True, check=True)
            self.assertIn("--json", res_help.stdout)
            res_bad = subprocess.run([SH, str(DIAG_SH), "--bad-flag"], capture_output=True, text=True)
            self.assertEqual(res_bad.returncode, 2)

    def test_six_core_docs_have_no_broken_relative_links(self):
        link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
        for doc in CORE_DOCS:
            self.assertTrue(doc.is_file(), f"缺少文档: {doc}")
            text = doc.read_text(encoding="utf-8")
            for target in link_re.findall(text):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                path_part = target.split("#", 1)[0]
                if not path_part:
                    continue
                resolved = (doc.parent / path_part).resolve()
                self.assertTrue(
                    resolved.exists(),
                    f"文档 {doc.relative_to(ROOT)} 包含死链: {target} -> {resolved}",
                )

        # v0.6.58 文档与实装特性零漂移校验
        self.assertIn("pad_maint_prepare.py", (ROOT / "docs/INSTALL.md").read_text(encoding="utf-8"))
        self.assertIn("pad_maint_prepare.py", (ROOT / "docs/INSTALL.en.md").read_text(encoding="utf-8"))
        for faq_path, hist_token in (
            (ROOT / "docs/FAQ.md", "上次充电"),
            (ROOT / "docs/FAQ.en.md", "Last Charge"),
        ):
            txt = faq_path.read_text(encoding="utf-8")
            self.assertIn("Display P3", txt)
            self.assertIn(hist_token, txt)


if __name__ == "__main__":
    unittest.main()
