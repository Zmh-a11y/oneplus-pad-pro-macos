# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Issue #25 回归测试：StorageKit 卷组动态合成、fence 等待防早退与 UBWC4 锚点复用清理。"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SERIES_PATH = REPO_ROOT / "patches" / "xnu" / "series"
PATCH_PATH = REPO_ROOT / "patches" / "xnu" / "opd2404-storagekit-volume-group.patch"
BUILD_DISPLAY_PATH = REPO_ROOT / "scripts" / "build_pad_display.py"
UBWC_HEADER_PATH = REPO_ROOT / "package" / "PadDpuUbwc.h"
CACHE_RANGES_PATH = REPO_ROOT / "package" / "PadA750CacheRanges.inc"

EXCLUDED_VOLGROUP_DAEMONS = (
    "diskutil",
    "storagekitd",
    "diskmanagementd",
    "diskarbitrationd",
    "apfsd",
    "APFSUserAgent",
    "Disk Utility",
    "fsck_apfs",
    "mount_apfs",
    "newfs_apfs",
    "opendirectoryd",
    "sysadminctl",
    "fdesetup",
    "odutil",
)

EXCLUDED_SIBLING_DAEMONS = (
    "DiskManagementSubscriber",
    "DiskArbitrationAgent",
    "system_profiler",
    "System Information",
    "ioreg",
)

DATA_ONLY_SIBLING_DAEMONS = (
    "Storage",
    "StorageManagementService",
    "StorageSettingsIntentsExtension",
    "StorageDESSD",
    "StorageDESDXC",
    "diskspaced",
    "storaged",
)

WSL_REF_TREE = (
    "/var/tmp/opd2404-build/repo/out/build/opd2404/"
    "macos-27.3-26C5035r/opd2404_macos/storage-ufs-edge/tree/.cache/xnu-work"
)


