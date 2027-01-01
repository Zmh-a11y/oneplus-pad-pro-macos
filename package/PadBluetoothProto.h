/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * OnePlus Pad Pro (OPD2404 / SM8650 + WCN7850) 零内核依赖蓝牙协议引擎：
 *   - 4400B H4 双向无损组帧器（A2DP AAC 高码率大包 + 超长帧 skip 精确重同步）
 *   - HFP 16kHz mSBC / 8kHz CVSD 引擎（0xFD02 WBS 跟踪 + 0x0428 -> 0x043D 片上转码翻译 + 60B SCO 切片）
 *   - AirDrop BLE Continuity 支持（Apple Multi-Adv 0xFD48..0xFD4E、0xFCE9 IRK Resolving List、0x2005 串行化门控）
 *   - 500ms QCA IBS（In-Band Sleep）空闲省电状态机
 *   - macOS 原装 /usr/sbin/BlueTool 护栏（0xFC2E/0xFC4C/0xFC4E -> 0x01；0xFC79 -> chip_id=0x85）
 *   - 标准 HCI 软修复、LE ACL PB/ISO 边界修正、BLE 5.0+ lerdy / lesec 外设辅助
 *
 * 本头文件同时兼容 -std=c11 与 -std=c++17（-Wall -Wextra -Werror 零警告），
 * 由内核态 PadBluetoothHciShim.inc / PadBluetooth.cpp 与主机态单测共享单一真值源。
 */
#ifndef PAD_BLUETOOTH_PROTO_H
#define PAD_BLUETOOTH_PROTO_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

#define PAD_BT_PKT_MAX           4400u
#define PAD_BT_TTY_FIFO_MIN      32768u
#define PAD_BT_LARGE_DESC_MTU    512u
#define PAD_BT_SCO_SLICE_MAX     60u
#define PAD_BT_LE_HANDLES_MAX    8u
#define PAD_BT_LERDY_LINKS_MAX   8u
#define PAD_BT_LESEC_LINKS_MAX   4u
#define PAD_BT_STRAY_SAMPLE_MAX  16u
#define PAD_BT_VSC_SLOTS         64u
#define PAD_BT_ERR_SLOTS         32u

/* QCA IBS（In-Band Sleep）单字节带内信令与 500ms 空闲省电阈值 */
#define PAD_BT_IBS_WAKE_ACK      0xfcu
#define PAD_BT_IBS_WAKE_IND      0xfdu
#define PAD_BT_IBS_SLEEP_IND     0xfeu
#define PAD_BT_IBS_IDLE_MS       500u
#define PAD_BT_IBS_RETRY_MS      100u
#define PAD_BT_IBS_MAX_RETRIES   3u

/* Apple Continuity Multi-Adv & IRK Resolving List 容量上限 */
#define PAD_BT_MULTI_ADV_MAX     8u
#define PAD_BT_CHIP_Q_MAX        32u
#define PAD_BT_CHIP_Q_PKT_MAX    64u
#define PAD_BT_ADV_ROTATE_MS     400u
#define PAD_BT_RAND_CC_GRACE_MS  50u
#define PAD_BT_FAL_MAX           16u
#define PAD_BT_RLIST_MAX         32u

/* BlueTool 原装芯片标识（BCM4355，匹配 WCN7850 LMP subversion 0x4d 以跳过固件刷写） */
#define PAD_BT_BLUETOOL_CHIP_ID  0x85u

/* 需要对端应答的 ATT 请求位掩码（Core 5.4 Vol 3 Part F 3.4.8） */
#define PAD_BT_ATT_REQ_MASK \
    ((1ULL << 0x02) | (1ULL << 0x04) | (1ULL << 0x06) | (1ULL << 0x08) | \
     (1ULL << 0x0a) | (1ULL << 0x0c) | (1ULL << 0x0e) | (1ULL << 0x10) | \
     (1ULL << 0x12) | (1ULL << 0x16) | (1ULL << 0x18) | (1ULL << 0x20))
#define PAD_BT_ATT_RSP_MASK ((PAD_BT_ATT_REQ_MASK << 1) | (1ULL << 0x01))

static inline uint16_t pad_bt_rd16(const uint8_t *p) {
    return (uint16_t)((uint32_t)p[0] | ((uint32_t)p[1] << 8));
}

static inline bool pad_bt_elapsed_ge(uint32_t now_ms, uint32_t since_ms, uint32_t thresh_ms) {
    const uint32_t delta = (uint32_t)(now_ms - since_ms);
    return delta < 0x80000000u && delta >= thresh_ms;
}

/* ---- 1. HFP 16kHz mSBC / 8kHz CVSD：0x0428 -> 0x043D 翻译与 SCO 切片 ---- */

/*
 * 将传统 21B HCI_Setup_Synchronous_Connection (0x0428) 翻译为 63B Core 5.4
 * HCI_Enhanced_Setup_Synchronous_Connection (0x043D)，显式指定 HCI 数据通路
 * （Input_Data_Path = 0x00, Output_Data_Path = 0x00），使 macOS bluetoothd
 * 通过 /dev/cu.BLTH 的 H4 0x03 SCO 收发 Linear PCM，由 WCN7850 片上完成 mSBC/CVSD 编解码。
 *
 * sco_mode:
 *   1 / 3 = WBS 走片上 mSBC (air=0x05) <-> 16kHz 16-bit Linear PCM (host=0x04, 32000 B/s)
 *           NBS 走片上 CVSD (air=0x02) <-> 8kHz 16-bit Linear PCM (host=0x04, 16000 B/s)
 *   2     = WBS 透传调试模式（air=0x03, host=0x03, 8000 B/s）
 *   4     = 强制 NBS CVSD（air=0x02, host=0x04, 16000 B/s）
 */
static inline uint32_t pad_bt_build_enh_sco_from_0428(const uint8_t *in, uint32_t in_len,
                                                      bool wbs_hint, uint8_t sco_mode,
                                                      uint8_t out[63]) {
    if (!in || !out || in_len < 21u || in[0] != 0x01u ||
        pad_bt_rd16(in + 1u) != 0x0428u || in[3] != 17u) {
        return 0u;
    }
    const uint16_t vs = pad_bt_rd16(in + 16u);
    const bool is_wbs = (((vs & 0x0003u) == 0x0003u) || wbs_hint) && (sco_mode != 4u);
    const bool transparent_hci = is_wbs && (sco_mode == 2u);
    memset(out, 0, 63u);
    out[0] = 0x01u;
    out[1] = 0x3du; /* 0x043D HCI_Enhanced_Setup_Synchronous_Connection */
    out[2] = 0x04u;
    out[3] = 59u;

    /* Connection_Handle (2B) + Tx/Rx_Bandwidth (8B) */
    memcpy(out + 4u, in + 4u, 10u);
    if (is_wbs) {
        /* 保证 WBS 空中带宽固定为 8000 B/s */
        out[6] = 0x40u; out[7] = 0x1fu; out[8] = 0x00u; out[9] = 0x00u;
        out[10] = 0x40u; out[11] = 0x1fu; out[12] = 0x00u; out[13] = 0x00u;
    }

    /* 空中编码格式：0x05=mSBC, 0x03=Transparent, 0x02=CVSD */
    const uint8_t air_fmt = transparent_hci ? 0x03u : (is_wbs ? 0x05u : 0x02u);
    out[14] = air_fmt;
    out[19] = air_fmt;

    /* Tx / Rx Codec_Frame_Size = 60B */
    out[24] = 60u;
    out[26] = 60u;

    /* 主机侧带宽：WBS PCM = 32000 B/s，Transparent = 8000 B/s，NBS CVSD PCM = 16000 B/s */
    const uint32_t host_bw = transparent_hci ? 8000u : (is_wbs ? 32000u : 16000u);
    out[28] = (uint8_t)(host_bw & 0xffu);
    out[29] = (uint8_t)((host_bw >> 8) & 0xffu);
    out[32] = (uint8_t)(host_bw & 0xffu);
    out[33] = (uint8_t)((host_bw >> 8) & 0xffu);

    /* 主机侧编码格式：0x04=Linear PCM，Transparent 时为 0x03 */
    const uint8_t host_fmt = transparent_hci ? 0x03u : 0x04u;
    out[36] = host_fmt;
    out[41] = host_fmt;

    /* Input / Output Coded_Data_Size：Linear PCM 16-bit，Transparent 8-bit */
    const uint8_t data_bits = transparent_hci ? 8u : 16u;
    out[46] = data_bits;
    out[48] = data_bits;

    /* Input / Output PCM_Data_Format：0x02 (2's complement)，Transparent 0x00 */
    const uint8_t pcm_fmt = transparent_hci ? 0x00u : 0x02u;
    out[50] = pcm_fmt;
    out[51] = pcm_fmt;

    /* 强制走 HCI 音频数据通路（0x00 = HCI），避免高通控制器走 PCM/I2S 硬件引脚 */
    out[54] = 0x00u;
    out[55] = 0x00u;

    /* Max_Latency (2B) */
    out[58] = in[14];
    out[59] = in[15];

    /* Packet_Types (2B)：WBS 强制对齐 0x0380 | (pkt_type & 0x003F) 以使用 2-EV3 mSBC 帧 */
    const uint16_t raw_pt = pad_bt_rd16(in + 19u);
    const uint16_t eff_pt = (is_wbs && !transparent_hci)
        ? (uint16_t)(0x0380u | (raw_pt & 0x003fu))
        : raw_pt;
    out[60] = (uint8_t)(eff_pt & 0xffu);
    out[61] = (uint8_t)((eff_pt >> 8) & 0xffu);

    /* Retransmission_Effort (1B) */
    out[62] = in[18];
    return 63u;
}

typedef void (*PadBtEmitFn)(void *ctx, const uint8_t *pkt, uint32_t len);

/*
 * 将超出 slice_max（默认 60B）的 H4 0x03 SCO 数据包按 slice_max 切片发出，
 * 每片保留 2 字节连接句柄与状态标志头，确保单次 SCO 负载不超过控制器缓冲上限。
 */
static inline uint32_t pad_bt_split_sco_tx(const uint8_t *pkt, uint32_t len,
                                           uint8_t slice_max,
                                           PadBtEmitFn emit, void *ctx) {
    if (!pkt || len < 4u || pkt[0] != 0x03u || !emit) return 0u;
    const uint32_t payload_len = (uint32_t)pkt[3];
    if (4u + payload_len > len) return 0u;
    if (slice_max == 0u || slice_max > PAD_BT_SCO_SLICE_MAX) slice_max = PAD_BT_SCO_SLICE_MAX;
    if (payload_len <= (uint32_t)slice_max) {
        emit(ctx, pkt, 4u + payload_len);
        return 1u;
    }
    uint32_t chunks = 0u;
    uint32_t off = 0u;
    uint8_t frame[4u + PAD_BT_SCO_SLICE_MAX];
    frame[0] = 0x03u;
    frame[1] = pkt[1];
    frame[2] = pkt[2];
    while (off < payload_len) {
        const uint32_t rem = payload_len - off;
        const uint32_t take = rem < (uint32_t)slice_max ? rem : (uint32_t)slice_max;
        frame[3] = (uint8_t)take;
        memcpy(frame + 4u, pkt + 4u + off, take);
        emit(ctx, frame, 4u + take);
        off += take;
        chunks++;
    }
    return chunks;
}

/* ---- 2. 对称 QCA IBS 500ms 空闲省电状态机 ---- */

typedef struct {
    bool     on;
    uint8_t  tx;           /* 0 = asleep, 1 = waking, 2 = awake */
    uint8_t  rx;           /* 0 = asleep, 1 = awake */
    uint8_t  _pad;
    uint32_t idle_ms;      /* 空闲转入睡眠阈值（默认 PAD_BT_IBS_IDLE_MS = 500ms） */
    uint32_t last_tx_ms;
    uint32_t wake_out;
    uint32_t wake_retry;
    uint32_t ack_in;
    uint32_t wake_in;
    uint32_t ack_out;
    uint32_t slp_in;
    uint32_t slp_out;
    uint32_t fallback_off;
    uint32_t max_wake_ms;
} PadBtIbs;

typedef struct {
    void     (*tx1)(void *ctx, uint8_t b);
    bool     (*rx1)(void *ctx, uint8_t *out_b);
    void     (*feed_rx)(void *ctx, uint8_t b);
    uint32_t (*now_ms)(void *ctx);
    void     (*pause_us)(void *ctx, uint32_t us);
} PadBtIbsOps;

static inline void pad_bt_ibs_reset(PadBtIbs *s, bool arm, uint32_t now_ms) {
    if (!s) return;
    memset(s, 0, sizeof(*s));
    s->on = arm;
    s->tx = 0u;
    s->rx = 0u;
    s->idle_ms = PAD_BT_IBS_IDLE_MS;
    s->last_tx_ms = now_ms;
}

static inline void pad_bt_ibs_note_tx(PadBtIbs *s, uint32_t now_ms) {
    if (!s || !s->on) return;
    s->tx = 2u;
    s->last_tx_ms = now_ms;
}

static inline void pad_bt_ibs_in(PadBtIbs *s, const PadBtIbsOps *ops, void *ctx, uint8_t b) {
    if (!s) return;
    if (b == PAD_BT_IBS_WAKE_IND) {
        s->wake_in++;
        s->rx = 1u;
        if (ops && ops->tx1) ops->tx1(ctx, PAD_BT_IBS_WAKE_ACK);
        s->ack_out++;
    } else if (b == PAD_BT_IBS_SLEEP_IND) {
        s->slp_in++;
        s->rx = 0u;
    } else if (b == PAD_BT_IBS_WAKE_ACK) {
        s->ack_in++;
        if (s->tx == 1u) {
            s->tx = 2u;
            if (ops && ops->now_ms) s->last_tx_ms = ops->now_ms(ctx);
        }
    }
}

static inline bool pad_bt_ibs_wake(PadBtIbs *s, const PadBtIbsOps *ops, void *ctx) {
    if (!s || !s->on) return true;
    const uint32_t t0 = (ops && ops->now_ms) ? ops->now_ms(ctx) : 0u;
    if (s->tx == 2u) {
        s->last_tx_ms = t0;
        return true;
    }
    s->tx = 1u;
    for (uint32_t k = 0u; k < PAD_BT_IBS_MAX_RETRIES && s->tx == 1u; ++k) {
        if (ops && ops->tx1) ops->tx1(ctx, PAD_BT_IBS_WAKE_IND);
        s->wake_out++;
        if (k > 0u) s->wake_retry++;
        const uint32_t tk = (ops && ops->now_ms) ? ops->now_ms(ctx) : 0u;
        while (s->tx == 1u) {
            uint8_t b = 0u;
            if (ops && ops->rx1 && ops->rx1(ctx, &b)) {
                if (ops->feed_rx) ops->feed_rx(ctx, b);
                continue;
            }
            const uint32_t now = (ops && ops->now_ms) ? ops->now_ms(ctx) : (tk + PAD_BT_IBS_RETRY_MS);
            if (pad_bt_elapsed_ge(now, tk, PAD_BT_IBS_RETRY_MS)) break;
            if (ops && ops->pause_us) ops->pause_us(ctx, 20u);
        }
    }
    if (s->tx == 2u) {
        const uint32_t now = (ops && ops->now_ms) ? ops->now_ms(ctx) : t0;
        const uint32_t dt = (uint32_t)(now - t0);
        if (dt < 0x80000000u && dt > s->max_wake_ms) s->max_wake_ms = dt;
        s->last_tx_ms = now;
        return true;
    }
    s->on = false;
    s->tx = 0u;
    s->fallback_off++;
    return false;
}

static inline bool pad_bt_ibs_tick(PadBtIbs *s, const PadBtIbsOps *ops, void *ctx, uint32_t now_ms) {
    if (!s || !s->on || s->tx != 2u) return false;
    const uint32_t now = (ops && ops->now_ms) ? ops->now_ms(ctx) : now_ms;
    const uint32_t thr = s->idle_ms ? s->idle_ms : PAD_BT_IBS_IDLE_MS;
    if (pad_bt_elapsed_ge(now, s->last_tx_ms, thr)) {
        if (ops && ops->tx1) ops->tx1(ctx, PAD_BT_IBS_SLEEP_IND);
        s->tx = 0u;
        s->slp_out++;
        return true;
    }
    return false;
}

/* ---- 3. 4400B H4 双向无损组帧器（含超长帧 skip 精确重同步） ---- */

static inline uint32_t pad_bt_h4_hdr_len(uint8_t type) {
    switch (type) {
    case 0x01u: return 4u; /* CMD: 1 + op(2) + plen(1) */
    case 0x02u: return 5u; /* ACL: 1 + hdl(2) + dlen(2) */
    case 0x03u: return 4u; /* SCO: 1 + hdl(2) + dlen(1) */
    case 0x04u: return 3u; /* EVT: 1 + code(1) + plen(1) */
    case 0x05u: return 5u; /* ISO: 1 + hdl(2) + dlen14(2) */
    default:    return 0u;
    }
}

static inline uint32_t pad_bt_h4_pkt_len(const uint8_t *p, uint32_t n) {
    if (!p || n == 0u) return 1u;
    const uint32_t hdr = pad_bt_h4_hdr_len(p[0]);
    if (!hdr) return 0u;
    if (n < hdr) return hdr;
    switch (p[0]) {
    case 0x01u:
    case 0x03u:
        return 4u + (uint32_t)p[3];
    case 0x02u:
        return 5u + (uint32_t)pad_bt_rd16(p + 3u);
    case 0x04u:
        return 3u + (uint32_t)p[2];
    case 0x05u:
        return 5u + ((uint32_t)pad_bt_rd16(p + 3u) & 0x3fffu);
    default:
        return 0u;
    }
}

typedef struct {
    uint8_t *buf;
    uint32_t cap;
    uint32_t len;
    uint32_t need;
    uint32_t skip;
    uint32_t stray;
    uint32_t oversize;
} PadBtHostFramer;

typedef struct {
    uint8_t *buf;
    uint32_t cap;
    uint32_t len;
    uint32_t need;
    uint32_t skip;
    uint32_t stray;
    uint32_t oversize;
    uint8_t  stray_sample[PAD_BT_STRAY_SAMPLE_MAX];
    uint32_t stray_sample_n;
} PadBtChipFramer;

