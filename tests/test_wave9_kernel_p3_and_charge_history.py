# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 9A Display P3 广色域属性对齐与拔线后充电协议/峰值功率历史持久化单测。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
CXX = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")


class Wave9KernelP3AndChargeHistoryTests(unittest.TestCase):
    def test_display_p3_properties_and_night_shift_synergy(self):
        disp = (ROOT / "package/PadLegacyDisplay.cpp").read_text(encoding="utf-8")
        self.assertIn('nub->setProperty("DisplayColorSpace", "Display P3");', disp)
        self.assertIn('nub->setProperty("WideColorGamut", kOSBooleanTrue);', disp)
        self.assertIn('nub->setProperty("ColorPrimaries", prim);', disp)
        for coord in ('putPrim("rx", 6800u)', 'putPrim("gx", 2650u)', 'putPrim("bx", 1500u)', 'putPrim("wx", 3127u)'):
            self.assertIn(coord, disp)

        color = (ROOT / "package/PadDpuColor.inc").read_text(encoding="utf-8")
        # 确认 Display P3 (colorimetry=14) 与硬件夜览矩阵共同驻留且互不破坏
        self.assertIn("{kDisplayColorID + 2u,  8u, 0u, 0u, 14u}", color)
        self.assertIn("{kDisplayColorID + 3u, 10u, 0u, 0u, 14u}", color)
        self.assertIn("opd2404_night_shift_compute(nsKelvin)", color)

    def test_charge_history_retained_across_unplug(self):
        sc = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf-8")
        self.assertIn("uint8_t lastSessionProtocol = PAD_CHARGE_PROTO_NONE;", sc)
        self.assertIn("uint32_t lastSessionPeakMw = 0;", sc)
        self.assertIn('extern "C" void opd2404_sc8547_on_unplug(int socPct, int tempDeciC)', sc)
        self.assertIn("last_proto=%s last_peak_mw=%u", sc)
        self.assertIn("opd2404_charge_protocol_name(gSc.lastSessionProtocol)", sc)

        glink = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        self.assertIn("void opd2404_sc8547_on_unplug(int socPct, int tempDeciC) __attribute__((weak_import));", glink)
        unplug_blk = glink[glink.index("if (!online) {"):glink.index("if (!enabled) {")]
        self.assertIn("opd2404_sc8547_on_unplug(socPct, tempDeciUnplug);", unplug_blk)

    def test_codex_r3_d01_d02_d06_d07_d08_closure(self):
        # D01 + D02: evaluateFastCharge 中 socPct 仅声明一次且按 (v[Capacity] + 50) / 100 换算
        glink = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        fn = glink[glink.index("void evaluateFastCharge("):glink.index("void handleGlinkNotify(") if "void handleGlinkNotify(" in glink else glink.index("bool enqueueSetCmd(") + 25000]
        self.assertEqual(fn.count("int socPct =") + fn.count("int32_t socPct ="), 1)
        self.assertIn("static_cast<int>((v[Capacity] + 50) / 100)", fn)
        # D06: 发布新供电读数并释放锁后触发 opd2404_clamshell_reevaluate
        self.assertIn("if (!online && &opd2404_clamshell_reevaluate)", glink)

        # D07: powerd 先完成 CPU 上限与统一 LPM 标志写入，失败时不触碰 GPU 上限
        powerd = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertIn("if (!lpmFlagOk || !cpuCapOk)", powerd)
        self.assertLess(powerd.index("if (!lpmFlagOk || !cpuCapOk)"), powerd.index("PadLpmPlan plan = opd2404_lpm_plan("))

        # D08: pad-torch 获取互斥锁失败立即返回非零，禁止无锁修改状态
        torch_c = (ROOT / "userland/torch/pad-torch.c").read_text(encoding="utf-8")
        self.assertGreaterEqual(torch_c.count("if (lk < 0)"), 3)
        self.assertIn("if (lk < 0 || !has_owner_track)", torch_c)

    @unittest.skipUnless(CC and CXX, "C/C++ compiler required")
    def test_all_16_freestanding_headers_single_tu_c11_and_cpp17(self):
        src = r"""
#include "boot/stage0/handoff.h"
#include "boot/guard/boot_guard.h"
#include "boot/picker_ui.h"
#include "boot/handoff_policy.h"
#include "boot/ui_assets.h"
#include "userland/osk/OskPolicy.h"
#include "userland/pad-companion/CompanionPolicy.h"
#include "package/PadTouchRotation.h"
#include "userland/powerd/PowerPolicy.h"
#include "userland/rotate/AutoRotatePolicy.h"
#include "userland/torch/TorchArgs.h"
#include "userland/wifi-service/WifiProfile.h"
#include "userland/wifi-service/DesktopGate.h"
#include "package/PadChargePolicy.h"
#include "package/PadColorPolicy.h"
int main(void) { return 0; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            for comp, std, lang in ((CC, "-std=c11", "c"), (CXX, "-std=c++17", "c++")):
                exe = Path(tmp) / f"all16_{lang}"
                subprocess.run(
                    [comp, std, "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                     "-x", lang, "-", "-o", str(exe)],
                    input=src, text=True, check=True,
                )

    @unittest.skipUnless(CXX, "C++ compiler required")
    def test_cpp17_compile_and_runtime_charge_control_regression(self):
        """使用 g++ -std=c++17 -Wall -Wextra -Werror 真实编译并执行 PadPmicGlink::evaluateFastCharge 与 PadSc8547 策略函数。"""
        sc_src = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf-8")
        sc_slice = sc_src[
            sc_src.index('extern "C" bool opd2404_sc8547_eval_policy'):
            sc_src.index('extern "C" unsigned opd2404_sc8547_report')
        ]
        glink_src = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        glink_slice = glink_src[
            glink_src.index("void evaluateFastCharge(Session *s, const PadBatteryReading &r) {"):
            glink_src.index("void otgAck(Session *s, bool ok)")
        ]

        harness = (
            r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include "package/PadBattery.h"
#include "package/PadChargePolicy.h"

using IOLock = int;
static void IOLockLock(IOLock *) {}
static void IOLockUnlock(IOLock *) {}

extern "C" {
int opd2404_charge_limit_pct = 80;
volatile int32_t opd2404_thermal_now[5] = {30000, 30000, 30000, 30000, 30000};
}
static int fastchgEnabled = 1;
static uint64_t now = 100;
constexpr unsigned kMillisecondScale = 1;
uint64_t mach_absolute_time() { return now; }
void clock_interval_to_deadline(unsigned t, unsigned, uint64_t *d) { *d = now+t; }
bool opd2404_svooc_stopped(bool) { return true; }
static int gClamshellReevalCalls = 0;

extern "C" void opd2404_clamshell_reevaluate(void) { ++gClamshellReevalCalls; }
extern "C" bool opd2404_sc8547_set_pdqc_config(void) { return true; }

struct Sc8547State {
    IOLock *lock = nullptr;
    bool ready = true, pumps = false, masterConfirmed = false;
    bool present[2] = {true, true};
    PadChargeLimitState limitState = {false, OPD2404_CHARGE_LIMIT_DEFAULT_PCT};
    PadChargePolicyDecision lastPolicy = {};
    uint8_t activeProtocol = PAD_CHARGE_PROTO_NONE;
    uint8_t lastSessionProtocol = PAD_CHARGE_PROTO_NONE;
    uint32_t activePowerMw = 0;
    uint32_t activeSessionPeakMw = 0;
    uint32_t peakPowerMw = 0;
    uint32_t lastSessionPeakMw = 0;
    int lastSocPct = -1;
    int lastTempDeciC = 250;
};
static Sc8547State gSc;
"""
            + sc_slice
            + r"""
constexpr uint32_t kBatterySet = 1u, kUsbSet = 2u;
constexpr uint32_t kBattPropPdConfig = 10u, kBattPropQcConfig = 11u, kBattPropChgEnable = 12u;
constexpr uint32_t kBattPropFv = 13u, kBattPropFcc = 14u, kUsbPropIcl = 15u;
constexpr uint8_t kHvIdle = 0u, kHvDropIcl = 1u, kHvWait9V = 2u, kHvActive9V = 3u, kHvFallback5V = 4u;

struct Session {
    uint32_t attachPolls = 0, hvWaitPolls = 0, fastPollMs = 2000u;
    uint64_t classifyUntil = 0, retryAt = 0;
    bool otgInitPending = false, pumpFailed = false, pumpCandidate = false;
    unsigned hvRequests = 0;
    bool weSuspendedCharger = false, bypassActive = false, fccInitialized = false, fastPollNeeded = false;
    bool chgEnableRetrySent = false;
    PadChargerState chg{};
    uint32_t lastOp = 0, lastId = 0, lastVal = 0;
    uint32_t chgEnableWrites = 0, lastChgEnableVal = 1u;
};

static void resetFastChargeSession(Session *s) {
    s->attachPolls = 0; s->hvWaitPolls = 0; s->weSuspendedCharger = false;
    s->bypassActive = false; s->fccInitialized = false; s->chg.mode = 0;
}

static bool enqueueSetCmd(Session *s, uint32_t op, uint32_t id, uint32_t val) {
    s->lastOp = op; s->lastId = id; s->lastVal = val;
    if ((id == kBattPropPdConfig || id == kBattPropQcConfig) && val == 9000) ++s->hvRequests;
    if (op == kBatterySet && id == kBattPropChgEnable) {
        ++s->chgEnableWrites;
        s->lastChgEnableVal = val;
    }
    return true;
}
"""
            + glink_slice
            + r"""
int main() {
    Session s{};
    PadBatteryReading r{};
    r.valid = (1u << Online) | (1u << Capacity) | (1u << Temperature) |
              (1u << UsbVoltage) | (1u << UsbCurrent) | (1u << ChargerEnabled) | (1u << AdapterType);
    r.value[Online] = 1;
    r.value[Temperature] = 2800;   // 28.00 C
    r.value[UsbVoltage] = 9000000; // 9V
    r.value[UsbCurrent] = 2000000; // 2A -> 18W
    r.value[ChargerEnabled] = 1;
    r.value[AdapterType] = 6;      // PD

    // D02: v[Capacity] = 5000 (50%) 绝不能被误判为 >= 80% 停充
    r.value[Capacity] = 5000;
    evaluateFastCharge(&s, r);
    assert(!s.weSuspendedCharger);
    assert(gSc.lastSocPct == 50);
    assert(gSc.activeSessionPeakMw == 18000u);

    // Merely arming the converter cannot mark this session as direct charge.
    gSc.pumps = true;
    opd2404_sc8547_eval_policy(50,280,PAD_CHARGE_PROTO_DCP,8100,0);
    assert(gSc.activeProtocol == PAD_CHARGE_PROTO_DCP);
    gSc.masterConfirmed = true;
    opd2404_sc8547_eval_policy(50,280,PAD_CHARGE_PROTO_DCP,8100,0);
    assert(gSc.activeProtocol == PAD_CHARGE_PROTO_SVOOC_CP);
    gSc.pumps = gSc.masterConfirmed = false;

    // R4-05: v[Capacity] = 10100 (> 10000) 必须判为无效 -1，不得误触发停充
    r.value[Capacity] = 10100;
    evaluateFastCharge(&s, r);
    assert(gSc.lastSocPct == -1);
    assert(!s.weSuspendedCharger);

    // 达到 80% (8000) 触发养护停充
    r.value[Capacity] = 8000;
    evaluateFastCharge(&s, r);
    assert(s.weSuspendedCharger);
    assert(s.lastChgEnableVal == 0u);

    // Gemini-R3-01: 关闭快充 (fastchgEnabled = 0) 时仍维持 80% 养护停充，回落至 77% (7700) 才复充
    fastchgEnabled = 0;
    r.value[ChargerEnabled] = 0;
    r.value[Capacity] = 7900;
    evaluateFastCharge(&s, r);
    assert(s.weSuspendedCharger);
    r.value[Capacity] = 7700;
    evaluateFastCharge(&s, r);
    assert(!s.weSuspendedCharger);
    assert(s.lastChgEnableVal == 1u);

    // R4-06: 30W 会话拔线后 last_peak_mw == 30000，再接入 10W 会话拔线后 last_peak_mw == 10000（不被旧 30W 覆盖）
    fastchgEnabled = 1;
    r.value[Capacity] = 5000;
    r.value[ChargerEnabled] = 1;
    r.value[UsbVoltage] = 10000000; // 10V
    r.value[UsbCurrent] = 3000000;  // 3A -> 30W
    evaluateFastCharge(&s, r);
    r.value[Online] = 0;
    evaluateFastCharge(&s, r);
    char report[256] = {};
    assert(opd2404_sc8547_policy_report(report, sizeof(report)) > 0u);
    assert(strstr(report, "cur_mw=0") != nullptr);
    assert(strstr(report, "last_peak_mw=30000") != nullptr);

    r.value[Online] = 1;
    r.value[UsbVoltage] = 5000000;  // 5V
    r.value[UsbCurrent] = 2000000;  // 2A -> 10W
    evaluateFastCharge(&s, r);
    r.value[Online] = 0;
    evaluateFastCharge(&s, r);
    assert(opd2404_sc8547_policy_report(report, sizeof(report)) > 0u);
    assert(strstr(report, "last_peak_mw=10000") != nullptr);
    if (gClamshellReevalCalls == 0) return 19;
    // 识别期、已识别的快充头和重试等待期均不能抢先请求 9 V。
    s = {};
    r.valid |= (1u<<AdapterSubtype) | (1u<<UsbLimit);
    r.value[Online] = 1;
    r.value[UsbLimit] = 500000;
    evaluateFastCharge(&s,r);
    now += 1999;
    evaluateFastCharge(&s,r);
    assert(s.chg.hvStage == kHvIdle && !s.hvRequests);
    now += 10;
    r.value[AdapterSubtype] = 2;
    evaluateFastCharge(&s,r);
    assert(s.chg.hvStage == kHvIdle && !s.hvRequests && s.chg.targetIclUa <= 2000000);
    r.value[AdapterSubtype] = 0;
    s.retryAt = now + 1000;
    evaluateFastCharge(&s,r);
    assert(s.chg.hvStage == kHvIdle && !s.hvRequests);
    s.retryAt = 0;
    evaluateFastCharge(&s,r);
    assert(s.chg.hvStage == kHvDropIcl);
    auto failed = s;
    r.value[UsbLimit] = 1500000;
    evaluateFastCharge(&failed,r);
    assert(!failed.hvRequests && failed.chg.hvStage == kHvFallback5V);
    r.value[UsbLimit] = 500000;
    evaluateFastCharge(&s,r);
    assert(s.hvRequests == 1 && s.chg.hvStage == kHvWait9V);
    return 0;
}
"""
        )
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "charge_runtime_regression"
            subprocess.run(
                [CXX, "-std=c++17", "-Wall", "-Wextra", "-Wno-address", "-Werror", "-I", str(ROOT),
                 "-x", "c++", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
