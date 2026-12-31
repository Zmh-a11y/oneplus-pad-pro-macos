# SPDX-License-Identifier: BSD-2-Clause-Patent
"""安装器解包、ELF 依赖、确定性归档与完整发布门禁。"""

import gzip
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from installer import prebuilt
from scripts import build_pad_boot_switch as switch, build_pad_companion as companion
from scripts import build_pad_osk as osk, build_pad_release as release, build_pad_wifi_service as wifi_svc
from tests.synthetic_fixtures import installer_tools, wifi_kernel
from tests.synthetic_fixtures import make_policy_anchor, make_root_policy
from tests.synthetic_fixtures import BOOT_TOML
from tests.synthetic_fixtures import make_supplicant, make_valid_adt_template, pack_adt_prop
from tests.test_osk_and_bare_tablet_seed import signed_package
from tools import build_installer_img as image, build_installer_rootfs as fs


def elf64(interpreter="/lib/ld-linux-aarch64.so.1", needed=("libone.so.1", "libtwo.so.2")):
    # 把字符串表放在文件偏移和虚拟地址不同的加载段中。
    data = bytearray(1024)
    struct.pack_into("<16sHHIQQQIHHHHHH", data, 0, b"\x7fELF\x02\x01\x01", 3, 183, 1,
                     0, 64, 0, 0, 64, 56, 3 if interpreter else 2, 0, 0, 0)

    def header(index, kind, offset, va, size):
        struct.pack_into("<II6Q", data, 64 + index * 56, kind, 4, offset, va, 0, size, size, 8)

    strings = bytearray(b"\0")
    entries = []
    for name in needed:
        entries.append((1, len(strings)))
        strings.extend(name.encode() + b"\0")
    entries.extend([(5, 0x400080), (10, len(strings)), (0, 0)])
    header(0, 1, 512, 0x400000, 512)
    header(1, 2, 320, 0, len(entries) * 16)
    for i, entry in enumerate(entries):
        struct.pack_into("<qQ", data, 320 + i * 16, *entry)
    data[640:640+len(strings)] = strings
    if interpreter:
        text = interpreter.encode() + b"\0"
        header(2, 3, 256, 0, len(text))
        data[256:256+len(text)] = text
    return bytes(data)


def deb(root, compression, name="usr/bin/tool", link=None):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w" if compression == "zst" else "w:" + compression) as tar:
        directory = tarfile.TarInfo("./usr/bin")
        directory.type = tarfile.DIRTYPE
        tar.addfile(directory)
        if link:
            info = tarfile.TarInfo("./usr/bin/alias")
            info.type, info.linkname = tarfile.SYMTYPE, link
            tar.addfile(info)
        member = tarfile.TarInfo(name)
        member.mode, member.size = 0o755, 3
        tar.addfile(member, io.BytesIO(b"abc"))
    data = raw.getvalue()
    if compression == "zst":
        (root / "payload.tar").write_bytes(data)
        prebuilt._zstd(root / "payload.tar", root / "payload.zst")
        data = (root / "payload.zst").read_bytes()

    def ar(filename, content):
        header = f"{filename + '/':<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(content):<10}" + chr(96) + "\n"
        return header.encode() + content + b"\n" * (len(content) % 2)

    path = root / "test.deb"
    path.write_bytes(b"!<arch>\n" + ar("debian-binary", b"2.0\n") + ar("control.tar.gz", b"odd")
                     + ar("data.tar." + compression, data))
    return path


class TempCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, name, data=b"sample", mode=0o644):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        return path