static inline void pad_bt_host_framer_init(PadBtHostFramer *f, uint8_t *buf, uint32_t cap) {
    memset(f, 0, sizeof(*f));
    f->buf = buf;
    f->cap = cap;
}

static inline void pad_bt_host_framer_reset(PadBtHostFramer *f) {
    f->len = 0u;
    f->need = 0u;
    f->skip = 0u;
}

static inline void pad_bt_chip_framer_init(PadBtChipFramer *f, uint8_t *buf, uint32_t cap) {
    memset(f, 0, sizeof(*f));
    f->buf = buf;
    f->cap = cap;
}

static inline void pad_bt_chip_framer_reset(PadBtChipFramer *f) {
    f->len = 0u;
    f->need = 0u;
    f->skip = 0u;
}

static inline void pad_bt_host_feed_byte(PadBtHostFramer *f, uint8_t b,
                                         void (*on_pkt)(void *ctx, uint8_t *p, uint32_t n),
                                         void *ctx) {
    if (f->skip != 0u) {
        f->skip--;
        return;
    }
    if (f->len == 0u) {
        if (b != 0x01u && b != 0x02u && b != 0x03u && b != 0x05u) {
            f->stray++;
            return;
        }
        if (f->cap == 0u) {
            f->oversize++;
            return;
        }
        f->buf[0] = b;
        f->len = 1u;
        f->need = pad_bt_h4_hdr_len(b);
        return;
    }
    if (f->len < f->cap) f->buf[f->len++] = b;
    const uint32_t hdr = pad_bt_h4_hdr_len(f->buf[0]);
    if (f->len == hdr) {
        const uint32_t want = pad_bt_h4_pkt_len(f->buf, f->len);
        if (want == 0u || want > f->cap) {
            /* 精准跳过剩余超长负载字节再恢复同步，避免残帧字节破坏 H4 流边界 */
            f->oversize++;
            f->skip = (want > f->len) ? (want - f->len) : 0u;
            f->len = 0u;
            f->need = 0u;
            return;
        }
        f->need = want;
    }
    if (f->len >= hdr && f->len == f->need) {
        if (on_pkt) on_pkt(ctx, f->buf, f->len);
        f->len = 0u;
        f->need = 0u;
    }
}

static inline void pad_bt_chip_record_stray(PadBtChipFramer *f, uint8_t b) {
    f->stray++;
    if (f->stray_sample_n < PAD_BT_STRAY_SAMPLE_MAX) {
        f->stray_sample[f->stray_sample_n++] = b;
    }
}

static inline void pad_bt_chip_feed_byte(PadBtChipFramer *f, uint8_t b,
                                         void (*on_ibs)(void *ctx, uint8_t b),
                                         void (*on_pkt)(void *ctx, uint8_t *p, uint32_t n),
                                         void *ctx) {
    if (f->skip != 0u) {
        f->skip--;
        return;
    }
    if (f->len == 0u) {
        if (b >= PAD_BT_IBS_WAKE_ACK && b <= PAD_BT_IBS_SLEEP_IND) {
            if (on_ibs) on_ibs(ctx, b);
            return;
        }
        if (b != 0x02u && b != 0x03u && b != 0x04u && b != 0x05u) {
            pad_bt_chip_record_stray(f, b);
            return;
        }
        if (f->cap == 0u) {
            f->oversize++;
            return;
        }
        f->buf[0] = b;
        f->len = 1u;
        f->need = pad_bt_h4_hdr_len(b);
        return;
    }
    if (f->len == 1u && f->buf[0] == 0x04u) {
        /* 合法 HCI 事件码：0x01..0x59（含 Encryption Change v2）以及 0xFF 厂商事件 */
        if (b == 0x00u || (b > 0x59u && b != 0xffu)) {
            pad_bt_chip_record_stray(f, 0x04u);
            f->len = 0u;
            f->need = 0u;
            if (b >= PAD_BT_IBS_WAKE_ACK && b <= PAD_BT_IBS_SLEEP_IND) {
                if (on_ibs) on_ibs(ctx, b);
            } else {
                pad_bt_chip_record_stray(f, b);
            }
            return;
        }
    }
    if (f->len < f->cap) f->buf[f->len++] = b;
    const uint32_t hdr = pad_bt_h4_hdr_len(f->buf[0]);
    if (f->len == hdr) {
        const uint32_t want = pad_bt_h4_pkt_len(f->buf, f->len);
        if (want == 0u || want > f->cap) {
            f->oversize++;
            f->skip = (want > f->len) ? (want - f->len) : 0u;
            f->len = 0u;
            f->need = 0u;
            return;
        }
        f->need = want;
    }
    if (f->len >= hdr && f->len == f->need) {
        if (on_pkt) on_pkt(ctx, f->buf, f->len);
        f->len = 0u;
        f->need = 0u;
    }
}

/* ---- 4. 标准 HCI 软修复返回参数长度表（status 字节之后的长度） ---- */

static inline int pad_bt_soft_ret_len(uint16_t op) {
    switch (op) {
    case 0x0c5au: case 0x2007u: case 0x200fu: case 0x2029u: case 0x203bu:
        return 1;
    case 0x203au: case 0x204au:
        return 2;
    case 0x0c23u: case 0x2002u:
        return 3;
    case 0x2023u: case 0x204bu:
        return 4;
    case 0x1005u:
        return 7;
    case 0x2003u: case 0x201cu: case 0x202fu:
        return 8;
    /* 仅含 status 的标准控制命令（返回字节数为 0） */
    case 0x0c01u: case 0x0c05u: case 0x0c0au: case 0x0c13u: case 0x0c14u: case 0x0c16u:
    case 0x0c18u: case 0x0c1au: case 0x0c1cu: case 0x0c1eu: case 0x0c20u: case 0x0c24u:
    case 0x0c26u: case 0x0c31u: case 0x0c33u: case 0x0c3au: case 0x0c43u: case 0x0c45u:
    case 0x0c47u: case 0x0c52u: case 0x0c56u: case 0x0c58u: case 0x0c5bu: case 0x0c63u:
    case 0x0c6du: case 0x0c79u: case 0x0c7au: case 0x0c81u: case 0x0c82u:
    /* Never synthesize success for 0x2005: address selection depends on the actual result. */
    case 0x2001u: case 0x2006u: case 0x2008u: case 0x2009u: case 0x200au:
    case 0x200bu: case 0x200cu: case 0x2010u: case 0x2011u: case 0x2012u: case 0x2022u:
    case 0x2024u: case 0x2027u: case 0x2028u: case 0x202bu: case 0x202du: case 0x202eu:
    case 0x2031u: case 0x2035u: case 0x2036u: case 0x2037u: case 0x2038u: case 0x2039u:
    case 0x203cu: case 0x203du: case 0x2041u: case 0x2042u: case 0x204du: case 0x204eu:
    case 0x2063u: case 0x2074u: case 0x207du:
        return 0;
    default:
        return -1;
    }
}

/* ---- 5. 主机/芯片协议引擎结构（Multi-Adv + IRK + HFP mSBC + BlueTool 护栏 + lerdy/lesec） ---- */

typedef struct {
    uint32_t h1;       /* handle + 1（0 表示空闲） */
    uint32_t feat_ms;  /* Remote Features 到达时刻（ms） */
    uint32_t flags;    /* b0=DLE, b1=2M, b2=real DLC, b3=real PHY, b4=host GATT/SMP started */
    uint32_t step;     /* 0..3 */
} PadBtLeRdySlot;

typedef struct {
    uint32_t h1;       /* handle + 1（0 表示空闲） */
    uint32_t enc;      /* 已加密标志 */
    uint32_t in_acl;   /* 该链路上已收到的入站 ACL 计数 */
    uint32_t req;      /* 未决主机 ATT 请求操作码 + 1 */
    uint32_t att_h;    /* ATT 属性句柄 */
    uint32_t req_ms;   /* ATT 请求发出时刻（ms） */
    uint32_t done;     /* 已注入合成 ATT Error 标志 */
    uint32_t late;     /* 被拒绝的 ATT 操作码 + 1（用于丢弃迟到重复响应） */
} PadBtLeSecSlot;

typedef struct {
    uint16_t op;
    uint8_t  last_plen;
    uint8_t  reply_st;
    uint32_t count;
    uint8_t  first_p4[4];
} PadBtVscStat;

typedef struct {
    uint16_t op;
    uint8_t  status;
    uint8_t  soft_fixed;
    uint32_t count;
} PadBtChipErrStat;

typedef struct {
    uint8_t used;
    uint8_t addr_type;
    uint8_t addr[6];
} PadBtFalEntry;

typedef struct {
    uint8_t  used;
    uint8_t  addr_type;
    uint8_t  addr[6];
    uint8_t  irk[16];
    uint32_t seq;
} PadBtRlistEntry;

typedef struct {
    uint8_t  used;
    uint8_t  enabled;
    uint8_t  has_addr;
    uint8_t  adv_type;
    uint8_t  chan_map;
    uint8_t  data_len;
    uint8_t  sr_len;
    uint8_t  pad0;
    uint16_t min_int;
    uint16_t max_int;
    uint8_t  addr[6];
    uint8_t  data[31];
    uint8_t  sr[31];
} PadBtMultiAdvSlot;

typedef struct {
    uint8_t len;
    uint8_t rlist_owned;
    uint8_t pkt[PAD_BT_CHIP_Q_PKT_MAX];
} PadBtChipCmdSlot;

typedef struct pad_bt_engine {
    /* 运行配置 */
    uint8_t  bcm_chipid;       /* 默认 0x85（OPD2404 原装 BlueTool 跳过固件刷新） */
    bool     lerdy_enabled;    /* BLE 5.0+ DLC/2M 链路就绪辅助 */
    uint32_t lesec_wait_ms;    /* 默认 1500ms（0 表示关闭） */
    uint8_t  lesec_err;        /* 默认 0x05（Insufficient Authentication） */
    uint8_t  lefix_mask;       /* b0=subrate, b1=0c31/0c33, b2=0c6d sim=0, b5=2001 高5B清零（默认 0x27） */
    uint8_t  le_feat_clear;    /* 0x2003 CC 屏蔽：b0=LE 2M, b1=DLE */
    uint8_t  madv_disabled;    /* 1 = 暂停 Multi-Adv 轮转 */
    bool     le_conn_creating; /* 0x200D/0x2043 连接建立进行中 */
    uint8_t  sco_mode;         /* 0=透传0x0428, 1=翻译0x0428->0x043D, 2=透明调试, 3=模式1+60B切片, 4=强制CVSD */
    bool     sco_wbs_hint;     /* 由 0xFD02 (BD_VSC_ENA_WBS) 置位 */
    bool     sco_enh_pending;  /* 下一个 0x0F (0x043D) 改写回 0x0428 */
    bool     sco_fc_pending;   /* 吸收内部下发的 0x0C2F 完成事件 */

    /* 活跃 LE 句柄追踪 */
    uint16_t le_handles[PAD_BT_LE_HANDLES_MAX];
    uint32_t le_handle_count;

    /* BLE lerdy / lesec 状态槽 */
    PadBtLeRdySlot lerdy[PAD_BT_LERDY_LINKS_MAX];
    uint32_t lerdy_inj_len;
    uint32_t lerdy_inj_phy;
    uint32_t lerdy_real_len;
    uint32_t lerdy_real_phy;
    uint32_t lerdy_host_started;

    PadBtLeSecSlot lesec[PAD_BT_LESEC_LINKS_MAX];
    uint32_t lesec_injected;
    uint32_t lesec_dropped_late;

    /* 协议诊断计数 */
    uint32_t host_cmds;
    uint32_t vsc_local;
    uint32_t soft_fix;
    uint32_t chip_evts;
    uint32_t soc_logs;
    uint32_t acl_tx;
    uint32_t acl_rx;
    uint32_t acl_max_tx;
    uint32_t sco_tx;
    uint32_t sco_rx;
    uint32_t sco_enh_xlated;
    uint32_t iso_fix;
    uint32_t pb_fix;
    uint32_t conn_evts;
    uint32_t enc_evts;

    /* HFP / SCO 遥测 */
    uint32_t sco_setup_cmds;
    uint16_t sco_last_op;
    uint16_t sco_last_voice_setting;
    uint8_t  sco_flow_ctrl_en;
    uint8_t  sco_buf_len;
    uint16_t sco_buf_num;
    uint16_t sco_conn_hdl;    /* 0xffff = 无活跃 SCO 链路 */
    uint8_t  sco_conn_status;
    uint8_t  sco_air_mode;
    uint16_t sco_tx_pkt_len;
    uint16_t sco_rx_pkt_len;
    uint32_t sco_nocp;

    /* VSC 与芯片错误统计 */
    PadBtVscStat     vsc_stats[PAD_BT_VSC_SLOTS];
    uint32_t         vsc_stat_count;
    uint32_t         vsc_stat_overflow;
    PadBtChipErrStat chip_errs[PAD_BT_ERR_SLOTS];
    uint32_t         chip_err_count;
    uint32_t         chip_err_overflow;

    /* AirDrop BLE Continuity Multi-Adv（0xFD48..0xFD4E -> 标准 Legacy LE Adv） */
    PadBtMultiAdvSlot madv[PAD_BT_MULTI_ADV_MAX];
    PadBtChipCmdSlot  chip_q[PAD_BT_CHIP_Q_MAX];
    uint8_t           chip_q_head;
    uint8_t           chip_q_tail;
    uint8_t           chip_q_count;
    uint8_t           hw_adv_on;
    uint8_t           host_std_adv_on;
    uint8_t           hw_le_scan_on;
    uint8_t           host_le_scan_on;
    uint8_t           host_le_scan_dup;
    uint8_t           hw_le_ext_scan_on;
    uint8_t           host_le_ext_scan_on;
    uint8_t           host_le_ext_scan_dup;
    uint16_t          host_le_ext_scan_dur;
    uint16_t          host_le_ext_scan_per;
    uint8_t           intern_pending_scan_en;
    uint8_t           host_scan_q_bits;
    uint8_t           host_scan_q_cnt;
    uint8_t           host_ext_scan_q_bits;
    uint8_t           host_ext_scan_q_cnt;
    uint8_t           madv_scan_paused;
    uint8_t           madv_ext_scan_paused;
    uint8_t           ext_scan_resume_retries;
    uint8_t           ext_scan_timeout_evt_pend;
    uint8_t           host_cmd_inflight_cnt;
    uint32_t          host_cmd_inflight_ms;
    uint8_t           hw_rand_addr_valid;
    uint8_t           hw_rand_addr_known; /* 1=hw_rand_addr[6] 精确已知；0=未知来源回包需 madv 重同步 */
    uint8_t           hw_rand_addr[6];
    uint8_t           madv_dirty;
    uint8_t           madv_active_idx;
    uint16_t          intern_inflight_op;
    uint8_t           intern_inflight_rlist;
    uint32_t          intern_inflight_ms;
    uint32_t          madv_last_rot_ms;
    uint32_t          madv_tx_cmds;
    uint32_t          madv_cc_ok;
    uint32_t          madv_cc_err;

    /* 主机 0x2005 (LE_Set_Random_Address) 扫描/广告/连接期串行化门控 */
    uint8_t           le_conn_cancelling;
    uint8_t           host_rand_addr_pend;
    uint8_t           host_rand_addr_queued;
    uint8_t           host_rand_addr_inflight;
    uint8_t           host_rand_addr_direct_inflight;
    uint8_t           host_rand_addr_direct_late_valid; /* 直通超时后仅用于匹配迟到回执 */
    uint8_t           host_rand_addr_timed_out_cc;
    uint8_t           host_rand_addr_fail_cc_pend;
    uint8_t           host_rand_addr_retries;
    uint8_t           madv_need_addr_sync;
    uint8_t           host_rand_addr_direct_buf[6];
    uint8_t           host_rand_addr_buf[6];  /* 挂起待串行化的地址 */
    uint32_t          host_rand_addr_timeout_ms;
    uint32_t          host_rand_addr_ms;

    /* Broadcom 0xFCE9 IRK -> 标准 LE Resolving List (0x2027..0x202D, 0x204E) */
    uint8_t           intern_inflight_pkt[PAD_BT_CHIP_Q_PKT_MAX];
    uint8_t           intern_inflight_len;
    PadBtFalEntry     fal[PAD_BT_FAL_MAX];
    PadBtRlistEntry   rlist[PAD_BT_RLIST_MAX];
    PadBtRlistEntry   hw_rlist[PAD_BT_RLIST_MAX];
    uint32_t          rlist_seq;
    uint8_t           hw_rlist_cap;
    uint8_t           rlist_supported;
    uint8_t           privacy_mode_supported;
    uint8_t           hw_res_en;
    uint8_t           rlist_dirty;
    uint8_t           rlist_scan_paused;
    uint8_t           rlist_ext_scan_paused;
    uint8_t           rlist_consec_err;
    uint8_t           intern_conn_cancelling;
    uint8_t           intern_rearm_conn;
    uint8_t           le_conn_fail_evt_pend;
    uint32_t          intern_conn_cancel_ms;
    uint8_t           last_le_conn_cmd[PAD_BT_CHIP_Q_PKT_MAX];
    uint8_t           last_le_conn_len;
    uint32_t          rlist_adds;
    uint32_t          rlist_rems;
    uint32_t          rlist_hw_ok;
    uint32_t          rlist_hw_err;
} PadBtEngine;

static inline void pad_bt_engine_init(PadBtEngine *e) {
    memset(e, 0, sizeof(*e));
    e->bcm_chipid = PAD_BT_BLUETOOL_CHIP_ID; /* 0x85 保护 OPD2404 原装 BlueTool */
    e->lerdy_enabled = true;
    e->lesec_wait_ms = 1500u;
    e->lesec_err = 0x05u;
    e->lefix_mask = 0x27u; /* b0=subrate, b1=0c31/0c33, b2=0c6d sim=0, b5=0x2001 高5B清零 */
    e->sco_conn_hdl = 0xffffu;
    e->sco_mode = 3u;      /* 默认开启 0x0428->0x043D 片上 mSBC 转码 + 60B SCO 切片保护 */
    e->hw_rlist_cap = 8u;
    e->rlist_supported = 1u;
    e->privacy_mode_supported = 1u;
}

