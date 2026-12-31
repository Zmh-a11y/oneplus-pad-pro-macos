#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并暂存四向自动旋屏与触控坐标同步服务（pad-rotated）。"""

from __future__ import annotations

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/rotate/pad-rotated.m"
IDENT = "org.opd2404.rotated"
BINARY = "bin/pad-rotated"
PLIST = "Library/LaunchAgents/org.opd2404.rotated.plist"


def main():
    flags = ("-fobjc-arc", "-fblocks", "-Wno-deprecated-declarations", "-Wno-unused-parameter",
             "-framework", "AppKit", "-framework", "Foundation", "-framework", "CoreGraphics", "-framework", "IOKit")
    build.build_signed(__doc__, "pad-rotated", SRC, IDENT, BINARY, (PLIST,), flags)


if __name__ == "__main__":
    main()
