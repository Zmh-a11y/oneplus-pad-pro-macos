/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Linux 宿主测试 Darwin boot-switch.c 用极简 sys/sysctl.h 桩 */
#ifndef PAD_TEST_STUB_SYS_SYSCTL_H
#define PAD_TEST_STUB_SYS_SYSCTL_H
#include <stddef.h>
static inline int sysctlbyname(const char *name, void *oldp, size_t *oldlenp, void *newp, size_t newlen)
{
    (void)name; (void)oldp; (void)oldlenp; (void)newp; (void)newlen;
    return -1;
}
#endif
