/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Linux 宿主测试 Darwin boot-switch.c 用极简 removefile.h 桩 */
#ifndef PAD_TEST_STUB_REMOVEFILE_H
#define PAD_TEST_STUB_REMOVEFILE_H
#ifndef REMOVEFILE_RECURSIVE
#define REMOVEFILE_RECURSIVE 1
#endif
static inline int removefile(const char *p, void *st, unsigned int flags)
{
    (void)p; (void)st; (void)flags;
    return 0;
}
#endif
