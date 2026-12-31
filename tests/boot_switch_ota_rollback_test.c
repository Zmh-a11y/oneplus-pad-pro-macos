/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* C11 宿主真实回归测试：直接编译并经真实 socketpair 驱动 boot-switch.c 异步 ota-rollback 状态机（C-P0-1）。 */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

/* 先引入真实 PadGithubUpdateBackend.h 的类型与常量（以 Linux 宿主视角） */
#define PAD_GH_TEST_ALLOW_CURRENT_UID 1
#include "userland/pad-companion/PadGithubUpdateBackend.h"

/* 为 boot-switch.c 的 Darwin 服务端路径提供极简 Linux 宿主兼容桩 */
static inline uint64_t pad_test_clock_ns(clockid_t clk)
{
    struct timespec ts;
    (void)clk;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}
#if !defined(__APPLE__) && !defined(clock_gettime_nsec_np)
#define clock_gettime_nsec_np(clk) pad_test_clock_ns(clk)
#endif

#if !defined(__APPLE__) && !defined(strlcpy)
static inline size_t pad_test_strlcpy(char *dst, const char *src, size_t size)
{
    size_t len = strlen(src);
    if (size > 0) {
        size_t copy = len >= size ? size - 1 : len;
        memcpy(dst, src, copy);
        dst[copy] = '\0';
    }
    return len;
}
#define strlcpy pad_test_strlcpy
#endif

/* 受控异步测试桩状态：用于精确阻塞/放行后台回滚与更新线程 */
static pthread_mutex_t g_stub_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_stub_cv = PTHREAD_COND_INITIALIZER;
static int g_stub_started = 0;
static int g_stub_release = 0;
static PadGithubStatus g_stub_rc = PadGhOK;
static int g_stub_rollback_calls = 0;
static int g_stub_update_calls = 0;
static bool g_stub_enter_commit = false;
static const char *g_stub_commit_stage = "backup";

static void stub_reset(PadGithubStatus rc, bool enter_commit, const char *commit_stage)
{
    pthread_mutex_lock(&g_stub_mu);
    g_stub_started = 0;
    g_stub_release = 0;
    g_stub_rc = rc;
    g_stub_enter_commit = enter_commit;
    g_stub_commit_stage = commit_stage;
    pthread_mutex_unlock(&g_stub_mu);
}

static void stub_wait_started(void)
{
    struct timespec deadline;
    assert(clock_gettime(CLOCK_REALTIME, &deadline) == 0);
    deadline.tv_sec += 5;
    pthread_mutex_lock(&g_stub_mu);
    while (!g_stub_started) {
        int rc = pthread_cond_timedwait(&g_stub_cv, &g_stub_mu, &deadline);
        if (rc == ETIMEDOUT) break;
        assert(rc == 0);
    }
    int started = g_stub_started;
    pthread_mutex_unlock(&g_stub_mu);
    assert(started && "OTA worker stub did not start within 5s");
}

static void stub_release_worker(void)
{
    pthread_mutex_lock(&g_stub_mu);
    g_stub_release = 1;
    pthread_cond_broadcast(&g_stub_cv);
    pthread_mutex_unlock(&g_stub_mu);
}

static PadGithubStatus pad_test_run_rollback(const char *proxy, const PadGhRunOpts *opts)
{
    (void)proxy;
    pthread_mutex_lock(&g_stub_mu);
    g_stub_rollback_calls++;
    g_stub_started = 1;
    pthread_cond_broadcast(&g_stub_cv);
    while (!g_stub_release) pthread_cond_wait(&g_stub_cv, &g_stub_mu);
    PadGithubStatus rc = g_stub_rc;
    pthread_mutex_unlock(&g_stub_mu);
    if (opts && opts->progress) opts->progress(opts->context, 60, "rollback");
    return rc;
}

