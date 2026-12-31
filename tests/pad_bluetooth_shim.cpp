// SPDX-License-Identifier: BSD-2-Clause-Patent
// Scan address selection across fragmented H4 completions, partial reads and resets.
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <algorithm>
#include <vector>
#define IOLog(...) do { if (false) printf(__VA_ARGS__); } while (0)
#include "../package/PadBluetoothHciShim.inc"

static std::vector<uint8_t> out, in;
static size_t accept = SIZE_MAX, attempts;
static size_t deliver(const uint8_t *p, size_t n) {
    ++attempts;
    n = std::min(n, accept);
    out.insert(out.end(), p, p + n);
    return n;
}
static uint32_t take(uint8_t *p, uint32_t n) {
    n = n < in.size() ? n : uint32_t(in.size());
    if (!n) return 0;
    memcpy(p, in.data(), n); in.erase(in.begin(), in.begin() + n);
    return n;
}
static void receive(PadBtVscShim &s, std::vector<uint8_t> e, size_t piece) {
    out.clear();
    for (size_t at = 0; at < e.size();) {
        const size_t accepted = s.forwardRealRx(&e[at], std::min(piece, e.size() - at), deliver);
        assert(accepted > 0);
        at += accepted;
    }
    assert(out == e);                                     // nothing of it is changed on the way
}
// The own address type that the chip sees in 0x2041 and 0x200b when macOS asks for `type`.
static void scan(PadBtVscShim &s, uint8_t type, uint8_t sees) {
    in = {0x01, 0x41, 0x20, 8, type, 0, 1, 0, 0x30, 0, 0x30, 0};
    assert(s.pullFrame(take) == 1 && s.txHave == 12 && s.txBuf[4] == sees); s.consumeForwarded();
    receive(s, {0x04, 0x0e, 4, 1, 0x41, 0x20, 0}, 3);
    in = {0x01, 0x0b, 0x20, 7, 0, 0x30, 0, 0x30, 0, type, 0};
    assert(s.pullFrame(take) == 1 && s.txHave == 11 && s.txBuf[9] == sees); s.consumeForwarded();
    receive(s, {0x04, 0x0e, 4, 1, 0x0b, 0x20, 0}, 3);
}
static void randomAddress(PadBtVscShim &s, uint8_t status, size_t piece) {
    const bool previous = s.engine.hw_rand_addr_valid != 0u;
    in = {0x01, 0x05, 0x20, 6, 1, 2, 3, 4, 5, 0x46};
    assert(s.pullFrame(take) == 1 && s.txHave == 10); s.consumeForwarded();
    assert((s.engine.hw_rand_addr_valid != 0u) == previous);
    receive(s, {0x04, 0x0e, 4, 1, 0x05, 0x20, status}, piece);
}

static std::vector<uint8_t> acl(size_t n) {
    std::vector<uint8_t> data(n, 0xa5);
    data[0] = 2; data[1] = 1; data[2] = 0;
    data[3] = uint8_t(n - 5); data[4] = uint8_t((n - 5) >> 8);
    return data;
}

static void testTxProgress() {
    PadBtVscShim s{};
    s.reset();
    auto packet = acl(4400);
    in.assign(packet.begin(), packet.begin() + 9);
    assert(s.pullFrame(take) == 0 && in.empty());
    assert(s.hostTxPending() && !s.txRunnable(false, 4400) && !s.needsTick());
    in.assign(packet.begin() + 9, packet.end());
    assert(s.txRunnable(true, 4400) && s.pullFrame(take) == 1);
    assert(s.txHave == packet.size() && !memcmp(s.txBuf, packet.data(), packet.size()));
    assert(!s.txRunnable(true, 4399) && s.txRunnable(false, 4400));
    s.consumeForwarded();
    assert(!s.hostTxPending());

    in = acl(9000);
    in.insert(in.end(), {1, 3, 12, 0});
    assert(s.pullFrame(take) == 0 && s.txFramer.skip && !in.empty()); // fairness limit
    assert(!s.txRunnable(false, 4400) && s.txRunnable(true, 4400));
    assert(s.pullFrame(take) == 1 && s.txHave == 4 && s.txBuf[1] == 3 && in.empty());
    assert(s.txFramer.oversize == 1 && !s.hasPartialFrame());

    s.reset();
    in = {3, 1, 0, 61};
    in.resize(65, 0x32);
    assert(s.pullFrame(take) == 1 && s.txHave == 64 && in.empty());
    s.consumeForwarded();
    assert(s.hostTxPending() && !s.txRunnable(false, 4) && s.txRunnable(false, 5));
    assert(s.pullFrame(take) == 1 && s.txHave == 5);
    s.consumeForwarded();
    for (unsigned i = 0; i < 17; ++i) in.insert(in.end(), {1, 0x5a, 0x0c, 0});
    for (unsigned i = 0; i < 16; ++i) assert(s.pullFrame(take) == 2);
    assert(in.size() == 4 && s.txRunnable(true, 4400));
    assert(s.pullFrame(take) == 2 && !s.txRunnable(false, 4400));
}

