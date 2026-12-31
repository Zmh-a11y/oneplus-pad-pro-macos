# SPDX-License-Identifier: BSD-2-Clause-Patent
"""问题 #3 回归测试：bindfs 根 vnode va_name 覆写与 LaunchServices 路径一致性。"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SERIES_PATH = REPO_ROOT / "patches" / "xnu" / "series"
EDGE_SERIES_PATH = REPO_ROOT / "patches" / "xnu" / "edge-series"
PATCH_PATH = REPO_ROOT / "patches" / "xnu" / "opd2404-bindfs-root-name.patch"
STAGE_DUALMODE_PATH = REPO_ROOT / "scripts" / "stage_pad_dualmode.py"


def _active_series(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _extract_added_lines(patch_text: str) -> str:
    return "\n".join(
        line[1:]
        for line in patch_text.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def _verify_unified_hunks(patch_text: str) -> None:
    hunks = list(re.finditer(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", patch_text, re.MULTILINE))
    assert hunks, "补丁必须包含至少一个 unified diff hunk"
    lines = patch_text.splitlines()
    cur_hunk = None
    old_cnt = 0
    new_cnt = 0
    expected_old = 0
    expected_new = 0
    for line in lines:
        m = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", line)
        if m:
            if cur_hunk is not None:
                assert old_cnt == expected_old, f"hunk {cur_hunk} old 行数不匹配: {old_cnt} != {expected_old}"
                assert new_cnt == expected_new, f"hunk {cur_hunk} new 行数不匹配: {new_cnt} != {expected_new}"
            cur_hunk = line
            expected_old = int(m.group(2))
            expected_new = int(m.group(4))
            old_cnt = 0
            new_cnt = 0
        elif cur_hunk is not None:
            if line.startswith(("diff --git ", "--- ", "+++ ")):
                assert old_cnt == expected_old, f"hunk {cur_hunk} old 行数不匹配: {old_cnt} != {expected_old}"
                assert new_cnt == expected_new, f"hunk {cur_hunk} new 行数不匹配: {new_cnt} != {expected_new}"
                cur_hunk = None
            elif line.startswith("+"):
                new_cnt += 1
            elif line.startswith("-"):
                old_cnt += 1
            elif line.startswith(" "):
                old_cnt += 1
                new_cnt += 1
    if cur_hunk is not None:
        assert old_cnt == expected_old, f"hunk {cur_hunk} old 行数不匹配: {old_cnt} != {expected_old}"
        assert new_cnt == expected_new, f"hunk {cur_hunk} new 行数不匹配: {new_cnt} != {expected_new}"


def _find_c_runner() -> tuple[list[str], bool] | None:
    for tool in ("cc", "gcc", "clang"):
        path = shutil.which(tool)
        if path:
            return ([path], False)
    if os.name == "nt" and shutil.which("wsl"):
        probe = subprocess.run(
            ["wsl", "-e", "sh", "-c", "command -v cc || command -v gcc || command -v clang"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            return (["wsl", "-e", probe.stdout.strip()], True)
    return None


class TestBindfsRootNameAndLS(unittest.TestCase):
    def test_patch_structure_and_series_ordering(self) -> None:
        self.assertTrue(PATCH_PATH.is_file(), "缺少 opd2404-bindfs-root-name.patch")
        raw = PATCH_PATH.read_bytes()
        self.assertNotIn(b"\r", raw, "补丁必须使用纯 LF 换行")
        self.assertTrue(raw.endswith(b"\n"), "补丁必须以 LF 结尾")

        text = raw.decode("utf-8")
        self.assertIn("SPDX-License-Identifier: BSD-2-Clause-Patent", text)
        self.assertIn("APSL-2.0", text)
        self.assertIn("diff --git a/bsd/miscfs/bindfs/bind_vnops.c b/bsd/miscfs/bindfs/bind_vnops.c", text)
        self.assertIn("diff --git a/bsd/miscfs/bindfs/bind_vfsops.c b/bsd/miscfs/bindfs/bind_vfsops.c", text)
        _verify_unified_hunks(text)

        # 确认 bind_vfsops.c 将三处稳定卷标识 FNV-1a 盐升级至 v2，促成无损升级淘汰旧 .csstore
        for old_salt, new_salt in (
            ('"unixnu-bindfs-fsid:"', '"unixnu-bindfs-fsid-v2:"'),
            ('"unixnu-bindfs-vol-uuid-hi:"', '"unixnu-bindfs-vol-uuid-v2-hi:"'),
            ('"unixnu-bindfs-vol-uuid-lo:"', '"unixnu-bindfs-vol-uuid-v2-lo:"'),
        ):
            self.assertIn(f"-", text)
            self.assertIn(old_salt, text)
            self.assertIn(new_salt, text)
            self.assertTrue(
                any(line.startswith("-") and not line.startswith("---") and old_salt in line for line in text.splitlines()),
                f"缺少删除旧盐行: {old_salt}",
            )
            self.assertTrue(
                any(line.startswith("+") and not line.startswith("+++") and new_salt in line for line in text.splitlines()),
                f"缺少新增 v2 盐行: {new_salt}",
            )

        main_series = _active_series(SERIES_PATH)
        edge_series = _active_series(EDGE_SERIES_PATH)
        self.assertEqual((main_series + edge_series).count("opd2404-bindfs-root-name.patch"), 1)
        self.assertIn("opd2404-bindfs-root-name.patch", main_series)
        # 既有顺序约束不得破坏
        self.assertEqual(
            main_series[main_series.index("opd2404-iris-video-service.patch") + 1],
            "opd2404-os-name-view.patch",
        )
        self.assertGreater(
            main_series.index("opd2404-storagekit-volume-group.patch"),
            main_series.index("opd2404-vmm-hide-apple-bt-airdrop.patch"),
        )
        self.assertIn("opd2404-hide-no-effaceable-storage.patch", main_series)

        # 兼容旧版 OTA：不得移除打包期 coreos/.opd2404-os-name 标记
        stage_text = STAGE_DUALMODE_PATH.read_text(encoding="utf-8")
        self.assertIn('COREOS_MARKER = "coreos/.opd2404-os-name"', stage_text)
        # 补丁不得触碰 opd2404-os-name-view.patch 或 stage_pad_dualmode.py
        self.assertNotIn("stage_pad_dualmode.py", text)
        self.assertNotIn("kern_exec.c", text)

    def test_patch_safety_contracts(self) -> None:
        text = PATCH_PATH.read_text(encoding="utf-8")
        added = _extract_added_lines(text)
        self.assertIn("bindfs_fixup_root_name", added)
        self.assertIn("VATTR_IS_ACTIVE(args->a_vap, va_name)", added)
        self.assertIn("VATTR_IS_SUPPORTED(args->a_vap, va_name)", added)
        self.assertIn("VATTR_CLEAR_SUPPORTED(", added)
        self.assertIn("VATTR_SET_SUPPORTED(", added)
        self.assertIn("MAXPATHLEN", added)
        self.assertIn("vap->va_name == NULL", added)
        # 严禁在 bindfs_getattr 中调用会重入 vnode 锁或死锁的函数
        code_only = re.sub(r"/\*.*?\*/", "", added, flags=re.S)
        code_only = re.sub(r"//[^\n]*", "", code_only)
        for forbidden in ("vfs_vnodecovered", "vnode_get(", "vnode_lookup(", "strnlen"):
            self.assertNotIn(forbidden, code_only, f"新增代码中不得出现 {forbidden}")

    def test_patch_dry_run_zero_fuzz_on_wsl_xnu(self) -> None:
        prefix = []
        if os.name == "nt":
            if not shutil.which("wsl"):
                self.skipTest("当前环境无 WSL2，跳过 XNU 源码树 dry-run")
            prefix = ["wsl", "-e"]
        elif not shutil.which("patch"):
            self.skipTest("当前环境无 patch")

        # 在运行 patch 的文件系统中选择第一个完整参考树。选中后应用失败必须报错。
        ref = os.environ.get("OPD2404_XNU_REF_TREE") or ""
        script = r"""
