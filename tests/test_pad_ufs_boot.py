# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run the board's Data publication and APFS selector against a changing registry."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CXX = os.environ.get("CXX") or ("cl" if os.name == "nt" and shutil.which("cl") else "c++")


class UfsBoot(unittest.TestCase):
    @unittest.skipUnless(shutil.which(CXX), "C++ compiler required")
    def test_data_publication_and_apfs_enumeration(self):
        text = (ROOT / "package/DirectUfsData.inc").read_text(encoding="utf-8")
        start = text.index("static volatile uint32_t gPadDataTransportReady")
        end = text.index("// ---- Deepest standby", start)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Boot.inc").write_text(text[start:end], encoding="utf-8")
            source = ROOT / "tests/pad_ufs_boot.cpp"
            exe = Path(tmp) / ("boot.exe" if os.name == "nt" else "boot")
            if Path(CXX).name.lower() in ("cl", "cl.exe"):
                args = ["/nologo", "/EHsc", "/std:c++17", "/utf-8", "/I.", str(source), "/Fe:" + str(exe)]
            else:
                args = ["-std=c++17", "-Wall", "-Wextra", "-Werror", "-I.", str(source), "-o", str(exe)]
            subprocess.run([CXX, *args], cwd=tmp, check=True, timeout=60)
            subprocess.run([exe], cwd=tmp, check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
