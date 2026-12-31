/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* C11 宿主真实回归测试：PadGithubUpdateBackend.h 公钥权限校验、跨目录 .require-signature 与 fail-closed。 */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static char g_root_a[PATH_MAX];
static char g_root_b[PATH_MAX];
static char g_cache_dir[PATH_MAX];

static int pad_test_map_cache(const char *path, char *mapped, size_t cap)
{
    static const char kCache[] = "/private/var/db/opd2404-update";
    const size_t len_c = sizeof(kCache) - 1;
    if (path && g_cache_dir[0] && strncmp(path, kCache, len_c) == 0 &&
        (path[len_c] == '\0' || path[len_c] == '/')) {
        int n = snprintf(mapped, cap, "%s%s", g_cache_dir, path + len_c);
        if (n <= 0 || (size_t)n >= cap) {
            errno = ENAMETOOLONG;
            return -1;
        }
        return 1;
    }
    return 0;
}

static int pad_test_redirect_lstat(const char *path, struct stat *st)
{
    static const char kPrefixA[] = "/Library/Application Support/OPD2404";
    static const char kPrefixB[] = "/private/var/ngpu/etc";
    char mapped[PATH_MAX];
    const size_t len_a = sizeof(kPrefixA) - 1;
    const size_t len_b = sizeof(kPrefixB) - 1;
    int cm = pad_test_map_cache(path, mapped, sizeof(mapped));
    if (cm < 0) return -1;
    if (cm > 0) return lstat(mapped, st);

    if (path && g_root_a[0] && strncmp(path, kPrefixA, len_a) == 0 &&
        (path[len_a] == '\0' || path[len_a] == '/')) {
        int n = snprintf(mapped, sizeof(mapped), "%s%s", g_root_a, path + len_a);
        if (n <= 0 || (size_t)n >= sizeof(mapped)) {
            errno = ENAMETOOLONG;
            return -1;
        }
        return lstat(mapped, st);
    }
    if (path && g_root_b[0] && strncmp(path, kPrefixB, len_b) == 0 &&
        (path[len_b] == '\0' || path[len_b] == '/')) {
        int n = snprintf(mapped, sizeof(mapped), "%s%s", g_root_b, path + len_b);
        if (n <= 0 || (size_t)n >= sizeof(mapped)) {
            errno = ENAMETOOLONG;
            return -1;
        }
        return lstat(mapped, st);
    }
    /* 对重定向祖先目录（如 /Library、/private 等不存在于 Linux 宿主）映射到真实临时根目录 */
    if (path && g_root_a[0] &&
        (!strcmp(path, "/Library") || !strcmp(path, "/Library/Application Support") ||
         !strcmp(path, "/private") || !strcmp(path, "/private/var") ||
         !strcmp(path, "/private/var/ngpu"))) {
        return lstat(g_root_a, st);
    }
    return lstat(path, st);
}

static int pad_test_redirect_mkdir(const char *path, mode_t mode)
{
    char mapped[PATH_MAX];
    int cm = pad_test_map_cache(path, mapped, sizeof(mapped));
    if (cm < 0) return -1;
    if (cm > 0) return mkdir(mapped, mode);
    return mkdir(path, mode);
}

static int pad_test_redirect_chmod(const char *path, mode_t mode)
{
    char mapped[PATH_MAX];
    int cm = pad_test_map_cache(path, mapped, sizeof(mapped));
    if (cm < 0) return -1;
    if (cm > 0) return chmod(mapped, mode);
    return chmod(path, mode);
}

#define PAD_GH_TEST_ALLOW_CURRENT_UID 1
#define lstat pad_test_redirect_lstat
#define mkdir pad_test_redirect_mkdir
#define chmod pad_test_redirect_chmod
#include "userland/pad-companion/PadGithubUpdateBackend.h"
#undef chmod
#undef mkdir
#undef lstat

static void write_file_mode(const char *path, const char *content, mode_t mode)
{
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    assert(fd >= 0);
    if (content && *content) {
        size_t len = strlen(content);
        ssize_t w = write(fd, content, len);
        assert(w == (ssize_t)len);
    }
    assert(fchmod(fd, mode) == 0);
    assert(close(fd) == 0);
}

static void join_path(char *out, size_t cap, const char *dir, const char *name)
{
    int n = snprintf(out, cap, "%s/%s", dir, name);
    assert(n > 0 && (size_t)n < cap);
}