static inline void pad_bt_engine_clear_links(PadBtEngine *e) {
    e->le_handle_count = 0u;
    e->le_conn_creating = false;
    memset(e->le_handles, 0, sizeof(e->le_handles));
    memset(e->lerdy, 0, sizeof(e->lerdy));
    memset(e->lesec, 0, sizeof(e->lesec));
    memset(e->madv, 0, sizeof(e->madv));
    e->chip_q_head = 0u;
    e->chip_q_tail = 0u;
    e->chip_q_count = 0u;
    e->hw_adv_on = 0u;
    e->host_std_adv_on = 0u;
    e->hw_le_scan_on = 0u;
    e->host_le_scan_on = 0u;
    e->host_le_scan_dup = 0u;
    e->hw_le_ext_scan_on = 0u;
    e->host_le_ext_scan_on = 0u;
    e->host_le_ext_scan_dup = 0u;
    e->host_le_ext_scan_dur = 0u;
    e->host_le_ext_scan_per = 0u;
    e->intern_pending_scan_en = 0u;
    e->host_scan_q_bits = 0u;
    e->host_scan_q_cnt = 0u;
    e->host_ext_scan_q_bits = 0u;
    e->host_ext_scan_q_cnt = 0u;
    e->madv_scan_paused = 0u;
    e->madv_ext_scan_paused = 0u;
    e->ext_scan_resume_retries = 0u;
    e->ext_scan_timeout_evt_pend = 0u;
    e->host_cmd_inflight_cnt = 0u;
    e->host_cmd_inflight_ms = 0u;
    e->hw_rand_addr_valid = 0u;
    e->hw_rand_addr_known = 0u;
    memset(e->hw_rand_addr, 0, sizeof(e->hw_rand_addr));
    e->madv_dirty = 0u;
    e->intern_inflight_op = 0u;
    e->intern_inflight_rlist = 0u;
    e->intern_inflight_ms = 0u;
    e->le_conn_cancelling = 0u;
    e->host_rand_addr_pend = 0u;
    e->host_rand_addr_queued = 0u;
    e->host_rand_addr_inflight = 0u;
    e->host_rand_addr_direct_inflight = 0u;
    e->host_rand_addr_direct_late_valid = 0u;
    e->host_rand_addr_timed_out_cc = 0u;
    e->host_rand_addr_timeout_ms = 0u;
    e->host_rand_addr_fail_cc_pend = 0u;
    e->host_rand_addr_retries = 0u;
    e->madv_need_addr_sync = 0u;
    memset(e->host_rand_addr_direct_buf, 0, sizeof(e->host_rand_addr_direct_buf));
    memset(e->host_rand_addr_buf, 0, sizeof(e->host_rand_addr_buf));
    e->host_rand_addr_ms = 0u;
    e->intern_inflight_len = 0u;
    memset(e->intern_inflight_pkt, 0, sizeof(e->intern_inflight_pkt));
    memset(e->fal, 0, sizeof(e->fal));
    memset(e->rlist, 0, sizeof(e->rlist));
    memset(e->hw_rlist, 0, sizeof(e->hw_rlist));
    e->rlist_seq = 0u;
    e->hw_res_en = 0u;
    e->rlist_dirty = 0u;
    e->rlist_scan_paused = 0u;
    e->rlist_ext_scan_paused = 0u;
    e->rlist_consec_err = 0u;
    e->intern_conn_cancelling = 0u;
    e->intern_rearm_conn = 0u;
    e->le_conn_fail_evt_pend = 0u;
    e->intern_conn_cancel_ms = 0u;
    e->last_le_conn_len = 0u;
    memset(e->last_le_conn_cmd, 0, sizeof(e->last_le_conn_cmd));
    e->sco_conn_hdl = 0xffffu;
    e->sco_wbs_hint = false;
    e->sco_enh_pending = false;
    e->sco_fc_pending = false;
}

static inline bool pad_bt_has_rand_addr(const PadBtEngine *e) {
    return e && (e->hw_rand_addr_valid != 0u ||
                 e->host_rand_addr_direct_inflight != 0u ||
                 e->host_rand_addr_pend != 0u);
}

static inline bool pad_bt_hw_any_scan_on(const PadBtEngine *e) {
    return e->hw_le_scan_on != 0u || e->hw_le_ext_scan_on != 0u;
}

static inline bool pad_bt_host_any_scan_q(const PadBtEngine *e) {
    return e->host_scan_q_cnt != 0u || e->host_ext_scan_q_cnt != 0u;
}

static inline bool pad_bt_host_cmd_deferred(const PadBtEngine *e) {
    return e->intern_inflight_op != 0u ||
           e->madv_scan_paused != 0u ||
           e->madv_ext_scan_paused != 0u ||
           e->host_rand_addr_pend != 0u ||
           e->intern_conn_cancelling != 0u ||
           e->intern_rearm_conn != 0u ||
           e->rlist_scan_paused != 0u ||
           e->rlist_ext_scan_paused != 0u ||
           e->chip_q_count > 0u;
}

/* 排空只等本次写入留下的工作。周期性广告轮转和超时后的回执匹配不阻塞关闭。 */
static inline bool pad_bt_has_pending_work(const struct pad_bt_engine *e) {
    if (!e) return false;
    const bool madv_pending = e->madv_disabled
        ? (e->hw_adv_on && !e->host_std_adv_on) : e->madv_dirty != 0u;
    return pad_bt_host_cmd_deferred(e) || pad_bt_host_any_scan_q(e) ||
           e->host_cmd_inflight_cnt != 0u ||
           e->host_rand_addr_queued != 0u || e->host_rand_addr_inflight != 0u ||
           e->host_rand_addr_direct_inflight != 0u || e->host_rand_addr_fail_cc_pend != 0u ||
           e->rlist_dirty != 0u || e->le_conn_fail_evt_pend != 0u ||
           e->ext_scan_timeout_evt_pend != 0u || madv_pending;
}

static inline bool pad_bt_is_le_handle(const PadBtEngine *e, uint16_t h) {
    for (uint32_t i = 0u; i < e->le_handle_count; ++i) {
        if (e->le_handles[i] == h) return true;
    }
    return false;
}

static inline void pad_bt_track_le_handle(PadBtEngine *e, uint16_t h, bool add) {
    if (add) {
        if (!pad_bt_is_le_handle(e, h) && e->le_handle_count < PAD_BT_LE_HANDLES_MAX) {
            e->le_handles[e->le_handle_count++] = h;
        }
    } else {
        for (uint32_t i = 0u; i < e->le_handle_count; ++i) {
            if (e->le_handles[i] == h) {
                e->le_handles[i] = e->le_handles[--e->le_handle_count];
                break;
            }
        }
    }
}

/* ---- BLE 5.0+ lerdy 链路就绪辅助 ---- */

static inline PadBtLeRdySlot *pad_bt_lerdy_find(PadBtEngine *e, uint32_t h1) {
    for (uint32_t i = 0u; i < PAD_BT_LERDY_LINKS_MAX; ++i) {
        if (e->lerdy[i].h1 == h1) return &e->lerdy[i];
    }
    return NULL;
}

static inline void pad_bt_lerdy_on_evt(PadBtEngine *e, const uint8_t *ev, uint32_t len, uint32_t now_ms) {
    if (!e->lerdy_enabled || len < 2u || (uint32_t)ev[1] + 2u != len) return;
    if (ev[0] == 0x05u && len >= 6u) {
        if (ev[2] == 0u) {
            const uint32_t h1 = ((uint32_t)pad_bt_rd16(ev + 3u) & 0x0fffu) + 1u;
            PadBtLeRdySlot *s = pad_bt_lerdy_find(e, h1);
            if (s) memset(s, 0, sizeof(*s));
        }
        return;
    }
    if (ev[0] != 0x3eu || len < 3u) return;
    const uint8_t sub = ev[2];
    if ((sub == 0x01u || sub == 0x0au || sub == 0x29u) && len >= 6u) {
        if (ev[3] != 0u) return;
        const uint32_t h1 = ((uint32_t)pad_bt_rd16(ev + 4u) & 0x0fffu) + 1u;
        PadBtLeRdySlot *s = pad_bt_lerdy_find(e, h1);
        if (!s) s = pad_bt_lerdy_find(e, 0u);
        if (!s) return;
        memset(s, 0, sizeof(*s));
        s->h1 = h1;
    } else if (sub == 0x04u && len >= 14u) {
        const uint32_t h1 = ((uint32_t)pad_bt_rd16(ev + 4u) & 0x0fffu) + 1u;
        PadBtLeRdySlot *s = pad_bt_lerdy_find(e, h1);
        if (!s || ev[3] != 0u || s->feat_ms != 0u) return;
        s->feat_ms = now_ms ? now_ms : 1u;
        s->flags |= ((ev[6] & 0x20u) ? 1u : 0u) | ((ev[7] & 0x01u) ? 2u : 0u);
    } else if (sub == 0x07u && len >= 5u) {
        const uint32_t h1 = ((uint32_t)pad_bt_rd16(ev + 3u) & 0x0fffu) + 1u;
        PadBtLeRdySlot *s = pad_bt_lerdy_find(e, h1);
        if (s && !(s->flags & 4u)) {
            s->flags |= 4u;
            e->lerdy_real_len++;
        }
    } else if (sub == 0x0cu && len >= 6u) {
        const uint32_t h1 = ((uint32_t)pad_bt_rd16(ev + 4u) & 0x0fffu) + 1u;
        PadBtLeRdySlot *s = pad_bt_lerdy_find(e, h1);
        if (s && !(s->flags & 8u)) {
            s->flags |= 8u;
            e->lerdy_real_phy++;
        }
    }
}

static inline void pad_bt_lerdy_on_host_acl(PadBtEngine *e, const uint8_t *acl, uint32_t len) {
    if (!e->lerdy_enabled || len < 9u) return;
    if ((uint32_t)pad_bt_rd16(acl + 2u) != len - 4u) return;
    if ((uint32_t)pad_bt_rd16(acl + 4u) < len - 8u) return;
    const uint16_t hf = pad_bt_rd16(acl);
    if (((hf >> 12) & 3u) == 1u) return;
    PadBtLeRdySlot *s = pad_bt_lerdy_find(e, (uint32_t)(hf & 0x0fffu) + 1u);
    if (!s || (s->flags & 16u)) return;
    const uint16_t cid = pad_bt_rd16(acl + 6u);
    const uint8_t op = acl[8];
    if ((cid == 4u && op >= 0x02u && op <= 0x12u && !(op & 1u)) || (cid == 6u && op == 0x01u)) {
        s->flags |= 16u;
        e->lerdy_host_started++;
    }
}

static inline bool pad_bt_lerdy_waiting(const PadBtEngine *e) {
    if (!e->lerdy_enabled) return false;
    for (uint32_t i = 0u; i < PAD_BT_LERDY_LINKS_MAX; ++i) {
        const PadBtLeRdySlot *s = &e->lerdy[i];
        if (s->h1 != 0u && s->feat_ms != 0u && !(s->flags & 16u) && s->step < 3u) return true;
    }
    return false;
}

static inline void pad_bt_lerdy_tick(PadBtEngine *e, uint32_t now_ms, PadBtEmitFn emit, void *ctx) {
    if (!e->lerdy_enabled || !emit) return;
    for (uint32_t i = 0u; i < PAD_BT_LERDY_LINKS_MAX; ++i) {
        PadBtLeRdySlot *s = &e->lerdy[i];
        if (s->h1 == 0u || s->feat_ms == 0u || (s->flags & 16u)) continue;
        const uint32_t h = s->h1 - 1u;
        while (s->step < 3u && pad_bt_elapsed_ge(now_ms, s->feat_ms, 750u * (s->step + 1u))) {
            const uint32_t step = ++s->step;
            if ((step == 1u || step == 3u) && (s->flags & 1u) && !(s->flags & 4u)) {
                const uint8_t ev[14] = {
                    0x04u, 0x3eu, 0x0bu, 0x07u,
                    (uint8_t)h, (uint8_t)(h >> 8),
                    27u, 0u, 0x48u, 0x01u, 27u, 0u, 0x48u, 0x01u
                };
                emit(ctx, ev, (uint32_t)sizeof(ev));
                e->lerdy_inj_len++;
                return;
            } else if (step == 2u && (s->flags & 2u) && !(s->flags & 8u)) {
                const uint8_t ev[9] = {
                    0x04u, 0x3eu, 0x06u, 0x0cu,
                    0x00u, (uint8_t)h, (uint8_t)(h >> 8), 0x01u, 0x01u
                };
                emit(ctx, ev, (uint32_t)sizeof(ev));
                e->lerdy_inj_phy++;
                return;
            }
        }
    }
}

/* ---- BLE 安全优先辅助（lesec：静默外设触发配对） ---- */

static inline PadBtLeSecSlot *pad_bt_lesec_find(PadBtEngine *e, uint32_t h, bool fresh) {
    PadBtLeSecSlot *slot = NULL;
    for (uint32_t i = 0u; i < PAD_BT_LESEC_LINKS_MAX; ++i) {
        if (e->lesec[i].h1 == h + 1u) {
            slot = &e->lesec[i];
            break;
        }
        if (fresh && !slot && e->lesec[i].h1 == 0u) {
            slot = &e->lesec[i];
        }
    }
    if (fresh && slot) {
        memset(slot, 0, sizeof(*slot));
        slot->h1 = h + 1u;
    }
    return slot;
}

static inline void pad_bt_lesec_on_host_acl(PadBtEngine *e, const uint8_t *p, uint32_t n, uint32_t now_ms) {
    if (!e->lesec_wait_ms || n < 10u) return;
    const uint16_t hf = pad_bt_rd16(p + 1u);
    if (((hf >> 12) & 3u) == 1u) return;
    if (pad_bt_rd16(p + 7u) != 4u) return;
    const uint8_t op = p[9];
    if (op > 0x20u || !((PAD_BT_ATT_REQ_MASK >> op) & 1ULL)) return;
    PadBtLeSecSlot *k = pad_bt_lesec_find(e, (uint32_t)(hf & 0x0fffu), false);
    if (!k) return;
    k->req = (uint32_t)op + 1u;
    k->att_h = (op == 0x02u || op == 0x18u || n < 12u) ? 0u : (uint32_t)pad_bt_rd16(p + 10u);
    k->req_ms = now_ms;
}

static inline bool pad_bt_lesec_on_chip_acl(PadBtEngine *e, const uint8_t *p, uint32_t n) {
    if (!e->lesec_wait_ms || n < 5u) return false;
    const uint16_t hf = pad_bt_rd16(p + 1u);
    PadBtLeSecSlot *k = pad_bt_lesec_find(e, (uint32_t)(hf & 0x0fffu), false);
    if (!k) return false;
    k->in_acl++;
    if (n < 10u || ((hf >> 12) & 3u) == 1u || pad_bt_rd16(p + 7u) != 4u) return false;
    const uint8_t op = p[9];
    if (op > 0x21u || !((PAD_BT_ATT_RSP_MASK >> op) & 1ULL)) return false;
    if (op == 0x01u && n < 11u) return false;
    const uint32_t to = (op == 0x01u) ? (uint32_t)p[10] : ((uint32_t)op - 1u);
    if (k->req == to + 1u) {
        k->req = 0u;
        return false;
    }
    if (k->late == to + 1u && ((uint32_t)pad_bt_rd16(p + 5u) + 4u == (uint32_t)pad_bt_rd16(p + 3u))) {
        k->late = 0u;
        e->lesec_dropped_late++;
        return true;
    }
    return false;
}

static inline void pad_bt_lesec_on_evt(PadBtEngine *e, const uint8_t *p, uint32_t n) {
    if (!e->lesec_wait_ms || n < 4u) return;
    if (p[1] == 0x3eu && n >= 8u && (p[3] == 0x01u || p[3] == 0x0au || p[3] == 0x29u) && p[4] == 0u) {
        const uint32_t h = (uint32_t)pad_bt_rd16(p + 5u) & 0x0fffu;
        if (p[7] == 0u) {
            (void)pad_bt_lesec_find(e, h, true);
        } else {
            PadBtLeSecSlot *k = pad_bt_lesec_find(e, h, false);
            if (k) k->h1 = 0u;
        }
    } else if ((p[1] == 0x08u || p[1] == 0x59u) && n >= 7u && p[3] == 0u) {
        PadBtLeSecSlot *k = pad_bt_lesec_find(e, (uint32_t)pad_bt_rd16(p + 4u) & 0x0fffu, false);
        if (k) k->enc = (p[6] != 0u) ? 1u : 0u;
    } else if (p[1] == 0x05u && n >= 7u && p[3] == 0u) {
        PadBtLeSecSlot *k = pad_bt_lesec_find(e, (uint32_t)pad_bt_rd16(p + 4u) & 0x0fffu, false);
        if (k) k->h1 = 0u;
    }
}

static inline bool pad_bt_lesec_waiting(const PadBtEngine *e) {
    if (!e->lesec_wait_ms) return false;
    for (uint32_t i = 0u; i < PAD_BT_LESEC_LINKS_MAX; ++i) {
        const PadBtLeSecSlot *k = &e->lesec[i];
        if (k->h1 != 0u && k->req != 0u && !k->enc && k->in_acl == 0u && !k->done) return true;
    }
    return false;
}

static inline void pad_bt_lesec_tick(PadBtEngine *e, uint32_t now_ms, PadBtEmitFn emit, void *ctx) {
    if (!e->lesec_wait_ms || !emit) return;
    for (uint32_t i = 0u; i < PAD_BT_LESEC_LINKS_MAX; ++i) {
        PadBtLeSecSlot *k = &e->lesec[i];
        if (k->h1 == 0u || k->req == 0u || k->enc || k->in_acl != 0u || k->done) continue;
        if (!pad_bt_elapsed_ge(now_ms, k->req_ms, e->lesec_wait_ms)) continue;
        const uint32_t h = k->h1 - 1u;
        uint8_t pkt[14];
        pkt[0]  = 0x02u;
        pkt[1]  = (uint8_t)h;
        pkt[2]  = (uint8_t)(0x20u | ((h >> 8) & 0x0fu));
        pkt[3]  = 9u;  pkt[4]  = 0u;
        pkt[5]  = 5u;  pkt[6]  = 0u;
        pkt[7]  = 4u;  pkt[8]  = 0u;
        pkt[9]  = 0x01u;
        pkt[10] = (uint8_t)(k->req - 1u);
        pkt[11] = (uint8_t)k->att_h;
        pkt[12] = (uint8_t)(k->att_h >> 8);
        pkt[13] = e->lesec_err;
        k->done = 1u;
        k->late = k->req;
        k->req = 0u;
        e->lesec_injected++;
        emit(ctx, pkt, (uint32_t)sizeof(pkt));
    }
}

