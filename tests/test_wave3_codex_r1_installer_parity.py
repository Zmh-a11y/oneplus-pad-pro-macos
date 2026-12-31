# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 3 Codex R1 刷机事务锁、防误重启、只读预览隔离、FDT 保留区校验与 WSL2 worktree 兼容测试。"""

import io
import json
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from installer import boot_slot, tablet_setup, usb_transport
from scripts import pad_install, prepare_pad_firmware

ROOT = Path(__file__).resolve().parents[1]


class CodexR1InstallerParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)

    def test_r1_01_install_pending_lock_blocks_restart_and_init_watchdog(self):
        with patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"):
            boot_slot.check_restart(self.run_dir)
            boot_slot.set_install_pending("action=install slot=a", root=self.run_dir)
            self.assertTrue(boot_slot.has_install_pending(root=self.run_dir))
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                boot_slot.check_restart(self.run_dir)
            boot_slot.clear_install_pending(root=self.run_dir)
            self.assertFalse(boot_slot.has_install_pending(root=self.run_dir))
            boot_slot.check_restart(self.run_dir)

        init_text = (ROOT / "boot/installer/init").read_text(encoding="utf-8")
        self.assertIn("/run/caihong/install-pending", init_text)

    def test_r1_01_tablet_runtime_info_exposes_structured_recovery_state(self):
        rt = tablet_setup.TabletRuntime()
        rt.disk = MagicMock()
        rt.disk.query.return_value = {"serial": "TEST1", "model": "OPD2404"}
        with patch.object(tablet_setup, "RUN", self.run_dir), \
                patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"):
            boot_slot.set_install_pending("in-progress", root=self.run_dir)
            info = rt.info()
            self.assertTrue(info["install_pending"])
            self.assertTrue(info["reboot_blocked"])
            self.assertEqual(info["disk_lock"], "readonly")
            boot_slot.clear_install_pending(root=self.run_dir)
            info2 = rt.info()
            self.assertFalse(info2["install_pending"])
            self.assertFalse(info2["reboot_blocked"])

    def test_r1_02_pad_install_forbids_auto_reboot_and_hides_force_reboot_hint_on_hold(self):
        # Verify host exception cleanup checks structured tablet info and refuses auto-reboot under hold
        src = (ROOT / "scripts/pad_install.py").read_text(encoding="utf-8")
        self.assertIn("post_info.get(\"install_pending\")", src)
        self.assertIn("post_info.get(\"rollback_pending\")", src)
        self.assertIn("post_info.get(\"reboot_blocked\")", src)
        self.assertIn("已禁止自动重启", src)

    def test_r1_04_dry_run_preflight_never_recovers_idle_ram_installer(self):
        args = SimpleNamespace(serial=None, dry_run=True, action="install")
        empty_proc = SimpleNamespace(stdout="List of devices attached\n\n", stderr="")
        with patch.object(pad_install, "_try_recover_idle_ram_installer") as recover_mock, \
                patch.object(pad_install.subprocess, "run", return_value=empty_proc):
            with self.assertRaisesRegex(ValueError, "请连接一台平板|请允许 USB 调试"):
                pad_install.preflight_bootstrap(args)
            recover_mock.assert_not_called()

    def test_r1_05_win_install_ps1_gates_usb_driver_on_non_dry_run_action(self):
        ps1 = (ROOT / "scripts/win_install.ps1").read_text(encoding="utf-8")

        def _extract_brace_block(text: str, open_brace_idx: int) -> tuple[int, int]:
            depth = 0
            in_sq = False
            in_dq = False
            i = open_brace_idx
            while i < len(text):
                ch = text[i]
                if in_sq:
                    if ch == "'":
                        if i + 1 < len(text) and text[i + 1] == "'":
                            i += 2
                            continue
                        in_sq = False
                elif in_dq:
                    if ch == "`" and i + 1 < len(text):
                        i += 2
                        continue
                    if ch == '"':
                        in_dq = False
                else:
                    if ch == "'":
                        in_sq = True
                    elif ch == '"':
                        in_dq = True
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            return open_brace_idx, i
                i += 1
            raise AssertionError("未找到匹配的闭合花括号")

        # 1. 定位并剥离 function Ensure-WindowsUsbDriver 定义体，避免将函数定义误计为调用点
        fn_match = re.search(r"(?m)^\s*function\s+Ensure-WindowsUsbDriver\b[^{]*\{", ps1)
        self.assertIsNotNone(fn_match, "未找到 Ensure-WindowsUsbDriver 函数定义")
        fn_start = fn_match.start()
        _, fn_end = _extract_brace_block(ps1, fn_match.end() - 1)

        # 2. 精确提取门禁 if 块作用域：if ($Action -in @(...) -and -not $DryRun) { ... }
        gate_match = re.search(
            r'if\s*\(\s*\$Action\s+-in\s+@\("install",\s*"upgrade",\s*"reinstall",\s*"restore"\)\s+-and\s+-not\s+\$DryRun\s*\)\s*\{',
            ps1,
        )
        self.assertIsNotNone(gate_match, "未找到 Action + 非 DryRun 门禁条件块")
        gate_open, gate_close = _extract_brace_block(ps1, gate_match.end() - 1)
        gate_body = ps1[gate_open + 1:gate_close]
        self.assertRegex(gate_body, r"\bEnsure-WindowsUsbDriver\b")

        # 3. 断言脚本中除函数定义外，Ensure-WindowsUsbDriver 仅且全部在该门禁块内部被调用
        call_positions = [
            m.start()
            for m in re.finditer(r"(?m)^[^#\n]*\bEnsure-WindowsUsbDriver\b", ps1)
            if not (fn_start <= m.start() <= fn_end)
        ]
        self.assertEqual(len(call_positions), 1, f"期望仅 1 处受门禁保护的调用，实际找到 {len(call_positions)} 处")
        self.assertTrue(
            gate_open < call_positions[0] < gate_close,
            "Ensure-WindowsUsbDriver 调用点未严格包含在非 DryRun Action 门禁代码块内部",
        )

    def test_r1_12_probe_reset_dxe_validates_all_fdt_reserved_regions(self):
        dxe = (
            ROOT / "firmware/Platforms/OnePlus/caihongPkg/Drivers/PadProbeResetDxe/PadProbeResetDxe.c"
        ).read_text(encoding="utf-8")
        self.assertIn("invalid reserve map count", dxe)
        self.assertIn("failed reading reserve map entry", dxe)
        self.assertIn("unsupported /reserved-memory cell widths", dxe)
        self.assertIn('AsciiStrnCmp (StatusProp, "disabled", 8) == 0', dxe)
        self.assertIn("(PropLen % StrideBytes) != 0", dxe)

    def test_wsl2_worktree_git_env_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_root = base / "wt"
            fake_root.mkdir()
            real_git_dir = base / "repo.git" / "worktrees" / "wt"
            real_git_dir.mkdir(parents=True)

            # 1) 真实构造 Windows 风格 worktree .git 指针文件，实测盘符与反斜杠转换到 /mnt/<drive>/...
            win_gitdir = r"D:\Dev\oneplus-pad-pro-macos\.git\worktrees\wt"
            expected_wsl = "/mnt/d/Dev/oneplus-pad-pro-macos/.git/worktrees/wt"
            (fake_root / ".git").write_text(f"gitdir: {win_gitdir}\n", encoding="utf-8")

            real_path_cls = prepare_pad_firmware.Path

            class _MappedMntPath:
                def __init__(self, raw: str):
                    self._raw = str(raw)
                    self._real = real_git_dir if self._raw == expected_wsl else real_path_cls(self._raw)

                def exists(self) -> bool:
                    return self._real.exists()

                def __str__(self) -> str:
                    return self._raw

            clean_env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
            with patch.object(prepare_pad_firmware.os, "name", "posix"), \
                    patch.dict(prepare_pad_firmware.os.environ, clean_env, clear=True), \
                    patch.object(prepare_pad_firmware, "Path", side_effect=_MappedMntPath):
                env = prepare_pad_firmware._git_env_for_root(fake_root)
                self.assertEqual(env.get("GIT_DIR"), expected_wsl)
                self.assertEqual(env.get("GIT_WORK_TREE"), str(fake_root))

                # 2) 当目标目录真实不存在时，不得错误注入 GIT_DIR
                real_git_dir.rmdir()
                env_missing = prepare_pad_firmware._git_env_for_root(fake_root)
                self.assertNotIn("GIT_DIR", env_missing)
                self.assertNotIn("GIT_WORK_TREE", env_missing)

                # 3) 若调用环境已显式设置 GIT_DIR，则保留原值不覆写
                real_git_dir.mkdir(parents=True)
                with patch.dict(prepare_pad_firmware.os.environ, {"GIT_DIR": "/custom/git"}, clear=True):
                    env_explicit = prepare_pad_firmware._git_env_for_root(fake_root)
                    self.assertEqual(env_explicit.get("GIT_DIR"), "/custom/git")
                    self.assertNotIn("GIT_WORK_TREE", env_explicit)

        if os.name == "posix":
            # Calling verify_patches() natively in WSL2 without explicit GIT_DIR must succeed
            prepare_pad_firmware.verify_patches()


if __name__ == "__main__":
    unittest.main()
