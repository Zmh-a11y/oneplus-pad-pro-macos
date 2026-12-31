# SPDX-License-Identifier: BSD-2-Clause-Patent
"""回归验证：Apple ID BAA 降级、App Store VMM 隐藏全集、AuthServices 代理与 ROM/en0 一致性。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from installer import assemble, macos_seed  # noqa: E402
import build_pad_baa_compat as baa_builder  # noqa: E402
import build_pad_release as release_builder  # noqa: E402
import stage_pad_dualmode as stage_dualmode  # noqa: E402
from tests.synthetic_fixtures import make_valid_adt_template  # noqa: E402

VMM_PATCH = ROOT / "patches/xnu/opd2404-vmm-hide-apple-bt-airdrop.patch"
VMM_FILTER_PATCH = ROOT / "patches/xnu/upstream-macos-vmm-present-proc-filter.patch"
BAA_PATCH = ROOT / "patches/xnu/opd2404-baa-compat-inject.patch"
XNU_SERIES = ROOT / "patches/xnu/series"
BAA_SRC = ROOT / "package/baa-compat/BaaCompat.mm"
IDS_SRC = ROOT / "package/ids-compat/IdsCompat.mm"

EXPECTED_NEW_DAEMONS = (
    "appstored",
    "App Store",
    "amsaccountsd",
    "amsengagementd",
    "accountsd",
    "apsd",
    "identityservicesd",
)
EXPECTED_ROUND4_STORE_ACCOUNT_DAEMONS = (
    "appstoreagent",
    "AppStoreAgent",
    "appstorecomponentsd",
    "storeuid",
    "storeassetd",
    "installd",
    "system_installd",
    "installcoordinationd",
    "package_script_service",
    "FeatureAccessAgent",
    "appleaccountd",
    "cloudd",
    "itunescloudd",
    "passd",
    "familycircled",
    "cdpd",
    "FollowUpUI",
)
EXPECTED_EXISTING_APPLE_DAEMONS = (
    "akd",
    "adid",
    "fairplayd",
    "fairplaydeviceidentityd",
    "commerce",
    "storeaccountd",
    "storedownloadd",
)
EXPECTED_EXISTING_BT_AIRDROP_DAEMONS = (
    "bluetoothd",
    "BlueTool",
    "bluetoothaudiod",
    "coreaudiod",
    "audiomxd",
    "audioaccessoryd",
    "avconferenced",
    "callservicesd",
    "ControlCenter",
    "sharingd",
    "rapportd",
    "wifip2pd",
    "AirPlayXPCHelper",
    "AirPlayUIAgent",
)
EXPECTED_BAA_INJECT_DAEMONS = (
    "akd",
    "FeatureAccessAgent",
    "apsd",
    "amsaccountsd",
    "appstored",
    "accountsd",
    "appleaccountd",
)
FORBIDDEN_DAEMONS = (
    "watchdogd",
    "WindowServer",
    "launchd",
    "mobileactivationd",
    "prngseedd",
    "corebrightnessd",
    "Weather",
    # 严禁写入 16 字节 p_comm 截断名（kern.hv_vmm_present 使用 32 字节 proc_best_name/p_name 精确匹配）
    "identityservices",
    "fairplaydeviceid",
)
EXPECTED_DESKTOP_DISABLED = (
    "com.apple.watchdogd",
    "com.apple.mobileactivationd",
    "com.apple.prngseedd",
    "com.apple.security.xprotectd",
    "com.apple.endpointsecurity.endpointsecurityd",
    "com.apple.modelcatalogd",
)
AUTH_SERVICES_AGENT = "com.apple.AuthenticationServicesCore.AuthenticationServicesAgent"


def _verify_unified_diff_hunks(patch_path: Path) -> None:
    lines = patch_path.read_text(encoding="utf-8").splitlines()
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    found = 0
    i = 0
    while i < len(lines):
        match = hunk_re.match(lines[i])
        if not match:
            i += 1
            continue
        found += 1
        old_expected = int(match.group(2)) if match.group(2) is not None else 1
        new_expected = int(match.group(4)) if match.group(4) is not None else 1
        old_actual = 0
        new_actual = 0
        i += 1
        while i < len(lines) and not lines[i].startswith(("@@ ", "diff --git ", "--- ", "+++ ")):
            prefix = lines[i][:1]
            if prefix == " ":
                old_actual += 1
                new_actual += 1
            elif prefix == "-":
                old_actual += 1
            elif prefix == "+":
                new_actual += 1
            elif lines[i] != r"\ No newline at end of file":
                raise AssertionError(f"非法 diff 行 ({patch_path.name}:{i + 1}): {lines[i]!r}")
            i += 1
        if (old_actual, new_actual) != (old_expected, new_expected):
            raise AssertionError(
                f"{patch_path.name} hunk #{found} 行数不符: 声明 -{old_expected},+{new_expected}, "
                f"实际 -{old_actual},+{new_actual}"
            )
    if found == 0:
        raise AssertionError(f"{patch_path.name} 未包含任何 hunk")


def _extract_k_apple_auth_vmm_hide(patch_text: str) -> str:
    match = re.search(
        r"static const char kAppleAuthVmmHide\[\] =\s*\n((?:\+\s+\"[^\"]*\"\s*\n?)+)",
        patch_text,
    )
    if not match:
        raise AssertionError("未在补丁中找到 kAppleAuthVmmHide 字符串定义")
    parts = re.findall(r'"([^"]*)"', match.group(1))
    return "".join(parts)


def _make_baa_build(directory: Path) -> dict:
    """用最小 Mach-O 和真实签名生成隔离报告，无需 SDK 或已有构建。"""
    from scripts.build_pad_boot_switch import resign_macho_adhoc
    from tests.synthetic_fixtures import make_minimal_arm64_macho

    binaries = {}
    for spec in baa_builder.LIBS:
        path = directory / spec["rel"]
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = bytearray(make_minimal_arm64_macho())
        struct.pack_into("<I", raw, 12, 6)  # MH_DYLIB
        if spec["require_interpose"]:
            # 在加载命令后的预留空间声明空的 __DATA,__interpose 节，不含代码或函数指针。
            section = struct.pack("<16s16s48x", b"__interpose", b"__DATA")
            segment = struct.pack("<II16s40xII", 0x19, 72 + len(section), b"__DATA", 1, 0)
            command = segment + section
            count, size = struct.unpack_from("<II", raw, 16)
            offset = 32 + size
            if raw[offset:offset + len(command)] != bytes(len(command)):
                raise AssertionError("合成 Mach-O 缺少加载命令预留空间")
            raw[offset:offset + len(command)] = command
            struct.pack_into("<II", raw, 16, count + 1, size + len(command))
        path.write_bytes(raw)
        resign_macho_adhoc(path, spec["ident"], main_binary=False)
        binaries[spec["rel"]] = baa_builder.verify_dylib_and_cdhash(path, spec["ident"])

    primary, secondary = binaries.values()
    report = {
        "built": True,
        "target": "macos27",
        "arch": "arm64e",
        "cdhash": primary["cdhash"],
        "sha256": primary["sha256"],
        "bytes": primary["bytes"],
        "extra_cdhashes": [secondary["cdhash"]],
        "binaries": binaries,
        "files": {rel: hashlib.sha256((directory / rel).read_bytes()).hexdigest() for rel in binaries},
    }
    (directory / "report.json").write_text(json.dumps(report), encoding="utf-8")
    return report


class AppleIdAppStoreCompatTests(unittest.TestCase):
    def test_vmm_hide_patch_format_and_list_constraints(self):
        raw = VMM_PATCH.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"\n"))
        _verify_unified_diff_hunks(VMM_PATCH)

        series = [
            line.strip()
            for line in XNU_SERIES.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn(VMM_PATCH.name, series)

        text = raw.decode("utf-8")
        diff_body = text[text.index("diff --git"):]
        self.assertIn("proc_best_name(req->p)", diff_body)
        self.assertNotIn("p_comm", diff_body)

        hide_list = _extract_k_apple_auth_vmm_hide(text)
        tokens = hide_list.split(",")
        self.assertTrue(all(tokens), f"存在空进程名项: {tokens!r}")
        self.assertEqual(len(tokens), len(set(tokens)), f"存在重复进程名项: {tokens!r}")

        # proc_name_t 为 2 * MAXCOMLEN + 1 = 33 字节，最多容纳 32 字节进程名（不含终止 NUL）
        for token in tokens:
            self.assertLessEqual(
                len(token.encode("utf-8")),
                32,
                f"进程名超过 XNU proc_name_t 32 字节上限: {token!r}",
            )

        token_set = set(tokens)
        for name in (
            *EXPECTED_NEW_DAEMONS,
            *EXPECTED_ROUND4_STORE_ACCOUNT_DAEMONS,
            *EXPECTED_EXISTING_APPLE_DAEMONS,
            *EXPECTED_EXISTING_BT_AIRDROP_DAEMONS,
        ):
            self.assertIn(name, token_set, f"kAppleAuthVmmHide 缺少 {name!r}")

        for name in FORBIDDEN_DAEMONS:
            self.assertNotIn(name, token_set, f"kAppleAuthVmmHide 不应包含 {name!r}")

    @unittest.skipUnless(shutil.which("cc"), "需要主机 C 编译器")
    def test_vmm_hide_matcher_host_execution(self):
        # 名称匹配函数来自上游补丁，板级补丁提供实际条件、名单和命中后的上下文。
        upstream = VMM_FILTER_PATCH.read_text(encoding="utf-8")
        added = "\n".join(line[1:] for line in upstream.splitlines()
                          if line.startswith("+") and not line.startswith("+++"))
        start = added.index("static bool\nnative_vmm_present_hidden_in_list(")
        matcher = added[start:added.index("\n}", start) + 2]

        patch = VMM_PATCH.read_text(encoding="utf-8")
        hunk = patch[patch.index("@@ "):].splitlines()[1:]
        first = next(i for i, line in enumerate(hunk) if line.startswith("+"))
        policy = "\n".join(line[1:] for line in hunk[first:] if line.startswith(("+", " ")))
        must_hit = (*EXPECTED_NEW_DAEMONS, *EXPECTED_ROUND4_STORE_ACCOUNT_DAEMONS,
                    *EXPECTED_EXISTING_APPLE_DAEMONS, *EXPECTED_EXISTING_BT_AIRDROP_DAEMONS)
        must_miss = (*FORBIDDEN_DAEMONS, "", "appstore", "appstored2", "myappstored", "App",
                     "Store", "AppStore", "amsaccounts", "amsengagement", "accounts", "aps",
                     "pakd", "myadid", ",")

        c_src = f'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

{matcher}

struct sysctl_req {{ const char *p; }};
static const char *proc_best_name(const char *p) {{ return p; }}
static unsigned native_vmm_hide_hits;

static void check(const char *active_list, const char *name, bool hidden) {{
    struct sysctl_req request = {{name}}, *req = &request;
    int vmm_present = 1;
    unsigned before = native_vmm_hide_hits;
{policy}
    assert(vmm_present == !hidden);
    assert(native_vmm_hide_hits == before + (unsigned)hidden);
}}

int main(void) {{
    const char *must_hit[] = {{ {", ".join(map(json.dumps, must_hit))} }};
    const char *must_miss[] = {{ {", ".join(map(json.dumps, must_miss))} }};
    for (size_t i = 0; i < sizeof(must_hit) / sizeof(must_hit[0]); ++i)
        check("custom", must_hit[i], true);
    for (size_t i = 0; i < sizeof(must_miss) / sizeof(must_miss[0]); ++i)
        check("custom", must_miss[i], false);
    check("first,custom,last", "custom", true);
    check("first,custom,last", "cust", false);
    check("custom", NULL, false);
    check(NULL, "appstored", false);
    check("", "appstored", false);
    check("0", "appstored", false);
    check("none", "amsaccountsd", false);
    puts("PASS");
    return 0;
}}
'''
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / ("matcher.exe" if sys.platform == "win32" else "matcher")
            subprocess.run(
                ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", str(exe)],
                input=c_src.encode("utf-8"),
                check=True,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertEqual(res.stdout.strip(), "PASS")

    def test_authentication_services_agent_restored_in_user_disabled(self):
        # 与 PadCompanion.m:713 保持一致，防止 Issue #35 AMFI launch-type=0 崩溃循环
        self.assertEqual(macos_seed.DESKTOP_DISABLED, EXPECTED_DESKTOP_DISABLED)
        self.assertIn(AUTH_SERVICES_AGENT, macos_seed.USER_DISABLED)
        self.assertNotIn(AUTH_SERVICES_AGENT, macos_seed.DESKTOP_DISABLED)

        entries = {
            path: data
            for path, data, _mode, _uid, _gid in macos_seed.generate_seed_entries({})
        }
        disabled_sys = plistlib.loads(entries[macos_seed.DISABLED])
        disabled_user = plistlib.loads(entries[macos_seed.DISABLED_USER])

        for label in EXPECTED_DESKTOP_DISABLED:
            self.assertTrue(disabled_sys.get(label), f"DESKTOP_DISABLED 项丢失: {label}")
        self.assertNotIn(AUTH_SERVICES_AGENT, disabled_sys)
        self.assertTrue(disabled_user.get(AUTH_SERVICES_AGENT))

    def test_baa_and_ids_compat_sources_and_no_anisette_redirect(self):
        self.assertTrue(BAA_SRC.is_file())
        self.assertTrue(IDS_SRC.is_file())

        baa_text = BAA_SRC.read_text(encoding="utf-8")
        self.assertNotIn("\r", baa_text)
        # 生死红线：绝不重定向或干扰 OPD2404 原生 adid Anisette
        for forbidden in ("127.0.0.1:6969", "6969", "anisette_url", "unixnu_fetch_anisette_headers", "__attribute__((constructor))"):
            self.assertNotIn(forbidden, baa_text, f"BaaCompat.mm 含禁止内容: {forbidden}")
        for required in (
            "isStrongDeviceIdentitySupported",
            "_isProcessExemptedFromVMBAA",
            "_shouldExcludeBAAForProcessName:requestHostName:completion:",
            "refreshBAADeviceTokenWithCompletion:",
            "x-apple-baa-",
            "x-apple-host-baa-",
            "APSIdentityUtilities",
            "baaPushIdentityEnabled",
            "useMultiIdentityProvider",
            "deviceIdentitySupported",
            "albertIdentitySupported",
            "DeviceIdentityIsSupported",
            "DeviceIdentityUCRTAttestationSupported",
            '__DATA,__interpose',
            "isBaaCompatEnabledFast",
            "findNonRootMethod",
            "swizzleInstanceAndClass",
            'unsetenv("DYLD_INSERT_LIBRARIES")',
            "+ (void)load",
        ):
            self.assertIn(required, baa_text, f"BaaCompat.mm 缺少 {required}")
        self.assertNotIn("g_isApsd", baa_text, "APSIdentityUtilities hooks 应覆盖所有白名单进程")
        self.assertNotIn("(const void *)(uintptr_t)&hook_DeviceIdentity", baa_text)

        ids_text = IDS_SRC.read_text(encoding="utf-8")
        self.assertNotIn("\r", ids_text)
        self.assertIn("+ (void)load", ids_text)
        self.assertIn('dlsym(cc, "cckem_kyber1024")', ids_text)
        self.assertIn("swizzleNonRootMethod", ids_text)
        self.assertIn("g_origBaaIsDeviceIdentitySupportedClass", ids_text)
        self.assertIn("g_origFtIdsWantsBaaSigningClass", ids_text)
        self.assertIn("g_origIdsBaseWantsBaaSigningClass", ids_text)
        self.assertIn("g_origInitValWantsBaaSigningClass", ids_text)
        self.assertNotIn("__attribute__((constructor))", ids_text)

    def test_baa_compat_inject_patch_and_series_contract(self):
        raw = BAA_PATCH.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"\n"))
        _verify_unified_diff_hunks(BAA_PATCH)

        series = [
            line.strip()
            for line in XNU_SERIES.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn(BAA_PATCH.name, series)

        text = raw.decode("utf-8")
        for marker in (
            "opd2404_baa_compat_pids[64]",
            "& 63u",
            "opd2404_baa_compat_set_pid",
            "opd2404_baa_compat_consume_pid",
            '"baa-compat"',
            'DYLD_INSERT_LIBRARIES=/usr/lib/libunixnu_baa_compat.dylib',
            'strncmp(exec_path, "/System/Library/", 16) == 0',
            'strncmp(exec_path, "/usr/libexec/", 13) == 0',
            'strncmp(cur, "DYLD_", 5) == 0',
            "csblob_get_platform_binary(blob)",
            'strncmp(csid, kBaaIdPrefix, 10) == 0',
            '"com.apple."',
            "flags |= 0xbfULL;",
        ):
            self.assertIn(marker, text, f"opd2404-baa-compat-inject.patch 缺少 {marker}")
        for name in EXPECTED_BAA_INJECT_DAEMONS:
            self.assertIn(f'"{name}"', text, f"opd2404-baa-compat-inject.patch 缺少 {name}")

    def test_baa_compat_staging_and_release_wiring(self):
        self.assertIn("stage_baa_compat_into_addon", Path(stage_dualmode.__file__).read_text(encoding="utf-8"))
        release_src = Path(release_builder.__file__).read_text(encoding="utf-8")
        self.assertIn('"baa-compat"', release_src)
        self.assertIn("stage.stage_baa_compat_into_addon", release_src)
        self.assertIn("verify_dylib_and_cdhash", Path(baa_builder.__file__).read_text(encoding="utf-8"))
        baa_builder_src = Path(baa_builder.__file__).read_text(encoding="utf-8")
        self.assertIn("DeviceIdentity", baa_builder_src)
        self.assertIn("-weak_framework", baa_builder_src)
        self.assertIn("System/Library/PrivateFrameworks", baa_builder_src)
        self.assertIn("has_interpose", baa_builder_src)

        from tools import build_installer_img
        import build_pad_companion as companion_mod

        self.assertIn("build_pad_baa_compat", build_installer_img.RUNTIME["scripts"])
        self.assertIn("scripts/build_pad_baa_compat.py", companion_mod._UPDATE_BUNDLE_FILES)

        # 验证 0o644 源 dylib 在 Windows/POSIX 组装进 NGPUADD2 时保持 0o755 可执行权限
        import zlib
        from unittest.mock import patch
        from installer import prebuilt

        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp) / "baa-compat"
            report = _make_baa_build(build)
            primary, secondary = prebuilt.BAA_COMPAT_LIBS
            files = {}
            baa_hashes = []
            staged = stage_dualmode.stage_baa_compat_into_addon(files, baa_hashes, build, required=True)
            self.assertEqual(staged, report)
            self.assertEqual(set(files), {"lib/libunixnu_baa_compat.dylib", "lib/libunixnu_ids_compat.dylib"})
            self.assertTrue(staged["binaries"][primary]["has_interpose"])
            self.assertEqual(baa_hashes, [staged["binaries"][rel]["cdhash"] for rel in (primary, secondary)])
            self.assertEqual(len(set(baa_hashes)), 2)
            for rel, (mode, data) in files.items():
                self.assertEqual(mode, 0o755)
                self.assertEqual(data, (build / rel).read_bytes())
                self.assertEqual(staged["binaries"][rel]["mod_init_func"], 0)
                self.assertEqual(staged["binaries"][rel]["init_offsets"], 0)

            # 第二个库校验失败时也不能留下已暂存的第一个库或信任项。
            for rel in (primary, secondary):
                with self.subTest(tampered=rel):
                    bad_report = {**report, "files": {**report["files"], rel: "0" * 64}}
                    (build / "report.json").write_text(json.dumps(bad_report), encoding="utf-8")
                    rejected_files, rejected_hashes = {}, []
                    with self.assertRaisesRegex(ValueError, "SHA-256"):
                        stage_dualmode.stage_baa_compat_into_addon(rejected_files, rejected_hashes, build, required=True)
                    self.assertEqual(rejected_files, {})
                    self.assertEqual(rejected_hashes, [])

            stage_dir = Path(tmp) / "stage"
            addon = stage_dir / "userland/addon"
            (stage_dir / "vendor/addon").mkdir(parents=True)
            for rel, (_, data) in files.items():
                (addon / rel).parent.mkdir(parents=True, exist_ok=True)
                (addon / rel).write_bytes(data)
                (addon / rel).chmod(0o644)
            (stage_dir / "userland/cdhashes.json").write_text(json.dumps(baa_hashes), encoding="utf-8")
            fake_tc = {k: stage_dir / f"{k}.tc" for k in assemble.TRUST}
            for p in fake_tc.values():
                p.write_bytes(b"")
            with patch.object(assemble, "merge_compacted_trustcache", return_value=None):
                assemble._compose_components(fake_tc, stage_dir, install_id=None)
            blob = (stage_dir / "addon.bin").read_bytes()
            _, n_entries, _, _ = struct.unpack_from("<8sIIQ", blob, 0)
            pos = 24
            modes = {}
            for _ in range(n_entries):
                nlen, mode, _, clen = struct.unpack_from("<IIQQ", blob, pos)
                pos += 24
                ename = blob[pos : pos + nlen - 1].decode("utf-8")
                pos += nlen + (-nlen % 8)
                _ = zlib.decompress(blob[pos : pos + clen])
                pos += clen + (-clen % 8)
                modes[ename] = mode
            for rel in prebuilt.BAA_COMPAT_LIBS:
                self.assertEqual(modes.get(rel), 0o755, f"{rel} 应保持 0o755")

        # 伪造/含 __mod_init_func 的 dylib 必须被 verify_dylib_and_cdhash 拒绝
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.dylib"
            hdr = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0x80000002, 6, 1, 152, 0, 0)
            seg = bytearray(72)
            struct.pack_into("<II16s", seg, 0, 0x19, 152, b"__DATA")
            struct.pack_into("<I", seg, 64, 1)
            sect = bytearray(80)
            sect[:16] = b"__mod_init_func\0"
            bad.write_bytes(hdr + bytes(seg) + bytes(sect))
            with self.assertRaisesRegex(ValueError, "__mod_init_func"):
                baa_builder.verify_dylib_and_cdhash(bad, "org.unixnu.baa-compat")

    def test_nvram_rom_wifi_mac_matches_driver_fnv1a_en0(self):
        identity = assemble.derive_device_identity("compat-test-tablet")
        ecid = bytes.fromhex(identity["unique_chip_id"])
        # 与 WifiProbe.cpp boardMac() / ShengEthernet.cpp radioAddress() 逐字节对齐
        seed = struct.unpack("<Q", ecid)[0]
        h = 0xCBF29CE484222325
        for i in range(8):
            h = ((h ^ ((seed >> (8 * i)) & 0xFF)) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        expected = bytearray((h >> (8 * i)) & 0xFF for i in range(6))
        expected[0] = (expected[0] & 0xFE) | 0x02
        expected_rom = bytes(expected)

        self.assertEqual(assemble.wifi_mac_from_ecid(ecid), expected_rom)
        self.assertEqual(identity["wifi_mac"], expected_rom.hex(":"))

        # 即使旧 ADT 中遗留了历史 SHA256 mac-address-wifi0，apply_board_identity 也会将其统一收敛到与 en0 一致的 ROM
        adt_tpl, _ = make_valid_adt_template(chip_id_bytes=ecid)
        adt = bytearray(adt_tpl)
        stale_mac = bytes.fromhex("02AABBCCDDEE")
        assemble._set_adt_property(adt, ("chosen",), "mac-address-wifi0", stale_mac)
        codes = assemble.apply_board_identity(adt)
        self.assertEqual(set(codes), {"board_serial", "mlb"})

        nodes: dict = {}
        self.assertEqual(assemble._walk_adt(adt, 0, (), nodes)[0], len(adt))
        chosen = nodes[("chosen",)][3]
        off, length = chosen["mac-address-wifi0"]
        self.assertEqual(bytes(adt[off:off + length]), expected_rom)

        nv_off, nv_len = chosen["nvram-proxy-data"]
        bank = bytes(adt[nv_off:nv_off + nv_len])
        at = 24
        found = {}
        while at + 36 <= len(bank) and bank[at:at + 2] == b"\xAA\x55":
            _sig, _t, _r0, _r1, name_len, val_len, _guid, _crc = struct.unpack_from("<HBBIII16sI", bank, at)
            at += 36
            name = bank[at:at + name_len].rstrip(b"\0").decode("ascii")
            at += name_len
            found[name] = bank[at:at + val_len]
            at += val_len
        self.assertEqual(found["ROM"], expected_rom)
        self.assertEqual(found["MLB"], codes["mlb"].encode("ascii"))

        for bad in (b"", bytes(8), b"1234567"):
            with self.assertRaises(ValueError):
                assemble.wifi_mac_from_ecid(bad)


if __name__ == "__main__":
    unittest.main()