set -eu
for tree in "${2:-}" "${OPD2404_XNU_REF_TREE:-}" \
    "$PWD/.cache/xnu-work" "$PWD/sources/UniXNU/.cache/xnu-work" \
    "$PWD"/out/build/opd2404/*/*/*/tree/.cache/xnu-work \
    /var/tmp/opd2404-build*/repo/out/build/opd2404/*/*/*/tree/.cache/xnu-work
do
    [ -n "$tree" ] || continue
    [ -f "$tree/bsd/miscfs/bindfs/bind_vnops.c" ] || continue
    [ -f "$tree/bsd/miscfs/bindfs/bind_vfsops.c" ] || continue
    exec patch --dry-run --batch --forward --fuzz=0 -p1 -d "$tree" -i "$PWD/$1"
done
exit 77
"""
        run = subprocess.run(
            prefix + ["sh", "-s", "--", PATCH_PATH.relative_to(REPO_ROOT).as_posix(), ref],
            cwd=REPO_ROOT,
            input=script.encode(),
            capture_output=True,
        )
        if run.returncode == 77:
            self.skipTest("未找到 XNU 参考树，可设置 OPD2404_XNU_REF_TREE")
        self.assertEqual(run.returncode, 0, f"patch --dry-run --fuzz=0 失败:\n{run.stdout}\n{run.stderr}")
        self.assertIn(b"bind_vnops.c", run.stdout)
        self.assertIn(b"bind_vfsops.c", run.stdout)

    def test_fixup_root_name_c_behavior(self) -> None:
        runner = _find_c_runner()
        if runner is None:
            self.skipTest("当前环境无可用 C 编译器")
        cmd_prefix, use_wsl = runner

        added = _extract_added_lines(PATCH_PATH.read_text(encoding="utf-8"))
        start = added.index("static void\nbindfs_fixup_root_name(")
        end = added.index("\n}", start) + 2
        helper_src = added[start:end]

        c_src = f"""
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define MAXPATHLEN 1024
#define VNODE_ATTR_va_name (1ULL << 25)
#define VATTR_IS_ACTIVE(v, a) ((v)->va_active & VNODE_ATTR_##a)
#define VATTR_IS_SUPPORTED(v, a) ((v)->va_supported & VNODE_ATTR_##a)
#define VATTR_SET_SUPPORTED(v, a) ((v)->va_supported |= VNODE_ATTR_##a)
#define VATTR_CLEAR_SUPPORTED(v, a) ((v)->va_supported &= ~VNODE_ATTR_##a)

