# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 1A kernel, XNU patch, driver, and boot-switch hardening regression tests."""

import hashlib
import json
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

from installer import assemble, macos_online_update, prebuilt
from scripts import pad_adt_identity, prepare_pad_firmware
from tests.synthetic_fixtures import make_valid_adt_template

ROOT = Path(__file__).resolve().parents[1]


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


class Wave1KernelGuardsTests(unittest.TestCase):
    def test_1_verified_cryptex_retries_only_the_failed_xpc_policy(self):
        path = ROOT / "patches/xnu/opd2404-verified-cryptex-lc.patch"
        _verify_unified_diff_hunks(path)
        src = path.read_text(encoding="utf-8")
        helper, check = src.split("const int prior_error = error;")
        self.assertIn("vp != NULLVP ? vnode_mount(vp) : NULL", helper)
        self.assertIn("(vfs_flags(mp) & MNT_RDONLY) == 0", helper)
        self.assertIn('strcmp(vfs_statfs(mp)->f_fstypename, "apfs") != 0', helper)
        self.assertIn("devvp = vfs_devvp(mp)", helper)
        self.assertIn("dev = vnode_specrdev(devvp)", helper)
        self.assertIn("vnode_put(devvp)", helper)
        self.assertIn("return dev != NODEV && native_verified_block_root_authorized(dev);", helper)

        # XNU 12377 walks per-policy hooks with each policy's own spawnattr.
        retry, fallback = check.split("\n policy_fail:\n")
        calls = re.findall(r"hook\(curp, original_parent_id, responsible_pid,\s*"
                           r"spawnattr, spawnattrlen, &lcd, &fatal_failure_desc, &fatal_failure_desc_len\)",
                           retry.replace("\n+", "\n"))
        self.assertEqual(len(calls), 2)
        self.assertIn("error != 0 && prior_error == 0 && !retried", retry)
        self.assertIn("lcd.launch_type == CS_LAUNCH_TYPE_NONE", retry)
        change = "lcd.launch_type = CS_LAUNCH_TYPE_SYSTEM_SERVICE;"
        self.assertLess(retry.index("fatal_failure_desc_len = 0;"), retry.index(change))
        self.assertLess(retry.index(change), retry.index("error = hook("))
        self.assertIn("retry_fatal = fatal_failure_desc_len != 0;", retry)
        self.assertIn("error != 0 && retry_fatal", fallback)
        for block in (retry, fallback):
            self.assertIn("imgp->ip_caller_is_xpc_launcher != 0", block)
            self.assertIn("opd2404_is_verified_ro_apfs_vnode(vp)", block)
            self.assertIn("fatal_failure_desc != NULL && fatal_failure_desc_len > 0", block)
            self.assertLess(block.index("kfree_data(fatal_failure_desc, fatal_failure_desc_len);"),
                            block.index("fatal_failure_desc = NULL;"))
            self.assertIn("fatal_failure_desc_len = 0;", block)
        self.assertIn('strnstr(fatal_failure_desc, "c[1]", fatal_failure_desc_len) != NULL', fallback)
        for n in (2, 3, 4):
            self.assertIn(f'strnstr(fatal_failure_desc, "c[{n}]", fatal_failure_desc_len) == NULL', fallback)
        self.assertLess(fallback.index("fatal_failure_desc_len = 0;"), fallback.index("error = 0;"))
        self.assertEqual(src.count("+\t\terror = 0;"), 1)
        for old in ("validation-category", "validation category", '"vc:"', '"e[2]"'):
            self.assertNotIn(old, src)

    def test_xnu_patch_order_and_context(self):
        xnu = ROOT / "patches/xnu"
        series = (xnu / "series").read_text(encoding="utf-8").splitlines()
        edge = (xnu / "edge-series").read_text(encoding="utf-8").splitlines()
        iris = "opd2404-iris-video-service.patch"
        view = "opd2404-os-name-view.patch"
        git_env = prepare_pad_firmware._git_env_for_root(ROOT)
        self.assertEqual(series[series.index(iris) + 1], view)
        for name in ("verified-cryptex-lc", "os-name-view", "no-cpu-frequency", "exec-firmlink-path",
                     "usb-root-port-pm"):
            path = xnu / f"opd2404-{name}.patch"
            self.assertEqual((series + edge).count(path.name), 1)
            _verify_unified_diff_hunks(path)
            self.assertNotIn(b"\r", path.read_bytes())
            self.assertTrue(path.read_bytes().endswith(b"\n"))
            self.assertTrue(subprocess.check_output(["git", "apply", "--numstat", str(path)],
                                                    cwd=ROOT, env=git_env))
        # The second hunk must consume the actual post-Iris bind table, including its NULL guard.
        iris_lines = (xnu / iris).read_text(encoding="utf-8").split("@@")[-1].splitlines()
        after = [line[1:] for line in iris_lines if line.startswith((" ", "+"))]
        src = (xnu / view).read_text(encoding="utf-8")
        before = [line[1:] for line in src.split("@@")[-1].splitlines() if line.startswith((" ", "-"))]
        self.assertEqual(before, after[:len(before)])
        self.assertIn('PE_parse_boot_argn("opd2404-os-name"', src)
        self.assertIn("os_name && opd2404_prepare_os_name_view()", src)
        self.assertIn('vnode_lookup("/private/var/ngpu/coreos", VNODE_LOOKUP_NOFOLLOW', src)
        self.assertIn('{coreos, "/System/Library/CoreServices"}', src)
        self.assertIn('{coreos, "/System/Volumes/Preboot/Cryptexes/OS/System/Library/CoreServices"}', src)
        self.assertIn('"<key>ProductName</key>"', src)
        self.assertIn('"<string>Mac OS X</string>"', src)
        self.assertIn("native_gpu_addon_write(dest,", src)
        self.assertNotRegex(src, r"\b26[A-Z]\d+\b")

        self.assertIn("opd2404-no-cpu-frequency.patch", edge)
        freq = (xnu / "opd2404-no-cpu-frequency.patch").read_text(encoding="utf-8")
        self.assertEqual(freq.count("+#if !defined(__arm64__)"), 2)
        for name in ("bus", "cpu"):
            self.assertIn(f"gPEClockFrequencyInfo.{name}_frequency_hz", freq)
        self.assertIn("opd2404-exec-firmlink-path.patch", edge)
        firmlink = (xnu / "opd2404-exec-firmlink-path.patch").read_text(encoding="utf-8")
        self.assertIn('"/System/Volumes/Data/Applications/"', firmlink)
        self.assertIn("vnode_lookup(path + skip, 0, &short_vp, imgp->ip_vfs_context)", firmlink)
        self.assertLess(firmlink.index("short_vp == imgp->ip_vp"), firmlink.index("memmove(path,"))
        self.assertIn("imgp->ip_strendp -= skip;", firmlink)
        self.assertIn("imgp->ip_strspace += skip;", firmlink)
        self.assertIn("vnode_put(short_vp);", firmlink)

    @unittest.skipUnless(shutil.which("c++"), "需要主机 C++ 编译器")
    def test_usb_root_port_override_is_local_to_awake_host(self):
        xnu = ROOT / "patches/xnu"
        name = "opd2404-usb-root-port-pm.patch"
        self.assertIn(name, (xnu / "series").read_text().splitlines())
        src = (xnu / name).read_text()
        self.assertIn("XNU_BOARD_OPD2404 && XNU_PAD_DIRECT_UFS", src)
        self.assertIn("fDeviceOverrideEnabled = !opd2404_usb_root_port_on(this)", src)
        self.assertLess(src.index("StateMin(newPowerState, fOverrideMaxPowerState)"),
                        src.index("newPowerState = fHighestPowerState"))
        added = "\n".join(line[1:] for line in src.splitlines() if line.startswith("+"))
        self.assertNotRegex(added, r"f(?:CurrentPowerState|DeviceDesire|OverrideMaxPowerState)\s*=")
        helper = added[added.index("static bool"):added.index("\n}")]
        policy = added[added.index("\tif ((fDeviceOverrideEnabled"):added.rindex("#endif")]
        code = r"""
#include <cassert>
#include <cstring>
struct IOService {
    bool port=true, inactive=false, fDeviceOverrideEnabled=true;
    IOService *provider=nullptr;
    bool metaCast(const char *name) {return port && !strcmp(name,"AppleUSBHostPort");}
    bool isInactive() {return inactive;}
    IOService *getProvider() {return provider;}
    unsigned compute(unsigned newPowerState);
} host, other;
bool active(const IOService *s) {return s==&host;}
bool (*opd2404_pm_usb_host_active)(const IOService *) = active;
""" + helper + r"""
}
unsigned IOService::compute(unsigned newPowerState) {
    unsigned fHighestPowerState=3;
""" + policy + r"""
    return newPowerState;
}
int main() {
    for (unsigned flags=0; flags<16; ++flags) {
        IOService s;
        s.provider=(flags&1) ? &host : &other;
        s.port=flags&2; s.inactive=flags&4; s.fDeviceOverrideEnabled=flags&8;
        const bool rootPort=(flags&7)==3;
        for (unsigned state=0; state<=3; ++state) {
            assert(s.compute(state)==(rootPort ? 3 : state));
            assert(s.fDeviceOverrideEnabled==(!rootPort && (flags&8)));
        }
        s.provider=nullptr;
        assert(s.compute(0)==0);
    }
}
"""
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "usb-pm"
            subprocess.run(["c++", "-std=c++17", "-Wall", "-Werror", "-x", "c++", "-", "-o", exe],
                           text=True, input=code, check=True)
            subprocess.run([exe], cwd=temp, check=True)

    @unittest.skipUnless(shutil.which("cc"), "需要主机 C 编译器")
    def test_os_name_xml_preserves_booted_build_metadata(self):
        import ctypes

        # Exercise the patch's actual buffer transformation without a kernel or a system image.
        src = (ROOT / "patches/xnu/opd2404-os-name-view.patch").read_text(encoding="utf-8")
        added = "\n".join(line[1:] for line in src.splitlines() if line.startswith("+"))
        start = added.index("size_t\nopd2404_os_name_xml(")
        body = added[start:added.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as temp:
            library = Path(temp) / "os_name.so"
            subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-shared", "-fPIC", "-x", "c",
                            "-", "-o", str(library)], input="#include <string.h>\n" + body, text=True, check=True)
            rewrite = ctypes.CDLL(str(library)).opd2404_os_name_xml
            rewrite.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)
            rewrite.restype = ctypes.c_size_t
            for version, build in (("27.3", "26C62"), ("27.3.1", "26C91")):
                metadata = dict(ProductName="macOS", ProductBuildVersion=build, ProductVersion=version,
                                BuildID=b"\x00\x01" + build.encode(), Extra="macOS")
                raw = plistlib.dumps(metadata)
                data = ctypes.create_string_buffer(raw, len(raw) + 3)
                self.assertEqual(rewrite(data, len(raw), len(raw) + 2), 0)
                self.assertEqual(data.raw[:len(raw)], raw)
                size = rewrite(data, len(raw), len(data))
                self.assertEqual(size, len(raw) + 3)
                self.assertEqual(plistlib.loads(data.raw[:size]), dict(metadata, ProductName="Mac OS X"))
            for invalid in (b"<key>ProductName</key>", b"<key>ProductName</key><string>macOS",
                            b"<key>Other</key><string>macOS</string>", b"bplist00\0"):
                data = ctypes.create_string_buffer(invalid, 1024)
                self.assertEqual(rewrite(data, len(invalid), len(data)), 0)

    def test_unhandled_gic_patch_is_idempotent_and_verify_is_read_only(self):
        fw = prepare_pad_firmware
        self.assertIn(fw.PATCHES / fw.GIC_PATCH, fw.list_firmware_patches())
        _verify_unified_diff_hunks(fw.PATCHES / fw.GIC_PATCH)
        eoi = "GicV3EndOfInterrupt (&gHardwareInterruptV3Protocol, GicInterrupt);"
        disable = "GicV3DisableInterruptSource (&gHardwareInterruptV3Protocol, GicInterrupt);"
        snippet = ("    (*InterruptHandlerPtr)(GicInterrupt, SystemContext);\r\n"
                   "  } else {\r\n"
                   '    DEBUG ((DEBUG_ERROR, "Spurious GIC interrupt: 0x%x\\n", (UINT32)GicInterrupt));\r\n'
                   f"    {eoi}\r\n  }}\r\n}}\r\n").encode()
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / fw.GIC_SOURCE
            source.parent.mkdir(parents=True)
            source.write_bytes(snippet)
            fw.apply_gic_patch(Path(work), verify_only=True)
            self.assertEqual(source.read_bytes(), snippet)
            fw.apply_gic_patch(Path(work))
            staged = source.read_bytes()
            self.assertNotIn(b"\r", staged)
            branch = staged.decode().split("} else {")[1]
            self.assertEqual(branch.count(disable), 1)
            self.assertLess(branch.index(disable), branch.index(eoi))
            fw.apply_gic_patch(Path(work))
            self.assertEqual(source.read_bytes(), staged)

    def test_2_audio_service_and_hal_privilege_singleton_and_bounds(self):
        svc = (ROOT / "package/PadAudioService.cpp").read_text(encoding="utf-8")
        # Caller privilege check (admin or _coreaudiod UID 202) and singleton session guard
        self.assertIn("clientHasPrivilege(security, kIOClientPrivilegeAdministrator)", svc)
        self.assertIn("kCoreAudioUid = 202u", svc)
        self.assertIn("gActiveAudioClient", svc)
        self.assertIn("__atomic_compare_exchange_n(&gActiveAudioClient", svc)
        # Writable memory descriptor locking + safe copy, no raw physical write bypass
        self.assertIn("kIODirectionInOut", svc)
        self.assertIn("memory->prepare(kIODirectionInOut)", svc)
        self.assertIn("memory->readBytes(0, &seen, sizeof(seen))", svc)
        self.assertIn("memory->writeBytes(0, &bits, sizeof(bits))", svc)
        self.assertNotIn("phystokv(", svc)
        self.assertNotIn("pmap_find_pa(", svc)
        # Null checks on externalMethod / clientMemoryForType
        self.assertIn("if (!args) return kIOReturnBadArgument;", svc)
        self.assertIn("if (!options || !memory) return kIOReturnBadArgument;", svc)

        hal = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("if (!a || !out) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!a || !size) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!a || (size > 0 && !data)) return kAudioHardwareBadPropertySizeError;", hal)
        self.assertIn("if (gHost) gHost->PropertiesChanged(gHost, o, 2, changed);", hal)
        self.assertIn("if (!a || !outDataSize || (inDataSize > 0 && !outData)) return kAudioHardwareBadPropertySizeError;", hal)
        self.assertIn("if (!sampleTime || !hostTime || !seed) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!will || !inPlace) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!info || !main) return 0;", hal)
        self.assertIn("if (!gControl || offset == UINT64_MAX ||", hal)
        self.assertIn("memset(main, 0, (size_t)frames * inChannels() * sizeof(Float32));", hal)
        self.assertIn("if (!out) return E_POINTER;", hal)

    def test_3_keystore_privilege_kdf_lock_backoff_and_stack_wipes(self):
        ev = (ROOT / "package/keystore/NativeKeyStoreEvents.cpp").read_text(encoding="utf-8")
        probe = (ROOT / "package/keystore/PadKeyStoreProbe.cpp").read_text(encoding="utf-8")

        # Client privilege check on sensitive selectors
        self.assertIn("clientHasPrivilege(security, kIOClientPrivilegeAdministrator)", ev)
        self.assertGreaterEqual(ev.count("if (!clientPrivileged) { rc = kIOReturnNotPrivileged; break; }"), 10)

        # KDF serialization lock and backoff check prior to 16 MiB scratch allocation
        self.assertIn("struct KdfLockGuard", ev)
        self.assertIn("native_aks_kdf_lock", ev)
        self.assertIn("native_aks_kdf_lock", probe)
        self.assertGreaterEqual(ev.count("KdfLockGuard kdfGuard;"), 5)
        self.assertGreaterEqual(ev.count("blockedRemainingSec > 0u"), 5)

        # Stack temporary key buffers wiped before returning
        self.assertIn("unixnu::aks_crypto::wipeMemory(id, sizeof id);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(digest, sizeof digest);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(key, sizeof key);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(blob, sizeof blob);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(plain, sizeof plain);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(tag, sizeof tag);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(guuid, sizeof guuid);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(uuuid, sizeof uuuid);", ev)
        self.assertIn("volatile uint8_t *vp = loaded;", probe)

    def test_4_music_bridge_rejects_external_dyld_env_exemption(self):
        path = ROOT / "patches/xnu/opd2404-music-bridge-inject.patch"
        _verify_unified_diff_hunks(path)
        src = path.read_text(encoding="utf-8")
        self.assertIn('strncmp(cur, "DYLD_", 5) == 0', src)
        self.assertIn("has_external_dyld = true;", src)
        self.assertIn("opd2404_music_bridge_set_pid(cur_pid, false);", src)
        self.assertIn("opd2404_music_bridge_set_pid(cur_pid, true);", src)
        self.assertIn("opd2404_music_bridge_allowed(proc_pid(p))", src)

    def test_5_sysctl_suser_thermal_cap_camera_lock_and_dirent_bounds(self):
        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        for fn in (
            "pad_camera_frame",
            "pad_dpu_ubwc_scanout_sysctl",
            "pad_timed_present_sysctl",
            "pad_relbuf_notify_sysctl",
            "pad_set_boolean",
            "pad_gpu_level_bound",
        ):
            m = re.search(rf"static int\s+{fn}\b.*?\n\}}", ks, re.S)
            self.assertIsNotNone(m, f"missing {fn} in KernelSupport.c")
            self.assertIn("proc_suser(current_proc())", m.group(0), f"{fn} missing proc_suser check")
        self.assertIn("opd2404_camera_snapshot_copy", ks)

        dcvs = (ROOT / "package/PadA750Dcvs.inc").read_text(encoding="utf-8")
        m = re.search(r"if \(!cooling && observed\) \{.*?\}", dcvs, re.S)
        self.assertIsNotNone(m)
        block = m.group(0)
        idx_min = block.find("opd2404_gpu_min_level")
        idx_cap = block.find("if (target > activeCap) target = activeCap;")
        self.assertGreater(idx_min, 0)
        self.assertGreater(idx_cap, idx_min, "activeCap must clamp target after minLvl floor")

        cam = (ROOT / "package/PadCamera.cpp").read_text(encoding="utf-8")
        self.assertIn("IOLock  *snapLock = nullptr;", cam)
        self.assertIn("gCam.snapLock = IOLockAlloc();", cam)
        self.assertIn("opd2404_camera_snapshot_copy(", cam)
        self.assertGreaterEqual(cam.count("IOLockLock(gCam.snapLock)"), 3)

        reclaim = ROOT / "patches/xnu/opd2404-assets-staging-reclaim.patch"
        _verify_unified_diff_hunks(reclaim)
        rsrc = reclaim.read_text(encoding="utf-8")
        self.assertGreaterEqual(rsrc.count("de->d_reclen < hdr_len || de->d_reclen > used - at"), 2)
        self.assertGreaterEqual(rsrc.count("(size_t)de->d_namlen <= max_namlen"), 2)
        self.assertGreaterEqual(rsrc.count("if (plen <= 0 || plen >= MAXPATHLEN)"), 2)

    def test_6_boot_switch_hardening(self):
        bootd_plist = (ROOT / "userland/boot-switch/org.opd2404.bootd.plist").read_text(encoding="utf-8")
        healthy_plist = (ROOT / "userland/boot-switch/org.opd2404.boot-healthy.plist").read_text(encoding="utf-8")
        self.assertNotIn("/usr/local/bin", bootd_plist)
        self.assertNotIn("/usr/local/bin", healthy_plist)
        self.assertIn("/private/var/ngpu/bin/boot-switch", bootd_plist)
        self.assertIn("/private/var/ngpu/bin/boot-switch", healthy_plist)

        bs = (ROOT / "userland/boot-switch/boot-switch.c").read_text(encoding="utf-8")
        self.assertIn('lstat("/Library/LaunchAgents", &dir_st)', bs)
        self.assertIn('open("/Library/LaunchAgents", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)', bs)
        self.assertIn("dir_st.st_uid != 0 || (dir_st.st_mode & 0022)", bs)
        # bootstrap_agent must verify launchctl print after bootstrap before marking done
        self.assertIn('(void)run_launchctl("bootstrap", domain, agent);', bs)
        self.assertIn('return run_launchctl("print", target, NULL);', bs)
        self.assertIn("char nvmem_path[PATH_MAX];", bs)

        sh = (ROOT / "userland/boot-switch/android/pad-boot-switch.sh").read_text(encoding="utf-8")
        self.assertTrue(sh.startswith("#!/system/bin/sh\n"))
        self.assertIn("PATH=/system/bin:/vendor/bin", sh)
        self.assertIn("export PATH", sh)

    def test_7_backlight_min_visible_floor_and_als_no_color_channels(self):
        bl = (ROOT / "package/PadBacklightService.cpp").read_text(encoding="utf-8")
        self.assertIn("constexpr uint32_t kMinVisibleLevel = 2u;", bl)
        self.assertIn("{ 0x0000000u, kMinVisibleLevel, 2330u }", bl)
        self.assertIn("if (fixed <= 0) return kMinVisibleLevel;", bl)
        self.assertIn("if (!asleep && goal < kMinVisibleLevel)", bl)

        als = (ROOT / "package/PadAlsHid.inc").read_text(encoding="utf-8")
        self.assertIn('setProperty("ColorSupport", false)', als)
        self.assertIn('setProperty("NumberOfColorChannels", 0ULL, 32u)', als)


