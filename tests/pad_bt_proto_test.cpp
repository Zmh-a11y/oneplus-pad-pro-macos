// SPDX-License-Identifier: BSD-2-Clause-Patent
// OnePlus Pad Pro (OPD2404) Track 2 蓝牙协议栈全链路主机单元测试：
//   1) A2DP AAC 4400B 大包重组、超长帧 skip 精确重同步、随机分片抗截断
//   2) HFP 16kHz mSBC Wideband Speech（0xFD02 + 0x0428->0x043D + 0x0F 改写回 0x0428 + 60B SCO 切片）与 8kHz CVSD
//   3) AirDrop BLE Continuity（Apple Multi-Adv 0xFD48..0xFD4E 轮转、0xFCE9 IRK Resolving List、0x2005 扫描期串行化）
//   4) 500ms QCA IBS 空闲省电状态机
//   5) 原装 BlueTool 护栏（0xFC2E/0xFC4C/0xFC4E -> status=0x01；0xFC79 -> chip_id=0x85）与标准 HCI 软修复
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

#include "PadBluetoothProto.h"

namespace {

struct Capture {
    std::vector<std::vector<uint8_t>> pkts;
    static void emit(void *ctx, const uint8_t *p, uint32_t n) {
        auto *c = static_cast<Capture *>(ctx);
        c->pkts.emplace_back(p, p + n);
    }
    static void onPkt(void *ctx, uint8_t *p, uint32_t n) {
        emit(ctx, p, n);
    }
    void clear() { pkts.clear(); }
};

void test_a2dp_4400b_and_oversize_resync() {
    uint8_t buf[PAD_BT_PKT_MAX]{};
    PadBtHostFramer framer{};
    pad_bt_host_framer_init(&framer, buf, sizeof(buf));
    Capture cap{};

    // 1) 4101B 高码率 A2DP AAC ACL 大包（5B 头 + 4096B 负载）按不规则分片喂入
    std::vector<uint8_t> acl(5u + 4096u);
    acl[0] = 0x02u;
    acl[1] = 0x0bu;
    acl[2] = 0x20u;
    acl[3] = 0x00u;
    acl[4] = 0x10u; // 4096
    for (size_t i = 0; i < 4096u; ++i) acl[5u + i] = uint8_t((i * 13u + 7u) & 0xffu);

    size_t pos = 0;
    size_t step = 1;
    while (pos < acl.size()) {
        const size_t take = (acl.size() - pos < step) ? (acl.size() - pos) : step;
        for (size_t i = 0; i < take; ++i)
            pad_bt_host_feed_byte(&framer, acl[pos + i], Capture::onPkt, &cap);
        pos += take;
        step = (step * 7u) % 73u + 1u;
    }
    assert(cap.pkts.size() == 1u);
    assert(cap.pkts[0].size() == 4101u);
    assert(cap.pkts[0] == acl);
    assert(framer.oversize == 0u && framer.stray == 0u);

    // 验证通过协议引擎后 acl_max_tx 正确记录 4101B
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    uint32_t aclLen = uint32_t(cap.pkts[0].size());
    Capture hostOut{};
    assert(pad_bt_process_host_pkt(&eng, cap.pkts[0].data(), &aclLen, PAD_BT_PKT_MAX, 100u, Capture::emit, &hostOut));
    assert(eng.acl_tx == 1u && eng.acl_max_tx == 4101u);

    // 2) 超出 4400B 的畸形帧（5 + 5000B）必须通过 skip 精准丢弃，紧随其后的命令立即恢复同步
    cap.clear();
    std::vector<uint8_t> huge(5u + 5000u, 0x01u); // 负载全部填 0x01，专门检验是否误当成新 CMD 头
    huge[0] = 0x02u;
    huge[1] = 0x0bu;
    huge[2] = 0x20u;
    huge[3] = uint8_t(5000u & 0xffu);
    huge[4] = uint8_t((5000u >> 8) & 0xffu);
    for (uint8_t b : huge) pad_bt_host_feed_byte(&framer, b, Capture::onPkt, &cap);
    assert(cap.pkts.empty());
    assert(framer.oversize == 1u && framer.skip == 0u);

    const uint8_t resetCmd[4] = { 0x01u, 0x03u, 0x0cu, 0x00u };
    for (uint8_t b : resetCmd) pad_bt_host_feed_byte(&framer, b, Capture::onPkt, &cap);
    assert(cap.pkts.size() == 1u);
    assert(cap.pkts[0].size() == 4u && cap.pkts[0][1] == 0x03u && cap.pkts[0][2] == 0x0cu);
}

void test_hfp_msbc_and_cvsd_loop() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 1) 0xFD02 (p[4]=1) 开启 WBS：回复 16B status=0x00 并置位 sco_wbs_hint
    uint8_t wbsOn[5] = { 0x01u, 0x02u, 0xfdu, 0x01u, 0x01u };
    uint32_t len = sizeof(wbsOn);
    assert(!pad_bt_process_host_pkt(&eng, wbsOn, &len, sizeof(wbsOn), 100u, Capture::emit, &hostOut));
    assert(eng.sco_wbs_hint);
    assert(hostOut.pkts.size() == 1u);
    assert(hostOut.pkts[0].size() == 16u);
    assert(hostOut.pkts[0][2] == 0x0du && hostOut.pkts[0][4] == 0x02u && hostOut.pkts[0][5] == 0xfdu && hostOut.pkts[0][6] == 0x00u);

    // 2) 21B HCI_Setup_Synchronous_Connection (0x0428) -> 63B 0x043D（WBS mSBC + HCI 数据通路）
    uint8_t pkt[PAD_BT_PKT_MAX]{};
    pkt[0] = 0x01u;
    pkt[1] = 0x28u; pkt[2] = 0x04u;
    pkt[3] = 17u;
    pkt[4] = 0x0bu; pkt[5] = 0x00u; // handle=0x000b
    pkt[6] = 0x40u; pkt[7] = 0x1fu; // tx_bw=8000
    pkt[10] = 0x40u; pkt[11] = 0x1fu; // rx_bw=8000
    pkt[14] = 0x0du; pkt[15] = 0x00u; // max_latency=13ms
    pkt[16] = 0x60u; pkt[17] = 0x00u; // voice_setting=0x0060 (靠 sco_wbs_hint 触发 mSBC)
    pkt[18] = 0x02u; // retransmission effort
    pkt[19] = 0x3fu; pkt[20] = 0x00u; // packet_type
    len = 21u;
    hostOut.clear();
    assert(pad_bt_process_host_pkt(&eng, pkt, &len, sizeof(pkt), 110u, Capture::emit, &hostOut));
    assert(len == 63u);
    assert(pkt[1] == 0x3du && pkt[2] == 0x04u && pkt[3] == 59u);
    assert(pkt[14] == 0x05u && pkt[19] == 0x05u); // air = mSBC
    assert(pkt[24] == 60u && pkt[26] == 60u);     // codec_frame_size = 60
    assert(pad_bt_rd16(pkt + 28u) == 32000u && pad_bt_rd16(pkt + 32u) == 32000u); // 16kHz 16-bit PCM
    assert(pkt[36] == 0x04u && pkt[41] == 0x04u); // host = Linear PCM
    assert(pkt[46] == 16u && pkt[48] == 16u);     // 16-bit
    assert(pkt[50] == 0x02u && pkt[51] == 0x02u); // 2's complement
    assert(pkt[54] == 0x00u && pkt[55] == 0x00u); // Input/Output_Data_Path = 0x00 (HCI)
    assert(pad_bt_rd16(pkt + 60u) == 0x03bfu);    // 0x0380 | (0x003f & 0x003f)
    assert(eng.sco_enh_pending && eng.sco_enh_xlated == 1u);

    // 3) 入站 Command Status (0x0F) 对 0x043D 原地改写回 0x0428
    uint8_t cs[7] = { 0x04u, 0x0fu, 0x04u, 0x00u, 0x01u, 0x3du, 0x04u };
    hostOut.clear();
    pad_bt_process_chip_pkt(&eng, cs, sizeof(cs), 120u, Capture::emit, &hostOut);
    assert(!eng.sco_enh_pending);
    assert(hostOut.pkts.size() == 1u);
    assert(hostOut.pkts[0][5] == 0x28u && hostOut.pkts[0][6] == 0x04u);

    // 4) 0x2C Synchronous_Connection_Complete + 0x13 NOCP + SCO 60B 切片
    uint8_t scc[20]{};
    scc[0] = 0x04u; scc[1] = 0x2cu; scc[2] = 17u; scc[3] = 0x00u;
    scc[4] = 0x12u; scc[5] = 0x00u; // sco handle 0x0012
    scc[15] = 60u; scc[17] = 60u; scc[19] = 0x03u;
    pad_bt_process_chip_pkt(&eng, scc, sizeof(scc), 130u, Capture::emit, &hostOut);
    assert(eng.sco_conn_hdl == 0x0012u && eng.sco_tx_pkt_len == 60u && eng.sco_rx_pkt_len == 60u);

    uint8_t nocp[8] = { 0x04u, 0x13u, 0x05u, 0x01u, 0x12u, 0x00u, 0x02u, 0x00u };
    pad_bt_process_chip_pkt(&eng, nocp, sizeof(nocp), 140u, Capture::emit, &hostOut);
    assert(eng.sco_nocp == 2u);

    std::vector<uint8_t> bigSco(4u + 125u, 0x5au);
    bigSco[0] = 0x03u; bigSco[1] = 0x12u; bigSco[2] = 0x00u; bigSco[3] = 125u;
    Capture slices{};
    const uint32_t chunks = pad_bt_split_sco_tx(bigSco.data(), uint32_t(bigSco.size()), 60u, Capture::emit, &slices);
    assert(chunks == 3u && slices.pkts.size() == 3u);
    assert(slices.pkts[0].size() == 64u && slices.pkts[0][3] == 60u);
    assert(slices.pkts[1].size() == 64u && slices.pkts[1][3] == 60u);
    assert(slices.pkts[2].size() == 9u && slices.pkts[2][3] == 5u);

    // 5) 0xFD02 (p[4]=0) 关闭 WBS + vs=0x0060 -> CVSD (air=0x02, host_bw=16000)
    uint8_t wbsOff[5] = { 0x01u, 0x02u, 0xfdu, 0x01u, 0x00u };
    len = sizeof(wbsOff);
    assert(!pad_bt_process_host_pkt(&eng, wbsOff, &len, sizeof(wbsOff), 200u, Capture::emit, &hostOut));
    assert(!eng.sco_wbs_hint);
    uint8_t nbsIn[21]{};
    nbsIn[0] = 0x01u; nbsIn[1] = 0x28u; nbsIn[2] = 0x04u; nbsIn[3] = 17u;
    nbsIn[4] = 0x0bu; nbsIn[16] = 0x60u; nbsIn[19] = 0x3fu;
    uint8_t nbsOut[63]{};
    assert(pad_bt_build_enh_sco_from_0428(nbsIn, sizeof(nbsIn), false, 1u, nbsOut) == 63u);
    assert(nbsOut[14] == 0x02u && nbsOut[19] == 0x02u); // CVSD
    assert(pad_bt_rd16(nbsOut + 28u) == 16000u && nbsOut[36] == 0x04u);
    assert(nbsOut[54] == 0x00u && nbsOut[55] == 0x00u);
}

