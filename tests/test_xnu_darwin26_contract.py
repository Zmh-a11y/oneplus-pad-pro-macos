# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2404 patch contracts. Set OPD2404_XNU_TREE to also check a fully patched XNU tree."""

import os
from pathlib import Path
import re
import unittest

from tests.test_wave1_kernel_guards import _verify_unified_diff_hunks


ROOT = Path(__file__).resolve().parents[1]
PATCHES = ROOT / "patches/xnu"
APP = "opd2404-macos27-app-compat.patch"
SYSCALLS = "opd2404-darwin26-syscalls.patch"
AIO = "opd2404-darwin26-aio-vectors.patch"
VOLFS = "opd2404-volfs-union.patch"
VM = "opd2404-vm-random-alignment.patch"
EDGE_PIPE = "upstream-darwin26-pipe2-retval.patch"


def series(name):
    lines = (PATCHES / name).read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def postimage(name):
    """Read hunk context and additions, excluding patch descriptions and deleted code."""
    text = (PATCHES / name).read_text(encoding="utf-8")
    lines = text.partition("\n@@ ")[2].splitlines()[1:]
    return "\n".join(line[1:] for line in lines
                     if line.startswith((" ", "+")) and not line.startswith("+++ "))


def function(source, name):
    start = source.index("\n" + name + "(")
    return source[start:source.index("\n}", start)]


class Darwin26PatchTests(unittest.TestCase):
    def test_series_and_hunks(self):
        main, edge = series("series"), series("edge-series")
        self.assertEqual(len(main + edge), len(set(main + edge)))
        self.assertLess(main.index(SYSCALLS), main.index(AIO))
        for name in (SYSCALLS, AIO, VOLFS, VM):
            self.assertLess(main.index(APP), main.index(name))
        self.assertIn("opd2404-builtin-boot-args.patch", edge)
        self.assertIn("opd2404-strip-dev-ubsan.patch", edge)
        for name in main + edge:
            _verify_unified_diff_hunks(PATCHES / name)

    def test_pipe2_returns_through_pipe_common_in_both_profiles(self):
        body = function(postimage(SYSCALLS), "pipe2")
        self.assertIn("~(O_CLOEXEC | O_CLOFORK | O_NONBLOCK)", body)
        self.assertIn("return EINVAL;", body)
        self.assertIn("return pipe_common(p, uap->flags, retval);", body)
        self.assertNotIn("copyout(", body)
        self.assertNotIn("uap->fildes", body)

    def test_vector_aio_uses_the_existing_queue_and_owns_the_vector(self):
        src = postimage(AIO)
        for name, op in (("aio_readv", "AIO_READ"), ("aio_writev", "AIO_WRITE")):
            body = function(src, name)
            self.assertIn(f"aio_queue_async_request(p, uap->aiocbp, {op} | AIO_VECTOR)", body)
            self.assertNotIn("ENOTSUP", body)
        self.assertIn("aio_prepare_vector(procp, entryp)", src)
        self.assertIn("copyin_user_iovec_array(", src)
        self.assertIn("aio_release_vector(entryp);\n\n\t/* remove our reference", src)
        self.assertIn("entryp->flags |= AIO_READ | AIO_VECTOR;", src)
        self.assertIn("entryp->flags |= AIO_WRITE | AIO_VECTOR;", src)

    def test_fcntl_has_one_clofork_implementation(self):
        stack = "\n".join(postimage(name) for name in series("series") + series("edge-series"))
        self.assertEqual(len(re.findall(r"(?m)^#define F_DUPFD_CLOFORK\s+115\b", stack)), 1)
        self.assertEqual(stack.count("case F_DUPFD_CLOFORK:"), 1)
        app = postimage(APP)
        self.assertIn("cmd == F_DUPFD_CLOFORK ? FP_CLOFORK", app)
        self.assertIn("(fp->fp_flags & FP_CLOFORK) ? FD_CLOFORK", app)
        self.assertIn("uap->arg & FD_CLOFORK", app)
        self.assertIn("else if (!fp->fp_guard_attrs)", app)
        for kind in ("KQUEUE", "NETPOLICY", "CHANNEL", "NEXUS"):
            self.assertIn(f"case DTYPE_{kind}:", app)

    def test_at_flags_do_not_conflate_at_and_fsopt(self):
        src = postimage(SYSCALLS)
        self.assertIn("~(AT_SYMLINK_NOFOLLOW | AT_SYMLINK_NOFOLLOW_ANY | AT_RESOLVE_BENEATH)", src)
        self.assertNotIn("uap->flag & AT_UNIQUE", src)
        self.assertRegex(src, r"options & FSOPT_RESOLVE_BENEATH\) \{\s+nd.ni_flag \|= NAMEI_RESOLVE_BENEATH;")
        self.assertIn("options & FSOPT_UNIQUE", src)

    def test_translocation_and_volfs_union(self):
        src = postimage(VOLFS)
        self.assertIn("!NULLFS || !CONFIG_VOLFS", src)
        self.assertIn("XNU_OWNER_UNION_SYSTEMOS && !CONFIG_UNION_MOUNTS", src)
        self.assertIn("error == ENOENT && (mp->mnt_flag & MNT_UNION)", src)
        self.assertIn("mp->mnt_vnodecovered != NULLVP", src)
        self.assertIn("lower != NULL && lower != mp", src)
        self.assertLess(src.index("vfs_busy(lower, LK_NOWAIT)"), src.index("vfs_unbusy(mp)"))
        self.assertRegex(src, r"vfs_unbusy\(mp\);\s+mp = lower;\s+goto unionget;")
        self.assertIn("OPD_APFSIOC_BULK_ACCESS_64", src)
        self.assertIn("fsctl_union_apfs_bulk_access", src)
        self.assertIn("union_dir_match", src)

    def test_random_placement_uses_native_mask_and_checked_bounds(self):
        src = postimage(VM)
        self.assertIn("mask |= VM_MAP_PAGE_MASK(map);", src)
        self.assertIn("(mask & (mask + 1)) != 0", src)
        self.assertIn("if (vm_map_store_find_space_random(map, range, size, mask, rsv) == KERN_SUCCESS)", src)
        self.assertIn("os_add_overflow(range.min_address, mask, &first)", src)
        self.assertIn("size > range.max_address - first", src)
        self.assertIn("early_random() % slots", src)
        self.assertIn("address < range.min_address", src)

    def test_persona_audit_token_zero_inits_and_checks_entitlement(self):
        app = postimage(APP)
        self.assertIn("struct kpersona_info kinfo = {0};", app)
        self.assertIn("IOTaskHasEntitlement(current_task(), PERSONA_MGMT_ENTITLEMENT)", app)


