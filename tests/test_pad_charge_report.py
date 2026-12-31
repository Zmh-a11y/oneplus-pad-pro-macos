# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Read-only simulations of charger_status snapshots. No device access."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import pad_charge_report as report


PMIC = ("OPD2404 pmic: stage=3 up=1 rx=182 tx=180 cycles=15 valid=3ffffff online=1 status=1 "
        "soc=4090 batt_uv=3970000 batt_ua=-1800000 usb_uv=9000000 usb_vmax=11000000 "
        "usb_ua=1800000 icl_ua=2000000 max_ua=6100000 adapter=6 subtype=0 fastchg=1 mode=6 "
        "therm_susp=0 pd_mv=9000 qc_mv=0 vooc(phase=6/exit,fault=2/timeout,retries=0,mw=0) "
        "otg(en=1,on=0,boost=0/2,request=0,fault=0) alt(en=1,ack=1,rc=0)")
PUMP = ("sc8547: st=4 m=1(id=0x67,r04=0x50) s=1(id=0x67,r07=0x81) pdqc=1 fail=0 "
        "phy=5 code=61 pumps=1 frames=200 cutoffs=1 off_err=0 reason=0 model=0x2c "
        "irq=1/90 arm=7 slv=1 vb=8140/8120 vc=4000/4001 ib=2950/3000 f=0x00/0x00 "
        "probe=1 worker=1 session=1 valid_frames=37 confirmed=1/1 die_dc=300/310 "
        "rated_w=67 input_mw=48373")
RUN = (PMIC.replace("mode=6", "mode=9").replace("6/exit", "5/run")
       .replace("2/timeout", "0/ok").replace("mw=0", "mw=47000"))
SILENT = (PUMP.replace("pumps=1", "pumps=0").replace("session=1", "session=0")
          .replace("valid_frames=37", "valid_frames=0").replace("reason=0", "reason=2"))