/* ---- VSC 与错误遥测记录 ---- */

static inline void pad_bt_record_vsc(PadBtEngine *e, uint16_t op, const uint8_t *p, uint32_t n, uint8_t reply_st) {
    const uint8_t plen = (n >= 4u) ? p[3] : 0u;
    for (uint32_t i = 0u; i < e->vsc_stat_count; ++i) {
        if (e->vsc_stats[i].op == op) {
            e->vsc_stats[i].count++;
            e->vsc_stats[i].last_plen = plen;
            e->vsc_stats[i].reply_st = reply_st;
            return;
        }
    }
    if (e->vsc_stat_count < PAD_BT_VSC_SLOTS) {
        PadBtVscStat *s = &e->vsc_stats[e->vsc_stat_count++];
        s->op = op;
        s->last_plen = plen;
        s->reply_st = reply_st;
        s->count = 1u;
        for (uint32_t k = 0u; k < 4u; ++k) {
            s->first_p4[k] = (4u + k < n) ? p[4u + k] : 0u;
        }
    } else {
        e->vsc_stat_overflow++;
    }
}

static inline void pad_bt_record_chip_err(PadBtEngine *e, uint16_t op, uint8_t st, bool soft_fixed) {
    for (uint32_t i = 0u; i < e->chip_err_count; ++i) {
        if (e->chip_errs[i].op == op && e->chip_errs[i].status == st) {
            e->chip_errs[i].count++;
            if (soft_fixed) e->chip_errs[i].soft_fixed = 1u;
            return;
        }
    }
    if (e->chip_err_count < PAD_BT_ERR_SLOTS) {
        PadBtChipErrStat *s = &e->chip_errs[e->chip_err_count++];
        s->op = op;
        s->status = st;
        s->soft_fixed = soft_fixed ? 1u : 0u;
        s->count = 1u;
    } else {
        e->chip_err_overflow++;
    }
}

/* ---- FAL 与 0xFCE9 IRK Resolving List 辅助 ---- */

static inline int pad_bt_fal_find(const PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6]) {
    for (uint32_t i = 0u; i < PAD_BT_FAL_MAX; ++i) {
        if (e->fal[i].used && e->fal[i].addr_type == addr_type &&
            memcmp(e->fal[i].addr, addr, 6u) == 0) {
            return (int)i;
        }
    }
    return -1;
}

static inline bool pad_bt_fal_add(PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6]) {
    if (addr_type > 1u) return false;
    if (pad_bt_fal_find(e, addr_type, addr) >= 0) return false;
    for (uint32_t i = 0u; i < PAD_BT_FAL_MAX; ++i) {
        if (!e->fal[i].used) {
            e->fal[i].used = 1u;
            e->fal[i].addr_type = addr_type;
            memcpy(e->fal[i].addr, addr, 6u);
            return true;
        }
    }
    return false;
}

static inline bool pad_bt_fal_remove(PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6]) {
    const int idx = pad_bt_fal_find(e, addr_type, addr);
    if (idx < 0) return false;
    memset(&e->fal[idx], 0, sizeof(e->fal[idx]));
    return true;
}

static inline uint8_t pad_bt_hw_rlist_count(const PadBtEngine *e) {
    uint8_t c = 0u;
    for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
        if (e->hw_rlist[i].used) c++;
    }
    return c;
}

static inline int pad_bt_hw_rlist_find(const PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6]) {
    for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
        if (e->hw_rlist[i].used && e->hw_rlist[i].addr_type == addr_type &&
            memcmp(e->hw_rlist[i].addr, addr, 6u) == 0) {
            return (int)i;
        }
    }
    return -1;
}

static inline void pad_bt_hw_rlist_add(PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6], const uint8_t irk[16]) {
    int idx = pad_bt_hw_rlist_find(e, addr_type, addr);
    if (idx < 0) {
        for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
            if (!e->hw_rlist[i].used) { idx = (int)i; break; }
        }
    }
    if (idx < 0) return;
    e->hw_rlist[idx].used = 1u;
    e->hw_rlist[idx].addr_type = addr_type;
    memcpy(e->hw_rlist[idx].addr, addr, 6u);
    memcpy(e->hw_rlist[idx].irk, irk, 16u);
}

static inline void pad_bt_hw_rlist_remove(PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6]) {
    const int idx = pad_bt_hw_rlist_find(e, addr_type, addr);
    if (idx >= 0) memset(&e->hw_rlist[idx], 0, sizeof(e->hw_rlist[idx]));
}

static inline int pad_bt_rlist_find(const PadBtEngine *e, uint8_t addr_type, const uint8_t addr[6]) {
    for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
        if (e->rlist[i].used && e->rlist[i].addr_type == addr_type &&
            memcmp(e->rlist[i].addr, addr, 6u) == 0) {
            return (int)i;
        }
    }
    return -1;
}

static inline void pad_bt_handle_rlist_vsc(PadBtEngine *e, uint16_t op, const uint8_t *p, uint32_t n) {
    if (op != 0xfce9u || n < 5u) return;
    const uint8_t sub = p[4];
    if (sub == 0x02u && n >= 28u) {
        /* _BCM_LEMetaAddIrk: p[5..20]=Peer_IRK[16], p[21]=addr_type, p[22..27]=bd_addr[6] */
        const uint8_t atype = p[21];
        if (atype > 1u) return;
        const uint8_t *irk = p + 5u;
        const uint8_t *addr = p + 22u;
        e->rlist_adds++;
        const int idx = pad_bt_rlist_find(e, atype, addr);
        if (idx >= 0) {
            if (memcmp(e->rlist[idx].irk, irk, 16u) == 0) return;
            memcpy(e->rlist[idx].irk, irk, 16u);
            e->rlist[idx].seq = ++e->rlist_seq;
            e->rlist_consec_err = 0u;
            e->rlist_dirty = 1u;
            return;
        }
        int free_idx = -1;
        for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
            if (!e->rlist[i].used) { free_idx = (int)i; break; }
        }
        if (free_idx < 0) {
            uint32_t best_seq = 0xffffffffu;
            bool found_non_fal = false;
            for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
                const bool in_fal = (pad_bt_fal_find(e, e->rlist[i].addr_type, e->rlist[i].addr) >= 0);
                if (!found_non_fal && !in_fal) {
                    found_non_fal = true;
                    free_idx = (int)i;
                    best_seq = e->rlist[i].seq;
                } else if (found_non_fal == !in_fal && e->rlist[i].seq < best_seq) {
                    free_idx = (int)i;
                    best_seq = e->rlist[i].seq;
                }
            }
        }
        if (free_idx >= 0) {
            e->rlist[free_idx].used = 1u;
            e->rlist[free_idx].addr_type = atype;
            memcpy(e->rlist[free_idx].addr, addr, 6u);
            memcpy(e->rlist[free_idx].irk, irk, 16u);
            e->rlist[free_idx].seq = ++e->rlist_seq;
            e->rlist_consec_err = 0u;
            e->rlist_dirty = 1u;
        }
    } else if (sub == 0x03u && n >= 12u) {
        /* _BCM_LEMetaRemoveIrk: p[5]=addr_type, p[6..11]=bd_addr[6] */
        const uint8_t atype = p[5];
        const uint8_t *addr = p + 6u;
        e->rlist_rems++;
        const int idx = pad_bt_rlist_find(e, atype, addr);
        if (idx >= 0) {
            memset(&e->rlist[idx], 0, sizeof(e->rlist[idx]));
            e->rlist_consec_err = 0u;
            e->rlist_dirty = 1u;
        }
    } else if (sub == 0x04u) {
        /* _BCM_LEMetaClearIrk */
        e->rlist_rems++;
        memset(e->rlist, 0, sizeof(e->rlist));
        e->rlist_consec_err = 0u;
        e->rlist_dirty = (pad_bt_hw_rlist_count(e) > 0u || e->hw_res_en != 0u) ? 1u : 0u;
    }
}

/* ---- 内部命令队列与 Multi-Adv / IRK 串行化调度 ---- */

static inline bool pad_bt_is_rlist_cmd(uint16_t op) {
    return op == 0x2027u || op == 0x2028u || op == 0x2029u || op == 0x202du || op == 0x204eu;
}

static inline bool pad_bt_push_chip_cmd(PadBtEngine *e, const uint8_t *pkt, uint32_t len) {
    if (!e || !pkt || len < 4u || len > PAD_BT_CHIP_Q_PKT_MAX || e->chip_q_count >= PAD_BT_CHIP_Q_MAX) return false;
    PadBtChipCmdSlot *s = &e->chip_q[e->chip_q_tail];
    s->len = (uint8_t)len;
    s->rlist_owned = pad_bt_is_rlist_cmd(pad_bt_rd16(pkt + 1u));
    memcpy(s->pkt, pkt, len);
    e->chip_q_tail = (uint8_t)((e->chip_q_tail + 1u) % PAD_BT_CHIP_Q_MAX);
    e->chip_q_count++;
    return true;
}

static inline bool pad_bt_push_legacy_scan_cmd(PadBtEngine *e, bool enable) {
    const uint8_t cmd[6] = {
        0x01u, 0x0cu, 0x20u, 0x02u,
        (uint8_t)(enable ? 0x01u : 0x00u),
        (uint8_t)(enable ? e->host_le_scan_dup : 0x00u)
    };
    return pad_bt_push_chip_cmd(e, cmd, (uint32_t)sizeof(cmd));
}

static inline bool pad_bt_push_ext_scan_cmd(PadBtEngine *e, bool enable) {
    const uint8_t dup = (e->host_le_ext_scan_dup <= 2u) ? e->host_le_ext_scan_dup : 2u;
    const uint16_t dur = enable ? e->host_le_ext_scan_dur : 0u;
    const uint16_t per = enable ? e->host_le_ext_scan_per : 0u;
    const uint8_t cmd[10] = {
        0x01u, 0x42u, 0x20u, 0x06u,
        (uint8_t)(enable ? 0x01u : 0x00u),
        (uint8_t)(enable ? dup : 0x00u),
        (uint8_t)(dur & 0xffu), (uint8_t)(dur >> 8),
        (uint8_t)(per & 0xffu), (uint8_t)(per >> 8)
    };
    return pad_bt_push_chip_cmd(e, cmd, (uint32_t)sizeof(cmd));
}

/* 扫描命令与 Multi-Adv、主机随机地址共用 opcode，归属随队列条目一起移动。 */
static inline bool pad_bt_push_rlist_scan_cmd(PadBtEngine *e, bool extended, bool enable) {
    const uint8_t slot = e->chip_q_tail;
    if (!(extended ? pad_bt_push_ext_scan_cmd(e, enable) : pad_bt_push_legacy_scan_cmd(e, enable))) {
        return false;
    }
    e->chip_q[slot].rlist_owned = 1u;
    return true;
}

static inline void pad_bt_chip_q_purge_scan_on(PadBtEngine *e) {
    if (!e) return;
    uint8_t kept = 0u;
    uint8_t write_idx = e->chip_q_head;
    for (uint8_t i = 0u; i < e->chip_q_count; ++i) {
        const uint8_t read_idx = (uint8_t)((e->chip_q_head + i) % PAD_BT_CHIP_Q_MAX);
        PadBtChipCmdSlot *s = &e->chip_q[read_idx];
        const bool is_scan_on = (s->len >= 5u && s->pkt[0] == 0x01u &&
                                 pad_bt_rd16(s->pkt + 1u) == 0x200cu && s->pkt[4] != 0u);
        if (!is_scan_on) {
            if (write_idx != read_idx) e->chip_q[write_idx] = *s;
            write_idx = (uint8_t)((write_idx + 1u) % PAD_BT_CHIP_Q_MAX);
            kept++;
        }
    }
    e->chip_q_count = kept;
    e->chip_q_tail = write_idx;
    if (!(e->intern_inflight_op == 0x200cu && e->intern_pending_scan_en != 0u)) {
        e->madv_scan_paused = 0u;
        e->rlist_scan_paused = 0u;
    }
}

static inline void pad_bt_chip_q_purge_ext_scan_on(PadBtEngine *e) {
    if (!e) return;
    uint8_t kept = 0u;
    uint8_t write_idx = e->chip_q_head;
    for (uint8_t i = 0u; i < e->chip_q_count; ++i) {
        const uint8_t read_idx = (uint8_t)((e->chip_q_head + i) % PAD_BT_CHIP_Q_MAX);
        PadBtChipCmdSlot *s = &e->chip_q[read_idx];
        const bool is_ext_scan_on = (s->len >= 10u && s->pkt[0] == 0x01u &&
                                     pad_bt_rd16(s->pkt + 1u) == 0x2042u && s->pkt[3] == 6u && s->pkt[4] != 0u);
        if (!is_ext_scan_on) {
            if (write_idx != read_idx) e->chip_q[write_idx] = *s;
            write_idx = (uint8_t)((write_idx + 1u) % PAD_BT_CHIP_Q_MAX);
            kept++;
        }
    }
    e->chip_q_count = kept;
    e->chip_q_tail = write_idx;
    if (!(e->intern_inflight_op == 0x2042u && e->intern_pending_scan_en != 0u)) {
        e->madv_ext_scan_paused = 0u;
        e->rlist_ext_scan_paused = 0u;
    }
}

static inline void pad_bt_chip_q_purge_rlist_ops(PadBtEngine *e) {
    if (!e) return;
    uint8_t kept = 0u;
    uint8_t write_idx = e->chip_q_head;
    for (uint8_t i = 0u; i < e->chip_q_count; ++i) {
        const uint8_t read_idx = (uint8_t)((e->chip_q_head + i) % PAD_BT_CHIP_Q_MAX);
        PadBtChipCmdSlot *s = &e->chip_q[read_idx];
        if (!s->rlist_owned) {
            if (write_idx != read_idx) e->chip_q[write_idx] = *s;
            write_idx = (uint8_t)((write_idx + 1u) % PAD_BT_CHIP_Q_MAX);
            kept++;
        }
    }
    e->chip_q_count = kept;
    e->chip_q_tail = write_idx;
}

static inline void pad_bt_emit_le_conn_fail(PadBtEngine *e, uint8_t status,
                                            PadBtEmitFn emit_to_host, void *ctx) {
    if (!e) return;
    const uint8_t st = status ? status : 0x3eu;
    if (!emit_to_host) {
        e->le_conn_fail_evt_pend = st;
        return;
    }
    e->le_conn_fail_evt_pend = 0u;
    const uint16_t op = (e->last_le_conn_len >= 4u && e->last_le_conn_cmd[0] == 0x01u)
        ? pad_bt_rd16(e->last_le_conn_cmd + 1u)
        : 0x200du;
    if (op == 0x2043u) {
        uint8_t ev[34];
        memset(ev, 0, sizeof(ev));
        ev[0] = 0x04u;
        ev[1] = 0x3eu;
        ev[2] = 31u;
        ev[3] = 0x0au; /* LE Enhanced Connection Complete */
        ev[4] = st;
        if (e->last_le_conn_len >= 13u) {
            ev[8] = e->last_le_conn_cmd[6];
            memcpy(ev + 9u, e->last_le_conn_cmd + 7u, 6u);
        }
        emit_to_host(ctx, ev, (uint32_t)sizeof(ev));
    } else {
        uint8_t ev[22];
        memset(ev, 0, sizeof(ev));
        ev[0] = 0x04u;
        ev[1] = 0x3eu;
        ev[2] = 19u;
        ev[3] = 0x01u; /* LE Connection Complete */
        ev[4] = st;
        if (e->last_le_conn_len >= 16u) {
            ev[8] = e->last_le_conn_cmd[9];
            memcpy(ev + 9u, e->last_le_conn_cmd + 10u, 6u);
        }
        emit_to_host(ctx, ev, (uint32_t)sizeof(ev));
    }
    e->last_le_conn_len = 0u;
    memset(e->last_le_conn_cmd, 0, sizeof(e->last_le_conn_cmd));
}

static inline void pad_bt_rlist_resume_scans(PadBtEngine *e, bool batch_queued) {
    /* 同一批的 scan_off 可能尚未发出，恢复标记保留到 scan_on 完成或超时。 */
    if (!e->host_le_scan_on || (!batch_queued && e->hw_le_scan_on)) {
        e->rlist_scan_paused = 0u;
    } else if (e->rlist_scan_paused) {
        (void)pad_bt_push_rlist_scan_cmd(e, false, true);
    }
    if (!e->host_le_ext_scan_on || (!batch_queued && e->hw_le_ext_scan_on)) {
        e->rlist_ext_scan_paused = 0u;
    } else if (e->rlist_ext_scan_paused) {
        (void)pad_bt_push_rlist_scan_cmd(e, true, true);
    }
}

static inline void pad_bt_rlist_abort_cleanup_ex(PadBtEngine *e, PadBtEmitFn emit_to_host, void *ctx) {
    if (!e) return;
    e->rlist_dirty = 0u;
    pad_bt_chip_q_purge_rlist_ops(e);
    pad_bt_rlist_resume_scans(e, false);
    if (e->intern_rearm_conn) {
        e->intern_rearm_conn = 0u;
        if (e->last_le_conn_len >= 4u && !e->le_conn_creating) {
            if (!pad_bt_push_chip_cmd(e, e->last_le_conn_cmd, e->last_le_conn_len)) {
                pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
            }
        } else if (!e->le_conn_creating) {
            pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
        }
    }
}

static inline void pad_bt_rlist_abort_cleanup(PadBtEngine *e) {
    pad_bt_rlist_abort_cleanup_ex(e, NULL, NULL);
}

static inline void pad_bt_rlist_retry_or_abort(PadBtEngine *e, PadBtEmitFn emit_to_host, void *ctx) {
    if (++e->rlist_consec_err >= 4u) {
        pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
    } else {
        e->rlist_dirty = 1u;
    }
}

