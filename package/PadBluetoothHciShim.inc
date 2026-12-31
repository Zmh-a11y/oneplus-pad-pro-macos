// SPDX-License-Identifier: BSD-2-Clause-Patent
// Kernel-side H4 Broadcom/Apple vendor-command compatibility shim for stock
// unmodified macOS bluetoothd + BlueTool over the WCN7850 GENI UART.
//
// 集成 PadBluetoothProto.h 协议引擎，支持：
//   - 4400B 高吞吐 A2DP AAC ACL 大包无损重组与超长帧精确重同步
//   - HFP 16kHz mSBC Wideband Speech（0xFD02 WBS 跟踪 + 0x0428 -> 0x043D 片上转码 + 60B SCO 切片）
//   - AirDrop BLE Continuity（Apple Multi-Adv 0xFD48..0xFD4E、0xFCE9 IRK Resolving List、0x2005 串行化门控）
//   - 500ms QCA IBS 空闲省电状态机
//   - 原装 /usr/sbin/BlueTool 护栏（0xFC2E/0xFC4C/0xFC4E -> status=0x01，0xFC79 -> chip_id=0x85）
#pragma once

#include "PadBluetoothProto.h"

struct PadBtVscShim {
    // 保持大描述符 ATT/L2CAP MTU=512 能力常量
    static constexpr uint16_t kBtLargeDescMtu = 512u;
    static constexpr size_t kTxBufCap = PAD_BT_PKT_MAX;
    static constexpr size_t kRxBufCap = 16384u;
    static constexpr size_t kReplyReserve = 64u;
    // Peak single-tick emission: expire_inflight (7+4+34+34 = 79 B) + lerdy (14 B) +
    // lesec (14 * PAD_BT_LESEC_LINKS_MAX = 56 B) + rand_addr fail CC (7 B) = 156 B; reserve 256 B.
    static constexpr size_t kTickReserve = 256u;

    // 4400B H4 出站帧重组缓冲（/dev/cu.BLTH -> WCN7850）
    uint8_t txBuf[PAD_BT_PKT_MAX];
    size_t txHave;
    size_t txNeed;
    bool txReady;
    bool txDeferred;
    uint32_t txDeferredLen;

    // 16KB 合成/过滤后入站事件 FIFO（shim -> /dev/cu.BLTH）
    uint8_t rxBuf[kRxBufCap];
    size_t rxHead;
    size_t rxLen;

    // 控制器真实入站 H4 帧重组缓冲（WCN7850 -> shim）
    uint8_t rxChipBuf[PAD_BT_PKT_MAX];
    PadBtHostFramer txFramer;
    PadBtChipFramer rxChipFramer;
    PadBtEngine engine;
    PadBtIbs ibs;

    // >60B SCO 出站切片小队列（最多 5 片，覆盖 255B H4 SCO 上限）
    uint8_t scoSlices[6][4u + PAD_BT_SCO_SLICE_MAX];
    uint8_t scoSliceLen[6];
    uint8_t scoSliceHead;
    uint8_t scoSliceCount;

    // 待处理的完整主机帧回调暂存标记
    bool hostFrameComplete;
    uint32_t hostFrameLen;

    bool cmdMaskPatched;

    // 诊断计数与最近已转发标准命令环形历史
    uint32_t vscCount;
    uint32_t vscUnique;
    uint16_t vscOpcodes[24];
    uint32_t stdErrors;
    uint32_t lastStdError;
    uint32_t leSanitizeLogs;
    uint32_t leSanitizedCount;
    uint8_t lastScanEnable;

    struct TxRecord {
        uint16_t opcode;
        uint8_t plen;
        uint8_t params[12];
    };
    TxRecord txRing[16];
    uint32_t txRingPos;

