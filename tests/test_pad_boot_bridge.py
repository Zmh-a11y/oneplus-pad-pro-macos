# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run the board's EFI guard and diagnostic code on an in-memory block device."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "firmware/Platforms/OnePlus/caihongPkg/Library/PadBootBridgeLib"
CC = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")


def extract(text, start, end):
    pos = text.index(start)
    return text[pos:text.index(end, pos)]


class BootBridgeTests(unittest.TestCase):
    @unittest.skipUnless(CC, "requires a C11 compiler")
    def test_guard_io_faults_and_last_boot_display(self):
        bridge = (LIB / "PadBootBridge.c").read_text(encoding="utf-8")
        picker = (LIB / "PadUiPicker.c").read_text(encoding="utf-8")
        patch = (ROOT / "firmware/patches/darwinboot-opd2404-prev-slot.patch").read_text(encoding="utf-8")
        additions = "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+"))
        menu_patch = (ROOT / "firmware/patches/unixnu-opd2404-boot-guard.patch").read_text(encoding="utf-8")
        menu = "\n".join(line[1:] for line in menu_patch.splitlines() if line.startswith("+"))
        source = Path(__file__).with_name("pad_boot_bridge.c").read_text(encoding="utf-8")
        for mark, code in {
            "DISK": extract(bridge, "typedef struct {", "EFI_STATUS EFIAPI\nPadBootBridgeInit"),
            "SLOTS": extract(bridge, "STATIC BOOLEAN\nAllSlotsReadFailed", "BOOLEAN EFIAPI\nPadBootBridgeConsumeHandoff"),
            "GUARD": extract(bridge, "STATIC EFI_STATUS\nLoadGuardState", "VOID EFIAPI\nPadBootBridgeWatchdogKick"),
            "MENU": extract(bridge, "STATIC UINT32\nReadLastPhase", "#define SPMI_CORE"),
            "RENDER": extract(picker, "VOID EFIAPI\nPadUiPickerDrawNotice", "VOID EFIAPI\nPadUiPickerDrawStatus"),
            "ARGS": extract(additions, "  if (AsciiStrLen (Args->CommandLine)", "\n#endif"),
            "WAIT": extract(menu, "STATIC EFI_STATUS\nPadMenuWait", "\n}") + "\n}",
        }.items():
            source = source.replace("/* " + mark + " */", code)
        with tempfile.TemporaryDirectory() as tmp:
            c = Path(tmp) / "bridge.c"
            exe = Path(tmp) / "bridge.exe"
            c.write_text(source, encoding="utf-8")
            subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", ROOT,
                            c, "-o", exe], check=True, cwd=tmp)
            subprocess.run([exe], check=True, timeout=10, cwd=tmp)

    def test_main_menu_hooks(self):
        patch = (ROOT / "firmware/patches/unixnu-opd2404-boot-guard.patch").read_text(encoding="utf-8")
        self.assertIn("Decision.macos_attempts, Decision.last_phase", patch)
        self.assertIn("picker_boot_phase (PICKER_LANG_EN", patch)
        self.assertIn("PICKER_NOTICE_HANDOFF_FAILED", patch)
        self.assertIn("if (Timer == NULL)", patch)
        self.assertIn("gBS->Stall (TICK_MS * 1000)", patch)
        self.assertIn("Signaled == 0 && !KeyReady && !(HwKeys", patch)
        added = "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+"))
        self.assertEqual(added.count("gBS->WaitForEvent ("), 1)
        self.assertIn("PadMenuWait (EventCount, Events, &Signaled)", added)
        self.assertIn("IdleMs >= 60000 || EFI_ERROR (PadMenuWait (0, NULL, NULL))", added)
        self.assertIn("HwKeys && PadBootBridgePollKey (&Key)", added)
        self.assertIn("if (PadTimer != NULL)", added)
        loader = (ROOT / "firmware/patches/darwinboot-opd2404-prev-slot.patch").read_text(encoding="utf-8")
        self.assertIn("Args->Video[5] = pad_boot_video_depth (Video[3], Video[4], Video[5])", loader)


if __name__ == "__main__":
    unittest.main()