static inline bool pad_bt_madv_has_enabled(const PadBtEngine *e) {
    if (!e || e->madv_disabled) return false;
    for (uint32_t i = 0u; i < PAD_BT_MULTI_ADV_MAX; ++i) {
        if (e->madv[i].used && e->madv[i].enabled) return true;
    }
    return false;
}

static inline void pad_bt_emit_ext_scan_timeout(PadBtEngine *e, PadBtEmitFn emit_to_host, void *ctx) {
    if (!e) return;
    if (!emit_to_host) {
        e->ext_scan_timeout_evt_pend = 1u;
        return;
    }
    e->ext_scan_timeout_evt_pend = 0u;
    const uint8_t ev[4] = { 0x04u, 0x3eu, 0x01u, 0x11u };
    emit_to_host(ctx, ev, (uint32_t)sizeof(ev));
}

static inline void pad_bt_finish_internal_scan(PadBtEngine *e, uint16_t op, bool ok,
                                              PadBtEmitFn emit_to_host, void *ctx) {
    const bool ext = (op == 0x2042u);
    const uint8_t enable = e->intern_pending_scan_en;
    if (ok) {
        if (ext) e->hw_le_ext_scan_on = enable;
        else e->hw_le_scan_on = enable;
    }
    if (ok && !enable) return;
    /* 有在途包时以出队归属为准。仅有 opcode 的旧状态由对应的暂停标记辨认。 */
    const bool rlist = e->intern_inflight_rlist ||
        (!e->intern_inflight_len && (ext ? e->rlist_ext_scan_paused : e->rlist_scan_paused));
    if (ext && enable) {
        if (ok) {
            e->ext_scan_resume_retries = 0u;
        } else if (e->host_le_ext_scan_on && !e->hw_le_ext_scan_on) {
            if (e->ext_scan_resume_retries < 2u) {
                const bool queued = rlist
                    ? pad_bt_push_rlist_scan_cmd(e, true, true)
                    : pad_bt_push_ext_scan_cmd(e, true);
                if (queued) {
                    e->ext_scan_resume_retries++;
                    if (rlist) e->rlist_ext_scan_paused = 1u;
                    else e->madv_ext_scan_paused = 1u;
                    return;
                }
            }
            e->ext_scan_resume_retries = 0u;
            e->hw_le_ext_scan_on = 0u;
            if (e->host_ext_scan_q_cnt == 0u) e->host_le_ext_scan_on = 0u;
            e->madv_ext_scan_paused = 0u;
            e->rlist_ext_scan_paused = 0u;
            pad_bt_emit_ext_scan_timeout(e, emit_to_host, ctx);
            return;
        } else {
            e->ext_scan_resume_retries = 0u;
        }
    }
    if (!rlist) {
        if (ext) e->madv_ext_scan_paused = 0u;
        else e->madv_scan_paused = 0u;
        return;
    }
    if (ext) e->rlist_ext_scan_paused = 0u;
    else e->rlist_scan_paused = 0u;
    if (!ok && !enable) {
        /* 暂停失败后本批无法执行，丢弃其余列表操作及配对的恢复命令。 */
        e->rlist_hw_err++;
        pad_bt_chip_q_purge_rlist_ops(e);
        pad_bt_rlist_retry_or_abort(e, emit_to_host, ctx);
    }
}

static inline void pad_bt_expire_inflight(PadBtEngine *e, uint32_t now_ms,
                                          PadBtEmitFn emit_to_host, void *ctx) {
    if (!e) return;
    if (e->host_rand_addr_timed_out_cc &&
        pad_bt_elapsed_ge(now_ms, e->host_rand_addr_timeout_ms, PAD_BT_RAND_CC_GRACE_MS)) {
        e->host_rand_addr_timed_out_cc = 0u;
    }
    if (e->host_rand_addr_fail_cc_pend != 0u && emit_to_host) {
        const uint8_t st = e->host_rand_addr_fail_cc_pend;
        e->host_rand_addr_fail_cc_pend = 0u;
        const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x05u, 0x20u, st };
        emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
    }
    if (e->ext_scan_timeout_evt_pend != 0u && emit_to_host) {
        pad_bt_emit_ext_scan_timeout(e, emit_to_host, ctx);
    }
    if (e->le_conn_fail_evt_pend != 0u && emit_to_host) {
        pad_bt_emit_le_conn_fail(e, e->le_conn_fail_evt_pend, emit_to_host, ctx);
    }
    if (e->host_cmd_inflight_cnt > 0u && pad_bt_elapsed_ge(now_ms, e->host_cmd_inflight_ms, 500u)) {
        /* 队尾的开启命令可能已生效但丢了 CC。下次关闭必须交给控制器确认。 */
        if (e->host_scan_q_cnt && (e->host_scan_q_bits & (1u << (e->host_scan_q_cnt - 1u)))) {
            e->hw_le_scan_on = 1u;
        }
        if (e->host_ext_scan_q_cnt && (e->host_ext_scan_q_bits & (1u << (e->host_ext_scan_q_cnt - 1u)))) {
            e->hw_le_ext_scan_on = 1u;
        }
        e->host_cmd_inflight_cnt = 0u;
        e->host_scan_q_cnt = 0u;
        e->host_scan_q_bits = 0u;
        e->host_ext_scan_q_cnt = 0u;
        e->host_ext_scan_q_bits = 0u;
        if (e->host_rand_addr_direct_inflight) {
            /* 直通命令超时后芯片侧随机地址已不确定，标记为未知；迟到 CC 仍可确认最新地址。 */
            e->host_rand_addr_direct_inflight = 0u;
            e->host_rand_addr_direct_late_valid = 1u;
            e->hw_rand_addr_known = 0u;
        }
    }
    if (e->intern_inflight_op != 0u && pad_bt_elapsed_ge(now_ms, e->intern_inflight_ms, 500u)) {
        const uint16_t expired_op = e->intern_inflight_op;
        e->intern_inflight_op = 0u;
        if (expired_op == 0x200cu || expired_op == 0x2042u) {
            pad_bt_finish_internal_scan(e, expired_op, false, emit_to_host, ctx);
        } else {
            e->madv_scan_paused = 0u;
            e->madv_ext_scan_paused = 0u;
        }
        e->intern_inflight_len = 0u;
        e->intern_inflight_rlist = 0u;
        if (expired_op == 0x2005u) {
            e->host_rand_addr_timed_out_cc = 1u;
            e->host_rand_addr_timeout_ms = now_ms;
            e->hw_rand_addr_known = 0u;
            if (e->host_rand_addr_inflight) {
                e->host_rand_addr_inflight = 0u;
                e->host_rand_addr_pend = 0u;
                e->host_rand_addr_queued = 0u;
                e->host_rand_addr_retries = 0u;
                pad_bt_record_chip_err(e, 0x2005u, 0x0cu, false);
                if (emit_to_host) {
                    const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x05u, 0x20u, 0x0cu };
                    emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
                } else {
                    e->host_rand_addr_fail_cc_pend = 0x0cu;
                }
            }
        }
        if (expired_op == 0x200du || expired_op == 0x2043u) {
            e->le_conn_creating = false;
            pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
        }
        if (pad_bt_is_rlist_cmd(expired_op)) {
            pad_bt_rlist_retry_or_abort(e, emit_to_host, ctx);
        }
    }
}

static inline bool pad_bt_chip_q_head_runnable(const PadBtEngine *e) {
    if (!e || e->chip_q_count == 0u || e->host_cmd_inflight_cnt > 0u || e->intern_inflight_op != 0u)
        return false;
    const PadBtChipCmdSlot *s = &e->chip_q[e->chip_q_head];
    const uint16_t op = (s->len >= 4u && s->pkt[0] == 0x01u) ? pad_bt_rd16(s->pkt + 1u) : 0u;
    if (op == 0x2005u && e->host_rand_addr_timed_out_cc != 0u) return false;
    return true;
}

static inline bool pad_bt_pop_chip_cmd(PadBtEngine *e, uint32_t now_ms, uint8_t *out, uint32_t *out_len) {
    if (!e || !out || !out_len) return false;
    pad_bt_expire_inflight(e, now_ms, NULL, NULL);
    if (e->chip_q_count == 0u) {
        if (e->intern_inflight_op == 0u) {
            e->madv_scan_paused = 0u;
            e->madv_ext_scan_paused = 0u;
        }
        return false;
    }
    if (e->host_cmd_inflight_cnt > 0u || e->intern_inflight_op != 0u) return false;

    while (e->chip_q_count > 0u) {
        PadBtChipCmdSlot *s = &e->chip_q[e->chip_q_head];
        const uint16_t op = (s->len >= 4u && s->pkt[0] == 0x01u) ? pad_bt_rd16(s->pkt + 1u) : 0u;
        bool drop = false;
        if (op == 0x200cu && s->len >= 5u) {
            if (s->pkt[4] != 0u && e->host_le_scan_on == 0u) {
                if (s->rlist_owned) e->rlist_scan_paused = 0u;
                else e->madv_scan_paused = 0u;
                drop = true;
            } else if (s->pkt[4] == 0u && e->hw_le_scan_on == 0u) {
                drop = true;
            }
        } else if (op == 0x2042u && s->len >= 10u && s->pkt[3] == 6u) {
            if (s->pkt[4] != 0u && e->host_le_ext_scan_on == 0u) {
                if (s->rlist_owned) e->rlist_ext_scan_paused = 0u;
                else e->madv_ext_scan_paused = 0u;
                drop = true;
            } else if (s->pkt[4] == 0u && e->hw_le_ext_scan_on == 0u) {
                drop = true;
            }
        } else if (op == 0x200au && s->len >= 5u) {
            if (s->pkt[4] != 0u && !e->host_std_adv_on && !pad_bt_madv_has_enabled(e)) {
                drop = true;
            }
        } else if (op == 0x2006u && s->len >= 10u && s->pkt[9] == 0x01u && !e->hw_rand_addr_valid) {
            s->pkt[9] = 0x00u;
        } else if (op == 0x2005u && e->host_rand_addr_timed_out_cc != 0u) {
            return false;
        } else if (op == 0x2005u && pad_bt_hw_any_scan_on(e)) {
            e->madv_dirty = 1u;
            if (e->host_rand_addr_pend && e->host_rand_addr_queued && !e->host_rand_addr_inflight &&
                s->len >= 10u && memcmp(s->pkt + 4u, e->host_rand_addr_buf, 6u) == 0) {
                e->host_rand_addr_queued = 0u;
                if (e->host_rand_addr_retries < 255u) e->host_rand_addr_retries++;
            }
            drop = true;
        } else if (op == 0x2027u) {
            if (!e->rlist_supported || e->rlist_consec_err >= 4u ||
                pad_bt_hw_rlist_count(e) >= e->hw_rlist_cap ||
                pad_bt_hw_any_scan_on(e)) {
                if (pad_bt_hw_any_scan_on(e)) e->rlist_dirty = 1u;
                drop = true;
            }
        } else if (op == 0x2028u || op == 0x2029u) {
            if (!e->rlist_supported || e->rlist_consec_err >= 4u || pad_bt_hw_any_scan_on(e)) {
                if (pad_bt_hw_any_scan_on(e)) e->rlist_dirty = 1u;
                drop = true;
            }
        } else if (op == 0x204eu && s->len >= 11u) {
            if (!e->privacy_mode_supported || !e->rlist_supported || e->rlist_consec_err >= 4u ||
                pad_bt_hw_any_scan_on(e) ||
                pad_bt_hw_rlist_find(e, s->pkt[4], s->pkt + 5u) < 0) {
                if (pad_bt_hw_any_scan_on(e)) e->rlist_dirty = 1u;
                drop = true;
            }
        } else if (op == 0x202du && s->len >= 5u) {
            if (!e->rlist_supported || e->rlist_consec_err >= 4u ||
                pad_bt_hw_any_scan_on(e) ||
                (s->pkt[4] != 0u && pad_bt_hw_rlist_count(e) == 0u)) {
                if (pad_bt_hw_any_scan_on(e)) e->rlist_dirty = 1u;
                drop = true;
            }
        }
        if (drop) {
            e->chip_q_head = (uint8_t)((e->chip_q_head + 1u) % PAD_BT_CHIP_Q_MAX);
            e->chip_q_count--;
            continue;
        }
        memcpy(out, s->pkt, s->len);
        *out_len = s->len;
        e->intern_inflight_op = op;
        e->intern_inflight_rlist = s->rlist_owned;
        e->intern_inflight_ms = now_ms;
        e->intern_inflight_len = s->len;
        memcpy(e->intern_inflight_pkt, s->pkt, s->len);
        if (op == 0x200du || op == 0x2043u) e->le_conn_creating = true;
        if (op == 0x200cu && s->len >= 5u) {
            e->intern_pending_scan_en = (s->pkt[4] != 0u) ? 1u : 0u;
            if (!s->rlist_owned && s->pkt[4] == 0u) e->madv_scan_paused = 1u;
        } else if (op == 0x2042u && s->len >= 10u && s->pkt[3] == 6u) {
            e->intern_pending_scan_en = (s->pkt[4] != 0u) ? 1u : 0u;
            if (!s->rlist_owned && s->pkt[4] == 0u) e->madv_ext_scan_paused = 1u;
        } else if (op == 0x2005u) {
            e->host_rand_addr_direct_late_valid = 0u;
            if (e->host_rand_addr_pend && e->host_rand_addr_queued && s->len >= 10u &&
                memcmp(s->pkt + 4u, e->host_rand_addr_buf, 6u) == 0) {
                e->host_rand_addr_inflight = 1u;
            }
        }
        e->chip_q_head = (uint8_t)((e->chip_q_head + 1u) % PAD_BT_CHIP_Q_MAX);
        e->chip_q_count--;
        e->madv_tx_cmds++;
        return true;
    }
    if (e->intern_inflight_op == 0u) {
        e->madv_scan_paused = 0u;
        e->madv_ext_scan_paused = 0u;
    }
    return false;
}

static inline void pad_bt_madv_program_slot(PadBtEngine *e, int slot_idx) {
    if (e->hw_adv_on) {
        const uint8_t dis[5] = { 0x01u, 0x0au, 0x20u, 0x01u, 0x00u };
        (void)pad_bt_push_chip_cmd(e, dis, (uint32_t)sizeof(dis));
        e->hw_adv_on = 0u;
    }
    if (slot_idx < 0 || slot_idx >= (int)PAD_BT_MULTI_ADV_MAX) return;
    const PadBtMultiAdvSlot *s = &e->madv[slot_idx];
    if (!s->used || !s->enabled) return;

    if (s->has_addr && (!e->hw_rand_addr_valid || !e->hw_rand_addr_known || memcmp(e->hw_rand_addr, s->addr, 6u) != 0)) {
        if (e->le_conn_creating) {
            e->madv_need_addr_sync = 1u;
        } else {
            if (e->hw_le_scan_on) {
                (void)pad_bt_push_legacy_scan_cmd(e, false);
            }
            if (e->hw_le_ext_scan_on) {
                (void)pad_bt_push_ext_scan_cmd(e, false);
            }
            uint8_t cmd[10] = { 0x01u, 0x05u, 0x20u, 0x06u };
            memcpy(cmd + 4u, s->addr, 6u);
            (void)pad_bt_push_chip_cmd(e, cmd, (uint32_t)sizeof(cmd));
            if (e->hw_le_scan_on) {
                (void)pad_bt_push_legacy_scan_cmd(e, true);
            }
            if (e->hw_le_ext_scan_on) {
                (void)pad_bt_push_ext_scan_cmd(e, true);
            }
        }
    }

    uint8_t prm[19];
    memset(prm, 0, sizeof(prm));
    prm[0] = 0x01u; prm[1] = 0x06u; prm[2] = 0x20u; prm[3] = 0x0fu;
    const uint16_t min_int = (s->min_int >= 0x0020u && s->min_int <= 0x4000u) ? s->min_int : 0x0030u;
    const uint16_t max_int = (s->max_int >= min_int && s->max_int <= 0x4000u) ? s->max_int : (uint16_t)(min_int + 0x10u);
    prm[4] = (uint8_t)min_int;       prm[5] = (uint8_t)(min_int >> 8);
    prm[6] = (uint8_t)max_int;       prm[7] = (uint8_t)(max_int >> 8);
    prm[8] = (s->adv_type <= 3u) ? s->adv_type : 0x03u;
    prm[9] = s->has_addr ? 0x01u : 0x00u; /* 出队时按前序 0x2005 的实际结果校正 */
    prm[17] = (s->chan_map & 0x07u) ? (uint8_t)(s->chan_map & 0x07u) : 0x07u;
    prm[18] = 0x00u;
    (void)pad_bt_push_chip_cmd(e, prm, (uint32_t)sizeof(prm));

    uint8_t ad[36];
    memset(ad, 0, sizeof(ad));
    ad[0] = 0x01u; ad[1] = 0x08u; ad[2] = 0x20u; ad[3] = 0x20u;
    ad[4] = (s->data_len <= 31u) ? s->data_len : 31u;
    if (ad[4] > 0u) memcpy(ad + 5u, s->data, ad[4]);
    (void)pad_bt_push_chip_cmd(e, ad, (uint32_t)sizeof(ad));

    {
        uint8_t sr[36];
        memset(sr, 0, sizeof(sr));
        sr[0] = 0x01u; sr[1] = 0x09u; sr[2] = 0x20u; sr[3] = 0x20u;
        sr[4] = (s->sr_len <= 31u) ? s->sr_len : 31u;
        if (sr[4] > 0u) memcpy(sr + 5u, s->sr, sr[4]);
        (void)pad_bt_push_chip_cmd(e, sr, (uint32_t)sizeof(sr));
    }

    const uint8_t en[5] = { 0x01u, 0x0au, 0x20u, 0x01u, 0x01u };
    (void)pad_bt_push_chip_cmd(e, en, (uint32_t)sizeof(en));
    e->hw_adv_on = 1u;
    e->madv_active_idx = (uint8_t)slot_idx;
}

