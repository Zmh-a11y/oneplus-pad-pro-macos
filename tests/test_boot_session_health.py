# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Exercise the boot daemon and its read-only health query without a tablet."""
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "userland/boot-switch"
SH = shutil.which("sh")
CC = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
CL = shutil.which("cl")


@unittest.skipUnless(SH, "POSIX sh required")
class BootSessionTests(unittest.TestCase):
    def run_case(self, scenario, ok, expected):
        args = plistlib.loads((SRC / "org.opd2404.boot-healthy.plist").read_bytes())["ProgramArguments"]
        self.assertEqual(args[:2], ["/bin/sh", "-c"])
        script = args[2]
        # Keep the launchd policy intact. Replace system tools, file tests
        # and wall-clock sleeps. Limit failed-session loops in the simulation.
        for before, after in (
            ('[ -x /private/var/ngpu/bin/boot-switch ]', 'true'),
            ('[ -x /private/var/ngpu/bin/pad-update ]', 'true'),
            ('[ ! -e /private/etc/kcpassword ]', '[ "$scenario" != seeded ]'),
            ('[ -e "$prefs" ]', 'true'),
            ('/private/var/ngpu/bin/boot-switch', 'boot_switch'),
            ('/private/var/ngpu/bin/pad-update', 'migrate'),
            ('/usr/bin/stat', 'console_uid'),
            ('/usr/bin/pgrep', 'find_pid'),
            (' | /usr/bin/head -n 1', ''),
            ('/usr/bin/plutil', 'login_settings'),
            ('/bin/sleep', 'tick'),
            ('-lt 180', '-lt 10'),
        ):
            self.assertIn(before, script)
            script = script.replace(before, after)
        self.assertNotIn("/private/var/ngpu", script)
        with tempfile.TemporaryDirectory() as td:
            result = subprocess.run([SH, "-s", "--", scenario], input=SHELL_MOCK + script, cwd=td,
                                    capture_output=True, text=True, timeout=45)
            events = Path(td, "events").read_text().splitlines()
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertEqual(events, expected, result.stderr)
        return result.stderr

    def test_healthy_desktop_setup_login_and_previous_kernel(self):
        for mode in ("desktop", "setup", "manual", "legacy"):
            with self.subTest(mode=mode):
                log = self.run_case(mode, True, ["clear 5", "migrate 5"])
                self.assertIn("boot confirmed", log)
        self.run_case("cold", True, ["clear 11", "migrate 11"])

    def test_no_confirmation_before_desktop_or_during_io_failure(self):
        for mode in ("seeded", "auto", "brokenprefs", "no-uid", "dockonly", "no-loginwindow", "no-output", "io"):
            with self.subTest(mode=mode):
                log = self.run_case(mode, False, [])
                self.assertIn("attempts retained", log)

    def test_new_session_must_stabilize_before_clear(self):
        for mode in ("restart-window", "restart-finder", "restart-login"):
            with self.subTest(mode=mode):
                self.run_case(mode, True, ["clear 12", "migrate 12"])

    def test_clear_retries_recheck_the_session(self):
        self.run_case("busy", True, ["clear 5", "clear 7", "clear 9", "migrate 9"])
        self.run_case("refused", False, ["clear 5", "clear 7", "clear 9"])
        self.run_case("drop-after-busy", False, ["clear 5"])


