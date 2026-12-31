/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Linux 宿主测试 Darwin boot-switch.c 用极简 sys/ucred.h 桩 */
#ifndef PAD_TEST_STUB_SYS_UCRED_H
#define PAD_TEST_STUB_SYS_UCRED_H
#include <sys/types.h>
#ifndef SOL_LOCAL
#define SOL_LOCAL 0
#endif
#ifndef LOCAL_PEERCRED
#define LOCAL_PEERCRED 1
#endif
#ifndef XUCRED_VERSION
#define XUCRED_VERSION 0
#endif
struct xucred {
    unsigned int cr_version;
    uid_t cr_uid;
};
#endif
