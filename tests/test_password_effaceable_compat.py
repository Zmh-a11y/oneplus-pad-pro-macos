# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证开机隐藏、进入桌面后主动常驻暴露的本地改密兼容机制与开机红线守卫。"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
KS = ROOT / "package/keystore"


def _cpp_code(src: str) -> str:
    # 屏蔽注释与字面量，保留原偏移供编译时截取完整源码。
    non_code = r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
    return re.sub(non_code, lambda m: " " * len(m[0]), src, flags=re.S)


def _cpp_block(src: str, signature: str) -> str:
    code = _cpp_code(src)
    match = re.search(signature + r"\s*\{", code)
    if not match:
        raise AssertionError(f"未找到定义 {signature}")
    depth = 1
    for brace in re.finditer(r"[{}]", code[match.end():]):
        depth += 1 if brace[0] == "{" else -1
        if depth == 0:
            return src[match.start():match.end() + brace.end()]
    raise AssertionError(f"定义未闭合 {signature}")


def _lock_device(standin: str) -> str:
    client = _cpp_block(standin, r"\bclass\s+AppleKeyStoreUserClient\b[^;{}]*")
    return _cpp_block(client, r"\bIOReturn\s+lockDevice\s*\([^;{}]*\)\s*const\b")


def _public_methods(window: str) -> set[str]:
    # class 默认 private。仅统计类顶层带函数体的定义，排除声明和方法内调用。
    public = False
    depth = 0
    methods = set()
    tokens = re.compile(
        r"[{}]|\b(public|protected|private)\s*:|"
        r"\b(\w+)\s*\([^;{}]*\)\s*(?:const\s*)?(?:noexcept\s*)?(?=\{)"
    )
    for token in tokens.finditer(_cpp_code(window)):
        if token[0] in ("{", "}"):
            depth += 1 if token[0] == "{" else -1
        elif depth == 1 and token[1]:
            public = token[1] == "public"
        elif depth == 1 and public:
            methods.add(token[2])
    return methods


def _window_harness(standin: str) -> str:
    start = standin.index("constexpr uint64_t kEffaceableProbeSeconds")
    end = standin.index("#ifndef ERHAI_HOST_TEST\nstatic bool hasRealEffaceableService()", start)
    probe = (KS / "PadKeyStoreProbe.cpp").read_text(encoding="utf-8")
    p_start = probe.index("bool native_aks_desktop_ready(void)")
    p_end = probe.index("static void native_keyevents_probe(void)", p_start)
    window = _cpp_block(standin, r"\bclass\s+EffaceableWindow\b")
    return _STUBS + probe[p_start:p_end] + standin[start:end] + _IO_STUBS + window + ";\n"