static PadGithubStatus pad_test_run_update(const char *version, bool allow_pre,
                                           const char *proxy, const PadGhRunOpts *opts)
{
    (void)version; (void)allow_pre; (void)proxy;
    if (opts && opts->progress) opts->progress(opts->context, 20, "download");
    pthread_mutex_lock(&g_stub_mu);
    g_stub_update_calls++;
    if (g_stub_enter_commit && opts && opts->commit_gate) {
        const char *stg = g_stub_commit_stage;
        pthread_mutex_unlock(&g_stub_mu);
        (void)opts->commit_gate(opts->context, stg);
        pthread_mutex_lock(&g_stub_mu);
    }
    g_stub_started = 1;
    pthread_cond_broadcast(&g_stub_cv);
    while (!g_stub_release) pthread_cond_wait(&g_stub_cv, &g_stub_mu);
    PadGithubStatus rc = g_stub_rc;
    pthread_mutex_unlock(&g_stub_mu);
    if (opts && opts->cancel_flag && __atomic_load_n(opts->cancel_flag, __ATOMIC_ACQUIRE)) {
        return PadGhCancelled;
    }
    return rc;
}

/* 模拟受信任本地 root 进程连接 boot-switch socket */
#include "tests/boot_switch_stubs/sys/ucred.h"
static int pad_test_getsockopt(int fd, int level, int optname, void *optval, socklen_t *optlen)
{
    if (level == SOL_LOCAL && optname == LOCAL_PEERCRED && optval && optlen && *optlen == sizeof(struct xucred)) {
        struct xucred *c = (struct xucred *)optval;
        c->cr_version = XUCRED_VERSION;
        c->cr_uid = 0;
        return 0;
    }
    return getsockopt(fd, level, optname, optval, optlen);
}

/* 编译期严格校验测试桩与 PadGithubUpdateBackend.h 真实后端函数原型完全一致（R4-96） */
typedef PadGithubStatus (*PadGhRollbackExFn)(const char *, const PadGhRunOpts *);
typedef PadGithubStatus (*PadGhUpdateForChannelExFn)(const char *, bool, const char *, const PadGhRunOpts *);
static const PadGhRollbackExFn g_check_real_rollback_proto = &PadGithubRunRollbackEx;
static const PadGhRollbackExFn g_check_stub_rollback_proto = &pad_test_run_rollback;
static const PadGhUpdateForChannelExFn g_check_real_update_proto = &PadGithubRunUpdateForChannelEx;
static const PadGhUpdateForChannelExFn g_check_stub_update_proto = &pad_test_run_update;

#ifndef __APPLE__
#define __APPLE__ 1
#endif
#define getsockopt pad_test_getsockopt
#define PadGithubRunRollbackEx pad_test_run_rollback
#define PadGithubRunUpdateForChannelEx pad_test_run_update
#define main boot_switch_real_main
#include "userland/boot-switch/boot-switch.c"
#undef main
#undef PadGithubRunUpdateForChannelEx
#undef PadGithubRunRollbackEx
#undef getsockopt

/* 通过真实 AF_UNIX socketpair 与 boot-switch.c::serve_client 交互 */
static void send_cmd(const char *cmd, char *resp, size_t cap)
{
    int fds[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, fds) == 0);
    size_t len = strlen(cmd);
    assert(write(fds[0], cmd, len) == (ssize_t)len);
    serve_client(fds[1]);
    close(fds[1]);

    size_t used = 0;
    while (used + 1 < cap) {
        ssize_t n = read(fds[0], resp + used, cap - 1 - used);
        if (n <= 0) break;
        used += (size_t)n;
    }
    resp[used] = '\0';
    close(fds[0]);
}

static void wait_ota_not_running(void)
{
    for (int i = 0; i < 200; ++i) {
        pthread_mutex_lock(&g_ota_lock);
        int st = g_ota_state;
        pthread_mutex_unlock(&g_ota_lock);
        if (st != 1) return;
        struct timespec ts = {0, 5000000};
        nanosleep(&ts, NULL);
    }
    assert(!"OTA worker did not finish in time");
}