    void reset(uint32_t nowMs = 0u) {
        txHave = 0;
        txNeed = 0;
        txReady = false;
        txDeferred = false;
        txDeferredLen = 0u;
        rxHead = 0;
        rxLen = 0;
        scoSliceHead = 0;
        scoSliceCount = 0;
        hostFrameComplete = false;
        hostFrameLen = 0;
        cmdMaskPatched = false;
        vscCount = 0;
        vscUnique = 0;
        memset(vscOpcodes, 0, sizeof(vscOpcodes));
        stdErrors = 0;
        lastStdError = 0;
        leSanitizeLogs = 0;
        leSanitizedCount = 0;
        lastScanEnable = 0xff;
        txRingPos = 0;
        lastRxNowMs = nowMs;
        for (auto &r : txRing) r = {};
        pad_bt_host_framer_init(&txFramer, txBuf, uint32_t(sizeof(txBuf)));
        pad_bt_chip_framer_init(&rxChipFramer, rxChipBuf, uint32_t(sizeof(rxChipBuf)));
        pad_bt_engine_init(&engine);
        pad_bt_ibs_reset(&ibs, true, nowMs);
    }

    void recordTx(uint16_t opcode, const uint8_t *params, uint8_t plen) {
        TxRecord &r = txRing[txRingPos++ & 15u];
        r.opcode = opcode;
        r.plen = plen;
        const size_t n = plen < sizeof(r.params) ? plen : sizeof(r.params);
        for (size_t i = 0; i < n; ++i) r.params[i] = params[i];
        for (size_t i = n; i < sizeof(r.params); ++i) r.params[i] = 0;
    }

    const TxRecord *findRecentTx(uint16_t opcode) const {
        for (uint32_t k = 1; k <= 16; ++k) {
            const TxRecord &r = txRing[(txRingPos - k) & 15u];
            if (r.opcode == opcode) return &r;
        }
        return nullptr;
    }

    void sanitizeStandardCmd(uint16_t opcode, uint8_t *params, uint8_t plen) {
        if (opcode == 0x200bu && plen == 7u) {
            // HCI_LE_Set_Scan_Parameters：设置随机地址前禁止使用 Own_Address_Type 0x01/0x03
            const uint8_t origOat = params[5];
            if (!pad_bt_has_rand_addr(&engine) && (origOat == 0x01u || origOat == 0x03u)) {
                params[5] = uint8_t(origOat & ~0x01u);
                ++leSanitizedCount;
                if (leSanitizeLogs < 8u) {
                    ++leSanitizeLogs;
                    IOLog("[caihong bt-shim] sanitized 0x200b Own_Address_Type %u -> %u\n",
                          origOat, params[5]);
                }
            }
        } else if (opcode == 0x200cu && plen == 2u) {
            if (params[0] > 1u) params[0] = 1u;
            if (params[1] > 1u) params[1] = 1u;
        } else if (opcode == 0x2042u && plen == 6u) {
            if (params[0] > 1u) params[0] = 1u;
            if (params[1] > 2u) params[1] = 2u;
        } else if (opcode == 0x2041u && plen >= 3u) {
            if (!pad_bt_has_rand_addr(&engine) && (params[0] == 0x01u || params[0] == 0x03u)) {
                params[0] = uint8_t(params[0] & ~0x01u);
                ++leSanitizedCount;
            }
        } else if (opcode == 0x2006u && plen == 15u) {
            if (!pad_bt_has_rand_addr(&engine) && (params[5] == 0x01u || params[5] == 0x03u)) {
                params[5] = uint8_t(params[5] & ~0x01u);
                ++leSanitizedCount;
            }
        } else if (opcode == 0x200du && plen == 25u) {
            if (!pad_bt_has_rand_addr(&engine) && (params[12] == 0x01u || params[12] == 0x03u)) {
                params[12] = uint8_t(params[12] & ~0x01u);
                ++leSanitizedCount;
            }
        } else if (opcode == 0x2043u && plen >= 10u) {
            if (!pad_bt_has_rand_addr(&engine) && (params[1] == 0x01u || params[1] == 0x03u)) {
                params[1] = uint8_t(params[1] & ~0x01u);
                ++leSanitizedCount;
            }
        } else if (opcode == 0x2022u && plen == 6u) {
            // HCI_LE_Set_Data_Length：将 TxOctets 钳制至标准范围 [27, 251]，保障大 HID 描述符协商
            uint16_t txOctets = uint16_t(params[2]) | (uint16_t(params[3]) << 8);
            if (txOctets > 251u) {
                params[2] = 251u;
                params[3] = 0u;
                ++leSanitizedCount;
            } else if (txOctets < 27u) {
                params[2] = 27u;
                params[3] = 0u;
                ++leSanitizedCount;
            }
        } else if (opcode == 0x0c1au && plen == 1u) {
            lastScanEnable = params[0];
        }
    }

