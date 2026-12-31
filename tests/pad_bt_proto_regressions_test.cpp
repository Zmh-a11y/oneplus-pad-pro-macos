// SPDX-License-Identifier: BSD-2-Clause-Patent
// C++17 宿主真实回归测试：PadBluetoothProto.h & PadBluetoothHciShim.inc
// 覆盖 C-P1-14 / C-P1-15 / C-P1-16 / C-P2-17 / C-P2-18 全部状态机缺陷。
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

static inline void IOLog(const char *, ...) {}
#include "package/PadBluetoothHciShim.inc"

namespace {

struct Capture {
    std::vector<std::vector<uint8_t>> pkts;
    static void emit(void *ctx, const uint8_t *p, uint32_t n) {
        static_cast<Capture *>(ctx)->pkts.emplace_back(p, p + n);
    }
    void clear() { pkts.clear(); }
};

static bool send_host_cmd(PadBtEngine &eng, const std::vector<uint8_t> &raw, uint32_t now_ms, Capture &out) {
    uint8_t buf[PAD_BT_PKT_MAX];
    assert(raw.size() <= sizeof(buf));
    std::memcpy(buf, raw.data(), raw.size());
    uint32_t len = static_cast<uint32_t>(raw.size());
    return pad_bt_process_host_pkt(&eng, buf, &len, sizeof(buf), now_ms, Capture::emit, &out);
}

// C-P1-14：内部代发宿主 0x2005 500ms 超时合成失败 CC 且隔离迟到 CC 不错扣 host_cmd_inflight_cnt
static void test_cp1_14_internal_2005_timeout_and_late_cc_isolation() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 先开启传统 LE 扫描，迫使后续 0x2005 走内部串行化队列
    assert(send_host_cmd(eng, {0x01, 0x0c, 0x20, 0x02, 0x01, 0x00}, 10u, hostOut));
    uint8_t scanCc[7] = {0x04, 0x0e, 0x04, 0x01, 0x0c, 0x20, 0x00};
    pad_bt_process_chip_pkt(&eng, scanCc, sizeof(scanCc), 15u, Capture::emit, &hostOut);
    assert(eng.hw_le_scan_on == 1u);

    // 宿主发 0x2005 -> 被拦截挂起
    hostOut.clear();
    assert(!send_host_cmd(eng, {0x01, 0x05, 0x20, 0x06, 0x11, 0x22, 0x33, 0x44, 0x55, 0xc9}, 20u, hostOut));
    assert(eng.host_rand_addr_pend == 1u);

    // tick 推入 [0x200C(0), 0x2005, 0x200C(1)]；pop 第一条 0x200C(0) 并回 CC
    pad_bt_engine_tick(&eng, 25u, Capture::emit, &hostOut);
    uint8_t cmd[PAD_BT_CHIP_Q_PKT_MAX];
    uint32_t clen = 0;
    assert(pad_bt_pop_chip_cmd(&eng, 25u, cmd, &clen));
    assert(pad_bt_rd16(cmd + 1) == 0x200cu && cmd[4] == 0u);
    uint8_t scanOffCc[7] = {0x04, 0x0e, 0x04, 0x01, 0x0c, 0x20, 0x00};
    pad_bt_process_chip_pkt(&eng, scanOffCc, sizeof(scanOffCc), 26u, Capture::emit, &hostOut);

    // pop 第二条内部代发 0x2005，但故意不回 CC，等待 500ms 超时
    assert(pad_bt_pop_chip_cmd(&eng, 30u, cmd, &clen));
    assert(pad_bt_rd16(cmd + 1) == 0x2005u);
    assert(eng.intern_inflight_op == 0x2005u && eng.host_rand_addr_inflight == 1u);

    hostOut.clear();
    pad_bt_engine_tick(&eng, 535u, Capture::emit, &hostOut);
    // 必须向宿主合成失败 CC (opcode=0x2005, status=0x0c) 且递增 timed_out_cc
    assert(eng.intern_inflight_op == 0u);
    assert(eng.host_rand_addr_inflight == 0u);
    assert(eng.host_rand_addr_pend == 0u);
    assert(eng.host_rand_addr_timed_out_cc == 1u);
    bool gotFailCc = false;
    for (const auto &p : hostOut.pkts) {
        if (p.size() == 7u && p[0] == 0x04u && p[1] == 0x0eu &&
            pad_bt_rd16(p.data() + 4) == 0x2005u && p[6] == 0x0cu) {
            gotFailCc = true;
        }
    }
    assert(gotFailCc);