struct vfsstatfs {{
    char f_mntonname[MAXPATHLEN];
}};

struct mount {{
    struct vfsstatfs sp;
    int sp_is_null;
}};

struct vnode {{
    struct mount *mp;
    int is_root;
}};

struct vnode_attr {{
    uint64_t va_active;
    uint64_t va_supported;
    char *va_name;
}};

static struct mount *vnode_mount(struct vnode *vp) {{ return vp->mp; }}
static struct vfsstatfs *vfs_statfs(struct mount *mp) {{ return mp->sp_is_null ? NULL : &mp->sp; }}

{helper_src}

static void run_case(const char *mnton, const char *initial, const char *expected_name, int expected_supported) {{
    struct mount mp;
    memset(&mp, 0, sizeof(mp));
    strncpy(mp.sp.f_mntonname, mnton, MAXPATHLEN - 1);
    struct vnode vp = {{ .mp = &mp, .is_root = 1 }};

    char buf[MAXPATHLEN + 16];
    memset(buf, 0xA5, sizeof(buf));
    if (initial) {{
        strcpy(buf, initial);
    }}
    struct vnode_attr va = {{
        .va_active = VNODE_ATTR_va_name,
        .va_supported = VNODE_ATTR_va_name,
        .va_name = buf,
    }};

    bindfs_fixup_root_name(&vp, &va);
    if (expected_supported) {{
        assert(VATTR_IS_SUPPORTED(&va, va_name));
        assert(strcmp(buf, expected_name) == 0);
    }} else {{
        assert(!VATTR_IS_SUPPORTED(&va, va_name));
    }}
    /* 尾部哨兵不得被越界改写 */
    for (size_t i = MAXPATHLEN; i < sizeof(buf); ++i) {{
        assert((unsigned char)buf[i] == 0xA5);
    }}
}}