static void drainInternalWithOk(PadBtEngine &eng, uint32_t nowMs, std::vector<uint16_t> &opsOut, Capture &hostOut) {
    for (int guard = 0; guard < 32; ++guard) {
        uint8_t cmd[PAD_BT_CHIP_Q_PKT_MAX]{};
        uint32_t clen = 0u;
        if (!pad_bt_pop_chip_cmd(&eng, nowMs, cmd, &clen)) break;
        const uint16_t op = pad_bt_rd16(cmd + 1u);
        opsOut.push_back(op);
        uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, cmd[1], cmd[2], 0x00u };
        pad_bt_process_chip_pkt(&eng, cc, sizeof(cc), nowMs, Capture::emit, &hostOut);
    }
}

void test_airdrop_ble_multi_adv_irk_and_2005_serialization() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 1) 开启主机 LE 扫描（hw_le_scan_on = 1）
    uint8_t scanOn[6] = { 0x01u, 0x0cu, 0x20u, 0x02u, 0x01u, 0x01u };
    uint32_t len = sizeof(scanOn);
    assert(pad_bt_process_host_pkt(&eng, scanOn, &len, sizeof(scanOn), 100u, Capture::emit, &hostOut));
    uint8_t scanCc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x0cu, 0x20u, 0x00u };
    pad_bt_process_chip_pkt(&eng, scanCc, sizeof(scanCc), 105u, Capture::emit, &hostOut);
    assert(eng.hw_le_scan_on == 1u && eng.host_le_scan_on == 1u);

    // 2) 扫描期下发主机 0x2005 随机地址：必须挂起，由 tick 串行化 0x200C(0) -> 0x2005 -> 0x200C(1)
    uint8_t randCmd[10] = { 0x01u, 0x05u, 0x20u, 0x06u, 0x11u, 0x22u, 0x33u, 0x44u, 0x55u, 0xc6u };
    len = sizeof(randCmd);
    hostOut.clear();
    assert(!pad_bt_process_host_pkt(&eng, randCmd, &len, sizeof(randCmd), 110u, Capture::emit, &hostOut));
    assert(eng.host_rand_addr_pend == 1u && hostOut.pkts.empty());

    pad_bt_engine_tick(&eng, 120u, Capture::emit, &hostOut);
    std::vector<uint16_t> ops{};
    drainInternalWithOk(eng, 120u, ops, hostOut);
    assert(ops.size() == 3u && ops[0] == 0x200cu && ops[1] == 0x2005u && ops[2] == 0x200cu);
    assert(eng.hw_rand_addr_valid == 1u && eng.hw_le_scan_on == 1u);
    // 只有 0x2005 的真实 CC 透传给主机，内部暂停/恢复扫描 CC 被干净吸收
    assert(hostOut.pkts.size() == 1u && pad_bt_rd16(hostOut.pkts[0].data() + 4u) == 0x2005u);

    // 3) Apple Multi-Adv (0xFD48..0xFD4E)：创建两个 Continuity 广播实例并验证 400ms 轮转
    hostOut.clear();
    uint8_t create1[11] = { 0x01u, 0x48u, 0xfdu, 0x07u, 0x01u, 0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xc1 };
    len = sizeof(create1);
    assert(!pad_bt_process_host_pkt(&eng, create1, &len, sizeof(create1), 200u, Capture::emit, &hostOut));
    assert(hostOut.pkts.size() == 1u && hostOut.pkts[0].size() == 8u && hostOut.pkts[0][7] == 1u);

    uint8_t create2[11] = { 0x01u, 0x48u, 0xfdu, 0x07u, 0x01u, 0x10, 0x20, 0x30, 0x40, 0x50, 0xc2 };
    len = sizeof(create2);
    assert(!pad_bt_process_host_pkt(&eng, create2, &len, sizeof(create2), 201u, Capture::emit, &hostOut));
    assert(hostOut.pkts.size() == 2u && hostOut.pkts[1][7] == 2u);

    uint8_t data1[10] = { 0x01u, 0x4bu, 0xfdu, 0x06u, 0x01u, 0x04u, 0x03u, 0xffu, 0x4cu, 0x00u };
    len = sizeof(data1);
    assert(!pad_bt_process_host_pkt(&eng, data1, &len, sizeof(data1), 202u, Capture::emit, &hostOut));
    uint8_t data2[10] = { 0x01u, 0x4bu, 0xfdu, 0x06u, 0x02u, 0x04u, 0x03u, 0xffu, 0x4cu, 0x00u };
    len = sizeof(data2);
    assert(!pad_bt_process_host_pkt(&eng, data2, &len, sizeof(data2), 203u, Capture::emit, &hostOut));

    uint8_t en1[6] = { 0x01u, 0x4du, 0xfdu, 0x02u, 0x01u, 0x01u };
    len = sizeof(en1);
    assert(!pad_bt_process_host_pkt(&eng, en1, &len, sizeof(en1), 204u, Capture::emit, &hostOut));
    uint8_t en2[6] = { 0x01u, 0x4du, 0xfdu, 0x02u, 0x02u, 0x01u };
    len = sizeof(en2);
    assert(!pad_bt_process_host_pkt(&eng, en2, &len, sizeof(en2), 205u, Capture::emit, &hostOut));

    ops.clear();
    hostOut.clear();
    pad_bt_engine_tick(&eng, 210u, Capture::emit, &hostOut);
    drainInternalWithOk(eng, 210u, ops, hostOut);
    assert(eng.hw_adv_on == 1u && eng.madv_active_idx == 0u);
    assert(eng.madv_cc_ok >= 5u && eng.madv_cc_err == 0u);

    // 400ms 后自动轮转到第 2 个广播实例
    ops.clear();
    pad_bt_engine_tick(&eng, 620u, Capture::emit, &hostOut);
    drainInternalWithOk(eng, 620u, ops, hostOut);
    assert(eng.hw_adv_on == 1u && eng.madv_active_idx == 1u);

    // 4) 0xFCE9 IRK Resolving List：Add -> 0x2027 + 0x204E + 0x202D(1)
    uint8_t irkAdd[28]{};
    irkAdd[0] = 0x01u; irkAdd[1] = 0xe9u; irkAdd[2] = 0xfcu; irkAdd[3] = 24u;
    irkAdd[4] = 0x02u; // Add IRK
    for (int i = 0; i < 16; ++i) irkAdd[5 + i] = uint8_t(0xa0 + i);
    irkAdd[21] = 0x00u; // public addr
    irkAdd[22] = 0x01u; irkAdd[23] = 0x02u; irkAdd[24] = 0x03u;
    irkAdd[25] = 0x04u; irkAdd[26] = 0x05u; irkAdd[27] = 0x06u;
    len = sizeof(irkAdd);
    assert(!pad_bt_process_host_pkt(&eng, irkAdd, &len, sizeof(irkAdd), 700u, Capture::emit, &hostOut));
    assert(eng.rlist_adds == 1u && eng.rlist_dirty == 1u);

    ops.clear();
    pad_bt_engine_tick(&eng, 710u, Capture::emit, &hostOut);
    drainInternalWithOk(eng, 710u, ops, hostOut);
    bool saw2027 = false, saw204e = false, saw202d = false;
    for (uint16_t op : ops) {
        if (op == 0x2027u) saw2027 = true;
        if (op == 0x204eu) saw204e = true;
        if (op == 0x202du) saw202d = true;
    }
    assert(saw2027 && saw204e && saw202d);
    assert(eng.hw_res_en == 1u && eng.rlist_hw_ok >= 3u && eng.hw_le_scan_on == 1u);
}

