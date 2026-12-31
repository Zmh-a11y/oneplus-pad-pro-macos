# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Exercise the actual board H4 shim with split packets and a blocked serial reader."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CXX = os.environ.get("CXX") or ("cl" if os.name == "nt" and shutil.which("cl") else "c++")


class BluetoothShim(unittest.TestCase):
    @unittest.skipUnless(shutil.which(CXX), "C++ compiler required")
    def test_h4_stream_and_worker_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = ROOT / "tests/pad_bluetooth_shim.cpp"
            exe = Path(tmp) / ("shim.exe" if os.name == "nt" else "shim")
            if Path(CXX).name.lower() in ("cl", "cl.exe"):
                args = ["/nologo", "/EHsc", "/std:c++17", "/utf-8", str(source), "/Fe:" + str(exe)]
            else:
                args = ["-std=c++17", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(exe)]
            subprocess.run([CXX, *args], cwd=tmp, check=True, timeout=60)
            subprocess.run([exe], cwd=tmp, check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
