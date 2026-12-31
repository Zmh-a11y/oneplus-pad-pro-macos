# SPDX-License-Identifier: BSD-2-Clause-Patent
"""触控向导、启动切换及固件接线的主机端验证。"""

import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch
import zlib

from installer import assemble, f2fs_shrink, layout, tablet_server, tablet_setup, wizard_controller as wizard
from scripts import build_pad_boot_switch as switch, build_pad_companion as companion
from scripts import prepare_pad_firmware as firmware, stage_pad_dualmode as stage
from tests.synthetic_fixtures import make_minimal_arm64_macho
from tests.test_boot_handoff_policy import signed_fixture

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
FLAGS = ["-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]
SCAN = r"""BSS aa:aa:aa:aa:aa:aa(on wlan0)
    signal: -78.0 dBm
    SSID: Guest
BSS bb:bb:bb:bb:bb:bb(on wlan0)
    signal: -44.0 dBm
    SSID: Pad \xe6\xb5\x8b\xe8\xaf\x95
    RSN:
BSS cc:cc:cc:cc:cc:cc(on wlan0)
    signal: -95.0 dBm
    SSID: Guest
BSS dd:dd:dd:dd:dd:dd(on wlan0)
    signal: -104.5 dBm
    SSID: Far
    WPA:
"""


class TouchWizardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.marker = self.folder / "installer-host"
        self.info = dict(model="OPD2404", ram_gib=16, total_sectors=256 * layout.GIB // layout.SECTOR,
                         serial=self.folder.name, layout="stock", battery_percent=91, unlocked=True,
                         charging=False)
        self.volume = f2fs_shrink.F2fsVolumeInfo("userdata", 4096, 220 << 18, 220 << 30,
                                                  36 << 30, 220 << 18, 36 << 18, 100)
        self.output = io.StringIO()
        self.runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=SCAN))
        self.execute = Mock(side_effect=self.transaction)
        self.connect, self.reboot, self.beat = Mock(), Mock(), Mock()
        self.controller = wizard.WizardController(
            self.output, device_info=lambda: self.info, probe=Mock(return_value=self.volume),
            bounds=Mock(wraps=f2fs_shrink.compute_safe_android_bounds), runner=self.runner,
            connect=self.connect, proxy_check=Mock(return_value=""), execute=self.execute,
            host_marker=self.marker, reboot=self.reboot, beat=self.beat)

    def transaction(self, params, *, connected, progress):
        self.assertTrue(connected)
        self.assertTrue(params["confirmed"])
        if params["action"] == "restore":
            self.assertNotIn("wifi_psk", params)
        else:
            self.assertEqual(params["wifi_ssid"], self.controller.ssid)
            self.assertNotIn("wifi_psk", self.output.getvalue())
        progress(1)
        progress(2, 25_000_000, 100_000_000)
        progress(3)
        progress(4)

    def send(self, event, **fields):
        self.controller.handle(dict(event=event, **fields))
        return json.loads(self.output.getvalue().splitlines()[-1])

    def start(self):
        welcome = self.send("ready")
        self.assertEqual(welcome["screen"], "welcome")
        self.assertNotIn("serial", welcome)
        return self.send("select_action", action="install")

    def test_install(self):
        storage = self.start()
        self.assertEqual(storage["screen"], "storage")
        self.controller.bounds.assert_called_once_with(
            self.info["total_sectors"],
            self.volume,
            userdata_first_lba=layout.START,
            last_usable_lba=self.info["total_sectors"] - 6,
        )
        self.assertEqual((storage["android_gib"], storage["used_android_gib"]), (64, 36))
        low = self.send("set_storage", keep_android=1, android_gib=1)
        self.assertEqual(low["android_gib"], storage["min_android_gib"])
        changed = self.send("set_storage", keep_android=1, android_gib=80)
        self.assertEqual(changed["macos_gib"], storage["macos_gib"] - 16)
        self.assertEqual(self.send("next_storage", keep_android=1, android_gib=80)["screen"], "network")
        scan = self.send("scan_wifi")
        self.assertEqual(self.runner.call_args.args[0], ["iw", "dev", "wlan0", "scan"])
        self.assertEqual(scan["networks"], [dict(ssid="Pad 测试", signal=100, secure=1, security="wpa2-psk"),
                                            dict(ssid="Guest", signal=44, secure=0, security="open"),
                                            dict(ssid="Far", signal=0, secure=1, security="wpa2-psk")])
        self.controller.proxy_check.return_value = "http://proxy:8080"
        confirm = self.send("join_wifi", ssid="Pad 测试", psk="testonly", proxy="proxy:8080")
        self.assertEqual(confirm["screen"], "confirm")
        self.assertEqual(confirm["proxy"], "http://proxy:8080")
        self.connect.assert_called_once_with("Pad 测试", "testonly")
        self.assertNotIn("testonly", self.output.getvalue())
        self.execute.assert_not_called()
        self.assertEqual(self.send("confirm", lang="en"), dict(screen="done", action="install"))
        params = self.execute.call_args.args[0]
        self.assertEqual((params["keep_android_data"], params["erase_userdata"], params["android_gib"]),
                         (True, False, 80))
        self.assertEqual((params["language"], params["time_zone"]), ("en", "UTC"))
        frames = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual([v["percent"] for v in frames if v["screen"] == "progress"], [0, 12, 33, 80, 94, 100])
        self.send("confirm")
        self.execute.assert_called_once()
        self.assertTrue(self.beat.called)
        self.send("reboot", target="macos")
        self.reboot.assert_called_once_with("macos")

    def test_locked_requires_explicit_erase(self):
        self.controller.probe.side_effect = f2fs_shrink.F2fsMetadataLockedError("locked")
        with patch.object(tablet_setup, "disk_lock_status", return_value="readonly"):
            storage = self.start()
            self.assertEqual((storage["screen"], storage["f2fs_locked"], storage["keep_android"]),
                             ("storage", 1, 0))
            self.send("confirm")
            self.assertEqual(self.send("next_storage", keep_android=0)["code"], "f2fs_locked")
            self.execute.assert_not_called()
            self.send("back")
            self.send("select_action", action="install")
            self.send("set_storage", keep_android=0, android_gib=storage["android_gib"])
            self.send("next_storage", keep_android=0)
            self.assertEqual(self.send("join_wifi", ssid="Guest")["keep_android"], 0)
            self.execute.assert_not_called()
            self.send("confirm")
            self.assertIs(self.execute.call_args.args[0]["erase_userdata"], True)

    def test_upgrade_restore_and_back(self):
        self.info.update(layout="installed_v2", android_gib=64, macos_gib=120)
        self.assertEqual(self.send("ready")["can_restore"], 1)
        self.assertEqual(self.send("select_action", action="upgrade")["screen"], "network")
        self.send("join_wifi", ssid="Guest")
        self.assertEqual(self.send("back")["screen"], "network")
        self.send("join_wifi", ssid="Guest")
        self.assertEqual(self.send("confirm")["action"], "upgrade")
        self.assertFalse(self.execute.call_args.args[0]["erase_userdata"])
        self.assertNotIn("android_gib", self.execute.call_args.args[0])
        self.send("back")
        self.assertEqual(self.send("select_action", action="restore")["screen"], "confirm")
        self.assertEqual(self.send("confirm")["action"], "restore")
        self.assertTrue(self.execute.call_args.args[0]["erase_userdata"])
        self.controller.probe.assert_not_called()

    def test_proxy_and_error(self):
        dial = Mock(return_value=io.BytesIO())
        self.assertEqual(wizard.check_proxy("proxy:8080", dial), "http://proxy:8080")
        dial.assert_called_once_with(("proxy", 8080), timeout=5)
        with self.assertRaises(ValueError):
            wizard.check_proxy("https://invalid:8443", dial)
        self.start()
        self.send("next_storage")
        self.controller.proxy_check.side_effect = TimeoutError()
        self.assertEqual(self.send("join_wifi", ssid="Guest")["wifi_status"], "proxy_failed")
        self.controller.proxy_check.side_effect = None
        self.send("join_wifi", ssid="Guest")
        self.assertEqual(self.connect.call_count, 2)
        self.execute.side_effect = RuntimeError("stop")
        with patch.object(tablet_setup, "disk_lock_status", return_value="writable"):
            self.assertEqual(self.send("confirm"),
                             dict(screen="error", code="runtime_error", detail="stop",
                                  disk_lock="writable", undo_dir="", rollback_pending=0))

    def test_export_after_session_cleanup(self):
        retained = self.folder / tablet_setup.boot_slot.UNDO_DIR
        retained.mkdir()
        for name in tablet_setup.UNDO_LIMITS:
            (retained / name).write_bytes(name.encode())
        sources = {part: hashlib.sha256((retained / name).read_bytes()).hexdigest() for name, part in (
            ("previous-esp.fat", "unixnu-boot"), ("previous-guard.img", "macos_nvram"),
            ("previous-boot.img", "boot_b"))}
        (retained / "install-state.json").write_text(json.dumps(dict(
            operation="update", serial="tablet", disk_guid="guid",
            details={"slot": "b", "rollback_sources": sources})))
        runtime = tablet_setup.TabletRuntime()

        def exchange(command):
            output = io.BytesIO()
            tablet_server.serve(io.BytesIO(("I1 " + command + "\n").encode()), output, runtime=runtime)
            return output.getvalue()

        with patch.object(tablet_setup, "RUN", self.folder), patch.object(tablet_server, "heartbeat"), \
             patch.object(tablet_setup, "disk_lock_status", return_value="readonly"):
            index = json.loads(exchange("undo-index").splitlines()[1])
            self.assertEqual(set(index["files"]), set(tablet_setup.UNDO_LIMITS))
            self.assertIn(b"END I1 1", exchange("undo-file ../other"))
            self.assertIn(b"previous-esp.fat", exchange("undo-file previous-esp.fat"))
            self.assertIn(b"END I1 1", exchange("undo-confirm {}"))
            with self.assertRaises(RuntimeError):
                runtime.check_reboot()
            self.assertIn(b"END I1 1", exchange("undo-confirm " + json.dumps(index)))
            for name in index["files"]:
                self.assertIn(b"END I1 0", exchange("undo-file " + name))
            self.assertIn(b"verified", exchange("undo-confirm " + json.dumps(index)))
            runtime.check_reboot()

    def test_wifi_scan_beyond_five_and_manual_hidden_ssid_join(self):
        # 二次审查第 13 节：扫描结果超过 5 项不再只截断为 5 个，且支持直接连接未列在扫描快照中的隐藏 SSID
        many_bss = "\n".join(
            f"BSS 00:11:22:33:44:{i:02x}(on wlan0)\n    signal: -{40 + i}.0 dBm\n    SSID: Net_{i}\n    RSN:\n"
            for i in range(9)
        )
        parsed = wizard.parse_scan(many_bss)
        self.assertEqual([net["ssid"] for net in parsed], [f"Net_{i}" for i in range(8)])
        self.assertEqual(len(wizard.parse_scan(many_bss, limit=9)), 9)
        self.start()
        self.send("next_storage")
        self.assertEqual(self.send("join_wifi", ssid="", psk="12345678")["wifi_status"], "ssid_unavailable")
        confirm = self.send("join_wifi", ssid="HiddenLab_5G", psk="hiddenpass")
        self.assertEqual(confirm["screen"], "confirm")
        self.assertEqual(confirm["ssid"], "HiddenLab_5G")
        self.assertEqual(confirm["selected_ssid"], "HiddenLab_5G")
        self.connect.assert_called_with("HiddenLab_5G", "hiddenpass")
        from scripts import build_pad_bluetooth
        import inspect
        sig = inspect.signature(build_pad_bluetooth.add_bluetooth_properties)
        self.assertIs(sig.parameters["include_firmware"].default, False)

    def test_host_marker(self):
        self.start()
        with patch.object(tablet_server, "heartbeat"):
            tablet_server.serve(io.BytesIO(b"I1 ping\n"), io.BytesIO(), host_marker=self.marker)
        self.assertTrue(self.controller.check_host())
        self.assertEqual(self.send("confirm"), dict(screen="host_usb", status="connected"))
        self.execute.assert_not_called()

    def test_usb_button_and_stream(self):
        self.controller.run(io.StringIO('{"event":"ready"}\n{"event":"use_host_usb"}\n'))
        self.assertEqual(self.controller.screen, "host_usb")
        self.assertFalse(self.marker.exists())
        self.marker.touch()
        self.assertEqual(self.send("confirm")["status"], "connected")

    def test_download_progress_and_close(self):
        runtime = Mock(release=self.folder, cache=self.folder)
        report = Mock()
        params = dict(action="install", confirmed=True, version="0.4.0", proxy="http://proxy:8080")

        def release(folder, *, progress_cb, **kwargs):
            manifest = dict(archives={"boot": {"size": 100}, "kernel": {"size": 900}})
            (folder / tablet_setup.prebuilt.MANIFEST_NAME).write_text(json.dumps(manifest))
            progress_cb("boot", 100, 100)
            progress_cb("kernel", 200, 900)
            progress_cb("kernel", 900, 900)

        def fetch(*args, progress, before_roots):
            self.assertIs(before_roots(), runtime.cache)
            progress(250, 2000)
            raise OSError("interrupted")

        with patch.object(tablet_setup.prebuilt, "download_release", release), \
                patch.object(tablet_setup, "fetch_apple", fetch), patch.object(tablet_setup, "connect_wifi") as join:
            with self.assertRaisesRegex(OSError, "interrupted"):
                tablet_setup.setup_wifi(params, runtime=runtime, connected=True, progress=report)
        join.assert_not_called()
        self.assertEqual(report.call_args_list, [call(0, 100, 1000), call(0, 300, 1000), call(0, 1000, 1000),
                                                call(1), call(2), call(2, 250, 2000)])
        runtime.execute.assert_called_once_with("unlock-disk", params)
        runtime.prepare_storage.assert_called_once()
        runtime.close.assert_called_once()

    def test_restore_byte_progress(self):
        disk = tablet_setup.LocalDisk()
        disk.node = lambda name: self.folder / (name + ".img")
        runtime = Mock(disk=disk, backup=self.folder, slot="a")
        report = Mock()
        for size, name in enumerate(tablet_setup.executor.TRIPLET, 1):
            disk.node(name).write_bytes(bytes(size))

        def execute(verb, params):
            if verb == "run-apply":
                for name in tablet_setup.executor.TRIPLET:
                    disk.digest(name, disk.node(name).stat().st_size)

        runtime.execute.side_effect = execute
        tablet_setup.setup_wifi(dict(action="restore", proxy="http://proxy:8080"), runtime=runtime,
                                connected=True, progress=report)
        self.assertEqual(report.call_args_list, [call(4), call(4, 1, 6), call(4, 3, 6), call(4, 6, 6)])
        self.assertIsNone(disk.readback_progress)

    @unittest.skipUnless(CC, "PATH 中没有 gcc、clang 或 cc")
    def test_headless_touch(self):
        exe = self.folder / ("ui.exe" if os.name == "nt" else "ui")
        subprocess.run([CC, *FLAGS, ROOT / "boot/installer/ui/pad_installer_ui.c", "-o", exe], check=True)
        with subprocess.Popen([exe, "--headless", "1600", "1060"], cwd=self.folder,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as ui:
            timer = threading.Timer(20, ui.kill)
            timer.start()
            self.controller.output = ui.stdin

            def tap(*buttons):
                for button in buttons:
                    ui.stdin.write(wizard.json_line(dict(tap_id=button)))
                ui.stdin.flush()

            def expect(event, screen):
                message = json.loads(ui.stdout.readline())
                self.assertEqual(message["event"], event)
                self.controller.handle(message)
                self.assertEqual(self.controller.screen, screen)

            try:
                expect("ready", "welcome")
                tap("act_install")
                expect("select_action", "storage")
                tap("cap_plus")
                expect("set_storage", "storage")
                self.assertEqual(self.controller.android, 80)
                tap("btn_next")
                expect("next_storage", "network")
                tap("field_psk", *[f"kb_c_0_{i}" for i in range(8)], "kb_done", "btn_join_wifi")
                expect("join_wifi", "confirm")
                self.connect.assert_called_once_with("Pad 测试", "qwertyui")
                tap("btn_confirm")
                expect("confirm", "done")
                ui.stdin.write('{"shot":"done.ppm"}\n{"quit":true}\n')
                ui.stdin.flush()
                self.assertEqual(ui.wait(timeout=10), 0)
            finally:
                timer.cancel()
                if ui.poll() is None:
                    ui.kill()
        header, size, maximum, pixels = (self.folder / "done.ppm").read_bytes().split(b"\n", 3)
        self.assertEqual((header, size, maximum), (b"P6", b"1600 1060", b"255"))
        self.assertEqual(len(pixels), 1600 * 1060 * 3)
        self.assertNotEqual(pixels, pixels[:3] * (1600 * 1060))


class PackagingTests(unittest.TestCase):
    def build(self, module, folder):
        if module is companion:
            data = make_minimal_arm64_macho()
        else:
            with patch.object(switch, "IDENT", module.IDENT):
                data, cdhash = signed_fixture()
        calls = []

        def tool(cmd, *, env, check):
            calls.append(list(map(str, cmd)))
            if Path(cmd[0]).name == "ldid-metal":
                Path(cmd[-1]).write_bytes(data)

        with patch.object(sys, "argv", ["build", "--output", str(folder)]), \
                patch.object(subprocess, "run", tool), patch("builtins.print"):
            module.main()
        self.assertEqual([Path(c[0]).name for c in calls], ["clang", "llvm-strip", "ldid-metal"])
        self.assertIn("arm64e-apple-macos27.0", calls[0])
        if module is companion:
            self.assertIn("-fobjc-arc", calls[0])
            self.assertEqual([calls[0][i + 1] for i, arg in enumerate(calls[0]) if arg == "-framework"],
                             ["AppKit", "Foundation", "IOKit"])
            self.assertEqual(calls[-1][4:], [str(folder / "bin/pad-companion")])
            self.assertFalse((folder / "Applications").exists())
            data = (folder / module.BINARY).read_bytes()
            info = switch.verify_macho_cdhash(data, module.IDENT, require_execseg=True,
                                               special_slots={2: switch.EMPTY_REQUIREMENTS_BLOB})
            self.assertEqual(info["version"], 0x20400)
            cdhash = info["cdhash"]
            self.assertEqual((folder / "cdhashes.txt").read_bytes(), (cdhash + "\n").encode())
            manifest = json.loads((folder / "manifest.json").read_bytes())
            self.assertEqual(manifest, json.loads((folder / "report.json").read_bytes()))
            self.assertEqual(manifest["cdhash"], cdhash)
            self.assertEqual(set(manifest["files"]), {"bin/pad-companion", module.PLIST, "bin/pad-update"})
            self.assertTrue((folder / "bin/pad-diag.sh").is_file())
        self.assertEqual(calls[-1][1:4], [f"-S{module.SRC.with_name('entitlements.plist')}",
                                         "-Hsha256", f"-I{module.IDENT}"])
        self.assertEqual(switch.verify_macho_cdhash(data, module.IDENT)["cdhash"], cdhash)
        return cdhash

    def test_companion_and_daemon_in_addon_and_trustcache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "userland/pad-companion"
            boot = root / "userland/boot-switch"
            files, hashes = {}, []
            self.assertIsNone(stage.stage_companion_into_addon(files, hashes, app))
            with self.assertRaises(FileNotFoundError):
                stage.stage_companion_into_addon(files, hashes, app, required=True)
            expected = [self.build(companion, app), self.build(switch, boot)]
            stage.stage_boot_switch_into_addon(files, hashes, boot, required=True)
            files["Applications/PadCompanion.app/Contents/Info.plist"] = (0o644, b"stale")
            for _ in range(2):
                stage.stage_companion_into_addon(files, hashes, app, required=True)
            self.assertCountEqual(hashes, expected)
            self.assertFalse(any(name.startswith("Applications/") for name in files))
            self.assertEqual(files["bin/pad-companion"][0], 0o755)
            self.assertEqual(files["bin/pad-update"][0], 0o755)
            self.assertEqual(files[companion.PLIST][0], 0o644)
            agent = plistlib.loads(files[companion.PLIST][1])
            self.assertEqual(agent["ProgramArguments"], ["/private/var/ngpu/bin/pad-companion"])
            self.assertIn(agent["LimitLoadToSessionType"], ("Aqua", ["Aqua"]))
            self.assertEqual(agent["KeepAlive"], {"SuccessfulExit": False})
            daemon = plistlib.loads(files[switch.BOOTD][1])
            self.assertTrue(daemon["KeepAlive"] and daemon["RunAtLoad"])
            self.assertEqual(daemon["UserName"], "root")
            self.assertIn("/private/var/ngpu/bin/boot-switch daemon", daemon["ProgramArguments"][-1])
            self.assertEqual(plistlib.loads(companion.SRC.with_name("entitlements.plist").read_bytes()), {})
            (root / "userland/cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, base), root)
            cache = (root / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            self.assertEqual([cache[i:i+20].hex() for i in range(offset+24, len(cache), 24)], sorted(expected))
            addon = (root / "addon.bin").read_bytes()
            magic, count, _, length = struct.unpack_from("<8sIIQ", addon)
            self.assertEqual((magic, count, length), (b"NGPUADD2", len(files) + 1, len(addon)))
            at = 24
            actual = {}
            for _ in range(count):
                n, mode, size, compressed = struct.unpack_from("<IIQQ", addon, at)
                at += 24
                name = addon[at:at+n-1].decode()
                at += n + (-n % 8)
                raw = zlib.decompress(addon[at:at+compressed])
                self.assertEqual(len(raw), size)
                actual[name] = mode, raw
                at += compressed + (-compressed % 8)
            self.assertEqual(actual, {**files, stage.COREOS_MARKER: (0o644, b"1\n")})
            agent["ProgramArguments"] = ["/Applications/PadCompanion.app/Contents/MacOS/PadCompanion"]
            stale = plistlib.dumps(agent)
            (app / companion.PLIST).write_bytes(stale)
            with self.assertRaises(ValueError):
                stage.stage_companion_into_addon({}, [], app)
            report = json.loads((app / "report.json").read_bytes())
            report["files"][companion.PLIST] = hashlib.sha256(stale).hexdigest()
            (app / "report.json").write_text(json.dumps(report), encoding="utf-8")
            parent = {"Applications/PadCompanion.app/Contents/Info.plist": (0o644, b"old")}
            untouched, digests = parent.copy(), []
            with self.assertRaisesRegex(ValueError, "启动任务"):
                stage.stage_companion_into_addon(parent, digests, app)
            self.assertEqual((parent, digests), (untouched, []))

    def test_protocol(self):
        client = companion.SRC.read_text(encoding="utf-8")
        server = switch.SRC.read_text(encoding="utf-8")
        for text in (client, server):
            self.assertIn("/private/var/run/opd2404-boot.sock", text)
            for command in ("status", "set-next ", "restart "):
                self.assertIn('"' + command, text)
        for token in ("LOCAL_PEERCRED", "cred.cr_uid == 0", "cred.cr_uid == console_owner()",
                      "OK next=%s %s\\n", "ERR unauthorized\\n", "ERR invalid command\\n",
                      "chmod(BOOT_SOCKET, 0666)", "umask(0077)", "/usr/bin/osascript", "/sbin/shutdown"):
            self.assertIn(token, server)
        if CC and sys.platform in ("linux", "darwin"):
            subprocess.run([CC, *FLAGS, "-fsyntax-only", switch.SRC], check=True)

    def test_firmware(self):
        subprocess.run([sys.executable, ROOT / "scripts/prepare_pad_firmware.py", "--verify-patches"],
                       cwd=ROOT, check=True, capture_output=True)
        bridge = Path("Library/PadBootBridgeLib")
        source = ROOT / "firmware/Platforms/OnePlus/caihongPkg"
        self.assertIn("PadUiPicker.c", (source / bridge / "PadBootBridgeLib.inf").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "caihongPkg"
            shutil.copytree(source / bridge, pkg / bridge)
            firmware.stage_bridge_headers(pkg)
            self.assertEqual((pkg / "Include/Library/PadUiPicker.h").read_bytes(),
                             (source / bridge / "PadUiPicker.h").read_bytes())
            self.assertEqual((pkg / "Include/PadBoot/ui_assets.h").read_bytes(),
                             (ROOT / "boot/ui_assets.h").read_bytes())
        diff = (firmware.PATCHES / firmware.UNIXNU_PATCH).read_text(encoding="utf-8")
        for hook in ("PadUiPickerInit", "PadUiPickerDrawSlot", "PadUiPickerDrawStatus", "PadUiPickerDrawNotice",
                     "PadUiPickerToggleLang", "PadUiPickerHitTest", "picker_resolve_tap",
                     "gEfiAbsolutePointerProtocolGuid"):
            self.assertIn(hook, diff)


if __name__ == "__main__":
    unittest.main()
