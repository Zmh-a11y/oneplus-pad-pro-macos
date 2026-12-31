# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Exercise the board's real UFS completion loop without a controller or kernel."""
import ast
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CXX = os.environ.get("CXX", "c++")


def section(text, first, end):
    start = text.index(first)
    return text[start:text.index(end, start)]


class UfsCompletion(unittest.TestCase):
    def setUp(self):
        self.data = (ROOT / "package/DirectUfsData.inc").read_text(encoding="utf-8")

    def test_wake_after_success_only(self):
        submit = section(self.data, "static bool padDataAsyncSubmit (", "\n}")
        self.assertEqual(submit.count("padUfsNotifyAsyncSubmit ();"), 1)
        self.assertGreater(submit.index("padUfsNotifyAsyncSubmit ();"), submit.rindex("return false;"))
        self.assertIn("if (st != kIOReturnSuccess)", submit)
        self.assertLess(submit.index("hostScsiIssue ("), submit.index("padUfsNotifyAsyncSubmit ();"))

    @unittest.skipUnless(shutil.which(CXX), "C++ compiler required")
    def test_watchdog_and_response_isolation(self):
        # Get the checks from both completion paths. The synchronous one is emitted
        # by the board builder, whose other steps require a full UniXNU checkout.
        builder = (ROOT / "scripts/build_pad_source_storage.py").read_text(encoding="utf-8")
        changes = {k.value: v.value
                   for node in ast.walk(ast.parse(builder)) if isinstance(node, ast.Dict)
                   for k, v in zip(node.keys, node.values)
                   if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}
        sync = (changes["  gRootDiagnostic.residual = loadBe32 (rsp + 12);\n"] +
                changes["  if (!*scsiStatus && ((rsp[1] & 0x60) || gRootDiagnostic.residual)) "
                        "return hostProtocolError (6);\n"].partition("  *scsiStatus = PadUfsRetry::")[0])
        async_check = section(self.data, "        const uint32_t residual = loadBe32 (rsp + 12);",
                              "        if (status == kIOReturnSuccess) {")
        state = section(self.data, "static volatile uint32_t gPadAsyncDoneMask", "static inline uint32_t padUfsReadOcs")
        thread = section(self.data, "static void padUfsNotifyAsyncSubmit (", "static void padUfsAsyncInit (")
        with tempfile.TemporaryDirectory() as tmp:
            for name, code in (("Sync.inc", sync), ("Async.inc", async_check),
                               ("State.inc", state), ("Worker.inc", thread)):
                (Path(tmp) / name).write_text(code, encoding="utf-8")
            source = ROOT / "tests/pad_ufs_completion.cpp"
            exe = Path(tmp) / ("completion.exe" if os.name == "nt" else "completion")
            if Path(CXX).name.lower() in ("cl", "cl.exe"):
                args = ["/nologo", "/EHsc", "/std:c++17", "/utf-8", "/I.", str(source), "/Fe:" + str(exe)]
            else:
                args = ["-std=c++17", "-Wall", "-I.", str(source), "-o", str(exe)]
            subprocess.run([CXX, *args], cwd=tmp, check=True)
            subprocess.run([exe], cwd=tmp, check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
