# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Connect the real PMIC handoff, pump worker and telemetry across a simulated cable."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts import pad_charge_report

if __package__:
    from .test_power_sleep_2w_and_svooc import GLINK, PHY
else:  # unittest discover -s tests
    from test_power_sleep_2w_and_svooc import GLINK, PHY

ROOT = Path(__file__).resolve().parents[1]


def section(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


def build_harness():
    sc = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf8")
    gl = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf8")
    end = "pumpErrors, pumpGeneration;"
    fields = gl[gl.index("bool pumpIcl,"):gl.index(end) + len(end)]
    parts = {
        "PMIC_TYPES": GLINK[:GLINK.index("unsigned generation=")].replace("@FIELDS@", fields),
        "STATE": section(sc, "struct Sc8547State {", "bool mapRegion("),
        "STUBS": section(PHY, "struct IOService {", "bool applyPdqcLocked()") +
                 section(PHY, "void adc(", "bool scReadReg(") +
                 section(PHY, "bool scWriteWord(", "void IOLockLock(") +
                 section(PHY, "int opd2404_charge_limit_pct=80;", "bool tick(unsigned cmd)"),
        "PUMP": section(sc, "bool refreshRegsLocked(", "void phyWorker(") +
                section(sc, 'extern "C" bool opd2404_sc8547_init(', 'extern "C" void opd2404_svooc_irq('),
        "PMIC": section(gl, "void resetFastChargeSession(", "void otgAck("),
        "TRACE": section(gl, "struct PowerTrace {", "IOLock *glinkLock;"),
        "REPORT": section(gl, 'extern "C" unsigned opd2404_pmic_report(char *out, size_t room) {',
                          "// Keep the SMEM partition ABI"),
        "WALL": section(GLINK, "static PadBatteryReading wall()", "static void prepare("),
        "FIXTURE": section(PHY, "bool tick(unsigned cmd)", "void prepare()") +
                   section(PHY, "void identify()", "void askDeadlines()"),
    }
    source = (ROOT / "tests/pad_supervooc_session.cpp").read_text(encoding="utf8")
    for name, value in parts.items():
        source = source.replace("/* " + name + " */", value)
    return source


class ChargeSessionTests(unittest.TestCase):
    def test_combined_driver(self):
        compiler = os.environ.get("CXX") or shutil.which("clang++") or shutil.which("g++")
        if not compiler:
            self.skipTest("requires C++17")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "session.cpp"
            src.write_text(build_harness(), encoding="utf8")
            exe = src.with_suffix(".exe")
            subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror",
                            "-I", ROOT / "package", src, "-o", exe], cwd=tmp, check=True, timeout=120)
            for case in ("probe", "curve", "supervooc", "pd", "qc", "unknown", "safety", "cancel"):
                with self.subTest(case=case):
                    output = subprocess.check_output([exe, case], cwd=tmp, text=True, timeout=15)
                    if case in ("supervooc", "safety", "pd", "qc"):
                        row, = pad_charge_report.parse(output)
                        if case in ("pd", "qc"):
                            self.assertEqual(row["protocol"], case.upper() + " 9 V")
                            self.assertIsNone(row["rated_w"])
                            self.assertEqual(row["input_mw"], 16200)
                        else:
                            self.assertEqual(row["protocol"], "SUPERVOOC")
                            self.assertTrue(row["dual_confirmed"])
                            self.assertEqual((row["rated_w"], row["input_mw"]), (67, 48912))


if __name__ == "__main__":
    unittest.main()
