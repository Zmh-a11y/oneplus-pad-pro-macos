# SPDX-License-Identifier: BSD-2-Clause-Patent
"""蓝牙 BLE 5.0 扩展扫描 (0x2042) 对称追踪与边界校验主机单元测试。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(n) for n in ("clang", "gcc", "cc") if shutil.which(n)), None)
CXX = next((shutil.which(n) for n in ("clang++", "g++", "c++") if shutil.which(n)), None)


EXT_SCAN_CPP = r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

static inline void IOLog(const char *, ...) {}
#include "PadBluetoothHciShim.inc"

namespace {

struct Capture {
    std::vector<std::vector<uint8_t>> pkts;
    static void emit(void *ctx, const uint8_t *p, uint32_t n) {
        static_cast<Capture *>(ctx)->pkts.emplace_back(p, p + n);
    }
    void clear() { pkts.clear(); }
};

void drainInternal(PadBtEngine &eng, uint32_t nowMs, std::vector<std::vector<uint8_t>> &cmds,
                   Capture &hostOut, uint8_t failOpLo = 0, uint8_t failOpHi = 0, uint8_t failSt = 0) {
    for (int i = 0; i < 32; ++i) {
        uint8_t cmd[PAD_BT_CHIP_Q_PKT_MAX]{};
        uint32_t clen = 0u;
        if (!pad_bt_pop_chip_cmd(&eng, nowMs, cmd, &clen)) break;
        cmds.emplace_back(cmd, cmd + clen);
        const uint8_t st = (failSt && cmd[1] == failOpLo && cmd[2] == failOpHi) ? failSt : 0x00u;
        uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, cmd[1], cmd[2], st };
        pad_bt_process_chip_pkt(&eng, cc, sizeof(cc), nowMs, Capture::emit, &hostOut);
    }
}

void test_ext_scan_basic_and_disable_when_off() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 1) 关闭态下发 0x2042(0)：本地合成 CC，不下发芯片
    uint8_t off[10] = { 0x01u, 0x42u, 0x20u, 0x06u, 0x00u, 0x00u, 0x00u, 0x00u, 0x00u, 0x00u };
    uint32_t len = sizeof(off);
    assert(!pad_bt_process_host_pkt(&eng, off, &len, sizeof(off), 10u, Capture::emit, &hostOut));
    assert(hostOut.pkts.size() == 1u && hostOut.pkts[0].size() == 7u);
    assert(hostOut.pkts[0][4] == 0x42u && hostOut.pkts[0][5] == 0x20u && hostOut.pkts[0][6] == 0x00u);
    assert(eng.host_le_ext_scan_on == 0u && eng.hw_le_ext_scan_on == 0u);

    // 2) 开启 0x2042(1, dup=2, dur=0x0123, per=0x0456) 并收到 CC
    hostOut.clear();
    uint8_t on[10] = { 0x01u, 0x42u, 0x20u, 0x06u, 0x01u, 0x02u, 0x23u, 0x01u, 0x56u, 0x04u };
    len = sizeof(on);
    assert(pad_bt_process_host_pkt(&eng, on, &len, sizeof(on), 20u, Capture::emit, &hostOut));
    assert(eng.host_le_ext_scan_on == 1u && eng.hw_le_ext_scan_on == 0u);
    assert(eng.host_le_ext_scan_dup == 2u && eng.host_le_ext_scan_dur == 0x0123u && eng.host_le_ext_scan_per == 0x0456u);
    assert(eng.host_ext_scan_q_cnt == 1u && eng.host_scan_q_cnt == 0u);

    uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x42u, 0x20u, 0x00u };
    pad_bt_process_chip_pkt(&eng, cc, sizeof(cc), 25u, Capture::emit, &hostOut);
    assert(eng.hw_le_ext_scan_on == 1u && eng.host_ext_scan_q_cnt == 0u);
    assert(eng.hw_le_scan_on == 0u && eng.host_le_scan_on == 0u); // 传统扫描未受污染
}

void test_2005_serialization_during_ext_scan() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    uint8_t on[10] = { 0x01u, 0x42u, 0x20u, 0x06u, 0x01u, 0x02u, 0x34u, 0x12u, 0x78u, 0x56u };
    uint32_t len = sizeof(on);
    assert(pad_bt_process_host_pkt(&eng, on, &len, sizeof(on), 100u, Capture::emit, &hostOut));
    uint8_t onCc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x42u, 0x20u, 0x00u };
    pad_bt_process_chip_pkt(&eng, onCc, sizeof(onCc), 105u, Capture::emit, &hostOut);
    assert(eng.hw_le_ext_scan_on == 1u);

    // 扩展扫描期间下发 0x2005：必须挂起并按 0x2042(0) -> 0x2005 -> 0x2042(1, 原参数) 串行化
    hostOut.clear();
    uint8_t randCmd[10] = { 0x01u, 0x05u, 0x20u, 0x06u, 0x11u, 0x22u, 0x33u, 0x44u, 0x55u, 0xc9u };
    len = sizeof(randCmd);
    assert(!pad_bt_process_host_pkt(&eng, randCmd, &len, sizeof(randCmd), 110u, Capture::emit, &hostOut));
    assert(eng.host_rand_addr_pend == 1u && hostOut.pkts.empty());

    std::vector<std::vector<uint8_t>> cmds;
    pad_bt_engine_tick(&eng, 120u, Capture::emit, &hostOut);
    drainInternal(eng, 120u, cmds, hostOut);
    assert(cmds.size() == 3u);
    assert(pad_bt_rd16(cmds[0].data() + 1u) == 0x2042u && cmds[0][4] == 0u);
    assert(pad_bt_rd16(cmds[1].data() + 1u) == 0x2005u);
    assert(pad_bt_rd16(cmds[2].data() + 1u) == 0x2042u && cmds[2][4] == 1u);
    assert(cmds[2][5] == 2u && pad_bt_rd16(cmds[2].data() + 6u) == 0x1234u && pad_bt_rd16(cmds[2].data() + 8u) == 0x5678u);
    assert(eng.hw_rand_addr_valid == 1u && eng.hw_le_ext_scan_on == 1u && eng.madv_ext_scan_paused == 0u);
    assert(hostOut.pkts.size() == 1u && pad_bt_rd16(hostOut.pkts[0].data() + 4u) == 0x2005u);

    // 若 0x2005 失败 (0x0c)，芯片保留先前已提交的有效随机地址，且扩展扫描必须恢复
    hostOut.clear();
    cmds.clear();
    uint8_t randCmd2[10] = { 0x01u, 0x05u, 0x20u, 0x06u, 0x21u, 0x22u, 0x33u, 0x44u, 0x55u, 0xcau };
    len = sizeof(randCmd2);
    assert(!pad_bt_process_host_pkt(&eng, randCmd2, &len, sizeof(randCmd2), 200u, Capture::emit, &hostOut));
    pad_bt_engine_tick(&eng, 210u, Capture::emit, &hostOut);
    drainInternal(eng, 210u, cmds, hostOut, 0x05u, 0x20u, 0x0cu);
    assert(cmds.size() == 3u && eng.hw_rand_addr_valid == 1u && eng.hw_rand_addr[0] == 0x11u && eng.hw_le_ext_scan_on == 1u);
    assert(hostOut.pkts.size() == 1u && hostOut.pkts[0][6] == 0x0cu);
}

void test_rlist_and_madv_and_purge_during_ext_scan() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    uint8_t on[10] = { 0x01u, 0x42u, 0x20u, 0x06u, 0x01u, 0x01u, 0x00u, 0x00u, 0x00u, 0x00u };
    uint32_t len = sizeof(on);
    assert(pad_bt_process_host_pkt(&eng, on, &len, sizeof(on), 10u, Capture::emit, &hostOut));
    uint8_t onCc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x42u, 0x20u, 0x00u };
    pad_bt_process_chip_pkt(&eng, onCc, sizeof(onCc), 15u, Capture::emit, &hostOut);

    // 1) Multi-Adv 切地址期间暂停并恢复 0x2042
    uint8_t create[11] = { 0x01u, 0x48u, 0xfdu, 0x07u, 0x01u, 0xaau, 0xbbu, 0xccu, 0xddu, 0xeeu, 0xc5u };
    len = sizeof(create);
    assert(!pad_bt_process_host_pkt(&eng, create, &len, sizeof(create), 20u, Capture::emit, &hostOut));
    uint8_t en[6] = { 0x01u, 0x4du, 0xfdu, 0x02u, 0x01u, 0x01u };
    len = sizeof(en);
    assert(!pad_bt_process_host_pkt(&eng, en, &len, sizeof(en), 21u, Capture::emit, &hostOut));

    std::vector<std::vector<uint8_t>> cmds;
    hostOut.clear();
    pad_bt_engine_tick(&eng, 30u, Capture::emit, &hostOut);
    drainInternal(eng, 30u, cmds, hostOut);
    bool sawExtOff = false, sawExtOn = false, sawRand = false;
    for (const auto &c : cmds) {
        const uint16_t op = pad_bt_rd16(c.data() + 1u);
        if (op == 0x2042u && c[4] == 0u) sawExtOff = true;
        if (op == 0x2042u && c[4] == 1u) sawExtOn = true;
        if (op == 0x2005u) sawRand = true;
    }
    assert(sawExtOff && sawRand && sawExtOn && eng.hw_le_ext_scan_on == 1u);

    // 2) RList (0xFCE9) 更新期间暂停并恢复 0x2042
    uint8_t irkAdd[28]{};
    irkAdd[0] = 0x01u; irkAdd[1] = 0xe9u; irkAdd[2] = 0xfcu; irkAdd[3] = 24u;
    irkAdd[4] = 0x02u;
    for (int i = 0; i < 16; ++i) irkAdd[5 + i] = uint8_t(0xb0 + i);
    irkAdd[22] = 0x01u; irkAdd[27] = 0x06u;
    len = sizeof(irkAdd);
    assert(!pad_bt_process_host_pkt(&eng, irkAdd, &len, sizeof(irkAdd), 50u, Capture::emit, &hostOut));
    cmds.clear();
    pad_bt_engine_tick(&eng, 60u, Capture::emit, &hostOut);
    drainInternal(eng, 60u, cmds, hostOut);
    assert(pad_bt_rd16(cmds.front().data() + 1u) == 0x200au || pad_bt_rd16(cmds.front().data() + 1u) == 0x2042u);
    assert(pad_bt_rd16(cmds.back().data() + 1u) == 0x2042u && cmds.back()[4] == 1u);
    assert(eng.hw_le_ext_scan_on == 1u && eng.rlist_ext_scan_paused == 0u && eng.hw_res_en == 1u);

    // 3) 0x2041 (Extended Scan Parameters) 只清理排队的 0x2042(1)，不误删传统 0x200c(1)
    assert(pad_bt_push_legacy_scan_cmd(&eng, true));
    assert(pad_bt_push_ext_scan_cmd(&eng, true));
    uint8_t p41[12] = { 0x01u, 0x41u, 0x20u, 0x08u, 0x00u, 0x00u, 0x01u, 0x00u, 0x10u, 0x00u, 0x10u, 0x00u };
    len = sizeof(p41);
    assert(pad_bt_process_host_pkt(&eng, p41, &len, sizeof(p41), 80u, Capture::emit, &hostOut));
    assert(eng.chip_q_count == 1u);
    uint8_t popped[PAD_BT_CHIP_Q_PKT_MAX]{};
    uint32_t plen = 0u;
    eng.host_cmd_inflight_cnt = 0u;
    eng.host_le_scan_on = 1u;
    assert(pad_bt_pop_chip_cmd(&eng, 85u, popped, &plen));
    assert(pad_bt_rd16(popped + 1u) == 0x200cu && popped[4] == 1u);

    // 4) RList abort cleanup 排队恢复 0x2042(1)，并在 CC 完成后清零 rlist_ext_scan_paused
    eng.intern_inflight_op = 0u;
    eng.hw_le_ext_scan_on = 0u;
    eng.host_le_ext_scan_on = 1u;
    eng.rlist_ext_scan_paused = 1u;
    pad_bt_rlist_abort_cleanup(&eng);
    assert(eng.rlist_ext_scan_paused == 1u && eng.chip_q_count == 1u);
    assert(pad_bt_pop_chip_cmd(&eng, 90u, popped, &plen));
    assert(pad_bt_rd16(popped + 1u) == 0x2042u && popped[4] == 1u);
    uint8_t extResumeCc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x42u, 0x20u, 0x00u };
    pad_bt_process_chip_pkt(&eng, extResumeCc, sizeof(extResumeCc), 95u, Capture::emit, &hostOut);
    assert(eng.rlist_ext_scan_paused == 0u && eng.hw_le_ext_scan_on == 1u);
}

void test_bounds_timeout_and_shim_sanitize() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 1) 截断或 plen != 6 的畸形 0x2042 不越界也不污染状态
    uint8_t shortCmd[6] = { 0x01u, 0x42u, 0x20u, 0x02u, 0x01u, 0x01u };
    uint32_t len = sizeof(shortCmd);
    assert(pad_bt_process_host_pkt(&eng, shortCmd, &len, sizeof(shortCmd), 10u, Capture::emit, &hostOut));
    assert(eng.host_le_ext_scan_on == 0u && eng.host_ext_scan_q_cnt == 0u);

    uint8_t badPlen[10] = { 0x01u, 0x42u, 0x20u, 0x05u, 0x01u, 0x01u, 0x00u, 0x00u, 0x00u, 0x00u };
    len = sizeof(badPlen);
    assert(pad_bt_process_host_pkt(&eng, badPlen, &len, sizeof(badPlen), 11u, Capture::emit, &hostOut));
    assert(eng.host_le_ext_scan_on == 0u && eng.host_ext_scan_q_cnt == 0u);

    // 2) LE Scan Timeout (0x3e subevent 0x11) 仅收敛扩展扫描镜像：
    //    2a) ext 未开、legacy 开启时，绝不跨类型误清 legacy 扫描状态
    eng.host_le_scan_on = 1u;
    eng.hw_le_scan_on = 1u;
    eng.madv_scan_paused = 1u;
    eng.rlist_scan_paused = 1u;
    eng.host_le_ext_scan_on = 0u;
    eng.hw_le_ext_scan_on = 0u;
    eng.host_ext_scan_q_cnt = 0u;
    uint8_t scanTo[4] = { 0x04u, 0x3eu, 0x01u, 0x11u };
    pad_bt_process_chip_pkt(&eng, scanTo, sizeof(scanTo), 20u, Capture::emit, &hostOut);
    assert(eng.hw_le_scan_on == 1u && eng.host_le_scan_on == 1u);
    assert(eng.madv_scan_paused == 1u && eng.rlist_scan_paused == 1u);

    //    2b) ext 开启且存在在途 host_ext_scan_q_cnt > 0 时，不清 host_le_ext_scan_on
    eng.host_le_ext_scan_on = 1u;
    eng.hw_le_ext_scan_on = 1u;
    eng.host_ext_scan_q_cnt = 1u;
    eng.madv_ext_scan_paused = 1u;
    eng.rlist_ext_scan_paused = 1u;
    pad_bt_process_chip_pkt(&eng, scanTo, sizeof(scanTo), 21u, Capture::emit, &hostOut);
    assert(eng.hw_le_ext_scan_on == 0u && eng.host_le_ext_scan_on == 1u);
    assert(eng.madv_ext_scan_paused == 0u && eng.rlist_ext_scan_paused == 0u);
    assert(eng.hw_le_scan_on == 1u && eng.host_le_scan_on == 1u);

    //    2c) ext 开启且 host_ext_scan_q_cnt == 0 时，清零全部 ext 镜像状态（仍不影响 legacy）
    eng.hw_le_ext_scan_on = 1u;
    eng.host_ext_scan_q_cnt = 0u;
    eng.madv_ext_scan_paused = 1u;
    eng.rlist_ext_scan_paused = 1u;
    pad_bt_process_chip_pkt(&eng, scanTo, sizeof(scanTo), 22u, Capture::emit, &hostOut);
    assert(eng.hw_le_ext_scan_on == 0u && eng.host_le_ext_scan_on == 0u);
    assert(eng.madv_ext_scan_paused == 0u && eng.rlist_ext_scan_paused == 0u);
    assert(eng.hw_le_scan_on == 1u && eng.host_le_scan_on == 1u);
    eng.host_le_scan_on = eng.hw_le_scan_on = eng.madv_scan_paused = eng.rlist_scan_paused = 0u;

    // 3) 内部 0x2042 超时仅释放 madv_ext_scan_paused，不影响仍排队的传统 madv_scan_paused
    eng.intern_inflight_op = 0x2042u;
    eng.intern_inflight_ms = 100u;
    eng.madv_scan_paused = 1u;
    eng.madv_ext_scan_paused = 1u;
    eng.host_le_scan_on = 1u;
    eng.host_cmd_inflight_cnt = 1u;
    eng.host_cmd_inflight_ms = 700u;
    assert(pad_bt_push_legacy_scan_cmd(&eng, true));
    uint8_t dummy[PAD_BT_CHIP_Q_PKT_MAX]{};
    uint32_t dlen = 0u;
    assert(!pad_bt_pop_chip_cmd(&eng, 700u, dummy, &dlen));
    assert(eng.madv_ext_scan_paused == 0u && eng.madv_scan_paused == 1u);
    eng.host_cmd_inflight_cnt = 0u;
    eng.chip_q_head = eng.chip_q_tail = eng.chip_q_count = 0u;
    assert(!pad_bt_pop_chip_cmd(&eng, 700u, dummy, &dlen));
    assert(eng.madv_scan_paused == 0u && eng.madv_ext_scan_paused == 0u);

    // 4) PadBtVscShim::sanitizeStandardCmd 对 0x2042 参数钳制
    PadBtVscShim shim{};
    shim.reset(0u);
    uint8_t params[6] = { 5u, 9u, 0x10u, 0x00u, 0x02u, 0x00u };
    shim.sanitizeStandardCmd(0x2042u, params, 6u);
    assert(params[0] == 1u && params[1] == 2u);
    uint8_t badParams[5] = { 5u, 9u, 0x10u, 0x00u, 0x02u };
    shim.sanitizeStandardCmd(0x2042u, badParams, 5u);
    assert(badParams[0] == 5u && badParams[1] == 9u);

    // 5) clear_links / HCI Reset 清零全部扩展扫描状态
    shim.engine.hw_le_ext_scan_on = 1u;
    shim.engine.host_le_ext_scan_on = 1u;
    shim.engine.host_le_ext_scan_dup = 2u;
    shim.engine.host_le_ext_scan_dur = 99u;
    shim.engine.host_le_ext_scan_per = 77u;
    shim.engine.host_ext_scan_q_bits = 0x55u;
    shim.engine.host_ext_scan_q_cnt = 3u;
    shim.engine.madv_ext_scan_paused = 1u;
    shim.engine.rlist_ext_scan_paused = 1u;
    pad_bt_engine_clear_links(&shim.engine);
    assert(shim.engine.hw_le_ext_scan_on == 0u && shim.engine.host_le_ext_scan_on == 0u);
    assert(shim.engine.host_le_ext_scan_dup == 0u && shim.engine.host_le_ext_scan_dur == 0u);
    assert(shim.engine.host_le_ext_scan_per == 0u && shim.engine.host_ext_scan_q_cnt == 0u);
    assert(shim.engine.madv_ext_scan_paused == 0u && shim.engine.rlist_ext_scan_paused == 0u);

    // 6) 控制器拒绝 0x2042(1) / 0x200c(1) 时必须回滚 host_le_*_scan_on，避免镜像漂移
    {
        PadBtEngine rej{};
        pad_bt_engine_init(&rej);
        Capture out{};
        uint8_t extOn[10] = { 0x01u, 0x42u, 0x20u, 0x06u, 0x01u, 0x01u, 0x00u, 0x00u, 0x00u, 0x00u };
        uint32_t l = sizeof(extOn);
        assert(pad_bt_process_host_pkt(&rej, extOn, &l, sizeof(extOn), 10u, Capture::emit, &out));
        assert(rej.host_le_ext_scan_on == 1u);
        uint8_t ccFail[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x42u, 0x20u, 0x0cu };
        pad_bt_process_chip_pkt(&rej, ccFail, sizeof(ccFail), 15u, Capture::emit, &out);
        assert(rej.hw_le_ext_scan_on == 0u && rej.host_le_ext_scan_on == 0u);

        uint8_t legOn[6] = { 0x01u, 0x0cu, 0x20u, 0x02u, 0x01u, 0x01u };
        l = sizeof(legOn);
        assert(pad_bt_process_host_pkt(&rej, legOn, &l, sizeof(legOn), 20u, Capture::emit, &out));
        assert(rej.host_le_scan_on == 1u);
        uint8_t ccLegFail[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x0cu, 0x20u, 0x0cu };
        pad_bt_process_chip_pkt(&rej, ccLegFail, sizeof(ccLegFail), 25u, Capture::emit, &out);
        assert(rej.hw_le_scan_on == 0u && rej.host_le_scan_on == 0u);
    }

    // 7) 内部停扫超时必须标记 rlist_dirty 并禁止在扫描开启态透传 RList 修改命令
    {
        PadBtEngine rt{};
        pad_bt_engine_init(&rt);
        rt.hw_le_ext_scan_on = 1u;
        rt.host_le_ext_scan_on = 1u;
        rt.intern_inflight_op = 0x2042u;
        rt.intern_inflight_ms = 100u;
        rt.rlist_ext_scan_paused = 1u;
        rt.rlist_dirty = 0u;
        uint8_t rlAdd[7] = { 0x01u, 0x27u, 0x20u, 0x03u, 0x00u, 0x00u, 0x00u };
        assert(pad_bt_push_chip_cmd(&rt, rlAdd, sizeof(rlAdd)));
        uint8_t popped[PAD_BT_CHIP_Q_PKT_MAX]{};
        uint32_t plen = 0u;
        assert(!pad_bt_pop_chip_cmd(&rt, 700u, popped, &plen));
        assert(rt.rlist_dirty == 1u);
        assert(rt.chip_q_count == 0u);
    }
}

} // namespace

int main() {
    test_ext_scan_basic_and_disable_when_off();
    test_2005_serialization_during_ext_scan();
    test_rlist_and_madv_and_purge_during_ext_scan();
    test_bounds_timeout_and_shim_sanitize();
    std::printf("bt_ext_scan_tracking: ALL PASSED\n");
    return 0;
}
"""


