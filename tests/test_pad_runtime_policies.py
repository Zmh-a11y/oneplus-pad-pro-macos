# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile and run board runtime helpers for GPU high-rate DCVS and AWDL retry/TSF."""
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


class PadRuntimePoliciesTests(unittest.TestCase):
    @unittest.skipUnless(CXX or CL, "C++17 compiler required")
    def test_gpu_high_rate_window_and_awdl_retry_tsf(self):
        dcvs = (ROOT / "package/PadA750Dcvs.inc").read_text(encoding="utf-8")
        awdl = (ROOT / "package/PadWifiAwdl.cpp").read_text(encoding="utf-8")
        source = (ROOT / "tests/pad_runtime_policies.cpp").read_text(encoding="utf-8")
        source = source.replace(
            "/* RATE */",
            section(dcvs, "static bool padHighRateWindow(", "\n// The OnePlus Gen7 driver"),
        )
        source = source.replace(
            "/* RETRY */",
            section(awdl, "struct AwdlRetry {", "\nAwdlRetry gAwdlRetry;"),
        )
        source = source.replace(
            "/* TSF */",
            section(awdl, 'extern "C" void opd2404_ath12k_awdl_tsf(', '\n// 与启停操作均在无线工作线程执行。'),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cpp = Path(tmp) / "runtime_policies.cpp"
            cpp.write_text(source, encoding="utf-8")
            exe = Path(tmp) / "runtime_policies.exe"
            if CXX:
                cmd = [CXX, "-std=c++17", "-Wall", "-Wextra", "-Werror", cpp, "-o", exe]
            else:
                cmd = [CL, "/nologo", "/utf-8", "/EHsc", "/std:c++17", cpp, f"/Fe:{exe}"]
            subprocess.run(cmd, check=True, cwd=tmp)
            subprocess.run([exe], check=True, cwd=tmp, timeout=10)


if __name__ == "__main__":
    unittest.main()