int main(void) {{
    /* 标准 bindfs 挂载点：覆写下层目录名 */
    run_case("/System/Library/CoreServices", "coreos", "CoreServices", 1);
    run_case("/System/Volumes/Preboot/Cryptexes/OS/System/Library/CoreServices", "coreos", "CoreServices", 1);
    run_case("/System/Library/Video/Plug-Ins", "video-plugins", "Plug-Ins", 1);
    run_case("/System/Library/Extensions", "GPUBundles", "Extensions", 1);
    run_case("/usr/lib", "lib", "lib", 1);
    run_case("/usr/sbin", "sbin", "sbin", 1);
    run_case("/private/preboot", "preboot", "preboot", 1);

    /* 尾斜杠与单段路径 */
    run_case("/System/Library/CoreServices/", "coreos", "CoreServices", 1);
    run_case("/System/Library/CoreServices///", "coreos", "CoreServices", 1);
    run_case("/a", "coreos", "a", 1);
    run_case("a", "coreos", "a", 1);
    run_case("a///", "coreos", "a", 1);

    /* 根路径与空路径：必须清除 supported 位，避免泄漏下层名字 */
    run_case("/", "coreos", NULL, 0);
    run_case("///", "coreos", NULL, 0);
    run_case("", "coreos", NULL, 0);

    /* 满长度 1023 字节组件：合法，且 NUL 终止不越界 */
    {{
        struct mount mp;
        memset(&mp, 0, sizeof(mp));
        memset(mp.sp.f_mntonname, 'x', MAXPATHLEN - 1);
        mp.sp.f_mntonname[MAXPATHLEN - 1] = '\\0';
        struct vnode vp = {{ .mp = &mp, .is_root = 1 }};
        char buf[MAXPATHLEN + 16];
        memset(buf, 0x5A, sizeof(buf));
        struct vnode_attr va = {{ .va_active = VNODE_ATTR_va_name, .va_supported = 0, .va_name = buf }};
        bindfs_fixup_root_name(&vp, &va);
        assert(VATTR_IS_SUPPORTED(&va, va_name));
        assert(strlen(buf) == MAXPATHLEN - 1);
        assert((unsigned char)buf[MAXPATHLEN] == 0x5A);
    }}

    /* 1024 字节无 NUL 且无斜杠：不得截断，不得越界，必须清除 supported */
    {{
        struct mount mp;
        memset(&mp, 0, sizeof(mp));
        memset(mp.sp.f_mntonname, 'z', MAXPATHLEN);
        struct vnode vp = {{ .mp = &mp, .is_root = 1 }};
        char buf[MAXPATHLEN + 16];
        memset(buf, 0x5A, sizeof(buf));
        strcpy(buf, "coreos");
        struct vnode_attr va = {{ .va_active = VNODE_ATTR_va_name, .va_supported = VNODE_ATTR_va_name, .va_name = buf }};
        bindfs_fixup_root_name(&vp, &va);
        assert(!VATTR_IS_SUPPORTED(&va, va_name));
        assert((unsigned char)buf[MAXPATHLEN] == 0x5A);
    }}

    /* 1024 字节无 NUL 但含前导 '/'：提取 basename，安全 NUL 终止 */
    {{
        struct mount mp;
        memset(&mp, 0, sizeof(mp));
        memset(mp.sp.f_mntonname, 'a', MAXPATHLEN);
        mp.sp.f_mntonname[MAXPATHLEN - 5] = '/';
        struct vnode vp = {{ .mp = &mp, .is_root = 1 }};
        char buf[MAXPATHLEN + 16];
        memset(buf, 0x5A, sizeof(buf));
        struct vnode_attr va = {{ .va_active = VNODE_ATTR_va_name, .va_supported = 0, .va_name = buf }};
        bindfs_fixup_root_name(&vp, &va);
        assert(VATTR_IS_SUPPORTED(&va, va_name));
        assert(strcmp(buf, "aaaa") == 0);
        assert((unsigned char)buf[MAXPATHLEN] == 0x5A);
    }}

    /* NULL 指针边界：vap/vp/mp/sp/va_name */
    bindfs_fixup_root_name(NULL, NULL);
    {{
        struct vnode_attr va = {{ .va_active = VNODE_ATTR_va_name, .va_supported = VNODE_ATTR_va_name, .va_name = NULL }};
        struct mount mp;
        memset(&mp, 0, sizeof(mp));
        strcpy(mp.sp.f_mntonname, "/System/Library/CoreServices");
        struct vnode vp = {{ .mp = &mp, .is_root = 1 }};
        bindfs_fixup_root_name(&vp, &va);
        assert(!VATTR_IS_SUPPORTED(&va, va_name));

        char buf[MAXPATHLEN] = "coreos";
        va.va_name = buf;
        va.va_supported = VNODE_ATTR_va_name;
        bindfs_fixup_root_name(NULL, &va);
        assert(!VATTR_IS_SUPPORTED(&va, va_name));

        struct vnode vp_nomp = {{ .mp = NULL, .is_root = 1 }};
        va.va_supported = VNODE_ATTR_va_name;
        bindfs_fixup_root_name(&vp_nomp, &va);
        assert(!VATTR_IS_SUPPORTED(&va, va_name));

        mp.sp_is_null = 1;
        va.va_supported = VNODE_ATTR_va_name;
        bindfs_fixup_root_name(&vp, &va);
        assert(!VATTR_IS_SUPPORTED(&va, va_name));
    }}

    puts("BINDFS_ROOT_NAME_C_TESTS_OK");
    return 0;
}}
"""

        if use_wsl:
            script = r"""