    size_t rxAvailable() const { return rxLen; }

    size_t rxFreeSpace() const { return sizeof(rxBuf) - rxLen; }

    bool enqueueRx(const uint8_t *data, size_t len) {
        if (len > sizeof(rxBuf) - rxLen) return false;
        if (!len) return true;
        const size_t tail = (rxHead + rxLen) % sizeof(rxBuf);
        const size_t first = len < sizeof(rxBuf) - tail ? len : sizeof(rxBuf) - tail;
        memcpy(rxBuf + tail, data, first);
        if (len > first) memcpy(rxBuf, data + first, len - first);
        rxLen += len;
        return true;
    }

    static void emitToRxCb(void *ctx, const uint8_t *pkt, uint32_t len) {
        auto *self = static_cast<PadBtVscShim *>(ctx);
        (void)self->enqueueRx(pkt, len);
    }

    static void onHostFrameCb(void *ctx, uint8_t *pkt, uint32_t len) {
        (void)pkt;
        auto *self = static_cast<PadBtVscShim *>(ctx);
        self->hostFrameComplete = true;
        self->hostFrameLen = len;
    }

    static void onChipIbsCb(void *ctx, uint8_t b) {
        auto *self = static_cast<PadBtVscShim *>(ctx);
        pad_bt_ibs_in(&self->ibs, nullptr, nullptr, b);
    }

    static void onChipPktCb(void *ctx, uint8_t *pkt, uint32_t len) {
        auto *self = static_cast<PadBtVscShim *>(ctx);
        if (pkt[0] == 0x04u && len >= 26u && pkt[1] == 0x0eu &&
            pkt[4] == 0x02u && pkt[5] == 0x10u && pkt[6] == 0x00u && !self->cmdMaskPatched) {
            self->cmdMaskPatched = true;
            IOLog("[caihong bt-shim] patched Read_Local_Supported_Commands[18] for 0x0c5a/0x0c5b\n");
        }
        pad_bt_process_chip_pkt(&self->engine, pkt, len, self->lastRxNowMs, emitToRxCb, self);
    }

    static void pushScoSliceCb(void *ctx, const uint8_t *pkt, uint32_t len) {
        auto *self = static_cast<PadBtVscShim *>(ctx);
        if (self->scoSliceCount >= 6u || len > sizeof(self->scoSlices[0])) return;
        const uint8_t idx = uint8_t((self->scoSliceHead + self->scoSliceCount) % 6u);
        memcpy(self->scoSlices[idx], pkt, len);
        self->scoSliceLen[idx] = uint8_t(len);
        self->scoSliceCount++;
    }

    uint32_t lastRxNowMs = 0u;

    // 排空已过滤/合成的入站字节至 /dev/cu.BLTH
    void drainRx(size_t (*deliver)(const uint8_t *, size_t)) {
        while (rxLen) {
            const size_t contig = sizeof(rxBuf) - rxHead;
            const size_t chunk = rxLen < contig ? rxLen : contig;
            const size_t took = deliver(rxBuf + rxHead, chunk);
            if (!took) break;
            rxHead = (rxHead + took) % sizeof(rxBuf);
            rxLen -= took;
        }
    }

    // 处理来自 WCN7850 控制器的真实 H4 入站字节流（经 PadBluetoothProto 重组、改写与路由）
    size_t forwardRealRx(const uint8_t *p, size_t n, size_t (*deliver)(const uint8_t *, size_t), uint32_t nowMs = 0u) {
        if ((uint32_t)(nowMs - lastRxNowMs) < 0x80000000u) lastRxNowMs = nowMs;
        // qbt can offer an ACL body a UART word at a time. A blocked tty
        // cannot make progress from each byte of the next incomplete frame.
        bool produced = false;
        size_t totalAccepted = 0;
        while (totalAccepted < n) {
            // 保留至少一帧最大包长余量，防 rxBuf 溢出丢帧；由 GENI 流控背压自然限速
            if (rxFreeSpace() < PAD_BT_PKT_MAX) {
                drainRx(deliver);
                produced = false;
                if (rxFreeSpace() < PAD_BT_PKT_MAX) break;
            }
            const size_t before = rxLen;
            pad_bt_chip_feed_byte(&rxChipFramer, p[totalAccepted], onChipIbsCb, onChipPktCb, this);
            ++totalAccepted;
            if (rxLen != before) produced = true;
        }
        if (produced) drainRx(deliver);
        return totalAccepted;
    }