static void testRxBackpressure() {
    PadBtVscShim s{};
    s.reset();
    out.clear();
    accept = attempts = 0;
    std::vector<uint8_t> expected;
    for (unsigned i = 0; i < 4; ++i) {
        auto packet = acl(4400);
        packet.back() = uint8_t(i);
        expected.insert(expected.end(), packet.begin(), packet.end());
        if (i == 3) {
            assert(s.rxAvailable() == 13200 && attempts <= 3); // no retry per UART word
            assert(s.forwardRealRx(packet.data(), packet.size(), deliver) == 0);
            accept = 17; // retry the untouched packet after a reader makes room
        }
        for (size_t j = 0; j < packet.size(); j += 4)
            assert(s.forwardRealRx(packet.data() + j, 4, deliver) == 4);
    }
    assert(out == expected && !s.rxAvailable()); // includes ring wrap

    // An oversized payload containing a fake completion must be skipped in full.
    auto huge = acl(9000);
    const uint8_t event[] = {4, 0x0e, 4, 1, 5, 0x20, 0};
    memcpy(huge.data() + 17, event, sizeof(event));
    out.clear();
    assert(s.forwardRealRx(huge.data(), huge.size(), deliver) == huge.size());
    assert(!s.engine.hw_rand_addr_valid && out.empty() && s.rxChipFramer.oversize == 1);
    receive(s, {4, 0x0e, 4, 1, 5, 0x20, 0}, 1);
    assert(s.engine.hw_rand_addr_valid);

    s.reset();
    out.clear();
    accept = 0;
    std::vector<uint8_t> full(sizeof(s.rxBuf), 0x7f);
    assert(s.enqueueRx(full.data(), full.size()));
    in = {1, 0x5a, 0x0c, 0};
    assert(s.pullFrame(take) == 0 && in.size() == 4 && !s.txRunnable(true, 4400));
    s.engine.lerdy[0].h1 = 1;
    s.engine.lerdy[0].flags = 1;
    s.engine.lerdy[0].feat_ms = 1000;
    for (auto &slot : s.engine.lesec) {
        slot.h1 = 1;
        slot.req = 2;
    }
    s.engine.host_rand_addr_pend = 1;
    s.tick(1800);
    assert(s.needsTick() && !s.engine.lerdy_inj_len && !s.engine.lesec_injected);
    assert(s.engine.host_rand_addr_pend);
    accept = SIZE_MAX;
    s.drainRx(deliver);
    assert(out == full);
    s.tick(1801);
    const size_t expectedBatch = 14u + 14u * PAD_BT_LESEC_LINKS_MAX + 7u;
    static_assert(PadBtVscShim::kTickReserve >= 156u);
    assert(s.rxAvailable() == expectedBatch && !s.engine.host_rand_addr_pend);
    assert(s.engine.lerdy_inj_len == 1 && s.engine.lesec_injected == PAD_BT_LESEC_LINKS_MAX);
    assert(s.txRunnable(true, 4400) && s.pullFrame(take) == 2 && in.empty());
    s.drainRx(deliver);
    assert(out.size() == full.size() + expectedBatch + 8);
}