int main(void)
{
    char tmp_tmpl[] = "/tmp/pad-gh-sec-XXXXXX";
    char *tmp_raw = mkdtemp(tmp_tmpl);
    assert(tmp_raw != NULL);
    assert(chmod(tmp_raw, 0755) == 0);
    char tmp_root[PATH_MAX];
    assert(realpath(tmp_raw, tmp_root) != NULL);

    join_path(g_root_a, sizeof(g_root_a), tmp_root, "dirA");
    join_path(g_root_b, sizeof(g_root_b), tmp_root, "dirB");
    assert(mkdir(g_root_a, 0755) == 0);
    assert(mkdir(g_root_b, 0755) == 0);

    char pub_a[PATH_MAX], req_a[PATH_MAX], pub_b[PATH_MAX], req_b[PATH_MAX];
    char target_real[PATH_MAX], bad_dir[PATH_MAX], bad_dir_file[PATH_MAX], link_dir[PATH_MAX], link_dir_file[PATH_MAX];
    join_path(pub_a, sizeof(pub_a), g_root_a, "ota-manifest-pub.pem");
    join_path(req_a, sizeof(req_a), g_root_a, ".require-signature");
    join_path(pub_b, sizeof(pub_b), g_root_b, "ota-manifest-pub.pem");
    join_path(req_b, sizeof(req_b), g_root_b, ".require-signature");
    join_path(target_real, sizeof(target_real), tmp_root, "real-pub.pem");
    join_path(bad_dir, sizeof(bad_dir), tmp_root, "writable-parent");
    join_path(bad_dir_file, sizeof(bad_dir_file), bad_dir, "pub.pem");
    join_path(link_dir, sizeof(link_dir), tmp_root, "symlink-parent");
    join_path(link_dir_file, sizeof(link_dir_file), link_dir, "pub.pem");

    /* 1. 基础 padGhIsTrustedRegularFile 权限与符号链接拦截 */
    write_file_mode(target_real, "PUB", 0644);
    assert(padGhIsTrustedRegularFile(target_real));

    assert(chmod(target_real, 0664) == 0);
    assert(!padGhIsTrustedRegularFile(target_real));
    assert(chmod(target_real, 0666) == 0);
    assert(!padGhIsTrustedRegularFile(target_real));
    assert(chmod(target_real, 0600) == 0);
    assert(padGhIsTrustedRegularFile(target_real));

    assert(mkdir(bad_dir, 0775) == 0);
    assert(chmod(bad_dir, 0775) == 0);
    write_file_mode(bad_dir_file, "PUB", 0644);
    assert(!padGhIsTrustedRegularFile(bad_dir_file));

    assert(symlink(g_root_a, link_dir) == 0);
    write_file_mode(pub_a, "PUB-A", 0644);
    assert(!padGhIsTrustedRegularFile(link_dir_file));
    assert(unlink(pub_a) == 0);

    /* 2. 缺公钥但存在 .require-signature -> 强制 fail-closed 返回 PadGhSignatureFailed */
    write_file_mode(req_b, "1\n", 0644);
    bool req = false;
    const char *pk = padGhResolveOtaPubkey(&req);
    assert(pk == NULL);
    assert(req == true);
    assert(PadGithubRunUpdateForChannelEx(NULL, false, NULL, NULL) == PadGhSignatureFailed);

    /* 3. 高优先级目录有合法公钥但无哨兵，低优先级目录有 .require-signature -> 哨兵不可被绕过 */
    write_file_mode(pub_a, "PUB-A", 0644);
    req = false;
    pk = padGhResolveOtaPubkey(&req);
    assert(pk != NULL && strcmp(pk, "/Library/Application Support/OPD2404/ota-manifest-pub.pem") == 0);
    assert(req == true);

    /* 4. 高优先级公钥为全局可写 (0666) -> 拒绝，若低优先级无公钥且存在哨兵则 fail-closed */
    assert(chmod(pub_a, 0666) == 0);
    req = false;
    pk = padGhResolveOtaPubkey(&req);
    assert(pk == NULL);
    assert(req == true);
    assert(PadGithubRunUpdateForChannelEx("0.6.74", false, NULL, NULL) == PadGhSignatureFailed);

    /* 5. 高优先级公钥为符号链接 -> 拒绝，安全回退到低优先级受信公钥 */
    assert(unlink(pub_a) == 0);
    assert(symlink(target_real, pub_a) == 0);
    write_file_mode(pub_b, "PUB-B", 0644);
    req = false;
    pk = padGhResolveOtaPubkey(&req);
    assert(pk != NULL && strcmp(pk, "/private/var/ngpu/etc/ota-manifest-pub.pem") == 0);
    assert(req == true);

    /* 6. 低优先级公钥亦被设为组可写 -> 全部拒绝且 fail-closed */
    assert(chmod(pub_b, 0664) == 0);
    req = false;
    pk = padGhResolveOtaPubkey(&req);
    assert(pk == NULL);
    assert(req == true);
    assert(PadGithubRunUpdateForChannelEx(NULL, true, NULL, NULL) == PadGhSignatureFailed);

    /* 7. 无哨兵且无有效公钥时 require_sig == false */
    assert(unlink(req_b) == 0);
    req = true;
    pk = padGhResolveOtaPubkey(&req);
    assert(pk == NULL);
    assert(req == false);

    /* 8. padGhEnsureCache 在 umask(0007) 下创建 0700 目录，并自愈收紧 0770 存量目录为 0700 */
    join_path(g_cache_dir, sizeof(g_cache_dir), tmp_root, "update-cache");
    mode_t prev_umask = umask(0007);
    assert(padGhEnsureCache());
    struct stat cst;
    assert(lstat(g_cache_dir, &cst) == 0);
    assert(S_ISDIR(cst.st_mode));
    assert((cst.st_mode & 07777) == 0700);
    /* 模拟旧版遗留 0770 目录 -> 自愈收紧为 0700 */
    assert(chmod(g_cache_dir, 0770) == 0);
    assert(padGhEnsureCache());
    assert(lstat(g_cache_dir, &cst) == 0);
    assert((cst.st_mode & 07777) == 0700);
    /* 其他用户可写目录 (0772 / 0777) 必须拒绝 */
    assert(chmod(g_cache_dir, 0777) == 0);
    assert(!padGhEnsureCache());
    umask(prev_umask);
    (void)rmdir(g_cache_dir);

    /* 清理临时目录 */
    (void)unlink(pub_a);
    (void)unlink(pub_b);
    (void)unlink(req_a);
    (void)unlink(req_b);
    (void)unlink(target_real);
    (void)unlink(bad_dir_file);
    (void)unlink(link_dir);
    (void)rmdir(bad_dir);
    (void)rmdir(g_root_a);
    (void)rmdir(g_root_b);
    (void)rmdir(tmp_root);

    puts("PASS: pad_github_update_security_test");
    return 0;
}
