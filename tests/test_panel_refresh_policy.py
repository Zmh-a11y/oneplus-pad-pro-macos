# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run the board's refresh commands, timers and pen edges on a mock panel."""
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
        scan = (ROOT / "package/PadDpuScanout.inc").read_text(encoding="utf-8")
        vblank = (ROOT / "package/PadDpuVblank.inc").read_text(encoding="utf-8")
        source = (ROOT / "tests/pad_panel_refresh.inc").read_text(encoding="utf-8")
        source = source.replace("@OPS@", section(vblank, "enum PadPanelOp", 'extern "C" int opd2404_dpu_concurrent_wb'))
        source = source.replace("@DISPLAY@", (
            section(panel, "uint64_t padPenLastLiftAbs", "static unsigned padHzIndex")
            + section(panel, "IOReturn padSwitchPanelHzAsync(", "bool padPublishPreferred(")
            + section(scan, "static void padAutoWakeFired(", "bool padColdBringup(")
            + section(scan, "static IOReturn padHzAction(", "bool padInitialize(")
        ))
        source = source.replace("@PEN@", section(vblank, 'extern "C" void opd2404_panel_pen_activity(',
                                                  "static bool padRmReleaseDpCb("))
        with tempfile.TemporaryDirectory() as tmp:
            cpp = Path(tmp) / "panel.cpp"
            cpp.write_text(source, encoding="utf-8")
            exe = Path(tmp) / "panel.exe"
            if CXX:
                cmd = [CXX, "-std=c++17", cpp, "-o", exe]
            else:
                cmd = [CL, "/nologo", "/utf-8", "/EHsc", "/std:c++17", cpp]
            subprocess.run(cmd, check=True, cwd=tmp)
            subprocess.run([exe], check=True, cwd=tmp, timeout=10)
