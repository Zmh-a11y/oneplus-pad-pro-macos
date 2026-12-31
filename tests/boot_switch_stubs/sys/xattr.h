/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Linux 宿主测试 Darwin boot-switch.c 用极简 sys/xattr.h 桩 */
#ifndef PAD_TEST_STUB_SYS_XATTR_H
#define PAD_TEST_STUB_SYS_XATTR_H
#include <stdint.h>
#include <sys/types.h>
#ifndef XATTR_NOFOLLOW
#define XATTR_NOFOLLOW 0x0001
#endif
static inline int removexattr(const char *p, const char *n, int opt)
{
    (void)p; (void)n; (void)opt;
    return -1;
}
#endif