    // 紧接着宿主发送另一条正常标准命令（Read BD_ADDR 0x1009），使 host_cmd_inflight_cnt == 1
    hostOut.clear();
    assert(send_host_cmd(eng, {0x01, 0x09, 0x10, 0x00}, 540u, hostOut));
    assert(eng.host_cmd_inflight_cnt == 1u);

    // 此时迟到的旧 0x2005 CC 到达芯片侧：必须被隔离静默吞掉，绝不能转发或错扣 host_cmd_inflight_cnt
    uint8_t late2005Cc[7] = {0x04, 0x0e, 0x04, 0x01, 0x05, 0x20, 0x00};
    pad_bt_process_chip_pkt(&eng, late2005Cc, sizeof(late2005Cc), 545u, Capture::emit, &hostOut);
    assert(eng.host_rand_addr_timed_out_cc == 0u);
    assert(eng.host_cmd_inflight_cnt == 1u);
    assert(hostOut.pkts.empty());
}

// C-P1-15：宿主扫描命令 CC 丢失 500ms 超时同步清零 host_scan_q_cnt / host_ext_scan_q_cnt
static void test_cp1_15_scan_timeout_clears_scan_queues() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 同时下发传统扫描 0x200C(1) 与扩展扫描 0x2042(1)，均丢失 CC
    assert(send_host_cmd(eng, {0x01, 0x0c, 0x20, 0x02, 0x01, 0x00}, 100u, hostOut));
    assert(send_host_cmd(eng, {0x01, 0x42, 0x20, 0x06, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00}, 105u, hostOut));
    assert(eng.host_cmd_inflight_cnt == 2u);
    assert(eng.host_scan_q_cnt == 1u);
    assert(eng.host_ext_scan_q_cnt == 1u);

    // 超过 500ms 后 tick 必须同步清零全部扫描队列计数，解除对 0x2005 与 RList 的阻断
    pad_bt_engine_tick(&eng, 650u, Capture::emit, &hostOut);
    assert(eng.host_cmd_inflight_cnt == 0u);
    assert(eng.host_scan_q_cnt == 0u);
    assert(eng.host_scan_q_bits == 0u);
    assert(eng.host_ext_scan_q_cnt == 0u);
    assert(eng.host_ext_scan_q_bits == 0u);
    assert(!pad_bt_host_any_scan_q(&eng));
}