class PasswordEffaceableCompatTests(unittest.TestCase):
    def test_lock_device_effaceable_public_contract(self):
        standin = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        lock = _cpp_code(_lock_device(standin))
        window = _cpp_block(standin, r"\bclass\s+EffaceableWindow\b")
        public = _public_methods(window)
        self.assertTrue(public, "未解析到 EffaceableWindow 的 public 方法定义")
        # 锁屏可以完全不操作窗口。若有调用，逐一检查其目标。
        calls = re.findall(r"\bfEffaceable\s*->\s*(\w+)\s*\(", lock)
        for method in calls:
            self.assertIn(method, public, f"lockDevice 调用的 {method} 缺少 public 定义")

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_lock_device_effaceable_cpp17(self):
        standin = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        # 原样编译调用方和被调用类，让编译器检查可见性、参数和返回类型。
        src = _window_harness(standin) + _LOCK_STUBS + _lock_device(standin) + "\n};\n"
        subprocess.run(
            ["c++", "-std=c++17", "-x", "c++", "-fsyntax-only", "-"],
            input=src, text=True, check=True,
        )

    def test_redlines_and_wiring_preserved(self):
        board = (ROOT / "board.toml").read_text(encoding="utf-8")
        self.assertIn("no-effaceable-storage = 1", board)
        self.assertIn("aks-data-identity = 1", board)

        hide_patch = (ROOT / "patches/xnu/opd2404-hide-no-effaceable-storage.patch").read_text(encoding="utf-8")
        self.assertIn('defaults->removeProperty("no-effaceable-storage");', hide_patch)
        self.assertIn('PE_parse_boot_argn("opd2404-apfs-no-effaceable"', hide_patch)

        series = (ROOT / "patches/xnu/series").read_text(encoding="utf-8").splitlines()
        self.assertIn("opd2404-hide-no-effaceable-storage.patch", series)

        ksupport = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        # 严守开机 60%（~23s）红线：绝不可仅凭 WindowServer+loginwindow 提前暴露 /defaults/no-effaceable-storage。
        self.assertNotIn("opd2404_login_session_running", ksupport)
        self.assertIn("const bool ready = snapshot.windowserver && snapshot.loginwindow &&", ksupport)
        self.assertIn("((snapshot.finder && snapshot.dock) || snapshot.setup);", ksupport)

        probe = (KS / "PadKeyStoreProbe.cpp").read_text(encoding="utf-8")
        self.assertNotIn("opd2404_login_session_running", probe)
        self.assertIn('extern "C" bool opd2404_desktop_processes_running(void) __attribute__((weak_import));', probe)
        self.assertIn("bool native_aks_data_ready(void)", probe)
        self.assertIn("bool native_aks_desktop_ready(void)", probe)
        self.assertIn("bool native_aks_effaceable_window_allowed(void)", probe)
        self.assertIn('PE_parse_boot_argn("opd2404-apfs-no-effaceable"', probe)
        self.assertIn('PE_parse_boot_argn("opd2404-restore-no-effaceable"', probe)

        standin = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        self.assertNotIn("native_aks_refresh_desktop_ready", standin)
        self.assertIn("fEffaceable.init()", standin)
        self.assertIn("fEffaceable.start()", standin)
        self.assertIn("fEffaceable.destroy()", standin)
        self.assertIn("void stop(IOService *provider) override", standin)
        self.assertIn("bool canWriteApfsUnlockRecord() const", standin)
        self.assertIn("if (!canWriteApfsUnlockRecord())", standin)
        self.assertIn("fEffaceable->hasOwnedHint() && !native_aks_desktop_ready()", standin)
        self.assertIn("fEffaceable->needsSyncHint() && native_aks_desktop_ready()", standin)
        self.assertIn("IOService::copyMatchingService(matching)", standin)
        self.assertNotIn("if (!it)\n        return true;", standin)
        self.assertNotIn("0xbd41", standin)
        # 校验 fvNewKek / fvRewrap / fvSetProtection(bind) / fvNewVek(bound) 均受 canWriteApfsUnlockRecord() 门禁保护，
        # 而只读 fvVerify / fvGetSize / fvGetBlobState 不受阻挡。
        client_src = _cpp_block(standin, r"\bclass\s+AppleKeyStoreUserClient\b[^;{}]*")
        for fn in ("fvNewKek", "fvNewVek", "fvRewrap", "fvSetProtection"):
            fn_src = _cpp_block(client_src, rf"\bIOReturn\s+{fn}\s*\([^;{{}}]*\)\s*const\b")
            self.assertIn("canWriteApfsUnlockRecord()", fn_src, f"{fn} 缺少 canWriteApfsUnlockRecord() 门禁")
        for fn in ("fvVerify", "fvGetSize", "fvGetBlobState"):
            fn_src = _cpp_block(client_src, rf"\bIOReturn\s+{fn}\s*\([^;{{}}]*\)\s*const\b")
            self.assertNotIn("canWriteApfsUnlockRecord()", fn_src, f"只读方法 {fn} 不应受写门禁阻挡")
        cls_src = _cpp_block(standin, r"\bclass\s+EffaceableWindow\b")
        self.assertIn("mach_absolute_time()", cls_src)
        self.assertNotIn("mach_continuous_time()", cls_src)
        self.assertIn("fReqGen", cls_src)
        self.assertIn("fAppliedGen", cls_src)
        self.assertIn("kEffaceableProbeSeconds", cls_src)
        self.assertIn("kEffaceableKeepAliveSeconds", cls_src)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_has_real_effaceable_service_zero_match_cpp17(self):
        standin = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        fn_start = standin.index("static bool hasRealEffaceableService()")
        fn_end = standin.index("static EffaceableSetResult writeNoEffaceableProperty(")
        fn_src = standin[fn_start:fn_end]
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "has_effaceable.cpp"
            binary = Path(td) / "has_effaceable"
            src.write_text(_MATCHING_STUBS + fn_src + _MATCHING_MAIN, encoding="utf-8")
            subprocess.run(
                ["c++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(binary)],
                check=True,
            )
            subprocess.run([str(binary)], check=True)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_effaceable_window_state_machine_cpp17(self):
        standin = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        harness = _window_harness(standin) + _MAIN
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "effaceable_window.cpp"
            desktop_stub = Path(td) / "desktop_stub.cpp"
            binary = Path(td) / "effaceable_window"
            src.write_text(harness, encoding="utf-8")
            desktop_stub.write_text(_DESKTOP_STUB, encoding="utf-8")
            subprocess.run(
                [
                    "c++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                    str(src), str(desktop_stub), "-o", str(binary),
                ],
                check=True,
            )
            subprocess.run([str(binary)], check=True)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_can_write_apfs_unlock_record_guard_cpp17(self):
        standin = (KS / "PadKeyStoreStandIn.cpp").read_text(encoding="utf-8")
        client_src = _cpp_block(standin, r"\bclass\s+AppleKeyStoreUserClient\b[^;{}]*")
        guard_fn = _cpp_block(client_src, r"\bbool\s+canWriteApfsUnlockRecord\s*\(\s*\)\s*const\b")
        harness = (
            _window_harness(standin)
            + "static bool isEffaceableReadyForApfsWrite() { return gPropPresent || gRealService; }\n"
            + "struct GuardClient { EffaceableWindow *fEffaceable;\n"
            + guard_fn
            + "\n};\n"
            + _GUARD_MAIN
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "apfs_write_guard.cpp"
            desktop_stub = Path(td) / "desktop_stub.cpp"
            binary = Path(td) / "apfs_write_guard"
            src.write_text(harness, encoding="utf-8")
            desktop_stub.write_text(_DESKTOP_STUB, encoding="utf-8")
            subprocess.run(
                [
                    "c++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                    str(src), str(desktop_stub), "-o", str(binary),
                ],
                check=True,
            )
            subprocess.run([str(binary)], check=True)


_LOCK_STUBS = r"""
using IOReturn = int;
enum { kCapDevice, kIOReturnNotPermitted, kIOReturnBadArgument, kAksError, kIOReturnSuccess };
struct IOExternalMethodArguments {
    unsigned scalarInputCount, scalarOutputCount;
    uint64_t *scalarInput;
};
struct DeviceLock { void lock(bool, uint64_t); };
struct GracePeriodStore { uint64_t read(); };
class AppleKeyStoreUserClient {
    DeviceLock *fDevice;
    GracePeriodStore *fGrace;
    EffaceableWindow *fEffaceable;
    bool hasCap(uint32_t) const;
    static bool isDeviceBag(uint64_t);
"""

_STUBS = r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <initializer_list>

constexpr uint64_t NSEC_PER_SEC = 1000000000ULL;
constexpr int THREAD_UNINT = 2;
constexpr uint32_t kSelUnlockDevice = 9, kSelWrapKey = 10, kSelUnwrapKey = 11, kSelChangeSecret = 15;
constexpr uint32_t kSelFvNewVek = 74, kSelFvVerify = 75, kSelFvNewKek = 76;
constexpr uint32_t kSelFvRewrap = 77, kSelFvGetSize = 78, kSelFvSetProtection = 84, kSelFvGetBlobState = 85;

using thread_call_param_t = void *;
using thread_call_func_t = void (*)(thread_call_param_t, thread_call_param_t);

struct IOLock {
    bool held = false;
};
struct ThreadCall {
    thread_call_func_t fn = nullptr;
    thread_call_param_t param = nullptr;
    bool scheduled = false;
    uint64_t deadline = 0;
};
using thread_call_t = ThreadCall *;

static IOLock gLock{};
static ThreadCall gCall{};
static uint64_t gNow = 1000ULL * NSEC_PER_SEC;
static bool gDataReady = false;
extern "C" {
bool gDesktopRunning = false;
bool opd2404_desktop_processes_running(void) __attribute__((weak));
}
static bool gRealService = false;
static bool gPreexistingProp = false;
static bool gPropPresent = false;
static bool gWriteFail = false;
static unsigned gAllowBoot = 0;
static bool gHasAllowBoot = false;
static unsigned gRestoreArg = 1;
static bool gHasRestoreArg = false;
static int gSetCalls = 0;
static int gRemoveCalls = 0;
static int gCancelCalls = 0;
static int gCancelWaitCalls = 0;
static int gEnterCalls = 0;
static bool gLockFreeCalled = false;
static bool gCallFreeCalled = false;

static bool PE_parse_boot_argn(const char *name, unsigned *out, size_t len) {
    assert(len == sizeof(unsigned));
    if (strcmp(name, "opd2404-apfs-no-effaceable") == 0) {
        if (!gHasAllowBoot) return false;
        *out = gAllowBoot;
        return true;
    }
    if (strcmp(name, "opd2404-restore-no-effaceable") == 0) {
        if (!gHasRestoreArg) return false;
        *out = gRestoreArg;
        return true;
    }
    return false;
}

static bool native_aks_data_ready(void) {
    return gDataReady;
}

static IOLock *IOLockAlloc() { gLock = {}; gLockFreeCalled = false; return &gLock; }
static void IOLockFree(IOLock *l) { assert(l == &gLock && !l->held); gLockFreeCalled = true; }
static void IOLockLock(IOLock *l) { assert(l == &gLock && !l->held); l->held = true; }
static void IOLockUnlock(IOLock *l) { assert(l == &gLock && l->held); l->held = false; }
static void IOLockWakeup(IOLock *l, void *, bool) { assert(l == &gLock && l->held); }
static void IOLockSleep(IOLock *l, void *, int) { assert(l == &gLock && l->held); }

static thread_call_t thread_call_allocate(thread_call_func_t fn, thread_call_param_t param) {
    gCall = {fn, param, false, 0};
    gCallFreeCalled = false;
    return &gCall;
}
static void thread_call_enter1_delayed(thread_call_t c, thread_call_param_t, uint64_t deadline) {
    assert(!gLock.held);
    assert(c == &gCall);
    c->scheduled = true;
    c->deadline = deadline;
    ++gEnterCalls;
}
static void thread_call_cancel(thread_call_t c) {
    assert(!gLock.held);
    assert(c == &gCall);
    c->scheduled = false;
    c->deadline = 0;
    ++gCancelCalls;
}
static void thread_call_cancel_wait(thread_call_t c) {
    assert(!gLock.held);
    assert(c == &gCall);
    c->scheduled = false;
    c->deadline = 0;
    ++gCancelWaitCalls;
}
static void thread_call_free(thread_call_t c) {
    assert(!gLock.held);
    assert(c == &gCall);
    gCallFreeCalled = true;
}

static uint64_t mach_absolute_time() { return gNow; }
static void nanoseconds_to_absolutetime(uint64_t ns, uint64_t *out) { *out = ns; }
"""

_MATCHING_STUBS = r"""
#include <cassert>
#include <cstring>

static int gMatchAllocFail = 0;
static int gLiveDicts = 0;
static int gLiveSvcs = 0;
static bool gSvcFound = false;

struct OSDictionary {
    void release() { assert(gLiveDicts > 0); --gLiveDicts; }
};
struct IOService {
    static OSDictionary *serviceMatching(const char *name) {
        assert(strcmp(name, "AppleEffaceableStorage") == 0);
        if (gMatchAllocFail) return nullptr;
        static OSDictionary d;
        ++gLiveDicts;
        return &d;
    }
    static IOService *copyMatchingService(OSDictionary *dict) {
        assert(dict != nullptr && gLiveDicts == 1);
        if (!gSvcFound) return nullptr;  // XNU copyExistingServices returns nullptr on zero matches
        static IOService s;
        ++gLiveSvcs;
        return &s;
    }
    void release() { assert(gLiveSvcs > 0); --gLiveSvcs; }
};
"""

_MATCHING_MAIN = r"""
int main() {
    // 1. Allocation failure fails closed (true).
    gMatchAllocFail = 1;
    gSvcFound = false;
    assert(hasRealEffaceableService() == true);
    assert(gLiveDicts == 0 && gLiveSvcs == 0);

    // 2. Zero match (copyMatchingService returns nullptr) MUST return false.
    gMatchAllocFail = 0;
    gSvcFound = false;
    assert(hasRealEffaceableService() == false);
    assert(gLiveDicts == 0 && gLiveSvcs == 0);

    // 3. Real AppleEffaceableStorage present returns true and releases both objects.
    gMatchAllocFail = 0;
    gSvcFound = true;
    assert(hasRealEffaceableService() == true);
    assert(gLiveDicts == 0 && gLiveSvcs == 0);
    return 0;
}
"""

_DESKTOP_STUB = r"""
extern "C" bool gDesktopRunning;
extern "C" bool opd2404_desktop_processes_running(void) {
    return gDesktopRunning;
}
"""

_GUARD_MAIN = r"""
int main() {
    // 1. 默认配置（未传 opd2404-restore-no-effaceable=1）：
    //    即使完整进入桌面也绝不动态暴露 /defaults/no-effaceable-storage，且 canWriteApfsUnlockRecord() 返回 false，
    //    防止触发跨容器 APFS 密钥袋写入或残留孤儿令牌。
    gNow = 1000ULL * NSEC_PER_SEC;
    gDataReady = true;
    gDesktopRunning = true;
    gRealService = false;
    gPreexistingProp = false;
    gPropPresent = false;
    gWriteFail = false;
    gHasAllowBoot = false;
    gHasRestoreArg = false;
    gRestoreArg = 0;
    gSetCalls = gRemoveCalls = 0;

    EffaceableWindow wDef;
    assert(wDef.init());
    wDef.start();
    GuardClient cDef{&wDef};
    assert(!cDef.canWriteApfsUnlockRecord());
    assert(!gPropPresent && !wDef.hasOwnedHint() && gSetCalls == 0);
    wDef.destroy();

    // 2. 显式传入 opd2404-restore-no-effaceable=1 时：
    //    开机登录期（!desktop）仍严格隐藏并拒绝；完整进入桌面后同步暴露并放行；桌面退出后再次拒绝。
    gDesktopRunning = false;
    gHasRestoreArg = true;
    gRestoreArg = 1;
    gSetCalls = gRemoveCalls = 0;

    EffaceableWindow w;
    assert(w.init());
    w.start();
    GuardClient c{&w};
    assert(!c.canWriteApfsUnlockRecord());
    assert(!gPropPresent && !w.hasOwnedHint() && gSetCalls == 0);

    gDesktopRunning = true;
    assert(c.canWriteApfsUnlockRecord());
    assert(gPropPresent && w.hasOwnedHint() && gSetCalls == 1);

    gDesktopRunning = false;
    w.clearIfDesktopGone();
    assert(!gPropPresent && !w.hasOwnedHint());
    assert(!c.canWriteApfsUnlockRecord());
    w.destroy();
    return 0;
}
"""

_IO_STUBS = r"""
static bool hasRealEffaceableService() {
    assert(!gLock.held);
    return gRealService;
}
static EffaceableSetResult writeNoEffaceableProperty(bool enable) {
    assert(!gLock.held);
    if (!enable) {
        ++gRemoveCalls;
        gPropPresent = false;
        return EffaceableSetResult::kWritten;
    }
    ++gSetCalls;
    if (gPreexistingProp || gPropPresent)
        return EffaceableSetResult::kAlreadyPresent;
    if (gWriteFail)
        return EffaceableSetResult::kFailed;
    gPropPresent = true;
    return EffaceableSetResult::kWritten;
}
"""

_MAIN = r"""
static void resetEnv() {
    gNow = 1000ULL * NSEC_PER_SEC;
    gDataReady = false;
    gDesktopRunning = false;
    gRealService = false;
    gPreexistingProp = false;
    gPropPresent = false;
    gWriteFail = false;
    gAllowBoot = 0;
    gHasAllowBoot = false;
    gRestoreArg = 1;
    gHasRestoreArg = true;
    gSetCalls = gRemoveCalls = gCancelCalls = gCancelWaitCalls = gEnterCalls = 0;
}

int main() {
    // 1. Selector helper compatibility check.
    for (uint32_t sel : {kSelChangeSecret, kSelFvNewVek, kSelFvVerify, kSelFvNewKek, kSelFvRewrap, kSelFvSetProtection}) {
        assert(isEffaceablePasswordSelector(sel));
    }
    for (uint32_t sel : {0u, kSelUnlockDevice, kSelWrapKey, kSelUnwrapKey, kSelFvGetSize, kSelFvGetBlobState}) {
        assert(!isEffaceablePasswordSelector(sel));
    }

    // 2. Boot safety: start() only schedules a 1s probe and never exposes during boot (!desktop).
    resetEnv();
    EffaceableWindow w;
    assert(w.init());
    w.start();
    assert(!gPropPresent && !w.hasOwnedHint() && gSetCalls == 0);
    assert(gCall.scheduled && gCall.deadline == gNow + kEffaceableProbeSeconds * NSEC_PER_SEC);

    // 3. Even when Data is mounted (stage==4), !desktopReady keeps property strictly hidden and keeps 1s probe.
    gDataReady = true;
    gDesktopRunning = false;
    gNow += NSEC_PER_SEC;
    gCall.fn(gCall.param, nullptr);
    assert(!gPropPresent && !w.hasOwnedHint() && gSetCalls == 0);
    assert(gCall.scheduled && gCall.deadline == gNow + kEffaceableProbeSeconds * NSEC_PER_SEC);

    // 4. Desktop ready but Data not ready stays hidden and keeps 1s probe.
    gDataReady = false;
    gDesktopRunning = true;
    gNow += NSEC_PER_SEC;
    gCall.fn(gCall.param, nullptr);
    assert(!gPropPresent && !w.hasOwnedHint() && gSetCalls == 0);
    assert(gCall.scheduled && gCall.deadline == gNow + kEffaceableProbeSeconds * NSEC_PER_SEC);

    // 5. Write failures retry at 1s then back off to 15s after kEffaceableMaxFastRetries.
    gDataReady = true;
    gDesktopRunning = true;
    gWriteFail = true;
    for (uint32_t i = 1; i <= kEffaceableMaxFastRetries; ++i) {
        gNow += NSEC_PER_SEC;
        gCall.fn(gCall.param, nullptr);
        assert(!gPropPresent && !w.hasOwnedHint());
        const uint64_t expected = (i < kEffaceableMaxFastRetries) ? kEffaceableProbeSeconds : kEffaceableKeepAliveSeconds;
        assert(gCall.scheduled && gCall.deadline == gNow + expected * NSEC_PER_SEC);
    }
    gWriteFail = false;

    // 6. Proactive exposure succeeds automatically on desktop+data readiness (no kSelChangeSecret needed!),
    //    then drops polling to 15s keep-alive and skips redundant syncs.
    gSetCalls = gRemoveCalls = gEnterCalls = gCancelCalls = 0;
    gNow += kEffaceableKeepAliveSeconds * NSEC_PER_SEC;
    gCall.fn(gCall.param, nullptr);
    assert(gPropPresent && w.hasOwnedHint() && !w.needsSyncHint() && gSetCalls == 1);
    assert(gCall.scheduled && gCall.deadline == gNow + kEffaceableKeepAliveSeconds * NSEC_PER_SEC);

    // Re-sync while already exposed is a no-op (no duplicate write).
    w.sync();
    assert(gPropPresent && w.hasOwnedHint() && gSetCalls == 1);

    // 7. Desktop exit clears owned property immediately and resumes 1s probe; re-entering desktop re-exposes.
    gDesktopRunning = false;
    w.clearIfDesktopGone();
    assert(!gPropPresent && !w.hasOwnedHint() && gRemoveCalls == 1);
    assert(gCall.scheduled && gCall.deadline == gNow + kEffaceableProbeSeconds * NSEC_PER_SEC);
    gDesktopRunning = true;
    gNow += NSEC_PER_SEC;
    gCall.fn(gCall.param, nullptr);
    assert(gPropPresent && w.hasOwnedHint() && gSetCalls == 2);

    // 8. Teardown cancels timer outside lock, clears owned property, frees lock/timer, and is idempotent.
    w.destroy();
    assert(!gPropPresent && !w.hasOwnedHint() && gRemoveCalls == 2);
    assert(gCancelWaitCalls == 1 && gCallFreeCalled && gLockFreeCalled && !gLock.held);
    w.destroy();
    w.sync();
    w.start();
    assert(!gPropPresent && !w.hasOwnedHint());

    // 9. Boot-arg opd2404-apfs-no-effaceable=1 disables start scheduling and never deletes boot prop.
    resetEnv();
    EffaceableWindow wBoot;
    assert(wBoot.init());
    gDataReady = true;
    gDesktopRunning = true;
    gHasAllowBoot = true;
    gAllowBoot = 1;
    gPropPresent = true;
    wBoot.start();
    assert(!gCall.scheduled);
    wBoot.sync();
    wBoot.clearIfDesktopGone();
    wBoot.destroy();
    assert(gPropPresent && !wBoot.hasOwnedHint() && gSetCalls == 0 && gRemoveCalls == 0);

    // 10. Real AppleEffaceableStorage service -> never write and stop probing.
    resetEnv();
    EffaceableWindow wReal;
    assert(wReal.init());
    gDataReady = true;
    gDesktopRunning = true;
    gRealService = true;
    wReal.start();
    gCall.fn(gCall.param, nullptr);
    assert(!gPropPresent && !wReal.hasOwnedHint() && !wReal.needsSyncHint() && !gCall.scheduled && gSetCalls == 0);
    wReal.destroy();
    assert(gRemoveCalls == 0);

    // 11. Preexisting /defaults property -> never adopt, stop probing, never delete on exit/destroy.
    resetEnv();
    EffaceableWindow wPre;
    assert(wPre.init());
    gDataReady = true;
    gDesktopRunning = true;
    gPreexistingProp = true;
    gPropPresent = true;
    wPre.start();
    gCall.fn(gCall.param, nullptr);
    assert(gPropPresent && !wPre.hasOwnedHint() && !wPre.needsSyncHint() && !gCall.scheduled && gSetCalls == 1);
    gDesktopRunning = false;
    wPre.clearIfDesktopGone();
    wPre.destroy();
    assert(gPropPresent && gRemoveCalls == 0);

    // 12. Default (no opd2404-restore-no-effaceable boot-arg) and explicit =0 disable dynamic exposure completely.
    resetEnv();
    EffaceableWindow wDefaultOff;
    assert(wDefaultOff.init());
    gDataReady = true;
    gDesktopRunning = true;
    gHasRestoreArg = false;
    gRestoreArg = 0;
    wDefaultOff.start();
    assert(!gCall.scheduled);
    wDefaultOff.sync();
    assert(!gPropPresent && !wDefaultOff.hasOwnedHint() && gSetCalls == 0);
    wDefaultOff.destroy();

    resetEnv();
    EffaceableWindow wOff;
    assert(wOff.init());
    gDataReady = true;
    gDesktopRunning = true;
    gHasRestoreArg = true;
    gRestoreArg = 0;
    wOff.start();
    assert(!gCall.scheduled);
    wOff.sync();
    assert(!gPropPresent && !wOff.hasOwnedHint() && gSetCalls == 0);
    wOff.destroy();
    return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
