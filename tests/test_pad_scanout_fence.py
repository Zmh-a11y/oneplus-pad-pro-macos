# SPDX-License-Identifier: BSD-2-Clause-Patent
"""编译板级生产代码，模拟刷新、GPU 退休与工作循环的先后顺序。"""
import ast
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def section(source, start, end):
    begin = source.index(start)
    return source[begin:source.index(end, begin)]


def compile_run(source):
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "test"
        subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", ROOT / "package",
                        "-x", "c++", "-", "-o", exe], input=source, text=True, check=True)
        subprocess.run([exe], check=True)


class ScanoutTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("c++"), "需要 C++ 编译器")
    def test_wait_and_timeout(self):
        scan = (ROOT / "package/PadDpuScanout.inc").read_text(encoding="utf-8")
        irq = (ROOT / "package/PadDpuVblank.inc").read_text(encoding="utf-8")
        script = (ROOT / "scripts/build_pad_display.py").read_text(encoding="utf-8")
        tick, = (node.value for node in ast.walk(ast.parse(script))
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)
                 and "void fenceTick(" in node.value and "padFenceTimeouts" in node.value)
        globals_cpp = (section(irq, "enum PadFenceSample", "\nstatic uint32_t padFenceCrossings")
                       + "\nstatic uint32_t padFenceArmHits, padFenceVblankRetries, padFenceTimeouts;\n"
                       + section(irq, 'extern "C" uint64_t opd2404_display_gpu_wait_ticket()',
                                 'extern "C" void opd2404_display_gpu_completed('))
        display_cpp = (section(scan, "enum PadMissStage", "uint64_t padRetryAt")
                       + section(scan, "void padWaitForGpu(", "// A writer")
                       + "void refresh() {\n" + section(scan, "    const bool hadPending = padPending != nullptr;", "    if (padTimedRequest)") + "}\n"
                       + section(scan, "int padQuerySwapFences(", "IOMemoryMap *padMapSource(") + tick)
        template = (ROOT / "tests/pad_scanout_fence.inc").read_text(encoding="utf-8")
        compile_run(template.replace("@GLOBALS@", globals_cpp).replace("@DISPLAY@", display_cpp))
        self.assertIn("if (hardware < 0 && !fenceCaptured && !fenceSince)", script)
        self.assertIn("if (padRetryOnVblank && !padPending && fenceFor && fenceSince && fenceCaptured)", scan)
        self.assertIn("if (!padPending && !hadPending) padVerifyAsyncHz();", scan)
        self.assertIn("if (stage == WaitingForFence) padDpuCount(padFenceCrossings[padFenceSample])", scan)
        self.assertIn("if (padMeasuredSwap == request) padFenceSample = PadProducerPending", scan)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++ 编译器")
    def test_map_histogram(self):
        compile_run((ROOT / "tests/pad_a750_map.cpp").read_text(encoding="utf-8"))