// C-P1-16：RList 重挂建连（0x200D / 0x2043）失败或超时向宿主合成失败 LE Connection Complete
static void test_cp1_16_rlist_rearm_conn_failure_synthesizes_event() {
    // 场景 A：0x200D 重挂后控制器 500ms 超时 -> 合成 22B LE Connection Complete (subevent 0x01)
    {
        PadBtEngine eng{};
        pad_bt_engine_init(&eng);
        Capture hostOut{};

        uint8_t connCmd[29];
        std::memset(connCmd, 0, sizeof(connCmd));
        connCmd[0] = 0x01; connCmd[1] = 0x0d; connCmd[2] = 0x20; connCmd[3] = 25;
        connCmd[9] = 0x01; // peer addr type
        connCmd[10] = 0xaa; connCmd[11] = 0xbb; connCmd[12] = 0xcc;
        connCmd[13] = 0xdd; connCmd[14] = 0xee; connCmd[15] = 0xff;
        std::memcpy(eng.last_le_conn_cmd, connCmd, sizeof(connCmd));
        eng.last_le_conn_len = sizeof(connCmd);
        eng.intern_inflight_op = 0x200du;
        eng.intern_inflight_ms = 100u;
        eng.le_conn_creating = true;

        pad_bt_engine_tick(&eng, 650u, Capture::emit, &hostOut);
        assert(!eng.le_conn_creating);
        assert(hostOut.pkts.size() == 1u);
        const auto &ev = hostOut.pkts[0];
        assert(ev.size() == 22u);
        assert(ev[0] == 0x04u && ev[1] == 0x3eu && ev[2] == 19u && ev[3] == 0x01u && ev[4] == 0x3eu);
        assert(ev[8] == 0x01u && ev[9] == 0xaau && ev[14] == 0xffu);
    }

    // 场景 B：0x2043 扩展建连重挂后收到控制器 0x0F Command Status 拒绝 -> 合成 34B Enhanced LE Conn Complete (subevent 0x0a)
    {
        PadBtEngine eng{};
        pad_bt_engine_init(&eng);
        Capture hostOut{};

        uint8_t extConn[20];
        std::memset(extConn, 0, sizeof(extConn));
        extConn[0] = 0x01; extConn[1] = 0x43; extConn[2] = 0x20; extConn[3] = 16;
        extConn[6] = 0x01; // peer addr type
        extConn[7] = 0x10; extConn[8] = 0x20; extConn[9] = 0x30;
        extConn[10] = 0x40; extConn[11] = 0x50; extConn[12] = 0x60;
        std::memcpy(eng.last_le_conn_cmd, extConn, sizeof(extConn));
        eng.last_le_conn_len = sizeof(extConn);
        eng.intern_inflight_op = 0x2043u;
        eng.intern_inflight_ms = 200u;
        eng.le_conn_creating = true;

        uint8_t csErr[7] = {0x04, 0x0f, 0x04, 0x0c, 0x01, 0x43, 0x20};
        pad_bt_process_chip_pkt(&eng, csErr, sizeof(csErr), 210u, Capture::emit, &hostOut);
        assert(!eng.le_conn_creating);
        assert(hostOut.pkts.size() == 1u);
        const auto &ev = hostOut.pkts[0];
        assert(ev.size() == 34u);
        assert(ev[0] == 0x04u && ev[1] == 0x3eu && ev[2] == 31u && ev[3] == 0x0au && ev[4] == 0x0cu);
        assert(ev[8] == 0x01u && ev[9] == 0x10u && ev[14] == 0x60u);
    }

    // 场景 C：1000ms 取消建连超时放弃 -> 合成失败事件
    {
        PadBtEngine eng{};
        pad_bt_engine_init(&eng);
        Capture hostOut{};

        uint8_t connCmd[29];
        std::memset(connCmd, 0, sizeof(connCmd));
        connCmd[0] = 0x01; connCmd[1] = 0x0d; connCmd[2] = 0x20; connCmd[3] = 25;
        std::memcpy(eng.last_le_conn_cmd, connCmd, sizeof(connCmd));
        eng.last_le_conn_len = sizeof(connCmd);
        eng.le_conn_creating = true;
        eng.intern_conn_cancelling = 1u;
        eng.intern_conn_cancel_ms = 100u;
        eng.intern_rearm_conn = 1u;
        eng.rlist_dirty = 1u;

        pad_bt_engine_tick(&eng, 1200u, Capture::emit, &hostOut);
        assert(!eng.le_conn_creating && eng.intern_conn_cancelling == 0u && eng.intern_rearm_conn == 0u);
        assert(hostOut.pkts.size() == 1u && hostOut.pkts[0].size() == 22u && hostOut.pkts[0][3] == 0x01u);
    }
}

// C-P2-17：背靠背流水线 0x2005 + 扫描/建连（CC 未返）不得被降级为公有地址
static void test_cp2_17_pipelined_2005_does_not_downgrade_public_addr() {
    PadBtVscShim shim{};
    shim.reset(0u);
    Capture hostOut{};

    // 初始无随机地址时，0x200B Own_Address_Type=0x01 会被清理为 0x00
    {
        uint8_t params[7] = {0x01, 0x10, 0x00, 0x10, 0x00, 0x01, 0x00};
        shim.sanitizeStandardCmd(0x200bu, params, sizeof(params));
        assert(params[5] == 0x00u);
        assert(shim.leSanitizedCount == 1u);
    }

    // 宿主直发 0x2005（此时 CC 尚未返回）
    assert(send_host_cmd(shim.engine, {0x01, 0x05, 0x20, 0x06, 0x01, 0x02, 0x03, 0x04, 0x05, 0xc0}, 10u, hostOut));
    assert(shim.engine.host_rand_addr_direct_inflight == 1u);
    assert(pad_bt_has_rand_addr(&shim.engine));

    // 背靠背立即下发 0x200B / 0x2041 / 0x200D / 0x2043：均不得降级 Own_Address_Type
    uint8_t scanP[7] = {0x01, 0x10, 0x00, 0x10, 0x00, 0x01, 0x00};
    shim.sanitizeStandardCmd(0x200bu, scanP, sizeof(scanP));
    assert(scanP[5] == 0x01u);

    uint8_t extScanP[8] = {0x03, 0x00, 0x01, 0x01, 0x10, 0x00, 0x10, 0x00};
    shim.sanitizeStandardCmd(0x2041u, extScanP, sizeof(extScanP));
    assert(extScanP[0] == 0x03u);

    uint8_t connP[25]{};
    connP[12] = 0x01u;
    shim.sanitizeStandardCmd(0x200du, connP, sizeof(connP));
    assert(connP[12] == 0x01u);

    uint8_t extConnP[16]{};
    extConnP[1] = 0x03u;
    shim.sanitizeStandardCmd(0x2043u, extConnP, sizeof(extConnP));
    assert(extConnP[1] == 0x03u);
    assert(shim.leSanitizedCount == 1u); // 未发生任何误降级

    // 若该 0x2005 的 CC 返回失败且此前无有效随机地址 -> 回退无效，后续重新保护清理
    uint8_t failCc[7] = {0x04, 0x0e, 0x04, 0x01, 0x05, 0x20, 0x0cu};
    pad_bt_process_chip_pkt(&shim.engine, failCc, sizeof(failCc), 20u, Capture::emit, &hostOut);
    assert(!pad_bt_has_rand_addr(&shim.engine));
    uint8_t scanP2[7] = {0x01, 0x10, 0x00, 0x10, 0x00, 0x01, 0x00};
    shim.sanitizeStandardCmd(0x200bu, scanP2, sizeof(scanP2));
    assert(scanP2[5] == 0x00u);
    assert(shim.leSanitizedCount == 2u);
}