def _find_cxx_runner() -> tuple[list[str], bool] | None:
    """返回可用 C++ 编译器前缀；在 Windows 下可回退至 WSL2 g++/clang++。"""
    for tool in ("g++", "clang++", "c++"):
        path = shutil.which(tool)
        if path:
            return ([path], False)
    if os.name == "nt" and shutil.which("wsl"):
        probe = subprocess.run(
            ["wsl", "-u", "root", "-e", "sh", "-c", "command -v g++ || command -v clang++"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            return (["wsl", "-u", "root", "-e", probe.stdout.strip()], True)
    return None


class TestIssue25StorageKitAndWebRender(unittest.TestCase):
    def test_storagekit_patch_listed_and_clean(self) -> None:
        series_lines = [
            line.strip()
            for line in SERIES_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn("opd2404-storagekit-volume-group.patch", series_lines)
        self.assertIn("opd2404-vmm-hide-apple-bt-airdrop.patch", series_lines)
        self.assertGreater(
            series_lines.index("opd2404-storagekit-volume-group.patch"),
            series_lines.index("opd2404-vmm-hide-apple-bt-airdrop.patch"),
        )

        patch_bytes = PATCH_PATH.read_bytes()
        self.assertNotIn(b"\r\n", patch_bytes, "补丁必须使用纯 LF 换行")
        patch_text = patch_bytes.decode("utf-8")
        self.assertIn("APSL-2.0", patch_text)

        # 确认 IOKitBSDInit.cpp 部分不再静态 setProperty 写卷组属性或跨容器 attachToParent
        bsd_section = ""
        uc_section = ""
        for part in patch_text.split("diff --git a/"):
            if part.startswith("iokit/bsddev/IOKitBSDInit.cpp"):
                bsd_section = part
            elif part.startswith("iokit/Kernel/IOUserClient.cpp"):
                uc_section = part
        self.assertTrue(bsd_section, "补丁必须修改 iokit/bsddev/IOKitBSDInit.cpp")
        self.assertIn("+extern \"C\" void opd2404_register_apfs_volume_group", bsd_section)
        self.assertIn("+\t\t\topd2404_register_apfs_volume_group(sys_vol, base_vol, data_vol,", bsd_section)
        self.assertIn("-static void\n-native_set_apfs_volume_group_props", bsd_section)
        self.assertIn("-\t\t\t\tdata_vol->attachToParent(sys_container, gIOServicePlane);", bsd_section)
        self.assertIn("-\t\t\t\tsys_vol->attachToParent(data_container, gIOServicePlane);", bsd_section)
        self.assertIn("-\t\t\t\t\tdata_vol->attachToParent(base_container, gIOServicePlane);", bsd_section)
        # 确保 IOKitBSDInit.cpp 新增行不含 setProperty 或 attachToParent
        bsd_added = "\n".join(
            line[1:]
            for line in bsd_section.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        )
        self.assertNotIn("setProperty", bsd_added)
        self.assertNotIn("attachToParent", bsd_added)

        # 确认 IOUserClient.cpp 覆盖 4 个入口并排除全部 7 个磁盘管理进程
        self.assertTrue(uc_section, "补丁必须修改 iokit/Kernel/IOUserClient.cpp")
        for fn in (
            "IOCopyPropertyCompatible",
            "is_io_registry_entry_create_iterator",
            "is_io_registry_entry_get_property_recursively",
            "is_io_registry_entry_get_properties_bin_buf",
            "is_io_registry_entry_get_child_iterator",
            "opd2404_wrap_synthetic_sibling_iterator",
        ):
            self.assertIn(fn, uc_section)
        self.assertIn("kIORegistryIterateParents", uc_section)
        self.assertIn("OSCollectionIterator::withCollection", uc_section)
        self.assertIn("IOUserIterator::withIterator", uc_section)
        self.assertIn("proc_selfname", uc_section)
        self.assertIn("opd2404_caller_excluded_from_synthetic_volgroup", uc_section)
        self.assertIn("opd2404_caller_excluded_from_synthetic_sibling", uc_section)
        self.assertIn("opd2404_caller_prefers_data_container_only_sibling", uc_section)
        self.assertIn("opd2404_volgroup_prop_needs_override", uc_section)
        self.assertIn("data_media", uc_section)
        self.assertIn("opd2404_is_data_media_entry", uc_section)
        self.assertIn('"AppleAPFSMedia"', uc_section)
        self.assertIn('"Base"', uc_section)
        self.assertIn('"BSD Unit"', uc_section)
        self.assertIn('"00000000-0000-0000-0000-000000000000"', uc_section)
        # 确保 IOCopyPropertyCompatible 不再在 copyProperty 后无条件提前 return 而跳过全零属性覆写
        self.assertIn("-\tif (obj) {\n-\t\treturn obj;\n+\tif (!obj) {", uc_section)
        for daemon in (*EXCLUDED_VOLGROUP_DAEMONS, *EXCLUDED_SIBLING_DAEMONS, *DATA_ONLY_SIBLING_DAEMONS):
            self.assertIn(f'"{daemon}"', uc_section)
        # StorageManagementService 须位于 kDataOnlySibling 中（仅在 Data 容器可见 System 卷，消除 SYS: 0 且不重复）
        kdata_block = uc_section.split("kDataOnlySibling[] = {", 1)[1].split("};", 1)[0]
        kexcl_block = uc_section.split("kExcluded[] = {", 1)[1].split("};", 1)[0]
        kexcl_sib_block = uc_section.split("kExcludedSibling[] = {", 1)[1].split("};", 1)[0]
        self.assertIn('"StorageManagementService"', kdata_block)
        self.assertNotIn('"StorageManagementService"', kexcl_block)
        self.assertNotIn('"StorageManagementService"', kexcl_sib_block)
        # 不再向 14.4 GB 只读底座容器 base_container 注入 data_vol
        self.assertNotIn("base_container", uc_section)
        self.assertIn("!data_only && entry == gOpd2404VolGroup.sys_container", uc_section)

    def test_storagekit_patch_applies_zero_fuzz_on_reference_tree(self) -> None:
        if not shutil.which("wsl"):
            self.skipTest("当前环境无 WSL2，跳过 XNU 参考树实测")
        drive = PATCH_PATH.resolve().drive[0].lower()
        wsl_patch_path = f"/mnt/{drive}{PATCH_PATH.resolve().as_posix()[2:]}"
        script = f"""
import shutil, subprocess
from pathlib import Path
ref = Path({WSL_REF_TREE!r})
if not (ref / 'iokit/bsddev/IOKitBSDInit.cpp').exists():
    print('MISSING_REF')
    raise SystemExit(0)
patch_file = {wsl_patch_path!r}
verify = Path('/var/tmp/opd2404-issues-23-24-25/sub25-unittest-apply')
if verify.exists():
    shutil.rmtree(verify)
try:
    (verify / 'iokit/bsddev').mkdir(parents=True)
    (verify / 'iokit/Kernel').mkdir(parents=True)
    for rel in ('iokit/bsddev/IOKitBSDInit.cpp', 'iokit/Kernel/IOUserClient.cpp'):
        shutil.copy2(ref / rel, verify / rel)
    res = subprocess.run(['patch', '-p1', '--fuzz=0', '--dry-run', '-i', patch_file],
                         cwd=verify, capture_output=True, text=True)
    print(res.stdout)
    print(res.stderr)
    raise SystemExit(res.returncode)
finally:
    if verify.exists():
        shutil.rmtree(verify)
"""
        run = subprocess.run(["wsl", "-u", "root", "-e", "python3", "-"], input=script, text=True, capture_output=True)
        if "MISSING_REF" in run.stdout:
            self.skipTest("WSL2 只读 XNU 参考树不可用")
        self.assertEqual(run.returncode, 0, f"patch --fuzz=0 失败:\n{run.stdout}\n{run.stderr}")

    def test_fence_query_negative_does_not_abandon_active_wait(self) -> None:
        text = BUILD_DISPLAY_PATH.read_text(encoding="utf-8")
        self.assertNotIn(
            "if (hardware < 0) { padForgetSwapFence(request); return true; }",
            text,
            "等待 fence 期间遇到暂态查询 < 0 不得提前放弃",
        )
        self.assertIn(
            "if (hardware < 0 && !fenceCaptured && !fenceSince) { padForgetSwapFence(request); return true; }",
            text,
        )

    def test_cache_ranges_anchor_clear_and_stale_companion_wiring(self) -> None:
        text = CACHE_RANGES_PATH.read_text(encoding="utf-8")
        self.assertIn('extern "C" void opd2404_clear_ubwc_by_anchor(uint64_t anchor_pa)', text)
        self.assertIn("pad_dpu::clearByAnchor(padUbwcSurfaces, anchor_pa, &detached)", text)
        self.assertIn("pad_dpu::detachStaleCompanion(padUbwcSurfaces, physical, compDesc)", text)
        self.assertIn(
            "extern \"C\" void native_adreno_clear_ubwc_by_anchor(uint64_t anchor_pa)\n"
            "{\n"
            "    opd2404_clear_ubwc_by_anchor(anchor_pa);\n"
            "}",
            text,
        )
        self.assertNotIn(
            "extern \"C\" void native_adreno_clear_ubwc_by_anchor(uint64_t anchor_pa)\n"
            "{\n"
            "    opd2404_clear_ubwc_surface(anchor_pa);\n"
            "}",
            text,
        )

    def test_ubwc_cpp_unit_tests(self) -> None:
        runner = _find_cxx_runner()
        if runner is None:
            self.skipTest("当前环境无可用 C++ 编译器")
        cmd_prefix, use_wsl = runner
        header_path = UBWC_HEADER_PATH.resolve()
        if use_wsl:
            drive = header_path.drive[0].lower()
            inc_dir = f"/mnt/{drive}{header_path.parent.as_posix()[2:]}"
        else:
            inc_dir = str(header_path.parent)

        cpp_source = r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include "PadDpuUbwc.h"

class IOMemoryDescriptor {
public:
    int id = 0;
    int completed = 0;
    int released = 0;
    void complete() { ++completed; }
    void release() { ++released; }
};

int main() {
    using namespace pad_dpu;
    UbwcEntry table[128] = {};
    constexpr uint32_t kTotal = 16 * 1024 * 1024;
    constexpr uint32_t kOffset = 0x10000;
    constexpr uint32_t kPitch = 4096;
    constexpr uint32_t kFlagPitch = 256;
    constexpr uint64_t kAnchor = 0x10000000ULL;

    // 1. 注册 companion 后通过 clearByAnchor 清空并返回旧描述符
    IOMemoryDescriptor comp1{1, 0, 0};
    assert(registerUbwc(table, {kAnchor, &comp1, kTotal, kOffset, kPitch, kFlagPitch, 1}) == Registration::Added);
    IOMemoryDescriptor *detached = nullptr;
    assert(clearByAnchor(table, kAnchor, &detached) == AnchorClear::Companion);
    assert(detached == &comp1);
    detached->complete();
    detached->release();
    assert(comp1.completed == 1 && comp1.released == 1);
    assert(clearByAnchor(table, kAnchor, &detached) == AnchorClear::None);
    assert(detached == nullptr);

    // 2. 同一锚点物理页连续 200 次复用注册新 companion，旧 companion 均被置换清理，不耗尽 128 槽位表
    IOMemoryDescriptor comps[200];
    for (int i = 0; i < 200; ++i) {
        comps[i].id = 100 + i;
        IOMemoryDescriptor *stale = detachStaleCompanion(table, kAnchor, &comps[i]);
        if (i == 0) {
            assert(stale == nullptr);
        } else {
            assert(stale == &comps[i - 1]);
            stale->complete();
            stale->release();
        }
        assert(registerUbwc(table, {kAnchor, &comps[i], kTotal, kOffset, kPitch, kFlagPitch, 1}) == Registration::Added);
    }
    int occupied = 0;
    for (const auto &entry : table) {
        if (entry.physical) ++occupied;
    }
    assert(occupied == 1);
    for (int i = 0; i < 199; ++i) {
        assert(comps[i].completed == 1 && comps[i].released == 1);
    }
    assert(comps[199].completed == 0 && comps[199].released == 0);

    // 同一描述符不误摘除
    assert(detachStaleCompanion(table, kAnchor, &comps[199]) == nullptr);
    assert(registerUbwc(table, {kAnchor, &comps[199], kTotal, kOffset, kPitch, kFlagPitch, 1}) == Registration::Shared);
    // releaseDirect 仍跳过 companion
    assert(!releaseDirect(table, kAnchor));
    assert(clearByAnchor(table, kAnchor, &detached) == AnchorClear::Companion);
    assert(detached == &comps[199]);

    // 3. 原有 direct 条目不同 pitch 冲突仍返回 Rejected，clearByAnchor 按 users 递减
    constexpr uint64_t kDirect = 0x20000000ULL;
    assert(registerUbwc(table, {kDirect, nullptr, kTotal, kOffset, kPitch, kFlagPitch, 1}) == Registration::Added);
    assert(registerUbwc(table, {kDirect, nullptr, kTotal, kOffset, kPitch, kFlagPitch, 1}) == Registration::Shared);
    assert(registerUbwc(table, {kDirect, nullptr, kTotal, kOffset, kPitch + 256, kFlagPitch, 1}) == Registration::Rejected);
    assert(clearByAnchor(table, kDirect, &detached) == AnchorClear::None);
    assert(detached == nullptr);
    assert(clearByAnchor(table, kDirect, &detached) == AnchorClear::Direct);
    assert(detached == nullptr);

    std::puts("UBWC_UNIT_TESTS_OK");
    return 0;
}
"""
        if use_wsl:
            wsl_dir = "/var/tmp/opd2404-issues-23-24-25/sub25-ubwc-test"
            setup = subprocess.run(
                ["wsl", "-u", "root", "-e", "sh", "-c", f"rm -rf {wsl_dir} && mkdir -p {wsl_dir}"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(setup.returncode, 0, setup.stderr)
            try:
                src = f"{wsl_dir}/test_ubwc.cpp"
                bin_path = f"{wsl_dir}/test_ubwc"
                write = subprocess.run(
                    ["wsl", "-u", "root", "-e", "tee", src],
                    input=cpp_source,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(write.returncode, 0, write.stderr)
                compile_res = subprocess.run(
                    cmd_prefix + ["-std=c++17", "-Wall", "-Wextra", "-Werror", f"-I{inc_dir}", src, "-o", bin_path],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(compile_res.returncode, 0, compile_res.stderr)
                run_res = subprocess.run(["wsl", "-u", "root", "-e", bin_path], capture_output=True, text=True)
                self.assertEqual(run_res.returncode, 0, run_res.stderr)
                self.assertIn("UBWC_UNIT_TESTS_OK", run_res.stdout)
            finally:
                subprocess.run(["wsl", "-u", "root", "-e", "rm", "-rf", wsl_dir], capture_output=True)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "test_ubwc.cpp"
                bin_path = Path(tmp) / ("test_ubwc.exe" if os.name == "nt" else "test_ubwc")
                src.write_text(cpp_source, encoding="utf-8", newline="\n")
                compile_res = subprocess.run(
                    cmd_prefix + ["-std=c++17", "-Wall", "-Wextra", "-Werror", f"-I{inc_dir}", str(src), "-o", str(bin_path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(compile_res.returncode, 0, compile_res.stderr)
                run_res = subprocess.run([str(bin_path)], capture_output=True, text=True)
                self.assertEqual(run_res.returncode, 0, run_res.stderr)
                self.assertIn("UBWC_UNIT_TESTS_OK", run_res.stdout)


if __name__ == "__main__":
    unittest.main()