struct IbsHarness {
    PadBtIbs ibs{};
    uint32_t nowMs = 0u;
    std::vector<uint8_t> txBytes{};
    std::vector<uint8_t> rxQueue{};
    static void tx1(void *ctx, uint8_t b) { static_cast<IbsHarness *>(ctx)->txBytes.push_back(b); }
    static bool rx1(void *ctx, uint8_t *out) {
        auto *h = static_cast<IbsHarness *>(ctx);
        if (h->rxQueue.empty()) return false;
        *out = h->rxQueue.front();
        h->rxQueue.erase(h->rxQueue.begin());
        return true;
    }
    static void feedRx(void *ctx, uint8_t b) {
        auto *h = static_cast<IbsHarness *>(ctx);
        const PadBtIbsOps ops = makeOps();
        pad_bt_ibs_in(&h->ibs, &ops, h, b);
    }
    static uint32_t now(void *ctx) { return static_cast<IbsHarness *>(ctx)->nowMs; }
    static void pauseUs(void *ctx, uint32_t) { static_cast<IbsHarness *>(ctx)->nowMs += 50u; }
    static PadBtIbsOps makeOps() { return { tx1, rx1, feedRx, now, pauseUs }; }
};

void test_ibs_500ms_idle_state_machine() {
    IbsHarness h{};
    const PadBtIbsOps ops = IbsHarness::makeOps();
    pad_bt_ibs_reset(&h.ibs, true, 1000u);
    assert(h.ibs.idle_ms == 500u && h.ibs.tx == 0u && h.ibs.rx == 0u);

    // 主机发唤醒 0xFD，芯片回 0xFC -> tx=2 (awake)
    h.nowMs = 1000u;
    h.rxQueue.push_back(PAD_BT_IBS_WAKE_ACK);
    assert(pad_bt_ibs_wake(&h.ibs, &ops, &h));
    assert(h.ibs.tx == 2u && h.ibs.wake_out == 1u && h.ibs.ack_in == 1u);
    assert(h.txBytes.size() == 1u && h.txBytes[0] == PAD_BT_IBS_WAKE_IND);

    // 499ms 未达阈值不休眠
    h.nowMs = 1499u;
    assert(!pad_bt_ibs_tick(&h.ibs, &ops, &h, h.nowMs));
    assert(h.ibs.tx == 2u && h.ibs.slp_out == 0u);

    // 满 500ms 准确发 0xFE 休眠
    h.nowMs = 1500u;
    assert(pad_bt_ibs_tick(&h.ibs, &ops, &h, h.nowMs));
    assert(h.ibs.tx == 0u && h.ibs.slp_out == 1u);
    assert(h.txBytes.back() == PAD_BT_IBS_SLEEP_IND);

    // 芯片侧发 0xFD 唤醒 -> 自动回 0xFC 且 rx=1；芯片发 0xFE -> rx=0
    pad_bt_ibs_in(&h.ibs, &ops, &h, PAD_BT_IBS_WAKE_IND);
    assert(h.ibs.rx == 1u && h.ibs.ack_out == 1u && h.txBytes.back() == PAD_BT_IBS_WAKE_ACK);
    pad_bt_ibs_in(&h.ibs, &ops, &h, PAD_BT_IBS_SLEEP_IND);
    assert(h.ibs.rx == 0u && h.ibs.slp_in == 1u);

    // 无响应唤醒 3 次后自动安全降级关闭 IBS 绝不卡死
    h.rxQueue.clear();
    assert(!pad_bt_ibs_wake(&h.ibs, &ops, &h));
    assert(!h.ibs.on && h.ibs.fallback_off == 1u && h.ibs.wake_retry == 2u);
}

