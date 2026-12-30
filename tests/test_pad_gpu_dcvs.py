# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2404 A750 frequency selection."""
from pathlib import Path
import os
import shutil
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class GpuDcvsTests(unittest.TestCase):
    def test_dcvs_uses_the_current_gmu_profile(self):
        # Run the actual staging step without constructing a full XNU tree.
        recipe = (ROOT / "scripts/build_pad_source_storage.py").read_text(encoding="utf-8")
        start = recipe.index('    shutil.copyfile(device / "package/PadA750Dcvs.inc"')
        stop = recipe.index('    shutil.copyfile(device / "package/PadA750JobPhases.inc"', start)
        stage = textwrap.dedent(recipe[start:stop])
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            generated = tree / "build/opd2404-a750-dma"
            generated.mkdir(parents=True)
            view = tree / "build/opd2404-direct-ufs/ShengUfs"
            view.mkdir(parents=True)
            header = "PadA750DcvsSource.h"
            packaged = (ROOT / "package" / header).read_text(encoding="utf-8")

            def stage_profile(enabled):
                with patch.dict(os.environ, UNIXNU_PAD_A750_GMU_FIRMWARE=str(int(enabled))):
                    exec(stage, dict(tree=tree, device=ROOT, ufs_source=view, os=os, shutil=shutil))
                # Quoted includes search the .inc directory before -I package and -I generated.
                self.assertIn(f'#include "{header}"', (view / "PadA750Dcvs.inc").read_text(encoding="utf-8"))
                return (view / header).read_text(encoding="utf-8") if (view / header).exists() else packaged

            for peak in (834, 903):
                profile = f"static constexpr unsigned padGpuMHz[] = {{0, 231, {peak}}};\n"
                (generated / header).write_text(profile)
                self.assertEqual(stage_profile(True), profile)
            (generated / header).unlink()
            with self.assertRaises(FileNotFoundError):
                stage_profile(True)
            self.assertEqual(stage_profile(False), packaged)