class RootfsTests(TempCase):
    def test_static_online_helper_arm64(self):
        gcc = shutil.which("aarch64-linux-gnu-gcc")
        ndk = os.environ.get("ANDROID_NDK_HOME")
        if gcc:
            compiler = [gcc]
        elif ndk:
            tools = Path(ndk) / "toolchains/llvm/prebuilt"
            clang = next(tools.glob("*/bin/clang.exe" if os.name == "nt" else "*/bin/clang"), None)
            if not clang:
                self.skipTest("未找到 NDK 编译器")
            compiler = [clang, "--target=aarch64-linux-android30"]
        else:
            self.skipTest("需要 ARM64 Linux 交叉编译器或 Android NDK")
        output = self.root / "pad-f2fs-online-shrink"
        subprocess.run([*compiler, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-static",
                        fs.ROOT / "boot/installer/f2fs_online_shrink.c", "-o", output], check=True)
        elf = output.read_bytes()
        self.assertEqual(struct.unpack_from("<H", elf, 18)[0], 183)
        self.assertEqual(fs.inspect_elf64_deps(elf), fs.ElfDeps(None, ()))

    def test_lock(self):
        packages = fs.load_lockfile()
        self.assertEqual(len(packages), 61)
        self.assertEqual(len({d["filename"] for d in packages}), 61)
        expected = set(("busybox-static ca-certificates cpio dosfstools e2fsprogs gcc-14-base gdisk "
                        "libacl1 libblkid1 libbz2-1.0 libc6 libcap2 libcom-err2 libcrypt1 libdb5.3t64 "
                        "libdbus-1-3 libexpat1 libext2fs2t64 libffi8 libgcc-s1 libgcrypt20 libgpg-error0 "
                        "liblz4-1 liblzfse1 liblzma5 libmount1 libncursesw6 libnl-3-200 libnl-genl-3-200 "
                        "libnl-route-3-200 libpcre2-8-0 libpcsclite1 libpopt0 libpython3.12-minimal "
                        "libpython3.12-stdlib libreadline8t64 libselinux1 libsmartcols1 libsqlite3-0 "
                        "libssl3t64 libstdc++6 libsystemd0 libtinfo6 libudev1 libuuid1 libzstd1 mount "
                        "python3-cffi-backend python3-cryptography python3.12-minimal tar util-linux "
                        "wpasupplicant zlib1g zstd f2fs-tools dmsetup libdevmapper1.02.1 mtools iw lzfse").split())
        self.assertEqual(expected, {d["name"] for d in packages})
        for row in packages:
            self.assertRegex(row["sha256"], "^[0-9a-f]{64}$")
            self.assertEqual(row["url"].split("/")[-1], row["filename"])
        text = (fs.ROOT / "pins/installer-rootfs.lock.toml").read_text(encoding="utf-8")
        for old, new in (('name = "iw"', 'name = "unused"'), ('name = "iw"', 'name = "mtools"'),
                         ("https://", "http://"), ("version =", "unknown ="),
                         (packages[0]["sha256"], "A" * 64), (packages[0]["filename"], packages[1]["filename"])):
            with self.subTest(old=old), self.assertRaises(ValueError):
                fs.load_lockfile(self.put("bad.toml", text.replace(old, new).encode()))

    def test_deb_formats_and_relative_links(self):
        for suffix in ("gz", "zst", "xz", "bz2"):
            with self.subTest(suffix=suffix):
                folder = self.root / suffix
                fs.extract_deb(deb(self.root, suffix, link="tool"), folder)
                self.assertEqual((folder / "usr/bin/tool").read_bytes(), b"abc")
                self.assertEqual((folder / "usr/bin/alias").read_bytes(), b"abc")
                if os.name == "posix":
                    self.assertEqual(os.readlink(folder / "usr/bin/alias"), "tool")
                    self.assertTrue((folder / "usr/bin/tool").stat().st_mode & 0o111)

    def test_dpkg_only_on_request(self):
        package = deb(self.root, "gz")
        dest = self.root / "sysroot"
        with patch.object(fs.subprocess, "run") as run:
            fs.extract_deb(package, dest)
            run.assert_not_called()
            if os.name == "posix":
                link = dest / "usr/lib/python3.12/sitecustomize.py"
                link.parent.mkdir(parents=True)
                link.symlink_to("/etc/python3.12/sitecustomize.py")
            fs.extract_deb(package, dest, use_dpkg_deb=True)
            run.assert_called_once_with(["dpkg-deb", "-x", package.resolve(), dest.resolve()], check=True)
            if os.name == "posix":
                self.assertEqual(link.resolve(), dest.resolve() / "etc/python3.12/sitecustomize.py")

    def test_cross_compile_commands(self):
        def find(name):
            return name if name == "mock-strip" else None
        with patch.object(fs.shutil, "which", side_effect=find), patch.object(fs.subprocess, "run") as run:
            fs.main(["--build-binaries-only", "--output", str(self.root), "--cross-prefix", "mock-"])
        compiled = {}
        stripped = set()
        for call in run.call_args_list:
            cmd, = call.args
            self.assertTrue(call.kwargs["check"])
            if cmd[0] == "mock-strip":
                stripped.add(cmd[-1].name)
            else:
                self.assertEqual(cmd[:7], ["mock-gcc", "-std=c11", "-O2", "-Wall", "-Wextra",
                                           "-Werror", "-static"])
                compiled[cmd[-1].name] = call.kwargs["input"]
                if cmd[-1].name == "pad-f2fs-online-shrink":
                    self.assertEqual(cmd[7], fs.ROOT / "boot/installer/f2fs_online_shrink.c")
                    self.assertTrue(cmd[7].is_file())
        self.assertEqual(stripped, {"pad-installer-ui", "boot-switch", "reboot-bootloader",
                                    "pad-f2fs-online-shrink"})
        self.assertEqual(compiled.keys(), stripped)
        self.assertIn(b"LINUX_REBOOT_CMD_RESTART2", compiled["reboot-bootloader"])

    def test_reject_unsafe_deb(self):
        for name, target in (("../escape", None), ("/escape", None), ("C:/escape", None),
                             ("..\\escape", None), ("usr/bin/tool", "../../../escape"),
                             ("usr/bin/tool", "/etc/shadow"), ("usr/bin/alias/escape", "tool")):
            with self.subTest(name=name, target=target), self.assertRaises(ValueError):
                fs.extract_deb(deb(self.root, "gz", name, target), self.root / "dest")
        self.assertFalse((self.root / "escape").exists())
        for broken in (b"invalid", b"!<arch>\nshort", deb(self.root, "gz").read_bytes()[:-10]):
            with self.assertRaises(ValueError):
                fs.extract_deb(self.put("bad.deb", broken), self.root / "dest")

    def test_elf(self):
        blob = elf64()
        self.assertEqual(fs.inspect_elf64_deps(blob),
                         ("/lib/ld-linux-aarch64.so.1", ("libone.so.1", "libtwo.so.2")))
        self.assertEqual(fs.inspect_elf64_deps(elf64(None, ())), (None, ()))
        for broken in (blob[:32], blob[:660], blob.replace(b"ELF\x02", b"ELF\x01"),
                       blob.replace(b"ELF\x02\x01", b"ELF\x02\x02"),
                       blob.replace(struct.pack("<Q", 0x400080), struct.pack("<Q", 0x500000))):
            with self.assertRaises(ValueError):
                fs.inspect_elf64_deps(broken)

    def test_rootfs_dependencies(self):
        self.put("bin/program", elf64(), 0o755)
        self.put("bin/env-script", b"#!/usr/bin/env python3\n", 0o755)
        self.put("bin/script", b"#!/bin/sh\n", 0o755)
        self.put("lib/modules/test.ko", b"\x7fELF")
        self.put("opt/caihong/module.py", b"#!/missing\n")
        items = [self.put("usr/bin/env", mode=0o755), self.put("bin/python3", mode=0o755),
                 self.put("bin/sh", mode=0o755), self.put("lib/ld-linux-aarch64.so.1", mode=0o755),
                 self.put("lib/aarch64-linux-gnu/libone.so.1", elf64(None, ("libhelper.so",))),
                 self.put("usr/lib/aarch64-linux-gnu/libtwo.so.2"), self.put("lib/libhelper.so")]
        fs.verify_rootfs_runnable(self.root)
        for path in items:
            with self.subTest(missing=path.name):
                old = path.rename(path.with_suffix(".disabled"))
                with self.assertRaises(ValueError):
                    fs.verify_rootfs_runnable(self.root)
                old.rename(path)
        if os.name == "posix":
            items[3].chmod(0o644)
            with self.assertRaises(ValueError):
                fs.verify_rootfs_runnable(self.root)
            items[3].chmod(0o755)
            (self.root / "bin/dangling").symlink_to("missing")
            with self.assertRaises(ValueError):
                fs.verify_rootfs_runnable(self.root)

    def test_reproducible_ramdisk(self):
        for name in ["busybox", *fs.PROGRAMS]:
            self.put("sys/usr/bin/" + name, elf64(None, ()))
        for name in fs.STATIC:
            self.put("static/" + name, elf64(None, ()))
        for tool in ("mkapfs", "apfsck"):
            self.put("apfs/" + tool, elf64(None, ()))
        self.put("sys/usr/lib/python3.12/os.py")
        self.put("sys/usr/lib/python3.12/test/unused.py")
        self.put("sys/usr/share/ca-certificates/mozilla/root.crt", b"cert")
        self.put("sys/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1", elf64(None, ()))
        module = self.put("tablet.ko")
        def build(folder):
            return fs.assemble_rootfs(self.root / "sys", self.root / folder / "root",
                                      binaries_dir=self.root / "static", apfs_tools_dir=self.root / "apfs",
                                      kmods=[module]).read_bytes()
        first = build("one")
        self.assertEqual(first, build("two"))
        self.assertEqual(first[4:8], bytes(4))
        entries = dict(image._members(gzip.decompress(first)))
        for name in ("bin/sh", "bin/mkfs.ext4", "bin/mdeltree", "bin/mdel",
                     "etc/resolv.conf", "lib/ld-linux-aarch64.so.1"):
            self.assertTrue(stat.S_ISLNK(entries[name][0]))
        for name in ("bin/mkapfs", "bin/apfsck", "bin/boot-switch", "bin/busybox", "bin/iw",
                     "bin/pad-f2fs-online-shrink"):
            self.assertEqual(entries[name][0], stat.S_IFREG | 0o755)
        self.assertIn("lib/modules/tablet.ko", entries)
        self.assertNotIn("usr/lib/python3.12/test/unused.py", entries)
        self.assertEqual((self.root / "one/root/etc/ssl/certs/ca-certificates.crt").read_bytes(), b"cert\n")
        # 若缺少 mkapfs/apfsck，require_apfs=True 的完整安装能力校验必须报错拦截
        fs.assemble_rootfs(self.root / "sys", self.root / "no-apfs/root",
                           binaries_dir=self.root / "static", kmods=[module])
        with self.assertRaisesRegex(ValueError, "mkapfs"):
            fs.verify_installer_capabilities(self.root / "no-apfs/root", require_apfs=True)

    def test_overlay(self):
        entries = dict(image._members(image.build_overlay()))
        for name in ("opt/caihong/installer/macos_seed.py", "opt/caihong/scripts/build_pad_osk.py",
                     "opt/caihong/scripts/build_pad_wifi_service.py"):
            self.assertGreater(entries[name][1], 0)
        for name in ("etc/udhcpc.script", "usr/share/udhcpc/default.script"):
            self.assertEqual(entries[name][0], stat.S_IFREG | 0o755)