set -eu
tmp=$(mktemp -d)
trap 'rm -f -- "$tmp/test_bindfs_name"; rmdir -- "$tmp"' EXIT
"$1" -std=c11 -Wall -Wextra -Werror -x c - -o "$tmp/test_bindfs_name"
"$tmp/test_bindfs_name"
"""
            run_res = subprocess.run(
                cmd_prefix[:-1] + ["sh", "-c", script, "bindfs-test", cmd_prefix[-1]],
                input=c_src.encode("utf-8"),
                capture_output=True,
            )
            self.assertEqual(run_res.returncode, 0, run_res.stderr)
            self.assertIn(b"BINDFS_ROOT_NAME_C_TESTS_OK", run_res.stdout)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "test_bindfs_name.c"
                bin_path = Path(tmp) / ("test_bindfs_name.exe" if os.name == "nt" else "test_bindfs_name")
                src.write_text(c_src, encoding="utf-8", newline="\n")
                comp = subprocess.run(
                    cmd_prefix + ["-std=c11", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(bin_path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(comp.returncode, 0, comp.stderr)
                run_res = subprocess.run([str(bin_path)], capture_output=True, text=True)
                self.assertEqual(run_res.returncode, 0, run_res.stderr)
                self.assertIn("BINDFS_ROOT_NAME_C_TESTS_OK", run_res.stdout)


if __name__ == "__main__":
    unittest.main()
