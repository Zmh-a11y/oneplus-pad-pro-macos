# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.65-beta.1 Track 2 蓝牙（A2DP/HFP mSBC/AirDrop BLE/IBS）与音频（双设备解耦/17 节点音量曲线）回归测试。"""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

CC = next((shutil.which(n) for n in ("clang", "gcc", "cc") if shutil.which(n)), None)
CXX = next((shutil.which(n) for n in ("clang++", "g++", "c++") if shutil.which(n)), None)


def _verify_unified_diff_hunks(patch_path: Path) -> None:
    lines = patch_path.read_text(encoding="utf-8").splitlines()
    i = 0
    hunks = 0
    while i < len(lines):
        m = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", lines[i])
        if m:
            hunks += 1
            old_exp, new_exp = int(m.group(2)), int(m.group(4))
            old_c = new_c = 0
            j = i + 1
            while j < len(lines) and not lines[j].startswith(("@@ ", "diff --git ", "--- ", "+++ ")):
                c = lines[j][:1]
                if c == " ":
                    old_c += 1
                    new_c += 1
                elif c == "-":
                    old_c += 1
                elif c == "+":
                    new_c += 1
                j += 1
            assert old_c == old_exp and new_c == new_exp, (
                f"{patch_path.name} hunk at line {i + 1}: expected -{old_exp}/+{new_exp}, got -{old_c}/+{new_c}"
            )
            i = j
        else:
            i += 1
    assert hunks > 0, f"{patch_path.name} has no unified diff hunks"


