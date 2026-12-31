# SPDX-License-Identifier: BSD-2-Clause-Patent
"""升级残留缓存一次性后台自愈（LaunchServices macOS 27.3 兼容重注册与 App Store V3 缓存保护+温和刷新）单测。"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMPANION_M = ROOT / "userland/pad-companion/PadCompanion.m"
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)

EXPECTED_APPSTORE_CACHE_ENTRIES = {
    "com.apple.appstore",
    "com.apple.AppStore",
    "com.apple.appstorecomponentsd",
    "com.apple.amsaccountsd",
    "com.apple.amsengagementd",
    "com.apple.AppleMediaServices",
    "com.apple.commerce",
    "com.apple.storeaccountd",
    "com.apple.storeuid",
}

FORBIDDEN_APPSTORE_CACHE_ENTRIES = {
    "com.apple.appstoreagent",
    "com.apple.storedownloadd",
}

EXPECTED_ALL_HEAL_CACHE_ENTRIES = EXPECTED_APPSTORE_CACHE_ENTRIES | {
    "com.apple.iconservices.store",
}

EXPECTED_NON_CACHE_BUNDLE_IDS = {
    "com.apple.DiskImageMounter",
}

EXPECTED_REFRESH_DAEMONS = {
    "appstoreagent",
    "appstorecomponentsd",
    "amsaccountsd",
    "amsengagementd",
    "commerce",
    "storeaccountd",
}


def _block_body(src: str, marker: str) -> str:
    """按花括号深度取出分支体，不依赖缩进或行数。"""
    start = src.index("{", src.index(marker)) + 1
    depth = 1
    for i in range(start, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i]
    raise AssertionError(f"分支未闭合 {marker}")


def _objc_expr_to_c(code: str) -> str:
    """将提取的生产 ObjC 字符串/路径判断片段最小化翻译为等价 C11。"""
    code = code.replace(".fileSystemRepresentation", "")
    code = re.sub(r"(\w+)\.length\b", r"strlen(\1)", code)
    code = re.sub(r'\[(\w+(?:\.\w+)?)\s+(\w+):@?("[^"]*"|\w+)\]', r"\2(\1, \3)", code)
    return code


def _scan_and_dir_guard_harness(src: str) -> str:
    # 只替换 Foundation 对象的访问方式。扫描、失败返回和逐级 lstat 判定保留生产代码。
    clock = _extract_func(src, "static int64_t PadMonotonicNowMs(", "static void PadTerminateTaskWithGrace(")
    fn = src.index("static BOOL PadRunBoundedTaskScan(")
    scan = _block_body(src[fn:], "static BOOL PadRunBoundedTaskScan(")
    pipe = _block_body(scan[scan.index("BOOL matched ="):], "if (pipe)")
    loop = pipe[pipe.index("const size_t needleLen"):]
    loop = loop.replace("[pipe.fileHandleForReading closeAndReturnError:nil]", "0")

    root_guard = _objc_expr_to_c(_extract_func(
        src, "static BOOL PadIsAllowedCacheRootPath(", "static NSString *PadResolveVerifiedSubdir("
    ))

    resolver = _extract_func(src, "static NSString *PadResolveVerifiedSubdir(",
                             "static NSString *PadResolveDarwinUserCacheDir(")
    body = resolver[resolver.index("{"):]
    body = body.replace("components.count", "count")
    body = body.replace("for (NSString *comp in components) {",
                        "for (size_t i = 0; i < count; ++i) { NSString *comp = components[i];")
    body = _objc_expr_to_c(body)

    return r'''
#define _GNU_SOURCE
#undef NDEBUG
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

typedef bool BOOL;
typedef const char NSString;
#define YES true
#define NO false
#define nil NULL
#define PadTerminateTaskWithGrace(task, sem) ((void)0)
''' + clock + r'''
/* 使用真实 poll/read 和 EOF，只限制每次 read 可返回的最大字节数。 */
static bool scan_fd(int fd, size_t fragment, size_t maxScanBytes, const char *needle,
                    int64_t deadlineMs, bool *outMatched) {
    BOOL matched = NO;
    *outMatched = NO;
#define read(fd, dst, size) read(fd, dst, (size) < fragment ? (size) : fragment)
''' + loop + r'''
#undef read
    *outMatched = matched;
    return YES;
}

static bool run_scan(const char *data, size_t length, size_t fragment, size_t limit,
                     const char *needle, bool *matched) {
    FILE *file = tmpfile();
    assert(file && fwrite(data, 1, length, file) == length);
    rewind(file);
    bool result = scan_fd(fileno(file), fragment, limit, needle, PadMonotonicNowMs() + 5000, matched);
    assert(fclose(file) == 0);
    return result;
}

/* NSString 与 NSArray 的宿主适配层，仅提供字符串和路径拼接操作。 */
static bool hasPrefix(const char *s, const char *p) { return strncmp(s, p, strlen(p)) == 0; }
static bool hasSuffix(const char *s, const char *p) {
    size_t sl = strlen(s), pl = strlen(p);
    return sl >= pl && strcmp(s + sl - pl, p) == 0;
}
static bool containsString(const char *s, const char *p) { return strstr(s, p) != NULL; }
static bool isEqualToString(const char *s, const char *p) { return strcmp(s, p) == 0; }
static const char *stringByAppendingPathComponent(const char *parent, const char *component) {
    static char path[PATH_MAX];
    char tmp[PATH_MAX];
    int n = snprintf(tmp, sizeof(tmp), "%s/%s", parent, component);
    assert(n > 0 && (size_t)n < sizeof(tmp));
    return memcpy(path, tmp, (size_t)n + 1);
}

''' + root_guard + r'''

static NSString *PadResolveVerifiedSubdir(NSString *baseDir, NSString *const *components,
                                           size_t count, BOOL *outExists)
''' + body + r'''

static void mkdir_p(const char *path) {
    assert(mkdir(path, 0700) == 0);
}

int main(int argc, char **argv) {
    const char *needle = "/System/Library/coreos/";
    const size_t nlen = strlen(needle);

    /* 1. 命中字符串恰好跨过 8192 字节读取边界 */
    const size_t total = 20000;
    char *blob = (char *)malloc(total);
    assert(blob != NULL);
    memset(blob, 'A', total);
    memcpy(blob + 8192 - 7, needle, nlen);
    bool matched = false;
    assert(run_scan(blob, total, 8192, total, needle, &matched) && matched);

    /* 2. 极小分块（7 字节）仍能准确命中跨多块拼接的针串 */
    assert(run_scan(blob, total, 7, 0, needle, &matched) && matched);

    /* 3. 先命中再超限必须失败，不能提交部分结果。 */
    assert(!run_scan(blob, total, 8192, total - 1, needle, &matched) && !matched);

    /* 4. 干净输出、空管道与已过期的读取 */
    memset(blob, 'B', total);
    memcpy(blob + 100, "/System/Library/CoreServices/Finder.app", 39);
    assert(run_scan(blob, total, 8192, total, needle, &matched) && !matched);
    assert(run_scan(blob, 0, 7, 0, needle, &matched) && !matched);
    assert(!scan_fd(-1, 8192, 0, needle, 0, &matched));
    free(blob);

    /* 5. PadIsAllowedCacheRootPath 白名单放行与跨容器拦截实测 */
    bool is_darwin = true;
    assert(PadIsAllowedCacheRootPath("/Users/test/Library/Caches", &is_darwin) && !is_darwin);
    assert(PadIsAllowedCacheRootPath("/private/var/folders/xx/yy/C", &is_darwin) && is_darwin);
    is_darwin = false;
    assert(PadIsAllowedCacheRootPath("/var/folders/xx/yy/C", &is_darwin) && is_darwin);
    assert(!PadIsAllowedCacheRootPath("/Users/test/Library/Containers/com.apple.AppStore/Data/Library/Caches", &is_darwin));
    assert(!PadIsAllowedCacheRootPath("/Users/test/Library/Containers/com.apple.appstorecomponentsd/Data/Library/Caches", &is_darwin));
    assert(!PadIsAllowedCacheRootPath("/Users/test/Library/Group Containers/group.com.apple.appstore/Library/Caches", &is_darwin));
    assert(!PadIsAllowedCacheRootPath("/Library/Caches", &is_darwin));
    assert(!PadIsAllowedCacheRootPath("/Users/test/Library/../Library/Caches", &is_darwin));

    /* 6. 逐级 lstat 防穿越与符号链接拦截实测 */
    assert(argc == 2);
    const char *root = argv[1];
    char p[PATH_MAX];
    bool exists = false;

    /* 6a. 合法普通用户缓存与 Darwin 临时缓存子目录逐级通过 */
    snprintf(p, sizeof(p), "%s/home", root); mkdir_p(p);
    snprintf(p, sizeof(p), "%s/home/Library", root); mkdir_p(p);
    snprintf(p, sizeof(p), "%s/home/Library/Caches", root); mkdir_p(p);

    char home[PATH_MAX];
    snprintf(home, sizeof(home), "%s/home", root);
    const char *ok_comps[] = {"Library", "Caches"};
    const char *resolved = PadResolveVerifiedSubdir(home, ok_comps, 2, &exists);
    assert(resolved && strcmp(resolved, p) == 0 && exists);

    /* 6b. 不存在的目录干净跳过（exists == false） */
    const char *missing_comps[] = {"Library", "NonExistentCaches"};
    assert(!PadResolveVerifiedSubdir(home, missing_comps, 2, &exists) && !exists);

    /* 6c. 路径穿越组件、斜杠及单点直接拒绝，即使最终路径实际存在。 */
    const char *dotdot[] = {"Library", "..", "Library"};
    const char *slash[] = {"Library/Caches"};
    const char *dot[] = {"."};
    assert(!PadResolveVerifiedSubdir(home, dotdot, 3, &exists) && exists);
    assert(!PadResolveVerifiedSubdir(home, slash, 1, &exists) && exists);
    assert(!PadResolveVerifiedSubdir(home, dot, 1, &exists) && exists);

    /* 6d. 中间目录被替换为符号链接时必须拦截（不跟随到外部目录） */
    char target_dir[PATH_MAX];
    snprintf(target_dir, sizeof(target_dir), "%s/outside", root); mkdir_p(target_dir);
    snprintf(p, sizeof(p), "%s/outside/C", root); mkdir_p(p);
    snprintf(p, sizeof(p), "%s/home/var", root); mkdir_p(p);
    char sym_dir[PATH_MAX];
    snprintf(sym_dir, sizeof(sym_dir), "%s/home/var/folders", root);
    assert(symlink(target_dir, sym_dir) == 0);

    const char *sym_comps[] = {"var", "folders", "C"};
    assert(!PadResolveVerifiedSubdir(home, sym_comps, 3, &exists) && exists);
    return 0;
}
'''


def _permission_tolerance_harness(heal_code: str) -> str:
    """提取生产 PadIsAllowedCacheRootPath / PadIsIgnorable* / PadRemoveUserCacheEntry 与商店分支做 C11 行为验证。"""
    root_guard = _objc_expr_to_c(_extract_func(
        heal_code, "static BOOL PadIsAllowedCacheRootPath(", "static NSString *PadResolveVerifiedSubdir("
    ))
    ignorable_errno = _extract_func(
        heal_code, "static BOOL PadIsIgnorableCacheErrno(", "static BOOL PadIsIgnorableCacheRemovalError("
    )
    ignorable_err = _extract_func(
        heal_code, "static BOOL PadIsIgnorableCacheRemovalError(", "static BOOL PadRemoveUserCacheEntry("
    )
    ignorable_err = ignorable_err.replace("id underlying = err.userInfo[NSUnderlyingErrorKey];",
                                          "NSError *underlying = err->underlying;")
    ignorable_err = ignorable_err.replace("[underlying isKindOfClass:[NSError class]]", "(underlying != NULL)")
    ignorable_err = ignorable_err.replace("NSError *uerr = (NSError *)underlying;", "NSError *uerr = underlying;")
    ignorable_err = _objc_expr_to_c(ignorable_err)
    ignorable_err = ignorable_err.replace("err.domain", "err->domain").replace("err.code", "err->code")
    ignorable_err = ignorable_err.replace("uerr.domain", "uerr->domain").replace("uerr.code", "uerr->code")

    remove_fn = _extract_func(
        heal_code, "static BOOL PadRemoveUserCacheEntry(", "static void PadRefreshAppStoreDaemonsOnce("
    )
    remove_fn = remove_fn.replace("NSFileManager *fm = [NSFileManager defaultManager];", "(void)0;")
    remove_fn = remove_fn.replace("[fm removeItemAtPath:target error:&err]", "mock_remove_item(target, &err)")
    remove_fn = _objc_expr_to_c(remove_fn)

    store_outer = _block_body(heal_code, "if (![bgDefaults boolForKey:kAppStoreHealKey]")
    store = _block_body(store_outer, "else if (validHome)")
    store = store[store.index("BOOL allCleaned ="):]
    store = re.sub(r"for \(NSString \*(\w+) in (\w+)\)",
                   r"for (const char *\1 = \2; \1; \1 = NULL)", store)
    store = store.replace("[bgDefaults setBool:YES forKey:kAppStoreHealKey]", "++marks")

    return r'''
#define _GNU_SOURCE
#undef NDEBUG
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

typedef bool BOOL;
typedef const char NSString;
#define YES true
#define NO false
#define nil NULL

static const char *const NSCocoaErrorDomain = "NSCocoaErrorDomain";
static const char *const NSPOSIXErrorDomain = "NSPOSIXErrorDomain";
enum {
    NSFileNoSuchFileError = 4,
    NSFileReadNoPermissionError = 257,
    NSFileWriteNoPermissionError = 513,
    NSFileWriteUnknownError = 512,
};

typedef struct MockNSError {
    const char *domain;
    long code;
    struct MockNSError *underlying;
} NSError;

static bool hasPrefix(const char *s, const char *p) { return strncmp(s, p, strlen(p)) == 0; }
static bool hasSuffix(const char *s, const char *p) {
    size_t sl = strlen(s), pl = strlen(p);
    return sl >= pl && strcmp(s + sl - pl, p) == 0;
}
static bool containsString(const char *s, const char *p) { return strstr(s, p) != NULL; }
static bool isEqualToString(const char *s, const char *p) { return strcmp(s, p) == 0; }
static const char *stringByAppendingPathComponent(const char *parent, const char *component) {
    static char path[PATH_MAX];
    char tmp[PATH_MAX];
    int n = snprintf(tmp, sizeof(tmp), "%s/%s", parent, component);
    assert(n > 0 && (size_t)n < sizeof(tmp));
    return memcpy(path, tmp, (size_t)n + 1);
}

enum FailMode {
    MODE_OK = 0,
    MODE_LSTAT_ROOT_ERR,
    MODE_LSTAT_TARGET_ERR,
    MODE_UNLINK_SYMLINK_ERR,
    MODE_REMOVE_ERR,
    MODE_REMOVE_EIO_THEN_OK,
};

static enum FailMode g_mode = MODE_OK;
static int g_errno = 0;
static NSError g_underlying_err = { NULL, 0, NULL };
static NSError g_remove_err = { NULL, 0, NULL };
static int g_remove_calls = 0;
static int refreshes = 0;
static int marks = 0;

static int mock_lstat(const char *path, struct stat *st) {
    memset(st, 0, sizeof(*st));
    st->st_uid = getuid();
    bool is_root = hasSuffix(path, "/Library/Caches") || hasSuffix(path, "/C");
    if (is_root) {
        if (g_mode == MODE_LSTAT_ROOT_ERR) {
            errno = g_errno;
            return -1;
        }
        st->st_mode = S_IFDIR | 0700;
        return 0;
    }
    if (g_mode == MODE_LSTAT_TARGET_ERR) {
        errno = g_errno;
        return -1;
    }
    if (g_mode == MODE_UNLINK_SYMLINK_ERR) {
        st->st_mode = S_IFLNK | 0777;
        return 0;
    }
    st->st_mode = S_IFDIR | 0700;
    return 0;
}

static int mock_unlink(const char *path) {
    (void)path;
    if (g_mode == MODE_UNLINK_SYMLINK_ERR) {
        errno = g_errno;
        return -1;
    }
    return 0;
}

static BOOL mock_remove_item(const char *path, NSError **outErr) {
    (void)path;
    ++g_remove_calls;
    if (g_mode == MODE_REMOVE_EIO_THEN_OK) {
        if (g_remove_calls == 1) {
            g_underlying_err = (NSError){ NSPOSIXErrorDomain, EIO, NULL };
            g_remove_err = (NSError){ NSCocoaErrorDomain, NSFileWriteUnknownError, &g_underlying_err };
            if (outErr) *outErr = &g_remove_err;
            return NO;
        }
        return YES;
    }
    if (g_mode == MODE_REMOVE_ERR) {
        if (outErr) *outErr = &g_remove_err;
        return NO;
    }
    return YES;
}

#define lstat mock_lstat
#define unlink mock_unlink
''' + root_guard + "\n" + ignorable_errno + "\n" + ignorable_err + "\n" + remove_fn + r'''
#undef lstat
#undef unlink

static void PadRefreshAppStoreDaemonsOnce(void) { ++refreshes; }

static void run_store_branch(const char *cacheRoots, const char *storeCacheEntries) {
    refreshes = 0;
    marks = 0;
    g_remove_calls = 0;
''' + store + r'''
}

int main(void) {
    const char *user_root = "/Users/test/Library/Caches";
    const char *darwin_root = "/private/var/folders/xx/yy/C";
    const char *entry = "com.apple.appstore";

    /* 1. 跨容器根在 PadRemoveUserCacheEntry 入口即被拦截 */
    g_mode = MODE_OK;
    assert(!PadRemoveUserCacheEntry("/Users/test/Library/Containers/com.apple.AppStore/Data/Library/Caches", entry));
    assert(!PadRemoveUserCacheEntry("/Users/test/Library/Group Containers/group.appstore/Library/Caches", entry));

    /* 2. lstat / unlink 遇到 EPERM / EACCES / ENOENT 返回 YES，遇 EIO 返回 NO */
    const int ignorable[] = { EPERM, EACCES, ENOENT };
    for (size_t i = 0; i < sizeof(ignorable) / sizeof(ignorable[0]); ++i) {
        g_errno = ignorable[i];
        g_mode = MODE_LSTAT_ROOT_ERR;
        assert(PadRemoveUserCacheEntry(user_root, entry));
        g_mode = MODE_LSTAT_TARGET_ERR;
        assert(PadRemoveUserCacheEntry(darwin_root, entry));
        g_mode = MODE_UNLINK_SYMLINK_ERR;
        assert(PadRemoveUserCacheEntry(user_root, entry));
    }
    g_errno = EIO;
    g_mode = MODE_LSTAT_ROOT_ERR;
    assert(!PadRemoveUserCacheEntry(user_root, entry));
    g_mode = MODE_LSTAT_TARGET_ERR;
    assert(!PadRemoveUserCacheEntry(user_root, entry));
    g_mode = MODE_UNLINK_SYMLINK_ERR;
    assert(!PadRemoveUserCacheEntry(user_root, entry));

    /* 3. removeItemAtPath 返回权限拒绝（Cocoa / POSIX / Underlying POSIX）视为可忽略并返回 YES，收敛落盘且刷新 1 次 */
    g_mode = MODE_REMOVE_ERR;
    g_remove_err = (NSError){ NSCocoaErrorDomain, NSFileWriteNoPermissionError, NULL };
    run_store_branch(user_root, entry);
    assert(g_remove_calls == 1 && refreshes == 1 && marks == 1);

    g_remove_err = (NSError){ NSCocoaErrorDomain, NSFileReadNoPermissionError, NULL };
    run_store_branch(user_root, entry);
    assert(g_remove_calls == 1 && refreshes == 1 && marks == 1);

    g_underlying_err = (NSError){ NSPOSIXErrorDomain, EPERM, NULL };
    g_remove_err = (NSError){ NSCocoaErrorDomain, NSFileWriteUnknownError, &g_underlying_err };
    run_store_branch(user_root, entry);
    assert(g_remove_calls == 1 && refreshes == 1 && marks == 1);

    g_remove_err = (NSError){ NSPOSIXErrorDomain, EACCES, NULL };
    run_store_branch(darwin_root, entry);
    assert(g_remove_calls == 1 && refreshes == 1 && marks == 1);

    /* 4. 商店分支遇 EPERM/EACCES（含 lstat/unlink）均收敛落盘且刷新守护进程 1 次 */
    g_mode = MODE_LSTAT_TARGET_ERR;
    g_errno = EPERM;
    run_store_branch(user_root, entry);
    assert(refreshes == 1 && marks == 1);

    g_errno = EACCES;
    run_store_branch(user_root, entry);
    assert(refreshes == 1 && marks == 1);

    /* 5. 遇真实瞬态故障 EIO 返回 NO：重试一次仍失败，但守护进程仍刷新 1 次、标记不落盘留待下次重试 */
    g_mode = MODE_REMOVE_ERR;
    g_underlying_err = (NSError){ NSPOSIXErrorDomain, EIO, NULL };
    g_remove_err = (NSError){ NSCocoaErrorDomain, NSFileWriteUnknownError, &g_underlying_err };
    run_store_branch(user_root, entry);
    assert(g_remove_calls == 2 && refreshes == 1 && marks == 0);

    /* 6. 首次 EIO、第二次重试恢复时：守护进程刷新 1 次且正常收敛落盘 */
    g_mode = MODE_REMOVE_EIO_THEN_OK;
    run_store_branch(user_root, entry);
    assert(g_remove_calls == 2 && refreshes == 1 && marks == 1);

    return 0;
}
'''


def _strip_c_comments(text: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", no_block)


def _extract_heal_section(src: str) -> str:
    start = src.find("static int64_t PadMonotonicNowMs(void)")
    assert start != -1, "未找到 PadMonotonicNowMs 起点"
    end = src.find("static BOOL PadSetAutoRotateMode(", start)
    assert end != -1, "未找到自愈代码块结束边界 PadSetAutoRotateMode"
    return src[start:end]


def _extract_func(code: str, signature: str, next_marker: str) -> str:
    start = code.find(signature)
    assert start != -1, f"未找到函数签名: {signature}"
    end = code.find(next_marker, start)
    assert end != -1, f"未找到函数结束边界: {next_marker}"
    return code[start:end]


class UpgradeCacheSelfHealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = COMPANION_M.read_text(encoding="utf-8")
        cls.heal_raw = _extract_heal_section(cls.src)
        cls.heal_code = _strip_c_comments(cls.heal_raw)

    def test_upgrade_heal_function_and_async_startup_hook(self):
        self.assertIn("static void PadHealUpgradeCachesOnce(void)", self.heal_code)
        launch_idx = self.src.find("- (void)applicationDidFinishLaunching:")
        self.assertNotEqual(launch_idx, -1)
        term_idx = self.src.find("- (void)applicationWillTerminate:", launch_idx)
        self.assertNotEqual(term_idx, -1)
        launch_body = self.src[launch_idx:term_idx]
        self.assertIn("PadHealUpgradeCachesOnce();", launch_body)

        # 必须仅执行一次并在后台异步队列运行，绝不阻塞主线程
        for token in (
            "dispatch_once",
            "DISPATCH_QUEUE_SERIAL",
            "QOS_CLASS_UTILITY",
            "org.opd2404.companion.upgrade-heal",
            "dispatch_after",
            "@autoreleasepool",
        ):
            self.assertIn(token, self.heal_code)
        self.assertNotIn("dispatch_sync", self.heal_code)
        self.assertNotIn("dispatch_get_main_queue", self.heal_code)

        # 两个键都已置 YES 时快速直接返回
        self.assertIn("if (lsHealed && storeHealed) return;", self.heal_code)

    def test_launchservices_coreos_heal_contract(self):
        lsregister = (
            "/System/Library/Frameworks/CoreServices.framework/"
            "Frameworks/LaunchServices.framework/Support/lsregister"
        )
        for token in (
            '@"LaunchServicesCoreosHealedV3"',
            lsregister,
            "20 * NSEC_PER_SEC",
            '@"/System/Library/CoreServices/DiskImageMounter.app"',
            '@"/System/Library/CoreServices/ArchiveUtility.app"',
            '@"/System/Library/CoreServices/Installer.app"',
            '@"/System/Library/CoreServices/CoreServicesUIAgent.app"',
            '@"/System/Library/CoreServices/Finder.app"',
            '@[ @"-f", appPath ]',
            '@"com.apple.DiskImageMounter"',
            "URLForApplicationWithBundleIdentifier:",
            '@"/System/Library/CoreServices/"',
            "fileExistsAtPath:path isDirectory:&isDir",
            "PadIsDiskImageMounterInCoreServices()",
            '@"com.apple.iconservices.store"',
            "CLOCK_MONOTONIC",
            "poll(&pfd, 1, pollMs)",
            "O_NONBLOCK",
            "memmem(buf, avail, needle, needleLen)",
            "maxScanBytes",
            "NSTaskTerminationReasonExit",
            "task.terminationStatus != 0",
            "[task terminate]",
            "kill(pid, SIGKILL)",
        ):
            self.assertIn(token, self.heal_code)

        # 严禁使用已移除参数或会导致登录期高负载的全盘扫描/递归风暴参数
        for forbidden in (
            "LaunchServicesCoreosHealedV1",
            "LaunchServicesCoreosHealedV2",
            '"-kill"',
            '"-domain"',
            '"-dump"',
            '"-all"',
            '"system,local,user"',
            '"-R"',
        ):
            self.assertNotIn(forbidden, self.heal_code)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_launchservices_and_store_heal_completion_c11(self):
        # 保留生产分支和循环，用计数器记录外部命令、缓存清理、刷新及偏好写入。
        heal = self.heal_code
        ls = _block_body(heal, "if (![bgDefaults boolForKey:kLsHealKey]")
        ls = re.sub(
            r"NSArray<NSString \*>\s*\*coreApps\s*=\s*@\[(.*?)\];",
            lambda m: "static const char *const coreApps[] = {" + m.group(1).rstrip().rstrip(",") + ", NULL};",
            ls,
            flags=re.S,
        )
        ls = ls.replace("NSFileManager *fm = [NSFileManager defaultManager];", "")
        ls = ls.replace("for (NSString *appPath in coreApps)",
                        "for (size_t _i = 0; coreApps[_i]; ++_i) { const char *appPath = coreApps[_i];")
        # 闭合替换后的循环体：将原有循环尾 } 再多补一个 }
        ls = ls.replace("allTargetedOk = NO;\n                        }\n                    }",
                        "allTargetedOk = NO;\n                        }\n                    } }")
        ls = ls.replace("[fm fileExistsAtPath:appPath isDirectory:&isDir]", "fake_app_exists(appPath, &isDir)")
        ls = re.sub(r"@\[(.*?)\]", r"(const char *[]){\1, NULL}", ls, flags=re.S)
        ls = ls.replace('@"', '"').replace("userCachesDir.length", "strlen(userCachesDir)")
        ls = ls.replace("[bgDefaults setBool:YES forKey:kLsHealKey]", "++marks")

        store_outer = _block_body(heal, "if (![bgDefaults boolForKey:kAppStoreHealKey]")
        store_legacy_body = store_outer.replace(
            "[bgDefaults boolForKey:kAppStoreHealLegacyKey]", "legacy_healed"
        )
        valid_body = _block_body(store_legacy_body, "else if (validHome)")
        valid_tail = valid_body[valid_body.index("BOOL allCleaned ="):]
        store = store_legacy_body.replace(valid_body, "\n" + valid_tail + "\n", 1)
        store = re.sub(r"for \(NSString \*(\w+) in (\w+)\)",
                       r"for (const char *\1 = \2; \1; \1 = NULL)", store)
        store = store.replace("[bgDefaults setBool:YES forKey:kAppStoreHealKey]", "mark_store()")

        harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <string.h>
typedef bool BOOL;
#define YES true
#define NO false
static int marks, targeted_calls, removes, refreshes;
static bool app_exists_mask, targeted_ok, mounter_after;
static const char *kLsRegisterPath = "lsregister";
static bool fake_app_exists(const char *path, bool *isDir) {
    assert(path && strncmp(path, "/System/Library/CoreServices/", 29) == 0);
    *isDir = app_exists_mask;
    return app_exists_mask;
}
static bool PadIsDiskImageMounterInCoreServices(void) {
    return mounter_after;
}
static bool PadRunBoundedTaskScan(const char *path, const char **args, int ms, size_t limit,
                                  const char *needle, bool *hit) {
    assert(path == kLsRegisterPath && ms == 15000 && limit == 0 && !needle && !hit && args && args[0]);
    assert(strcmp(args[0], "-f") == 0 && args[1] && strncmp(args[1], "/System/Library/CoreServices/", 29) == 0 && !args[2]);
    ++targeted_calls;
    return targeted_ok;
}
static int failures;
static bool PadRemoveUserCacheEntry(const char *dir, const char *entry) {
    assert(dir && entry);
    ++removes;
    return removes > failures;
}
static void PadRefreshAppStoreDaemonsOnce(void) { ++refreshes; }
static bool g_expect_refresh_on_mark = true;
static void mark_store(void) {
    assert(refreshes == (g_expect_refresh_on_mark ? 1 : 0));
    ++marks;
}
static void check_ls(bool exists, bool tok, bool ma, int exp_calls, int exp_removes, int exp_marks) {
    const char *userCachesDir = "Caches";
    marks = targeted_calls = removes = 0;
    app_exists_mask = exists;
    targeted_ok = tok;
    mounter_after = ma;
''' + ls + r'''
    assert(targeted_calls == exp_calls);
    assert(removes == exp_removes && marks == exp_marks);
}
static void check_store(bool legacy_healed, bool validHome, int failed_attempts,
                        int exp_calls, int exp_refreshes, int exp_marks) {
    const char *cacheRoots = "Caches", *storeCacheEntries = "com.apple.appstore";
    marks = removes = refreshes = 0;
    failures = failed_attempts;
    g_expect_refresh_on_mark = !legacy_healed;
''' + store + r'''
    assert(removes == exp_calls && refreshes == exp_refreshes && marks == exp_marks);
}
int main(void) {
    /* 全部 5 个核心包定向注册成功且复核通过：删图标缓存并落盘 V3 */
    check_ls(true, true, true, 5, 1, 1);
    /* 定向注册失败：不删图标缓存也不落盘 */
    check_ls(true, false, true, 5, 0, 0);
    /* 注册成功但 DiskImageMounter 仍未落于 CoreServices：不落盘 */
    check_ls(true, true, false, 5, 0, 0);
    /* 核心包缺失但 DiskImageMounter 已落于 CoreServices：跳过缺失包并正常收敛 */
    check_ls(false, true, true, 0, 1, 1);

    /* App Store 旧键 V2 已完成：直接落盘 V3，不删缓存不发信号 */
    check_store(true, true, 0, 0, 0, 1);
    /* App Store V3 正常清理、单次失败重试成功、连续失败不落盘、home 非法跳过 */
    check_store(false, true, 0, 1, 1, 1);
    check_store(false, true, 1, 2, 1, 1);
    check_store(false, true, 2, 2, 1, 0);
    check_store(false, false, 0, 0, 0, 0);
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "heal"
            subprocess.run(
                [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_appstore_v3_two_cache_roots_and_strict_redlines(self):
        # 1. 升级为 V3 键，同时兼容旧键 V2 跳过重复清理（彻底不再出现 V1）
        self.assertIn('@"AppStoreRegionCacheHealedV3"', self.heal_code)
        self.assertIn('@"AppStoreRegionCacheHealedV2"', self.heal_code)
        self.assertNotIn("AppStoreRegionCacheHealedV1", self.heal_code)
        self.assertIn("kAppStoreHealLegacyKey", self.heal_code)
        self.assertIn("[bgDefaults boolForKey:kAppStoreHealLegacyKey]", self.heal_code)

        # 2. 双类缓存根校验：仅保留 ~/Library/Caches 与 confstr Darwin 临时缓存，彻底移除跨容器访问
        for token in (
            "PadResolveVerifiedSubdir",
            "PadResolveDarwinUserCacheDir",
            "PadIsAllowedCacheRootPath",
            "PadIsIgnorableCacheErrno",
            "PadIsIgnorableCacheRemovalError",
            "NSFileNoSuchFileError",
            "NSFileWriteNoPermissionError",
            "NSFileReadNoPermissionError",
            "NSPOSIXErrorDomain",
            "NSUnderlyingErrorKey",
            "confstr(_CS_DARWIN_USER_CACHE_DIR",
            '@"/var/folders/"',
            '@"/private/var/folders/"',
            "st.st_uid != getuid()",
            "cachesSt.st_uid != getuid()",
            '@[ @"Library", @"Caches" ]',
            "lstat(",
            "S_ISDIR(",
            "S_ISLNK(",
            "unlink(",
        ):
            self.assertIn(token, self.heal_code)
        self.assertNotIn("sandboxContainers", self.heal_code)

        # 精确核验 9 项商店缓存白名单（严禁整目录删除 appstoreagent / storedownloadd 以保护 storeSystem.db）
        contents = _extract_func(self.heal_code, "storeCacheEntries = @[", "];")
        entries = re.findall(r'@"([^"]+)"', contents)
        self.assertCountEqual(entries, EXPECTED_APPSTORE_CACHE_ENTRIES)
        self.assertEqual(len(entries), 9)
        for forbidden_entry in FORBIDDEN_APPSTORE_CACHE_ENTRIES:
            self.assertNotIn(
                f'@"{forbidden_entry}"',
                self.heal_code,
                f"严禁整目录删除 {forbidden_entry}（会破坏 storeSystem.db 活动下载队列）",
            )

        # 全自愈代码块内出现的 com.apple.* 字面量不得越出缓存目标与只读查询 bundle id 白名单
        all_com_apple = set(re.findall(r'@"((?:com\.apple\.)[^"]+)"', self.heal_code))
        all_cache_targets = {
            x for x in all_com_apple
            if x != "com.apple." and x not in EXPECTED_NON_CACHE_BUNDLE_IDS
        }
        self.assertEqual(all_cache_targets, EXPECTED_ALL_HEAL_CACHE_ENTRIES)
        for non_cache_id in EXPECTED_NON_CACHE_BUNDLE_IDS:
            self.assertNotIn(non_cache_id, entries)
            self.assertNotIn(f'PadRemoveUserCacheEntry(userCachesDir, @"{non_cache_id}")', self.heal_code)

        self.assertEqual(self.heal_code.count("[bgDefaults setBool:YES forKey:kAppStoreHealKey]"), 2)
        self.assertEqual(self.heal_code.count("PadRefreshAppStoreDaemonsOnce();"), 1)

        # PadIsAllowedCacheRootPath 必须显式拦截跨应用容器路径；其余全部自愈执行代码严禁出现 Containers / Group Containers
        guard_code = _extract_func(
            self.heal_code,
            "static BOOL PadIsAllowedCacheRootPath(",
            "static NSString *PadResolveVerifiedSubdir(",
        )
        self.assertIn('@"/Library/Containers/"', guard_code)
        self.assertIn('@"/Library/Group Containers/"', guard_code)
        self.assertEqual(self.heal_code.count("Containers"), 2)
        self.assertEqual(self.heal_code.count("Group Containers"), 1)
        heal_exec_code = self.heal_code.replace(guard_code, "", 1)

        # 硬红线：严禁触碰跨容器、Keychain、Accounts、Preferences、Cookies、HTTPStorages、认证 token 或用户数据目录
        for forbidden in (
            "Keychain",
            "keychain",
            "SecItem",
            "SecKeychain",
            "Library/Accounts",
            "Library/Preferences",
            "MobileMeAccounts",
            "Accounts",
            "Preferences",
            "CFPreferences",
            "Cookies",
            "HTTPStorages",
            "AuthToken",
            "auth_token",
            "Documents",
            "Desktop",
            "Downloads",
            "Application Support",
            "Containers",
            "Group Containers",
        ):
            target_code = heal_exec_code if forbidden in ("Containers", "Group Containers") else self.heal_code
            self.assertNotIn(
                forbidden,
                target_code,
                f"自愈代码块触碰了红线敏感目录/接口: {forbidden}",
            )

    def test_appstore_daemon_gentle_refresh_contract(self):
        refresh_code = _extract_func(
            self.heal_code,
            "static void PadRefreshAppStoreDaemonsOnce(void)",
            "static BOOL PadIsDiskImageMounterInCoreServices(void)",
        )
        # 若前台 App Store 正在运行，必须直接跳过，绝不强杀后台守护进程
        fg_guard = '[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.AppStore"].count > 0'
        self.assertIn(fg_guard, refresh_code)
        self.assertLess(
            refresh_code.index(fg_guard),
            refresh_code.index("proc_listpids("),
            "前台 App Store 运行检查必须位于进程枚举与发信号之前",
        )
        guard_body = _block_body(refresh_code, fg_guard)
        self.assertIn("return;", guard_body)

        # 仅枚举当前 getuid() 进程并发送温和 SIGTERM
        for token in (
            "getuid()",
            "getpid()",
            "PROC_UID_ONLY",
            "proc_listpids(",
            "PROC_PIDTBSDINFO",
            "bsdInfo.pbi_uid != myUid",
            "proc_pidpath(",
            '"/System/Library/"',
            '"/usr/libexec/"',
            "kill(pid, SIGTERM)",
        ):
            self.assertIn(token, refresh_code)

        # 精确核验 6 个后台商店守护进程白名单
        daemons_match = re.search(
            r"kStoreDaemons\[\]\s*=\s*\{(.*?)\};",
            refresh_code,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(daemons_match)
        daemons = set(re.findall(r'"([^"]+)"', daemons_match.group(1)))
        self.assertEqual(daemons, EXPECTED_REFRESH_DAEMONS)
        self.assertEqual(len(daemons), 6)

        # 严禁触碰 akd、accountsd、App Store 前台主进程、Finder、WindowServer，严禁使用 SIGKILL
        for forbidden in (
            "SIGKILL",
            '"akd"',
            '"accountsd"',
            "App Store",
            "Finder",
            "WindowServer",
        ):
            self.assertNotIn(
                forbidden,
                refresh_code,
                f"商店守护进程刷新函数触碰了禁止目标/信号: {forbidden}",
            )

    @unittest.skipUnless(os.name == "posix" and CC, "需要 POSIX 环境与 C 编译器")
    def test_streaming_scanner_and_symlink_guard_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "scan_and_guard.c"
            exe = Path(tmp) / "scan_and_guard"
            sandbox = Path(tmp) / "fsroot"
            sandbox.mkdir()
            src.write_text(_scan_and_dir_guard_harness(self.heal_code), encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe), str(sandbox)], check=True)

    @unittest.skipUnless(os.name == "posix" and CC, "需要 POSIX 环境与 C 编译器")
    def test_permission_tolerance_and_refresh_convergence_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "perm_tolerance.c"
            exe = Path(tmp) / "perm_tolerance"
            src.write_text(_permission_tolerance_harness(self.heal_code), encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_existing_companion_behaviors_preserved(self):
        for token in (
            "PadCurrentProjectVersion",
            "PadMigrateDockThreeFingerGesturesOnce",
            "PadReconcileICloudSyncAgents",
            "syncPreferencesWithPowerdAllowRetry:",
            "memset(&st, 0, sizeof(st));",
        ):
            self.assertIn(token, self.src)


if __name__ == "__main__":
    unittest.main()