class BoardIdentityTests(unittest.TestCase):
    def read_identity(self, adt, ecid):
        nodes = {}
        self.assertEqual(assemble._walk_adt(adt, 0, (), nodes)[0], len(adt))

        def prop(name, path=("chosen",)):
            off, length = nodes[path][3][name]
            return bytes(adt[off:off + length])

        self.assertEqual(prop("unique-chip-id"), ecid)
        serial = prop("serial-number", ())
        mlb = prop("mlb-serial-number", ())
        self.assertRegex(serial, rb"^[0-9A-HJKMNP-TV-Z]{10}\x00$")
        self.assertRegex(mlb, rb"^[0-9A-HJKMNP-TV-Z]{17}\x00$")
        self.assertEqual(prop("mlb-serial-number"), mlb)
        rom = prop("mac-address-wifi0")
        self.assertEqual(len(rom), 6)
        self.assertTrue(any(rom))
        bank = prop("nvram-proxy-data")
        self.assertEqual(len(bank), 65536)
        for name, expected in (("nvram-bank-size", len(bank)), ("nvram-bank-count", 1),
                               ("nvram-current-bank", 0), ("nvram-raw", 0)):
            self.assertEqual(prop(name), struct.pack("<I", expected))
        self.assertEqual(struct.unpack_from("<IIIBBBBII", bank),
                         (0x4E565633, 65536, 1, 0, 0, 1, 0, 16384, 49152))
        at = 24
        for name, value in ((b"MLB\0", mlb[:-1]), (b"ROM\0", rom)):
            header = struct.unpack_from("<HBBIII16sI", bank, at)
            self.assertEqual(header, (0x55AA, 0x7F, 0, 0, len(name), len(value),
                                      bytes.fromhex("4D1EDE0538C74A6A9CC64BCCA8B38C14"), zlib.crc32(value)))
            at += 36
            self.assertEqual(bank[at:at + len(name) + len(value)], name + value)
            at += len(name) + len(value)
        self.assertEqual(bank[at:], b"\xff" * (len(bank) - at))
        return serial[:-1].decode(), mlb[:-1].decode(), rom

    def test_install_keeps_prebuilt_slot_layout_and_existing_ecid_algorithm(self):
        template, slots = make_valid_adt_template()
        prebuilt.audit_adt_template(template, slots)
        self.assertEqual(len(assemble.derive_device_identity("template")["board_serial"]), 12)
        bad_slots = dict(slots, board_serial=[slots["board_serial"][0] + 1])
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_adt_template(template, bad_slots)
        identity = assemble.derive_device_identity("test-tablet")
        self.assertEqual(identity, assemble.derive_device_identity("test-tablet"))
        other = assemble.derive_device_identity("another-tablet")
        for field in ("board_serial", "mlb"):
            self.assertNotEqual(identity[field], other[field])
        seed = hashlib.sha256(b"test-tablet").digest()
        expected = bytearray(hashlib.sha256(b"caihong/ecid\0" + seed).digest()[:8])
        expected[0] |= 1
        self.assertEqual(bytes.fromhex(identity["unique_chip_id"]), expected)
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            boot = stage / "boot"
            boot.mkdir()
            (boot / "kernel.macho.adt").write_bytes(template)
            (boot / "identity-offsets.json").write_text(json.dumps(slots), encoding="utf-8")
            (stage / "root-policies.bin").write_bytes(b"fixture")
            plan = SimpleNamespace(identity=identity, require_device_inputs=False, root_device=None,
                                   boot_device=None, apple_cache_dir=stage, preserve_previous_efi=False,
                                   reference_utc=None, reference_utc_anchor=None)
            with (patch.object(assemble.root_policy, "load", return_value={}),
                  patch.object(assemble.device_firmware, "collect_rtc_calibration_blob", return_value=None)):
                assemble._stamp(plan, stage, verified_fw={})
            adt = bytearray((stage / "board.adt").read_bytes())
            self.assertEqual((boot / "kernel.macho.adt").read_bytes(), template)
        serial, mlb, rom = self.read_identity(adt, expected)
        self.assertEqual((serial, mlb), (identity["board_serial"], identity["mlb"]))
        self.assertEqual(rom.hex(":"), identity["wifi_mac"])
        installed = bytes(adt)
        pad_adt_identity.apply_board_identity(adt)
        self.assertEqual(adt, installed)

    def test_offline_upgrade_uses_installed_ecid_for_both_adt_and_result(self):
        ecid = bytes.fromhex("0102030405060708")
        old, _ = make_valid_adt_template(chip_id_bytes=ecid)
        template, slots = make_valid_adt_template()

        def copy_efi(command, *, check):
            self.assertEqual(command[0], "mcopy")
            self.assertTrue(check)
            payloads = command[-1] / "UniXNU/Payloads"
            payloads.mkdir(parents=True)
            (payloads / "kernel.macho.adt").write_bytes(old)
            (payloads / "kernel.macho.vroot").write_bytes(b"installed policy")

        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            boot = stage / "boot"
            boot.mkdir()
            (boot / "kernel.macho.adt").write_bytes(template)
            (boot / "identity-offsets.json").write_text(json.dumps(slots), encoding="utf-8")
            plan = SimpleNamespace(identity=assemble.derive_device_identity("test-tablet"),
                                   require_device_inputs=False, root_device=None, boot_device=None,
                                   apple_cache_dir=stage, preserve_previous_efi=True,
                                   reference_utc=None, reference_utc_anchor=None)
            self.assertNotEqual(bytes.fromhex(plan.identity["unique_chip_id"]), ecid)
            with (patch.object(assemble.root_policy, "load", return_value={}),
                  patch.object(assemble.device_firmware, "collect_rtc_calibration_blob", return_value=None),
                  patch.object(assemble.subprocess, "run", side_effect=copy_efi)):
                assemble._stamp(plan, stage, verified_fw={})
            self.assertEqual((stage / "root.vroot").read_bytes(), b"installed policy")
            serial, mlb, rom = self.read_identity((stage / "board.adt").read_bytes(), ecid)
        self.assertEqual(bytes.fromhex(plan.identity["unique_chip_id"]), ecid)
        self.assertEqual((serial, mlb), (plan.identity["board_serial"], plan.identity["mlb"]))
        self.assertEqual(rom.hex(":"), plan.identity["wifi_mac"])
        self.assertEqual(assemble.apple_identity_from_ecid(ecid), dict(board_serial=serial, mlb=mlb))

    def test_online_upgrade_migrates_legacy_identity_without_changing_ecid(self):
        ecid = bytes.fromhex("1122334455667788")
        old = bytearray(make_valid_adt_template(chip_id_bytes=ecid)[0])
        assemble._set_adt_property(old, (), "serial-number", b"OPD123456789\0")
        assemble._set_adt_property(old, ("chosen",), "nvram-proxy-data", bytes(32768))
        assemble._set_adt_property(old, ("chosen",), "opd2404-a750-gmu-fw", b"firmware")
        template, _ = make_valid_adt_template()
        merged = macos_online_update.inherit_adt_from_previous(template, old)
        self.assertIn(b"firmware", merged)
        serial, mlb, rom = self.read_identity(merged, ecid)
        self.assertEqual(rom[0] & 3, 2)
        direct = pad_adt_identity.apply_board_identity(old)
        self.assertEqual(direct, dict(board_serial=serial, mlb=mlb))
        self.assertEqual(self.read_identity(old, ecid), (serial, mlb, rom))
        again = macos_online_update.inherit_adt_from_previous(template, merged)
        self.assertEqual(self.read_identity(again, ecid), (serial, mlb, rom))

    def test_reject_missing_zero_or_short_ecid_before_changes(self):
        for ecid in (b"", bytes(8), b"1234567"):
            with self.subTest(ecid=ecid):
                original, _ = make_valid_adt_template(chip_id_bytes=ecid)
                adt = bytearray(original)
                with self.assertRaisesRegex(ValueError, "unique-chip-id"):
                    pad_adt_identity.apply_board_identity(adt)
                self.assertEqual(adt, original)
                with self.assertRaisesRegex(ValueError, "unique-chip-id"):
                    macos_online_update.inherit_adt_from_previous(original, original)

    def test_coreos_marker_whitelist_and_legacy_ota_transition_migration(self):
        # 1) assemble._compose_components 精准放行 coreos/.opd2404-os-name (b"1\n")，拒绝篡改内容与其他 coreos/* 文件
        from scripts import stage_pad_dualmode as stage

        with tempfile.TemporaryDirectory() as work:
            stage_dir = Path(work)
            addon = stage_dir / "userland/addon"
            vendor = stage_dir / "vendor/addon"
            addon.mkdir(parents=True)
            vendor.mkdir(parents=True)
            (stage_dir / "userland/cdhashes.json").write_text("[]", encoding="utf-8")
            (addon / "bin").mkdir()
            (addon / "bin/dummy").write_bytes(b"ok")
            marker = addon / stage.COREOS_MARKER
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_bytes(b"1\n")
            fake_tc = {k: stage_dir / f"{k}.tc" for k in assemble.TRUST}
            for p in fake_tc.values():
                p.write_bytes(b"")

            with patch.object(assemble, "merge_compacted_trustcache", return_value=None):
                assemble._compose_components(fake_tc, stage_dir, install_id=None)
            parsed = macos_online_update.parse_ngpuadd2_entries(stage_dir / "addon.bin")
            self.assertEqual(parsed[stage.COREOS_MARKER], (0o644, b"1\n"))

            # 篡改标记内容必须拒绝
            marker.write_bytes(b"bad\n")
            with self.assertRaisesRegex(ValueError, "coreos"):
                with patch.object(assemble, "merge_compacted_trustcache", return_value=None):
                    assemble._compose_components(fake_tc, stage_dir, install_id=None)

            # 任意其他 coreos/* 文件（例如伪造 SystemVersion.plist）必须拒绝
            marker.write_bytes(b"1\n")
            (addon / "coreos/SystemVersion.plist").write_bytes(b"<plist/>")
            with self.assertRaisesRegex(ValueError, "coreos"):
                with patch.object(assemble, "merge_compacted_trustcache", return_value=None):
                    assemble._compose_components(fake_tc, stage_dir, install_id=None)

        # 2) 模拟旧版 v0.6.63-beta.1 (ffb995b) 在线升级遗留的旧格式 ESP ADT：
        #    首次启动由 boot-healthy 触发 pad-update --migrate-esp-identity 原子幂等迁移至新版身份与 64 KiB V3 NVRAM
        ecid = bytes.fromhex("2233445566778899")
        legacy_adt = bytearray(make_valid_adt_template(chip_id_bytes=ecid)[0])
        assemble._set_adt_property(legacy_adt, (), "serial-number", b"OPD123456789\0")
        assemble._set_adt_property(legacy_adt, ("chosen",), "nvram-proxy-data", bytes(32768))
        assemble._set_adt_property(legacy_adt, ("chosen",), "opd2404-a750-gmu-fw", b"keep-fw")
        with tempfile.TemporaryDirectory() as work:
            esp = Path(work) / "esp"
            payloads = esp / "EFI/UniXNU/Payloads"
            payloads.mkdir(parents=True)
            (payloads / "kernel.macho.adt").write_bytes(bytes(legacy_adt))
            for sibling in ("kernel.macho", "kernel.macho.gpuaddon", "kernel.macho.trustcache", "kernel.macho.vroot"):
                (payloads / sibling).write_bytes(b"stub")

            # --migrate-esp-identity --dry-run 必须只读预检，绝不写入 ESP（P2-05）
            dry_rc = macos_online_update.main([
                "--migrate-esp-identity",
                "--dry-run",
                "--esp-dir", str(esp),
                "--cache-dir", str(Path(work) / "cache"),
            ])
            self.assertEqual(dry_rc, 0)
            self.assertEqual((payloads / "kernel.macho.adt").read_bytes(), bytes(legacy_adt))

            first = macos_online_update.migrate_esp_identity_if_needed(esp_dir=esp, cache_dir=Path(work) / "cache")
            self.assertTrue(first["ok"])
            self.assertTrue(first["migrated"])
            migrated_bytes = (payloads / "kernel.macho.adt").read_bytes()
            self.assertIn(b"keep-fw", migrated_bytes)
            serial, mlb, rom = self.read_identity(migrated_bytes, ecid)
            self.assertEqual(len(serial), 10)
            self.assertEqual(len(mlb), 17)
            self.assertEqual(rom[0] & 3, 2)

            # 第二次执行必须幂等零改写
            second = macos_online_update.migrate_esp_identity_if_needed(esp_dir=esp, cache_dir=Path(work) / "cache")
            self.assertTrue(second["ok"])
            self.assertFalse(second["migrated"])
            self.assertEqual((payloads / "kernel.macho.adt").read_bytes(), migrated_bytes)

            # CLI 入口 --migrate-esp-identity 返回 0
            rc = macos_online_update.main([
                "--migrate-esp-identity",
                "--esp-dir", str(esp),
                "--cache-dir", str(Path(work) / "cache"),
            ])
            self.assertEqual(rc, 0)

        healthy_plist = (ROOT / "userland/boot-switch/org.opd2404.boot-healthy.plist").read_text(encoding="utf-8")
        self.assertIn("/private/var/ngpu/bin/pad-update --migrate-esp-identity", healthy_plist)
        self.assertNotIn("/usr/local/bin", healthy_plist)


if __name__ == "__main__":
    unittest.main()
