# SPDX-License-Identifier: BSD-2-Clause-Patent
"""可选用户态组件端到端发布审计与 pad-torch 真实 POSIX 信号清理集成测试。"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib

from installer import assemble, prebuilt
from scripts import (
    build_pad_boot_switch as switch,
    build_pad_companion as companion,
    build_pad_osk as osk,
    build_pad_powerd as powerd,
    build_pad_release as release,
    build_pad_rotated as rotated,
    build_pad_torch as torch,
    build_pad_wifi_service as wifi_svc,
    stage_pad_dualmode as stage,
)
from tests.synthetic_fixtures import make_supplicant
from tests.test_osk_and_bare_tablet_seed import signed_package

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")

MOCK_SYSCTL_STUB = r'''
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int mock_torch_sysctlbyname(const char *name, void *oldp, size_t *oldlenp,
                            void *newp, size_t newlen) {
    if (!name || strcmp(name, "hw.opd2404_torch") != 0) {
        errno = ENOENT;
        return -1;
    }
    const char *path = getenv("MOCK_TORCH_STATE");
    if (!path || !*path) {
        errno = ENODEV;
        return -1;
    }
    if (oldp && oldlenp) {
        if (*oldlenp < sizeof(int)) {
            errno = ENOMEM;
            return -1;
        }
        int cur = 0;
        FILE *f = fopen(path, "r");
        if (f) {
            if (fscanf(f, "%d", &cur) != 1) cur = 0;
            fclose(f);
        }
        memcpy(oldp, &cur, sizeof(int));
        *oldlenp = sizeof(int);
    }
    if (newp) {
        if (newlen != sizeof(int)) {
            errno = EINVAL;
            return -1;
        }
        int val = 0;
        memcpy(&val, newp, sizeof(int));
        if (val < 0 || val > 100) {
            errno = EINVAL;
            return -1;
        }
        FILE *f = fopen(path, "w");
        if (!f) return -1;
        fprintf(f, "%d\n", val);
        fflush(f);
        fclose(f);
    }
    return 0;
}
'''


def _build_signed_dir(module, out_dir):
    if module in (switch, companion, osk, wifi_svc):
        return signed_package(module, out_dir)
    from tests.test_touch_wizard_and_companion import signed_fixture
    with patch.object(switch, "IDENT", module.IDENT):
        data, cdhash = signed_fixture()

    def tool(cmd, *, env, check):
        if Path(cmd[0]).name == "ldid-metal":
            Path(cmd[-1]).write_bytes(data)

    with patch.object(sys, "argv", ["build", "--output", str(out_dir)]), \
            patch.object(subprocess, "run", tool), patch("builtins.print"):
        module.main()
    return cdhash


class OptionalUserlandE2ETests(unittest.TestCase):
    @unittest.skipUnless(CC and os.name == "posix", "需要 POSIX 环境与 C 编译器")
    def test_pad_torch_real_process_timer_and_signal_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            stub = work / "mock_sysctl.c"
            exe = work / "pad-torch-test"
            state = work / "torch_state.txt"
            stub.write_text(MOCK_SYSCTL_STUB, encoding="utf-8")

            subprocess.run(
                [
                    CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-D_POSIX_C_SOURCE=200809L",
                    "-DPAD_TORCH_SYSCTLBYNAME=mock_torch_sysctlbyname",
                    f"-I{ROOT / 'userland/torch'}",
                    str(ROOT / "userland/torch/pad-torch.c"),
                    str(stub),
                    "-o", str(exe),
                ],
                check=True,
            )

            env = dict(os.environ, MOCK_TORCH_STATE=str(state), OPD2404_TORCH_STATE_DIR=str(work))

            # 1. 基础 on / status / toggle / off
            subprocess.run([str(exe), "on", "75"], env=env, check=True, stdout=subprocess.PIPE)
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "75")
            st_out = subprocess.run([str(exe), "status"], env=env, check=True, stdout=subprocess.PIPE, text=True).stdout
            self.assertIn("75%", st_out)
            subprocess.run([str(exe), "toggle"], env=env, check=True, stdout=subprocess.PIPE)
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "0")
            subprocess.run([str(exe), "toggle", "40"], env=env, check=True, stdout=subprocess.PIPE)
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "40")
            subprocess.run([str(exe), "off"], env=env, check=True, stdout=subprocess.PIPE)
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "0")

            # 2. 1 秒自动定时到期后归零熄灯（校验真实耗时与超时上限）
            t0 = time.monotonic()
            subprocess.run([str(exe), "on", "60", "1"], env=env, check=True, stdout=subprocess.PIPE, timeout=5.0)
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.8)
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "0")

            # 3. 定时中收到 SIGINT / SIGTERM 立即唤醒并安全归零熄灯（带 try/finally 回收兜底）
            for sig in (signal.SIGINT, signal.SIGTERM):
                proc = subprocess.Popen([str(exe), "on", "80", "30"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if state.exists() and state.read_text(encoding="utf-8").strip() == "80":
                            break
                        time.sleep(0.05)
                    self.assertEqual(state.read_text(encoding="utf-8").strip(), "80")
                    proc.send_signal(sig)
                    rc = proc.wait(timeout=3.0)
                    self.assertEqual(rc, 0)
                    self.assertEqual(state.read_text(encoding="utf-8").strip(), "0")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

            # 4. 提前关闭 stdout 读取端（SIGPIPE 场景）依然安全走完倒计时并归零
            r_fd, w_fd = os.pipe()
            os.close(r_fd)
            t1 = time.monotonic()
            try:
                proc = subprocess.Popen([str(exe), "on", "55", "1"], env=env, stdout=w_fd, stderr=subprocess.PIPE)
            finally:
                os.close(w_fd)
            try:
                rc = proc.wait(timeout=5.0)
                self.assertEqual(rc, 0)
                self.assertGreaterEqual(time.monotonic() - t1, 0.8)
                self.assertEqual(state.read_text(encoding="utf-8").strip(), "0")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                if proc.stderr:
                    proc.stderr.close()

    def test_optional_components_e2e_stage_audit_compose_and_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addon_src = root / "addon-src"
            supplicant_hash = make_supplicant(addon_src)
            old_app = addon_src / "Applications/PadCompanion.app/Contents/MacOS"
            old_app.mkdir(parents=True)
            (old_app / "PadCompanion").write_bytes(b"legacy")
            (addon_src / companion.PLIST).parent.mkdir(parents=True)
            (addon_src / companion.PLIST).write_bytes(b"legacy")
            from tests.synthetic_fixtures import make_baa_compat_libs, make_gpu_bundle
            gpu_hash = make_gpu_bundle(addon_src)
            baa_hashes = make_baa_compat_libs(addon_src)
            cdhashes_in = root / "cdhashes-in.json"
            cdhashes_in.write_text(json.dumps([supplicant_hash, gpu_hash, *baa_hashes]), encoding="utf-8")

            pkg_dirs = {}
            pkg_hashes = {}
            for name, mod in (
                ("boot-switch", switch),
                ("pad-companion", companion),
                ("pad-osk", osk),
                ("wifi-service", wifi_svc),
                ("pad-powerd", powerd),
                ("pad-torch", torch),
                ("pad-rotated", rotated),
            ):
                pkg_dirs[name] = root / "built" / name
                pkg_hashes[name] = _build_signed_dir(mod, pkg_dirs[name])

            # 1. 完整暂存 4 个必需组件 + 3 个可选组件并打包用户态归档
            staged_userland = root / "staged-userland"
            release._stage_userland(
                staged_userland, addon_src, cdhashes_in,
                pkg_dirs["boot-switch"], pkg_dirs["pad-companion"],
                pkg_dirs["pad-osk"], pkg_dirs["wifi-service"],
                powerd=pkg_dirs["pad-powerd"],
                torch=pkg_dirs["pad-torch"],
                rotated=pkg_dirs["pad-rotated"],
            )
            archive = root / "caihong-prebuilt-userland.tar.zst"
            prebuilt.pack_archive(staged_userland, archive, kind="userland")

            # 2. 正向发布审计通过
            release._audit_userland_archive(archive, require_all_packages=True)

            # 3. 端到端 _compose_components 确认 3 个可选组件均进入 addon.bin 与 trustcache
            unpack_stage = root / "unpack-stage"
            prebuilt.extract_archive(archive, unpack_stage / "userland", kind="userland")
            self.assertFalse((unpack_stage / "userland/addon" / companion.PLIST).exists())
            self.assertFalse(list(unpack_stage.rglob("PadCompanion.app")))
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, base), unpack_stage)
            # 解析 NGPUADD2 归档校验条目路径、权限与解压载荷完整性
            addon = (unpack_stage / "addon.bin").read_bytes()
            magic, n_entries, _, total_len = struct.unpack_from("<8sIIQ", addon, 0)
            self.assertEqual(magic, b"NGPUADD2")
            self.assertEqual(total_len, len(addon))
            parsed = {}
            pos = 24
            for _ in range(n_entries):
                nlen, mode, orig_len, comp_len = struct.unpack_from("<IIQQ", addon, pos)
                pos += 24
                ename = addon[pos:pos + nlen - 1].decode("utf-8")
                pos += nlen + (-nlen % 8)
                body = zlib.decompress(addon[pos:pos + comp_len])
                self.assertEqual(len(body), orig_len)
                pos += comp_len + (-comp_len % 8)
                parsed[ename] = (mode, body)
            self.assertEqual(pos, total_len)

            for expected_entry, expected_mode in (
                ("bin/pad-companion", 0o755),
                (companion.PLIST, 0o644),
                ("bin/pad-powerd", 0o755),
                ("Library/LaunchDaemons/org.opd2404.powerd.plist", 0o644),
                ("bin/pad-torch", 0o755),
                ("bin/pad-rotated", 0o755),
                ("Library/LaunchAgents/org.opd2404.rotated.plist", 0o644),
            ):
                self.assertIn(expected_entry, parsed)
                self.assertEqual(parsed[expected_entry][0], expected_mode)
                self.assertGreater(len(parsed[expected_entry][1]), 0)

            cache = (unpack_stage / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            trust_hashes = {cache[i:i + 20].hex() for i in range(offset + 24, len(cache), 24)}
            for name in ("pad-companion", "pad-powerd", "pad-torch", "pad-rotated"):
                self.assertIn(pkg_hashes[name].lower(), trust_hashes)
            self.assertFalse(any(stage.is_legacy_companion_path(name) for name in parsed))

            listed = unpack_stage / "userland/cdhashes.json"
            hashes = json.loads(listed.read_bytes())
            hashes.remove(pkg_hashes["pad-companion"])
            listed.write_text(json.dumps(hashes), encoding="utf-8")
            with self.assertRaisesRegex(prebuilt.ComplianceError, "pad-companion"):
                prebuilt.require_board_userland(unpack_stage / "userland")

            # 4. 反向拦截 A：从 cdhashes.json 移除 pad-rotated 后发布审计必须拒绝
            bad_userland = root / "bad-userland"
            shutil.copytree(staged_userland, bad_userland)
            hashes = json.loads((bad_userland / "cdhashes.json").read_text(encoding="utf-8"))
            hashes = [h for h in hashes if h.lower() != pkg_hashes["pad-rotated"].lower()]
            (bad_userland / "cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
            bad_archive = root / "bad-userland.tar.zst"
            prebuilt.pack_archive(bad_userland, bad_archive, kind="userland")
            with self.assertRaises(prebuilt.ComplianceError):
                release._audit_userland_archive(bad_archive, require_all_packages=True)

            # 5. 反向拦截 B：report.json 夹带未声明的额外文件必须被 _stage_signed 拒绝（Codex-M3-05）
            extra_torch = root / "extra-torch"
            shutil.copytree(pkg_dirs["pad-torch"], extra_torch)
            extra_file = extra_torch / "etc/extra.txt"
            extra_file.parent.mkdir(parents=True, exist_ok=True)
            extra_file.write_bytes(b"unexpected")
            rep_path = extra_torch / "report.json"
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            rep["files"]["etc/extra.txt"] = hashlib.sha256(b"unexpected").hexdigest()
            rep_path.write_text(json.dumps(rep), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "文件清单与组件定义不匹配"):
                stage.stage_torch_into_addon({}, [], extra_torch, required=True)


if __name__ == "__main__":
    unittest.main()