class ReleaseTests(TempCase):
    def setUp(self):
        super().setUp()
        adt_bytes, slots = make_valid_adt_template()
        self.put("addon/bin/coverd", mode=0o755)
        make_supplicant(self.root / "addon", interval=30)
        self.put("core/" + release.KIT + "/fileset_segmented.py")
        self.put("core/" + release.KIT + "/unrelated.o")
        self.put("core/" + release.PROFILE, b"[kernel.prelink]\nroots=[\"fixture\"]\n")
        for name in ("OS", "App", "SystemOS"):
            self.put("boot/" + name + ".vroot")
        for tool in ("mkapfs", "apfsck", "lzfse"):
            self.put("host/" + tool, mode=0o755)
        from tests.synthetic_fixtures import make_baa_compat_libs, make_gpu_bundle
        cd_list = ["ab" * 20, make_gpu_bundle(self.root / "addon"), *make_baa_compat_libs(self.root / "addon")]
        for module, folder in ((switch, "boot-switch"), (companion, "pad-companion"),
                               (osk, "pad-osk"), (wifi_svc, "wifi-service")):
            cd_list.append(signed_package(module, self.root / folder))
        import hashlib as _hl, io as _io, zipfile as _zf
        comp_dir = self.root / "pad-companion"
        upd_buf = _io.BytesIO()
        upd_buf.write(b"#!/usr/bin/env python3\n")
        with _zf.ZipFile(upd_buf, "w", compression=_zf.ZIP_DEFLATED) as zf:
            zf.writestr("__main__.py", b"print('ok')\n")
            zf.writestr("VERSION", b"1.2.3\n")
        upd_bytes = upd_buf.getvalue()
        upd_path = comp_dir / "bin/pad-update"
        upd_path.parent.mkdir(parents=True, exist_ok=True)
        upd_path.write_bytes(upd_bytes)
        upd_path.chmod(0o755)
        comp_report = json.loads((comp_dir / "report.json").read_text(encoding="utf-8"))
        comp_report["project_version"] = "1.2.3"
        comp_report["files"]["bin/pad-update"] = _hl.sha256(upd_bytes).hexdigest()
        (comp_dir / "report.json").write_text(json.dumps(comp_report), encoding="utf-8")
        img = self.root / "installer.img"
        image.build_installer_img(self.put("Image"), img, extra_bin=installer_tools(self.root), gzip_overlay=True, version="1.2.3")
        self.output = self.root / "release"
        self.args = dict(output=self.output, version="v1.2.3", stage0=self.put("stage0.bin"),
                         uefi=self.put("uefi.bin"), adt=self.put("kernel.macho.adt", adt_bytes),
                         identity_offsets=self.put("identity-offsets.json", json.dumps(slots).encode()),
                         unixnu_toml=self.put("unixnu.toml", BOOT_TOML),
                         root_policies=self.put("boot/root-policies.bin", make_root_policy(external_dir=self.root / "boot")),
                         kernel=self.put("mach.release", wifi_kernel() + make_policy_anchor()), startup_json=self.put(
                             "startup.o.json", json.dumps({"arguments": [
                                 "--target=arm64e-apple-darwin", "-DXNU_BOARD_OPD2404=1",
                                 "-mkernel", "-fptrauth-function-pointer-type-discrimination",
                                 "-fptrauth-block-descriptor-pointers"]}).encode()),
                         unixnu_root=self.root / "core", userland_addon=self.root / "addon",
                         cdhashes=self.put("cdhashes.json", json.dumps(sorted(set(cd_list))).encode()),
                         boot_switch=self.root / "boot-switch", companion=self.root / "pad-companion",
                         osk=self.root / "pad-osk", wifi_service=self.root / "wifi-service",
                         host_tools=self.root / "host", installer_img=img)

    def test_effective_kernel_args(self):
        text = BOOT_TOML.decode()
        self.assertEqual(prebuilt.audit_boot_config(text), text)
        for invalid in ("", "ethernet=0", "opd2404-wifi-pcie=2", "wifi-aj=2", "gpu-addon=0",
                        "wifi-fw=2", "gpu-addon=1", "pad-attempt=1"):
            conflict = text.replace("observe=1", "observe=1 " + invalid) if invalid else text.replace("observe=1", "observe=0")
            with self.subTest(invalid=invalid), self.assertRaises(prebuilt.ComplianceError):
                prebuilt.audit_boot_config(conflict)

        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_boot_config(text.replace(" gpu-addon=1", ""))

    def test_final_tool_links(self):
        regular = stat.S_IFREG | 0o755, 4
        symlink = stat.S_IFLNK | 0o777
        folder = stat.S_IFDIR | 0o755, 0
        files = {"bin": folder, "usr": folder, "usr/bin": folder,
                 "bin/mdeltree": (symlink, 5), "bin/mcopy": regular,
                 "bin/python3": (symlink, 21), "usr/bin/python3.12": regular}
        links = {"bin/mdeltree": b"mcopy", "bin/python3": b"../usr/bin/python3.12"}
        for name in links:
            self.assertTrue(image._command_target(files, links, name))
        links["bin/mdeltree"] = b"absent"
        self.assertIsNone(image._command_target(files, links, "bin/mdeltree"))
        for target in (b"mdeltree", b"../usr/bin/python3.12"):
            links["bin/mdeltree"] = target
            with self.assertRaises(ValueError):
                image._command_target(files, links, "bin/mdeltree")
        files["usr/bin/python3.12"] = stat.S_IFREG | 0o644, 4
        self.assertIsNone(image._command_target(files, links, "bin/python3"))

    def test_complete_release(self):
        manifest = release.build_release(**self.args)
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(prebuilt.verify_release_dir(self.output, audit=True), manifest)
        self.assertEqual(json.loads((self.output / "prebuilt-manifest.json").read_bytes()), manifest)
        self.assertEqual(set(manifest["archives"]), set(prebuilt.ARCHIVE_NAMES))
        self.assertEqual(len((self.output / "PREBUILT-SHA256SUMS").read_bytes().splitlines()), 6)
        with patch("builtins.print"):
            release.main(["--verify-only", str(self.output)])
        for kind, name in prebuilt.ARCHIVE_NAMES.items():
            prebuilt.extract_archive(self.output / name, self.root / "files" / kind, kind=kind)
        dest = self.root / "files"
        for name in ("boot/stage0.bin", "boot/uefi.bin", "boot/root-policies.bin", "boot/OS.vroot",
                     "boot/kernel.macho.adt", "kernel/mach.release", "kernel/startup.o.json",
                     "kernel/prelink/" + release.KIT + "/fileset_segmented.py",
                     "kernel/prelink/" + release.PROFILE, "userland/addon/bin/coverd",
                     "userland/boot-switch/" + switch.BINARY, "userland/pad-companion/" + companion.BINARY,
                     "userland/addon/bin/pad-diag.sh",
                     "userland/pad-osk/" + osk.BINARY, "userland/wifi-service/" + wifi_svc.BINARY,
                     "host_tools/lzfse", "host_tools/mkapfs", "host_tools/apfsck"):
            self.assertTrue((dest / name).is_file(), name)
        diag_bytes = (dest / "userland/addon/bin/pad-diag.sh").read_bytes()
        self.assertTrue(diag_bytes.startswith(b"#!/bin/sh\n"))
        self.assertNotIn(b"\r\n", diag_bytes)
        comp_manifest = json.loads((dest / "userland/pad-companion/report.json").read_text(encoding="utf-8"))
        self.assertNotIn("bin/pad-diag.sh", comp_manifest["files"])
        self.assertFalse(list(dest.rglob("unrelated.o")))
        job = dest / "userland/addon" / prebuilt.WIFI_SUPPLICANT[-1]
        self.assertEqual(plistlib.loads(job.read_bytes())["ThrottleInterval"], 1)
        (self.root / "addon" / prebuilt.WIFI_SUPPLICANT[0]).unlink()
        with self.assertRaisesRegex(prebuilt.ComplianceError, "unixnu-wpa_supplicant"):
            release.build_release(**dict(self.args, output=self.root / "no-supplicant"))
        make_supplicant(self.root / "addon")
        # 跨包一致性门禁：旧版本 installer.img 或漏传 wifi-service 必须被拦截
        stale_img = self.root / "stale-installer.img"
        image.build_installer_img(self.put("Image"), stale_img, extra_bin=installer_tools(self.root), gzip_overlay=True, version="1.2.2")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "不一致"):
            release.build_release(**dict(self.args, output=self.root / "bad-ver", installer_img=stale_img))
        with self.assertRaisesRegex(prebuilt.ComplianceError, "wifi-service"):
            release.build_release(**dict(self.args, output=self.root / "no-wifi-svc", wifi_service=None))
        # BAA/IDS 兼容动态库强制门禁：缺任一 dylib 或缺 CDHash 必须被拦截
        baa_file = self.root / "addon" / prebuilt.BAA_COMPAT_LIBS[0]
        baa_backup = baa_file.read_bytes()
        baa_file.unlink()
        with self.assertRaisesRegex(prebuilt.ComplianceError, "libunixnu_baa_compat.dylib"):
            release.build_release(**dict(self.args, output=self.root / "no-baa-dylib"))
        baa_file.write_bytes(baa_backup)
        baa_file.chmod(0o755)
        cd_path = self.root / "cdhashes.json"
        orig_cds = cd_path.read_text(encoding="utf-8")
        from scripts import build_pad_baa_compat as baa_mod
        baa_hash = baa_mod.verify_dylib_and_cdhash(baa_file, "org.unixnu.baa-compat")["cdhash"]
        filtered_cds = [h for h in json.loads(orig_cds) if h.lower() != baa_hash.lower()]
        cd_path.write_text(json.dumps(filtered_cds), encoding="utf-8")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "CDHash"):
            release.build_release(**dict(self.args, output=self.root / "no-baa-cdhash"))
        cd_path.write_text(orig_cds, encoding="utf-8")
        # 显式传入 --baa-compat 目录应通过（即使原 addon 不含或旧版缺 CDHash）
        baa_pkg = self.root / "baa-compat-pkg"
        (baa_pkg / "lib").mkdir(parents=True)
        baa_metas = {}
        for rel, ident in prebuilt.BAA_COMPAT_SPECS:
            src_lib = self.root / "addon" / rel
            dst_lib = baa_pkg / rel
            shutil.copyfile(src_lib, dst_lib)
            dst_lib.chmod(0o755)
            baa_metas[rel] = baa_mod.verify_dylib_and_cdhash(dst_lib, ident)
        p_rel, s_rel = prebuilt.BAA_COMPAT_LIBS
        (baa_pkg / "report.json").write_text(json.dumps({
            "built": True,
            "cdhash": baa_metas[p_rel]["cdhash"],
            "sha256": baa_metas[p_rel]["sha256"],
            "extra_cdhashes": [baa_metas[s_rel]["cdhash"]],
            "files": {rel: m["sha256"] for rel, m in baa_metas.items()},
        }), encoding="utf-8")
        baa_file.unlink()
        cd_path.write_text(json.dumps(filtered_cds), encoding="utf-8")
        release.build_release(**dict(self.args, output=self.root / "with-baa-pkg", baa_compat=baa_pkg))
        baa_file.write_bytes(baa_backup)
        baa_file.chmod(0o755)
        cd_path.write_text(orig_cds, encoding="utf-8")
        self.put("release/test.dmg")
        with self.assertRaises(prebuilt.ComplianceError):
            release.verify_release(self.output)

    def test_forbidden_inputs(self):
        with patch.object(release, "_publish") as publish:
            for name, content in (("addon/test.dmg", b"bad"), ("addon/firmware/radio.bin", b"bad"),
                                  ("addon/bin/renamed", b"com.apple.kec.corecrypto"),
                                  ("mach.release", b"com.apple.kec.corecrypto"),
                                  ("kernel.macho.adt", b"private" + bytes(121))):
                path = self.root / name
                original = path.read_bytes() if path.exists() else None
                self.put(name, content)
                with self.subTest(name=name), self.assertRaises(prebuilt.ComplianceError):
                    release.build_release(**self.args, publish=True)
                if original is not None:
                    path.write_bytes(original)
                else:
                    path.unlink()
                    if path.parent.name == "firmware":
                        path.parent.rmdir()
            publish.assert_not_called()

    def test_stage0_and_publish_commands(self):
        def make(cmd, *, check):
            self.assertTrue(check)
            self.assertEqual(cmd[:3], ["make", "-C", release.ROOT / "boot/stage0"])
            self.assertIn("CROSS=mock-", cmd)
            out = Path(next(v[4:] for v in cmd if isinstance(v, str) and v.startswith("OUT=")))
            out.mkdir()
            (out / "stage0.bin").write_bytes(b"stage0")

        self.args.update(stage0=None, build_stage0=True, cross_prefix="mock-")
        # 限定模拟范围，保留归档编解码器的真实 subprocess 调用。
        with patch.object(release, "subprocess") as commands:
            commands.run.side_effect = make
            manifest = release.build_release(**self.args)
            commands.run.assert_called_once()
        for status, verb in ((0, "upload"), (1, "create")):
            with patch.object(release, "subprocess") as commands:
                commands.run.return_value.returncode = status
                release._publish(self.output, "1.2.3", manifest)
                cmd = commands.run.call_args.args[0]
                self.assertEqual(cmd[:4], ["gh", "release", verb, "v1.2.3"])
                self.assertEqual({Path(p).name for p in cmd if Path(p).is_absolute()},
                                 {p.name for p in self.output.iterdir()})

    def test_signed_input_and_image_required_to_verify(self):
        package = self.root / "pad-osk" / osk.BINARY
        original = package.read_bytes()
        package.write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            release.build_release(**self.args)
        package.write_bytes(original)
        self.args["installer_img"].write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            release.build_release(**self.args)

    def test_failed_audit_blocks_publish(self):
        with patch.object(prebuilt, "verify_release_dir", side_effect=prebuilt.ComplianceError("拒绝")) as audit, \
                patch.object(release, "_publish") as publish:
            with self.assertRaises(prebuilt.ComplianceError):
                release.build_release(**self.args, publish=True)
            audit.assert_called_once()
            staged_dir = audit.call_args.args[0]
            self.assertNotEqual(staged_dir, self.output)
            self.assertEqual(
                audit.call_args.kwargs,
                dict(audit=True, public_keys=None, require_signature=False, require_all_packages=True),
            )
            self.assertFalse(self.output.exists())
            publish.assert_not_called()

    def test_structured_adt_property_offset_and_residue_audit(self):
        adt, offsets = make_valid_adt_template()
        boot_dir = self.root / "struct-boot"
        boot_dir.mkdir()
        (boot_dir / "kernel.macho.adt").write_bytes(adt)
        (boot_dir / "identity-offsets.json").write_text(json.dumps(offsets), encoding="utf-8")
        release._audit_adt(boot_dir)

        # 二次审查第 7 节独立反例：128 字节全零非结构化假模板必须被拒绝
        zero_slots = dict(wifi_mac=[0], bt_mac=[6], board_serial=[12], mlb=[24], system_uuid=[48], unique_chip_id=[88])
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_adt_template(bytes(128), zero_slots)

        # 缺少 /chosen 内存属性（如 dram-base）或缺少 /arm-io/bluetooth 第二蓝牙地址时必须拦截
        no_mem = bytearray()
        no_mem.extend(struct.pack("<II", 2, 1))
        no_mem.extend(pack_adt_prop("name", b"device-tree\0"))
        no_mem.extend(pack_adt_prop("serial-number", bytes(13)))
        no_mem.extend(struct.pack("<II", 1, 0))
        no_mem.extend(pack_adt_prop("name", b"chosen\0"))
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_adt_template(bytes(no_mem), offsets)

        # 若缺少第二处蓝牙节点偏移或偏移指错属性，必须拦截
        bad_offsets = dict(offsets, bt_mac=[offsets["bt_mac"][0]])
        (boot_dir / "identity-offsets.json").write_text(json.dumps(bad_offsets), encoding="utf-8")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "bt_mac"):
            release._audit_adt(boot_dir)

    def test_release_version_parity_gate(self):
        import hashlib
        import io
        import zipfile
        from scripts import pad_adt_identity

        # 1. build_release 自动向模板 ADT 写入 opd2404-project-version 并重算 identity-offsets.json
        manifest = release.build_release(**self.args)
        self.assertEqual(manifest["version"], "1.2.3")
        with prebuilt._audited(self.output / manifest["archives"]["boot"]["filename"], "boot") as (tar, members):
            adt_member = next(m for m in members if m.isfile() and m.name == "kernel.macho.adt")
            adt_bytes = tar.extractfile(adt_member).read()
            self.assertEqual(pad_adt_identity.read_board_project_version(adt_bytes), "1.2.3")
            offsets_member = next(m for m in members if m.isfile() and m.name == "identity-offsets.json")
            offsets_json = json.loads(tar.extractfile(offsets_member).read())
            self.assertEqual(offsets_json, pad_adt_identity.recompute_identity_offsets(bytearray(adt_bytes)))

        # 2. 篡改 boot 归档中 kernel.macho.adt 版本为旧版本时 verify_release 必须拦截
        tampered = self.root / "tampered-boot-ver"
        shutil.copytree(self.output, tampered)
        boot_stage = self.root / "tampered-boot-stage"
        prebuilt.extract_archive(tampered / manifest["archives"]["boot"]["filename"], boot_stage, kind="boot")
        adt_buf = bytearray((boot_stage / "kernel.macho.adt").read_bytes())
        pad_adt_identity.add_board_project_version(adt_buf, version="1.2.2")
        (boot_stage / "kernel.macho.adt").write_bytes(bytes(adt_buf))
        (boot_stage / "identity-offsets.json").write_text(
            json.dumps(pad_adt_identity.recompute_identity_offsets(adt_buf), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        boot_arc = tampered / manifest["archives"]["boot"]["filename"]
        prebuilt.pack_archive(boot_stage, boot_arc, kind="boot")
        new_sha = hashlib.sha256(boot_arc.read_bytes()).hexdigest()
        m_json = json.loads((tampered / prebuilt.MANIFEST_NAME).read_bytes())
        m_json["archives"]["boot"]["sha256"] = new_sha
        m_json["archives"]["boot"]["size"] = boot_arc.stat().st_size
        (tampered / prebuilt.MANIFEST_NAME).write_text(json.dumps(m_json, indent=2) + "\n", encoding="utf-8")
        sums_lines = []
        for entry_name in sorted(p.name for p in tampered.iterdir() if p.name != prebuilt.SUMS_NAME):
            sums_lines.append(f"{hashlib.sha256((tampered / entry_name).read_bytes()).hexdigest()}  {entry_name}")
        (tampered / prebuilt.SUMS_NAME).write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "ADT 版本"):
            release.verify_release(tampered)

        # 3. 传入含旧版本 project_version 的 pad-companion 时 build_release 必须拦截
        stale_comp = self.root / "stale-companion"
        shutil.copytree(self.root / "pad-companion", stale_comp)
        comp_report = json.loads((stale_comp / "report.json").read_text(encoding="utf-8"))
        comp_report["project_version"] = "1.2.2"
        (stale_comp / "report.json").write_text(json.dumps(comp_report), encoding="utf-8")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "pad-companion 版本"):
            release.build_release(**dict(self.args, output=self.root / "bad-comp-ver", companion=stale_comp))

        # 4. 传入含旧版本 VERSION 的 pad-update zipapp 时 build_release 必须拦截
        stale_upd_comp = self.root / "stale-upd-companion"
        shutil.copytree(self.root / "pad-companion", stale_upd_comp)
        upd_file = stale_upd_comp / "bin/pad-update"
        upd_buf = io.BytesIO()
        upd_buf.write(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(upd_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("__main__.py", b"print('ok')\n")
            zf.writestr("VERSION", b"1.2.2\n")
        upd_bytes = upd_buf.getvalue()
        upd_file.write_bytes(upd_bytes)
        comp_report2 = json.loads((stale_upd_comp / "report.json").read_text(encoding="utf-8"))
        comp_report2["project_version"] = "1.2.3"
        comp_report2["files"]["bin/pad-update"] = hashlib.sha256(upd_bytes).hexdigest()
        (stale_upd_comp / "report.json").write_text(json.dumps(comp_report2), encoding="utf-8")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "pad-update 内置版本"):
            release.build_release(**dict(self.args, output=self.root / "bad-upd-ver", companion=stale_upd_comp))


if __name__ == "__main__":
    unittest.main()