class BtExtScanTrackingTests(unittest.TestCase):
    @unittest.skipUnless(CC and CXX, "需要 C11 与 C++17 编译器")
    def test_headers_compile_c11_and_cpp17_zero_warnings(self):
        c_src = '#include "package/PadBluetoothProto.h"\nint main(void) { return 0; }\n'
        cpp_src = (
            "static inline void IOLog(const char *, ...) {}\n"
            '#include "package/PadBluetoothHciShim.inc"\n'
            "int main() { return 0; }\n"
        )
        for comp, std, lang, src in (
            (CC, "-std=c11", "c", c_src),
            (CXX, "-std=c++17", "c++", c_src),
            (CXX, "-std=c++17", "c++", cpp_src),
        ):
            subprocess.run(
                [comp, std, "-Wall", "-Wextra", "-Werror", "-fsyntax-only",
                 "-I", str(ROOT), "-x", lang, "-"],
                input=src,
                text=True,
                check=True,
            )

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_cpp17_ext_scan_tracking_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ext_scan_test.cpp"
            exe = Path(tmp) / "ext_scan_test"
            src.write_text(EXT_SCAN_CPP, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                 "-I", str(ROOT / "package"), str(src), "-o", str(exe)],
                check=True,
            )
            out = subprocess.check_output([str(exe)], text=True, timeout=10)
            self.assertIn("bt_ext_scan_tracking: ALL PASSED", out)


if __name__ == "__main__":
    unittest.main()
