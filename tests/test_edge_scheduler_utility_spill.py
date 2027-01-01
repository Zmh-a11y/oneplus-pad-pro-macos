# SPDX-License-Identifier: BSD-2-Clause-Patent
"""校验 XNU Edge 调度器补丁在 2E+6P 拓扑下允许 Utility 过载溢流并保持 BG 隔离。"""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "patches/xnu/opd2404-edge-scheduler.patch"


class EdgeSchedulerUtilitySpillTests(unittest.TestCase):
    def test_e_to_p_allows_utility_spill_and_keeps_bg_isolated(self):
        text = PATCH.read_text(encoding="utf-8")
        self.assertIn("edge_config_defaults[PSET_AMP_E][PSET_AMP_P] = weighted_spill;", text)
        self.assertIn("edge_config_defaults[PSET_AMP_E][PSET_AMP_P].sce_migration_allowed = 0;", text)
        self.assertRegex(
            text,
            re.compile(
                r"src_pset->pset_type\s*==\s*PSET_AMP_E\s*&&\s*dst_pset->pset_type\s*==\s*PSET_AMP_P\s*&&\s*\+\s*bucket\s*<=\s*TH_BUCKET_SHARE_UT",
                re.MULTILINE,
            ),
        )
        # 确认未放开 BG 桶（TH_BUCKET_SHARE_BG 排在 TH_BUCKET_SHARE_UT 之后，保持 E 核隔离）
        self.assertNotIn("bucket <= TH_BUCKET_SHARE_BG", text)
        self.assertNotIn("bucket < TH_BUCKET_SCHED_MAX", text)

    def test_utility_prefers_p_cluster_and_tuned_edf_parameters(self):
        text = PATCH.read_text(encoding="utf-8")
        self.assertIn("+	if (bucket <= TH_BUCKET_SHARE_UT) {", text)
        self.assertNotIn("+	if (bucket < TH_BUCKET_SHARE_UT) {", text)
        self.assertIn("+	100000,                                         /* UT (100ms) */", text)
        self.assertIn("+	6000,                                           /* UT (6ms) */", text)

    def test_ufs_tier1_lowpri_io_throttle_bypass_and_tier3_kept(self):
        text = PATCH.read_text(encoding="utf-8")
        self.assertIn("--- a/bsd/miscfs/specfs/spec_vnops.c", text)
        self.assertIn("<= THROTTLE_LEVEL_TIER1", text)
        self.assertIn("+#define LOWPRI_TIER2_IO_PERIOD_SSD_MSECS  4", text)
        self.assertIn("#define LOWPRI_TIER3_IO_PERIOD_SSD_MSECS  25", text)
        self.assertNotIn("<= THROTTLE_LEVEL_TIER3", text)
        self.assertNotIn("<= THROTTLE_LEVEL_TIER2", text)


if __name__ == "__main__":
    unittest.main()
