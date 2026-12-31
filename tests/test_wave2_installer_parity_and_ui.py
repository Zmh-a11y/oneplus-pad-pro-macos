# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 2B/3B 设备树增强、原生驱动保留、OOBE 种子优化、纯 macOS/仅重装布局与触控向导交互测试。"""

import http.server
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest

from installer import assemble, layout, macos_seed, prebuilt, tablet_setup, wizard_controller
from scripts import pad_adt_identity

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")


def _pack_adt_node(props: dict[str, bytes], children: list[bytes] = ()) -> bytes:
    out = bytearray(struct.pack("<II", len(props), len(children)))
    for name, val in props.items():
        out.extend(struct.pack("<32sI", name.encode("ascii"), len(val)))
        out.extend(val)
        out.extend(bytes(-len(val) % 4))
    for child in children:
        out.extend(child)
    return bytes(out)


class AdtEnhancementsTests(unittest.TestCase):
    def _sample_adt(self) -> bytearray:
        disp = _pack_adt_node({
            "name": b"disp0\0",
            "partially-occluded-display": struct.pack("<I", 1),
        })
        chosen = _pack_adt_node({"name": b"chosen\0"})
        cpus = _pack_adt_node({"name": b"cpus\0"})
        product = _pack_adt_node({
            "name": b"product\0",
            "partially-occluded-display": struct.pack("<I", 1),
            "has-round-cornered-mac-display": struct.pack("<I", 1),
            "artwork-device-subtype": struct.pack("<I", 1986),
        })
        root = _pack_adt_node({"name": b"device-tree\0"}, [chosen, cpus, product, disp])
        return bytearray(root)

    def test_strip_occluded_inject_version_and_cpu_topology(self):
        adt = self._sample_adt()
        result = pad_adt_identity.apply_board_adt_enhancements(adt)
        self.assertEqual(result["removed_occluded"], 5)
        self.assertEqual(result["project_version"], (ROOT / "VERSION").read_text(encoding="utf-8").strip().removeprefix("v"))
        self.assertEqual(result["cpu_topology"]["clusters"], (2, 3, 2, 1))
        self.assertEqual(result["cpu_topology"]["eff_cores"], 2)
        self.assertEqual(result["cpu_topology"]["perf_cores"], 6)

        nodes = {}
        end = pad_adt_identity._walk_adt_all(adt, 0, (), nodes)
        self.assertEqual(end, len(adt))
        self.assertNotIn("partially-occluded-display", nodes[("disp0",)][3])
        prod_props = nodes[("product",)][3]
        for key in pad_adt_identity.NOTCH_PRODUCT_U32_PROPS:
            off, length, _, _ = prod_props[key]
            self.assertEqual(length, 4)
            self.assertEqual(struct.unpack("<I", adt[off:off + 4])[0], 0)

        chosen_props = nodes[("chosen",)][3]
        v_off, v_len, _, _ = chosen_props["opd2404-project-version"]
        self.assertEqual(bytes(adt[v_off:v_off + v_len]).rstrip(b"\0").decode("ascii"), result["project_version"])
        c_off, c_len, _, _ = chosen_props["opd2404-cpu-cluster-counts"]
        self.assertEqual(struct.unpack("<4I", adt[c_off:c_off + c_len]), (2, 3, 2, 1))
        cpus_props = nodes[("cpus",)][3]
        self.assertIn("cluster-core-counts", cpus_props)

    def test_adt_bounds_and_packaging_whitelists(self):
        for bad in (b"", b"\x01\x00\x00", b"\x01\x00\x00\x00\x00\x00\x00\x00" + b"x" * 10, b"private" + bytes(121)):
            with self.assertRaises(ValueError):
                pad_adt_identity.clear_display_notch_properties(bytearray(bad))
            with self.assertRaises(ValueError):
                pad_adt_identity.strip_occluded_display(bytearray(bad))
        # 验证属性内容对齐 padding 越界同样抛出 ValueError
        bad_pad = bytearray(struct.pack("<II32sI", 1, 0, b"name", 1) + b"a")
        with self.assertRaises(ValueError):
            pad_adt_identity.clear_display_notch_properties(bad_pad)

        from scripts import build_pad_companion
        from tools import build_installer_img
        self.assertIn("scripts/pad_adt_identity.py", build_pad_companion._UPDATE_BUNDLE_FILES)
        self.assertIn("scripts/pad_device_identity.py", build_pad_companion._UPDATE_BUNDLE_FILES)
        self.assertIn("pad_adt_identity", build_installer_img.RUNTIME["scripts"])
        self.assertIn("pad_device_identity", build_installer_img.RUNTIME["scripts"])


