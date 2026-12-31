# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.82 兄弟项目借鉴与隐藏缺口补全验证：外设电池屏蔽、磁吸键盘0%过滤与按键映射、音频音量持久化与30Hz活跃渲染豁免。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from installer import tablet_setup

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)


AUDIO_STATE_HARNESS = r"""
#undef NDEBUG
#include <assert.h>
#include <math.h>
#include <stdint.h>
#include <string.h>
#include "package/PadAudioVolume.h"

int main(void) {
    /* 1. 正常状态往返编解码 */
    PadAudioPersistedState in = { 0.375f, 0.900f, 0.800f, 1u };
    uint8_t buf[PAD_AUDIO_STATE_BYTES];
    pad_audio_state_encode(&in, buf);

    PadAudioPersistedState out = { 0.0f, 0.0f, 0.0f, 0u };
    assert(pad_audio_state_decode(buf, PAD_AUDIO_STATE_BYTES, &out));
    assert(fabsf(out.volume - 0.375f) < 0.0011f);
    assert(fabsf(out.volume_l - 0.900f) < 0.0011f);
    assert(fabsf(out.volume_r - 0.800f) < 0.0011f);
    assert(out.mute == 1u);

    /* 2. NaN / 越界浮点输入安全钳制 */
    PadAudioPersistedState weird = { NAN, -0.5f, 2.5f, 7u };
    pad_audio_state_encode(&weird, buf);
    assert(pad_audio_state_decode(buf, PAD_AUDIO_STATE_BYTES, &out));
    assert(fabsf(out.volume - 1.0f) < 0.0001f);
    assert(fabsf(out.volume_l - 0.0f) < 0.0001f);
    assert(fabsf(out.volume_r - 1.0f) < 0.0001f);
    assert(out.mute == 1u);

    /* 3. 长度错误、魔数篡改、高位字段（mute/volume_l）篡改、校验和损坏均严格拒绝 */
    assert(!pad_audio_state_decode(buf, PAD_AUDIO_STATE_BYTES - 1u, &out));
    uint8_t bad[PAD_AUDIO_STATE_BYTES];
    memcpy(bad, buf, sizeof(bad));
    bad[0] ^= 0x01u;
    assert(!pad_audio_state_decode(bad, sizeof(bad), &out));
    /* 翻转 mute 位（w1 高 16 位 byte 6）必须被折叠校验和拦截 */
    memcpy(bad, buf, sizeof(bad));
    bad[6] ^= 0x01u;
    assert(!pad_audio_state_decode(bad, sizeof(bad), &out));
    /* 翻转 volume_l 位（w2 高 16 位 byte 10）必须被折叠校验和拦截 */
    memcpy(bad, buf, sizeof(bad));
    bad[10] ^= 0x01u;
    assert(!pad_audio_state_decode(bad, sizeof(bad), &out));
    memcpy(bad, buf, sizeof(bad));
    bad[15] ^= 0x80u;
    assert(!pad_audio_state_decode(bad, sizeof(bad), &out));
    /* 伪造越界音量千分比 1001（并同步改折叠校验和）仍应拒绝 */
    memcpy(bad, buf, sizeof(bad));
    uint32_t w0 = PAD_AUDIO_STATE_MAGIC;
    uint32_t w1 = PAD_AUDIO_STATE_VERSION;
    uint32_t w2 = 1001u | (1000u << 16);
    uint32_t vr = 1000u;
    uint32_t acc = w0 ^ w1 ^ w2 ^ vr;
    uint32_t chk = (acc ^ (acc >> 16)) & 0xffffu;
    uint32_t w3 = vr | (chk << 16);
    uint32_t words[4] = { w0, w1, w2, w3 };
    for (unsigned i = 0; i < 4u; ++i) {
        bad[i * 4u + 0u] = (uint8_t)(words[i] & 0xffu);
        bad[i * 4u + 1u] = (uint8_t)((words[i] >> 8) & 0xffu);
        bad[i * 4u + 2u] = (uint8_t)((words[i] >> 16) & 0xffu);
        bad[i * 4u + 3u] = (uint8_t)((words[i] >> 24) & 0xffu);
    }
    assert(!pad_audio_state_decode(bad, sizeof(bad), &out));
    return 0;
}
"""