static inline void pad_bt_host_rand_addr_tick(PadBtEngine *e, uint32_t now_ms,
                                              PadBtEmitFn emit_to_host, void *ctx) {
    if (!e || !e->host_rand_addr_pend || e->host_rand_addr_queued || e->host_rand_addr_inflight) return;
    if (e->host_rand_addr_retries >= 3u || pad_bt_elapsed_ge(now_ms, e->host_rand_addr_ms, 1500u)) {
        e->host_rand_addr_pend = 0u;
        e->host_rand_addr_queued = 0u;
        e->host_rand_addr_inflight = 0u;
        e->host_rand_addr_retries = 0u;
        pad_bt_record_chip_err(e, 0x2005u, 0x0cu, false);
        const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x05u, 0x20u, 0x0cu };
        if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
        return;
    }
    if (e->chip_q_count > 0u || e->intern_inflight_op != 0u ||
        e->host_cmd_inflight_cnt > 0u || pad_bt_host_any_scan_q(e) ||
        e->host_rand_addr_timed_out_cc != 0u) {
        return;
    }
    if ((e->le_conn_creating || e->le_conn_cancelling) &&
        !pad_bt_elapsed_ge(now_ms, e->host_rand_addr_ms, 500u)) {
        return;
    }
    const bool madv_active = pad_bt_madv_has_enabled(e);
    const bool restore_std_adv = (e->host_std_adv_on != 0u && !madv_active);
    if (e->hw_adv_on) {
        const uint8_t adv_off[5] = { 0x01u, 0x0au, 0x20u, 0x01u, 0x00u };
        (void)pad_bt_push_chip_cmd(e, adv_off, (uint32_t)sizeof(adv_off));
        e->hw_adv_on = 0u;
    }
    if (e->hw_le_scan_on) {
        (void)pad_bt_push_legacy_scan_cmd(e, false);
    }
    if (e->hw_le_ext_scan_on) {
        (void)pad_bt_push_ext_scan_cmd(e, false);
    }
    uint8_t cmd[10] = { 0x01u, 0x05u, 0x20u, 0x06u };
    memcpy(cmd + 4u, e->host_rand_addr_buf, 6u);
    (void)pad_bt_push_chip_cmd(e, cmd, (uint32_t)sizeof(cmd));
    if (e->host_le_scan_on) {
        (void)pad_bt_push_legacy_scan_cmd(e, true);
    }
    if (e->host_le_ext_scan_on) {
        (void)pad_bt_push_ext_scan_cmd(e, true);
    }
    if (restore_std_adv) {
        const uint8_t adv_on[5] = { 0x01u, 0x0au, 0x20u, 0x01u, 0x01u };
        (void)pad_bt_push_chip_cmd(e, adv_on, (uint32_t)sizeof(adv_on));
    }
    e->host_rand_addr_queued = 1u;
    if (madv_active) e->madv_dirty = 1u;
}

static inline uint8_t pad_bt_rlist_select_targets(const PadBtEngine *e, uint8_t want[PAD_BT_RLIST_MAX]) {
    memset(want, 0, PAD_BT_RLIST_MAX);
    uint8_t cap = e->hw_rlist_cap;
    if (cap > PAD_BT_RLIST_MAX) cap = (uint8_t)PAD_BT_RLIST_MAX;
    if (!e->rlist_supported || cap == 0u) return 0u;

    uint8_t cnt = 0u;
    while (cnt < cap) {
        int best = -1;
        uint32_t best_seq = 0u;
        for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
            if (!e->rlist[i].used || want[i]) continue;
            if (pad_bt_fal_find(e, e->rlist[i].addr_type, e->rlist[i].addr) < 0) continue;
            if (best < 0 || e->rlist[i].seq > best_seq) {
                best = (int)i;
                best_seq = e->rlist[i].seq;
            }
        }
        if (best < 0) break;
        want[best] = 1u;
        cnt++;
    }
    if (e->le_conn_creating) {
        while (cnt < cap) {
            int best = -1;
            uint32_t best_seq = 0u;
            for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
                if (!e->rlist[i].used || want[i]) continue;
                const int hi = pad_bt_hw_rlist_find(e, e->rlist[i].addr_type, e->rlist[i].addr);
                if (hi < 0 || memcmp(e->hw_rlist[hi].irk, e->rlist[i].irk, 16u) != 0) continue;
                if (best < 0 || e->rlist[i].seq > best_seq) {
                    best = (int)i;
                    best_seq = e->rlist[i].seq;
                }
            }
            if (best < 0) break;
            want[best] = 1u;
            cnt++;
        }
    }
    while (cnt < cap) {
        int best = -1;
        uint32_t best_seq = 0u;
        for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
            if (!e->rlist[i].used || want[i]) continue;
            if (best < 0 || e->rlist[i].seq > best_seq) {
                best = (int)i;
                best_seq = e->rlist[i].seq;
            }
        }
        if (best < 0) break;
        want[best] = 1u;
        cnt++;
    }
    return cnt;
}

static inline void pad_bt_rlist_tick(PadBtEngine *e, uint32_t now_ms,
                                     PadBtEmitFn emit_to_host, void *ctx) {
    if (!e) return;
    if (e->intern_conn_cancelling != 0u) {
        if (pad_bt_elapsed_ge(now_ms, e->intern_conn_cancel_ms, 1000u)) {
            const bool need_fail = (e->intern_rearm_conn != 0u);
            e->intern_conn_cancelling = 0u;
            e->le_conn_creating = false;
            e->intern_rearm_conn = 0u;
            if (need_fail) {
                pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
            } else {
                e->last_le_conn_len = 0u;
            }
        } else {
            return;
        }
    }
    if (!e->rlist_supported || e->rlist_consec_err >= 4u) {
        if ((e->rlist_dirty || e->intern_rearm_conn || e->rlist_scan_paused || e->rlist_ext_scan_paused) &&
            e->chip_q_count == 0u && e->intern_inflight_op == 0u &&
            e->host_cmd_inflight_cnt == 0u && !pad_bt_host_any_scan_q(e) &&
            e->host_rand_addr_pend == 0u && e->le_conn_cancelling == 0u) {
            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
        }
        return;
    }
    if (!e->rlist_dirty && !e->intern_rearm_conn && !e->rlist_scan_paused && !e->rlist_ext_scan_paused) return;
    if (e->chip_q_count > 0u || e->intern_inflight_op != 0u ||
        e->host_cmd_inflight_cnt > 0u || pad_bt_host_any_scan_q(e) ||
        e->host_rand_addr_pend != 0u || e->le_conn_cancelling != 0u) {
        return;
    }

    uint8_t want[PAD_BT_RLIST_MAX];
    const uint8_t want_cnt = pad_bt_rlist_select_targets(e, want);

    bool need_clear = false;
    uint8_t rem_count = 0u;
    uint8_t add_count = 0u;
    const uint8_t hw_cnt = pad_bt_hw_rlist_count(e);

    if (want_cnt == 0u && hw_cnt > 0u) {
        need_clear = true;
    } else {
        for (uint32_t j = 0u; j < PAD_BT_RLIST_MAX; ++j) {
            if (!e->hw_rlist[j].used) continue;
            bool keep = false;
            for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
                if (want[i] && e->rlist[i].addr_type == e->hw_rlist[j].addr_type &&
                    memcmp(e->rlist[i].addr, e->hw_rlist[j].addr, 6u) == 0 &&
                    memcmp(e->rlist[i].irk, e->hw_rlist[j].irk, 16u) == 0) {
                    keep = true;
                    break;
                }
            }
            if (!keep) rem_count++;
        }
        for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
            if (!want[i]) continue;
            const int hi = pad_bt_hw_rlist_find(e, e->rlist[i].addr_type, e->rlist[i].addr);
            if (hi < 0 || memcmp(e->hw_rlist[hi].irk, e->rlist[i].irk, 16u) != 0) add_count++;
        }
    }
    const bool need_res_on = (want_cnt > 0u && e->hw_res_en == 0u);
    const bool need_res_off = (want_cnt == 0u && e->hw_res_en != 0u);
    const bool has_work = (need_clear || rem_count > 0u || add_count > 0u || need_res_on || need_res_off);

    if (!has_work) {
        e->rlist_dirty = 0u;
        pad_bt_rlist_resume_scans(e, false);
        if (e->intern_rearm_conn) {
            e->intern_rearm_conn = 0u;
            if (e->last_le_conn_len >= 4u && !e->le_conn_creating) {
                if (!pad_bt_push_chip_cmd(e, e->last_le_conn_cmd, e->last_le_conn_len)) {
                    pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
                }
            } else if (!e->le_conn_creating) {
                pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
            }
        }
        return;
    }

    if (e->le_conn_creating) {
        const uint8_t cancel[4] = { 0x01u, 0x0eu, 0x20u, 0x00u };
        if (pad_bt_push_chip_cmd(e, cancel, (uint32_t)sizeof(cancel))) {
            e->intern_conn_cancelling = 1u;
            e->intern_conn_cancel_ms = now_ms;
            if (e->last_le_conn_len >= 4u) e->intern_rearm_conn = 1u;
        }
        return;
    }

    if (e->hw_adv_on) {
        const uint8_t adv_off[5] = { 0x01u, 0x0au, 0x20u, 0x01u, 0x00u };
        (void)pad_bt_push_chip_cmd(e, adv_off, (uint32_t)sizeof(adv_off));
        e->hw_adv_on = 0u;
        e->madv_dirty = 1u;
    }
    if (e->hw_le_scan_on && pad_bt_push_rlist_scan_cmd(e, false, false)) {
        e->rlist_scan_paused = 1u;
    }
    if (e->hw_le_ext_scan_on && pad_bt_push_rlist_scan_cmd(e, true, false)) {
        e->rlist_ext_scan_paused = 1u;
    }
    if (e->hw_res_en != 0u) {
        const uint8_t res_off[5] = { 0x01u, 0x2du, 0x20u, 0x01u, 0x00u };
        (void)pad_bt_push_chip_cmd(e, res_off, (uint32_t)sizeof(res_off));
    }

    bool batch_complete = true;
    const uint8_t tail_reserve = 4u;

    if (need_clear) {
        const uint8_t clr[4] = { 0x01u, 0x29u, 0x20u, 0x00u };
        if (!pad_bt_push_chip_cmd(e, clr, (uint32_t)sizeof(clr))) batch_complete = false;
    } else {
        for (uint32_t j = 0u; j < PAD_BT_RLIST_MAX; ++j) {
            if (!e->hw_rlist[j].used) continue;
            bool keep = false;
            for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
                if (want[i] && e->rlist[i].addr_type == e->hw_rlist[j].addr_type &&
                    memcmp(e->rlist[i].addr, e->hw_rlist[j].addr, 6u) == 0 &&
                    memcmp(e->rlist[i].irk, e->hw_rlist[j].irk, 16u) == 0) {
                    keep = true;
                    break;
                }
            }
            if (!keep) {
                if ((uint32_t)e->chip_q_count + 1u + tail_reserve > PAD_BT_CHIP_Q_MAX) {
                    batch_complete = false;
                    break;
                }
                uint8_t rem[11];
                rem[0] = 0x01u; rem[1] = 0x28u; rem[2] = 0x20u; rem[3] = 0x07u;
                rem[4] = e->hw_rlist[j].addr_type;
                memcpy(rem + 5u, e->hw_rlist[j].addr, 6u);
                (void)pad_bt_push_chip_cmd(e, rem, (uint32_t)sizeof(rem));
            }
        }
        if (batch_complete) {
            for (uint32_t i = 0u; i < PAD_BT_RLIST_MAX; ++i) {
                if (!want[i]) continue;
                const int hi = pad_bt_hw_rlist_find(e, e->rlist[i].addr_type, e->rlist[i].addr);
                if (hi >= 0 && memcmp(e->hw_rlist[hi].irk, e->rlist[i].irk, 16u) == 0) continue;
                const uint8_t cmds_needed = e->privacy_mode_supported ? 2u : 1u;
                if ((uint32_t)e->chip_q_count + cmds_needed + tail_reserve > PAD_BT_CHIP_Q_MAX) {
                    batch_complete = false;
                    break;
                }
                uint8_t add[43];
                memset(add, 0, sizeof(add));
                add[0] = 0x01u; add[1] = 0x27u; add[2] = 0x20u; add[3] = 39u;
                add[4] = e->rlist[i].addr_type;
                memcpy(add + 5u, e->rlist[i].addr, 6u);
                memcpy(add + 11u, e->rlist[i].irk, 16u);
                (void)pad_bt_push_chip_cmd(e, add, (uint32_t)sizeof(add));
                if (e->privacy_mode_supported) {
                    uint8_t pm[12];
                    pm[0] = 0x01u; pm[1] = 0x4eu; pm[2] = 0x20u; pm[3] = 0x08u;
                    pm[4] = e->rlist[i].addr_type;
                    memcpy(pm + 5u, e->rlist[i].addr, 6u);
                    pm[11] = 0x01u; /* Device Privacy Mode */
                    (void)pad_bt_push_chip_cmd(e, pm, (uint32_t)sizeof(pm));
                }
            }
        }
    }

    if (batch_complete) {
        e->rlist_dirty = 0u;
        if (want_cnt > 0u) {
            const uint8_t res_on[5] = { 0x01u, 0x2du, 0x20u, 0x01u, 0x01u };
            (void)pad_bt_push_chip_cmd(e, res_on, (uint32_t)sizeof(res_on));
        }
        pad_bt_rlist_resume_scans(e, true);
        if (e->intern_rearm_conn) {
            e->intern_rearm_conn = 0u;
            if (e->last_le_conn_len >= 4u) {
                if (!pad_bt_push_chip_cmd(e, e->last_le_conn_cmd, e->last_le_conn_len)) {
                    pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
                }
            } else {
                pad_bt_emit_le_conn_fail(e, 0x3eu, emit_to_host, ctx);
            }
        }
    }
}

static inline void pad_bt_madv_tick(PadBtEngine *e, uint32_t now_ms) {
    if (!e || e->chip_q_count > 0u || e->host_cmd_inflight_cnt > 0u ||
        e->intern_inflight_op != 0u || e->host_rand_addr_pend != 0u ||
        e->host_rand_addr_timed_out_cc != 0u ||
        e->intern_conn_cancelling != 0u || e->intern_rearm_conn != 0u ||
        e->rlist_scan_paused != 0u || e->rlist_ext_scan_paused != 0u) return;
    if (e->madv_disabled) {
        if (e->hw_adv_on && !e->host_std_adv_on) pad_bt_madv_program_slot(e, -1);
        return;
    }
    uint32_t en_cnt = 0u;
    for (uint32_t i = 0u; i < PAD_BT_MULTI_ADV_MAX; ++i) {
        if (e->madv[i].used && e->madv[i].enabled) en_cnt++;
    }
    const bool rotate = (en_cnt > 1u && pad_bt_elapsed_ge(now_ms, e->madv_last_rot_ms, PAD_BT_ADV_ROTATE_MS));
    if (!e->madv_dirty && !rotate) return;
    e->madv_dirty = 0u;
    e->madv_last_rot_ms = now_ms;
    if (en_cnt == 0u) {
        if (e->host_std_adv_on) {
            if (!e->hw_adv_on) {
                const uint8_t adv_on[5] = { 0x01u, 0x0au, 0x20u, 0x01u, 0x01u };
                (void)pad_bt_push_chip_cmd(e, adv_on, (uint32_t)sizeof(adv_on));
            }
        } else {
            pad_bt_madv_program_slot(e, -1);
        }
        return;
    }
    int pick = -1;
    const uint32_t start = rotate
        ? ((uint32_t)(e->madv_active_idx + 1u) % PAD_BT_MULTI_ADV_MAX)
        : (uint32_t)e->madv_active_idx;
    if (e->le_conn_creating) {
        for (uint32_t k = 0u; k < PAD_BT_MULTI_ADV_MAX; ++k) {
            const uint32_t idx = (start + k) % PAD_BT_MULTI_ADV_MAX;
            const PadBtMultiAdvSlot *s = &e->madv[idx];
            if (s->used && s->enabled &&
                (!s->has_addr || (e->hw_rand_addr_valid && e->hw_rand_addr_known && memcmp(e->hw_rand_addr, s->addr, 6u) == 0))) {
                pick = (int)idx;
                break;
            }
        }
    }
    if (pick < 0) {
        for (uint32_t k = 0u; k < PAD_BT_MULTI_ADV_MAX; ++k) {
            const uint32_t idx = (start + k) % PAD_BT_MULTI_ADV_MAX;
            if (e->madv[idx].used && e->madv[idx].enabled) {
                pick = (int)idx;
                break;
            }
        }
    }
    pad_bt_madv_program_slot(e, pick);
}

