# SPDX-License-Identifier: BSD-2-Clause-Patent
"""只用本机模拟数据验证 USB 协议、镜像和引导。"""

from contextlib import redirect_stdout, suppress
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

from installer import layout, prebuilt, tablet_server, tablet_setup, usb_transport
from scripts import pad_install as cli
from tests.synthetic_fixtures import installer_tools
from tests.synthetic_fixtures import make_policy_anchor, make_root_policy, wifi_kernel
from tests.synthetic_fixtures import BOOT_TOML, make_board_userland, make_valid_adt_template
from tools import build_installer_img as builder

ROOT = Path(__file__).resolve().parents[1]


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def image(self, **kwargs):
        kernel = self.base / "Image"
        kernel.write_bytes(b"kernel" * 1024)
        dtb = self.base / "board.dtb"
        dtb.write_bytes(b"\xd0\x0d\xfe\xed" + bytes(512))
        path = self.base / "installer.img"
        kwargs.setdefault("extra_bin", installer_tools(self.base))
        builder.build_installer_img(kernel, path, dtb=dtb, **kwargs)
        return path


class ProtocolTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.received = self.base / "inbox"
        self.received.mkdir()
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        self.errors = []

        def run():
            try:
                with os.fdopen(request_read, "rb") as reader, os.fdopen(response_write, "wb") as writer:
                    tablet_server.serve(reader, writer, root=self.received)
            except Exception as exc:
                self.errors.append(exc)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.channel = usb_transport.FramedTransport(os.fdopen(response_read, "rb"),
                                                     os.fdopen(request_write, "wb"))

    def tearDown(self):
        self.channel.close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.assertFalse(self.errors)

    def test_round_trip_and_denied_commands(self):
        self.assertEqual(self.channel.command("ping"), "pong")
        self.assertEqual(json.loads(self.channel.command("info"))["soc"], "SM8650")
        for verb in ("unknown", "shell id", "unlock-disk", "reboot fastboot", "run-apply {}"):
            with self.assertRaises(RuntimeError):
                self.channel.command(verb)
        with self.assertRaises(ValueError):
            self.channel.command("ping\nI9 reboot")
        self.assertEqual(self.channel.command("ping"), "pong")

    def test_atomic_upload_digest_failure_and_recovery(self):
        data = b"\0\nREADY\nEND I1 0\n\xff" * 300
        source = self.base / "input.bin"
        source.write_bytes(data)
        dest = self.received / "test file.bin"
        self.assertEqual(self.channel.send_file(source, dest.name), hashlib.sha256(data).hexdigest())
        source.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            self.channel.send_file(source, dest.name, "0" * 64)
        with self.assertRaises(RuntimeError):
            self.channel.send_file(source, "../other")
        self.assertEqual(dest.read_bytes(), data)
        self.assertEqual(list(self.received.iterdir()), [dest])
        self.assertEqual(self.channel.command("ping"), "pong")

    def test_window_chunked_and_bounds(self):
        source = self.base / "root"
        data = b"x" * (usb_transport.CHUNK + 123)
        source.write_bytes(data)
        disk = self.received / "disk"
        disk.write_bytes(b"left" + bytes(len(data)) + b"right")
        with patch.object(Path, "read_bytes", side_effect=AssertionError("禁止整文件读取")):
            self.channel.send_window(source, disk.name, 4)
        self.assertEqual(disk.read_bytes(), b"left" + data + b"right")
        for offset in (-1, 10):
            with self.assertRaises(RuntimeError):
                self.channel.send_window(source, disk.name, offset)
        self.assertEqual(self.channel.command("ping"), "pong")

    def test_refuse_wrong_sequence(self):
        pipe = usb_transport.FramedTransport(io.BytesIO(b"BEGIN I2\nEND I2 0\n"), io.BytesIO())
        with self.assertRaises(ConnectionError):
            pipe.command("ping")

    def test_windowed_flow_control_bidirectional_upload_and_download(self):
        # 端到端验证 8 KiB 微帧压缩 + 双向 CRC32 自动重传（含零填充区极速压缩、高熵随机块及主动篡改丢包注入自愈）
        req_r, req_w = os.pipe()
        resp_r, resp_w = os.pipe()
        win_inbox = self.base / "win_inbox"
        win_inbox.mkdir()
        fake_backup = self.base / "win_backup"
        fake_backup.mkdir()
        # 模拟真实 vendor_boot_b.img 特征：前段高熵压缩字节 + 中段 512 KiB 全零填充 + 尾部非对齐随机块
        big_boot = os.urandom(70 * 1024 + 19) + (b"\0" * (512 * 1024)) + os.urandom(35 * 1024 + 7)
        (fake_backup / "vendor_boot_b.img").write_bytes(big_boot)
        big_sha = hashlib.sha256(big_boot).hexdigest()

        fake_rt = MagicMock()
        fake_rt.session = True
        fake_rt.writable = False
        fake_rt.assembled = False
        fake_rt.backup = fake_backup
        fake_rt.recovery_index.return_value = {
            "files": {"vendor_boot_b.img": {"size": len(big_boot), "sha256": big_sha}}
        }
        fake_rt.upload_path.side_effect = lambda name, offset, size, digest=None: win_inbox / Path(name).name

        srv_errs = []

        def run_srv():
            try:
                if os.name == "posix":
                    try:
                        r_in = io.BufferedReader(tablet_server._TtyReader(req_r))
                        with os.fdopen(resp_w, "wb") as w_out:
                            tablet_server.serve(
                                r_in, w_out, runtime=fake_rt, flow_window=usb_transport.SERIAL_FLOW_WINDOW
                            )
                    finally:
                        with suppress(OSError):
                            os.close(req_r)
                else:
                    with os.fdopen(req_r, "rb") as r_in, os.fdopen(resp_w, "wb") as w_out:
                        tablet_server.serve(
                            r_in, w_out, runtime=fake_rt, flow_window=usb_transport.SERIAL_FLOW_WINDOW
                        )
            except Exception as exc:
                srv_errs.append(exc)

        t = threading.Thread(target=run_srv, daemon=True)
        t.start()

        # 包装客户端底层流，主动在第 3 次微帧读取和第 2 次微帧写入时注入字节翻转故障，验证 CRC32 ARQ 自动重传自愈
        raw_resp = os.fdopen(resp_r, "rb", buffering=0)
        raw_req = os.fdopen(req_w, "wb", buffering=0)

        class FaultyReader(io.RawIOBase):
            def __init__(self, inner, r_fd):
                self.inner = inner
                self.r_fd = r_fd
                self.timeout = 120.0
                self.corrupt_once = True
                self.drop_bytes_once = True

            def readable(self):
                return True

            def set_timeout(self, seconds):
                prev = self.timeout
                self.timeout = float(seconds)
                return prev

            def readinto(self, b):
                # 当切换到短超时（如 0.15s 排空或丢字节后等待）且管道暂时无数据时模拟真实串口 TimeoutError
                if self.timeout <= 3.5:
                    if os.name == "nt":
                        import ctypes
                        import msvcrt
                        h = msvcrt.get_osfhandle(self.r_fd)
                        avail = ctypes.c_ulong(0)
                        deadline = cli.time.monotonic() + min(self.timeout, 0.25)
                        while cli.time.monotonic() < deadline:
                            ctypes.windll.kernel32.PeekNamedPipe(h, None, 0, None, ctypes.byref(avail), None)
                            if avail.value > 0:
                                break
                            cli.time.sleep(0.01)
                        else:
                            ctypes.windll.kernel32.PeekNamedPipe(h, None, 0, None, ctypes.byref(avail), None)
                            if avail.value == 0:
                                raise TimeoutError("等待串口响应超时")
                    else:
                        import select
                        if not select.select([self.r_fd], [], [], min(self.timeout, 0.25))[0]:
                            raise TimeoutError("等待串口响应超时")
                n = self.inner.readinto(b)
                if n and self.corrupt_once:
                    chunk = bytes(b[:n])
                    if b"F 2 " in chunk:
                        pos = chunk.find(b"\n", chunk.find(b"F 2 "))
                        if pos >= 0 and pos + 2 < n:
                            b[pos + 1] ^= 0xFF
                            self.corrupt_once = False
                elif n and self.drop_bytes_once:
                    chunk = bytes(b[:n])
                    if b"F 4 " in chunk:
                        pos = chunk.find(b"\n", chunk.find(b"F 4 "))
                        if pos >= 0 and pos + 64 < n:
                            # 模拟 Windows usbser.sys 缓冲区溢出直接吞掉末尾 32 个字节！
                            keep = n - 32
                            self.drop_bytes_once = False
                            return keep
                return n

            def close(self):
                self.inner.close()
                super().close()

        class FaultyWriter(io.RawIOBase):
            def __init__(self, inner):
                self.inner = inner
                self.corrupt_u1 = True
                self.triggered = False

            def writable(self):
                return True

            def write(self, b):
                raw = bytearray(b)
                if self.corrupt_u1 and raw.startswith(b"U 1 "):
                    nl = raw.find(b"\n")
                    if nl >= 0 and nl + 2 < len(raw):
                        raw[nl + 1] ^= 0x55
                        self.corrupt_u1 = False
                        self.triggered = True
                return self.inner.write(raw)

            def close(self):
                self.inner.close()
                super().close()

        f_reader = FaultyReader(raw_resp, resp_r)
        f_writer = FaultyWriter(raw_req)
        client = usb_transport.FramedTransport(io.BufferedReader(f_reader, buffer_size=65536), f_writer)
        try:
            # 1. 微帧压缩 + CRC32 故障自愈下载（recovery-file）
            dl_buf = io.BytesIO()
            dl_prog = []
            client.on_progress = lambda done, total: dl_prog.append((done, total))
            self.assertEqual(
                client.command("recovery-file vendor_boot_b.img", download=dl_buf, size=len(big_boot)),
                "sent",
            )
            self.assertFalse(f_reader.corrupt_once, "下载 CRC 故障注入应已触发并由 ARQ 重传恢复")
            self.assertFalse(f_reader.drop_bytes_once, "下载丢字节截断注入应已触发并由 Timeout + ARQ 重传恢复")
            self.assertEqual(dl_buf.getvalue(), big_boot)
            self.assertEqual(dl_prog[-1], (len(big_boot), len(big_boot)))

            # 2. 微帧 + 零块压缩 + CRC32 故障自愈上传（send_file）
            up_src = self.base / "upload_payload.bin"
            up_data = os.urandom(150 * 1024 + 77) + (b"\0" * (128 * 1024)) + os.urandom(20 * 1024 + 3)
            up_src.write_bytes(up_data)
            up_sha = hashlib.sha256(up_data).hexdigest()
            up_prog = []
            client.on_progress = lambda done, total: up_prog.append((done, total))
            self.assertEqual(client.send_file(up_src, "release/upload_payload.bin", up_sha), up_sha)
            self.assertTrue(f_writer.triggered, "上传故障注入应已触发并由 ARQ 重传恢复")
            self.assertEqual((win_inbox / "upload_payload.bin").read_bytes(), up_data)
            self.assertEqual(up_prog[-1], (len(up_data), len(up_data)))

            # 3. 紧接后续普通命令无任何残留字节污染
            self.assertEqual(client.command("ping"), "pong")
        finally:
            client.close()
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertFalse(srv_errs)

    def test_windows_port_invokes_win32_set_comm_timeouts(self):
        # 防止 _WindowsPort.set_timeout 被遮蔽导致未调用 SetCommTimeouts 而令 ReadFile 阻塞凑满 1 MiB 缓冲
        calls = []
        fake_k32 = MagicMock()
        fake_k32.CreateFileW.return_value = 0x1234
        fake_k32.SetupComm.side_effect = lambda _h, iq, oq: (calls.append(("SetupComm", iq, oq)), 1)[1]
        fake_k32.GetCommState.return_value = 1
        fake_k32.SetCommState.side_effect = lambda *_a: (calls.append(("SetCommState",)), 1)[1]
        fake_k32.SetCommTimeouts.side_effect = lambda _h, tp: (calls.append(("SetCommTimeouts", tuple(tp))), 1)[1]
        fake_k32.CloseHandle.return_value = 1

        with (
            patch.object(usb_transport.ctypes, "WinDLL", return_value=fake_k32, create=True),
            patch.object(usb_transport.ctypes, "WinError", side_effect=OSError, create=True),
            patch.object(usb_transport.ctypes, "get_last_error", return_value=0, create=True),
        ):
            wp = usb_transport._WindowsPort("COM7", 120)
            try:
                wp.set_timeout(3.0)
            finally:
                wp.close()
        timeout_calls = [c for c in calls if c[0] == "SetCommTimeouts"]
        self.assertEqual(len(timeout_calls), 2)
        self.assertEqual(timeout_calls[0][1], (0xFFFFFFFF, 0xFFFFFFFF, 120000, 0, 120000))
        self.assertEqual(timeout_calls[1][1], (0xFFFFFFFF, 0xFFFFFFFF, 3000, 0, 3000))