class Track2BtAudioTests(unittest.TestCase):
    @unittest.skipUnless(CC and CXX, "需要 C11 与 C++17 编译器")
    def test_track2_headers_c11_and_cpp17_zero_warnings(self):
        src = (
            '#include "package/PadBluetoothProto.h"\n'
            '#include "package/PadAudioVolume.h"\n'
            "int main(void) { return 0; }\n"
        )
        for comp, std, lang, extra in (
            (CC, "-std=c11", "c", ()),
            (CXX, "-std=c++17", "c++", ()),
            (CC, "-std=c11", "c", ("-DKERNEL",)),
            (CXX, "-std=c++17", "c++", ("-DKERNEL",)),
        ):
            subprocess.run(
                [comp, std, "-Wall", "-Wextra", "-Werror", "-fsyntax-only",
                 "-I", str(ROOT), *extra, "-x", lang, "-"],
                input=src, text=True, check=True,
            )

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_cpp17_pad_bt_proto_full_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pad_bt_proto_test"
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                 "-I", str(ROOT / "package"), str(ROOT / "tests/pad_bt_proto_test.cpp"),
                 "-o", str(exe)],
                check=True,
            )
            out = subprocess.check_output([str(exe)], text=True, timeout=10)
            self.assertIn("pad_bt_proto_test: ALL PASSED", out)

    @unittest.skipUnless(CC and CXX, "需要 C11 与 C++17 编译器")
    def test_cpp17_pad_audio_volume_and_dsp_curve(self):
        with tempfile.TemporaryDirectory() as tmp:
            dsp_obj = Path(tmp) / "PadAudioDsp.o"
            exe = Path(tmp) / ("pad_audio_volume_hal_test.exe" if sys.platform == "win32" else "pad_audio_volume_hal_test")
            # The Windows CRT already supplies math functions. MSVC has no m.lib.
            math_lib = [] if sys.platform == "win32" else ["-lm"]
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-DKERNEL",
                 "-I", str(ROOT / "package"), "-c", str(ROOT / "package/PadAudioDsp.c"),
                 "-o", str(dsp_obj)],
                check=True,
            )
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                 "-I", str(ROOT / "package"), str(ROOT / "tests/pad_audio_volume_hal_test.cpp"),
                 str(dsp_obj), *math_lib, "-o", str(exe)],
                check=True,
            )
            out = subprocess.check_output([str(exe)], text=True, timeout=10)
            self.assertIn("pad_audio_volume_hal_test: ALL PASSED", out)

    def test_qbt_tty_patch_no_eio_and_fifo_32kb_helper(self):
        patch_path = ROOT / "patches/bluetooth/qbt_tty.patch"
        _verify_unified_diff_hunks(patch_path)
        text = patch_path.read_text(encoding="utf-8")
        self.assertIn("-        if(!error && n>BT_TTY_FIFO-bt_tty.tx_len) error=EIO;", text)
        self.assertIn("while (!error && n > BT_TTY_FIFO - bt_tty.tx_len)", text)
        self.assertIn('msleep(&bt_tty.tx_len, &bt_tty_lock, PZERO | PCATCH,', text)
        self.assertIn("(wait_err == EWOULDBLOCK) ? EAGAIN : wait_err", text)

        import build_pad_bluetooth as bpb

        upgraded = bpb.ensure_tty_fifo_capacity("#define BT_TTY_FIFO 8192\nint x;\n")
        self.assertIn("#define BT_TTY_FIFO 32768u", upgraded)
        kept = bpb.ensure_tty_fifo_capacity("#define BT_TTY_FIFO 65536u\n")
        self.assertIn("#define BT_TTY_FIFO 65536u", kept)
        core_up, info = bpb.ensure_qbt_core_capacity("#define QBT_H4_MAX_FRAME 2048\ncase 3: break;\n")
        self.assertIn("#define QBT_H4_MAX_FRAME 4400u", core_up)
        self.assertEqual(info["upgraded_macros"], 1)
        self.assertEqual(info["has_sco_h4_type"], 1)

    def test_bluetooth_hardware_redlines_and_transport_encoding_and_vmm_hide(self):
        bt = (ROOT / "package/PadBluetooth.cpp").read_text(encoding="utf-8")
        # 严格校验 WCN7850 硬件寄存器与总线红线未被篡改
        self.assertIn("constexpr unsigned irq = 493, rcg = 0x1e760;", bt)
        self.assertIn("map(0x898000,0x4000)", bt)
        self.assertIn("qbt_boot(controller,3000000,address)", bt)
        self.assertIn("write(pins,17*4096+4,2);", bt)
        self.assertIn("vscShim.tick(nowMs)", bt)
        self.assertNotIn("clockControl(nullptr, false)", bt)
        self.assertIn("vscShim.popInternalCmd(nowMs", bt)
        self.assertIn("sco_enh=%u sco_wbs=%u madv_tx=%u rlist_ok=%u ibs_slp=%u", bt)

        dts = (ROOT / "dts/opd2404.dts").read_text(encoding="utf-8")
        self.assertIn("transport-encoding = <3>;", dts)
        payload = (ROOT / "scripts/build_pad_storage_payload.py").read_text(encoding="utf-8")
        self.assertIn("if bluetooth_ready and bluetooth_encoding is None:\n        bluetooth_encoding = 3", payload)

        vmm_patch = ROOT / "patches/xnu/upstream-macos-vmm-present-proc-filter.patch"
        _verify_unified_diff_hunks(vmm_patch)
        active_vmm_patch = ROOT / "patches/xnu/opd2404-vmm-hide-apple-bt-airdrop.patch"
        _verify_unified_diff_hunks(active_vmm_patch)
        xnu_series = (ROOT / "patches/xnu/series").read_text(encoding="utf-8").splitlines()
        self.assertIn("opd2404-vmm-hide-apple-bt-airdrop.patch", xnu_series)
        vmm_txt = vmm_patch.read_text(encoding="utf-8")
        active_vmm_txt = active_vmm_patch.read_text(encoding="utf-8")
        for proc in (
            "bluetoothd", "BlueTool", "bluetoothaudiod", "coreaudiod",
            "audiomxd", "audioaccessoryd", "avconferenced", "callservicesd",
            "ControlCenter", "sharingd", "rapportd", "wifip2pd",
            "AirPlayXPCHelper", "AirPlayUIAgent",
        ):
            self.assertIn(proc, vmm_txt)
            self.assertIn(proc, active_vmm_txt)

        # 确认板级 NVM 护栏未被触动
        dev_fw = (ROOT / "installer/device_firmware.py").read_text(encoding="utf-8")
        self.assertIn("def _select_bluetooth_nvm(", dev_fw)

    def test_audio_dual_device_decoupling_and_hardware_chain_preserved(self):
        abi = (ROOT / "package/PadAudioAbi.h").read_text(encoding="utf-8")
        self.assertIn("PadAudioClkMic     = 3,", abi)
        self.assertIn("PadAudioClkCount   = 4,", abi)
        self.assertIn("#define PAD_AUDIO_MIN_DB (-72.0f)", abi)

        audio = (ROOT / "package/PadAudio.cpp").read_text(encoding="utf-8")
        # 严格校验 6xAW88261 与 WCD939x 硬件链路完整保留
        self.assertIn("kWcdResetPin = 107u", audio)
        self.assertIn("PAD_AW_AMPS", audio)
        self.assertIn("uint64_t micFramesNow()", audio)
        self.assertIn("audioRefStart(1u, ShengAudioInputRunning, true, PadAudioClkMic);", audio)
        self.assertIn("onOutputDmaTick(PadAudioClkMic, gAudio.capPos, rxHost);", audio)

        hal = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("kMicDevice    = 19,", hal)
        self.assertIn('#define kMicDeviceUID "OPD2404BuiltInMicDevice"', hal)
        self.assertIn('"OnePlus Pad Pro Microphone"', hal)
        self.assertIn('"OnePlus Pad Pro Speakers"', hal)
        self.assertIn('#include "PadAudioVolume.h"', hal)
        self.assertIn("pad_audio_vol_scalar_to_db", hal)
        self.assertIn("pad_audio_vol_db_to_scalar", hal)
        self.assertIn("const AudioObjectID rel[2] = { kDevice, kMicDevice };", hal)


if __name__ == "__main__":
    unittest.main()