static void testDeferredAddress() {
    for (unsigned mode = 0; mode < 3; ++mode) {
        PadBtVscShim s{};
        s.reset();
        out.clear();
        accept = SIZE_MAX;
        s.engine.le_conn_creating = true;
        in = {1, 5, 0x20, 6, 1, 2, 3, 4, 5, 0x46};
        assert(s.pullFrame(take, 10) == 2 && s.hostTxPending());
        s.engine.le_conn_creating = false;
        s.tick(11);
        assert(!s.txRunnable(false, 0) && s.txRunnable(false, 4400));
        uint8_t cmd[PAD_BT_CHIP_Q_PKT_MAX];
        uint32_t len = 0;
        assert(s.popInternalCmd(11, cmd, &len) && len == 10 && cmd[1] == 5);
        in = {1, 3, 12, 0};
        assert(s.pullFrame(take, 12) == 0 && s.txDeferred && in.empty());
        assert(s.needsTick() && !s.txRunnable(true, 4400)); // don't poll a held command
        if (mode == 0) {
            receive(s, {4, 0x0e, 4, 1, 5, 0x20, 0}, 1);
            assert(s.engine.hw_rand_addr_valid);
        } else if (mode == 1) {
            out.clear();
            const std::vector<uint8_t> cs = {4, 0x0f, 4, 0x0c, 1, 5, 0x20};
            for (size_t at = 0; at < cs.size(); ++at)
                assert(s.forwardRealRx(&cs[at], 1, deliver) == 1);
            assert(out == std::vector<uint8_t>({4, 0x0e, 4, 1, 5, 0x20, 0x0c}));
            assert(!s.engine.hw_rand_addr_valid);
        } else {
            assert(!s.popInternalCmd(511, cmd, &len));
            s.tick(512);
            s.tick(513);
            s.drainRx(deliver);
            assert(out == std::vector<uint8_t>({4, 0x0e, 4, 1, 5, 0x20, 0x0c}));
        }
        assert(!s.hasDeferredInternalWork() && s.txRunnable(false, 4400));
        assert(s.pullFrame(take, 514) == 1 && s.txHave == 4 && s.txBuf[1] == 3);
        s.consumeForwarded();
        assert(!s.hostTxPending());
    }
}

static void testScanFailure() {
    for (unsigned mode = 0; mode < 3; ++mode) {
        PadBtVscShim s{};
        s.reset();
        in = {1, 0x0c, 0x20, 2, 1, 0};
        assert(s.pullFrame(take, 10) == 1);
        s.consumeForwarded();
        assert(s.engine.host_scan_q_cnt == 1);
        in = {1, 5, 0x20, 6, 1, 2, 3, 4, 5, 0x46};
        assert(s.pullFrame(take, 11) == 2 && s.hostTxPending());
        uint8_t cmd[PAD_BT_CHIP_Q_PKT_MAX];
        uint32_t len = 0;
        if (mode == 0) {
            receive(s, {4, 0x0f, 4, 0x0c, 1, 0x0c, 0x20}, 1);
        } else if (mode == 1) {
            assert(!s.popInternalCmd(510, cmd, &len)); // scan timed out
        } else {
            out.clear();
            s.tick(1511); // even if the scan was still pending, terminate the held 0x2005
            s.drainRx(deliver);
            assert(out == std::vector<uint8_t>({4, 0x0e, 4, 1, 5, 0x20, 0x0c}));
            assert(!s.hostTxPending());
            continue;
        }
        assert(!s.engine.host_scan_q_cnt && !s.engine.host_cmd_inflight_cnt);
        s.tick(511);
        if (mode == 1) {
            // 超时后保守假定扫描可能已在芯片端生效：必须先下发 0x200C(关扫描) 再发 0x2005。
            assert(s.popInternalCmd(511, cmd, &len) && len == 6 && cmd[1] == 0x0c && cmd[4] == 0);
            out.clear();
            const std::vector<uint8_t> scanOffCc = {4, 0x0e, 4, 1, 0x0c, 0x20, 0};
            for (size_t at = 0; at < scanOffCc.size(); ++at)
                assert(s.forwardRealRx(&scanOffCc[at], 1, deliver, 512) == 1);
            assert(s.popInternalCmd(512, cmd, &len) && len == 10 && cmd[1] == 5);
        } else {
            assert(s.popInternalCmd(511, cmd, &len) && len == 10 && cmd[1] == 5);
        }
    }
}

