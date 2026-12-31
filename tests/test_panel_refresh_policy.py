# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run the board's pen refresh policy from package/PadDpuPanel.inc on a mock panel."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CXX = shutil.which("c++") or shutil.which("clang++") or shutil.which("g++")
CL = shutil.which("cl")


def section(source, start, end):
    at = source.index(start)
    return source[at:source.index(end, at)]


class PanelRefreshPolicy(unittest.TestCase):
    @unittest.skipUnless(CXX or CL, "C++17 compiler required")
    def test_refresh_and_pen_edges(self):
        panel = (ROOT / "package/PadDpuPanel.inc").read_text(encoding="utf-8")
        source = (ROOT / "tests/pad_panel_refresh.inc").read_text(encoding="utf-8")
        snippet = section(panel, "bool padPenInRange = false;", "static unsigned padHzIndex(")
        source = source.replace("@PEN_PANEL@", snippet)
        with tempfile.TemporaryDirectory() as tmp:
            cpp = Path(tmp) / "panel.cpp"
            cpp.write_text(source, encoding="utf-8")
            exe = Path(tmp) / "panel.exe"
            if CXX:
                cmd = [CXX, "-std=c++17", "-Wall", "-Wextra", "-Werror", cpp, "-o", exe]
            else:
                cmd = [CL, "/nologo", "/utf-8", "/EHsc", "/std:c++17", cpp, f"/Fe:{exe}"]
            subprocess.run(cmd, check=True, cwd=tmp)
            subprocess.run([exe], check=True, cwd=tmp, timeout=10)


if __name__ == "__main__":
    unittest.main()