class PrelinkRootsAndMacosSeedTests(unittest.TestCase):
    def test_prelink_extra_roots_cover_gamepad_bt_multitouch_fs_and_vpn(self):
        roots = set(assemble.BOARD_PRELINK_EXTRA_ROOTS)
        for required in (
            "com.apple.iokit.IOGameControllerFamily",
            "com.apple.driver.AppleGameControllerPersonality",
            "com.apple.driver.AppleBluetoothMultitouch",
            "com.apple.driver.AppleMultitouchDriver",
            "com.apple.driver.AppleActuatorDriver",
            "com.apple.filesystems.webdav",
            "com.apple.filesystems.autofs",
            "com.apple.filesystems.smbfs",
            "com.apple.nke.l2tp",
            "com.apple.nke.pppoe",
        ):
            self.assertIn(required, roots)
        self.assertNotIn("com.apple.filesystems.nfs", roots)

    def test_macos_seed_securetoken_immutable_migration_hostname_and_companion(self):
        entries_a = {
            rel: (blob, mode, uid, gid)
            for rel, blob, mode, uid, gid in macos_seed.generate_seed_entries({"device_serial": "SER_ALPHA"})
        }
        entries_b = {
            rel: (blob, mode, uid, gid)
            for rel, blob, mode, uid, gid in macos_seed.generate_seed_entries({"device_serial": "SER_BETA"})
        }

        # Include DisabledTags;SecureToken so password changes use native ShadowHash without APFS keybag writes
        user_rec = plistlib.loads(entries_a["private/var/db/dslocal/nodes/Default/users/pad.plist"][0])
        self.assertIn(";DisabledTags;SecureToken", user_rec["authentication_authority"])

        # SetupAssistant managed config is read-only & immutable marked
        setup_blob, setup_mode, _, _ = entries_a[macos_seed.SETUP]
        self.assertEqual(setup_mode, 0o444)
        self.assertIn(macos_seed.SETUP, macos_seed.IMMUTABLE_PATHS)
        setup_plist = plistlib.loads(setup_blob)
        self.assertTrue(setup_plist["DidSeeCloudSetup"])
        self.assertIn("AppleID", setup_plist["SkipSetupItems"])

        # Post-upgrade migration hang timeout self-rescue LaunchDaemon
        mig_blob, mig_mode, _, _ = entries_a[macos_seed.MIGRATION_UNBLOCK_PLIST]
        self.assertEqual(mig_mode, 0o644)
        mig_plist = plistlib.loads(mig_blob)
        self.assertEqual(mig_plist["Label"], "org.opd2404.migration-unblock")
        self.assertTrue(mig_plist["RunAtLoad"])
        self.assertIn("mbusersetupd", mig_plist["ProgramArguments"][2])

        # LAN computer name deduplication across different serials
        prefs_a = plistlib.loads(entries_a[macos_seed.SYSTEM_PREFS][0])
        prefs_b = plistlib.loads(entries_b[macos_seed.SYSTEM_PREFS][0])
        host_a = prefs_a["System"]["Network"]["HostNames"]["LocalHostName"]
        host_b = prefs_b["System"]["Network"]["HostNames"]["LocalHostName"]
        self.assertTrue(host_a.startswith("OnePlus-Pad-Pro-"))
        self.assertNotEqual(host_a, host_b)

        self.assertNotIn("Applications/PadCompanion.app", entries_a)