void test_bluetool_guards_and_std_softfixes() {
    PadBtEngine eng{};
    pad_bt_engine_init(&eng);
    Capture hostOut{};

    // 1) 不可破坏的 BlueTool 刷固件拦截护栏：0xFC2E / 0xFC4C / 0xFC4E -> status=0x01
    const uint16_t blocked[3] = { 0xfc2eu, 0xfc4cu, 0xfc4eu };
    for (uint16_t op : blocked) {
        hostOut.clear();
        uint8_t cmd[4] = { 0x01u, uint8_t(op & 0xffu), uint8_t(op >> 8), 0x00u };
        uint32_t len = sizeof(cmd);
        assert(!pad_bt_process_host_pkt(&eng, cmd, &len, sizeof(cmd), 10u, Capture::emit, &hostOut));
        assert(hostOut.pkts.size() == 1u && hostOut.pkts[0].size() == 7u);
        assert(hostOut.pkts[0][6] == 0x01u);
    }

    // 2) 0xFC79 -> 16B status=0x00 且 chip_id=0x85（BCM4355 匹配原装 BlueTool）
    hostOut.clear();
    uint8_t fc79[4] = { 0x01u, 0x79u, 0xfcu, 0x00u };
    uint32_t len = sizeof(fc79);
    assert(!pad_bt_process_host_pkt(&eng, fc79, &len, sizeof(fc79), 20u, Capture::emit, &hostOut));
    assert(hostOut.pkts.size() == 1u && hostOut.pkts[0].size() == 16u);
    assert(hostOut.pkts[0][6] == 0x00u && hostOut.pkts[0][7] == 0x85u);

    // 3) 其他未知 Broadcom VSC -> 16B (plen=0x0d) status=0x00
    hostOut.clear();
    uint8_t unkVsc[5] = { 0x01u, 0x99u, 0xfdu, 0x01u, 0x42u };
    len = sizeof(unkVsc);
    assert(!pad_bt_process_host_pkt(&eng, unkVsc, &len, sizeof(unkVsc), 30u, Capture::emit, &hostOut));
    assert(hostOut.pkts.size() == 1u && hostOut.pkts[0].size() == 16u);
    assert(hostOut.pkts[0][2] == 0x0du && hostOut.pkts[0][6] == 0x00u);

    // 4) 0x2001 LE_Set_Event_Mask 高 5 字节清零 + 0x0C6D p[5]=0
    uint8_t maskCmd[12] = { 0x01u, 0x01u, 0x20u, 0x08u, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff };
    len = sizeof(maskCmd);
    assert(pad_bt_process_host_pkt(&eng, maskCmd, &len, sizeof(maskCmd), 40u, Capture::emit, &hostOut));
    assert(maskCmd[4] == 0x7fu && maskCmd[5] == 0xfeu && maskCmd[6] == 0x87u);
    for (int i = 7; i < 12; ++i) assert(maskCmd[i] == 0x00u);

    uint8_t leHost[6] = { 0x01u, 0x6du, 0x0cu, 0x02u, 0x01u, 0x01u };
    len = sizeof(leHost);
    assert(pad_bt_process_host_pkt(&eng, leHost, &len, sizeof(leHost), 50u, Capture::emit, &hostOut));
    assert(leHost[5] == 0x00u);

    // 5) 已知 LE 句柄：出站 PB=10 -> 00，入站 ISO 0x05 -> ACL 0x02
    pad_bt_track_le_handle(&eng, 0x0040u, true);
    uint8_t leAclTx[9] = { 0x02u, 0x40u, 0x20u, 0x04u, 0x00u, 0x00u, 0x00u, 0x04u, 0x00u };
    len = sizeof(leAclTx);
    assert(pad_bt_process_host_pkt(&eng, leAclTx, &len, sizeof(leAclTx), 60u, Capture::emit, &hostOut));
    assert((leAclTx[2] & 0x30u) == 0x00u && eng.pb_fix == 1u);

    hostOut.clear();
    uint8_t isoRx[9] = { 0x05u, 0x40u, 0x20u, 0x04u, 0x00u, 0x00u, 0x00u, 0x04u, 0x00u };
    pad_bt_process_chip_pkt(&eng, isoRx, sizeof(isoRx), 70u, Capture::emit, &hostOut);
    assert(eng.iso_fix == 1u && hostOut.pkts.size() == 1u && hostOut.pkts[0][0] == 0x02u);

    // 6) 0x1002 byte 18 置位 0x0C
    hostOut.clear();
    uint8_t supCmds[71]{};
    supCmds[0] = 0x04u; supCmds[1] = 0x0eu; supCmds[2] = 68u; supCmds[3] = 0x01u;
    supCmds[4] = 0x02u; supCmds[5] = 0x10u; supCmds[6] = 0x00u;
    pad_bt_process_chip_pkt(&eng, supCmds, sizeof(supCmds), 80u, Capture::emit, &hostOut);
    assert(hostOut.pkts.size() == 1u && (hostOut.pkts[0][25] & 0x0cu) == 0x0cu);
}

} // namespace

int main() {
    test_a2dp_4400b_and_oversize_resync();
    test_hfp_msbc_and_cvsd_loop();
    test_airdrop_ble_multi_adv_irk_and_2005_serialization();
    test_ibs_500ms_idle_state_machine();
    test_bluetool_guards_and_std_softfixes();
    std::printf("pad_bt_proto_test: ALL PASSED\n");
    return 0;
}