static inline bool pad_bt_handle_madv_vsc(PadBtEngine *e, uint16_t op, const uint8_t *p, uint32_t n,
                                          uint8_t *cc_out, uint32_t *cc_len_out) {
    if (op < 0xfd48u || op > 0xfd4eu) return false;
    memset(cc_out, 0, 16u);
    cc_out[0] = 0x04u; cc_out[1] = 0x0eu; cc_out[2] = 0x04u; cc_out[3] = 0x01u;
    cc_out[4] = p[1];  cc_out[5] = p[2];  cc_out[6] = 0x00u;
    *cc_len_out = 7u;

    if (op == 0xfd48u) {
        int free_slot = -1;
        for (uint32_t i = 0u; i < PAD_BT_MULTI_ADV_MAX; ++i) {
            if (!e->madv[i].used) { free_slot = (int)i; break; }
        }
        if (free_slot < 0) free_slot = 0;
        memset(&e->madv[free_slot], 0, sizeof(e->madv[free_slot]));
        e->madv[free_slot].used = 1u;
        e->madv[free_slot].adv_type = 0x03u;
        e->madv[free_slot].chan_map = 0x07u;
        e->madv[free_slot].min_int = 0x0030u;
        e->madv[free_slot].max_int = 0x0040u;
        if (n >= 11u) {
            memcpy(e->madv[free_slot].addr, p + 5u, 6u);
            const uint8_t nz = (uint8_t)(e->madv[free_slot].addr[0] | e->madv[free_slot].addr[1] |
                                         e->madv[free_slot].addr[2] | e->madv[free_slot].addr[3] |
                                         e->madv[free_slot].addr[4] | e->madv[free_slot].addr[5]);
            e->madv[free_slot].has_addr = (p[4] == 1u && nz != 0u) ? 1u : 0u;
        }
        cc_out[2] = 0x05u;
        cc_out[7] = (uint8_t)(free_slot + 1);
        *cc_len_out = 8u;
        return true;
    }

    const uint8_t inst = (n >= 5u) ? p[4] : 0u;
    if (inst == 0u || inst > PAD_BT_MULTI_ADV_MAX) return true;
    PadBtMultiAdvSlot *s = &e->madv[inst - 1u];
    s->used = 1u;

    if (op == 0xfd49u) {
        memset(s, 0, sizeof(*s));
        e->madv_dirty = 1u;
    } else if (op == 0xfd4au) {
        if (n >= 10u) {
            s->min_int = pad_bt_rd16(p + 5u);
            s->max_int = pad_bt_rd16(p + 7u);
            s->adv_type = p[9];
        }
        if (n >= 19u) s->chan_map = p[18];
        else if (n >= 11u) s->chan_map = p[10];
        if (s->enabled) e->madv_dirty = 1u;
    } else if (op == 0xfd4bu) {
        if (n >= 6u) {
            uint8_t dl = p[5];
            if (dl > 31u) dl = 31u;
            if ((uint32_t)dl > n - 6u) dl = (uint8_t)(n - 6u);
            s->data_len = dl;
            memset(s->data, 0, sizeof(s->data));
            if (dl > 0u) memcpy(s->data, p + 6u, dl);
            if (s->enabled) e->madv_dirty = 1u;
        }
    } else if (op == 0xfd4cu) {
        if (n >= 6u) {
            uint8_t sl = p[5];
            if (sl > 31u) sl = 31u;
            if ((uint32_t)sl > n - 6u) sl = (uint8_t)(n - 6u);
            s->sr_len = sl;
            memset(s->sr, 0, sizeof(s->sr));
            if (sl > 0u) memcpy(s->sr, p + 6u, sl);
            if (s->enabled) e->madv_dirty = 1u;
        }
    } else if (op == 0xfd4du) {
        if (n >= 6u) {
            s->enabled = (p[5] != 0u) ? 1u : 0u;
            e->madv_dirty = 1u;
        }
    } else if (op == 0xfd4eu) {
        const uint8_t *ap = (n >= 12u) ? (p + 6u) : ((n >= 11u) ? (p + 5u) : NULL);
        if (ap) {
            memcpy(s->addr, ap, 6u);
            s->has_addr = (s->addr[0] | s->addr[1] | s->addr[2] | s->addr[3] | s->addr[4] | s->addr[5]) ? 1u : 0u;
            if (s->enabled) e->madv_dirty = 1u;
        }
    }
    return true;
}

/* ---- 6. 双向核心钩子：host->chip 与 chip->host ---- */

/* 返回 true 表示应发往 WCN7850 控制器，false 表示已本地应答或挂起串行化。 */
static inline bool pad_bt_process_host_pkt(PadBtEngine *e, uint8_t *p, uint32_t *len_io,
                                           uint32_t cap, uint32_t now_ms,
                                           PadBtEmitFn emit_to_host, void *ctx) {
    if (!e || !p || !len_io || *len_io == 0u) return false;
    const uint32_t n = *len_io;

    if (p[0] == 0x01u && n >= 4u) {
        const uint16_t op = pad_bt_rd16(p + 1u);
        const uint16_t ogf = op >> 10;
        e->host_cmds++;

        /* 1. Broadcom / Apple VSC (OGF == 0x3F)：绝不透传给高通 WCN7850 */
        if (ogf == 0x3fu) {
            /* 严格保留 OPD2404 原装 BlueTool 固件刷写拦截护栏：0xFC2E/0xFC4C/0xFC4E -> status=0x01 */
            if (op == 0xfc2eu || op == 0xfc4cu || op == 0xfc4eu) {
                const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, p[1], p[2], 0x01u };
                e->vsc_local++;
                pad_bt_record_vsc(e, op, p, n, 0x01u);
                if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
                return false;
            }
            if (op == 0xfd02u && n >= 5u) {
                /* BD_VSC_ENA_WBS：跟踪 macOS 是否启用 16kHz mSBC Wideband Speech */
                e->sco_wbs_hint = (p[4] != 0u);
            } else if (op == 0xfce9u) {
                /* Broadcom _BCM_LEMetaAddIrk/RemoveIrk/ClearIrk -> 标准 LE Resolving List */
                pad_bt_handle_rlist_vsc(e, op, p, n);
            }
            uint8_t cc[16];
            uint32_t cc_len = (uint32_t)sizeof(cc);
            if (!pad_bt_handle_madv_vsc(e, op, p, n, cc, &cc_len)) {
                memset(cc, 0, sizeof(cc));
                cc[0] = 0x04u; cc[1] = 0x0eu; cc[2] = 0x0du; cc[3] = 0x01u;
                cc[4] = p[1];  cc[5] = p[2];  cc[6] = 0x00u;
                if (op == 0xfc79u) {
                    /* 原装 BlueTool 识别 chip_id=0x85 跳过固件刷新，同时保持 16B 长度防断言 */
                    cc[7]  = e->bcm_chipid;
                    cc[8]  = 0x01u;
                    cc[9]  = 0x00u;
                    cc[10] = 0x01u;
                    cc[11] = 0x01u;
                    cc[12] = 0x00u;
                } else if (op == 0xfc5au) {
                    cc[7] = e->bcm_chipid;
                    cc[8] = 0x01u;
                } else {
                    cc[7] = (n > 4u) ? p[4] : 0u;
                }
            }
            e->vsc_local++;
            pad_bt_record_vsc(e, op, p, n, cc[6]);
            if (emit_to_host) emit_to_host(ctx, cc, cc_len);
            return false;
        }

        /* 2. 标准本地拦截：Default Erroneous Data Reporting + Host Flow Control / Subrate */
        if (op == 0x0c5au) {
            const uint8_t cc[8] = { 0x04u, 0x0eu, 0x05u, 0x01u, 0x5au, 0x0cu, 0x00u, 0x01u };
            e->vsc_local++;
            if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
            return false;
        }
        const bool local_zero = (op == 0x0c5bu ||
                                 ((e->lefix_mask & 2u) && (op == 0x0c31u || op == 0x0c33u)) ||
                                 ((e->lefix_mask & 1u) && (op == 0x207du || (op == 0x2074u && n >= 6u && p[4] == 38u))) ||
                                 ((e->lefix_mask & 8u) && op == 0x2074u) ||
                                 ((e->lefix_mask & 16u) && op == 0x0c63u));
        if (local_zero) {
            const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, p[1], p[2], 0x00u };
            e->vsc_local++;
            if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
            return false;
        }
        if ((e->lefix_mask & 128u) && op == 0x2060u) {
            const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x60u, 0x20u, 0x01u };
            e->vsc_local++;
            if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
            return false;
        }

        /* 3. Write_LE_Host_Support (0x0C6D)：清除 Simultaneous 字节 */
        if ((e->lefix_mask & 4u) && op == 0x0c6du && n >= 6u) {
            p[5] = 0x00u;
        }

        /* 4. LE_Set_Event_Mask (0x2001)：清零高 5 字节避免高通固件静默丢弃入站 LE ACL，保留 bit 16 (LE Scan Timeout) */
        if (op == 0x2001u && n >= 12u && (p[4] & 0x01u)) {
            if (e->lefix_mask & 32u) {
                p[4] = 0x7fu; p[5] = 0xfeu; p[6] = 0x87u;
                p[7] = 0x00u; p[8] = 0x00u; p[9] = 0x00u; p[10] = 0x00u; p[11] = 0x00u;
            } else {
                p[4] |= 0x7fu;
                p[5] |= 0xfeu;
                p[6] |= 0x87u;
            }
        }

        /* 5. 连接/白名单/扫描/随机地址与 HFP 0x0428->0x043D 翻译 */
        if (op == 0x200du || op == 0x2043u) {
            e->le_conn_creating = true;
            e->le_conn_cancelling = 0u;
            if (n <= PAD_BT_CHIP_Q_PKT_MAX) {
                memcpy(e->last_le_conn_cmd, p, n);
                e->last_le_conn_len = (uint8_t)n;
            }
        } else if (op == 0x200eu) {
            e->le_conn_cancelling = 1u;
        } else if (op == 0x2010u) {
            memset(e->fal, 0, sizeof(e->fal));
        } else if (op == 0x2011u && n >= 11u) {
            if (pad_bt_fal_add(e, p[4], p + 5u)) {
                e->rlist_consec_err = 0u;
                e->rlist_dirty = 1u;
            }
        } else if (op == 0x2012u && n >= 11u) {
            if (pad_bt_fal_remove(e, p[4], p + 5u)) {
                e->rlist_consec_err = 0u;
                e->rlist_dirty = 1u;
            }
        } else if (op == 0x200cu && n >= 6u) {
            const uint8_t want_on = (p[4] != 0u) ? 1u : 0u;
            e->host_le_scan_on = want_on;
            e->host_le_scan_dup = p[5];
            if (want_on == 0u) {
                pad_bt_chip_q_purge_scan_on(e);
                if (e->hw_le_scan_on == 0u && e->host_scan_q_cnt == 0u &&
                    !(e->intern_inflight_op == 0x200cu && e->intern_pending_scan_en != 0u)) {
                    e->madv_scan_paused = 0u;
                    const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x0cu, 0x20u, 0x00u };
                    e->vsc_local++;
                    if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
                    return false;
                }
            }
            if (e->host_scan_q_cnt < 8u) {
                if (want_on) e->host_scan_q_bits |= (uint8_t)(1u << e->host_scan_q_cnt);
                else         e->host_scan_q_bits &= (uint8_t)~(1u << e->host_scan_q_cnt);
                e->host_scan_q_cnt++;
            }
        } else if (op == 0x2042u && n >= 10u && p[3] == 6u) {
            const uint8_t want_on = (p[4] != 0u) ? 1u : 0u;
            e->host_le_ext_scan_on = want_on;
            e->host_le_ext_scan_dup = (p[5] <= 2u) ? p[5] : 2u;
            e->host_le_ext_scan_dur = pad_bt_rd16(p + 6u);
            e->host_le_ext_scan_per = pad_bt_rd16(p + 8u);
            e->ext_scan_resume_retries = 0u;
            e->ext_scan_timeout_evt_pend = 0u;
            if (want_on == 0u) {
                pad_bt_chip_q_purge_ext_scan_on(e);
                if (e->hw_le_ext_scan_on == 0u && e->host_ext_scan_q_cnt == 0u &&
                    !(e->intern_inflight_op == 0x2042u && e->intern_pending_scan_en != 0u)) {
                    e->madv_ext_scan_paused = 0u;
                    const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x42u, 0x20u, 0x00u };
                    e->vsc_local++;
                    if (emit_to_host) emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
                    return false;
                }
            }
            if (e->host_ext_scan_q_cnt < 8u) {
                if (want_on) e->host_ext_scan_q_bits |= (uint8_t)(1u << e->host_ext_scan_q_cnt);
                else         e->host_ext_scan_q_bits &= (uint8_t)~(1u << e->host_ext_scan_q_cnt);
                e->host_ext_scan_q_cnt++;
            }
        } else if (op == 0x200bu) {
            pad_bt_chip_q_purge_scan_on(e);
        } else if (op == 0x2041u && n >= 7u && p[3] >= 3u) {
            pad_bt_chip_q_purge_ext_scan_on(e);
        } else if (op == 0x200au && n >= 5u) {
            const uint8_t en = (p[4] != 0u) ? 1u : 0u;
            e->hw_adv_on = en;
            e->host_std_adv_on = en;
        } else if (op == 0x2005u && n >= 10u) {
            if (e->host_rand_addr_timed_out_cc != 0u &&
                pad_bt_elapsed_ge(now_ms, e->host_rand_addr_timeout_ms, PAD_BT_RAND_CC_GRACE_MS)) {
                e->host_rand_addr_timed_out_cc = 0u;
            }
            const bool clean = (e->hw_adv_on == 0u && !pad_bt_hw_any_scan_on(e) && !e->le_conn_creating &&
                                !pad_bt_host_any_scan_q(e) && e->intern_inflight_op == 0u &&
                                e->chip_q_count == 0u && e->host_cmd_inflight_cnt == 0u &&
                                !e->host_rand_addr_direct_inflight && !e->host_rand_addr_pend &&
                                e->host_rand_addr_timed_out_cc == 0u);
            if (!clean) {
                /* 扫描/广告/连接期或超时宽限期内挂起 0x2005，由 tick 串行化后下发，防止 0x0C 或旧迟到 CC 串扰 */
                memcpy(e->host_rand_addr_buf, p + 4u, 6u);
                e->host_rand_addr_pend = 1u;
                e->host_rand_addr_queued = 0u;
                e->host_rand_addr_inflight = 0u;
                e->host_rand_addr_retries = 0u;
                e->host_rand_addr_ms = now_ms;
                return false;
            }
            memcpy(e->host_rand_addr_direct_buf, p + 4u, 6u);
            e->host_rand_addr_direct_inflight = 1u;
        } else if (op == 0x0c26u && n >= 6u) {
            e->sco_last_voice_setting = pad_bt_rd16(p + 4u);
        } else if (op == 0x0c2fu && n >= 5u) {
            e->sco_flow_ctrl_en = p[4];
        } else if (op == 0x0428u && n >= 21u) {
            e->sco_setup_cmds++;
            e->sco_last_op = op;
            e->sco_last_voice_setting = pad_bt_rd16(p + 16u);
            if (e->sco_mode != 0u && cap >= 63u) {
                uint8_t enh[63];
                const uint32_t enh_len = pad_bt_build_enh_sco_from_0428(p, n, e->sco_wbs_hint, e->sco_mode, enh);
                if (enh_len == 63u) {
                    memcpy(p, enh, 63u);
                    *len_io = 63u;
                    e->sco_enh_pending = true;
                    e->sco_enh_xlated++;
                }
            }
        } else if (op == 0x043du && n >= 6u) {
            e->sco_setup_cmds++;
            e->sco_last_op = op;
        }

        /* 仅在新命令实际交给控制器时失效，挂起的 0x2005 尚未覆盖旧地址。 */
        if (op == 0x2005u || op == 0x0c03u) e->host_rand_addr_direct_late_valid = 0u;
        if (e->host_cmd_inflight_cnt < 255u) e->host_cmd_inflight_cnt++;
        e->host_cmd_inflight_ms = now_ms;
        return true;
    }

    if (p[0] == 0x02u && n >= 5u) {
        e->acl_tx++;
        if (n > e->acl_max_tx) e->acl_max_tx = n;
        const uint16_t hf = pad_bt_rd16(p + 1u);
        const uint16_t hdl = hf & 0x0fffu;
        const uint8_t pb = (uint8_t)((hf >> 12) & 3u);
        if (pad_bt_is_le_handle(e, hdl) && (pb == 2u || pb == 3u)) {
            p[2] &= 0xcfu;
            e->pb_fix++;
        }
        pad_bt_lerdy_on_host_acl(e, p + 1u, n - 1u);
        pad_bt_lesec_on_host_acl(e, p, n, now_ms);
        return true;
    }

    if (p[0] == 0x03u) {
        e->sco_tx++;
    }
    return true;
}