class ImageTests(TemporaryCase):
    def test_extract_and_clone_overlay(self):
        base = self.base / "base.gz"
        base.write_bytes(gzip.compress(builder._newc({"bin/sh": (0o755, b"\x00shell\xff"),
                                                     "init": (0o755, b"old")})))
        image = self.image(base_ramdisk=base, cmdline="quiet",
                           extra_bin=installer_tools(self.base, omit={"bin/sh"}))
        original = image.read_bytes()
        self.assertEqual(builder.extract_ramdisk_file(image, "/bin/sh"), b"\x00shell\xff")
        self.assertEqual(builder.extract_ramdisk_file(image, "init"), (ROOT / "boot/installer/init").read_bytes())
        for name in ("bin", "missing"):
            with self.assertRaisesRegex(ValueError, "镜像缺少文件 /" + name):
                builder.extract_ramdisk_file(image, name)
        output = self.base / "boot.img"
        self.assertEqual(builder.clone_with_extra_cmdline(image, output, "  key=1 "), output)
        clone = output.read_bytes()
        self.assertEqual(clone[44:1580], b"quiet key=1".ljust(1536, b"\0"))
        self.assertEqual(clone[:44] + clone[1580:], original[:44] + original[1580:])
        for value in ("", "  ", "a\0b", "\ra", "a\n", "甲" * 510, None):
            with self.assertRaises(ValueError):
                builder.clone_with_extra_cmdline(image, output, value)
        with self.assertRaises(ValueError):
            builder.clone_with_extra_cmdline(image, image, "key=1")
        self.assertEqual(image.read_bytes(), original)

    def test_deterministic_v4_and_private_exclusion(self):
        tree = self.base / "tree"
        for path in ("board.toml", "VERSION", "boot/installer/init", "boot/installer/udhcpc.script"):
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, tree / path)
        for directory, modules in builder.RUNTIME.items():
            (tree / directory).mkdir()
            for module in modules:
                path = f"{directory}/{module}.py"
                shutil.copyfile(ROOT / path, tree / path)
        for path in ("device.local.json", "installer/device.local.json", "evidence/log", ".git/config",
                     "scripts/private.py", "tools/__pycache__/leak.pyc"):
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_bytes(b"PRIVATE_MARKER")
        image = self.image(root=tree)
        raw = image.read_bytes()
        meta = builder.inspect_installer_img(image)
        self.assertEqual((raw[:8], len(raw) % 4096), (b"ANDROID!", 0))
        self.assertEqual((meta["header_size"], meta["header_version"]), (1584, 4))
        self.assertEqual(meta["kernel_size"], 6 * 1024 + 516)
        self.assertEqual(raw[4096 + 6144:4096 + 6148], b"\xd0\x0d\xfe\xed")
        self.assertNotIn(b"PRIVATE_MARKER", raw)
        names = meta["files"]
        self.assertTrue({"etc/udhcpc.script", "usr/share/udhcpc/default.script",
                         "opt/caihong/installer/macos_seed.py", "opt/caihong/scripts/build_pad_osk.py"} <= set(names))
        self.assertTrue({"init", "etc/installer-board", "opt/caihong/board.toml",
                         "opt/caihong/PREBUILT-SHA256SUMS", "opt/caihong/installer/tablet_server.py"} <= set(names))
        self.assertFalse(any("device.local.json" in p or "evidence/" in p for p in names))
        self.assertEqual(raw, self.image(root=tree).read_bytes())
        image.write_bytes(raw[:-1])
        with self.assertRaises(ValueError):
            builder.inspect_installer_img(image)

    def test_base_and_gzip_overlay(self):
        base = self.base / "base.gz"
        base.write_bytes(gzip.compress(builder._newc({"bin/sh": (0o755, b"shell")})))
        image = self.image(base_ramdisk=base, gzip_overlay=True)
        meta = builder.inspect_installer_img(image)
        self.assertIn("bin/sh", meta["files"])
        raw = bytearray(image.read_bytes())
        for offset in (0, 8, 12, 40):
            broken = raw.copy()
            struct.pack_into("<I", broken, offset, 0)
            image.write_bytes(broken)
            with self.assertRaises(ValueError):
                builder.inspect_installer_img(image)

    def test_init_lf_and_shell(self):
        init = ROOT / "boot/installer/init"
        data = init.read_bytes()
        self.assertNotIn(b"\r", data)
        self.assertTrue(data.startswith(b"#!/bin/sh\n# SPDX-License-Identifier: GPL-2.0-only\n"))
        self.assertLess(data.index(b"blockdev --setro"), data.index(b"tablet_server.py"))
        shell = shutil.which("sh")
        if not shell and shutil.which("git"):
            candidate = Path(shutil.which("git")).parents[1] / "bin/sh.exe"
            if candidate.is_file():
                shell = str(candidate)
        if shell:
            subprocess.run([shell, "-n"], input=data, check=True)