    void recordVsc(uint16_t opcode, uint8_t plen) {
        ++vscCount;
        bool seen = false;
        for (uint32_t i = 0; i < vscUnique; ++i) {
            if (vscOpcodes[i] == opcode) { seen = true; break; }
        }
        if (!seen) {
            if (vscUnique < sizeof(vscOpcodes) / sizeof(vscOpcodes[0]))
                vscOpcodes[vscUnique++] = opcode;
            IOLog("[caihong bt-shim] intercepted VSC 0x%04x plen=%u (count=%u)\n",
                  opcode, plen, vscCount);
        }
    }

    // 显式保留原装 BlueTool 固件刷写拦截守卫语义（同步由 PadBluetoothProto.h 执行）
    static bool isBlockedBlueToolFlashVsc(uint16_t opcode) {
        switch (opcode) {
        case 0xfc2e: // Broadcom Download_Minidriver
        case 0xfc4c: // Broadcom Write_RAM
        case 0xfc4e: // Broadcom Launch_RAM
            return true;
        default:
            return false;
        }
    }

    bool loadNextScoSlice() {
        if (scoSliceCount == 0u) return false;
        const uint8_t len = scoSliceLen[scoSliceHead];
        memcpy(txBuf, scoSlices[scoSliceHead], len);
        txHave = len;
        txNeed = len;
        txReady = true;
        scoSliceHead = uint8_t((scoSliceHead + 1u) % 6u);
        scoSliceCount--;
        return true;
    }

    bool hasDeferredInternalWork() const {
        return pad_bt_host_cmd_deferred(&engine);
    }

    bool popInternalCmd(uint32_t nowMs, uint8_t *out, uint32_t *outLen) {
        if (!pad_bt_pop_chip_cmd(&engine, nowMs, out, outLen)) return false;
        pad_bt_ibs_note_tx(&ibs, nowMs);
        return true;
    }

    bool tick(uint32_t nowMs) {
        if ((uint32_t)(nowMs - lastRxNowMs) >= 0x80000000u) nowMs = lastRxNowMs;
        // The engine consumes pending events as it emits them. Reserve the
        // whole batch before changing state, including when the tty is full.
        if (rxFreeSpace() >= kTickReserve)
            pad_bt_engine_tick(&engine, nowMs, emitToRxCb, this);
        return pad_bt_ibs_tick(&ibs, nullptr, nullptr, nowMs);
    }

    bool needsTick() const {
        return pad_bt_engine_needs_tick(&engine) || txDeferred;
    }

    bool hasPendingWork() const {
        return pad_bt_has_pending_work(&engine);
    }

    bool hasPartialFrame() const {
        return txFramer.len > 0u || txFramer.skip > 0u || txDeferred;
    }

    bool hostTxPending() const {
        return txReady || txHave || scoSliceCount || hasPartialFrame() || engine.host_rand_addr_pend;
    }

    // Match the worker's pop/pull constraints. Bytes beyond a fairness limit
    // need another pass, but a held command must wait for the controller.
    bool txRunnable(bool ttyQueued, size_t space) const {
        if (pad_bt_chip_q_head_runnable(&engine) && space >= PAD_BT_CHIP_Q_PKT_MAX) return true;
        if (txReady) return space >= txHave;
        if (scoSliceCount) return space >= scoSliceLen[scoSliceHead];
        if (rxFreeSpace() < kReplyReserve) return false;
        return txDeferred ? !hasDeferredInternalWork() : ttyQueued;
    }