int main() {
    testTxProgress();
    testRxBackpressure();
    testDeferredAddress();
    testScanFailure();
    for (size_t piece = 1; piece < 9; ++piece)
        for (size_t some : {size_t(1), size_t(3), SIZE_MAX}) {
            static PadBtVscShim s; s = {}; s.reset();
            accept = some;
            scan(s, 3, 2); scan(s, 1, 0); scan(s, 0, 0);
            randomAddress(s, 0x01, piece); scan(s, 3, 2);                       // unsupported: preserve the real error
            randomAddress(s, 0x0c, piece); scan(s, 3, 2);                       // refused: a connection request was pending
            receive(s, {0x04, 0x0e, 4, 1, 0x06, 0x20, 0}, piece); scan(s, 3, 2); // the answer to another command
            receive(s, {0x04, 0x0f, 4, 0, 1, 0x05, 0x20}, piece); scan(s, 3, 2); // Command Status
            randomAddress(s, 0, piece); scan(s, 3, 3); scan(s, 1, 1);
            randomAddress(s, 0x0c, piece); scan(s, 3, 3);                       // the first one still holds
            in = {0x01, 0x03, 0x0c, 0};
            assert(s.pullFrame(take) == 1); s.consumeForwarded();
            receive(s, {0x04, 0x0e, 4, 1, 0x03, 0x0c, 0x0c}, piece);
            scan(s, 3, 3); // refused reset
            in = {0x01, 0x03, 0x0c, 0};
            assert(s.pullFrame(take) == 1); s.consumeForwarded();
            receive(s, {0x04, 0x0e, 4, 1, 0x03, 0x0c, 0}, piece);
            scan(s, 3, 2);
        }
    PadBtVscShim s{};
    s.reset();
    static_assert(sizeof(s.txBuf) == 4400 && sizeof(s.rxChipBuf) == 4400 && sizeof(s.rxBuf) == 16384);
    const uint8_t event[] = {0x04, 0x0e, 4, 1, 0x05, 0x20, 0};
    accept = 6;
    assert(s.forwardRealRx(event, 6, deliver) == 6 && !s.engine.hw_rand_addr_valid);
    assert(s.forwardRealRx(event + 6, 1, deliver) == 1 &&
           s.engine.hw_rand_addr_valid == 1u && s.engine.hw_rand_addr_known == 0u);
    // 0x2005 超时宽限期中队头为 0x2005 时 txRunnable 必须返回 false，防止 worker 忙等自旋。
    s.reset();
    const uint8_t randCmd[10] = {0x01, 0x05, 0x20, 6, 1, 2, 3, 4, 5, 0x46};
    assert(pad_bt_push_chip_cmd(&s.engine, randCmd, sizeof(randCmd)));
    s.engine.host_rand_addr_timed_out_cc = 1u;
    assert(!s.txRunnable(false, 4400));
    s.engine.host_rand_addr_timed_out_cc = 0u;
    assert(s.txRunnable(false, 4400));
    s.reset();
    receive(s, {0x02, 1, 0, 7, 0, 0x04, 0x0e, 4, 1, 0x05, 0x20, 0}, 3);
    assert(!s.engine.hw_rand_addr_valid); // ACL data, not a command completion
    for (unsigned octets : {0u, 27u, 121u, 251u, 512u}) {
        in = {0x01, 0x22, 0x20, 6, 1, 0, uint8_t(octets), uint8_t(octets >> 8), 0, 1};
        assert(s.pullFrame(take) == 1 && s.txHave == 10);
        assert(unsigned(s.txBuf[6] | s.txBuf[7] << 8) == std::clamp(octets, 27u, 251u));
        s.consumeForwarded();
    }
    puts("pad_bluetooth_shim: OK");
}