class BootstrapTests(TemporaryCase):
    def image(self, **kwargs):
        kwargs.setdefault("version", "0.3.0")
        return super().image(**kwargs)

    def setUp(self):
        super().setUp()
        self.serial = "TEST-PAD"
        self.props = {"ro.build.version.sdk": "35", "ro.product.model": "OPD2404", "ro.boot.slot_suffix": "_a",
                      "ro.boot.flash.locked": "0"}
        self.mem_kb = 16 * 1024 * 1024
        self.battery = "level: 60\nstatus: 3"
        self.calls = []
        self.channel = MagicMock()
        self.channel.command.side_effect = self.tablet_command
        self.enterContext(patch.object(cli, "_fetch_upstream_wcn7850", return_value={}))
        self.factory = MagicMock()
        self.factory.return_value.__enter__.return_value = self.channel
        self.cache = self.base / "cache"

    def tablet_command(self, cmd, *, download=None, size=None):
        verb, _, value = cmd.partition(" ")
        if verb == "unlock-disk":
            self.action = json.loads(value)["action"]
        if verb == "recovery-index":
            names = (*cli.executor.GPT_FILES, *cli.executor.slot_boot_files("a"))
            payloads = {name: name.encode() for name in names}
            sums = {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
            payloads["manifest.json"] = json.dumps(dict(serial=self.serial, disk_guid="demo",
                                                         slot="a", sha256=sums)).encode()
            self.payloads = payloads
            files = {name: dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())
                     for name, data in payloads.items()}
            return json.dumps(dict(serial=self.serial, action=self.action, slot="a", disk_guid="demo", files=files))
        if verb == "recovery-file":
            self.assertEqual(size, len(self.payloads[value]))
            download.write(self.payloads[value])
        return {"ping": "pong", "info": json.dumps({"serial": self.serial})}.get(cmd, "{}")

    def tool(self, argv, **kwargs):
        self.assertEqual(argv[1:3], ["-s", self.serial])
        self.calls.append(argv)
        tail = argv[3:]
        out = err = ""
        if tail == ["get-state"]:
            out = "device"
        elif tail == ["shell", "getprop"]:
            out = "\n".join(f"[{k}]: [{v}]" for k, v in self.props.items())
        elif tail == ["shell", "cat /proc/meminfo"]:
            out = f"MemTotal:       {self.mem_kb} kB\n"
        elif tail == ["shell", "id -u"]:
            out = "0"
        elif tail[0] == "shell" and "/metadata/ota/state" in tail[-1]:
            out = "merge_state:absent\nstate:absent\nprobe_done:1"
        elif tail == ["shell", "readlink -f /dev/block/by-name/userdata"]:
            out = "/dev/block/sda14"
        elif tail[0] == "exec-out" and "dd if=/dev/block/sda14" in tail[-1]:
            out = bytes(1024) + struct.pack("<I", 0xF2F52010) + bytes(8192 - 1028) + b"__PAD_BIN_OK__"
        elif tail == ["shell", "dumpsys", "battery"]:
            out = self.battery
        elif tail[0] == "getvar":
            err = tail[1] + ": " + {"current-slot": "a", "unlocked": "yes", "product": "OPD2404"}[tail[1]]
        else:
            self.assertIn(tail[0], ("reboot", "boot"))
        return subprocess.CompletedProcess(argv, 0, out, err)

    def args(self, *extra):
        return cli.parser().parse_args(["bootstrap", "--serial", self.serial, "--cache-dir",
                                        str(self.cache), "--version", "0.3.0", *extra])

    def execute(self, *extra):
        self.out = io.StringIO()
        with redirect_stdout(self.out):
            return cli.execute_bootstrap(self.args(*extra), adb=self.tool, fastboot=self.tool,
                                         transport_factory=self.factory, confirm=Mock(side_effect=AssertionError))

    def test_preflight_rejections(self):
        for prop, value in (("ro.product.model", "other"), ("ro.boot.slot_suffix", "_c"),
                            ("ro.boot.flash.locked", "1")):
            with self.subTest(prop=prop), patch.dict(self.props, {prop: value}), self.assertRaises(ValueError):
                self.execute("--yes")
        with patch.dict(self.props, {"ro.boot.slot": "b"}), self.assertRaises(ValueError):
            self.execute("--yes")
        self.mem_kb = 6 * 1024 * 1024
        with self.assertRaisesRegex(ValueError, "8 GiB"):
            self.execute("--yes")
        self.mem_kb = int(7.2 * 1024 * 1024)
        with patch.object(cli, "_cache_inputs"):
            plan_8g = self.execute("--dry-run", "--mode", "host-usb")
        self.assertEqual(plan_8g["info"]["ram_gib"], 8)
        self.mem_kb = 16 * 1024 * 1024
        self.battery = "level: 15\nstatus: 3"
        with self.assertRaisesRegex(ValueError, "电量"):
            self.execute("--yes")
        self.assertFalse(self.cache.exists())
        self.factory.assert_not_called()

    def test_dry_run_no_side_effects(self):
        with patch.object(cli, "_cache_inputs") as cache:
            for mode in ("host-usb", "tablet-wifi"):
                plan = self.execute("--dry-run", "--mode", mode, "--wifi-psk", "secret-value")
                self.assertIn(plan["steps"][-1], self.out.getvalue())
                self.assertNotIn("secret-value", self.out.getvalue())
            cache.assert_not_called()
        self.assertFalse(self.cache.exists())
        self.factory.assert_not_called()
        self.assertTrue(all(cmd[3] in ("get-state", "shell") for cmd in self.calls))

    def release(self, folder, **kwargs):
        folder.mkdir(parents=True)
        image = self.image()
        stage = self.base / "stage"
        boot_stage = self.base / "boot_stage"
        stage.mkdir()
        boot_stage.mkdir()
        (stage / "mach.native").write_bytes(wifi_kernel() + make_policy_anchor())
        adt_tpl, slots = make_valid_adt_template()
        (boot_stage / "kernel.macho.adt").write_bytes(adt_tpl)
        (boot_stage / "unixnu.toml").write_bytes(BOOT_TOML)
        (boot_stage / "root-policies.bin").write_bytes(make_root_policy())
        (boot_stage / "identity-offsets.json").write_text(json.dumps(slots), encoding="utf-8")
        userland = self.base / "board-userland"
        make_board_userland(userland)
        return prebuilt.pack_release({"boot": boot_stage, "kernel": stage, "userland": userland}, folder,
                                     version=kwargs["version"], installer_img=image)

    def test_host_usb(self):
        root = self.base / "OS.dmg"
        root.write_bytes(b"raw")
        with (patch.object(prebuilt, "download_release", side_effect=self.release) as download,
              patch.object(tablet_setup, "fetch_apple", return_value={"OS.raw.dmg": root}) as apple):
            self.execute("--yes", "--data-gib", "40", "--proxy", "http://localhost:7897")
        self.assertEqual(download.call_args.kwargs["proxy"], "http://localhost:7897")
        self.assertTrue(apple.call_args.kwargs["host"])
        self.assertEqual(self.calls[-1][3], "boot")
        commands = [c.args[0].split()[0] for c in self.channel.command.call_args_list]
        self.assertEqual(commands, ["ping", "info", "unlock-disk", "recovery-index",
                                    *(["recovery-file"] * 6), "run-assemble", "run-apply", "lock-disk"])
        self.assertTrue(self.channel.send_file.called)
        self.channel.send_window.assert_called_once_with(root, "apple/OS.raw.dmg", 0,
                                                         hashlib.sha256(b"raw").hexdigest())

    def test_host_usb_injects_upstream_wcn7850_firmware_for_install(self):
        root = self.base / "OS.dmg"
        root.write_bytes(b"raw")
        fake_fw = {
            "opt/caihong/upstream-ath12k/fw_amss": (0o644, b"AMSS_V2"),
            "opt/caihong/upstream-ath12k/fw_m3": (0o644, b"M3_V2"),
        }
        with (patch.object(cli, "_fetch_upstream_wcn7850", return_value=fake_fw) as fetch_fw,
              patch.object(cli, "_boot") as boot_mock,
              patch.object(prebuilt, "download_release", side_effect=self.release),
              patch.object(tablet_setup, "fetch_apple", return_value={"OS.raw.dmg": root})):
            self.execute("--yes", "--action", "install", "--mode", "host-usb", "--data-gib", "40")
        fetch_fw.assert_called_once()
        self.assertEqual(boot_mock.call_args.kwargs.get("extra_files"), fake_fw)

    def test_host_usb_injects_upstream_wcn7850_firmware_for_upgrade(self):
        root = self.base / "OS.dmg"
        root.write_bytes(b"raw")
        fake_fw = {
            "opt/caihong/upstream-ath12k/fw_amss": (0o644, b"AMSS_V2"),
            "opt/caihong/upstream-ath12k/fw_m3": (0o644, b"M3_V2"),
        }
        with (patch.object(cli, "_fetch_upstream_wcn7850", return_value=fake_fw) as fetch_fw,
              patch.object(cli, "_boot") as boot_mock,
              patch.object(prebuilt, "download_release", side_effect=self.release),
              patch.object(tablet_setup, "fetch_apple", return_value={"OS.raw.dmg": root})):
            self.execute("--yes", "--action", "upgrade", "--mode", "host-usb")
        fetch_fw.assert_called_once()
        self.assertEqual(boot_mock.call_args.kwargs.get("extra_files"), fake_fw)

    def test_tablet_wifi_handoff(self):
        with (patch.object(cli, "prepare_encrypted_userdata_online", return_value=None),
              patch.object(prebuilt, "download_release", side_effect=self.release) as download,
              patch.object(tablet_setup, "fetch_apple") as apple):
            self.execute("--yes", "--mode", "tablet-wifi", "--wifi-ssid", "测试网络", "--wifi-psk",
                         "secret-value", "--tablet-proxy", "http://proxy.lan:7897")
        self.assertEqual(download.call_args.kwargs["assets"], ["installer.img"])
        apple.assert_not_called()
        self.channel.send_file.assert_not_called()
        cmd, params = self.channel.command.call_args.args[0].split(" ", 1)
        self.assertEqual(cmd, "wifi-setup")
        self.assertEqual(json.loads(params)["proxy"], "http://proxy.lan:7897")
        self.assertNotIn("secret-value", str(self.calls) + self.out.getvalue())

    def test_restore_and_failure_relock(self):
        image = self.image()
        with patch.object(prebuilt, "download_release") as download:
            self.execute("--yes", "--action", "restore", "--installer-img", str(image))
            download.assert_not_called()
        self.assertFalse(any("run-assemble" in c.args[0] for c in self.channel.command.call_args_list))
        self.channel.send_file.side_effect = RuntimeError("中断")
        with (patch.object(prebuilt, "download_release", side_effect=self.release),
              patch.object(tablet_setup, "fetch_apple", return_value={}), self.assertRaisesRegex(RuntimeError, "中断")):
            self.execute("--yes", "--action", "upgrade")
        self.channel.command.assert_called_with("lock-disk")

    def test_wifi_runner_and_safety(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="  SSID: 网络\n  inet 192.0.2.4/24".encode()))
        start = Mock()
        start.return_value.poll.return_value = None
        with (patch.object(tablet_setup, "_wifi_process", None),
              patch.object(tablet_setup, "_dhcp_process", None)):
            tablet_setup.connect_wifi("网络", "secret-value", runner=runner, start=start, directory=self.base)
        self.assertEqual([call.args[0][0] for call in runner.call_args_list], ["ip", "ip", "iw", "ip"])
        self.assertEqual([c.args[0][0] for c in start.call_args_list], ["wpa_supplicant", "udhcpc"])
        self.assertIn("-f", start.call_args.args[0])
        self.assertNotIn("-q", start.call_args.args[0])
        self.assertNotIn("secret-value", str(runner.call_args_list) + str(start.call_args_list))
        self.assertEqual(tablet_setup.kernel_option("pad.http_proxy", "pad.http_proxy=http://lan:80 x=1"),
                         "http://lan:80")
        sectors = 60_817_408
        disk = layout.parse_gpt(*layout.build_synthetic_gpt(sectors), sectors)
        info = dict(model="OPD2403", serial=self.serial, current_slot="a", unlocked=True, ram_gib=12,
                    total_sectors=disk.total_sectors, battery_percent=60)
        target = tablet_setup.checked_layout(info, disk, "install", 40)
        self.assertGreaterEqual(target.partitions[18].size_bytes, 40 << 30)
        with self.assertRaises(ValueError):
            tablet_setup.checked_layout(info, target, "install")
        with self.assertRaises(ValueError):
            tablet_setup.checked_layout(dict(info, battery_percent=15), disk, "install")

    def test_release_rejection_before_unlock(self):
        runtime = tablet_setup.TabletRuntime()
        runtime.action = "install"
        runtime.params = {"version": "0.3.0"}
        runtime.release = self.base / "release"
        runtime.cache = self.base / "apple"
        self.release(runtime.release, version="0.3.0")
        (runtime.release / prebuilt.ARCHIVE_NAMES["kernel"]).write_bytes(b"bad")
        with patch.object(tablet_setup, "_run") as run, self.assertRaisesRegex(ValueError, "SHA-256"):
            runtime.prepare_storage()
        run.assert_not_called()
        self.assertFalse(runtime.writable)

    def test_wifi_coordinator_proxy_and_relock(self):
        runtime = MagicMock()
        params = dict(action="install", wifi_ssid="网络", wifi_psk="secret-value", version="0.3.0")
        with (patch.object(tablet_setup, "kernel_option", return_value="http://lan:7897"),
              patch.object(tablet_setup, "connect_wifi"),
              patch.object(prebuilt, "download_release") as download,
              patch.object(tablet_setup, "fetch_apple") as apple):
            tablet_setup.setup_wifi(params, runtime=runtime)
            self.assertEqual(download.call_args.kwargs["proxy"], "http://lan:7897")
            self.assertEqual(apple.call_args.args[-1], "http://lan:7897")
            self.assertEqual([c.args[0] for c in runtime.execute.call_args_list],
                             ["unlock-disk", "run-assemble", "run-apply"])
            runtime.reset_mock()
            download.side_effect = OSError("下载中断")
            with self.assertRaises(OSError):
                tablet_setup.setup_wifi(params, runtime=runtime)
            runtime.close.assert_called_once()
            runtime.execute.assert_called_once_with("unlock-disk", params)

    def test_locked_fastboot_stops_before_boot(self):
        def locked(argv, **kwargs):
            result = self.tool(argv, **kwargs)
            if argv[-1] == "unlocked":
                result.stderr = "unlocked: no"
            return result

        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "解锁"):
            cli.execute_bootstrap(self.args("--yes", "--action", "restore", "--installer-img", str(self.image())),
                                  adb=self.tool, fastboot=locked, transport_factory=self.factory)
        self.assertNotIn("boot", [call[3] for call in self.calls])
        self.factory.assert_not_called()

    def test_bad_local_sha_stops_before_reboot(self):
        image = self.image()
        image.with_name("installer.img.sha256").write_text("0" * 64)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.execute("--yes", "--action", "restore", "--installer-img", str(image))
        self.assertFalse(any(cmd[3] == "reboot" for cmd in self.calls))
        self.factory.assert_not_called()

    def test_boot_readback_failure_restores_original_digest(self):
        stock = self.base / "backup/boot_a.img"
        boot = self.base / "boot_a.img"
        stock.parent.mkdir()
        stock.write_bytes(b"original")
        boot.write_bytes(b"new-boot")
        disk = Mock()
        disk.partition_size.return_value = 8
        original = hashlib.sha256(b"original").hexdigest()
        disk.digest.side_effect = ["0" * 64, original]
        with self.assertRaisesRegex(ValueError, "回读"):
            tablet_setup._commit_boot(disk, boot, hashlib.sha256(b"new-boot").hexdigest(), stock, original)
        self.assertEqual([c.args[1] for c in disk.write_partition.call_args_list], [boot, stock])
        self.assertEqual(disk.digest.call_count, 2)

    def test_transport_progress_and_busy_callbacks(self):
        events = []
        source = self.base / "multi.bin"
        data = b"p" * (usb_transport.CHUNK + 4096)
        source.write_bytes(data)
        pipe_in = io.BytesIO(
            b"BEGIN I1\nBUSY\nREADY\n" + hashlib.sha256(data).hexdigest().encode() + b"\nEND I1 0\n"
            b"BEGIN I2\nBUSY\nDATA 7\npayload\nEND I2 0\n"
        )
        pipe_out = io.BytesIO()
        transport = usb_transport.FramedTransport(pipe_in, pipe_out)
        transport.on_progress = lambda done, total: events.append(("progress", done, total))
        transport.on_busy = lambda: events.append(("busy",))
        transport.send_file(source, "release/multi.bin")
        downloaded = io.BytesIO()
        transport.command("recovery-file demo", download=downloaded, size=7)
        self.assertEqual(downloaded.getvalue(), b"payload")
        self.assertIn(("busy",), events)
        self.assertIn(("progress", len(data), len(data)), events)
        self.assertIn(("progress", 7, 7), events)

    def test_cli_progress_bar_and_cross_version_apple_cache_reuse(self):
        class TtyBuffer(io.StringIO):
            def isatty(self):
                return True

        tty_buf = TtyBuffer()
        with cli._CliProgressBar("推送 apple/OS.aea", 10 << 20, stream=tty_buf, max_cols=118) as bar:
            bar.update(0, 10 << 20)
            bar.update(10 << 20, 10 << 20)
        rendered = tty_buf.getvalue()
        self.assertIn("[####################] 100.0%", rendered)
        self.assertTrue(rendered.endswith("\n"))

        # 验证包含中文双宽字符与超长标签时，任意窄终端（如 80 列 / 120 列）均严格不超出列宽上限导致软折行刷屏
        for cols in (80, 100, 120):
            narrow_buf = TtyBuffer()
            limit = cols - 2
            with cli._CliProgressBar("[6/7] 下载 SystemOS (141-78703-088.dmg.aea)", 2 << 30,
                                     stream=narrow_buf, max_cols=limit) as wbar:
                wbar.update(1 << 30, 2 << 30)
                wbar.update(2 << 30, 2 << 30)
            for frame in narrow_buf.getvalue().strip("\n").split("\r"):
                if frame:
                    self.assertLessEqual(cli._display_width(frame), limit)

        # 非 UTF-8 窄编码（如 cp1252 + replace）输出安全
        raw_bytes = io.BytesIO()
        cp1252_stream = io.TextIOWrapper(raw_bytes, encoding="cp1252", errors="replace")
        with cli._CliProgressBar("下载 OS", 32 << 20, stream=cp1252_stream) as non_tty_bar:
            non_tty_bar.update(16 << 20, 32 << 20)
            non_tty_bar.update(32 << 20, 32 << 20)
        cp1252_stream.flush()
        self.assertIn(b"50%", raw_bytes.getvalue())
        self.assertIn(b"100%", raw_bytes.getvalue())

        # 跨小版本 Apple 缓存自动关联（跳过 .partial 临时文件）
        old_apple = self.cache / "v0.6.32/apple"
        old_apple.mkdir(parents=True)
        (old_apple / "094-12345.dmg.aea").write_bytes(b"aea-content")
        (old_apple / "094-12345.dmg.aea.json").write_text("{}", encoding="utf-8")
        (old_apple / "incomplete.aea.partial").write_bytes(b"half")
        new_apple = self.cache / "v0.6.33/apple"
        reused = cli._reuse_cached_apple_components(self.cache, new_apple)
        self.assertEqual(reused, 1)
        self.assertEqual((new_apple / "094-12345.dmg.aea").read_bytes(), b"aea-content")
        self.assertTrue((new_apple / "094-12345.dmg.aea.json").is_file())
        self.assertFalse((new_apple / "incomplete.aea.partial").exists())

    def test_windows_com_discovery_1d6b_and_single_port_fallback(self):
        import types

        def run_with_fake_registry(serialcomm_ports, usb_tree, target_serial):
            class FakeKey:
                def __init__(self, node):
                    self.node = node

                def __enter__(self):
                    return self

                def __exit__(self, *_exc):
                    return False

            root_map = {
                r"HARDWARE\DEVICEMAP\SERIALCOMM": {"__values__": [
                    (f"\\Device\\USBSER00{idx}", p) for idx, p in enumerate(serialcomm_ports)
                ]},
                r"SYSTEM\CurrentControlSet\Enum\USB": usb_tree,
            }

            def open_key(base, subkey):
                if base == 1:
                    sub_norm = subkey.strip("\\")
                    for root_path, node in root_map.items():
                        rp_norm = root_path.strip("\\")
                        if sub_norm.casefold() == rp_norm.casefold():
                            return FakeKey(node)
                        prefix = rp_norm.casefold() + "\\"
                        if sub_norm.casefold().startswith(prefix):
                            cur = node
                            rest = sub_norm[len(prefix):]
                            break
                    else:
                        raise FileNotFoundError(subkey)
                else:
                    cur = base.node
                    rest = subkey.strip("\\")
                for part in rest.split("\\"):
                    if not part:
                        continue
                    matched = next((k for k in cur if k != "__values__" and k.casefold() == part.casefold()), None)
                    if matched is None or not isinstance(cur[matched], dict):
                        raise FileNotFoundError(subkey)
                    cur = cur[matched]
                return FakeKey(cur)

            def query_info(key):
                subkeys = [k for k in key.node if k != "__values__"]
                vals = key.node.get("__values__", [])
                return (len(subkeys), len(vals), 0)

            def enum_key(key, index):
                subkeys = [k for k in key.node if k != "__values__"]
                return subkeys[index]

            def enum_val(key, index):
                name, val = key.node.get("__values__", [])[index]
                return (name, val, 1)

            def query_val(key, name):
                for k, v in key.node.get("__values__", []):
                    if k.casefold() == name.casefold():
                        return (v, 1)
                raise FileNotFoundError(name)

            fake_winreg = types.SimpleNamespace(
                HKEY_LOCAL_MACHINE=1,
                OpenKey=open_key,
                QueryInfoKey=query_info,
                EnumKey=enum_key,
                EnumValue=enum_val,
                QueryValueEx=query_val,
            )
            with patch.dict("sys.modules", {"winreg": fake_winreg}):
                return usb_transport.discover_windows_com_ports(target_serial)

        # 1. VID_1D6B&PID_0104 复合设备 ContainerID 精确匹配
        tree_exact = {
            "VID_1D6B&PID_0104": {
                "DEMO-PAD-01": {"__values__": [("Service", "usbccgp"), ("ContainerID", "{c-1}")]}
            },
            "VID_1D6B&PID_0104&MI_00": {
                "6&2a3b4c&0&0000": {
                    "__values__": [("Service", "usbser"), ("ContainerID", "{C-1}")],
                    "Device Parameters": {"__values__": [("PortName", "COM7")]},
                }
            },
        }
        self.assertEqual(run_with_fake_registry(["COM7"], tree_exact, "DEMO-PAD-01"), ["COM7"])

        # 2. USB Hub 重写父实例名导致序列号未出现在注册表键名，但仅存在唯一在线安装器端口时允许候选连接
        tree_hub = {
            "VID_1D6B&PID_0104": {
                "caihong-installer": {"__values__": [("Service", "usbccgp"), ("ContainerID", "{c-2}")]}
            },
            "VID_1D6B&PID_0104&MI_00": {
                "7&998877&0&0000": {
                    "__values__": [("Service", "usbser"), ("ContainerID", "{c-2}")],
                    "Device Parameters": {"__values__": [("PortName", "COM9")]},
                }
            },
        }
        self.assertEqual(run_with_fake_registry(["COM9"], tree_hub, "DEMO-PAD-01"), ["COM9"])

        # 3. 存在两个不同未匹配安装器端口时拒绝盲选，防止多设备串机
        tree_multi = {
            "VID_1D6B&PID_0104&MI_00": {
                "7&1111&0&0000": {
                    "__values__": [("Service", "usbser"), ("ContainerID", "{c-a}")],
                    "Device Parameters": {"__values__": [("PortName", "COM9")]},
                },
                "7&2222&0&0000": {
                    "__values__": [("Service", "usbser"), ("ContainerID", "{c-b}")],
                    "Device Parameters": {"__values__": [("PortName", "COM10")]},
                },
            },
        }
        self.assertEqual(run_with_fake_registry(["COM9", "COM10"], tree_multi, "DEMO-PAD-01"), [])

    def test_macos_ioreg_dict_and_list_port_discovery(self):
        import plistlib

        def run_darwin(tree, target_serial, dev_names=()):
            blob = plistlib.dumps(tree)
            dev_paths = [Path("/dev") / name for name in dev_names]
            with (
                patch.object(usb_transport.sys, "platform", "darwin"),
                patch.object(usb_transport.subprocess, "check_output", return_value=blob),
                patch.object(Path, "glob", side_effect=lambda pat: dev_paths if pat == "cu.usbmodem*" else []),
            ):
                return usb_transport.discover_posix_ports(target_serial)

        # 1. 真实 macOS ioreg -a -p IOService 顶层为 dict（非 list），子节点继承父节点序列号
        tree_dict = {
            "IOObjectClass": "IORegistryEntry",
            "IORegistryEntryChildren": [
                {
                    "kUSBSerialNumberString": "DEMO-PAD-MAC",
                    "idVendor": 0x1D6B,
                    "idProduct": 0x0104,
                    "IORegistryEntryChildren": [
                        {"IOCalloutDevice": "/dev/cu.usbmodem14101"},
                    ],
                }
            ],
        }
        self.assertEqual(run_darwin(tree_dict, "DEMO-PAD-MAC"), ["/dev/cu.usbmodem14101"])

        # 2. 兼容顶层为 list 且带 USB Serial Number 的格式
        tree_list = [
            {
                "USB Serial Number": "DEMO-PAD-LIST",
                "IORegistryEntryChildren": [{"IOCalloutDevice": "/dev/cu.usbmodem2201"}],
            }
        ]
        self.assertEqual(run_darwin(tree_list, "DEMO-PAD-LIST"), ["/dev/cu.usbmodem2201"])

        # 3. 无序列号但仅存在唯一 1d6b:0104 安装器端口时允许 fallback
        tree_fallback = {
            "IORegistryEntryChildren": [
                {"idVendor": 0x1D6B, "idProduct": 0x0104, "IOCalloutDevice": "/dev/cu.usbmodem9001"}
            ]
        }
        self.assertEqual(run_darwin(tree_fallback, "OTHER-SERIAL"), ["/dev/cu.usbmodem9001"])

        # 4. 多个未匹配安装器端口时拒绝盲选，防止多设备串机
        tree_multi = {
            "IORegistryEntryChildren": [
                {"idVendor": 0x1D6B, "idProduct": 0x0104, "IOCalloutDevice": "/dev/cu.usbmodem9001"},
                {"idVendor": 0x1D6B, "idProduct": 0x0104, "IOCalloutDevice": "/dev/cu.usbmodem9002"},
            ]
        }
        self.assertEqual(run_darwin(tree_multi, "OTHER-SERIAL"), [])

        # 5. 设备名包含目标序列号时的 /dev/cu.usbmodem* 兜底匹配
        self.assertEqual(
            run_darwin({}, "PAD98765", dev_names=("cu.usbmodempad987651", "cu.usbmodemother2")),
            [str(Path("/dev/cu.usbmodempad987651"))],
        )

    def test_interactive_partition_allocation_and_explicit_auto_summary(self):
        # 构造 512 GB 机型原厂 GPT（约 457.83 GiB userdata）与约 171.21 GiB 已用数据预算
        sectors_512g = 123_786_240
        stock_table = layout.parse_gpt(
            *layout.build_synthetic_gpt(sectors_512g, userdata_first_lba=layout.START),
            sectors_512g,
        )
        used_bytes = int(171.21 * layout.GIB)
        min_bytes = 188 * layout.GIB + 350 * (1 << 20)  # 向上取整要求至少 189 GiB
        auto_gpt = tablet_setup.plan_install_layout(stock_table, android_gib=189)
        fake_budget = {
            "table": stock_table,
            "stock_userdata_bytes": stock_table.userdata.size_bytes,
            "used_bytes": used_bytes,
            "minimum_bytes": min_bytes,
            "min_android_gib": 189,
            "max_android_gib": 407,
            "min_data_gib": 32,
            "max_data_gib": 250,
            "auto_android_gib": 189,
            "auto_gpt": auto_gpt,
        }

        # 1. 选择自动规划 (1) 并在确认提示选 N 退出预览：验证明确打印出各分区精确分配容量
        answers_auto = iter(["1", "n"])
        buf_auto = io.StringIO()
        with (
            patch.object(cli, "_probe_online_layout_budget", return_value=fake_budget),
            redirect_stdout(buf_auto),
        ):
            plan_auto = cli.execute_bootstrap(
                self.args(), adb=self.tool, fastboot=self.tool,
                transport_factory=self.factory, confirm=lambda _p: next(answers_auto),
            )
        out_auto = buf_auto.getvalue()
        self.assertIsNone(plan_auto["android_gib"])
        self.assertIsNone(plan_auto["data_gib"])
        self.assertIn("自动规划（默认推荐）：Android 数据区 189.00 GiB", out_auto)
        self.assertIn("系统固定 18.01 GiB", out_auto)
        self.assertIn("Data 数据区 250.82 GiB", out_auto)
        self.assertIn("Android 数据分区 (userdata)      189.00 GiB", out_auto)
        self.assertIn("macOS 用户数据分区 (unixnu-data) 250.82 GiB", out_auto)

        # 2. 选择自定义 Android 容量 (2)：先输过小 150、再输过大 420、最后输合法 240 并按 n 结束预览
        answers_android = iter(["2", "150", "420", "240", "n"])
        buf_android = io.StringIO()
        with (
            patch.object(cli, "_probe_online_layout_budget", return_value=fake_budget),
            redirect_stdout(buf_android),
        ):
            plan_android = cli.execute_bootstrap(
                self.args(), adb=self.tool, fastboot=self.tool,
                transport_factory=self.factory, confirm=lambda _p: next(answers_android),
            )
        out_android = buf_android.getvalue()
        self.assertEqual(plan_android["android_gib"], 240)
        self.assertIsNone(plan_android["data_gib"])
        self.assertIn("输入过小", out_android)
        self.assertIn("输入过大", out_android)
        self.assertIn("自定义容量（指定 Android 数据区 240 GiB", out_android)
        self.assertIn("Android 数据分区 (userdata)      240.00 GiB", out_android)
        self.assertIn("macOS 用户数据分区 (unixnu-data) 199.82 GiB", out_android)

        # 3. 选择自定义 macOS Data 容量 (3)：先输过大 280、再输合法 200，在 --dry-run + --prompt-partition-size 下预览
        answers_data = iter(["3", "280", "200"])
        buf_data = io.StringIO()
        with (
            patch.object(cli, "_probe_online_layout_budget", return_value=fake_budget),
            redirect_stdout(buf_data),
        ):
            plan_data = cli.execute_bootstrap(
                self.args("--dry-run", "--prompt-partition-size"),
                adb=self.tool, fastboot=self.tool,
                transport_factory=self.factory, confirm=lambda _p: next(answers_data),
            )
        out_data = buf_data.getvalue()
        self.assertEqual(plan_data["data_gib"], 200)
        self.assertIsNone(plan_data["android_gib"])
        self.assertIn("自定义容量（指定 macOS Data 数据区 200 GiB", out_data)
        self.assertIn("只读预览完成", out_data)


if __name__ == "__main__":
    unittest.main()
