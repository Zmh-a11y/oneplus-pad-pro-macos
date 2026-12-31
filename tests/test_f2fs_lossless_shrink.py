# SPDX-License-Identifier: BSD-2-Clause-Patent
"""用合成超级块、内存 GPT 和临时文件验证保留 Android 数据的安装事务。"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from installer import assemble, f2fs_shrink as fs, layout, tablet_setup as tablet
from installer.wizard_controller import WizardController
from scripts import pad_install as cli
from tests.synthetic_fixtures import zap_nodes
from tests.synthetic_fixtures import installer_tools, make_policy_anchor, make_root_policy
from tests.synthetic_fixtures import (
    make_valid_adt_template,
    make_valid_gmu_fw,
    make_valid_nt36532_fw,
    make_valid_sqe_fw,
    make_valid_zap_fw,
)
from tests.test_boot_v2_and_device_firmware import _make_fdt
from tools import build_installer_img as builder
if __package__:
    from .test_installer_transactions import MemoryDevice
else:
    from test_installer_transactions import MemoryDevice


GIB = 1 << 30
BLOCK = 4096
BLOCKS = 512_000_000_000 // BLOCK
VALID = 48 * GIB // BLOCK
CP = 512


def image(shift=9, blocks=BLOCKS, valid=VALID):
    # 只创建两组检查点所需的前缀，卷容量由超级块描述。
    raw = bytearray((CP + 513) * BLOCK)
    segments = (blocks - CP) // 512
    main = segments - 1024
    for start in (1024, 5120):
        struct.pack_into("<IHH", raw, start, 0xF2F52010, 1, 15)
        struct.pack_into("<6I", raw, start + 8, shift, 12 - shift, 12, 9, 1, 1)
        struct.pack_into("<Q", raw, start + 36, blocks)
        struct.pack_into("<7I", raw, start + 44, main, segments, 2, 32, 512, 478, main)
        struct.pack_into("<II", raw, start + 72, CP, CP)
    struct.pack_into("<QQQ", raw, CP * BLOCK, 23, main * 500, valid)
    struct.pack_into("<QQQ", raw, (CP + 512) * BLOCK, 22, main * 500, valid - 1)
    return raw


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.node = self.base / "userdata"
        self.mountinfo = self.base / "mountinfo"
        self.mountinfo.touch()


class F2fsTests(TemporaryCase):
    def probe(self, **kwargs):
        return fs.probe_f2fs_volume(self.node, mountinfo_path=self.mountinfo, **kwargs)

    def shrink(self, runner, size=96 * GIB):
        return fs.shrink_f2fs_volume(self.node, size, runner=runner, mountinfo_path=self.mountinfo)

    def test_online_section_rounding_and_minimum(self):
        target = 64 * GIB
        for old in (120017167, 120017167 // 512 * 512 + 15, 120000000):
            for segments in (1, 4):
                sb = dict(block_count=old, log_blocks_per_seg=9, segs_per_sec=segments)
                section = 512 * segments
                blocks = fs.compute_online_resize_blocks(sb, target)
                self.assertEqual(blocks % section, 0)
                expected = blocks + old % section
                self.assertLessEqual(expected, target // BLOCK)
                self.assertGreater(expected + section, target // BLOCK)
                self.assertIsNone(fs.compute_online_resize_blocks(sb, old * BLOCK))
        for bad in (23 * GIB, target + 1):
            with self.assertRaises(fs.F2fsShrinkError):
                fs.compute_online_resize_blocks(sb, bad)
        with self.assertRaises(fs.F2fsShrinkError):
            fs.compute_online_resize_blocks(dict(sb, segs_per_sec=0), target)
        minimum = fs.compute_online_min_android_bytes(
            sb, 48 * GIB, user_block_count=old - 2 * GIB // BLOCK, reserved_blocks=32769)
        self.assertEqual(minimum, 54 * GIB + 17 * fs.ALIGN_8M)
        with self.assertRaises(fs.F2fsShrinkError):
            fs.compute_online_min_android_bytes(sb, 40 * GIB, user_block_count=1)

    def test_encrypted_cmdline_wizard_and_tamper(self):
        self.node.write_bytes(b"x" * 8192 + b"tail")
        digest = hashlib.sha256(b"x" * 8192).hexdigest()
        token = fs.format_pre_shrunk_token(56 * GIB, 48 * GIB, digest.upper())
        cmdline = self.base / "cmdline"
        cmdline.write_text(f"quiet pad.f2fs_shrunk={token} debug")
        self.assertEqual(fs.parse_pre_shrunk_cmdline(cmdline.read_text()), (56 * GIB, 48 * GIB, digest))
        volume = self.probe(cmdline_path=cmdline, partition_bytes=200 * GIB)
        self.assertEqual(volume, self.probe(pre_shrunk_token=token, partition_bytes=200 * GIB))
        self.assertTrue(volume.pre_shrunk_encrypted)
        self.assertEqual(volume.valid_block_count, VALID)
        self.assertEqual(volume.raw_head_sha256, digest)
        sectors = 60_817_408
        bounds = fs.compute_safe_android_bounds(sectors, volume)
        self.assertEqual(bounds.min_android_bytes, 56 * GIB)
        ui = WizardController(io.StringIO(), probe=lambda _: volume, beat=Mock())
        ui.info = dict(total_sectors=sectors)
        ui.storage()
        self.assertTrue(ui.keep)
        self.assertFalse(ui.locked)
        self.assertEqual(ui.keep_limits, (56, min(ui.erase_limits[1], bounds.max_android_bytes // GIB)))
        for size in (56, 80, ui.keep_limits[1]):
            ui.update_storage(dict(keep_android=1, android_gib=size))
            self.assertEqual(ui.android, size)
        self.node.write_bytes(b"x" * 8191 + b"y")
        with self.assertRaisesRegex(fs.F2fsShrinkError, "指纹不匹配"):
            self.probe(cmdline_path=cmdline, partition_bytes=200 * GIB)

    def test_bad_tokens_fail_closed(self):
        self.node.write_bytes(bytes(8192))
        digest = fs.read_raw_super_head_sha256(self.node)
        arg = f"pad.f2fs_shrunk={32 * GIB}:0:{digest}"
        self.assertIsNone(fs.parse_pre_shrunk_cmdline("quiet"))
        for bad in ("pad.f2fs_shrunk", arg[:-1], arg + " " + arg, arg.replace(digest, digest.upper())):
            with self.assertRaises(fs.F2fsShrinkError):
                fs.parse_pre_shrunk_cmdline(bad)
        for size, used in ((23 * GIB, 0), (32 * GIB + BLOCK, 1), (90 * GIB, 0), (32 * GIB, 33 * GIB)):
            with self.assertRaises(fs.F2fsShrinkError):
                self.probe(pre_shrunk_token=(size, used, digest), partition_bytes=80 * GIB)
        with self.assertRaises(fs.F2fsShrinkError):
            self.probe(pre_shrunk_token=arg)
        self.node.write_bytes(bytes(8191))
        with self.assertRaises(fs.F2fsShrinkError):
            self.probe(pre_shrunk_token=arg, partition_bytes=80 * GIB)

    def test_superblocks_and_newer_checkpoint(self):
        raw = image()
        sb = fs.parse_f2fs_superblock(raw)
        self.assertEqual((sb["major_ver"], sb["minor_ver"], sb["log_sectorsize"],
                          sb["log_blocksize"], sb["cp_blkaddr"]), (1, 15, 9, 12, CP))
        self.assertEqual(sb["segment_count_main"], (BLOCKS - CP) // 512 - 1024)
        self.assertEqual(sb["block_count"], BLOCKS)
        raw[1024:1028] = bytes(4)
        self.assertEqual(fs.parse_f2fs_superblock(raw), sb)
        self.node.write_bytes(raw)
        info = self.probe()
        self.assertEqual((info.device, info.mapped_dm), (str(self.node), None))
        self.assertEqual((info.total_bytes, info.used_bytes), (512_000_000_000, 48 * GIB))
        self.assertEqual(info.user_block_count, sb["segment_count_main"] * 500)
        struct.pack_into("<Q", raw, (CP + 512) * BLOCK, 24)
        self.node.write_bytes(raw)
        self.assertEqual(self.probe().valid_block_count, VALID - 1)
        struct.pack_into("<I", raw, 5120 + 16, 13)
        with self.assertRaises(fs.F2fsShrinkError):
            fs.parse_f2fs_superblock(raw)

    def test_bounds_alignment_headroom_and_insufficient_space(self):
        self.node.write_bytes(image())
        info = self.probe()
        bounds = fs.compute_safe_android_bounds(BLOCKS, info)
        align = 8 << 20
        used = 48 * GIB
        usable = (BLOCKS - 5 - layout.START) * BLOCK
        self.assertEqual(bounds.macos_overhead_bytes, 18 * GIB + align)
        self.assertEqual(bounds.min_android_bytes, (used + used // 10 + align - 1) // align * align)
        self.assertEqual(bounds.max_android_bytes, (usable - 50 * GIB - align) // align * align)
        self.assertEqual(bounds.default_android_bytes, 128 * GIB)
        for used, minimum in ((1, 24), (28, 32)):
            bounds = fs.compute_safe_android_bounds(60_817_408, replace(info, used_bytes=used * GIB))
            self.assertEqual((bounds.min_android_bytes, bounds.default_android_bytes),
                             (minimum * GIB, 64 * GIB))
        with self.assertRaises(fs.F2fsShrinkError):
            fs.compute_safe_android_bounds(BLOCKS, replace(info, used_bytes=450 * GIB))

    def test_locked_volume_untouched_and_mapped_plaintext(self):
        encrypted = os.urandom(64 << 10)
        self.node.write_bytes(encrypted)
        runner = Mock()
        with self.assertRaisesRegex(fs.F2fsMetadataLockedError, "当前未解锁"):
            self.shrink(runner)
        runner.assert_not_called()
        self.assertEqual(self.node.read_bytes(), encrypted)
        dm = self.base / "dm-1"
        dm.write_bytes(image())
        self.assertEqual(self.probe(dm_candidates=[dm]).mapped_dm, str(dm))
        self.mountinfo.write_text(f"23 0 252:1 / /data rw - f2fs {dm} rw\n")
        with self.assertRaisesRegex(fs.F2fsShrinkError, "已挂载"):
            self.probe(dm_candidates=[dm])

    def test_unreadable_checkpoint_dump_or_fail_closed(self):
        self.node.write_bytes(image()[:65536])
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "valid_block_count = 0x1000\n", ""))
        with patch.object(fs.shutil, "which", return_value="dump.f2fs"):
            self.assertEqual(self.probe(runner=runner).used_bytes, 0x1000 * BLOCK)
            runner.return_value.stdout = "valid_block_count    \t[0x    1abc : 6844]\n"
            self.assertEqual(self.probe(runner=runner).valid_block_count, 6844)
        with patch.object(fs.shutil, "which", return_value=None):
            self.assertEqual(self.probe().used_bytes, BLOCKS * BLOCK)
            with self.assertRaises(fs.F2fsShrinkError):
                self.shrink(runner)
        self.assertEqual(runner.call_count, 2)

    def test_mounted_unsafe_targets_and_missing_tools(self):
        self.node.write_bytes(image())
        runner = Mock()
        self.mountinfo.write_text(f"24 0 8:14 / /data ro - f2fs {self.node} ro\n")
        with self.assertRaisesRegex(fs.F2fsShrinkError, "已挂载"):
            self.shrink(runner)
        self.mountinfo.write_text("")
        with patch.object(fs.shutil, "which", side_effect=lambda tool: tool):
            for target in (24 * GIB - BLOCK, 96 * GIB + 1, 52 * GIB, BLOCKS * BLOCK + BLOCK):
                with self.subTest(target=target), self.assertRaises(fs.F2fsShrinkError):
                    self.shrink(runner, target)
        with patch.object(fs.shutil, "which", return_value=None), self.assertRaisesRegex(
                fs.F2fsShrinkError, "fsck.f2fs"):
            self.shrink(runner)
        runner.assert_not_called()

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_sector_units_and_legacy_retry(self):
        target = 96 * GIB
        for shift, fallback in ((9, False), (12, True)):
            self.node.write_bytes(image(shift))
            commands = []

            def run(argv, **kwargs):
                commands.append(argv)
                if argv[0] == "resize.f2fs":
                    if fallback and "-s" in argv:
                        return subprocess.CompletedProcess(argv, 1, "", "invalid option -- 's'")
                    self.node.write_bytes(image(shift, target // BLOCK))
                return subprocess.CompletedProcess(argv, 0, "", "")

            result = self.shrink(run, target)
            path = str(self.node)
            resize = ["resize.f2fs", "-s", "-t", str(target >> shift), path]
            expected = [["fsck.f2fs", "-a", path], resize]
            if fallback:
                expected.append([resize[0], *resize[2:]])
            self.assertEqual(commands, [*expected, ["fsck.f2fs", "-f", path]])
            self.assertEqual(result.block_count * BLOCK, target)

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_fsck_changes_headroom(self):
        self.node.write_bytes(image())

        def repair(argv, **kwargs):
            self.node.write_bytes(image(valid=92 * GIB // BLOCK))
            return subprocess.CompletedProcess(argv, 0, "", "")

        runner = Mock(side_effect=repair)
        with self.assertRaisesRegex(fs.F2fsShrinkError, "可用空间"):
            self.shrink(runner)
        runner.assert_called_once()

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_device_sector_size_mismatch_stops_resize(self):
        self.node.write_bytes(image(shift=9))
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        ioctl = Mock(return_value=struct.pack("=I", 4096))
        with (patch.object(fs, "_dm_devices", return_value=[]),
              patch.object(fs, "_require_unmounted"),
              patch.object(Path, "is_block_device", return_value=True),
              patch.dict(sys.modules, {"fcntl": Mock(ioctl=ioctl)}),
              self.assertRaisesRegex(fs.F2fsShrinkError, "逻辑扇区大小不一致")):
            self.shrink(runner)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0][:2], ["fsck.f2fs", "-a"])

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_shrink_only_uses_plaintext_mapping(self):
        encrypted = os.urandom(65536)
        self.node.write_bytes(encrypted)
        dm = self.base / "dm-1"
        dm.write_bytes(image())

        def run(argv, **kwargs):
            self.assertEqual(argv[-1], str(dm))
            if argv[0] == "resize.f2fs":
                dm.write_bytes(image(blocks=96 * GIB // BLOCK))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(fs, "_dm_devices", return_value=[dm]):
            self.assertEqual(self.shrink(run).mapped_dm, str(dm))
        self.assertEqual(self.node.read_bytes(), encrypted)

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_failed_resize_and_unchanged_superblock(self):
        self.node.write_bytes(image())
        ok = subprocess.CompletedProcess([], 0, "", "")
        runner = Mock(side_effect=[ok, subprocess.CompletedProcess([], 1, "", "I/O error")])
        with self.assertRaisesRegex(fs.F2fsShrinkError, "I/O error"):
            self.shrink(runner)
        self.assertEqual(runner.call_count, 2)
        with self.assertRaisesRegex(fs.F2fsShrinkError, "仍超过"):
            self.shrink(Mock(return_value=ok))


class BootstrapTests(TemporaryCase):
    def test_flags_and_handoff(self):
        parser = cli.parser()
        info = dict(model="OPD2404", serial="synthetic", current_slot="a", mode="fastboot",
                    unlocked=True, battery_percent=90)
        for flags, erase in (([], False), (["--keep-android-data"], False), (["--erase-userdata"], True)):
            args = parser.parse_args(["bootstrap", "--yes", "--android-gib", "88", *flags])
            plan = cli.plan_bootstrap(args, info)
            factory = MagicMock()
            channel = factory.return_value.__enter__.return_value
            channel.command.side_effect = lambda cmd: {"ping": "pong", "info": json.dumps(info)}.get(cmd)
            with (patch.object(cli, "_cache_inputs", return_value=("digest", [])),
                  patch.object(cli, "_boot"), patch.object(cli, "_export_recovery"),
                  redirect_stdout(io.StringIO())):
                cli.execute_bootstrap(args, plan, transport_factory=factory)
            params = json.loads(channel.command.call_args_list[2].args[0].split(" ", 1)[1])
            self.assertEqual((params["keep_android_data"], params["erase_userdata"],
                              params["android_gib"], params["data_gib"]), (not erase, erase, 88, None))
        for flags in (["--keep-android-data", "--erase-userdata"], ["--android-gib", "64", "--data-gib", "32"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(["bootstrap", *flags])
        with self.assertRaises(ValueError):
            cli.plan_bootstrap(parser.parse_args(["bootstrap", "--action", "restore", "--keep-android-data"]), info)

    def test_extra_bin_cli_permissions_and_private_exclusion(self):
        kernel, output = self.base / "Image", self.base / "installer.img"
        kernel.write_bytes(b"kernel")
        argv = ["builder", "--kernel", str(kernel), "-o", str(output)]
        names = ["fsck.f2fs", "resize.f2fs", "pad-installer-ui"]
        for name in names:
            source = self.base / name
            source.write_bytes(b" ".join(builder.UI_CAPABILITIES) if name == "pad-installer-ui" else name.encode())
            argv.extend(["--extra-bin", str(source) + (":/bin/" + name if name == names[-1] else "")])
        private = self.base / "device.local.json"
        private.write_bytes(b"PRIVATE_MARKER")
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            builder.main()
        raw = output.read_bytes()
        members = dict(builder._members(raw[2 * builder.PAGE:]))
        for name in names:
            mode, length = members["bin/" + name]
            self.assertEqual((stat.S_IMODE(mode), length), (0o755, (self.base / name).stat().st_size))
        self.assertIn("opt/caihong/installer/f2fs_shrink.py", members)
        self.assertNotIn(str(self.base).encode(), raw)
        self.assertNotIn(b"PRIVATE_MARKER", raw)
        for spec in (f"{private}:bin/program", f"{kernel}:../file", f"{kernel}:init",
                     f"{kernel}:private/secret"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                builder.build_overlay(extra_bin=[spec])


class OnlineBootstrapTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.info = dict(serial="mock-pad", mode="device", model="OPD2404", project_id="23926", unlocked=True,
                         ram_gib=16, current_slot="b", battery_percent=88)
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.kernel = self.base / "kernel"
        self.kernel.write_bytes(b"kernel")
        self.tool = self.base / "pad-f2fs-online-shrink"
        self.tool.write_bytes(b"synthetic-helper")
        self.img = self.base / "installer.img"
        builder.build_installer_img(self.kernel, self.img, extra_bin=[self.tool, *installer_tools(self.base, omit={"bin/pad-f2fs-online-shrink"})], cmdline="quiet")
        self.total = 123_786_240
        self.primary, self.backup = layout.build_synthetic_gpt(self.total)
        self.table = layout.parse_gpt(self.primary, self.backup, self.total)
        self.size = self.table.partitions[14].size_bytes
        self.dm = image(blocks=120017167)
        self.raw = b"x" * 8192
        self.events = []
        self.fail = False
        self.su = "/debug_ramdisk/su"
        self.ota = "merge_state:absent\nstate:absent\nprobe_done:1"
        self.live_props = "[ro.product.model]: [OPD2404]\n[ro.build.version.sdk]: [35]\n[ro.boot.flash.locked]: [0]\n[ro.boot.slot_suffix]: [_b]\n[ro.boot.prjname]: [23926]"
        self.live_battery = "level: 88\nstatus: 3"
        self.remote_files = {
            "/sys/firmware/fdt": _make_fdt([*zap_nodes(), ("memory@80000000", {
                "device_type": b"memory\0", "reg": struct.pack(">QQ", 2 * GIB, 12 * GIB)})]),
            "/vendor/firmware/gmu_gen70900.bin": make_valid_gmu_fw(),
            "/vendor/firmware/gen70900_sqe.fw": make_valid_sqe_fw(),
            "/vendor/firmware/qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn": make_valid_zap_fw(),
            "/odm/firmware/tp/23926/FW_NT36532_HUAXING.img": make_valid_nt36532_fw(seed=7),
        }
        for name in ("amss.bin", "phy_ucode.elf", "regdb.bin", "bdwlan.elf"):
            self.remote_files["/vendor/firmware_mnt/image/kiwi/" + name] = name.encode() + bytes(range(256))
        self.part_check_out = "OK"
        self.args = cli.parser().parse_args(["bootstrap", "--serial", "mock-pad", "--mode", "tablet-wizard",
                                             "--yes", "--ipsw", "not-local.ipsw", "--installer-img", str(self.img)])
        self.plan = cli.plan_bootstrap(self.args, self.info)
        self.enterContext(patch.object(cli.prebuilt, "download_release"))
        self.enterContext(patch.object(cli.prebuilt, "verify_release_dir", return_value={"version": self.plan["version"]}))
        self.enterContext(patch.object(tablet, "unpack_install_assets"))
        self.enterContext(patch.object(tablet, "_policies"))
        arm64_kern = bytearray(128)
        struct.pack_into("<IQQQ", arm64_kern, 4, (0b000101 << 26) | 15, 0, len(arm64_kern), 0)
        arm64_kern[56:60] = b"ARMd"
        stock_v4 = bytearray(2 * BLOCK)
        stock_v4[:8] = b"ANDROID!"
        struct.pack_into("<4I", stock_v4, 8, len(arm64_kern), 0, 0, 1584)
        struct.pack_into("<I", stock_v4, 40, 4)
        stock_v4[BLOCK:BLOCK + len(arm64_kern)] = arm64_kern
        self.boot_triplet = {
            "boot_b": bytes(stock_v4),
            "init_boot_b": b"INITBOOT" + bytes(BLOCK - 8),
            "vendor_boot_b": b"VENDRBT!" + bytes(BLOCK - 8),
        }
        for name, blob in self.boot_triplet.items():
            (self.base / (name + ".img")).write_bytes(blob)
        self.enterContext(patch.object(cli, "_backup_online", return_value=(Mock(), self.base)))
        self.enterContext(patch.object(cli, "_preflight_online_boot"))
        self.enterContext(patch.object(cli, "_online_boot_snapshot", return_value=("boot-snap",)))
        self.enterContext(patch.object(cli, "_fetch_upstream_wcn7850", return_value={}))
        self.start_512 = self.table.userdata.first_lba * BLOCK // 512

    def adb(self, argv, **kwargs):
        self.assertEqual(argv[:3], ["adb", "-s", "mock-pad"])
        tail = argv[3:]
        if tail[0] == "push":
            self.assertEqual(Path(tail[1]).read_bytes(), self.tool.read_bytes())
            self.remote = tail[2]
            self.assertRegex(self.remote, r"^/data/local/tmp/pad-f2fs-online-shrink-[a-f0-9]{32}$")
            cmd, out = "push", ""
        elif tail == ["reboot", "bootloader"]:
            cmd, out = "reboot", ""
        else:
            self.assertIn(tail[0], ("shell", "exec-out"))
            is_exec_out = tail[0] == "exec-out"
            cmd = tail[-1]
            if is_exec_out and cmd.startswith("(") and cmd.endswith(") 2>/dev/null"):
                cmd = cmd[1:-len(") 2>/dev/null")]
            if cmd == "id -u":
                out = "2000"
            elif cmd == "getprop":
                out = self.live_props
            elif cmd == "dumpsys battery":
                out = self.live_battery
            elif cmd == "cat /sys/class/power_supply/battery/capacity":
                out = ""
            else:
                su, flag, cmd = shlex.split(cmd)
                if su != self.su:
                    self.assertEqual(cmd, "id -u")
                    raise subprocess.CalledProcessError(1, argv)
                self.assertEqual(flag, "-c")
                marker_suffix = b""
                if is_exec_out:
                    if cmd.endswith(" && printf '\\n__PAD_BIN_OK__'"):
                        cmd = cmd[:-len(" && printf '\\n__PAD_BIN_OK__'")]
                        marker_suffix = b"\n__PAD_BIN_OK__"
                    elif cmd.endswith(" && printf '__PAD_BIN_OK__'"):
                        cmd = cmd[:-len(" && printf '__PAD_BIN_OK__'")]
                        marker_suffix = b"__PAD_BIN_OK__"
                try:
                    out = self.root(cmd)
                    if is_exec_out and isinstance(out, (bytes, bytearray)):
                        out = bytes(out) + marker_suffix
                except subprocess.CalledProcessError as exc:
                    if kwargs.get("check", True) is False:
                        # exec-out 在真实 Android adbd 上退出码恒为 0，靠无成功尾标区分失败
                        return subprocess.CompletedProcess(argv, 0 if is_exec_out else exc.returncode, b"", b"")
                    raise
        self.events.append(cmd)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def root(self, cmd):
        if cmd.startswith("test -r ") and " && dd if=" in cmd:
            target_part = cmd.split(" && dd if=", 1)[1].split(" bs=", 1)[0]
            target_path = shlex.split(target_part)[0]
            if target_path in self.remote_files:
                blob = self.remote_files[target_path]
                return blob + f"\nSIZE={len(blob)}\n".encode() if "stat -Lc" in cmd else blob
            raise subprocess.CalledProcessError(1, cmd)
        if cmd.startswith("dd "):
            fields = dict(v.split("=", 1) for v in cmd.split()[1:5])
            start = int(fields["skip"]) * BLOCK
            size = int(fields["count"]) * BLOCK
            if fields["if"] == "/dev/block/sda":
                if start + size == self.total * BLOCK:
                    return self.backup
                return self.primary[start:start + size]
            if fields["if"].startswith("/dev/block/by-name/"):
                part = fields["if"].removeprefix("/dev/block/by-name/")
                return bytes(self.boot_triplet[part][start:start + size])
            data = {"/dev/block/dm-8": self.dm, "/dev/block/sda14": self.raw}[fields["if"]]
            return bytes(data[start:start + size])
        if "/metadata/ota/state" in cmd:
            return self.ota
        if "/proc/mounts" in cmd:
            return "/dev/block/dm-8"
        if cmd.startswith("sha256sum "):
            return hashlib.sha256(self.tool.read_bytes()).hexdigest() + "  " + self.remote
        if cmd.startswith("/data/local/tmp/"):
            program, anchor, count, node = cmd.split()
            self.assertEqual(node, "/dev/block/dm-8")
            self.assertEqual((program, anchor), (self.remote, "/data"))
            if self.fail:
                raise subprocess.CalledProcessError(1, cmd)
            blocks = int(count)
            self.dm = image(blocks=blocks + 120017167 % 512)
            self.raw = b"y" * 8192
            return json.dumps(dict(ok=True, requested_blocks=blocks))
        if cmd.startswith(("chmod ", "rm ")):
            self.assertEqual(cmd.split()[-1], self.remote)
            return ""
        if cmd.startswith("test -e /dev/block/by-name/modem_"):
            return "OK"
        if cmd.startswith("test -e /dev/block/by-name/super"):
            return self.part_check_out
        if cmd.startswith("test -f ") and cmd.endswith(" && echo OK || true"):
            target_path = cmd.removeprefix("test -f ").removesuffix(" && echo OK || true").strip()
            return "OK" if target_path in self.remote_files else ""
        if cmd.startswith("find /odm/firmware/tp"):
            return "\n".join(p for p in self.remote_files if "/tp/" in p)
        return {"id -u": "0", "readlink -f /dev/block/by-name/userdata": "/dev/block/sda14",
                "cat /sys/class/block/sda14/start": str(self.start_512),
                "cat /sys/class/block/sda14/size": str(self.size // 512),
                "cat /sys/class/block/sda14/uevent || true": "MAJOR=8\nMINOR=14\nPARTNAME=userdata",
                "ls -1 /sys/class/block/sda14/holders": "dm-8", "ls -1 /sys/class/block/dm-8/slaves": "sda14",
                "blockdev --getsize64 /dev/block/sda": str(self.total * BLOCK),
                "blockdev --getss /dev/block/sda": "4096", "blockdev --getsize64 /dev/block/sda14": str(self.size),
                "blockdev --getsize64 /dev/block/dm-8": str(self.size),
                "cat /sys/fs/f2fs/dm-8/current_reserved_blocks 2>/dev/null || true": "2048",
                "sync": "", "blockdev --flushbufs /dev/block/sda14": ""}[cmd]

    def prepare(self):
        return cli.prepare_encrypted_userdata_online(self.info, self.args, self.plan, adb=self.adb)

    def test_bad_wifi_or_shifted_mapping_blocks_even_the_first_push(self):
        name = "/vendor/firmware_mnt/image/kiwi/regdb.bin"
        saved = self.remote_files.pop(name)
        with self.assertRaisesRegex(ValueError, "regdb.bin"):
            self.prepare()
        self.remote_files[name] = b"x"
        with self.assertRaisesRegex(ValueError, "regdb.bin"):
            self.prepare()
        self.remote_files[name] = saved
        self.start_512 += 8
        with self.assertRaisesRegex(ValueError, "映射"):
            self.prepare()
        self.assertNotIn("push", self.events)

    def test_short_radio_read_or_changed_source_never_reaches_helper(self):
        orig = self.root
        for mode in ("short", "changed"):
            reads = []

            def read(cmd):
                blob = orig(cmd)
                if "regdb.bin" in cmd:
                    reads.append(cmd)
                    if mode == "short":
                        return blob[1:]
                    if len(reads) > 1:
                        return b"!" + blob[1:]
                return blob

            with patch.object(self, "root", read), self.assertRaisesRegex(ValueError, r"WCN7850|固件选择或设备项目号已变化"):
                self.prepare()
            self.assertNotIn("push", self.events)

    def test_standalone_plain_f2fs_exports_stock_before_handoff(self):
        self.raw = self.dm
        with patch.object(cli, "_backup_online") as export:
            self.assertIsNone(self.prepare())
            export.assert_called_once()
            self.assertIsNone(export.call_args.args[-1])
        self.assertNotIn("push", self.events)

    def test_unknown_live_inputs_block_online_resize(self):
        props = self.live_props
        for invalid in ("", props.replace("[35]", "[34]"), props + "\n[ro.build.version.release]: [16]",
                        props + "\n[ro.boot.slot]: [a]", "[ro.boot.slot]: [b]"):
            self.live_props = invalid
            with self.subTest(props=invalid), self.assertRaises(ValueError):
                self.prepare()
        self.live_props = props
        self.live_battery = ""
        with self.assertRaisesRegex(ValueError, "实时电量"):
            self.prepare()
        self.remote_files.pop("/sys/firmware/fdt")
        with self.assertRaisesRegex(ValueError, "设备树"):
            self.prepare()
        self.assertNotIn("push", self.events)

    def test_fdt_project_id_fallback_when_getprop_omits_prjname(self):
        # 模拟第三方魔改 ColorOS 15 ROM 上 getprop 缺失 ro.boot.prjname，但 /sys/firmware/fdt 根节点携带 oplus,project-id
        self.info["project_id"] = None
        self.live_props = "[ro.product.model]: [OPD2404]\n[ro.build.version.sdk]: [35]\n[ro.boot.flash.locked]: [0]\n[ro.boot.slot_suffix]: [_b]"
        self.remote_files["/sys/firmware/fdt"] = _make_fdt(
            [*zap_nodes(), ("memory@80000000", {
                "device_type": b"memory\0", "reg": struct.pack(">QQ", 2 * GIB, 12 * GIB)})],
            root_props={"oplus,project-id": b"23926\0"},
        )
        handoff = self.prepare()
        self.assertIn("pad.project_id=23926", handoff)

    def test_wizard_boot_and_cleanup(self):
        original = self.img.read_bytes()
        sb = fs.parse_f2fs_superblock(self.dm)
        minimum = fs.compute_online_min_android_bytes(sb, 48 * GIB, user_block_count=sb["segment_count_main"] * 500,
                                                      reserved_blocks=32768 + 2048)

        def fastboot(argv, **kwargs):
            self.assertEqual(argv[:3], ["fastboot", "-s", "mock-pad"])
            if argv[3] == "boot":
                self.boot = Path(argv[4])
                self.assertNotEqual(self.boot, self.img)
                text = self.boot.read_bytes()[44:1580].split(b"\0", 1)[0].decode()
                self.assertTrue(text.startswith("quiet pad.f2fs_shrunk="))
                self.assertEqual(fs.parse_pre_shrunk_cmdline(text),
                                 (minimum, 48 * GIB, fs.digest_raw_super_head(b"y" * 8192)))
                return subprocess.CompletedProcess(argv, 0, "", "")
            reply = {"current-slot": "b", "unlocked": "yes", "product": "OPD2404"}[argv[-1]]
            return subprocess.CompletedProcess(argv, 0, "", f"{argv[-1]}: {reply}")

        factory = Mock(side_effect=AssertionError)
        with patch.object(cli.prebuilt, "download_release") as download, patch.object(tablet, "fetch_apple") as apple:
            self.assertIs(cli.execute_bootstrap(self.args, self.plan, adb=self.adb, fastboot=fastboot,
                                                transport_factory=factory), self.plan)
            download.assert_called_once()
            apple.assert_not_called()
        factory.assert_not_called()
        self.assertIn("平板触控安装向导已启动", self.output.getvalue())
        self.assertFalse(self.boot.exists())
        self.assertEqual(self.img.read_bytes(), original)
        self.assertIn("rm -f " + self.remote, self.events)
        self.assertLess(self.events.index("sync"), self.events.index("blockdev --flushbufs /dev/block/sda14"))
        self.assertEqual(self.events[-1], "reboot")

    def test_fallback_explicit_size_and_no_resize(self):
        self.su = "su"
        self.args.android_gib = 80
        self.assertEqual(fs.parse_pre_shrunk_cmdline(self.prepare())[0], 80 * GIB)
        self.events.clear()
        self.args.android_gib = 96
        self.assertEqual(fs.parse_pre_shrunk_cmdline(self.prepare())[0], 80 * GIB)
        self.assertNotIn("push", self.events)
        self.args.android_gib, self.args.data_gib = None, 64
        target = cli._online_target_bytes(self.table, self.args, 56 * GIB)
        limit = tablet.plan_install_layout(self.table, data_gib=64).partitions[14].size_bytes
        self.assertLessEqual(target, limit)
        self.assertLess(limit - target, fs.ALIGN_8M)

    def test_ota_and_resize_failure(self):
        # 二次审查 P0-2：缺失或短假固件以及未知 RAM 均必须在在线缩容前拦截，保持零 push 零缩容
        with self.assertRaisesRegex(ValueError, "内存"):
            cli.prepare_encrypted_userdata_online(dict(self.info, ram_gib=None), self.args, self.plan, adb=self.adb)
        saved_gmu = self.remote_files["/vendor/firmware/gmu_gen70900.bin"]
        self.remote_files["/vendor/firmware/gmu_gen70900.bin"] = b"GMU"
        with self.assertRaisesRegex(ValueError, "固件预检未通过"):
            self.prepare()
        self.assertNotIn("push", self.events)
        self.remote_files["/vendor/firmware/gmu_gen70900.bin"] = saved_gmu
        self.ota = "file:vendor_b\nmerge_state:absent\nstate:absent\nprobe_done:1"
        with self.assertRaisesRegex(ValueError, "OTA"):
            self.prepare()
        self.assertNotIn("push", self.events)
        self.ota = "merge_state:absent\nstate:ok:2:0803\nprobe_done:1"
        with self.assertRaisesRegex(ValueError, "OTA"):
            self.prepare()
        self.assertNotIn("push", self.events)
        self.ota = "merge_state:absent\nstate:absent\nprobe_done:1"
        self.fail = True
        with self.assertRaisesRegex(ValueError, "内核在线缩容失败"):
            self.prepare()
        self.assertEqual(self.events[-1], "rm -f " + self.remote)
        self.assertNotIn("reboot", self.events)

    def test_dynamic_userdata_indices_12_to_16_plan_and_online_target(self):
        # 二次审查第 5 节反例：遍历 userdata 编号 12..16，验证 plan_layout 保护区校验与 _online_target_bytes 目标计算
        sectors_256g = 60_817_408
        args_auto = cli.parser().parse_args(["bootstrap", "--serial", "mock-pad", "--mode", "host-usb"])
        for u_idx in (12, 13, 14, 15, 16):
            with self.subTest(userdata_index=u_idx):
                raw_p, raw_b = layout.build_synthetic_gpt(sectors_256g, userdata_index=u_idx)
                tbl = layout.parse_gpt(raw_p, raw_b, sectors_256g)
                planned = layout.plan_layout(tbl, android_gib=64).gpt
                self.assertEqual(planned.userdata_index, u_idx)
                for p_i in range(1, u_idx):
                    self.assertEqual(planned.partitions[p_i].raw, tbl.partitions[p_i].raw)
                online_target = cli._online_target_bytes(tbl, args_auto, 24 * GIB)
                self.assertGreaterEqual(online_target, 64 * GIB)
                self.assertLessEqual(online_target, planned.userdata.size_bytes)

    def test_corrupt_backup_and_insufficient_space(self):
        self.args.android_gib = 32
        with self.assertRaisesRegex(ValueError, "目标分区不足"):
            self.prepare()
        self.dm[5120 + 36] ^= 1
        with self.assertRaisesRegex(ValueError, "主备超级块"):
            self.prepare()
        self.assertNotIn("push", self.events)

    def test_unchanged_online_superblocks_refuse_boot(self):
        with patch.object(cli, "_run_online_resize"), self.assertRaisesRegex(ValueError, "容量与目标不符"):
            self.prepare()
        self.assertNotIn("reboot", self.events)

    def test_no_root_and_skip_modes(self):
        self.su = None
        self.assertIsNone(self.prepare())
        self.assertIn("清空模式", self.output.getvalue())
        self.args.mode = "host-usb"
        with self.assertRaisesRegex(ValueError, "--erase-userdata"):
            self.prepare()
        self.events.clear()
        self.plan["keep_android_data"] = False
        self.assertIsNone(self.prepare())
        self.plan["keep_android_data"] = True
        for action in ("upgrade", "restore"):
            self.args.action = action
            self.assertIsNone(self.prepare())
        self.assertFalse(self.events)

    def test_download_image_only(self):
        self.args.installer_img = None
        self.args.cache_dir = self.base / "cache"
        for action in tablet.ACTIONS:
            self.args.action = action
            plan = cli.plan_bootstrap(self.args, self.info)
            plan["image"].parent.mkdir(parents=True, exist_ok=True)
            plan["image"].write_bytes(self.img.read_bytes())
            with patch.object(cli.prebuilt, "download_release") as download, patch.object(tablet, "fetch_apple") as apple:
                self.assertEqual(cli._cache_inputs(self.args, plan)[1], [])
                self.assertEqual(download.call_args.kwargs["assets"], ["installer.img"])
                apple.assert_not_called()


class RuntimeTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.enterContext(redirect_stdout(io.StringIO()))
        self.runtime = tablet.TabletRuntime()
        self.runtime.disk = self.disk = MemoryDevice()
        self.disk.node = Mock(return_value=self.node)
        self.params = dict(action="install", confirmed=True, serial=self.disk.info["serial"],
                           version="0.4.0", android_gib=80)
        self.events = self.disk.events
        self.enterContext(patch.object(tablet, "ROOT", self.base))
        self.enterContext(patch.object(tablet, "RUN", self.base / "run"))
        self.enterContext(patch.object(tablet, "INPUT", self.base / "input"))
        self.enterContext(patch.object(tablet, "LABELS", self.base / "labels"))
        self.enterContext(patch.object(tablet.os, "sync", create=True))
        self.sizes = {}
        self.enterContext(patch.object(tablet, "_run", self.command))
        self.addCleanup(self.runtime.close)

    def command(self, *args):
        self.events.append(args)
        # 模拟挂载和卸载时的目录切换，真实执行 Data 模板复制和账户初始化。
        if args[:3] == ("mount", "-t", "apfs") and "ro,cknodes" in args:
            (args[-1] / tablet.macos_seed.TEMPLATE).mkdir(parents=True)
        if args[0] == "umount" and args[1] != tablet.INPUT:
            point = args[1]
            point.rename(self.base / ("apfs-" + point.name))
            point.mkdir()
        if args[:2] == ("blockdev", "--getro"):
            return "1"
        if args[0] == "losetup" and "--find" in args:
            device = self.base / f"loop{len(self.sizes)}"
            self.sizes[device] = args[args.index("--sizelimit") + 1]
            return str(device)
        if args[:2] == ("blockdev", "--getsize64"):
            return self.sizes[Path(args[-1])]

    def test_locked_stays_read_only(self):
        encrypted = os.urandom(65536)
        self.node.write_bytes(encrypted)
        before = self.disk.raw
        with self.assertRaises(fs.F2fsMetadataLockedError):
            self.runtime.execute("unlock-disk", self.params)
        self.assertEqual(self.events, [("blockdev", "--getro", tablet.DISK)])
        self.assertFalse(self.runtime.writable)
        self.assertEqual(self.disk.raw, before)
        self.assertEqual(self.node.read_bytes(), encrypted)

    def test_conflicting_or_implicit_wipe_refused(self):
        for params in (dict(keep_android_data=False), dict(erase_userdata=True, keep_android_data=True),
                       dict(erase_userdata=1), dict(action="restore")):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.runtime.execute("unlock-disk", self.params | params)
        self.assertEqual(self.events, [])

    def test_default_size_grows_to_preserve_headroom(self):
        self.node.write_bytes(image(blocks=200 * GIB // BLOCK, valid=100 * GIB // BLOCK))
        del self.params["android_gib"]
        self.params["keep_android_data"] = True
        self.runtime.execute("unlock-disk", self.params)
        self.assertGreaterEqual(self.runtime.after.partitions[14].size_bytes, 110 * GIB)
        self.assertFalse(self.runtime.writable)

    def test_recovery_only_accepts_full_encrypted_mapping(self):
        tablet.RUN.mkdir()
        (tablet.RUN / "abl-cmdline").touch()
        entry = self.base / "sda14"
        dm = entry / "holders/dm-2"
        (dm / "holders").mkdir(parents=True)
        disk = tablet.LocalDisk()
        with (patch.object(tablet, "DISK", Mock()), patch.object(Path, "glob", return_value=[entry]),
              patch.object(tablet, "_read", return_value="2048"),
              patch.object(Path, "read_text", return_value=""), patch.object(tablet, "_run") as run):
            for kind in ("crypt", "default-key"):
                run.return_value = "0 2048 " + kind
                disk.require_recovery(mapped_dm=str(dm))
            for status in ("0 2048 linear", "0 1024 crypt", "0 1024 crypt\n1024 1024 crypt"):
                run.return_value = status
                with self.assertRaisesRegex(RuntimeError, "单一加密映射"):
                    disk.require_recovery(mapped_dm=str(dm))

        # 模拟存在 /dev/disk/by-partlabel 的真实 Linux 宿主机（如 GitHub Actions runner），
        # 通过 uevent 中的 PARTNAME=userdata 识别目标分区且绝不受宿主机磁盘布局影响。
        tablet.LABELS.mkdir(exist_ok=True)
        def _fake_read(path):
            if path.name == "uevent":
                return "MAJOR=8\nMINOR=14\nDEVNAME=sda14\nPARTNAME=userdata\n"
            return "2048"
        with (patch.object(tablet, "DISK", Mock()), patch.object(Path, "glob", return_value=[entry]),
              patch.object(tablet, "_read", side_effect=_fake_read),
              patch.object(Path, "read_text", return_value=""), patch.object(tablet, "_run") as run):
            run.return_value = "0 2048 crypt"
            disk.require_recovery(mapped_dm=str(dm))

    def prepare(self, erase=False, fail=False, encrypted=False, tamper=False):
        if erase:
            self.params["erase_userdata"] = True
        if encrypted:
            self.node.write_bytes(b"e" * 8192)
            token = (56 * GIB, 48 * GIB, fs.read_raw_super_head_sha256(self.node))
            info = fs.probe_f2fs_volume(self.node, mountinfo_path=self.mountinfo,
                                        pre_shrunk_token=token, partition_bytes=200 * GIB)
        else:
            self.node.write_bytes(image(blocks=200 * GIB // BLOCK))
            info = fs.probe_f2fs_volume(self.node, mountinfo_path=self.mountinfo)

        def shrink(device, target):
            self.assertEqual(device, self.node)
            self.assertEqual(target, self.runtime.after.partitions[14].size_bytes)
            self.events.append("shrink")
            if fail:
                raise fs.F2fsShrinkError("模拟缩容失败")
            return replace(info, total_bytes=target, block_count=target // BLOCK)

        # Prepare the signed policy against exactly the images used later in this transaction.
        hashes = {name.lower() + "_image_sha256": hashlib.sha256(name.encode().ljust(BLOCK, b"\0")).hexdigest()
                  for name in tablet.apple_inputs.ROOT_COMPONENTS}
        self.enterContext(patch.dict(layout.BOARD["root"], hashes))

        def unpack(release, manifest, stage):
            directory = stage / "boot"
            directory.mkdir()
            adt_bytes, adt_offsets = make_valid_adt_template()
            (directory / "kernel.macho.adt").write_bytes(adt_bytes)
            (directory / "root-policies.bin").write_bytes(make_root_policy())
            (directory / "identity-offsets.json").write_text(json.dumps(adt_offsets), encoding="utf-8")

        def compose(plan, stage):
            (stage / "trustcache").write_bytes(b"trust")
            (stage / "addon.bin").write_bytes(b"addon")

        def prelink(plan, stage):
            (stage / "kernel.macho").write_bytes(make_policy_anchor())

        manifest = dict(version="0.4.0", archives={"boot": {"filename": "boot"}, "kernel": {}, "userland": {}})
        self.enterContext(patch.object(tablet.prebuilt, "verify_release_dir", return_value=manifest))
        self.enterContext(patch.object(assemble, "verify_release_dir", return_value=manifest))
        self.enterContext(patch.object(tablet, "unpack_install_assets", unpack))
        self.enterContext(patch.object(assemble, "_compose", compose))
        self.enterContext(patch.object(assemble, "_prelink", prelink))
        self.enterContext(patch("tools.boot_hook.hook_boot_image", side_effect=lambda **kw: kw["android_path"].read_bytes()))
        def which(tool):
            if encrypted:
                self.assertNotIn(tool, ("fsck.f2fs", "resize.f2fs", "blkdiscard"))
            return tool

        self.enterContext(patch.object(tablet.shutil, "which", side_effect=which))
        self.enterContext(patch.object(tablet.apple_inputs, "_guard_target"))
        self.enterContext(patch.object(assemble, "_guard_target"))
        self.enterContext(patch.object(fs, "shrink_f2fs_volume", shrink))
        probe = self.enterContext(patch.object(fs, "probe_f2fs_volume", return_value=info))
        self.runtime.execute("unlock-disk", self.params)
        for name in assemble.BOOT_INPUTS:
            (self.runtime.cache / name).write_bytes(b"input")
        self.assertEqual(probe.call_count, int(not erase))
        if tamper:
            self.node.write_bytes(b"e" * 8191 + b"!")
        self.runtime.prepare_storage()
        self.runtime.prepare_storage()

    def test_preshrunk_larger_target_skips_offline_resize(self):
        self.prepare(encrypted=True)
        self.assertEqual(self.runtime.pre_shrunk_volume.total_bytes, 56 * GIB)
        self.assemble_and_apply()
        self.check_storage()
        self.assertNotIn("shrink", self.events)
        self.assertFalse(any(str(event).startswith("erase ") for event in self.events))

    def test_preshrunk_rechecked_before_write(self):
        with self.assertRaisesRegex(fs.F2fsShrinkError, "指纹不匹配"):
            self.prepare(encrypted=True, tamper=True)
        self.assertFalse(self.runtime.writable)
        self.assertFalse(self.sizes)
        self.assertNotIn("GPT", self.events)

    def test_preshrunk_refuses_smaller_partition(self):
        self.params["android_gib"] = 55
        with self.assertRaisesRegex(fs.F2fsShrinkError, "安全分配范围"):
            self.prepare(encrypted=True)
        self.assertFalse(self.runtime.writable)

    def assemble_and_apply(self, corrupt=False):
        runtime = self.runtime
        for name in tablet.apple_inputs.ROOT_COMPONENTS:
            data = name.encode().ljust(BLOCK, b"\0")
            (runtime.cache / (name + ".raw.dmg")).write_bytes(data)
        for name in assemble.BOOT_INPUTS:
            (runtime.cache / name).write_bytes(b"input")

        def stage(name, plan):
            if name == "stage_root_windows":
                assemble._stage_windows(plan, plan.root_device, runtime.cache)
                self.events.append("root")
                if corrupt:
                    with plan.root_device.open("r+b") as stream:
                        stream.seek(plan.windows[-1].offset)
                        stream.write(b"X")
            if name == "build_boot_fat":
                plan.boot_device.write_bytes(b"boot")

        seed = tablet.macos_seed
        runner = Mock(side_effect=stage, stage=self.base, outputs={})
        runner.candidate.side_effect = lambda key, path: runner.outputs.setdefault(key, path)
        with (patch.object(assemble, "_LocalRunner", return_value=runner),
              patch.object(seed, "copy_tree", wraps=seed.copy_tree) as copy_tree,
              patch.object(tablet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
              patch.object(tablet, "_stage_partition")):
            runtime.execute("run-assemble", self.params)
            runtime.execute("run-apply", self.params)
        copy_tree.assert_called_once()
        data = self.base / "apfs-data"
        self.assertTrue((data / "Users/pad/.skipbuddy").is_file())
        self.assertEqual((data / "private/etc/kcpassword").read_bytes(), seed.encode_kcpassword("oneplus"))

    def test_no_tail_writes_after_shrink_failure(self):
        with self.assertRaisesRegex(fs.F2fsShrinkError, "模拟缩容失败"):
            self.prepare(fail=True)
        self.assertEqual(self.events[-1], "shrink")
        self.assertNotIn("GPT", self.events)
        self.assertFalse(self.sizes)

    def test_root_readback_failure_prevents_apfs_and_commit(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "回读摘要错误"):
            self.assemble_and_apply(corrupt=True)
        self.assertNotIn("GPT", self.events)
        self.assertFalse(any(event[0] == "mkapfs" for event in self.events))

    def check_storage(self):
        events = self.events
        partitions = self.runtime.after.partitions
        self.assertGreaterEqual(partitions[14].size_bytes, 80 * GIB)
        loops = [e for e in events if e[0] == "losetup" and "--find" in e]
        self.assertEqual([int(e[e.index("--offset") + 1]) for e in loops],
                         [partitions[i].first_lba * BLOCK for i in (18, 17, 18)]
                         + [partitions[17].first_lba * BLOCK + tablet.MIB])
        self.assertIn("--read-only", loops[-1])
        scratch, root, data, system = self.sizes
        self.assertEqual(int(self.sizes[system]), BLOCK)
        self.assertEqual(int(self.sizes[scratch]), partitions[18].size_bytes)
        self.assertEqual([e[-1] for e in events if e[0] == "mkfs.ext4"], [scratch])
        apfs, = [e for e in events if e[0] == "mkapfs"]
        self.assertEqual(apfs[-1], data)
        mount, = [e for e in events if e[0] == "mount" and "ro,cknodes" in e]
        self.assertEqual(mount[-2], system)
        expected = [loops[0], "root", ("umount", tablet.INPUT), ("losetup", "-d", str(scratch)),
                    loops[2], apfs, mount, ("apfsck", data), "GPT", ("blockdev", "--setro", tablet.DISK)]
        # 两次打开第 18 分区的 losetup 参数相同，需要按出现顺序核对。
        self.assertEqual([event for event in events if event in expected], expected)

    def test_default_preserves_android_before_gpt(self):
        self.prepare()
        self.assemble_and_apply()
        self.check_storage()
        self.assertEqual(self.events.count("shrink"), 1)
        self.assertLess(self.events.index("shrink"), next(i for i, e in enumerate(self.events)
                                                        if e[0] == "losetup"))
        self.assertFalse(any(e[0] == "blkdiscard" or str(e).startswith("erase ") for e in self.events))

    def test_explicit_wipe_uses_same_scratch(self):
        self.prepare(erase=True)
        self.assemble_and_apply()
        self.check_storage()
        self.assertNotIn("shrink", self.events)
        self.assertEqual([ev for ev in self.events if isinstance(ev, str)][-3:],
                         ["erase userdata", "erase metadata", "boot_a"])
        self.assertEqual(self.events[-2][1], "--setro")


if __name__ == "__main__":
    unittest.main()