SHELL_MOCK = r"""
scenario=$1
now=0
: > events
tick() { now=$((now+$1)); }
console_uid() {
    case "$scenario" in
        no-uid) echo "" ;;
        seeded|auto|manual|brokenprefs) echo 0 ;;
        *) echo 501 ;;
    esac
}
login_settings() {
    case "$1" in
        -lint) [ "$scenario" != brokenprefs ] ;;
        -extract) [ "$scenario" = auto ] ;;
    esac
}
find_pid() {
    if [ "$1" = -u ]; then [ "$2" = 501 ] || return 1; shift 2; fi
    [ "$1" = -x ] || return 1
    if [ "$scenario" = cold ]; then
        [ "$now" -ge 2 ] || return 1
        [ "$2" != Finder ] || [ "$now" -ge 4 ] || return 1
    fi
    case "$2" in
        WindowServer) pid=100; restart=restart-window ;;
        loginwindow) [ "$scenario" != no-loginwindow ] || return 1; pid=101; restart=restart-login ;;
        'Setup Assistant') [ "$scenario" = setup ] || return 1; pid=102; restart=no ;;
        Finder) [ "$scenario" != dockonly ] || return 1; pid=103; restart=restart-finder ;;
        Dock) pid=104; restart=no ;;
        *) return 1 ;;
    esac
    if [ "$restart" = "$scenario" ] && [ "$now" -ge 5 ]; then pid=$((pid+200)); fi
    echo "$pid"
}
boot_switch() {
    case "$1" in
        boot-health)
            case "$scenario" in
                legacy) echo legacy; return 0 ;;
                cold) [ "$now" -ge 6 ] || { echo waiting-for-scanout; return 1; }; echo ready ;;
                io) [ "$now" -lt 5 ] || { echo ufs-write-refused; return 1; } ;;
                drop-after-busy) [ "$now" -lt 7 ] || { echo storage-unready; return 1; } ;;
                no-output) echo waiting-for-scanout; return 1 ;;
            esac
            echo ready ;;
        clear-attempts)
            echo "clear $now" >> events
            case "$scenario" in
                busy) [ "$now" -ge 9 ] ;;
                refused|drop-after-busy) return 1 ;;
            esac ;;
        *) return 1 ;;
    esac
}
migrate() { [ "$1" = --migrate-esp-identity ] && echo "migrate $now" >> events; }
"""


class BootHealthProbeTests(unittest.TestCase):
    @unittest.skipUnless(CC or CL, "C compiler required")
    def test_actual_boot_switch_probe(self):
        code = (SRC / "boot-switch.c").read_text(encoding="utf-8")
        start = code.index("static int boot_health(")
        end = code.index("\n}", start) + 2
        # Format test input with the kernel's actual wire format, so a change
        # in its field names cannot silently disable confirmation.
        kernel = (ROOT / "package/PadUfsBootTrace.inc").read_text(encoding="utf-8")
        report = kernel[kernel.index("unsigned opd2404_boot_health_report("):]
        fields = re.search(r'snprintf\(out, cap, ((?:"[^"]*"\s*)+),', report)
        self.assertIsNotNone(fields)
        harness = C_MOCK.replace("/* QUERY */", code[start:end]).replace("/* FIELDS */", fields[1])
        with tempfile.TemporaryDirectory() as td:
            src = Path(td, "probe.c")
            src.write_text(harness, encoding="utf-8")
            if CC:
                cmd = [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", src, "-o", "probe.exe"]
            else:
                cmd = [CL, "/nologo", "/std:c11", "/D_CRT_SECURE_NO_WARNINGS", src]
            subprocess.run(cmd, cwd=td, check=True)
            subprocess.run([Path(td, "probe.exe")], cwd=td, check=True, timeout=10)


C_MOCK = r"""
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
static int unavailable, old_error;
static const char *snapshot, *legacy;
static int sysctlbyname(const char *name, void *out, size_t *length, void *write, size_t bytes) {
    assert(!write && !bytes);
    int current = !strcmp(name, "hw.opd2404_boot_health");
    assert(current || !strcmp(name, "hw.opd2404_ufs_reset"));
    errno = current ? unavailable : old_error;
    if (errno) return -1;
    const char *value = current ? snapshot : legacy;
    assert(strlen(value) < *length);
    memcpy(out, value, strlen(value) + 1);
    *length = strlen(value) + 1;
    return 0;
}
/* QUERY */
int main(void) {
    const char *reason;
    char data[192];
    snapshot = data;
    for (unsigned mask = 0; mask < 64; ++mask) {
        snprintf(data, sizeof(data), /* FIELDS */, 4u, 23u, 1u, !(mask & 1), !!(mask & 2),
                 !!(mask & 4), (mask & 8) ? 131u : 2u, !!(mask & 16),
                 (mask & 32) ? 4294967296ULL : 0ULL);
        assert(boot_health(&reason) == (!(mask & 15) && !!(mask & 48)));
    }
    snapshot = "phase=2 frames=14";
    assert(!boot_health(&reason));
    unavailable = EIO;
    assert(!boot_health(&reason));
    unavailable = ENOENT;
    legacy = "OPD2404 UFS reset: cache_lost=1";
    assert(!boot_health(&reason));
    legacy = "OPD2404 UFS reset: cache_lost=0";
    assert(boot_health(&reason) && !strcmp(reason, "legacy"));
    unavailable = ENODEV;
    old_error = ENOENT;
    assert(boot_health(&reason));
    old_error = EIO;
    assert(!boot_health(&reason));
    return 0;
}
"""
