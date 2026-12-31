# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在线更新通道专项回归测试：网络波动自动重试、持久化断点续传、并发分块恢复、提交后回读校验与原生更新看板契约。"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from installer import assemble, device_firmware, macos_online_update as ota, prebuilt
from scripts import build_pad_companion
from tests.synthetic_fixtures import (
    BOOT_TOML, make_board_userland, make_policy_anchor, make_root_policy,
    make_valid_adt_template, wifi_kernel,
)

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("clang", "gcc", "cc") if shutil.which(name)), None)


def _start_flaky_release_server(files: dict[str, bytes], *, version: str = "0.6.65-beta.2",
                                drop_once_bytes: int | None = None,
                                fail_503_count: int = 0,
                                support_range: bool = True):
    state = {"head": 0, "gets": 0, "ranges": [], "dropped": 0, "http_503": 0}
    lock = threading.Lock()
    prefix = f"/v{version}/"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _lookup(self) -> bytes | None:
            if not self.path.startswith(prefix):
                return None
            return files.get(self.path.removeprefix(prefix))

        def do_HEAD(self):
            data = self._lookup()
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            with lock:
                state["head"] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            if support_range:
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            data = self._lookup()
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            name = self.path.removeprefix(prefix)
            with lock:
                state["gets"] += 1
                if name.endswith(".tar.zst") and state["http_503"] < fail_503_count:
                    state["http_503"] += 1
                    self.send_response(503)
                    self.end_headers()
                    return
            rng = self.headers.get("Range")
            if support_range and rng:
                m_closed = re.fullmatch(r"bytes=(\d+)-(\d+)", rng.strip())
                m_open = re.fullmatch(r"bytes=(\d+)-", rng.strip())
                if m_closed:
                    start, end = int(m_closed.group(1)), int(m_closed.group(2))
                elif m_open:
                    start, end = int(m_open.group(1)), len(data) - 1
                else:
                    self.send_response(416)
                    self.end_headers()
                    return
                if start > end or end >= len(data):
                    self.send_response(416)
                    self.end_headers()
                    return
                with lock:
                    state["ranges"].append((name, start, end))
                chunk = data[start:end + 1]
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                if drop_once_bytes and name.endswith(".tar.zst") and state["dropped"] == 0 and len(chunk) > drop_once_bytes:
                    with lock:
                        state["dropped"] += 1
                    self.wfile.write(chunk[:drop_once_bytes])
                    self.wfile.flush()
                    return
                self.wfile.write(chunk)
                return

            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if drop_once_bytes and name.endswith(".tar.zst") and state["dropped"] == 0 and len(data) > drop_once_bytes:
                with lock:
                    state["dropped"] += 1
                self.wfile.write(data[:drop_once_bytes])
                self.wfile.flush()
                return
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


def _make_files(version: str = "0.6.65-beta.2"):
    boot = bytes((i * 13) & 0xFF for i in range(600 << 10))
    kernel = bytes((i * 29) & 0xFF for i in range(400 << 10))
    userland = bytes((i * 41) & 0xFF for i in range(256 << 10))
    files = {
        prebuilt.ARCHIVE_NAMES["boot"]: boot,
        prebuilt.ARCHIVE_NAMES["kernel"]: kernel,
        prebuilt.ARCHIVE_NAMES["userland"]: userland,
    }
    manifest = {
        "format": prebuilt.MANIFEST_FORMAT,
        "version": version,
        "archives": {
            kind: {
                "filename": prebuilt.ARCHIVE_NAMES[kind],
                "size": len(files[prebuilt.ARCHIVE_NAMES[kind]]),
                "sha256": hashlib.sha256(files[prebuilt.ARCHIVE_NAMES[kind]]).hexdigest(),
            }
            for kind in ("boot", "kernel", "userland")
        },
    }
    files[prebuilt.MANIFEST_NAME] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    sums = [f"{hashlib.sha256(d).hexdigest()}  {n}" for n, d in sorted(files.items())]
    files[prebuilt.SUMS_NAME] = ("\n".join(sums) + "\n").encode("ascii")
    return files, manifest


class OtaResilientDownloadAndUITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_download_release_auto_retries_503_and_truncated_stream_with_resume(self):
        version = "0.6.65-beta.2"
        files, _ = _make_files(version)
        server, thread, state = _start_flaky_release_server(
            files, version=version, drop_once_bytes=120 << 10, fail_503_count=2, support_range=True
        )
        try:
            retries = []
            progress = []
            out_dir = self.base / "dl-retry"
            prebuilt.download_release(
                out_dir,
                version=version,
                release_base=f"http://127.0.0.1:{server.server_port}",
                assets=["boot", "kernel", "userland"],
                progress_cb=lambda name, done, size: progress.append((name, done, size)),
                retry_cb=lambda name, att, lim, delay, reason: retries.append((name, att, lim, reason)),
                max_retries=6,
                retry_base_delay=0.0,
            )
            self.assertEqual(state["http_503"], 2)
            self.assertEqual(state["dropped"], 1)
            self.assertTrue(any(r[1] >= 1 for r in retries))
            # 验证断线重连后真正发起了非零偏移 Range 断点续传
            self.assertTrue(any(start == (120 << 10) for _, start, _ in state["ranges"]))
            for kind in ("boot", "kernel", "userland"):
                name = prebuilt.ARCHIVE_NAMES[kind]
                self.assertEqual((out_dir / name).read_bytes(), files[name])
                self.assertFalse((out_dir / (name + ".partial")).exists())
            self.assertTrue(progress)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_download_preserves_partial_on_exhausted_retries_and_resumes_next_call(self):
        version = "0.6.65-beta.2"
        files, _ = _make_files(version)
        boot_name = prebuilt.ARCHIVE_NAMES["boot"]
        server, thread, state = _start_flaky_release_server(
            files, version=version, drop_once_bytes=64 << 10, support_range=True
        )
        try:
            out_dir = self.base / "dl-persist"
            with self.assertRaises(Exception):
                prebuilt.download_release(
                    out_dir,
                    version=version,
                    release_base=f"http://127.0.0.1:{server.server_port}",
                    assets=["boot"],
                    max_retries=0,
                    retry_base_delay=0.0,
                )
            partial = out_dir / (boot_name + ".partial")
            self.assertTrue(partial.is_file())
            self.assertEqual(partial.stat().st_size, 64 << 10)

            prebuilt.download_release(
                out_dir,
                version=version,
                release_base=f"http://127.0.0.1:{server.server_port}",
                assets=["boot"],
                max_retries=2,
                retry_base_delay=0.0,
            )
            self.assertEqual((out_dir / boot_name).read_bytes(), files[boot_name])
            self.assertTrue(any(name == boot_name and start == (64 << 10) for name, start, _ in state["ranges"]))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_parallel_chunk_retry_and_bitmap_resume(self):
        version = "0.6.65-beta.2"
        files, _ = _make_files(version)
        boot_name = prebuilt.ARCHIVE_NAMES["boot"]
        server, thread, state = _start_flaky_release_server(
            files, version=version, drop_once_bytes=32 << 10, fail_503_count=1, support_range=True
        )
        try:
            dest = self.base / boot_name
            digest = hashlib.sha256(files[boot_name]).hexdigest()
            prebuilt.download_file_parallel(
                f"http://127.0.0.1:{server.server_port}/v{version}/{boot_name}",
                dest,
                digest=digest,
                size=len(files[boot_name]),
                workers=3,
                chunk_bytes=128 << 10,
                min_parallel_bytes=256 << 10,
                max_retries=4,
                retry_base_delay=0.0,
            )
            self.assertEqual(dest.read_bytes(), files[boot_name])
            self.assertFalse(dest.with_name(boot_name + ".partial.chunks.json").exists())
            self.assertEqual(state["http_503"], 1)
            self.assertEqual(state["dropped"], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_pad_update_end_to_end_resumes_and_verifies_committed_boot(self):
        esp = self.base / "ESP"
        current = esp / "EFI/UniXNU"
        prev_dir = esp / "EFI/PREV/UniXNU"
        current.mkdir(parents=True)
        prev_dir.mkdir(parents=True)
        (prev_dir / "old-marker").write_bytes(b"old")

        boot, kernel, userland = [self.base / n for n in ("boot", "kernel", "userland")]
        boot.mkdir()
        template, offsets = make_valid_adt_template()
        (boot / "kernel.macho.adt").write_bytes(template)
        (boot / "identity-offsets.json").write_text(json.dumps(offsets))
        (boot / "unixnu.toml").write_bytes(BOOT_TOML + b'path = "Payloads/kernel.macho"\n')
        make_board_userland(userland)

        kit = kernel / "prelink/kits/XnuPrelink"
        scripts = {
            "fileset_segmented.py": b'"""\n        # corecrypto authenticates the relocated __text bytes in a fileset.\n'
                                    b'        if native is None:\n            native = self.pairs.get(target)\n"""\n',
            "emit_prelink.py": b"import sys, pathlib\n"
                               b"def arg(name): return sys.argv[sys.argv.index(name)+1]\n"
                               b"pathlib.Path(arg('--output')).write_bytes(pathlib.Path(arg('--kernel')).read_bytes())\n",
        }
        digest = hashlib.sha256()
        for rel in sorted(assemble.PRELINK_FILES):
            src = scripts.get(rel, b"")
            (kit / rel).parent.mkdir(parents=True, exist_ok=True)
            (kit / rel).write_bytes(src)
            digest.update(rel.encode() + b"\0" + hashlib.sha256(src).digest())
        profile = kernel / prebuilt.PRELINK_PROFILE
        profile.parent.mkdir(parents=True)
        profile.write_bytes(b'[kernel.prelink]\nroots=["fixture"]\n')
        (kernel / "mach.test").write_bytes(wifi_kernel() + make_policy_anchor())
        (kernel / "startup.o.json").write_text(json.dumps({"arguments": [
            "-mkernel", "-fptrauth-function-pointer-type-discrimination", "-fptrauth-block-descriptor-pointers",
            "-DXNU_BOARD_OPD2404=1", "--target=arm64e-apple-macos27.0",
        ]}))
        release = self.base / "release"
        prebuilt.pack_release({"boot": boot, "kernel": kernel, "userland": userland}, release, version="0.6.65-beta.2")

        # 组装旧版 ESP
        old_pay = current / "Payloads"
        old_pay.mkdir()
        (old_pay / "kernel.macho").write_bytes(b"v0.6.65-beta.1")
        adt = bytearray(make_valid_adt_template(chip_id_bytes=b"OPD2404!")[0])
        assemble._set_adt_property(adt, ("chosen",), "opd2404-a750-gmu-fw", b"fixture-fw")
        (old_pay / "kernel.macho.adt").write_bytes(adt)
        (old_pay / "kernel.macho.vroot").write_bytes(make_root_policy())
        stage = self.base / "old-addon"
        radio = stage / "vendor/addon" / device_firmware.RADIO_DIR
        radio.mkdir(parents=True)
        for i, name in enumerate(device_firmware.WIFI_FIRMWARE):
            (radio / name).write_bytes(bytes(range(i, i + 128)))
        (stage / "userland").mkdir()
        (stage / "userland/cdhashes.json").write_text(json.dumps(["ab" * 20]))
        mods = {k: struct.pack("<I16sI", 2, bytes([i]) * 16, 1) + bytes([i]) * 20 + b"\x02\0\0\0"
                for i, k in enumerate(assemble.TRUST, 1)}
        assemble._compose_components(mods, stage, install_id="-")
        shutil.copyfile(stage / "addon.bin", old_pay / "kernel.macho.gpuaddon")
        shutil.copyfile(stage / "trustcache", old_pay / "kernel.macho.trustcache")

        binary = self.base / "pad-update"
        bundle = build_pad_companion.build_self_contained_pad_update(binary)
        spec = assemble.BOARD["kernel"]["prelink"]
        with zipfile.ZipFile(io.BytesIO(bundle)) as zsrc, zipfile.ZipFile(binary, "w") as zdst:
            for item in zsrc.infolist():
                raw = zsrc.read(item)
                if item.filename == "board.toml":
                    raw = raw.replace(spec["kit_sha256"].encode(), digest.hexdigest().encode())
                    raw = raw.replace(spec["kernelcache_sha256"].encode(), hashlib.sha256(b"fixture-kc").hexdigest().encode())
                zdst.writestr(item, raw)

        cache = self.base / "cache"
        cache.mkdir()
        (cache / "kernelcache.decompressed").write_bytes(b"fixture-kc")

        rel_files = {p.name: p.read_bytes() for p in release.iterdir() if p.is_file()}
        server, thread, state = _start_flaky_release_server(
            rel_files, version="0.6.65-beta.2", fail_503_count=1, support_range=True
        )
        try:
            py_flags = ["-B", "-u"] if (os.name == "nt" and not Path("/usr/bin/openssl").is_file()) else ["-I", "-S", "-B", "-u"]
            proc = subprocess.run(
                [sys.executable, *py_flags, str(binary), "--yes",
                 "--esp-dir", str(esp), "--cache-dir", str(cache),
                 "--release-base", f"http://127.0.0.1:{server.server_port}",
                 "--version", "v0.6.65-beta.2"],
                cwd=self.base, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
                env={**os.environ, "no_proxy": "127.0.0.1", "PYTHONIOENCODING": "utf-8"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            detail_lines = [l for l in proc.stdout.splitlines() if l.startswith("PROGRESS_DETAIL ")]
            self.assertTrue(detail_lines)
            details = [dict(item.split("=", 1) for item in line.split()[1:]) for line in detail_lines]
            phases = list(dict.fromkeys(d["phase"] for d in details))
            self.assertEqual(phases, ["release", "download", "esp", "kernelcache", "verify_boot", "verify_kernel",
                                      "verify_userland", "prelink", "inherit", "compose", "backup", "switch",
                                      "verify_commit", "complete"])
            self.assertEqual(details[-1]["exact"], "100")
            self.assertTrue(any("retry=1" in l for l in detail_lines))
            self.assertEqual((current / "Payloads/kernel.macho").read_bytes(), wifi_kernel() + make_policy_anchor())
            self.assertEqual((esp / "EFI/PREV/UniXNU/Payloads/kernel.macho").read_bytes(), b"v0.6.65-beta.1")
            self.assertIn(b"OPD2404!", (current / "Payloads/kernel.macho.adt").read_bytes())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_verify_committed_boot_rejects_corrupted_payload(self):
        esp = self.base / "ESP-CORRUPT"
        cur = esp / "EFI/UniXNU/Payloads"
        prev = esp / "EFI/PREV/UniXNU/Payloads"
        cur.mkdir(parents=True)
        prev.mkdir(parents=True)
        cfg = b"[boot]\ndefault = 'x'\n"
        (esp / "EFI/UniXNU/unixnu.toml").write_bytes(cfg)
        hashes = {}
        for name in ("kernel.macho", "kernel.macho.adt", "kernel.macho.gpuaddon", "kernel.macho.trustcache", "kernel.macho.vroot"):
            (cur / name).write_bytes(b"ok-" + name.encode())
            (prev / name).write_bytes(b"old-" + name.encode())
            hashes[name] = hashlib.sha256(b"ok-" + name.encode()).hexdigest()
        ota._verify_committed_boot(esp, hashes, cfg)
        (cur / "kernel.macho").write_bytes(b"corrupted")
        with self.assertRaisesRegex(ValueError, "摘要不匹配"):
            ota._verify_committed_boot(esp, hashes, cfg)

    def test_publish_boot_rolls_back_on_verify_failure_preserving_previous(self):
        esp = self.base / "ESP-ROLLBACK"
        current = esp / "EFI/UniXNU"
        previous = esp / "EFI/PREV/UniXNU"
        candidate = esp / "candidate"
        (current / "Payloads").mkdir(parents=True)
        (previous / "Payloads").mkdir(parents=True)
        (candidate / "Payloads").mkdir(parents=True)
        (current / "Payloads/kernel.macho").write_bytes(b"stable-current")
        (previous / "Payloads/kernel.macho").write_bytes(b"stable-retired")
        (candidate / "Payloads/kernel.macho").write_bytes(b"corrupt-new")

        def fail_verify():
            raise ValueError("提交后载荷摘要不匹配: kernel.macho")

        with patch.object(ota, "_swap_dirs", return_value=False):
            with self.assertRaisesRegex(ValueError, "摘要不匹配"):
                ota._publish_boot(candidate, current, verify_fn=fail_verify)
        self.assertEqual((current / "Payloads/kernel.macho").read_bytes(), b"stable-current")
        self.assertEqual((previous / "Payloads/kernel.macho").read_bytes(), b"stable-retired")
        self.assertEqual((candidate / "Payloads/kernel.macho").read_bytes(), b"corrupt-new")

    def test_download_release_resumes_preallocated_parallel_chunks_across_calls(self):
        version = "0.6.65-beta.2"
        files, _ = _make_files(version)
        boot_name = prebuilt.ARCHIVE_NAMES["boot"]
        boot_data = files[boot_name]
        step = 128 << 10
        server, thread, state = _start_flaky_release_server(files, version=version, support_range=True)
        try:
            out_dir = self.base / "dl-cross-chunk"
            out_dir.mkdir()
            url = f"http://127.0.0.1:{server.server_port}/v{version}/{boot_name}"
            digest = hashlib.sha256(boot_data).hexdigest()
            # 模拟上一轮并发下载预分配了完整长度的 .partial 并完成了前 2 块后中断
            partial = out_dir / (boot_name + ".partial")
            buf = bytearray(len(boot_data))
            buf[: 2 * step] = boot_data[: 2 * step]
            partial.write_bytes(buf)
            meta = out_dir / (boot_name + ".partial.chunks.json")
            meta.write_text(json.dumps({
                "url": url, "total_size": len(boot_data), "step": step,
                "digest": digest, "done": [0, step],
            }), encoding="utf-8")

            prebuilt.download_release(
                out_dir,
                version=version,
                release_base=f"http://127.0.0.1:{server.server_port}",
                assets=["boot"],
                parallel_workers=3,
                parallel_chunk_bytes=step,
                parallel_min_bytes=256 << 10,
                max_retries=2,
                retry_base_delay=0.0,
            )
            self.assertEqual((out_dir / boot_name).read_bytes(), boot_data)
            self.assertFalse(meta.exists())
            requested_starts = sorted(start for name, start, _ in state["ranges"] if name == boot_name)
            self.assertNotIn(0, requested_starts)
            self.assertNotIn(step, requested_starts)
            self.assertIn(2 * step, requested_starts)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @unittest.skipUnless(CC, "缺少 C 编译器")
    def test_c_parse_detail_and_resume_curl_contracts(self):
        header = ROOT / "userland/pad-companion/PadGithubUpdateBackend.h"
        exe = self.base / "parse_detail"
        code = r'''
#include "PadGithubUpdateBackend.h"
#include <assert.h>
#include <string.h>
int main(void) {
    PadGithubDetail d;
    assert(PadGithubParseDetail(
        "PROGRESS_DETAIL phase=download version=0.6.65-beta.2 file=boot.tar.zst "
        "done=1024 total=4096 resumed=512 bps=2048 retry=2 max_retry=8 exact=12 "
        "msg=%E7%BD%91%E7%BB%9C%20%E9%87%8D%E8%AF%95%3D1%25\r\n", &d));
    assert(!strcmp(d.phase, "download"));
    assert(!strcmp(d.version, "0.6.65-beta.2"));
    assert(!strcmp(d.file, "boot.tar.zst"));
    assert(d.done_bytes == 1024 && d.total_bytes == 4096 && d.resumed_bytes == 512 && d.bps == 2048);
    assert(d.retry == 2 && d.max_retry == 8 && d.exact_percent == 12);
    assert(strstr(d.msg, "1%") != NULL);
    assert(!PadGithubParseDetail("PROGRESS 10 download", &d));
    return 0;
}
'''
        subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{header.parent}", "-x", "c", "-", "-o", str(exe)],
                       input=code, text=True, check=True)
        subprocess.run([str(exe)], check=True)

        hdr_text = header.read_text(encoding="utf-8")
        for token in ('"-C", "-"', "PAD_GH_PKG_PARTIAL", "padGhDetectSystemProxy", "PadGhCancelled", "unlink(pkg)"):
            self.assertIn(token, hdr_text)

    @unittest.skipUnless(CC and sys.platform.startswith("linux"), "需要 Linux 本地套接字与 C 编译器")
    def test_boot_switch_detail_roundtrip(self):
        """通过套接字执行原始服务端分发逻辑，替换设备访问和电源操作。"""
        daemon = (ROOT / "userland/boot-switch/boot-switch.c").read_text(encoding="utf-8")

        def part(start, stop):
            return daemon[daemon.index(start):daemon.index(stop, daemon.index(start))]

        source = r'''
#define _GNU_SOURCE
#include <assert.h>
#include <ctype.h>
#include <pthread.h>
#include <sys/socket.h>
#include <syslog.h>
#include "userland/pad-companion/PadGithubUpdateBackend.h"
#include "boot/stage0/handoff.h"
#ifndef OTA_INSTALL_LOCK_PATH
#define OTA_INSTALL_LOCK_PATH "/nonexistent/opd2404-test-install.lock"
#endif
static int gate = 1;
static int authorized(int fd) { (void)fd; return gate; }
static int next_target(unsigned id) { (void)id; return 0; }
static int start_ota_job(const char *v, int pre) { (void)v; (void)pre; return 0; }
static uint64_t clock_gettime_nsec_np(int id) { (void)id; return 0; }
static int sysctlbyname(const char *name, void *data, size_t *len, void *val, size_t size) {
    (void)val; (void)size;
    const char *text = strstr(name, "boot_next") ? "android" : "guard=ok";
    if (*len <= strlen(text)) return -1;
    strcpy(data, text);
    return 0;
}
#define fork() (-1)
#define restart_helper(x) ((void)(x))
''' + part("static const char *const targets", "#ifdef __APPLE__") + part(
            "static int write_all", "#define AGENT_CAPACITY"
        ) + part("static pthread_mutex_t g_ota_lock", "typedef struct {") + part(
            "static void serve_client", "static int run_tool_capture"
        ) + r'''
static void query(const char *command, const char *prefix) {
    int fd[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, fd) == 0);
    assert(!write_all(fd[0], command, strlen(command)));
    serve_client(fd[1]);
    close(fd[1]);
    char result[2048] = {0};
    assert(read(fd[0], result, sizeof(result) - 1) > 0);
    assert(!strncmp(result, prefix, strlen(prefix)));
    if (!strcmp(command, "ota-detail\n")) fputs(result + 3, stdout);
    close(fd[0]);
}
int main(void) {
    (void)g_ota_version;
    (void)g_ota_child_pid;
    (void)ota_external_install_lock_held;
    gate = 0;
    query("shutdown\n", "ERR unauthorized");
    gate = 1;
    query("status\n", "OK next=android guard=ok\n");
    query("set-next none\n", "OK\n");
    query("restart macos\n", "OK\n");
    query("restart android\n", "OK\n");
    query("restart menu\n", "OK\n");
    query("restart fastboot\n", "OK\n");
    query("shutdown\n", "OK\n");
    query("restart none\n", "ERR");
    g_ota_state = 1;
    query("shutdown\n", "ERR updating");
    query("restart android\n", "ERR updating");
    PadGhRunOpts opts = {.progress=ota_progress_cb, .detail=ota_detail_cb, .commit_gate=ota_commit_gate};
    bool commit = false, cancelled = false;
    padGhProcessLine("PROGRESS 4 download", &opts, &commit, &cancelled, -1);
    padGhProcessLine("PROGRESS_DETAIL phase=download file=boot.tar.zst version=0.6.65 "
                     "done=512 total=2048 resumed=128 bps=600 retry=2 max_retry=8 exact=11 msg=重试%20%22A%22",
                     &opts, &commit, &cancelled, -1);
    query("ota-detail\n", "OK {");
    query("ota-cancel\n", "OK\n");
    padGhProcessLine("PROGRESS 90 backup", &opts, &commit, &cancelled, -1);
    assert(cancelled && !commit);
    cancelled = false;
    g_ota_cancel_req = 0;
    padGhProcessLine("PROGRESS 90 backup", &opts, &commit, &cancelled, -1);
    assert(!cancelled && commit);
    query("ota-cancel\n", "ERR committing");
    query("ota-detail\n", "OK {");
    return 0;
}
'''
        exe = self.base / "daemon-test"
        subprocess.run([CC, "-std=c11", "-O2", "-Werror", "-Wall", "-Wextra", "-pthread",
                        "-I", str(ROOT), "-x", "c", "-", "-o", str(exe)],
                       input=source, text=True, check=True)
        output = subprocess.check_output([exe], text=True, timeout=10)
        download, commit = [json.loads(line) for line in output.splitlines()]
        expected = dict(state="running", percent=11, exact_percent=11, stage="download",
                        version="0.6.65", file="boot.tar.zst", done=512, total=2048, resumed=128,
                        bps=600, retry=2, max_retry=8, msg='重试 "A"')
        self.assertEqual({key: download[key] for key in expected}, expected)
        self.assertEqual((commit["stage"], commit["percent"]), ("backup", 90))
        self.assertEqual((commit["retry"], commit["bps"], commit["file"]), (0, 0, ""))

    def test_update_window_and_panel_linkage_contracts(self):
        win_path = ROOT / "userland/pad-companion/CaihongUpdateWindow.h"
        raw = win_path.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        text = raw.decode("utf-8")
        for token in (
            "SPDX-License-Identifier: BSD-2-Clause-Patent",
            "CaihongUpdateWindowController",
            "CaihongUpdateWindowDelegate",
            "安装进度看板",
            "继续重试（断点续传）",
            "立即重启生效",
            "取消更新",
            "隐藏到状态栏",
            "回读校验新系统载荷",
        ):
            self.assertIn(token, text)

        bootd = (ROOT / "userland/boot-switch/boot-switch.c").read_text(encoding="utf-8")
        for token in ('"ota-detail"', '"ota-cancel"', "PadGithubRunUpdateForChannelEx", "json_escape"):
            self.assertIn(token, bootd)

        comp = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        for token in ('#import "CaihongUpdateWindow.h"', "CaihongUpdateWindowDelegate", "ota-detail", "ota-cancel", "popoverShowUpdateWindow"):
            self.assertIn(token, comp)


if __name__ == "__main__":
    unittest.main()
