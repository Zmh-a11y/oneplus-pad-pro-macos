# SPDX-License-Identifier: BSD-2-Clause-Patent
"""裸机首启账户、屏幕键盘策略、签名插件及触控确认页。"""

import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import zlib

from installer import assemble, macos_seed as seed
from installer.wizard_controller import WizardController
from scripts import build_pad_boot_switch as switch, build_pad_companion as companion, build_pad_osk as osk, pad_install
from scripts.stage_pad_dualmode import stage_osk_into_addon
from tests.synthetic_fixtures import make_minimal_arm64_macho
from tests.test_boot_handoff_policy import signed_fixture

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
FLAGS = ["-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]

POLICY = r"""
#undef NDEBUG
#include <assert.h>
#include "userland/osk/OskPolicy.h"

static PadOskPolicy policy;

static void expect(unsigned cover, unsigned ext, bool visible, bool control,
                   enum PadOskAction action, const char *reason) {
    PadOskDecision d = opd2404_osk_evaluate(&policy, cover, ext, visible, control);
    assert(d.hasKeyboard == (cover || ext));
    assert(d.action == action && !strcmp(d.reason, reason));
    assert(policy.coverCount == cover && policy.externalCount == ext);
}

static bool cover(const char *transport) {
    assert(!opd2404_osk_is_external_keyboard("PadPogoKeyboard", false, 0x22d9, 0x3869,
                                             transport, 1, 6));
    return opd2404_osk_is_cover_keyboard("PadPogoKeyboard", 0x22d9, 0x3869, true, true);
}

int main(void) {
    opd2404_osk_init(&policy);
    expect(0, 0, false, false, PAD_OSK_SHOW, "startup-no-keyboard");
    expect(0, 0, true, false, PAD_OSK_NONE, "unchanged");
    expect(0, 0, false, false, PAD_OSK_SHOW, "closed-without-keyboard");
    expect(cover("Serial"), 0, true, false, PAD_OSK_HIDE, "keyboard-present");
    expect(1, 0, true, false, PAD_OSK_NONE, "unchanged");
    assert(!opd2404_osk_is_cover_keyboard("PadPogoKeyboard", 0, 0, true, false));
    assert(opd2404_osk_is_cover_keyboard(NULL, 0x22d9, 0x3869, false, false));
    assert(opd2404_osk_is_cover_keyboard("PadPogoKeyboard", 0, 0, false, false));
    expect(0, 0, false, false, PAD_OSK_SHOW, "keyboard-removed");
    /* 下一次采样模拟一秒后 unixnu-coverd 接管蓝牙键盘。 */
    expect(cover("Bluetooth"), 0, true, false, PAD_OSK_HIDE, "keyboard-present");
    const char *transports[] = {"Bluetooth", "USB"};
    for (unsigned i = 0; i < 2; ++i) {
        expect(0, 0, false, false, PAD_OSK_SHOW, "keyboard-removed");
        bool ext = opd2404_osk_is_external_keyboard("Keyboard", false, 7, 8, transports[i], 1, 6);
        expect(0, ext, true, false, PAD_OSK_HIDE, "keyboard-present");
    }
    assert(!opd2404_osk_is_external_keyboard("Stylus", false, 0, 0, "Bluetooth", 13, 2));
    assert(!opd2404_osk_is_external_keyboard("Mouse", false, 0, 0, "Bluetooth", 1, 2));
    assert(!opd2404_osk_is_external_keyboard("PadPogoTrackpadHid", true, 0x05ac, 2, "Serial", 1, 2));
    assert(!opd2404_osk_is_external_keyboard("Keyboard", true, 0, 0, "USB", 1, 6));
    assert(!opd2404_osk_is_external_keyboard(NULL, false, 0, 0, "Virtual", 1, 6));
    expect(0, 0, false, true, PAD_OSK_NONE, "switch-control-active");
    expect(1, 0, true, true, PAD_OSK_NONE, "switch-control-active");
    opd2404_osk_init(&policy);
    expect(0, 0, true, false, PAD_OSK_NONE, "startup-already-shown");
    expect(1, 0, false, false, PAD_OSK_NONE, "already-hidden");
    expect(0, 0, true, false, PAD_OSK_NONE, "already-shown");
    opd2404_osk_init(&policy);
    expect(1, 0, false, false, PAD_OSK_NONE, "startup-already-hidden");
    opd2404_osk_init(&policy);
    expect(0, 1, true, false, PAD_OSK_HIDE, "startup-keyboard-present");
    return 0;
}
"""


def signed_package(module, folder):
    """用真实 CodeDirectory 和分页摘要构造可由生产校验器验证的最小签名包。"""
    if module.IDENT == companion.IDENT:
        path = folder / module.BINARY
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(make_minimal_arm64_macho())
        binary = switch.resign_macho_adhoc(path, module.IDENT)
        cdhash = switch.verify_macho_cdhash(binary, module.IDENT, require_execseg=True)["cdhash"]
    else:
        with patch.object(switch, "IDENT", module.IDENT):
            marker = b"opd2404-wifi-v3-service-r2" if module.IDENT == "org.opd2404.wifi-service" else b""
            binary, cdhash = signed_fixture(marker)
    files = {module.BINARY: binary}
    if module.IDENT == companion.IDENT:
        import zipfile
        ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        upd_buf = io.BytesIO()
        upd_buf.write(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(upd_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("__main__.py", b"print('ok')\n")
            zf.writestr("VERSION", (ver + "\n").encode("utf-8"))
        files["bin/pad-update"] = upd_buf.getvalue()
    if hasattr(module, "RESOURCES"):
        for rel in module.RESOURCES:
            files[rel] = module.SRC.with_name(Path(rel).name).read_bytes()
    else:
        files[module.PLIST] = module.SRC.with_name(Path(module.PLIST).name).read_bytes()
        if hasattr(module, "BOOTD"):
            files[module.BOOTD] = module.SRC.with_name(Path(module.BOOTD).name).read_bytes()
    digests = {}
    for name, data in files.items():
        dest = folder / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if name == module.BINARY or name == "bin/pad-update":
            dest.chmod(0o755)
        digests[name] = hashlib.sha256(data).hexdigest()
    report = dict(built=True, files=digests, cdhash=cdhash, sha256=digests[module.BINARY])
    (folder / "report.json").write_text(json.dumps(report), encoding="utf-8")
    return cdhash


class TabletTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def compile(self, source):
        exe = self.root / ("test.exe" if os.name == "nt" else "test")
        subprocess.run([CC, *FLAGS, "-I", ROOT, source, "-o", exe], check=True)
        return exe

    @unittest.skipUnless(CC, "需要 C11 编译器")
    def test_policy(self):
        source = self.root / "policy.c"
        source.write_text(POLICY, encoding="utf-8")
        subprocess.run([self.compile(source)], check=True)

    def test_agent_and_sync(self):
        header = osk.SRC.with_name("OskPolicy.h").read_text(encoding="utf-8")
        agent = osk.SRC.read_text(encoding="utf-8")
        for symbol in ("opd2404_osk_evaluate", "opd2404_osk_is_cover_keyboard",
                       "opd2404_osk_is_external_keyboard", "opd2404_osk_init",
                       "opd2404_osk_dual_target"):
            self.assertIn(symbol, header)
        for symbol in ("opd2404_osk_dual_target", "opd2404_osk_is_cover_keyboard",
                       "opd2404_osk_is_external_keyboard_ex"):
            self.assertIn(symbol, agent)
        for token in ("0x22d9", "0x3869", "PadPogoKeyboard", "Virtual", "closed-without-keyboard"):
            self.assertIn(token, header)
        for symbol in ("UAVirtualKeyboardIsEnabled", "UAVirtualKeyboardSetEnabled",
                       "UASwitchControlIsEnabled", "opd2404-keyboard-attached"):
            self.assertIn(symbol, agent)
        def xml(name):
            return plistlib.loads(osk.SRC.with_name(name).read_bytes(), fmt=plistlib.FMT_XML)
        spec = xml("org.opd2404.osk.plist")
        self.assertEqual(spec["ProgramArguments"], ["/private/var/ngpu/bin/pad-osk"])
        self.assertCountEqual(spec["LimitLoadToSessionType"], ["LoginWindow", "Aqua"])
        self.assertTrue(spec["RunAtLoad"])
        self.assertIs(xml("entitlements.plist")["com.apple.private.accessibility.visuals"], True)
        daemon = switch.SRC.read_text(encoding="utf-8")
        self.assertIn("/Library/LaunchAgents/org.opd2404.osk.plist", daemon)
        self.assertIn('sync_agent("/private/var/ngpu" OSK_AGENT, OSK_AGENT)', daemon)
        self.assertIn("bootstrap_agent(domain, OSK_AGENT)", daemon)
        self.assertIn("/" + companion.PLIST, daemon)
        self.assertIn("/private/var/ngpu/" + companion.BINARY, daemon)
        self.assertIn("refresh_companion(domain, uid)", daemon)
        startup = daemon.split("static int run_daemon(void)", 1)[1].split("for (;;)", 1)[0]
        self.assertIn("remove_legacy_companion();", startup)

    def test_defaults_and_password(self):
        self.assertEqual(seed.normalize_settings(), dict(user="pad", password="oneplus", auto_login=True,
                         accessibility_keyboard=True, skip_setup=True, language="zh-Hans", locale="zh_CN",
                         time_zone="Asia/Shanghai"))
        for bad in ({"user": "../pad"}, {"user": "Bad Name"}, {"user": "0"}, {"password": ""},
                    {"password": "abc\0def"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                seed.normalize_settings(bad)
        key = bytes.fromhex("7d895223d2bcddeaa3b91f")
        for password in ("oneplus", "01234567890", "平板密码-0123456789"):
            encoded = seed.encode_kcpassword(password)
            self.assertEqual(len(encoded) % 12, 0)
            decoded = bytes(b ^ key[i % len(key)] for i, b in enumerate(encoded))
            self.assertEqual(decoded, (password.encode() + b"\0").ljust(len(encoded), b"\0"))

    def test_seed_mounted_data(self):
        system = self.root / "OS"
        template = system / "System/Library/Templates/Data"
        (template / "Library/User Template/Non_localized/Desktop").mkdir(parents=True)
        for name, obj in ((seed.STAFF, {"users": ["root"]}), (seed.ADMIN, {"users": ["root"]}),
                          (seed.LOGIN, {"autoLoginUser": "old"})):
            path = template / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps(obj))
        (template / "private/etc").mkdir(parents=True)
        (template / "private/etc/kcpassword").write_bytes(b"old")
        for auto in (True, False):
            with self.subTest(auto=auto):
                data = self.root / str(auto)
                seed.seed_mounted_data(data, system, None if auto else {"auto_login": False},
                                       apply_ownership=False)
                def read(rel):
                    return plistlib.loads((data / rel).read_bytes())
                user = read("private/var/db/dslocal/nodes/Default/users/pad.plist")
                self.assertEqual(user["uid"], ["501"])
                self.assertIn(";DisabledTags;SecureToken", user["authentication_authority"])
                shadow = plistlib.loads(user["ShadowHashData"][0])["SALTED-SHA512-PBKDF2"]
                self.assertEqual(shadow["iterations"], 100000)
                self.assertEqual(shadow["entropy"], hashlib.pbkdf2_hmac(
                    "sha512", b"oneplus", shadow["salt"], 100000, 128))
                for group in (seed.STAFF, seed.ADMIN):
                    self.assertCountEqual(read(group)["users"], ["pad", "root"])
                    self.assertIn(user["generateduid"][0], read(group)["groupmembers"])
                for path in ("private/var/db/.AppleSetupDone", "Users/pad/.skipbuddy", "Users/pad/Desktop"):
                    self.assertTrue((data / path).exists())
                self.assertIn("AppleID", read(seed.SETUP)["SkipSetupItems"])
                self.assertEqual(read(seed.GLOBAL)["AppleLocale"], "zh_CN")
                enabled = read("Users/pad/" + seed.HITOOLBOX)["AppleEnabledInputSources"]
                self.assertIn("com.apple.inputmethod.SCIM.ITABC", [v.get("Input Mode") for v in enabled])
                self.assertIn("ABC", [v.get("KeyboardLayout Name") for v in enabled])
                self.assertEqual(read(seed.KEYBOARD_TYPE)["keyboardtype"]["14441-8921-0"], 40)
                for service in ("watchdogd", "mobileactivationd", "prngseedd", "security.xprotectd",
                                "endpointsecurity.endpointsecurityd", "modelcatalogd"):
                    self.assertIs(read(seed.DISABLED)["com.apple." + service], True)
                self.assertIs(read(seed.DISABLED_USER)["com.apple.ModelCatalogAgent"], True)
                login = read(seed.LOGIN)
                self.assertIs(login["accessibilitySettings"]["virtualKeyboardOnOff"], True)
                self.assertEqual(login["accessibilitySettings"]["AssistiveControlType"], 2)
                self.assertIs(read("Users/pad/" + seed.ACCESS)["virtualKeyboardOnOff"], True)
                kc = data / "private/etc/kcpassword"
                if auto:
                    self.assertEqual(login["autoLoginUser"], "pad")
                    self.assertEqual(kc.read_bytes(), seed.encode_kcpassword("oneplus"))
                else:
                    self.assertNotIn("autoLoginUser", login)
                    self.assertFalse(kc.exists())

    def test_osk_addon_and_trustcache(self):
        package = self.root / "userland/pad-osk"
        digest = signed_package(osk, package)
        files, hashes = {}, []
        for _ in range(2):
            stage_osk_into_addon(files, hashes, package, required=True)
        self.assertEqual(hashes, [digest])
        self.assertEqual(files[osk.BINARY][0], 0o755)
        (self.root / "userland/cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
        base = struct.pack("<I16sI", 2, bytes(16), 0)
        assemble._compose_components(dict.fromkeys(assemble.TRUST, base), self.root)
        cache = (self.root / "trustcache").read_bytes()
        count, _, _, _, offset = struct.unpack_from("<5I", cache)
        self.assertEqual(count, 4)
        self.assertEqual(cache[offset+24:offset+44].hex(), digest)
        addon = (self.root / "addon.bin").read_bytes()
        self.assertEqual(struct.unpack_from("<8sIIQ", addon), (b"NGPUADD2", 3, 0, len(addon)))
        at, actual = 24, {}
        for _ in range(3):
            n, mode, size, length = struct.unpack_from("<IIQQ", addon, at)
            at += 24
            name = addon[at:at+n-1].decode()
            at += n + (-n % 8)
            body = zlib.decompress(addon[at:at+length])
            self.assertEqual(len(body), size)
            actual[name] = mode, body
            at += length + (-length % 8)
        self.assertEqual(actual, {**files, "coreos/.opd2404-os-name": (0o644, b"1\n")})
        (package / osk.BINARY).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            stage_osk_into_addon({}, [], package, required=True)

    def test_account_edit_and_cli(self):
        out, execute = io.StringIO(), Mock()
        controller = WizardController(out, host_marker=self.root / "host", execute=execute,
                                      beat=Mock(), reboot=Mock())
        controller.action, controller.keep = "install", True
        controller.android, controller.macos = 64, 96
        controller.info = dict(serial="mock")
        controller.review()
        fields = dict(account_user="tester", account_password="edited", auto_login=0)
        controller.handle(dict(event="set_account", **fields))
        review = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual((review["screen"], review["account_user"], review["auto_login"]),
                         ("confirm", "tester", 0))
        self.assertNotIn("edited", out.getvalue())
        execute.assert_not_called()
        fields["account_password"] = "final-pass"
        controller.handle(dict(event="confirm", **fields))
        self.assertEqual(controller.screen, "done")
        params = execute.call_args.args[0]
        self.assertIs(params["auto_login"], False)
        args = pad_install.parser().parse_args(["bootstrap", "--account-user", "tester",
                                                "--account-password", "final-pass", "--no-auto-login"])
        self.assertEqual((args.account_user, args.account_password, not args.no_auto_login),
                         (params["account_user"], params["account_password"], params["auto_login"]))
        self.assertEqual({k: params[k] for k in fields}, fields)

    @unittest.skipUnless(CC, "需要 C11 编译器")
    def test_headless_confirm(self):
        exe = self.compile(ROOT / "boot/installer/ui/pad_installer_ui.c")
        events = [dict(screen="confirm", action="install", account_user="pad", auto_login=1)]
        events.extend(dict(tap_id=key) for key in ("field_user", "kb_bksp", "kb_done", "btn_autologin",
                                                   "btn_confirm"))
        events.extend([dict(shot="confirm.ppm"), dict(quit=True)])
        lines = "".join(json.dumps(row) + "\n" for row in events)
        result = subprocess.run([exe, "--headless", "1600", "1060"], cwd=self.root, input=lines,
                                encoding="utf-8", stdout=subprocess.PIPE, timeout=30, check=True)
        ready, *messages = map(json.loads, result.stdout.splitlines())
        self.assertEqual(ready["event"], "ready")
        self.assertEqual(messages, [
            dict(event="set_account", account_user="pa", account_password="oneplus", auto_login=1),
            dict(event="set_account", account_user="pa", account_password="oneplus", auto_login=0),
            dict(event="confirm", account_user="pa", account_password="oneplus", auto_login=0, language="zh-Hans"),
        ])
        pixels = (self.root / "confirm.ppm").read_bytes()
        self.assertTrue(pixels.startswith(b"P6\n1600 1060\n255\n"))
        self.assertEqual(len(pixels.split(b"\n", 3)[-1]), 1600 * 1060 * 3)


if __name__ == "__main__":
    unittest.main()
