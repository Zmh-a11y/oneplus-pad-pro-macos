# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.60 桌面真机六项修复与 macOS 热推/日志通道回归测试。"""

import hashlib
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zipimport
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from scripts import build_pad_boot_switch as switch
from scripts import build_pad_companion as companion
from scripts import pad_install
from tests.synthetic_fixtures import make_minimal_arm64_macho


class DesktopV0660FixesTests(unittest.TestCase):
    def test_caps_lock_keyboard_properties_and_uart_contract(self):
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        kb = hid[hid.index("class PadPogoKeyboard :"):hid.index("OSDefineMetaClassAndStructors(PadPogoKeyboard,")]
        self.assertNotIn("AppleVendorSupported", kb)
        self.assertIn('isWireless() ? "Bluetooth" : "Serial"', kb)
        self.assertIn('setProperty("CapsLockDelayOverride", 0ULL, 64);', kb)
        self.assertIn('setProperty("HIDDefaultBehavior", true);', kb)
        self.assertIn('0x09,0x02, 0x91,0x02', kb)  # LED Caps Lock, bit 1
        self.assertIn('setProperty("CaihongCapsLockIndicator", (data[2] & 1) != 0)', kb)
        uart = (ROOT / "package/PadPogoUart.inc").read_text(encoding="utf-8")
        self.assertIn("keys[slot] == 0x39", uart)
        self.assertIn("minCapsTicks = (timerHz * 95u) / 1000u", uart)
        self.assertIn("capsHoldDeadline = capsPressTicks + minCapsTicks", uart)
        self.assertIn("opd2404_pogo_peek_led(keyboard", uart)
        self.assertIn("uint8_t(targetCaps & 1u)", uart)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_caps_lock_dual_mode_reports(self):
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        kb = hid[hid.index("class PadPogoKeyboard :"):]
        # 模拟 HID 设备边界和定时器，直接运行两路按键处理及灯状态读写。
        handlers = [
            kb[kb.index("    int indicatorState"):kb.index("    bool attachTrackpad(")],
            kb[kb.index("    IOReturn getReport("):kb.index("    bool start(")],
            "};",
            hid[hid.index("static volatile int32_t gPogoMacMods"):hid.index('extern "C" bool opd2404_pogo_consumer(')],
            hid[hid.index("static bool wirelessBackAsEsc"):hid.index("static void pulseWirelessInputSourceSwitch(")],
        ]
        harness = r"""
#include <cassert>
#include <cstdint>
#include <cstring>
#include "package/PadPogoPalmPolicy.h"
static uint64_t mach_absolute_time(void) { return 1000000ULL; }
static void absolutetime_to_nanoseconds(uint64_t abstime, uint64_t *result) { *result = abstime; }
using IOReturn = int;
using IOHIDReportType = int;
using IOOptionBits = unsigned;
using IOByteCount = size_t;
enum { kIOReturnSuccess, kIOReturnError, kIOReturnUnsupported, kIOReturnBadArgument,
       kIOReturnNotReady, kIOReturnOffline, kIOReturnNoSpace, kIOReturnNoMemory, kIOHIDReportTypeOutput };
struct IOMemoryDescriptor {
    uint8_t bytes[2];
    size_t len;
    size_t getLength() { return len; }
    size_t readBytes(int, void *p, size_t n) { memcpy(p, bytes, n); return n; }
    size_t writeBytes(int, const void *p, size_t n) { memcpy(bytes, p, n); return n; }
};
struct OSObject {};
struct IOService : OSObject {
    virtual int getReport(IOMemoryDescriptor *, int, unsigned) = 0;
    virtual int setReport(IOMemoryDescriptor *, int, unsigned) = 0;
};
#define OSDynamicCast(T, p) static_cast<T *>(p)
struct IOWorkLoop {
    template<class F> int runAction(F f, OSObject *o, void *p, void *q = nullptr) {
        return f(o, p, q, nullptr, nullptr);
    }
} workLoop;
static bool pogoInputBlocked() { return false; }
struct IOTimerEventSource {
    int delay = 0;
    int setTimeoutMS(int ms) { delay = ms; return kIOReturnSuccess; }
    void cancelTimeout() { delay = 0; }
} timer;
static void IOLockLock(void *p) { assert(p); }
static void IOLockUnlock(void *p) { assert(p); }
void opd2404_pogo_wake_worker() __attribute__((weak));
static uint8_t last[9];
static int sends;
static bool pogoSubmit(IOService *, const uint8_t *p, size_t n) {
    assert(n == sizeof(last) && p[0] == 1 && p[1] == 0 && p[2] == 0);
    memcpy(last, p, n);
    ++sends;
    return true;
}
struct PadPogoKeyboard : IOService {
    IOWorkLoop *loop = &workLoop;
    void *serialLock = this, *engine = this;
    bool wireless = false, led = false;
    bool isWireless() const { return wireless; }
    bool setProperty(const char *key, bool value) {
        assert(wireless && !strcmp(key, "CaihongCapsLockTarget"));
        led = value;
        return true;
    }
""" + "\n".join(handlers) + r"""
int main() {
    PadPogoKeyboard wired, bt;
    bt.wireless = true;
    bt.serialLock = nullptr;
    bt.capsTimer = &timer;
    wirelessLastKeys[2] = 0x39;
    assert(opd2404_pogo_keys(&wired, wirelessLastKeys) && last[3] == 0x39);
    assert(submitWirelessMergedKeys(&bt) && last[3] == 0x39 && timer.delay == 95);
    wirelessLastKeys[2] = 0;
    assert(submitWirelessMergedKeys(&bt) && last[3] == 0x39);
    wirelessLastKeys[2] = 4; // 展宽期间其他按键照常通过，定时释放仅去掉 Caps Lock
    assert(submitWirelessMergedKeys(&bt) && last[3] == 4 && last[4] == 0x39);
    bt.capsTimeout(&bt, &timer);
    assert(last[3] == 4 && last[4] == 0);
    assert(!wirelessSearchHeld && !wirelessSearchCombo && wirelessSearchDownAbs == 0);
    wirelessLastKeys[2] = 0x39;
    assert(submitWirelessMergedKeys(&bt));
    bt.releaseWirelessKeys(true);
    assert(timer.delay == 0 && last[3] == 0);
    int before = sends;
    bt.capsTimeout(&bt, &timer);
    assert(sends == before);
    assert(submitWirelessMergedKeys(&bt));
    bt.capsTimeout(&bt, &timer); // 物理长按不提前松开
    assert(sends == before + 1 && last[3] == 0x39);
    wirelessLastKeys[2] = 0;
    assert(submitWirelessMergedKeys(&bt) && last[3] == 0);
    wirelessLastKeys[2] = 0x39;
    assert(submitWirelessMergedKeys(&bt));
    for (int i = 2; i < 8; ++i) wirelessLastKeys[i] = i + 2;
    assert(submitWirelessMergedKeys(&bt));
    assert(!memcmp(last + 1, wirelessLastKeys, 8)); // 满六键时不挤掉真实按键
    before = sends;
    bt.capsTimeout(&bt, &timer);
    assert(sends == before);
    IOMemoryDescriptor on{{1, 2}, 2}, off{{0, 0}, 1}, out{{}, 2};
    const int type = kIOHIDReportTypeOutput;
    assert(wired.setReport(&on, type, 1) == 0 && wired.ledReqSeq == 1 && wired.ledTargetCaps == 1);
    assert(wired.getReport(&out, type, 1) == kIOReturnNotReady);
    wired.indicatorState = 1;
    assert(wired.getReport(&out, type, 1) == 0 && out.bytes[1] == 2);
    assert(bt.getReport(&out, type, 1) == kIOReturnNotReady);
    assert(bt.setReport(&on, type, 1) == 0 && bt.led && !bt.ledReqSeq);
    assert(bt.getReport(&out, type, 1) == 0 && out.bytes[1] == 2);
    assert(bt.setReport(&off, type, 1) == 0 && !bt.led);
    assert(bt.getReport(&out, type, 1) == 0 && out.bytes[1] == 0);
    assert(bt.setReport(&on, type, 3) == kIOReturnUnsupported);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pogo_caps_lock"
            subprocess.run(
                ["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                 "-x", "c++", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_resign_macho_adhoc_v0x20400_execseg_and_der(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            bin_path = td / "sample"
            ent_path = td / "ent.plist"
            bin_path.write_bytes(make_minimal_arm64_macho())
            ent_path.write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<plist version="1.0"><dict><key>com.apple.security.get-task-allow</key><true/></dict></plist>'
            )
            info_plist = (
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<plist version="1.0"><dict><key>CFBundleIdentifier</key><string>org.opd2404.test</string></dict></plist>'
            )
            resigned = switch.resign_macho_adhoc(
                bin_path,
                "org.opd2404.test",
                entitlements_plist=ent_path,
                special_slots={1: hashlib.sha256(info_plist).digest()},
            )
            info = switch.verify_macho_cdhash(resigned, "org.opd2404.test", require_execseg=True)
            self.assertEqual(info["identifier"], "org.opd2404.test")
            self.assertGreaterEqual(info["version"], 0x20400)
            self.assertEqual(info["exec_seg_limit"], 0x4000)
            self.assertTrue(info["exec_seg_flags"] & 0x1)
            # 确认 SuperBlob 内含 DER entitlements (slot 7)
            sig_off = 0x4000
            smagic, _, scount = struct.unpack_from(">3I", resigned, sig_off)
            self.assertEqual(smagic, 0xFADE0CC0)
            slots = {struct.unpack_from(">2I", resigned, sig_off + 12 + i * 8)[0] for i in range(scount)}
            self.assertIn(0, slots)
            self.assertIn(5, slots)
            self.assertIn(7, slots)
            # 校验 CoreEntitlements DER 容器标签为 0xB0 且按原始键名 UTF-8 字节序排序
            der_check = switch.encode_der_entitlements({
                "com.apple.PairingManager.Read": True,
                "com.apple.PairingManager.HomeKit": True,
            })
            self.assertEqual(der_check[0], 0x70)
            self.assertIn(b"\x02\x01\x01\xb0", der_check)
            self.assertLess(
                der_check.index(b"com.apple.PairingManager.HomeKit"),
                der_check.index(b"com.apple.PairingManager.Read"),
            )
            # 校验 CodeResources rules2 不含旧版自定义 omit 规则且具备标准三条规则
            contents = td / "Sample.app/Contents"
            res_file = contents / "Resources/a.txt"
            res_file.parent.mkdir(parents=True, exist_ok=True)
            res_file.write_bytes(b"ok")
            seal_path = switch.write_bundle_code_resources(contents)
            seal_data = plistlib.loads(seal_path.read_bytes())
            rules2 = seal_data["rules2"]
            self.assertNotIn("^_CodeSignature/", rules2)
            self.assertIn("^[^/]+$", rules2)
            self.assertIn("^embedded\\.provisionprofile$", rules2)
            self.assertIn("^version\\.plist$", rules2)

    def test_pad_update_zipapp_uses_deflated_and_imports_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pad-update"
            companion.build_self_contained_pad_update(out)
            with zipfile.ZipFile(out, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("installer/macos_online_update.py", names)
                self.assertIn("installer/boot_guard.py", names)
                for zi in zf.infolist():
                    self.assertEqual(zi.compress_type, zipfile.ZIP_DEFLATED)
            importer = zipimport.zipimporter(str(out))
            self.assertIsNotNone(importer.find_spec("installer"))
            res = subprocess.run([sys.executable, str(out), "--help"], capture_output=True, text=True, check=True)
            self.assertIn("pad-update", res.stdout + res.stderr)

    def test_push_macos_dry_run_and_logs_macos_parser(self):
        p = pad_install.parser()
        args = p.parse_args(["push-macos", "--host", "192.168.1.99", "--payload-dir", str(ROOT), "--dry-run"])
        plan = pad_install.execute_push_macos(args)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["version"], "local-payload")

        log_args = p.parse_args(["logs-macos", "--host", "192.168.1.99", "--minutes", "5", "--lines", "80"])
        self.assertEqual(log_args.command, "logs-macos")
        self.assertEqual(log_args.host, "192.168.1.99")
        self.assertEqual(log_args.minutes, 5)
        self.assertEqual(log_args.lines, 80)

    def test_keystore_corecrypto_redirects_to_prelinked_kext(self):
        """确保 PadKeyStoreStandIn 的 ccrng/ccec 全部通过专用别名跳向预链接 com.apple.kec.corecrypto。"""
        ks = (ROOT / "package/keystore/PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        self.assertIn("PAD_KC_CRYPTO_SYM", ks)
        for sym in (
            "ccec_cp_256",
            "ccec_cp_384",
            "ccrng",
            "ccec_compact_generate_key",
            "ccec_x963_export",
            "ccec_x963_import_priv",
            "ccec_x963_import_pub",
            "ccec_compact_import_pub",
            "ccec_sign",
            "ccecdh_compute_shared_secret",
        ):
            self.assertIn(f'PAD_KC_CRYPTO_SYM("{sym}")', ks)

        builder = (ROOT / "scripts/build_pad_display.py").read_text(encoding="utf-8")
        self.assertIn("cc_aliased_bases", builder)
        self.assertIn("_opd2404_kc_", builder)
        self.assertIn("NativeKeyStoreEvents.late.o", builder)

    def test_osk_bluetooth_detach_manual_toggle_and_capslock_scim_migration(self):
        """校验脱离磁吸后蓝牙待机不抑制软键盘、手动唤起解锁，以及简体中文 Caps Lock 大小写偏好种子与一次性迁移。"""
        from installer import macos_seed
        import plistlib

        policy = (ROOT / "userland/osk/OskPolicy.h").read_text(encoding="utf-8")
        self.assertIn("opd2404_osk_cover_is_attached", policy)
        osk_src = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        self.assertIn("opd2404_osk_cover_is_attached", osk_src)
        self.assertIn("scheduleTouchKeyboardRetry", osk_src)
        self.assertIn("migrateCapsLockSwitchPreferenceOnce", osk_src)
        self.assertIn("TISRomanSwitchState", osk_src)
        self.assertIn("TISSetRomanSwitchState", osk_src)
        self.assertIn("TISIsRomanSwitchEnabled", osk_src)
        self.assertIn("UseCapsLockSwitchToRomanMode", osk_src)
        self.assertIn("CapsLockSwitchMigratedV2", osk_src)
        self.assertIn("UAVirtualKeyboardStartStopProcessesAsNeeded", osk_src)
        self.assertIn("NSWorkspaceScreensDidSleepNotification", osk_src)
        self.assertIn("NSWorkspaceScreensDidWakeNotification", osk_src)
        self.assertIn("NSWorkspaceSessionDidResignActiveNotification", osk_src)
        self.assertIn("readSessionLockState", osk_src)

        coverd_bt_src = (ROOT / "package/coverd/coverd_bt.m").read_text(encoding="utf-8")
        coverd_src = (ROOT / "package/coverd/unixnu-coverd.c").read_text(encoding="utf-8")
        self.assertIn("coverd_bt_set_caps_led", coverd_bt_src)
        self.assertIn("CaihongCapsLockTarget", coverd_src)
        self.assertIn("coverd_bt_set_caps_led", coverd_src)

        tk_src = (ROOT / "userland/osk/TouchKeyboard.m").read_text(encoding="utf-8")
        self.assertIn("choice == kNoChoice ? wantText : (choice == kRaise)", tk_src)
        self.assertNotIn("choice == kRaise && !inhibited", tk_src)

        bs_src = (ROOT / "userland/boot-switch/boot-switch.c").read_text(encoding="utf-8")
        self.assertIn("osk_loaded", bs_src)
        self.assertIn("org.opd2404.osk", bs_src)

        entries = {
            rel: blob
            for rel, blob, _mode, _uid, _gid in macos_seed.generate_seed_entries({"language": "zh-Hans"})
        }
        user_global = plistlib.loads(entries["Users/pad/Library/Preferences/.GlobalPreferences.plist"])
        self.assertEqual(user_global.get("TISRomanSwitchState"), 0)
        scim = plistlib.loads(entries["Users/pad/Library/Preferences/com.apple.inputmethod.SCIM.plist"])
        self.assertIs(scim.get("UseCapsLockSwitchToRomanMode"), False)

    def test_touch_keyboard_entitlements_and_macos27_login_state(self):
        osk_src = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        at_lw = osk_src[osk_src.index("static bool atLoginWindow(void)"):osk_src.index("static bool readSessionLockState(void)")]
        self.assertIn("geteuid() < 500", at_lw)
        self.assertIn("kCGSessionLoginDoneKey", at_lw)
        ent = plistlib.loads((ROOT / "userland/osk/touch-entitlements.plist").read_bytes())
        self.assertIs(ent.get("com.apple.developer.hid.virtual.device"), True)
        self.assertIs(ent.get("com.apple.hid.manager.user-access-device"), True)
        self.assertIs(ent.get("com.apple.private.hid.client.admin"), True)
        self.assertIs(ent.get("com.apple.private.hid.client.event-dispatch"), True)
        tcc = set(ent.get("com.apple.private.tcc.allow") or ())
        self.assertTrue({"kTCCServiceAccessibility", "kTCCServiceListenEvent", "kTCCServicePostEvent"} <= tcc)


if __name__ == "__main__":
    unittest.main()
