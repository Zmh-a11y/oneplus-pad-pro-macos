# SPDX-License-Identifier: BSD-2-Clause-Patent
"""官方磁吸键盘双模打字防误触策略（C11/C++17）与全链路契约回归测试。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include <stdint.h>
#include "package/PadPogoPalmPolicy.h"

int main(void) {
    /* 1. 钳制函数边界 */
    assert(opd2404_pogo_palm_clamp_ms(-5) == 0);
    assert(opd2404_pogo_palm_clamp_ms(0) == 0);
    assert(opd2404_pogo_palm_clamp_ms(300) == 300);
    assert(opd2404_pogo_palm_clamp_ms(2000) == (int)OPD2404_POGO_PALM_MAX_MS);

    /* 2. 普通打字键边沿触发 300ms 抑制窗口；窗口内新触摸/移动/抬手均被静默吞掉 */
    PadPogoPalmKeyTracker tr;
    memset(&tr, 0, sizeof(tr));
    uint8_t keyA[8] = {0x00, 0x00, 0x04, 0, 0, 0, 0, 0}; /* 'a' */
    assert(opd2404_pogo_palm_note_keys(&tr, keyA) == true);
    /* 按住不松不会再次边沿触发刷新窗口 */
    assert(opd2404_pogo_palm_note_keys(&tr, keyA) == false);

    PadPogoPalmState st = {false};
    const uint64_t t_type = 1000ULL;
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 0u, t_type + 50ULL, t_type, 300u) == true);
    assert(st.suppressing_touch == true);
    /* 窗口内持续移动仍被抑制 */
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 0u, t_type + 180ULL, t_type, 300u) == true);
    /* 窗口内抬手也静默吞掉并清除标志 */
    assert(opd2404_pogo_palm_should_suppress(&st, false, 0u, 0u, t_type + 220ULL, t_type, 300u) == true);
    assert(st.suppressing_touch == false);

    /* 3. 窗口超时后（>=300ms）持续或新触摸自动恢复放行 */
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 0u, t_type + 100ULL, t_type, 300u) == true);
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 0u, t_type + 300ULL, t_type, 300u) == false);
    assert(st.suppressing_touch == false);

    /* 4. Cmd / Opt / Ctrl 组合修饰键绝不触发；Shift + 字母正常触发 */
    uint8_t release[8] = {0};
    assert(opd2404_pogo_palm_note_keys(&tr, release) == false);
    uint8_t cmdA[8] = {0x08, 0x00, 0x04, 0, 0, 0, 0, 0};  /* Left GUI + 'a' */
    uint8_t optA[8] = {0x04, 0x00, 0x04, 0, 0, 0, 0, 0};  /* Left Alt + 'a' */
    uint8_t ctrlA[8] = {0x01, 0x00, 0x04, 0, 0, 0, 0, 0}; /* Left Ctrl + 'a' */
    uint8_t rcmdA[8] = {0x80, 0x00, 0x04, 0, 0, 0, 0, 0}; /* Right GUI + 'a' */
    assert(opd2404_pogo_palm_note_keys(&tr, cmdA) == false);
    opd2404_pogo_palm_note_keys(&tr, release);
    assert(opd2404_pogo_palm_note_keys(&tr, optA) == false);
    opd2404_pogo_palm_note_keys(&tr, release);
    assert(opd2404_pogo_palm_note_keys(&tr, ctrlA) == false);
    opd2404_pogo_palm_note_keys(&tr, release);
    assert(opd2404_pogo_palm_note_keys(&tr, rcmdA) == false);
    opd2404_pogo_palm_note_keys(&tr, release);
    uint8_t shiftA[8] = {0x02, 0x00, 0x04, 0, 0, 0, 0, 0}; /* Left Shift + 'a' */
    assert(opd2404_pogo_palm_note_keys(&tr, shiftA) == true);
    opd2404_pogo_palm_note_keys(&tr, release);

    /* 5. Esc / Caps Lock / F1-F12 / 方向键不触发抑制 */
    const uint8_t non_typing[] = {0x29, 0x39, 0x3a, 0x45, 0x4f, 0x50, 0x51, 0x52, 0x4a, 0x4d};
    for (unsigned i = 0; i < sizeof(non_typing); ++i) {
        uint8_t rep[8] = {0x00, 0x00, non_typing[i], 0, 0, 0, 0, 0};
        assert(opd2404_pogo_palm_note_keys(&tr, rep) == false);
        opd2404_pogo_palm_note_keys(&tr, release);
    }

    /* 6. 打字前已开始的触控板拖拽绝不被中途打断 */
    st.suppressing_touch = false;
    assert(opd2404_pogo_palm_should_suppress(&st, true, 1u, 0u, t_type + 20ULL, t_type, 300u) == false);
    assert(st.suppressing_touch == false);

    /* 7. 窗口内主动按下物理机械开关（next_button != 0）立刻破除抑制 */
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 0u, t_type + 20ULL, t_type, 300u) == true);
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 1u, t_type + 40ULL, t_type, 300u) == false);
    assert(st.suppressing_touch == false);

    /* 8. window_ms == 0 完全关闭防误触 */
    st.suppressing_touch = true;
    assert(opd2404_pogo_palm_should_suppress(&st, false, 1u, 0u, t_type + 10ULL, t_type, 0u) == false);
    assert(st.suppressing_touch == false);
    return 0;
}
'''


class PogoPalmRejectionTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_palm_policy_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "palm.c"
            exe = Path(tmp) / "palm"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_palm_policy_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "palm.cpp"
            exe = Path(tmp) / "palm_cpp"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_wiring_and_lf_contracts(self):
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        for token in (
            '#include "PadPogoPalmPolicy.h"',
            "opd2404_pogo_palm_note_keys",
            "noteTypingReport(",
            "opd2404_pogo_get_palm_ms",
            "opd2404_pogo_set_palm_ms",
            "opd2404_pogo_last_typing_ms",
        ):
            self.assertIn(token, hid)

        tp = (ROOT / "package/PadPogoTrackpad.inc").read_text(encoding="utf-8")
        for token in (
            '#include "PadPogoPalmPolicy.h"',
            "opd2404_pogo_palm_should_suppress",
            "padPalmSuppressed",
            "palmState",
        ):
            self.assertIn(token, tp)

        uart = (ROOT / "package/PadPogoUart.inc").read_text(encoding="utf-8")
        self.assertIn("padPalmSuppressed", uart)

        trans = (ROOT / "package/PadTouchTransport.cpp").read_text(encoding="utf-8")
        self.assertIn("palm_suppressed=%u palm_ms=%d", trans)

        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("SYSCTL_PROC(_hw, OID_AUTO, opd2404_pogo_palm_ms,", ks)

        diag = (ROOT / "userland/pad-companion/pad-diag.sh").read_text(encoding="utf-8")
        self.assertIn("hw.opd2404_pogo_palm_ms", diag)
        self.assertIn('"pogo_palm_ms":', diag)

        for rel in (
            "package/PadPogoPalmPolicy.h",
            "package/PadPogoHid.inc",
            "package/PadPogoTrackpad.inc",
            "package/PadPogoUart.inc",
            "package/PadTouchTransport.cpp",
            "package/KernelSupport.c",
            "userland/pad-companion/pad-diag.sh",
            "tests/test_pogo_palm_rejection.py",
        ):
            self.assertNotIn(b"\r\n", (ROOT / rel).read_bytes(), f"{rel} 不得包含 CRLF")


if __name__ == "__main__":
    unittest.main()