// C-P2-18：RList scan_off 超时计入 rlist_consec_err 并清理暂停标记，4 次触发熔断
static void test_cp2_18_rlist_scan_off_timeout_counts_errors() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    eng.rlist_supported = 1u;
    eng.hw_rlist_cap = 8u;
    eng.host_le_ext_scan_on = 1u;
    eng.hw_le_ext_scan_on = 1u;
    // 放一条待同步的 RList 条目，确保 rlist_dirty 会被重调度
    eng.rlist[0].used = 1u;
    eng.rlist[0].addr_type = 0u;
    eng.rlist[0].addr[0] = 0x11u;
    eng.rlist[0].irk[0] = 0x22u;
    eng.rlist[0].seq = 1u;

    for (uint8_t i = 1u; i <= 4u; ++i) {
        eng.intern_inflight_op = 0x2042u;
        eng.intern_pending_scan_en = 0u;
        eng.intern_inflight_ms = static_cast<uint32_t>(i * 1000u);
        eng.rlist_ext_scan_paused = 1u;
        eng.rlist_dirty = 0u;
        eng.chip_q_count = 0u;
        eng.chip_q_head = 0u;
        eng.chip_q_tail = 0u;

        pad_bt_expire_inflight(&eng, static_cast<uint32_t>(i * 1000u + 550u), Capture::emit, &hostOut);
        assert(eng.intern_inflight_op == 0u);
        assert(eng.rlist_ext_scan_paused == 0u);
        assert(eng.rlist_consec_err == i);
        if (i < 4u) {
            assert(eng.rlist_dirty == 1u);
        } else {
            // 第 4 次超时触发熔断清理，清 rlist_dirty
            assert(eng.rlist_dirty == 0u);
        }
    }

    // 传统扫描 0x200C 同理
    pad_bt_engine_init(&eng);
    eng.rlist_supported = 1u;
    eng.hw_rlist_cap = 8u;
    eng.host_le_scan_on = 1u;
    eng.hw_le_scan_on = 1u;
    eng.intern_inflight_op = 0x200cu;
    eng.intern_pending_scan_en = 0u;
    eng.intern_inflight_ms = 100u;
    eng.rlist_scan_paused = 1u;
    pad_bt_expire_inflight(&eng, 650u, Capture::emit, &hostOut);
    assert(eng.rlist_scan_paused == 0u);
    assert(eng.rlist_consec_err == 1u);
    assert(eng.rlist_dirty == 1u);
}

} // namespace

int main() {
    test_cp1_14_internal_2005_timeout_and_late_cc_isolation();
    test_cp1_15_scan_timeout_clears_scan_queues();
    test_cp1_16_rlist_rearm_conn_failure_synthesizes_event();
    test_cp2_17_pipelined_2005_does_not_downgrade_public_addr();
    test_cp2_18_rlist_scan_off_timeout_counts_errors();
    std::puts("PASS: pad_bt_proto_regressions_test");
    return 0;
}