class ChargeReportTests(unittest.TestCase):
    def test_probe_failure_suppresses_pump_but_not_confirmed_pd(self):
        for stage, message in report.STAGES.items():
            row = report.sample(RUN, PUMP.replace("st=4", f"st={stage}"))
            self.assertIn(message, "".join(row["notes"]))
            self.assertIsNone(row["input_mw"])
            self.assertIsNone(row["rated_w"])
        row = report.sample(PMIC, SILENT.replace("st=4", "st=-6"))
        self.assertEqual(row["input_mw"], 16200)

    def test_confirmed_input_is_distinct_from_nameplate_and_request(self):
        row = report.sample(RUN, PUMP)
        self.assertEqual((row["input_mw"], row["source"]), (48373, "pump_adc"))
        self.assertTrue(row["dual_confirmed"])
        self.assertEqual((row["vooc_model"], row["rated_w"]), (0x2c, 67))
        self.assertEqual((row["request_code"], row["request_ma"]), (61, 6100))
        text = report.render(report.summarize([row]))
        for label in ("48.373 W", "额定 67 W", "6100 mA", "无法确认充电头或线缆品牌"):
            self.assertIn(label, text)

    def test_silent_probe_keeps_pd_and_excludes_stale_pump_values(self):
        row = report.sample(PMIC, SILENT)
        self.assertEqual(row["protocol"], "PD 9 V")
        self.assertEqual((row["input_mw"], row["source"]), (16200, "usb_vi"))
        self.assertIn("没有有效回复", "".join(row["notes"]))
        for field in ("request_code", "vooc_model", "rated_w", "dual_confirmed"):
            self.assertIsNone(row[field])
        # A real zero for this probe is different from missing frame history.
        old = report.sample(PMIC, SILENT.partition(" probe=")[0])
        self.assertNotIn("没有有效回复", "".join(old["notes"]))

    def test_single_leg_or_missing_confirmation(self):
        single = PUMP.replace("1/1 die", "1/0 die").replace("slv=1", "slv=0")
        self.assertIs(report.sample(RUN, single)["dual_confirmed"], False)
        for key, val in (("confirmed=1/1", "confirmed=0/0"), ("valid_frames=37", "valid_frames=0"),
                         ("session=1", "session=0"), ("pumps=1", "pumps=0"),
                         ("input_mw=48373", "input_mw=0"), ("input_mw=48373", "")):
            row = report.sample(RUN, PUMP.replace(key, val))
            self.assertIsNone(row["input_mw"])
        self.assertIsNone(report.sample(RUN, PUMP.replace("rated_w=67", "rated_w=0"))["rated_w"])
        self.assertEqual(report.sample(RUN, PUMP.partition(" probe=")[0])["input_mw"], 47000)
        self.assertIsNone(report.sample(RUN, "")["input_mw"])

    def test_protection_and_stale_data_never_inflate_peak(self):
        for key, message in (("reason=6", "电荷泵保护"), ("reason=9", "停泵失败")):
            row = report.sample(RUN, PUMP.replace("reason=0", key))
            self.assertIn(message, "".join(row["notes"]))
            self.assertIsNone(row["input_mw"])
            self.assertIsNone(row["rated_w"])
        self.assertIsNone(report.sample(RUN, PUMP.replace("off_err=0", "off_err=1"))["input_mw"])
        self.assertEqual(report.sample(PMIC, SILENT.replace("reason=2", "reason=6"))["fault"], 6)
        self.assertIsNone(report.sample(RUN, PUMP.replace("session=1", ""))["input_mw"])
        self.assertIsNone(report.sample(RUN.replace("therm_susp=0", "therm_susp=1"), PUMP)["input_mw"])
        self.assertIsNone(report.sample(PMIC, PUMP)["input_mw"])
        for before, after in (("online=1", "online=0"), ("up=1", "up=0"), ("boost=0", "boost=1"),
                              ("on=0", "on=1"), ("valid=3ffffff", "valid=101"),
                              ("valid=3ffffff", "valid=300"), ("usb_ua=1800000", "usb_ua=-500")):
            self.assertIsNone(report.sample(PMIC.replace(before, after), SILENT)["input_mw"])

    def test_multiple_samples_and_mode_changes(self):
        payload = "\r\n".join(["\ufeff" + report.KEY + ": " + PMIC, SILENT, "", RUN, PUMP, PMIC, "sc8547=uninit"])
        result = report.summarize(report.parse(payload))
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual((result["peak_sample"], result["peak_input_mw"]), (2, 48373))
        empty = report.summarize(report.parse(RUN))
        self.assertIsNone(empty["peak_sample"])
        self.assertIn("样本峰值未确认", report.render(empty))

    def test_reject_bad_snapshots(self):
        for text in ("", "pending", "wrong device", PUMP, PMIC + " mode=9", PMIC + " usb_uv=x",
                     RUN + "\n" + PUMP + "\n" + SILENT, RUN + "\n" + PUMP + " confirmed=0/1"):
            with self.assertRaises(ValueError):
                report.parse(text)

    def test_local_opt_in_is_a_single_read(self):
        with patch.object(report.subprocess, "run") as run:
            with patch.object(report.sys, "platform", "win32"), self.assertRaises(ValueError):
                report.read_local()
            run.assert_not_called()
            run.return_value.stdout = PMIC
            with patch.object(report.sys, "platform", "darwin"):
                self.assertEqual(report.read_local(), PMIC)
            self.assertEqual(run.call_args.args[0], ["/usr/sbin/sysctl", "-n", "hw.opd2404_charger_status"])
            self.assertEqual(run.call_count, 1)

    def test_cli_files_and_stdin(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "pd.txt")
            path.write_text(PMIC, encoding="utf8")
            command = [sys.executable, "-X", "utf8", "-B", report.__file__, path, "-", "--json"]
            p = subprocess.run(command, input=RUN + "\n" + PUMP, capture_output=True,
                               encoding="utf8", check=True, timeout=10)
            self.assertEqual(json.loads(p.stdout)["peak_sample"], 2)
            self.assertEqual(list(Path(tmp).iterdir()), [path])
            p = subprocess.run(command + ["--local"], capture_output=True, timeout=10)
            self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