class LayoutReinstallAndWizardTests(unittest.TestCase):
    def test_pure_macos_layout_maximizes_data_volume(self):
        raw = layout.build_synthetic_gpt()
        stock = layout.parse_gpt(*raw, 60_817_408)
        std = layout.plan_layout(stock, android_gib=24).gpt
        pure = layout.plan_layout(stock, pure_macos=True).gpt
        self.assertEqual(layout.detect_layout(pure), "installed_v2")
        self.assertLess(pure.userdata.size_bytes, std.userdata.size_bytes)
        self.assertGreater(pure.by_name("unixnu-data").size_bytes, std.by_name("unixnu-data").size_bytes)
        self.assertGreaterEqual(pure.userdata.size_bytes, layout.MIN_PURE_MACOS_ANDROID_GIB * layout.GIB)

    def test_checked_layout_accepts_reinstall_and_pure_macos(self):
        raw = layout.build_synthetic_gpt()
        stock = layout.parse_gpt(*raw, 60_817_408)
        info = {
            "serial": "TEST1234", "model": "OPD2404", "current_slot": "a", "soc": "SM8650",
            "ram_gib": 16, "total_sectors": 60_817_408, "sector_size": 4096,
            "unlocked": True, "battery_percent": 80, "charging": True,
            "android_api": 35, "os_version": "15",
            "ota_snapshot_pending": False, "ota_snapshot_unknown": False,
        }
        pure = tablet_setup.checked_layout(info, stock, "install", pure_macos=True)
        self.assertEqual(layout.detect_layout(pure), "installed_v2")
        reinstalled = tablet_setup.checked_layout(info, pure, "reinstall")
        self.assertEqual(reinstalled, pure)

    def test_wizard_pagination_pure_mode_reinstall_and_independent_timezone(self):
        # Build 15 networks in iw scan output
        blocks = []
        for i in range(15):
            blocks.append(
                f"BSS 00:11:22:33:44:{i:02x}(on wlan0)\n"
                f"\tsignal: -{40 + i}.00 dBm\n"
                f"\tSSID: HotSpot_{i:02d}\n"
                f"\tRSN:\n"
            )
        parsed = wizard_controller.parse_scan("".join(blocks), limit=64)
        self.assertEqual(len(parsed), 15)

        out = io.StringIO()
        info = {
            "serial": "WIZ001", "model": "OPD2404", "ram_gib": 16,
            "total_sectors": 60_817_408, "battery_percent": 90, "charging": True,
            "unlocked": True, "layout": "installed_v2", "current_slot": "a",
            "android_gib": 64, "macos_gib": 140,
        }
        ctrl = wizard_controller.WizardController(
            out,
            device_info=lambda: info,
            runner=lambda *a, **kw: type("R", (), {"stdout": "".join(blocks)})(),
            host_marker=Path(tempfile.gettempdir()) / "nonexistent-marker-wave2",
            beat=lambda: None,
        )
        ctrl.welcome()
        welcome_msg = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(welcome_msg["can_reinstall"], 1)
        self.assertEqual(welcome_msg["default_reboot_target"], "macos")

        # Select reinstall -> keeps Android and enters paginated Wi-Fi scan
        ctrl.handle({"event": "select_action", "action": "reinstall"})
        net1 = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(net1["screen"], "network")
        self.assertEqual(net1["wifi_page"], 1)
        self.assertEqual(net1["wifi_total_pages"], 3)
        self.assertEqual(len(net1["networks"]), wizard_controller.WIFI_PAGE_SIZE)

        ctrl.handle({"event": "wifi_page", "delta": 1})
        net2 = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(net2["wifi_page"], 2)
        self.assertNotEqual(net2["networks"][0]["ssid"], net1["networks"][0]["ssid"])

        # Independent timezone: once explicitly selected, switching language to English must NOT force UTC
        ctrl.set_account({"time_zone": "Asia/Shanghai"})
        ctrl.set_account({"language": "en"})
        self.assertEqual(ctrl.time_zone, "Asia/Shanghai")
        ctrl.set_account({"language": "en", "time_zone": "Asia/Tokyo"})
        self.assertEqual(ctrl.time_zone, "Asia/Tokyo")


