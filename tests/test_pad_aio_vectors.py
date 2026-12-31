# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile the board's vector AIO functions against a small in-memory file."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.test_xnu_darwin26_contract import AIO, function, postimage


CC = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
CL = shutil.which("cl")


class PadAioVectors(unittest.TestCase):
    @unittest.skipUnless(CC or CL, "C11 compiler required")
    def test_submit_snapshot_transfer_and_cancel(self):
        src = postimage(AIO)
        tree = os.environ.get("OPD2404_XNU_TREE")
        if tree:
            src = (Path(tree) / "bsd/kern/kern_aio.c").read_text(encoding="utf-8")
        funcs = (
            ("int", "aio_readv"), ("int", "aio_writev"),
            ("static int", "aio_prepare_vector"), ("static void", "aio_release_vector"),
            ("static int", "aio_run_vector"),
        )
        body = "\n".join(kind + function(src, name) + "\n}" for kind, name in funcs)
        harness = Path(__file__).with_name("pad_aio_vectors.c").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            c = Path(tmp) / "vectors.c"
            exe = Path(tmp) / "vectors.exe"
            c.write_text(harness.replace("/* BOARD_FUNCTIONS */", body), encoding="utf-8")
            if CC:
                cmd = [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", c, "-o", exe]
            else:
                cmd = [CL, "/nologo", "/std:c11", "/utf-8", c]
            subprocess.run(cmd, check=True, cwd=tmp)
            subprocess.run([exe], check=True, cwd=tmp, timeout=10)
