// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host fixture. Only the kernel queue and UIO/file backends are simulated.
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum { AIO_READ=1, AIO_WRITE=2, AIO_VECTOR=64, UIO_MAXIOV=1024,
       UIO_USERSPACE32=5, UIO_USERSPACE64=8, UIO_READ=0, UIO_WRITE=1, FOF_OFFSET=1 };
typedef int proc_t;
typedef size_t user_size_t;
struct user_iovec { char *base; size_t iov_len; };
struct aio_readv_args { uintptr_t aiocbp; };
struct aio_writev_args { uintptr_t aiocbp; };
struct fileproc { char data[16]; size_t len; };
typedef struct {
    int count, space, rw;
    size_t offset;
    struct user_iovec iov[UIO_MAXIOV];
} *uio_t;
typedef struct {
    struct { const struct user_iovec *aio_buf; size_t aio_nbytes, aio_offset; } aiocb;
    uio_t aio_vector;
    int context, flags;
    int64_t returnval;
} aio_workq_entry;
static int live, calls, fail_alloc, fail_io, submit_error, submitted;
static int proc_is64bit(proc_t p) { return p == 64; }
static int aio_queue_async_request(proc_t p, uintptr_t addr, int flags) {
    assert(p == 64 && addr == 123);
    submitted = flags;
    return submit_error;
}
static uio_t uio_create(int count, size_t offset, int space, int rw) {
    if (fail_alloc) return NULL;
    uio_t u = calloc(1, sizeof(*u));
    assert(u && count > 0 && count <= UIO_MAXIOV);
    u->count = count;
    u->offset = offset;
    u->space = space;
    u->rw = rw;
    live++;
    return u;
}
static struct user_iovec *uio_iovsaddr_user(uio_t u) { assert(u); return u->iov; }
static void uio_free(uio_t u) {
    assert(u && live > 0);
    free(u);
    live--;
}
static int copyin_user_iovec_array(const struct user_iovec *src, int space, int n,
                                   struct user_iovec *dst, int capacity) {
    assert(n == capacity && (space == UIO_USERSPACE64 || space == UIO_USERSPACE32));
    if (!src) return EFAULT;
    memcpy(dst, src, (size_t)n * sizeof(*src));
    return 0;
}
static int transfer(int *ctx, struct fileproc *fp, uio_t u, int flags, int64_t *result, int rw) {
    assert(*ctx == 17 && u->rw == rw);
    calls++;
    size_t at = (flags & FOF_OFFSET) ? u->offset : fp->len;
    *result = 0;
    if (fail_io) return EIO;
    size_t limit = rw == UIO_READ ? fp->len : sizeof(fp->data);
    for (int i = 0; i < u->count && at < limit; ++i) {
        size_t n = u->iov[i].iov_len;
        if (!n) continue;
        if (n > limit - at) n = limit - at;
        if (rw == UIO_READ) memcpy(u->iov[i].base, fp->data + at, n);
        else memcpy(fp->data + at, u->iov[i].base, n);
        at += n;
        *result += (int64_t)n;
    }
    if (rw == UIO_WRITE && at > fp->len) fp->len = at;
    return 0;
}
#define fp_readv(...)  transfer(__VA_ARGS__, UIO_READ)
#define fp_writev(...) transfer(__VA_ARGS__, UIO_WRITE)
/* BOARD_FUNCTIONS */

int main(void) {
    int result = -1;
    struct aio_readv_args r = {123};
    struct aio_writev_args w = {123};
    assert(!aio_readv(64, &r, &result) && result == 0 && submitted == (AIO_READ | AIO_VECTOR));
    submit_error = EAGAIN;
    assert(aio_writev(64, &w, &result) == EAGAIN && result == -1 && submitted == (AIO_WRITE | AIO_VECTOR));

    struct fileproc file = {"abcdef", 6};
    char a[3] = {0}, b[5] = {0};
    struct user_iovec v[] = {{NULL, 0}, {a, 2}, {b, 4}};
    aio_workq_entry e = {{v, 3, 1}, NULL, 17, AIO_READ | AIO_VECTOR, 0};
    assert(!aio_prepare_vector(64, &e) && e.aio_vector->space == UIO_USERSPACE64);
    v[1].iov_len = 0; // changing a descriptor after submission must not change this I/O
    assert(!aio_run_vector(&e, &file, FOF_OFFSET) && calls == 1 && e.returnval == 5);
    assert(!strcmp(a, "bc") && !strcmp(b, "def") && !live);
    aio_release_vector(&e); // normal reaping after the worker released ownership

    e.flags = AIO_WRITE | AIO_VECTOR;
    v[1].iov_len = 2;
    v[2].iov_len = 3;
    e.aiocb.aio_nbytes = 3;
    assert(!aio_prepare_vector(32, &e) && e.aio_vector->space == UIO_USERSPACE32);
    assert(!aio_run_vector(&e, &file, 0) && e.returnval == 5 && file.len == 11);
    assert(!memcmp(file.data, "abcdefbcdef", 11) && calls == 2 && !live);
    e.aiocb.aio_nbytes = 3;
    assert(!aio_prepare_vector(64, &e));
    aio_release_vector(&e); // cancelled before execution
    assert(!live && !e.aio_vector && calls == 2);
    e.aiocb.aio_nbytes = 3;
    fail_io = 1;
    assert(!aio_prepare_vector(64, &e));
    assert(aio_run_vector(&e, &file, FOF_OFFSET) == EIO && e.returnval == -1 && !live);
    e.aiocb.aio_nbytes = 0;
    assert(aio_prepare_vector(64, &e) == EINVAL);
    e.aiocb.aio_nbytes = UIO_MAXIOV + 1;
    assert(aio_prepare_vector(64, &e) == EINVAL);
    e.aiocb.aio_nbytes = 3;
    v[2].iov_len = INT_MAX;
    assert(aio_prepare_vector(64, &e) == EINVAL && !live);
    e.aiocb.aio_buf = NULL;
    assert(aio_prepare_vector(64, &e) == EFAULT && !live);
    fail_alloc = 1;
    assert(aio_prepare_vector(64, &e) == ENOMEM && !live);
    return 0;
}