int main(void)
{
    char resp[2048];
    (void)run_daemon;
    (void)boot_switch_real_main;
    assert(g_check_real_rollback_proto != NULL && g_check_stub_rollback_proto != NULL);
    assert(g_check_real_update_proto != NULL && g_check_stub_update_proto != NULL);

    /* 1. 异步 ota-rollback 立即返回 OK（非阻塞）且立即进入 state=running stage=rollback */
    stub_reset(PadGhOK, false, NULL);
    uint64_t t0 = pad_test_clock_ns(CLOCK_MONOTONIC);
    send_cmd("ota-rollback\n", resp, sizeof(resp));
    uint64_t elapsed_ms = (pad_test_clock_ns(CLOCK_MONOTONIC) - t0) / 1000000ULL;
    assert(strcmp(resp, "OK\n") == 0);
    assert(elapsed_ms < 500ULL); /* 立即返回，绝不阻塞等待后台回滚 */

    stub_wait_started();

    send_cmd("ota-status\n", resp, sizeof(resp));
    assert(strncmp(resp, "OK state=running ", 17) == 0);
    assert(strstr(resp, "stage=rollback") != NULL);

    send_cmd("ota-detail\n", resp, sizeof(resp));
    assert(strstr(resp, "\"state\":\"running\"") != NULL);
    assert(strstr(resp, "\"job\":\"rollback\"") != NULL);

    /* 2. 回滚临界阶段拒绝 ota-cancel，且并发 ota-start / ota-rollback 返回 ERR busy */
    send_cmd("ota-cancel\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR critical_stage\n") == 0);

    send_cmd("ota-start\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR busy\n") == 0);

    send_cmd("ota-rollback\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR busy\n") == 0);

    send_cmd("shutdown\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR updating\n") == 0);

    /* 3. 放行后台回滚完成 -> state=done, percent=100, 中文提示 */
    stub_release_worker();
    wait_ota_not_running();

    send_cmd("ota-status\n", resp, sizeof(resp));
    assert(strcmp(resp, "OK state=done percent=100 stage=done code=0\n") == 0);
    send_cmd("ota-detail\n", resp, sizeof(resp));
    assert(strstr(resp, "\"job\":\"rollback\"") != NULL);
    assert(strstr(resp, "已切换至上一引导版本") != NULL);

    /* 4. 回滚失败时返回干净中文错误提示 */
    stub_reset(PadGhUpdateFailed, false, NULL);
    send_cmd("ota-rollback\n", resp, sizeof(resp));
    assert(strcmp(resp, "OK\n") == 0);
    stub_wait_started();
    stub_release_worker();
    wait_ota_not_running();

    send_cmd("ota-status\n", resp, sizeof(resp));
    assert(strncmp(resp, "OK state=error ", 15) == 0);
    send_cmd("ota-detail\n", resp, sizeof(resp));
    assert(strstr(resp, "未检测到可用的上一版本备份") != NULL);
    assert(strstr(resp, "ERR ") == NULL);

    /* 5. ota-start 拒绝 --rollback 参数；download 可取消，backup 返回 ERR committing，switch 返回 ERR critical_stage */
    send_cmd("ota-start --rollback\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR invalid version\n") == 0);

    stub_reset(PadGhOK, true, "backup");
    send_cmd("ota-start\n", resp, sizeof(resp));
    assert(strcmp(resp, "OK\n") == 0);
    stub_wait_started();
    send_cmd("ota-cancel\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR committing\n") == 0);
    send_cmd("ota-rollback\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR busy\n") == 0);
    stub_release_worker();
    wait_ota_not_running();

    stub_reset(PadGhOK, true, "switch");
    send_cmd("ota-start\n", resp, sizeof(resp));
    assert(strcmp(resp, "OK\n") == 0);
    stub_wait_started();
    send_cmd("ota-cancel\n", resp, sizeof(resp));
    assert(strcmp(resp, "ERR critical_stage\n") == 0);
    stub_release_worker();
    wait_ota_not_running();

    assert(g_stub_rollback_calls == 2);
    assert(g_stub_update_calls == 2);
    puts("PASS: boot_switch_ota_rollback_test");
    return 0;
}