class DownloaderRangeResumeTests(unittest.TestCase):
    def test_prebuilt_download_release_resumes_partial_with_http_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage_boot = root / "stage_boot"
            stage_boot.mkdir()
            (stage_boot / "hello.txt").write_text("hello range resume" * 200, encoding="utf-8")
            out_dir = root / "release"
            prebuilt.pack_release({"boot": stage_boot}, out_dir, version="0.6.50")

            range_requests = []

            class RangeHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    name = self.path.rsplit("/", 1)[-1]
                    target = out_dir / name
                    if not target.is_file():
                        self.send_response(404)
                        self.end_headers()
                        return
                    data = target.read_bytes()
                    rng = self.headers.get("Range")
                    if rng and rng.startswith("bytes="):
                        start = int(rng.split("=", 1)[1].split("-", 1)[0])
                        range_requests.append((name, start))
                        body = data[start:]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            srv = http.server.HTTPServer(("127.0.0.1", 0), RangeHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                cache = root / "cache"
                cache.mkdir()
                archive_name = prebuilt.ARCHIVE_NAMES["boot"]
                full_bytes = (out_dir / archive_name).read_bytes()
                (cache / (archive_name + ".partial")).write_bytes(full_bytes[:16])
                manifest = prebuilt.download_release(
                    cache, version="0.6.50", release_base=f"http://127.0.0.1:{port}"
                )
                self.assertEqual(manifest["version"], "0.6.50")
                self.assertIn((archive_name, 16), range_requests)
                self.assertEqual((cache / archive_name).read_bytes(), full_bytes)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(5)


class PadInstallerUiWave3Tests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_ui_wave3_pure_mode_pagination_arm_confirm_tz_and_smart_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / ("pad-installer-ui.exe" if os.name == "nt" else "pad-installer-ui")
            subprocess.run(
                [CC, "-std=c11", "-Wall", "-Wextra", "-Werror",
                 str(ROOT / "boot/installer/ui/pad_installer_ui.c"), "-o", str(exe)],
                check=True,
            )
            frames = [
                # 1. Welcome on installed_v2 -> smart exit targets macos
                json.dumps({"screen": "welcome", "layout": "installed_v2", "can_reinstall": 1, "can_upgrade": 1, "can_restore": 1}),
                json.dumps({"tap_id": "btn_reboot_macos"}),
                json.dumps({"tap_id": "act_reinstall"}),
                # 2. Storage -> pure macOS + fine-grained 4 GB step
                json.dumps({"screen": "storage", "keep_android": 1, "android_gib": 64, "macos_gib": 140,
                            "min_android_gib": 24, "max_android_gib": 172, "used_android_gib": 10}),
                json.dumps({"tap_id": "cap_minus4"}),
                json.dumps({"tap_id": "mode_pure"}),
                # 3. Network -> pagination
                json.dumps({"screen": "network", "wifi_status": "join_failed", "wifi_page": 1, "wifi_total_pages": 3,
                            "networks": [{"ssid": "Net1", "signal": 90, "secure": 1, "security": "wpa2-psk"}]}),
                json.dumps({"tap_id": "btn_wifi_next"}),
                # 4. Confirm -> timezone toggle + two-tap anti-misclick confirm
                json.dumps({"screen": "confirm", "action": "install", "keep_android": 0, "pure_macos": 1,
                            "android_gib": 4, "macos_gib": 200, "time_zone": "Asia/Shanghai", "require_arm": 1}),
                json.dumps({"tap_id": "btn_tz"}),
                json.dumps({"tap_id": "btn_confirm"}),  # 1st tap arms only
                json.dumps({"tap_id": "btn_confirm"}),  # 2nd tap emits confirm
                json.dumps({"quit": 1}),
            ]
            proc = subprocess.run(
                [str(exe), "--headless", "1600", "900"],
                input="\n".join(frames) + "\n",
                text=True,
                capture_output=True,
                check=True,
                timeout=30,
            )
            events = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
            self.assertIn({"event": "reboot", "target": "macos"}, events)
            self.assertIn({"event": "select_action", "action": "reinstall"}, events)
            self.assertIn({"event": "set_storage", "keep_android": 1, "pure_macos": 0, "android_gib": 60}, events)
            self.assertIn({"event": "set_storage", "keep_android": 0, "pure_macos": 1, "android_gib": 60}, events)
            self.assertIn({"event": "wifi_page", "delta": 1}, events)
            tz_events = [e for e in events if e.get("event") == "set_account"]
            self.assertTrue(any(e.get("time_zone") == "Asia/Tokyo" for e in tz_events))
            confirm_events = [e for e in events if e.get("event") == "confirm"]
            self.assertEqual(len(confirm_events), 1)
            self.assertEqual(confirm_events[0].get("time_zone"), "Asia/Tokyo")


if __name__ == "__main__":
    unittest.main()
