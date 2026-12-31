/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Linux 宿主测试 Darwin boot-switch.c 用极简 sys/un.h 桩（补齐 BSD sun_len 字段） */
#ifndef PAD_TEST_STUB_SYS_UN_H
#define PAD_TEST_STUB_SYS_UN_H
#include <sys/socket.h>
struct sockaddr_un {
    unsigned char sun_len;
    sa_family_t sun_family;
    char sun_path[104];
};
#endif