static inline void pad_bt_process_chip_pkt(PadBtEngine *e, uint8_t *p, uint32_t n,
                                           uint32_t now_ms, PadBtEmitFn emit_to_host, void *ctx) {
    if (!e || !p || !n) return;
    if (p[0] == 0x05u && n >= 5u) {
        const uint16_t hdl = pad_bt_rd16(p + 1u) & 0x0fffu;
        if (pad_bt_is_le_handle(e, hdl)) {
            p[0] = 0x02u;
            e->iso_fix++;
        }
    }
    if (p[0] == 0x02u) {
        e->acl_rx++;
        if (pad_bt_lesec_on_chip_acl(e, p, n)) return;
        if (emit_to_host) emit_to_host(ctx, p, n);
        return;
    }
    if (p[0] == 0x03u) {
        e->sco_rx++;
        if (emit_to_host) emit_to_host(ctx, p, n);
        return;
    }
    if (p[0] == 0x04u && n >= 3u) {
        if (p[1] == 0xffu) {
            e->soc_logs++;
            return;
        }
        e->chip_evts++;
        pad_bt_lerdy_on_evt(e, p + 1u, n - 1u, now_ms);
        pad_bt_lesec_on_evt(e, p, n);

        if (p[1] == 0x3eu && n >= 7u && (p[3] == 0x01u || p[3] == 0x0au || p[3] == 0x29u)) {
            const bool central_done = (p[4] != 0u || (n >= 8u && p[7] == 0x00u));
            if (central_done) {
                e->le_conn_creating = false;
                e->le_conn_cancelling = 0u;
                if (e->madv_need_addr_sync) {
                    e->madv_need_addr_sync = 0u;
                    e->madv_dirty = 1u;
                }
                if (e->intern_conn_cancelling != 0u) {
                    e->intern_conn_cancelling = 0u;
                    if (p[4] == 0x02u) return;
                    e->intern_rearm_conn = 0u;
                }
            }
            const uint16_t hdl = pad_bt_rd16(p + 5u) & 0x0fffu;
            if (p[4] == 0u) pad_bt_track_le_handle(e, hdl, true);
            e->conn_evts++;
        } else if (p[1] == 0x3eu && n >= 4u && p[3] == 0x11u) {
            /* LE Scan Timeout：仅收敛扩展扫描镜像，避免跨类型误清传统扫描 (0x200c) 状态 */
            e->hw_le_ext_scan_on = 0u;
            if (e->host_ext_scan_q_cnt == 0u) e->host_le_ext_scan_on = 0u;
            e->madv_ext_scan_paused = 0u;
            e->rlist_ext_scan_paused = 0u;
            e->ext_scan_resume_retries = 0u;
            e->ext_scan_timeout_evt_pend = 0u;
        } else if (p[1] == 0x03u && n >= 6u) {
            if (p[3] == 0u) {
                const uint16_t hdl = pad_bt_rd16(p + 4u) & 0x0fffu;
                pad_bt_track_le_handle(e, hdl, false);
            }
            e->conn_evts++;
        } else if (p[1] == 0x05u && n >= 6u) {
            if (p[3] == 0u) {
                const uint16_t hdl = pad_bt_rd16(p + 4u) & 0x0fffu;
                pad_bt_track_le_handle(e, hdl, false);
                if (hdl == e->sco_conn_hdl) e->sco_conn_hdl = 0xffffu;
            }
        } else if (p[1] == 0x08u || p[1] == 0x59u) {
            e->enc_evts++;
        } else if (p[1] == 0x2cu && n >= 20u) {
            e->sco_conn_status = p[3];
            if (p[3] == 0x00u) {
                e->sco_conn_hdl   = pad_bt_rd16(p + 4u) & 0x0fffu;
                e->sco_rx_pkt_len = pad_bt_rd16(p + 15u);
                e->sco_tx_pkt_len = pad_bt_rd16(p + 17u);
                e->sco_air_mode   = p[19];
            }
        } else if (p[1] == 0x13u && n >= 4u && e->sco_conn_hdl != 0xffffu) {
            const uint8_t num_h = p[3];
            for (uint32_t i = 0u; i < (uint32_t)num_h && 4u + (i + 1u) * 4u <= n; ++i) {
                const uint16_t hdl = pad_bt_rd16(p + 4u + i * 4u) & 0x0fffu;
                const uint16_t cnt = pad_bt_rd16(p + 6u + i * 4u);
                if (hdl == e->sco_conn_hdl) e->sco_nocp += (uint32_t)cnt;
            }
        }

        if (p[1] == 0x0eu && n >= 7u) {
            const uint16_t op = pad_bt_rd16(p + 4u);
            const uint8_t st = p[6];
            if (op == 0x0c2fu && e->sco_fc_pending) {
                e->sco_fc_pending = false;
                if (st != 0x00u) pad_bt_record_chip_err(e, op, st, false);
                return;
            }
            if (op == 0x2005u && e->host_rand_addr_timed_out_cc > 0u) {
                /* CC 没有事务号，只有在宽限期内且没有新事务时才吸收一次迟到响应。 */
                e->host_rand_addr_timed_out_cc = 0u;
                if (e->intern_inflight_op != op && !e->host_rand_addr_direct_inflight &&
                    !pad_bt_elapsed_ge(now_ms, e->host_rand_addr_timeout_ms, PAD_BT_RAND_CC_GRACE_MS)) {
                    if (st == 0x00u) {
                        /* 迟到成功 CC 表明芯片随机地址已被改写，将其标记为未知以促使后续重新同步。 */
                        memset(e->hw_rand_addr, 0, 6u);
                        e->hw_rand_addr_valid = 1u;
                        e->hw_rand_addr_known = 0u;
                    }
                    return;
                }
            }
            if (e->intern_inflight_op != 0u && op == e->intern_inflight_op) {
                e->intern_inflight_op = 0u;
                const bool is_rlist_op = e->intern_inflight_rlist || op == 0x200eu;
                if (op == 0x200cu || op == 0x2042u) {
                    pad_bt_finish_internal_scan(e, op, st == 0x00u, emit_to_host, ctx);
                }
                e->intern_inflight_rlist = 0u;
                if (op == 0x200au) {
                    if (e->intern_inflight_len >= 5u) {
                        if (st == 0x00u) e->hw_adv_on = (e->intern_inflight_pkt[4] != 0u) ? 1u : 0u;
                        else if (e->intern_inflight_pkt[4] != 0u) e->hw_adv_on = 0u;
                    }
                } else if (op == 0x2005u) {
                    /* Multi-Adv 和主机串行化路径都只在成功 CC 后提交芯片实际收到的地址。 */
                    if (st == 0x00u && e->intern_inflight_len >= 10u) {
                        memcpy(e->hw_rand_addr, e->intern_inflight_pkt + 4u, 6u);
                        e->hw_rand_addr_valid = 1u;
                        e->hw_rand_addr_known = 1u;
                    }
                    if (e->host_rand_addr_inflight != 0u) {
                        e->host_rand_addr_inflight = 0u;
                        e->host_rand_addr_queued = 0u;
                        e->host_rand_addr_pend = 0u;
                        e->host_rand_addr_retries = 0u;
                        if (st != 0x00u) pad_bt_record_chip_err(e, op, st, false);
                        e->intern_inflight_len = 0u;
                        if (emit_to_host) emit_to_host(ctx, p, n);
                        return;
                    }
                } else if (op == 0x200eu) {
                    if (st != 0x00u) {
                        e->intern_conn_cancelling = 0u;
                        e->intern_rearm_conn = 0u;
                        e->le_conn_creating = false;
                        if (e->madv_need_addr_sync) {
                            e->madv_need_addr_sync = 0u;
                            e->madv_dirty = 1u;
                        }
                    }
                } else if (op == 0x2029u) {
                    if (st == 0x00u) {
                        memset(e->hw_rlist, 0, sizeof(e->hw_rlist));
                        e->rlist_consec_err = 0u;
                        e->rlist_hw_ok++;
                    } else {
                        e->rlist_hw_err++;
                        if (st == 0x01u || st == 0x11u) {
                            e->rlist_supported = 0u;
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        } else if (++e->rlist_consec_err < 4u) {
                            e->rlist_dirty = 1u;
                        } else {
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        }
                    }
                } else if (op == 0x2028u) {
                    if (st == 0x00u || st == 0x02u) {
                        if (e->intern_inflight_len >= 11u) {
                            pad_bt_hw_rlist_remove(e, e->intern_inflight_pkt[4], e->intern_inflight_pkt + 5u);
                        }
                        if (st == 0x00u) {
                            e->rlist_consec_err = 0u;
                            e->rlist_hw_ok++;
                        } else {
                            e->rlist_hw_err++;
                        }
                    } else {
                        e->rlist_hw_err++;
                        if (st == 0x01u || st == 0x11u) {
                            e->rlist_supported = 0u;
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        } else if (++e->rlist_consec_err < 4u) {
                            e->rlist_dirty = 1u;
                        } else {
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        }
                    }
                } else if (op == 0x2027u) {
                    if (st == 0x00u) {
                        if (e->intern_inflight_len >= 27u) {
                            pad_bt_hw_rlist_add(e, e->intern_inflight_pkt[4],
                                                e->intern_inflight_pkt + 5u,
                                                e->intern_inflight_pkt + 11u);
                        }
                        e->rlist_consec_err = 0u;
                        e->rlist_hw_ok++;
                    } else {
                        e->rlist_hw_err++;
                        if (st == 0x07u) {
                            const uint8_t cur = pad_bt_hw_rlist_count(e);
                            e->hw_rlist_cap = cur;
                            if (cur == 0u) {
                                e->rlist_supported = 0u;
                                pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                            } else {
                                e->rlist_dirty = 1u;
                            }
                        } else if (st == 0x01u || st == 0x11u) {
                            e->rlist_supported = 0u;
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        } else if (++e->rlist_consec_err < 4u) {
                            e->rlist_dirty = 1u;
                        } else {
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        }
                    }
                } else if (op == 0x204eu) {
                    if (st == 0x00u) {
                        e->rlist_hw_ok++;
                    } else {
                        e->rlist_hw_err++;
                        if (st == 0x01u || st == 0x11u) e->privacy_mode_supported = 0u;
                    }
                } else if (op == 0x202du) {
                    if (st == 0x00u) {
                        if (e->intern_inflight_len >= 5u) {
                            e->hw_res_en = e->intern_inflight_pkt[4] ? 1u : 0u;
                        }
                        e->rlist_consec_err = 0u;
                        e->rlist_hw_ok++;
                    } else {
                        e->rlist_hw_err++;
                        if (st == 0x01u || st == 0x11u) {
                            e->rlist_supported = 0u;
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        } else if (++e->rlist_consec_err < 4u) {
                            e->rlist_dirty = 1u;
                        } else {
                            pad_bt_rlist_abort_cleanup_ex(e, emit_to_host, ctx);
                        }
                    }
                }
                e->intern_inflight_len = 0u;
                if (is_rlist_op) {
                    if (st != 0x00u) pad_bt_record_chip_err(e, op, st, false);
                } else if (st == 0x00u) {
                    e->madv_cc_ok++;
                } else {
                    e->madv_cc_err++;
                    pad_bt_record_chip_err(e, op, st, false);
                }
                return;
            }
            /* 宽限期之外的孤立 0x2005 CC 也不能抵扣其他主机命令。 */
            if (op != 0u && e->host_cmd_inflight_cnt > 0u &&
                (op != 0x2005u || e->host_rand_addr_direct_inflight)) {
                e->host_cmd_inflight_cnt--;
            }
            if (op == 0x200cu && e->host_scan_q_cnt > 0u) {
                const uint8_t en = e->host_scan_q_bits & 1u;
                e->host_scan_q_bits >>= 1u;
                e->host_scan_q_cnt--;
                if (st == 0x00u) e->hw_le_scan_on = en;
                else if (e->host_scan_q_cnt == 0u) e->host_le_scan_on = e->hw_le_scan_on;
            }
            if (op == 0x2042u && e->host_ext_scan_q_cnt > 0u) {
                const uint8_t en = e->host_ext_scan_q_bits & 1u;
                e->host_ext_scan_q_bits >>= 1u;
                e->host_ext_scan_q_cnt--;
                if (st == 0x00u) e->hw_le_ext_scan_on = en;
                else if (e->host_ext_scan_q_cnt == 0u) e->host_le_ext_scan_on = e->hw_le_ext_scan_on;
            }
            if (op == 0x0c03u && st == 0u) {
                pad_bt_engine_clear_links(e);
            }
            if (op == 0x2005u) {
                if (e->host_rand_addr_direct_inflight || e->host_rand_addr_direct_late_valid) {
                    e->host_rand_addr_direct_inflight = 0u;
                    e->host_rand_addr_direct_late_valid = 0u;
                    if (st == 0x00u) {
                        memcpy(e->hw_rand_addr, e->host_rand_addr_direct_buf, 6u);
                        e->hw_rand_addr_valid = 1u;
                        e->hw_rand_addr_known = 1u;
                    }
                } else if (st == 0x00u) {
                    /* 未匹配来源的 0x2005 成功回包：控制器已有随机地址（允许随机扫描），但具体 6B 未知，置 known=0 使 madv 重同步。 */
                    memset(e->hw_rand_addr, 0, 6u);
                    e->hw_rand_addr_valid = 1u;
                    e->hw_rand_addr_known = 0u;
                }
            }
            if (op == 0x200eu) {
                e->le_conn_cancelling = 0u;
                if (st != 0x00u) {
                    e->le_conn_creating = false;
                    if (e->madv_need_addr_sync) {
                        e->madv_need_addr_sync = 0u;
                        e->madv_dirty = 1u;
                    }
                }
            }
            if (op == 0x2003u && st == 0u && n >= 15u && e->le_feat_clear != 0u) {
                if (e->le_feat_clear & 1u) p[8] &= (uint8_t)~0x01u;
                if (e->le_feat_clear & 2u) p[7] &= (uint8_t)~0x20u;
            }
            if (op == 0x1002u && st == 0u && n >= 26u) {
                p[7u + 18u] |= 0x0cu; /* 告知 bluetoothd 支持 0x0C5A / 0x0C5B */
            }
            if (op == 0x1005u && st == 0u && n >= 14u) {
                e->sco_buf_len = p[9];
                e->sco_buf_num = pad_bt_rd16(p + 12u);
            }
            if (op == 0x2002u && st == 0u && n >= 10u) {
                /* 补齐 LE_Read_Buffer_Size 异常零 MTU，防止 LE ACL 流控停摆 */
                if (pad_bt_rd16(p + 7u) == 0u) {
                    p[7] = 0xfbu;
                    p[8] = 0x00u;
                }
                if (p[9] == 0u) p[9] = 8u;
            }
            if ((st == 0x01u || st == 0x11u) && (op >> 10) != 0x3fu) {
                const int rl = pad_bt_soft_ret_len(op);
                if (rl >= 0 && rl <= 8) {
                    pad_bt_record_chip_err(e, op, st, true);
                    uint8_t fix[16];
                    memset(fix, 0, sizeof(fix));
                    fix[0] = 0x04u; fix[1] = 0x0eu; fix[2] = (uint8_t)(4 + rl); fix[3] = p[3];
                    fix[4] = p[4];  fix[5] = p[5];  fix[6] = 0x00u;
                    e->soft_fix++;
                    if (emit_to_host) emit_to_host(ctx, fix, (uint32_t)(7 + rl));
                    return;
                }
            }
            if (st != 0x00u) pad_bt_record_chip_err(e, op, st, false);
        } else if (p[1] == 0x0fu && n >= 7u) {
            const uint8_t st = p[3];
            const uint16_t op = pad_bt_rd16(p + 5u);
            if (e->intern_inflight_op != 0u && op == e->intern_inflight_op) {
                if (op == 0x2005u && st == 0u) {
                    return; /* 主机串行化与 Multi-Adv 内部 0x2005 均须等待真正的 Command Complete */
                }
                const bool is_rlist_op = e->intern_inflight_rlist || op == 0x200eu;
                e->intern_inflight_op = 0u;
                if (st != 0x00u && (op == 0x200cu || op == 0x2042u)) {
                    pad_bt_finish_internal_scan(e, op, false, emit_to_host, ctx);
                }
                e->intern_inflight_rlist = 0u;
                e->intern_inflight_len = 0u;
                if (st != 0x00u) {
                    if (op == 0x2005u && e->host_rand_addr_inflight != 0u) {
                        e->host_rand_addr_inflight = 0u;
                        e->host_rand_addr_queued = 0u;
                        e->host_rand_addr_pend = 0u;
                        e->host_rand_addr_retries = 0u;
                        pad_bt_record_chip_err(e, op, st, false);
                        if (emit_to_host) {
                            const uint8_t cc[7] = { 0x04u, 0x0eu, 0x04u, 0x01u, 0x05u, 0x20u, st };
                            emit_to_host(ctx, cc, (uint32_t)sizeof(cc));
                        } else {
                            e->host_rand_addr_fail_cc_pend = st;
                        }
                        return;
                    }
                    if (op == 0x200du || op == 0x2043u) {
                        e->le_conn_creating = false;
                        pad_bt_emit_le_conn_fail(e, st, emit_to_host, ctx);
                    }
                    if (is_rlist_op) e->rlist_hw_err++;
                    else e->madv_cc_err++;
                    pad_bt_record_chip_err(e, op, st, false);
                } else {
                    if (is_rlist_op) e->rlist_hw_ok++;
                    else e->madv_cc_ok++;
                }
                return;
            }
            /* 直通 0x2005 的成功 Status 仍需等待 CC，保留在途计数以便 500ms 超时。 */
            if (op != 0u && e->host_cmd_inflight_cnt > 0u &&
                (op != 0x2005u || (e->host_rand_addr_direct_inflight && st != 0x00u))) {
                e->host_cmd_inflight_cnt--;
            }
            if (op == 0x2005u && st != 0x00u) {
                e->host_rand_addr_direct_inflight = 0u;
                e->host_rand_addr_direct_late_valid = 0u;
            }
            if (op == 0x200cu && st != 0u && e->host_scan_q_cnt) {
                e->host_scan_q_bits >>= 1u;
                e->host_scan_q_cnt--;
                if (e->host_scan_q_cnt == 0u) e->host_le_scan_on = e->hw_le_scan_on;
            }
            if (op == 0x2042u && st != 0u && e->host_ext_scan_q_cnt) {
                e->host_ext_scan_q_bits >>= 1u;
                e->host_ext_scan_q_cnt--;
                if (e->host_ext_scan_q_cnt == 0u) e->host_le_ext_scan_on = e->hw_le_ext_scan_on;
            }
            if ((op == 0x200du || op == 0x2043u) && st != 0x00u) e->le_conn_creating = false;
            if (op == 0x043du && e->sco_enh_pending) {
                /* 将控制器对 0x043D 的 Command Status 原地改写回 0x0428 上送 bluetoothd */
                e->sco_enh_pending = false;
                p[5] = 0x28u;
                p[6] = 0x04u;
                if (st != 0x00u) pad_bt_record_chip_err(e, 0x043du, st, false);
                if (emit_to_host) emit_to_host(ctx, p, n);
                return;
            }
            if (st == 0x01u && op != 0u && (op >> 10) != 0x3fu && (op >> 10) != 1u) {
                const int rl = pad_bt_soft_ret_len(op);
                if (rl >= 0 && rl <= 8) {
                    pad_bt_record_chip_err(e, op, st, true);
                    uint8_t fix[16];
                    memset(fix, 0, sizeof(fix));
                    fix[0] = 0x04u; fix[1] = 0x0eu; fix[2] = (uint8_t)(4 + rl); fix[3] = p[4];
                    fix[4] = p[5];  fix[5] = p[6];  fix[6] = 0x00u;
                    e->soft_fix++;
                    if (emit_to_host) emit_to_host(ctx, fix, (uint32_t)(7 + rl));
                    return;
                }
            }
            if (st != 0x00u) pad_bt_record_chip_err(e, op, st, false);
        }
    }
    if (emit_to_host) emit_to_host(ctx, p, n);
}

static inline void pad_bt_engine_tick(PadBtEngine *e, uint32_t now_ms,
                                      PadBtEmitFn emit_to_host, void *ctx) {
    pad_bt_expire_inflight(e, now_ms, emit_to_host, ctx);
    pad_bt_lerdy_tick(e, now_ms, emit_to_host, ctx);
    pad_bt_lesec_tick(e, now_ms, emit_to_host, ctx);
    pad_bt_host_rand_addr_tick(e, now_ms, emit_to_host, ctx);
    pad_bt_rlist_tick(e, now_ms, emit_to_host, ctx);
    pad_bt_madv_tick(e, now_ms);
}

static inline bool pad_bt_engine_needs_tick(const PadBtEngine *e) {
    if (!e) return false;
    if (pad_bt_lerdy_waiting(e) || pad_bt_lesec_waiting(e)) return true;
    if (pad_bt_has_pending_work(e) || e->host_rand_addr_timed_out_cc) return true;
    if (!e->madv_disabled) {
        uint32_t en = 0u;
        for (uint32_t i = 0u; i < PAD_BT_MULTI_ADV_MAX; ++i) {
            if (e->madv[i].used && e->madv[i].enabled) {
                if (++en > 1u) return true;
            }
        }
    }
    return false;
}

#ifdef __cplusplus
}
#endif

#endif /* PAD_BLUETOOTH_PROTO_H */