    int processCompletedHostFrame(uint32_t pktLen, uint32_t nowMs) {
        if (txBuf[0] == 0x01u && pktLen >= 4u) {
            const uint16_t opcode = pad_bt_rd16(txBuf + 1u);
            if ((opcode >> 10) == 0x3fu || opcode == 0x0c5au || opcode == 0x0c5bu) {
                recordVsc(opcode, txBuf[3]);
                (void)isBlockedBlueToolFlashVsc(opcode);
            } else {
                sanitizeStandardCmd(opcode, txBuf + 4u, txBuf[3]);
                recordTx(opcode, txBuf + 4u, txBuf[3]);
            }
        }

        const bool sendToChip = pad_bt_process_host_pkt(
            &engine, txBuf, &pktLen, uint32_t(sizeof(txBuf)), nowMs, emitToRxCb, this);
        if (!sendToChip) {
            txHave = 0;
            txNeed = 0;
            txReady = false;
            return 2;
        }

        // 若启用 60B SCO 切片保护且出站 SCO 帧超出 60B，切分为多片依次发送
        if (txBuf[0] == 0x03u && engine.sco_mode == 3u && pktLen >= 4u && txBuf[3] > PAD_BT_SCO_SLICE_MAX) {
            uint8_t rawSco[4u + 255u];
            const uint32_t copyLen = pktLen <= sizeof(rawSco) ? pktLen : uint32_t(sizeof(rawSco));
            memcpy(rawSco, txBuf, copyLen);
            (void)pad_bt_split_sco_tx(rawSco, copyLen, PAD_BT_SCO_SLICE_MAX, pushScoSliceCb, this);
            if (loadNextScoSlice()) {
                pad_bt_ibs_note_tx(&ibs, nowMs);
                return 1;
            }
        }

        txHave = pktLen;
        txNeed = pktLen;
        txReady = true;
        pad_bt_ibs_note_tx(&ibs, nowMs);
        return 1;
    }

    // 从 tty TX FIFO 拉取并重组完整 H4 帧（支持 4400B A2DP 大包、HFP mSBC、Multi-Adv/IRK）。
    // 返回值：0 = 空闲/未拼完/背压等待，1 = 转发 txBuf[0..txHave) 至 WCN7850，2 = 本地已应答。
    int pullFrame(uint32_t (*take)(uint8_t *, uint32_t), uint32_t nowMs = 0u) {
        if (txReady) return 1;
        if (loadNextScoSlice()) return 1;
        // 至少预留 64B 响应空间，避免本地 VSC/Multi-Adv 应答丢弃
        if (rxFreeSpace() < kReplyReserve) return 0;

        if (txDeferred) {
            if (hasDeferredInternalWork()) return 0;
            const uint32_t deferredLen = txDeferredLen;
            txDeferred = false;
            txDeferredLen = 0u;
            return processCompletedHostFrame(deferredLen, nowMs);
        }

        for (unsigned iter = 0; iter < 24u; ++iter) {
            uint8_t chunk[256];
            // 按当前缺口精确读取，避免跨帧超读遗失下一帧字节
            uint32_t want = 1u;
            if (txFramer.skip > 0u) {
                want = txFramer.skip < sizeof(chunk) ? txFramer.skip : uint32_t(sizeof(chunk));
            } else if (txFramer.len > 0u && txFramer.need > txFramer.len) {
                const uint32_t rem = txFramer.need - txFramer.len;
                want = rem < sizeof(chunk) ? rem : uint32_t(sizeof(chunk));
            }
            const uint32_t got = take(chunk, want);
            if (!got) return 0;

            for (uint32_t i = 0; i < got; ++i) {
                hostFrameComplete = false;
                pad_bt_host_feed_byte(&txFramer, chunk[i], onHostFrameCb, this);
                if (!hostFrameComplete) continue;

                const uint32_t pktLen = hostFrameLen;
                // 内部 Multi-Adv/IRK/0x2005 正在执行扫描暂停序列时，延后主机控制命令推进协议状态
                // 防止提前递增 host_cmd_inflight_cnt 导致与内部队列互等；ACL/SCO 音频流不阻塞。
                if (txBuf[0] == 0x01u && hasDeferredInternalWork()) {
                    txDeferred = true;
                    txDeferredLen = pktLen;
                    return 0;
                }
                return processCompletedHostFrame(pktLen, nowMs);
            }
        }
        return 0;
    }

    void consumeForwarded() {
        txHave = 0;
        txNeed = 0;
        txReady = false;
        txDeferred = false;
        txDeferredLen = 0u;
    }
};