class V0682SiblingGapsTests(unittest.TestCase):
    def test_power_supply_probe_skips_device_scoped_peripherals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 模拟蓝牙外设低电（5%）排在系统电池前面：必须被 scope=Device 跳过
            peri = root / "aaa-bt-stylus"
            peri.mkdir()
            (peri / "type").write_text("Battery\n", encoding="utf-8")
            (peri / "scope").write_text("Device\n", encoding="utf-8")
            (peri / "capacity").write_text("5\n", encoding="utf-8")
            (peri / "status").write_text("Discharging\n", encoding="utf-8")

            sys_bat = root / "qcom-battmgr-bat"
            sys_bat.mkdir()
            (sys_bat / "type").write_text("Battery\n", encoding="utf-8")
            (sys_bat / "scope").write_text("System\n", encoding="utf-8")
            (sys_bat / "capacity").write_text("82\n", encoding="utf-8")
            (sys_bat / "status").write_text("Discharging\n", encoding="utf-8")

            # 外设 USB 节点（scope=Device, online=1）也不得误判平板正在充电
            peri_usb = root / "bbb-dock-usb"
            peri_usb.mkdir()
            (peri_usb / "type").write_text("USB\n", encoding="utf-8")
            (peri_usb / "scope").write_text("Device\n", encoding="utf-8")
            (peri_usb / "online").write_text("1\n", encoding="utf-8")

            pct, chg = tablet_setup._probe_power_supply(root)
            self.assertEqual(pct, 82)
            self.assertFalse(chg)

            # 仅有外设电池时绝不把外设 5% 误报为平板电量
            (sys_bat / "capacity").unlink()
            (sys_bat / "type").unlink()
            pct_only_peri, chg_only_peri = tablet_setup._probe_power_supply(root)
            self.assertIsNone(pct_only_peri)
            self.assertFalse(chg_only_peri)

    @unittest.skipUnless(CC and CXX, "需要 C11 与 C++17 编译器")
    def test_audio_state_persistence_codec_c11_and_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            for comp, std, lang in ((CC, "-std=c11", "c"), (CXX, "-std=c++17", "c++")):
                exe = Path(tmp) / f"audio_state_{lang}"
                subprocess.run(
                    [comp, std, "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                     "-x", lang, "-", "-lm", "-o", str(exe)],
                    input=AUDIO_STATE_HARNESS,
                    text=True,
                    check=True,
                )
                subprocess.run([str(exe)], check=True)

    def test_pogo_display_audio_and_version_contracts(self):
        uart = (ROOT / "package/PadPogoUart.inc").read_text(encoding="utf-8")
        self.assertIn("case 0x35: remapped = 0x29;", uart)
        self.assertIn("if (pktLevel >= 1 && pktLevel <= 100)", uart)
        self.assertIn("rx.frame[7] >= 1 && rx.frame[7] <= 100", uart)

        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        self.assertIn("case 0x35: return 0x29;", hid)
        self.assertIn("if (!service || level == 0 || level > 100) return;", hid)
        self.assertIn("const bool isFull = (chargeState == 2u);", hid)
        self.assertIn("const bool isCharging = !isFull && ((chargeState == 3u) || (chargeCurrentMa > 0));", hid)

        coverd = (ROOT / "package/coverd/unixnu-coverd.c").read_text(encoding="utf-8")
        self.assertIn('CFSTR("IsCharging")', coverd)
        self.assertIn('CFSTR("FullyCharged")', coverd)
        self.assertIn("wi.charge_state == 3", coverd)

        scanout = (ROOT / "package/PadDpuScanout.inc").read_text(encoding="utf-8")
        self.assertIn("__atomic_load_n(&opd2404_gpu_busy_pct, __ATOMIC_RELAXED) >= 35u", scanout)
        self.assertIn("bool rateFallback120 = false;", scanout)
        self.assertIn("padUpdateRefresh(mode->hz, rateFallback120);", scanout)

        hal = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("loadPersistedSpeakerState(&saved)", hal)
        self.assertIn("persistSpeakerState(&snap, gen)", hal)
        self.assertIn("if (isnan(v)) return kAudioHardwareIllegalOperationError;", hal)
        self.assertIn("CopyFromStorage", hal)
        self.assertIn("WriteToStorage", hal)

        ver_parts = tuple(int(p) for p in (ROOT / "VERSION").read_text(encoding="utf-8").strip().split("-")[0].split("."))
        self.assertGreaterEqual(ver_parts, (0, 6, 82))
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## v0.6.82", changelog)


if __name__ == "__main__":
    unittest.main()