@unittest.skipUnless(os.environ.get("OPD2404_XNU_TREE"), "requires an applied XNU patch stack")
class Darwin26SourceTests(unittest.TestCase):
    """Check contracts supplied jointly by the architecture, OS and device series."""

    def source(self, path):
        return (Path(os.environ["OPD2404_XNU_TREE"]) / path).read_text(encoding="utf-8")

    def test_macos_profile_and_nullfs_registration(self):
        cfg = self.source("config/MASTER.arm64.bcm2837")
        for group, options in {
            "BSD_BASE": ("sysv_sem", "sysv_msg", "sysv_shm"),
            "NETWORKING": ("sendfile",),
            "FILESYS_BASE": ("nullfs", "config_volfs", "config_searchfs", "config_file_leases"),
        }.items():
            flags = re.search(rf"(?m)^#\s+{group}\s*=\s*\[([^\]]+)\]", cfg).group(1).split()
            for flag in options:
                self.assertEqual(flags.count(flag), 1, flag)
        conf = self.source("bsd/vfs/vfs_conf.c")
        self.assertRegex(conf, r'#if NULLFS\s+\{\s+\.vfc_vfsops = &nullfs_vfsops,\s+\.vfc_name = "nullfs",')
        self.assertIn("goto unionget;", function(self.source("bsd/vfs/vfs_lookup.c"), "vfs_getrealpath_with_vp"))

    def test_darwin26_table_and_vector_io(self):
        table = self.source("bsd/kern/syscalls.master")
        for num, name in {148: "pipe2", 149: "sys_dup3", 214: "fchflagsat", 215: "getumask",
                          246: "aio_readv", 247: "aio_writev", 249: "fsctlat", 352: "guarded_ftruncate_np"}.items():
            self.assertEqual(re.findall(rf"(?m)^{num}\s+\w+\s+ALL\s+\{{ int (\w+)\(", table), [name])
        aio = self.source("bsd/kern/kern_aio.c")
        for op in ("read", "write"):
            self.assertIn(f"AIO_{op.upper()} | AIO_VECTOR", function(aio, f"aio_{op}v"))
            worker = function(aio, f"do_aio_{op}")
            self.assertIn("aio_run_vector(entryp, fp,", worker)
            self.assertIn(f"fp_{op}v(", function(aio, "aio_run_vector"))
            self.assertIn(f"dofile{op}(", worker)
        self.assertIn("aio_release_vector(entryp);", function(aio, "aio_free_request"))
        self.assertIn("fp_isguarded(fp, GUARD_WRITE)", function(aio, "aio_validate"))
        desc = self.source("bsd/kern/kern_descrip.c")
        dup = function(desc, "sys_dup3")
        self.assertIn("~(O_CLOEXEC | O_CLOFORK)", dup)
        self.assertIn("uap->from == uap->to", dup)
        self.assertIn("fp_flags |= FP_CLOFORK", dup)
        self.assertIn("finishdup(p, p_cred, old, new, fp_flags, retval)", function(desc, "dup2_flags"))
        self.assertEqual(desc.count("case F_DUPFD_CLOFORK:"), 1)
        self.assertIn("(ofp->fp_flags & FP_CLOFORK) && !in_exec", desc)

    def test_pipe_pair_and_arm64_dispatch(self):
        pipe = self.source("bsd/kern/sys_pipe.c")
        self.assertEqual(pipe.count("\npipe2("), 1)
        self.assertIn("return pipe_common(p, uap->flags, retval);", function(pipe, "pipe2"))
        common = function(pipe, "pipe_common")
        self.assertIn("fp_flags |= FP_CLOFORK;", common)
        dispatch = self.source("bsd/dev/arm/systemcalls.c")
        for slot, fp in enumerate(("rf", "wf")):
            self.assertIn(f"falloc(p, &{fp}, &retval[{slot}])", common)
            self.assertIn(f"{fp}->fp_flags |= fp_flags;", common)
            self.assertIn(f"ss64->x[{slot}] = uthread->uu_rval[{slot}];", dispatch)

    def test_at_lookup_flags(self):
        vfs = self.source("bsd/vfs/vfs_syscalls.c")
        flags = function(vfs, "fchflagsat")
        self.assertNotIn("AT_UNIQUE", flags)
        self.assertIn("NAMEI_RESOLVE_BENEATH", flags)
        ctl = function(vfs, "fsctlat_internal")
        self.assertIn("FSOPT_UNIQUE", ctl)
        self.assertLess(ctl.index("NAMEI_RESOLVE_BENEATH"), ctl.index("nameiat(&nd, fd)"))

    def test_native_va_and_loader(self):
        board = self.source("pexpert/pexpert/arm64/BCM2837.h")
        self.assertRegex(board, r"#define __ARM_16K_PG__\s+1")
        self.assertRegex(board, r"#define HAS_ARM_INDEPENDENT_TNSZ\s+1")
        self.assertIn("0x00007FFFFE000000ULL", self.source("osfmk/mach/arm/vm_param.h"))
        self.assertIn("MACH_VM_MAX_GPU_CARVEOUT_ADDRESS - MACH_VM_MIN_GPU_CARVEOUT_ADDRESS",
                      self.source("osfmk/arm64/machine_routines.c"))
        loader = self.source("bsd/kern/mach_loader.c")
        self.assertIn("vm_map_pageshift = SIXTEENK_PAGE_SHIFT;", loader)
        for var in ("aslr_page_offset", "dyld_aslr_page_offset"):
            self.assertIn(f"{var} <<= vm_map_page_shift(map);", loader)
        self.assertIn("vm_map_round_page(slide + max_vm_addr, effective_page_mask)", loader)
        store = self.source("osfmk/vm/vm_map_store.c")
        self.assertIn("vm_map_store_find_space_random(map, range, size, mask, rsv)", store)

    def test_native_pac_and_signed_blocks(self):
        regs = self.source("osfmk/arm64/proc_reg.h")
        keys = re.search(r"(?m)^#define SCTLR_PAC_KEYS_ENABLED\s+(.+)$", regs).group(1)
        for key in ("IA", "IB", "DA", "DB"):
            self.assertIn(f"SCTLR_PAC{key}_ENABLED", keys)
        asm = self.source("osfmk/arm64/locore.s")
        self.assertIn("ARM_MACHINE_THREAD_DISABLE_USER_JOP_SHIFT", asm)
        self.assertIn("x1, SCTLR_PAC_KEYS_ENABLED", asm)
        self.assertIn("x3, SCTLR_PAC_KEYS_ENABLED", asm)
        execute = self.source("bsd/kern/kern_exec.c")
        self.assertIn("arm64_cpusubtype_uses_ptrauth(mach_header->cpusubtype)", execute)
        self.assertIn("ml_thread_set_disable_user_jop(imgp->ip_new_thread, imgp->ip_flags & IMGPF_NOJOP", execute)
        loader = self.source("bsd/kern/mach_loader.c")
        self.assertRegex(loader, r"if \(imgp->ip_flags & IMGPF_3P_PLUGINS\) \{\s+"
                                 r"imgp->ip_flags \|= IMGPF_NOJOP;\s+pmap_disable_user_jop\(pmap\);")
        jop = function(self.source("osfmk/arm/machine_routines_apple.c"), "ml_non_arm64e_user_jop_pid")
        self.assertRegex(jop, r"#else\s+return 0;")
        self.assertIn("ptrauth_auth_data(aBlock->descriptor", self.source("libkern/libkern/Block_private.h"))
        self.assertIn("ptrauth_auth_and_resign(aBlock->descriptor", self.source("libkern/libclosure/runtime.cpp"))
