# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证软件钥匙包、账户记录与正式启动配置的约定。"""

from __future__ import annotations

import hashlib
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import tempfile
import unittest

from installer import _toml, assemble, macos_seed, prebuilt
from tests.synthetic_fixtures import make_valid_adt_template

ROOT = Path(__file__).resolve().parents[1]
KS = ROOT / "package/keystore"
OPTIONS = {"offline-key-events": 1, "aks": 1, "aks-sls": 3, "aks-data-identity": 1, "aks-keybag": 1}
DEFAULTS = {"no-effaceable-storage": 1, **OPTIONS}


class KeyStorePasswordTests(unittest.TestCase):
    def test_board_and_built_service(self):
        board = _toml.loads((ROOT / "board.toml").read_text(encoding="utf-8"))
        defaults = board["adt"]["defaults"]["u32"]
        args = board["payload"]["kernel_args"]
        probe = (KS / "PadKeyStoreProbe.cpp").read_text(encoding="utf-8")
        for key, value in DEFAULTS.items():
            self.assertEqual(defaults[key], value)
        for key, value in OPTIONS.items():
            self.assertIn(f'PE_get_default("{key}"', probe)
            self.assertIn(f'PE_parse_boot_argn("{key}"', probe)
        # 保留三项钥匙包引导参数以兼容 v0.6.65 及更早版本的在线更新器审计；其余项仅走 ADT /defaults。
        self.assertEqual(
            {t for t in args if t.partition("=")[0] in DEFAULTS},
            {"offline-key-events=1", "aks=1", "aks-sls=3"},
        )
        self.assertEqual(args.count("acm_fastsim=1"), 1)
        build = (ROOT / "scripts/build_pad_display.py").read_text(encoding="utf-8")
        self.assertIn('-DOPD2404_PER_UID_KEYBAGS=1', build)
        self.assertIn('ks_pkg / "PadKeyStoreStandIn.cpp"', build)
        code = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        self.assertNotIn("native_aks_keybag_load_slots", code)
        self.assertIn("native_aks_device_id(id, sizeof(id))", code)
        for name, number in (("LockDevice", 8), ("UnlockDevice", 9), ("ChangeSecret", 15),
                             ("LockDeviceNow", 32), ("StashCreate", 34), ("FvVerify", 75), ("FvRewrap", 77)):
            self.assertIn(f"kSel{name} = {number}", code)
            self.assertIn(f"case kSel{name}:", code)
        self.assertIn('"com.apple.keystore.stash.access", "com.apple.keystore.device", true, kCapStash', code)
        self.assertIn('"/' + macos_seed.USERS + '"', code)

    def test_adt_requires_correct_u32_in_defaults(self):
        adt, offsets = make_valid_adt_template()
        prebuilt.audit_adt_template(adt, offsets)
        nodes = {}
        assemble._walk_adt(adt, 0, (), nodes)
        for key in DEFAULTS:
            pos, size = nodes[("defaults",)][3][key]
            self.assertEqual(size, 4)
            for what, at, data in (("缺失", pos - 36, b"x"), ("宽度", pos - 4, struct.pack("<I", 1)),
                                   ("值", pos, bytes(4))):
                with self.subTest(key=key, error=what), self.assertRaisesRegex(prebuilt.ComplianceError, key):
                    prebuilt.audit_adt_template(adt[:at] + data + adt[at + len(data):], offsets)

    def test_account_seed(self):
        password = "演示账户-123"
        settings = dict(user="testuser", password=password, auto_login=False)
        entries = {path: (data, mode, uid, gid) for path, data, mode, uid, gid
                   in macos_seed.generate_seed_entries(settings)}
        self.assertNotIn("private/etc/kcpassword", entries)
        identity, *attrs = entries["private/var/.unixnu-aks-identity-v1"]
        self.assertEqual((len(identity), attrs), (32, [0o600, 0, 0]))
        self.assertEqual(entries["private/var/.unixnu-aks-source-v1"],
                         (b"opd2404-aks-data-identity-v1".ljust(32, b"\0"), 0o600, 0, 0))
        raw, mode, uid, gid = entries[f"{macos_seed.USERS}/testuser.plist"]
        self.assertEqual((mode, uid, gid), (0o600, 0, 0))
        record = plistlib.loads(raw)
        self.assertEqual(record["uid"], ["501"])
        self.assertEqual(record["_writers_passwd"], ["testuser"])
        self.assertEqual(
            record["authentication_authority"],
            [";ShadowHash;HASHLIST:<SALTED-SHA512-PBKDF2>", ";DisabledTags;SecureToken"],
        )
        self.assertIn(record["generateduid"][0], plistlib.loads(entries[macos_seed.ADMIN][0])["groupmembers"])
        shadow = plistlib.loads(record["ShadowHashData"][0])["SALTED-SHA512-PBKDF2"]
        self.assertEqual((len(shadow["salt"]), shadow["iterations"]), (32, 100000))
        self.assertEqual(shadow["entropy"], hashlib.pbkdf2_hmac("sha512", password.encode(), shadow["salt"], 100000, 128))
        settings["auto_login"] = True
        kc = next(row for row in macos_seed.generate_seed_entries(settings) if row[0] == "private/etc/kcpassword")
        self.assertEqual(kc[1:], (macos_seed.encode_kcpassword(password), 0o600, 0, 0))
        macos_seed.normalize_settings({"password": "界" * 341 + "a"})
        with self.assertRaises(ValueError):
            macos_seed.normalize_settings({"password": "界" * 342})

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_readonly_data_identity(self):
        probe = (KS / "PadKeyStoreProbe.cpp").read_text(encoding="utf-8")
        routine = probe[probe.index("size_t native_aks_device_id("):probe.index("void native_aks_opened(")]
        with tempfile.TemporaryDirectory() as td:
            src, binary = Path(td) / "identity.cpp", Path(td) / "identity"
            src.write_text(_IDENTITY + routine + _IDENTITY_MAIN, encoding="utf-8")
            subprocess.run(["c++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(binary)],
                           check=True)
            for mode in ("new", "migrated", "legacy", "legacy-with-file"):
                subprocess.run([str(binary), mode], check=True)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_methods_and_seed_record(self):
        # 只替换宿主缺少的内核接口和密码匹配器。记录解析、输入边界及清理路径取自实际构建源。
        source = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")

        def block(start, end):
            pos = source.index(start)
            return source[pos:source.index(end, pos)]

        harness = (_STUBS + block("void wipe(", "bool ctEqual(")
                   + block("constexpr char kUsersDirectory", "// Whether VP")
                   + block("struct FvDerBuf", "    IOReturn alloc(size_t n)") + "};\n"
                   + _CLIENT + block("    IOReturn unlockDevice(", "    // Resolves a non-system")
                   + "};\n" + _MAIN)
        _, data, *_ = next(macos_seed.generate_seed_entries({"user": "testuser", "password": "fixture"}))
        with tempfile.TemporaryDirectory() as td:
            src, binary = Path(td) / "test.cpp", Path(td) / "test"
            src.write_text(harness, encoding="utf-8")
            subprocess.run(["c++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(binary)],
                           check=True)
            subprocess.run([str(binary)], input=data, check=True)


_STUBS = r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cstdlib>
using IOReturn = int;
using user_addr_t = uintptr_t;
enum { kIOReturnSuccess, kIOReturnNotPermitted, kIOReturnBadArgument, kIOReturnNoMemory, kAksError, kAksNotFound };
constexpr size_t kMaxFvDerBytes = 4096, kMaxSecretBytes = 1024;
constexpr unsigned kCapDevice = 1, kCapStash = 2;
static int live = 0, limit = 2;
void *IOMallocData(size_t n) { if (live == limit) return nullptr; ++live; return malloc(n); }
void IOFreeData(void *p, size_t n) {
    for (size_t i = 0; i < n; ++i) assert(static_cast<uint8_t *>(p)[i] == 0);
    free(p);
    --live;
}
int copyin(uintptr_t p, void *out, size_t n) {
    if (!p) { memset(out, 0x55, n); return 1; }
    memcpy(out, reinterpret_cast<void *>(p), n);
    return 0;
}
#define IOLog(...) ((void)0)
"""

_CLIENT = r"""
struct IOExternalMethodArguments {
    uint64_t *scalarInput; unsigned scalarInputCount;
    uint64_t *scalarOutput; unsigned scalarOutputCount;
    size_t structureInputSize = 0;
    void *structureInputDescriptor = nullptr;
};
struct DeviceLock {
    struct State { bool locked, locking, beenUnlocked; };
    bool locked = true;
    State state() const { return {locked, false, true}; }
    int unlock(bool matched) { if (matched) locked = false; return locked ? kIOReturnNotPermitted : kIOReturnSuccess; }
};
struct Store {
    bool available = false;
    bool queryUser(uint32_t uid, bool, bool &out) { out = available; return uid == 501; }
    void setUnlocked(uint64_t raw, bool b) { assert(raw == uint64_t(-501)); available = b; }
};
struct Client {
    DeviceLock *fDevice;
    Store *fStore;
    unsigned caps = kCapDevice;
    char current = 'a';
    bool hasCap(unsigned cap) const { return caps & cap; }
    bool isDeviceBag(uint64_t h) const { return h == uint64_t(-3) || h == uint64_t(-501); }
    bool isSystemBag(uint64_t h) const { return h == uint64_t(-3) || !h; }
    bool sessionUser(uint32_t &uid) const { uid = 501; return true; }
    bool deviceBagUser(uint64_t h, uint32_t &uid) const { return isDeviceBag(h) && sessionUser(uid); }
    bool readShadowHash(uint32_t uid, ShadowHash &) const { return uid == 501; }
    bool passwordMatches(const uint8_t *p, size_t n, const ShadowHash &) const { return n == 1 && *p == current; }
"""

_MAIN = r"""
int main() {
    static_assert(kUsersDirectory[0] == '/' && kDirectoryChunk <= kMaxRecordBytes);
    uint8_t raw[4096];
    const size_t n = fread(raw, 1, sizeof(raw), stdin);
    PropertyList record;
    ShadowHash hash{};
    uint32_t uid = 0;
    assert(record.open(raw, n) && recordUid(record, uid) && uid == 501);
    assert(recordShadowHash(record, hash) && hash.iterations == 100000);

    DeviceLock device;
    Store store;
    Client client{&device, &store};
    uint64_t in[12]{uint64_t(-3), 0, 0, uintptr_t("a"), 1, uintptr_t("b"), 1};
    uint64_t output = 99;
    IOExternalMethodArguments change{in, 12, &output, 1};
    assert(client.changeDeviceSecret(&change) == 0 && output == 0);
    change.scalarInputCount = 11;
    client.current = 'b';
    assert(client.changeDeviceSecret(&change) == 0);
    client.current = 'c';
    assert(client.changeDeviceSecret(&change) == kIOReturnNotPermitted);
    client.caps = 0;
    assert(client.changeDeviceSecret(&change) == kIOReturnNotPermitted);
    client.caps = kCapDevice;
    limit = 1;
    assert(client.changeDeviceSecret(&change) == kIOReturnNoMemory && live == 0);
    limit = 2;
    in[5] = 0;
    assert(client.changeDeviceSecret(&change) == kIOReturnBadArgument && live == 0);
    in[6] = 1025;
    assert(client.changeDeviceSecret(&change) == kIOReturnBadArgument && live == 0);

    uint64_t lockIn[]{uint64_t(-501), uintptr_t("c"), 1, 0};
    IOExternalMethodArguments unlock{lockIn, 4, nullptr, 0};
    IOExternalMethodArguments stash{lockIn, 2, &output, 1};
    assert(client.stashCreate(&stash) == kIOReturnNotPermitted);
    client.caps |= kCapStash;
    assert(client.stashCreate(&stash) == 0 && output == 0);
    assert(client.unlockDevice(&unlock) == 0 && live == 0);
    assert(client.stashCreate(&stash) == 0 && output == 1);
    lockIn[0] = uint64_t(-502);
    assert(client.stashCreate(&stash) == kAksNotFound);
    lockIn[0] = uint64_t(-501);
    lockIn[1] = 0;
    assert(client.unlockDevice(&unlock) == kIOReturnBadArgument && live == 0);
}
"""

_IDENTITY = r"""
#include <cassert>
#include <initializer_list>
#include <cerrno>
#include <cstdint>
#include <cstring>
#define OPD2404_PER_UID_KEYBAGS 1
#define SHENG_HAVE_AKS_IDENTITY_FILE 1
constexpr int NODEV = -1, gIODTPlane = 0;
int native_owner_data_stage = 3, native_owner_data_device = 42, native_owner_data_status = 0;
bool keybag_data_ready() {
    return native_owner_data_stage == 4 && !native_owner_data_status && native_owner_data_device != NODEV;
}
struct IOLock { bool held = false; } lk;
IOLock *keybag_lock_get() { return &lk; }
void IOLockLock(IOLock *l) { assert(!l->held); l->held = true; }
void IOLockUnlock(IOLock *l) { assert(l->held); l->held = false; }
bool PE_parse_boot_argn(const char *, unsigned *, size_t) { return false; }
void PE_get_default(const char *key, unsigned *v, size_t) {
    assert(strcmp(key, "aks-data-identity") == 0);
    *v = 1;
}
int fileError = EIO, reads = 0, markerError = EIO, markers = 0;
bool marked = false;
uint8_t content = 0;
namespace unixnu::aks_identity {
    constexpr size_t kIdentityBytes = 32;
    int loadOrCreateDataIdentity(int dev, uint8_t *p, bool create, const char *path = nullptr) {
        assert(lk.held && dev == 42 && !create);
        if (path) {
            ++markers;
            assert(!strcmp(path, "/private/var/.unixnu-aks-source-v1"));
            if (marked) strcpy(reinterpret_cast<char *>(p), "opd2404-aks-data-identity-v1");
            return markerError;
        }
        ++reads;
        memset(p, content, kIdentityBytes);
        return fileError;
    }
}
struct OSData {
    unsigned getLength() const { return 8; }
    const void *getBytesNoCopy() const { return "12345678"; }
};
#define OSDynamicCast(T,v) (v)
struct IORegistryEntry {
    static IORegistryEntry *fromPath(const char *, int) { static IORegistryEntry chosen; return &chosen; }
    OSData *getProperty(const char *) { static OSData data; return &data; }
    void release() {}
};
"""
_IDENTITY_MAIN = r"""
int main(int argc, char **argv) {
    assert(argc == 2);
    uint8_t out[32]{};
    assert(native_aks_device_id(out, sizeof(out)) == 0 && reads == 0);
    native_owner_data_stage = 4;
    assert(native_aks_device_id(out, sizeof(out)) == 0 && !lk.held);
    markerError = 0;
    assert(native_aks_device_id(out, sizeof(out)) == 0 && !lk.held);
    const bool legacy = !strncmp(argv[1], "legacy", 6);
    marked = !legacy;
    markerError = legacy ? ENOENT : 0;
    if (!legacy) {
        for (int err : {EIO, ENOENT, 0}) {
            fileError = err;
            assert(native_aks_device_id(out, sizeof(out)) == 0 && !lk.held);
        }
    }
    fileError = !strcmp(argv[1], "legacy") ? ENOENT : 0;
    content = 7;
    for (int i = 0; i < 2; ++i) {
        assert(native_aks_device_id(out, sizeof(out)) == (legacy ? 8 : 32));
        if (legacy) assert(!memcmp(out, "12345678", 8) && !reads && markers == 3);
        else assert(out[0] == 7 && reads == 4 && markers == 6);
        assert(!lk.held);
        fileError = markerError = 0;
        marked = true;
        content = 11;
    }
}
"""
