// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 (SM8650) Sensor Hub & Magnetic Cover driver:
//   1. Direct APSS TLMM GPIO 66 monitor for ROHM bu52053nvx Hall Effect Magnetic Cover Sensor
//      (stock sensor registry bu52053nvx_0.json: dri_irq_num=66, irq_is_chip_pin=1, dual-edge)
//      -> publishes AppleClamshellState & triggers display sleep/wake on lid transitions.
//   2. ADSP "IPCRTR" GLINK QRTR v1 transport (4096 B intents) + QMI Service Locator (0x40:0x101)
//      advertising msm/adsp/{sensor_pd,audio_pd,root_pd,charger_pd}.
//   3. Qualcomm SEE (SNS_CLIENT_SVC = 0x190) QMI + Protobuf client for:
//      - AMS tcs3701 Ambient Light / RGB sensor ("ambient_light")
//      - TDK icm4x607 6-axis IMU ("accel", "gyro")
//      - MEMSIC mmc56x3x 3-axis Magnetometer ("mag")
//      - ROHM bu52053nvx Hall sensor ("hall")
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOService.h>
#include <libkern/c++/OSSharedPtr.h>
#include <libkern/c++/OSBoolean.h>
#include <kern/thread.h>
#include <kern/clock.h>
#include <pexpert/pexpert.h>
#include <string.h>
#include "PadAlsFilter.h"

static PadAlsFilter gAlsFilter;
static volatile uint32_t gAlsResetGen = 0u;
static bool gDropStaleAlsEvents = false;

extern "C" {
typedef void (*Opd2404AdspStateFn)(void *ctx, int up);
typedef void (*Opd2404AdspRxFn)(void *ctx, const uint8_t *data, uint32_t length);
void opd2404_adsp_qrtr_attach(Opd2404AdspStateFn st, Opd2404AdspRxFn rx, void *ctx) __attribute__((weak_import));
void opd2404_adsp_qrtr_set_active(bool active) __attribute__((weak_import));
bool opd2404_adsp_qrtr_is_up(void) __attribute__((weak_import));
int opd2404_adsp_qrtr_send(const void *data, uint32_t length) __attribute__((weak_import));
void opd2404_adsp_glink_unknown_names(char *out, size_t room) __attribute__((weak_import));
void opd2404_display_sleep_request(bool sleep) __attribute__((weak_import));
void opd2404_handle_lid_state(bool closed) __attribute__((weak_import));
uint64_t opd2404_display_last_input_abs(void) __attribute__((weak_import));
void opd2404_fastrpc_start(void) __attribute__((weak_import));
int opd2404_fastrpc_stage(void) __attribute__((weak_import));
unsigned opd2404_fastrpc_report(char *out, size_t room) __attribute__((weak_import));
void opd2404_als_hid_update(int32_t mlux) __attribute__((weak_import));
void opd2404_als_hid_stats(uint32_t *started, uint32_t *reports, uint32_t *errors,
                           uint32_t *gets, uint32_t *sets, uint32_t *lastMlux) __attribute__((weak_import));
}

namespace {

constexpr uint64_t kTlmmBase = 0x0f100000ULL;
constexpr unsigned kHallGpio = 66u; // ROHM bu52053nvx Hall sensor IRQ pin (chip pin 66)

constexpr uint32_t kQrtrHeader = 32u;
constexpr uint32_t kQrtrMaxPkt = 4096u;
constexpr uint32_t kQrtrPortCtrl = 0xfffffffeu;
constexpr uint32_t kQrtrNodeBroadcast = 0xffffffffu;
constexpr uint32_t kLocalNode = 1u;
constexpr uint32_t kLocatorPort = 1u;
constexpr uint32_t kSscClientPort = 2u;

constexpr uint32_t kQrtrData = 1u;
constexpr uint32_t kQrtrHello = 2u;
constexpr uint32_t kQrtrBye = 3u;
constexpr uint32_t kQrtrNewServer = 4u;
constexpr uint32_t kQrtrDelServer = 5u;
constexpr uint32_t kQrtrResumeTx = 7u;
constexpr uint32_t kQrtrNewLookup = 10u;

constexpr uint32_t kServlocService = 0x40u;
constexpr uint32_t kServlocInstance = 0x101u;
constexpr uint16_t kServlocGetDomainList = 0x0021u;

constexpr uint32_t kSscService = 0x190u; // SNS_CLIENT_SVC (400)
constexpr uint16_t kSscMsgReq = 0x0020u;
constexpr uint16_t kSscIndSmall = 0x0021u;
constexpr uint16_t kSscIndLarge = 0x0022u;

constexpr uint64_t kSuidLookupLo = 0xababababababababULL;
constexpr uint64_t kSuidLookupHi = 0xababababababababULL;
constexpr uint32_t kSnsSuidReqMsgId = 512u;
constexpr uint32_t kSnsSuidEventMsgId = 768u;
constexpr uint32_t kSnsStdSensorCfgMsgId = 513u;
constexpr uint32_t kSnsStdOnChangeCfgMsgId = 514u;
constexpr uint32_t kSnsStdSensorEventMsgId = 1025u;
constexpr uint32_t kSnsHallEventMsgId = 1026u;

constexpr uint32_t kRxRingSlots = 32u;
constexpr uint32_t kMaxRemoteSvcs = 48u;

enum SensorIdx {
    kSensAls = 0,
    kSensAccel = 1,
    kSensGyro = 2,
    kSensMag = 3,
    kSensHall = 4,
    kSensCount = 5,
};

const char *const kSensorNames[kSensCount] = {
    "ambient_light",
    "accel",
    "gyro",
    "mag",
    "hall",
};

// Pure-integer IEEE-754 float32 -> signed milli-units (val * 1000) to avoid FP/NEON in kernel paths.
int32_t ieee754ToMilli(uint32_t bits)
{
    const bool neg = (bits >> 31) != 0;
    const int exp = static_cast<int>((bits >> 23) & 0xffu) - 127;
    const uint32_t frac = bits & 0x7fffffu;
    if (exp == 128) return 0; // NaN / Inf
    if (exp == -127 && frac == 0) return 0;
    uint64_t mant = (exp == -127) ? static_cast<uint64_t>(frac) : (static_cast<uint64_t>(frac) | (1ULL << 23));
    int shift = (exp == -127 ? -126 : exp) - 23;
    // Scale mantissa by 1000 before shifting
    uint64_t scaled = mant * 1000ULL;
    uint64_t mag = 0;
    if (shift >= 0) {
        if (shift >= 30) mag = 2000000000ULL;
        else mag = scaled << shift;
    } else {
        const int rshift = -shift;
        if (rshift >= 63) mag = 0;
        else mag = (scaled + (1ULL << (rshift - 1))) >> rshift;
    }
    if (mag > 2000000000ULL) mag = 2000000000ULL;
    const int32_t s = static_cast<int32_t>(mag);
    return neg ? -s : s;
}

inline uint16_t le16(const uint8_t *p) { return static_cast<uint16_t>(p[0] | (static_cast<uint16_t>(p[1]) << 8)); }
inline uint32_t le32(const uint8_t *p) { return static_cast<uint32_t>(le16(p)) | (static_cast<uint32_t>(le16(p + 2)) << 16); }
inline uint64_t le64(const uint8_t *p) { return static_cast<uint64_t>(le32(p)) | (static_cast<uint64_t>(le32(p + 4)) << 32); }
inline void put16(uint8_t *p, uint32_t v) { p[0] = static_cast<uint8_t>(v); p[1] = static_cast<uint8_t>(v >> 8); }
inline void put32(uint8_t *p, uint32_t v) { put16(p, v); put16(p + 2, v >> 16); }

uint64_t nowMs()
{
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
    return ns / 1000000ULL;
}

struct RxSlot {
    uint32_t len;
    uint32_t alsGen;
    uint8_t data[kQrtrMaxPkt];
};

struct RemoteSvc {
    uint32_t service;
    uint32_t instance;
    uint32_t node;
    uint32_t port;
};

struct SensorSlot {
    bool hasSuid;
    bool subSent;
    bool subFallback;
    uint64_t suidLo;
    uint64_t suidHi;
    uint32_t events;
    uint32_t dataCount;
    int32_t valMilli[4]; // up to 4 floats in milli-units (e.g. X,Y,Z or lux,raw,cct)
    uint32_t status;
    uint64_t lastMs;
};

struct SensorsState {
    OSSharedPtr<IOMemoryMap> hallMap;
    uintptr_t hallVa = 0;
    IOLock *lock = nullptr;
    IOSimpleLock *rxLock = nullptr;

    RxSlot *rxRing = nullptr;
    uint32_t rxHead = 0, rxCount = 0, rxDrops = 0;
    volatile uint32_t linkUpEvent = 0;
    volatile uint32_t linkDownEvent = 0;

    // Direct Hall GPIO 66 state
    uint32_t hallCfg = 0;
    uint32_t hallBootRaw = 1;
    uint32_t hallRaw = 1;
    uint32_t hallStableRaw = 1;
    uint32_t hallDebounce = 0;
    uint32_t hallClosed = 0;
    bool hallBootClosed = false;
    uint32_t hallChanges = 0;
    uint32_t hallSeeCloseStreak = 0;
    uint32_t hallLastMsgId = 0;
    volatile int32_t hallSleepEnabled = 1;
    volatile uint32_t wakeHallResubReq = 0;

    // QRTR state
    uint32_t remoteNode = kQrtrNodeBroadcast;
    bool helloSent = false;
    bool helloReceived = false;
    uint32_t linkUps = 0, linkDowns = 0;
    uint32_t qrtrRx = 0, qrtrData = 0, qrtrBad = 0, qrtrTx = 0, qrtrTxFail = 0, qrtrResumes = 0;
    uint32_t locReqs = 0, locAns = 0;
    uint32_t lookupReqs = 0, lastLookupSvc = 0, lastLookupInst = 0;
    RemoteSvc remote[kMaxRemoteSvcs]{};
    uint32_t remoteCount = 0;

    // SEE (0x190) state
    bool sscFound = false;
    uint32_t sscNode = 0, sscPort = 0;
    uint16_t qmiTxn = 1;
    bool suidQueried = false;
    bool requeriedAfterRpc = false;
    bool useVarintMsgId = false;
    bool triedAltMsgId = false;
    uint64_t suidQueryMs = 0;
    uint32_t sscReqs = 0, sscResps = 0, sscRespErrs = 0, sscInds = 0;
    uint32_t sscLastResp = 0;
    uint64_t sscClientId = 0;
    uint16_t lastIndQmi = 0;
    uint32_t lastIndTlvLen = 0;
    uint32_t lastIndEvtMsgId = 0;
    uint64_t lastIndSuidLo = 0;
    uint32_t regSuidFound = 0;
    uint32_t allSuidCount = 0;
    uint8_t lastIndRaw[24]{};
    uint32_t lastIndRawLen = 0;
    SensorSlot sens[kSensCount]{};
    bool alsPrimeValid = false;

    volatile int32_t stage = 0;
};

SensorsState gSens;
unsigned gSensStarted = 0;

void onQrtrState(void *, int up)
{
    if (up) __atomic_add_fetch(&gSens.linkUpEvent, 1u, __ATOMIC_RELEASE);
    else __atomic_add_fetch(&gSens.linkDownEvent, 1u, __ATOMIC_RELEASE);
    if (gSens.lock) IOLockWakeup(gSens.lock, &gSens.rxCount, false);
}

void onQrtrRx(void *, const uint8_t *data, uint32_t len)
{
    if (!gSens.rxRing || !gSens.rxLock || !data || !len) return;
    IOSimpleLockLock(gSens.rxLock);
    if (gSens.rxCount < kRxRingSlots) {
        auto &slot = gSens.rxRing[(gSens.rxHead + gSens.rxCount) % kRxRingSlots];
        slot.len = len <= kQrtrMaxPkt ? len : kQrtrMaxPkt;
        slot.alsGen = __atomic_load_n(&gAlsResetGen, __ATOMIC_ACQUIRE);
        memcpy(slot.data, data, slot.len);
        gSens.rxCount++;
    } else {
        gSens.rxDrops++;
    }
    IOSimpleLockUnlock(gSens.rxLock);
    if (gSens.lock) IOLockWakeup(gSens.lock, &gSens.rxCount, false);
}

int qrtrEmit(uint32_t type, uint32_t fromPort, uint32_t dstNode, uint32_t dstPort, const uint8_t *data, uint32_t len)
{
    static uint8_t pkt[kQrtrMaxPkt];
    const uint32_t padded = (len + 3u) & ~3u;
    if (kQrtrHeader + padded > sizeof(pkt) || !opd2404_adsp_qrtr_send) {
        gSens.qrtrTxFail++;
        return -1;
    }
    put32(pkt + 0, 1u);
    put32(pkt + 4, type);
    put32(pkt + 8, kLocalNode);
    put32(pkt + 12, fromPort);
    put32(pkt + 16, 0u);
    put32(pkt + 20, len);
    put32(pkt + 24, dstNode);
    put32(pkt + 28, dstPort);
    if (len) memcpy(pkt + kQrtrHeader, data, len);
    if (padded > len) memset(pkt + kQrtrHeader + len, 0, padded - len);
    int sendRc = -1;
    for (unsigned attempt = 0; attempt < 80; ++attempt) {
        sendRc = opd2404_adsp_qrtr_send(pkt, kQrtrHeader + padded);
        if (sendRc == 0 || sendRc != -1) break; // only retry QcomGlinkAgain (-1)
        IOSleep(5);
    }
    if (sendRc != 0) {
        gSens.qrtrTxFail++;
        return -1;
    }
    gSens.qrtrTx++;
    return 0;
}

int qrtrCtrl(uint32_t cmd, const uint32_t w[4])
{
    uint8_t buf[20]{};
    put32(buf, cmd);
    for (unsigned i = 0; w && i < 4; ++i) put32(buf + 4 + 4 * i, w[i]);
    return qrtrEmit(cmd, kQrtrPortCtrl, gSens.remoteNode, kQrtrPortCtrl, buf, sizeof(buf));
}

void qrtrAnnounceLocal()
{
    const uint32_t wLoc[4] = { kServlocService, kServlocInstance, kLocalNode, kLocatorPort };
    qrtrCtrl(kQrtrNewServer, wLoc);
}

// ---- QMI helpers & Service Locator (0x40:0x101) ----
struct QmiMsg {
    uint8_t type;
    uint16_t txn;
    uint16_t msgId;
    uint16_t len;
    const uint8_t *tlvs;
};

bool qmiParse(const uint8_t *data, uint32_t len, QmiMsg &m)
{
    if (len < 7u) return false;
    m.type = data[0];
    m.txn = le16(data + 1);
    m.msgId = le16(data + 3);
    m.len = le16(data + 5);
    if (m.len > len - 7u) return false;
    m.tlvs = data + 7u;
    return true;
}

const uint8_t *qmiTlv(const QmiMsg &m, uint8_t tag, uint32_t &sz)
{
    for (uint32_t at = 0; at + 3u <= m.len;) {
        const uint32_t n = le16(m.tlvs + at + 1u);
        if (n > m.len - at - 3u) return nullptr;
        if (m.tlvs[at] == tag) { sz = n; return m.tlvs + at + 3u; }
        at += 3u + n;
    }
    return nullptr;
}

struct PdDomain {
    const char *domain;
    uint32_t instance;
    const char *service;
};

const PdDomain kDomains[] = {
    { "msm/adsp/audio_pd",   74u, "avs/audio" },
    { "msm/adsp/root_pd",    74u, nullptr },
    { "msm/adsp/charger_pd", 74u, nullptr },
    { "msm/adsp/sensor_pd",  74u, nullptr },
    { "msm/cdsp/root_pd",    76u, nullptr },
    { "msm/modem/root_pd",  180u, "gps/gps_service" },
};

bool strEqBytes(const char *s, const uint8_t *b, uint32_t n)
{
    uint32_t i = 0;
    for (; i < n && s[i]; ++i) if (static_cast<uint8_t>(s[i]) != b[i]) return false;
    return i == n && !s[i];
}

void handleLocator(uint32_t srcNode, uint32_t srcPort, const uint8_t *data, uint32_t len)
{
    gSens.locReqs++;
    QmiMsg m{};
    if (!qmiParse(data, len, m) || m.type != 0u || m.msgId != kServlocGetDomainList) return;
    uint32_t nameLen = 0, offLen = 0;
    const uint8_t *name = qmiTlv(m, 0x01u, nameLen);
    const uint8_t *skip = qmiTlv(m, 0x10u, offLen);
    if (!name || nameLen > 64u || (skip && offLen != 4u)) return;
    while (nameLen && !name[nameLen - 1]) --nameLen;
    const uint32_t first = skip ? le32(skip) : 0u;

    uint8_t out[512]{};
    uint8_t *p = out + 7u;
    p[0] = 0x02u; put16(p + 1, 4u); put32(p + 3, 0u); p += 7u;
    uint32_t total = 0, listed = 0;
    uint8_t *list = p + 10u;
    uint8_t *entry = list + 4u;
    for (const auto &d : kDomains) {
        const bool match = strEqBytes("tms/servreg", name, nameLen) ||
                           (d.service && strEqBytes(d.service, name, nameLen));
        if (!match) continue;
        const uint32_t idx = total++;
        if (idx < first || listed >= 16u) continue;
        const uint32_t dn = static_cast<uint32_t>(strlen(d.domain));
        if (static_cast<size_t>(entry - out) + 1u + dn + 9u > sizeof(out)) break;
        entry[0] = static_cast<uint8_t>(dn);
        memcpy(entry + 1u, d.domain, dn);
        entry += 1u + dn;
        put32(entry, d.instance);
        entry[4] = 0u;
        put32(entry + 5, 0u);
        entry += 9u;
        listed++;
    }
    p[0] = 0x10u; put16(p + 1, 2u); put16(p + 3, total); p += 5u;
    p[0] = 0x11u; put16(p + 1, 2u); put16(p + 3, 1u); p += 5u;
    if (listed) {
        p[0] = 0x12u; put16(p + 1, static_cast<uint32_t>(entry - p - 3u)); p[3] = static_cast<uint8_t>(listed);
        p = entry;
    }
    out[0] = 2u; // QMI_RESPONSE
    put16(out + 1, m.txn);
    put16(out + 3, m.msgId);
    put16(out + 5, static_cast<uint32_t>(p - out - 7u));
    if (qrtrEmit(kQrtrData, kLocatorPort, srcNode, srcPort, out, static_cast<uint32_t>(p - out)) == 0)
        gSens.locAns++;
}

// ---- Minimal Protobuf encoder/decoder for Qualcomm SEE (SNS_CLIENT_SVC = 0x190) ----
struct PbWriter {
    uint8_t *buf;
    uint32_t pos, cap;
    bool err;
    void putByte(uint8_t v) { if (pos < cap) buf[pos++] = v; else err = true; }
    void putVarint(uint64_t v) {
        do {
            uint8_t b = static_cast<uint8_t>(v & 0x7fu);
            v >>= 7;
            if (v) b |= 0x80u;
            putByte(b);
        } while (v);
    }
    void putFixed32(uint32_t v) {
        for (int i = 0; i < 4; ++i) putByte(static_cast<uint8_t>(v >> (8 * i)));
    }
    void putFixed64(uint64_t v) {
        for (int i = 0; i < 8; ++i) putByte(static_cast<uint8_t>(v >> (8 * i)));
    }
    void putBytes(uint32_t field, const void *data, uint32_t len) {
        putVarint((static_cast<uint64_t>(field) << 3) | 2u);
        putVarint(len);
        if (pos + len <= cap) {
            if (len) memcpy(buf + pos, data, len);
            pos += len;
        } else {
            err = true;
        }
    }
};

struct PbReader {
    const uint8_t *buf;
    uint32_t pos, len;
    bool readVarint(uint64_t &out) {
        out = 0;
        for (unsigned shift = 0; shift < 64u && pos < len; shift += 7u) {
            const uint8_t b = buf[pos++];
            out |= static_cast<uint64_t>(b & 0x7fu) << shift;
            if (!(b & 0x80u)) return true;
        }
        return false;
    }
    bool readFixed32(uint32_t &out) {
        if (pos + 4u > len) return false;
        out = le32(buf + pos);
        pos += 4u;
        return true;
    }
    bool readFixed64(uint64_t &out) {
        if (pos + 8u > len) return false;
        out = le64(buf + pos);
        pos += 8u;
        return true;
    }
    bool skip(uint32_t wire) {
        uint64_t v = 0;
        switch (wire) {
        case 0u: return readVarint(v);
        case 1u: if (pos + 8u > len) return false; pos += 8u; return true;
        case 2u: if (!readVarint(v) || v > len - pos) return false; pos += static_cast<uint32_t>(v); return true;
        case 5u: if (pos + 4u > len) return false; pos += 4u; return true;
        default: return false;
        }
    }
};

bool sendSscRequest(uint64_t suidLo, uint64_t suidHi, uint32_t msgId, const uint8_t *inner, uint32_t innerLen, uint32_t batchPeriodUs)
{
    if (!gSens.sscFound) return false;
    uint8_t suidBuf[24];
    PbWriter ws{suidBuf, 0, sizeof(suidBuf), false};
    ws.putVarint((1u << 3) | 1u); ws.putFixed64(suidLo);
    ws.putVarint((2u << 3) | 1u); ws.putFixed64(suidHi);

    uint8_t suspBuf[16];
    PbWriter wsu{suspBuf, 0, sizeof(suspBuf), false};
    wsu.putVarint((1u << 3) | 0u); wsu.putVarint(1u); // SNS_STD_CLIENT_PROCESSOR_APSS = 1
    wsu.putVarint((2u << 3) | 0u); wsu.putVarint(0u); // SNS_CLIENT_DELIVERY_WAKEUP = 0

    uint8_t reqBuf[128];
    PbWriter wr{reqBuf, 0, sizeof(reqBuf), false};
    if (batchPeriodUs) {
        uint8_t batchBuf[16];
        PbWriter wb{batchBuf, 0, sizeof(batchBuf), false};
        wb.putVarint((1u << 3) | 0u); wb.putVarint(batchPeriodUs);
        wr.putBytes(1u, batchBuf, wb.pos);
    }
    if (inner && innerLen) wr.putBytes(2u, inner, innerLen);

    uint8_t pb[256];
    PbWriter w{pb, 0, sizeof(pb), false};
    w.putBytes(1u, suidBuf, ws.pos);
    if (gSens.useVarintMsgId) {
        w.putVarint((2u << 3) | 0u); w.putVarint(msgId);
    } else {
        w.putVarint((2u << 3) | 5u); w.putFixed32(msgId);
    }
    w.putBytes(3u, suspBuf, wsu.pos);
    w.putBytes(4u, reqBuf, wr.pos);
    if (ws.err || wsu.err || wr.err || w.err) return false;

    // Wrap in QMI SSC Control (0x0020): TLV 0x01 = uint16 len + protobuf bytes
    uint8_t qmi[320]{};
    const uint16_t tlvLen = static_cast<uint16_t>(2u + w.pos);
    qmi[0] = 0u; // QMI_REQUEST
    put16(qmi + 1, gSens.qmiTxn++);
    put16(qmi + 3, kSscMsgReq);
    put16(qmi + 5, static_cast<uint16_t>(3u + tlvLen));
    qmi[7] = 0x01u;
    put16(qmi + 8, tlvLen);
    put16(qmi + 10, static_cast<uint16_t>(w.pos));
    memcpy(qmi + 12, pb, w.pos);
    const uint32_t totalLen = 12u + w.pos;
    if (qrtrEmit(kQrtrData, kSscClientPort, gSens.sscNode, gSens.sscPort, qmi, totalLen) == 0) {
        gSens.sscReqs++;
        return true;
    }
    return false;
}

void queryAllSuids()
{
    auto sendQuery = [](const char *name, bool regUpdates, bool defOnly) {
        uint8_t inner[64];
        PbWriter wi{inner, 0, sizeof(inner), false};
        wi.putBytes(1u, name, static_cast<uint32_t>(strlen(name)));
        wi.putVarint((2u << 3) | 0u); wi.putVarint(regUpdates ? 1u : 0u);
        wi.putVarint((3u << 3) | 0u); wi.putVarint(defOnly ? 1u : 0u);
        (void)sendSscRequest(kSuidLookupLo, kSuidLookupHi, kSnsSuidReqMsgId, inner, wi.pos, 0u);
    };
    for (unsigned i = 0; i < kSensCount; ++i) {
        sendQuery(kSensorNames[i], true, false);
    }
    sendQuery("registry", true, false);
    sendQuery("", false, false);
    gSens.suidQueried = true;
    gSens.suidQueryMs = nowMs();
}

void resetSensorsOnLinkReset()
{
    gSens.suidQueried = false;
    gSens.requeriedAfterRpc = false;
    gSens.triedAltMsgId = false;
    gSens.suidQueryMs = 0;
    gSens.sscClientId = 0;
    gSens.alsPrimeValid = false;
    for (unsigned i = 0; i < kSensCount; ++i) {
        gSens.sens[i].hasSuid = false;
        gSens.sens[i].subSent = false;
        gSens.sens[i].subFallback = false;
        gSens.sens[i].suidLo = 0;
        gSens.sens[i].suidHi = 0;
        gSens.sens[i].events = 0;
        gSens.sens[i].dataCount = 0;
        gSens.sens[i].lastMs = 0;
    }
}

void subscribeSensor(unsigned idx, bool useAltMode)
{
    auto &s = gSens.sens[idx];
    if (!s.hasSuid) return;
    // ALS 默认订阅 2 Hz 流式采样以匹配 3 点中值滤波（若无事件再回退 on-change）；Hall 默认 on-change。
    const bool onChange = (idx == kSensAls) ? useAltMode : ((!useAltMode) && (idx == kSensHall));
    if (onChange) {
        (void)sendSscRequest(s.suidLo, s.suidHi, kSnsStdOnChangeCfgMsgId, nullptr, 0u, 0u);
    } else {
        // Streaming sensor config: sample_rate (IEEE-754 float32): 2.0 Hz (0x40000000) for ALS/Hall, 5.0 Hz (0x40a00000) for IMU/Mag
        const uint32_t rateBits = (idx == kSensAls || idx == kSensHall) ? 0x40000000u : 0x40a00000u;
        uint8_t inner[16];
        PbWriter wi{inner, 0, sizeof(inner), false};
        wi.putVarint((1u << 3) | 5u);
        wi.putFixed32(rateBits);
        (void)sendSscRequest(s.suidLo, s.suidHi, kSnsStdSensorCfgMsgId, inner, wi.pos, 200000u);
    }
    s.subSent = true;
}

bool decodeSuidMsg(const uint8_t *buf, uint32_t len, uint64_t &lo, uint64_t &hi)
{
    PbReader r{buf, 0, len};
    bool gotLo = false, gotHi = false;
    while (r.pos < r.len) {
        uint64_t tag = 0;
        if (!r.readVarint(tag)) return false;
        const uint32_t field = static_cast<uint32_t>(tag >> 3);
        const uint32_t wire = static_cast<uint32_t>(tag & 7u);
        if (field == 1u && wire == 1u) { if (!r.readFixed64(lo)) return false; gotLo = true; }
        else if (field == 1u && wire == 0u) { if (!r.readVarint(lo)) return false; gotLo = true; }
        else if (field == 2u && wire == 1u) { if (!r.readFixed64(hi)) return false; gotHi = true; }
        else if (field == 2u && wire == 0u) { if (!r.readVarint(hi)) return false; gotHi = true; }
        else if (!r.skip(wire)) return false;
    }
    return gotLo && gotHi;
}

void decodeSuidEvent(const uint8_t *buf, uint32_t len)
{
    PbReader r{buf, 0, len};
    const uint8_t *dt = nullptr;
    uint32_t dtLen = 0;
    uint64_t lo = 0, hi = 0;
    bool hasSuid = false;
    uint32_t suidCount = 0;
    while (r.pos < r.len) {
        uint64_t tag = 0;
        if (!r.readVarint(tag)) return;
        const uint32_t field = static_cast<uint32_t>(tag >> 3);
        const uint32_t wire = static_cast<uint32_t>(tag & 7u);
        if (field == 1u && wire == 2u) {
            uint64_t slen = 0;
            if (!r.readVarint(slen) || slen > r.len - r.pos) return;
            dt = r.buf + r.pos;
            dtLen = static_cast<uint32_t>(slen);
            r.pos += dtLen;
        } else if (field == 2u && wire == 2u) {
            uint64_t mlen = 0;
            if (!r.readVarint(mlen) || mlen > r.len - r.pos) return;
            uint64_t tlo = 0, thi = 0;
            if (decodeSuidMsg(r.buf + r.pos, static_cast<uint32_t>(mlen), tlo, thi)) {
                suidCount++;
                if (!hasSuid) { lo = tlo; hi = thi; hasSuid = true; }
            }
            r.pos += static_cast<uint32_t>(mlen);
        } else {
            if (!r.skip(wire)) return;
        }
    }
    if (!dt || !dtLen) {
        if (suidCount) gSens.allSuidCount = suidCount;
        return;
    }
    if (!hasSuid) return;
    while (dtLen && dt[dtLen - 1] == 0) --dtLen;
    if (strEqBytes("registry", dt, dtLen)) {
        gSens.regSuidFound = suidCount;
        return;
    }
    for (unsigned i = 0; i < kSensCount; ++i) {
        if (strEqBytes(kSensorNames[i], dt, dtLen)) {
            gSens.sens[i].suidLo = lo;
            gSens.sens[i].suidHi = hi;
            gSens.sens[i].hasSuid = true;
            if (!gSens.sens[i].subSent) subscribeSensor(i, false);
            break;
        }
    }
}

void applyHallState(bool closed);

void decodeStdSensorEvent(unsigned idx, const uint8_t *buf, uint32_t len)
{
    if (idx == kSensAls && gDropStaleAlsEvents) return;
    auto &s = gSens.sens[idx];
    PbReader r{buf, 0, len};
    uint32_t cnt = 0;
    while (r.pos < r.len) {
        uint64_t tag = 0;
        if (!r.readVarint(tag)) return;
        const uint32_t field = static_cast<uint32_t>(tag >> 3);
        const uint32_t wire = static_cast<uint32_t>(tag & 7u);
        if (field == 1u && wire == 5u) {
            uint32_t bits = 0;
            if (!r.readFixed32(bits)) return;
            if (cnt < 4u) s.valMilli[cnt] = ieee754ToMilli(bits);
            cnt++;
        } else if (field == 1u && wire == 2u) {
            // Packed repeated float
            uint64_t plen = 0;
            if (!r.readVarint(plen) || plen > r.len - r.pos) return;
            const uint32_t end = r.pos + static_cast<uint32_t>(plen);
            while (r.pos + 4u <= end) {
                uint32_t bits = 0;
                r.readFixed32(bits);
                if (cnt < 4u) s.valMilli[cnt] = ieee754ToMilli(bits);
                cnt++;
            }
            r.pos = end;
        } else if (field == 2u && wire == 0u) {
            uint64_t st = 0;
            if (!r.readVarint(st)) return;
            s.status = static_cast<uint32_t>(st);
        } else {
            if (!r.skip(wire)) return;
        }
    }
    if (cnt) {
        s.dataCount = cnt;
        s.events++;
        s.lastMs = nowMs();
        if (idx == kSensAls) {
            gSens.alsPrimeValid = true;
            int32_t smoothedMlux = 0;
            if (opd2404_als_filter_push(&gAlsFilter, s.valMilli[0], s.lastMs, &smoothedMlux) &&
                opd2404_als_hid_update) {
                opd2404_als_hid_update(smoothedMlux);
            }
        } else if (idx == kSensHall) {
            // bu52053nvx 上报 1.0 表示磁铁靠近（合盖），0.0 表示开盖。
            const bool closed = s.valMilli[0] >= 500;
            if (closed) {
                if (++gSens.hallSeeCloseStreak >= 2u) {
                    gSens.hallStableRaw = 0u;
                    applyHallState(true);
                }
            } else {
                gSens.hallSeeCloseStreak = 0u;
                gSens.hallStableRaw = 1u;
                applyHallState(false);
            }
        }
    }
}

void decodeHallEvent(const uint8_t *buf, uint32_t len)
{
    auto &s = gSens.sens[kSensHall];
    PbReader r{buf, 0, len};
    bool gotState = false;
    int32_t valMilli = 0;
    uint32_t st = s.status;
    while (r.pos < r.len) {
        uint64_t tag = 0;
        if (!r.readVarint(tag)) return;
        const uint32_t field = static_cast<uint32_t>(tag >> 3);
        const uint32_t wire = static_cast<uint32_t>(tag & 7u);
        if (field == 1u && wire == 0u) {
            uint64_t v = 0;
            if (!r.readVarint(v)) return;
            // 高通 SEE sns_hall_event: 0 = FAR/开盖, 1 = NEAR/合盖
            valMilli = (v != 0u) ? 1000 : 0;
            gotState = true;
        } else if (field == 1u && wire == 5u) {
            uint32_t bits = 0;
            if (!r.readFixed32(bits)) return;
            valMilli = ieee754ToMilli(bits);
            gotState = true;
        } else if (field == 2u && wire == 0u) {
            uint64_t v = 0;
            if (!r.readVarint(v)) return;
            st = static_cast<uint32_t>(v);
        } else {
            if (!r.skip(wire)) return;
        }
    }
    if (!gotState) return;
    s.valMilli[0] = valMilli;
    s.status = st;
    s.dataCount = 1u;
    s.events++;
    s.lastMs = nowMs();
    const bool closed = s.valMilli[0] >= 500;
    if (closed) {
        // on-change 单次合盖事件（msgid=1026）直接生效，避免合盖只上报一次时漏触发。
        gSens.hallSeeCloseStreak = 0u;
        gSens.hallStableRaw = 0u;
        applyHallState(true);
    } else {
        gSens.hallSeeCloseStreak = 0u;
        gSens.hallStableRaw = 1u;
        applyHallState(false);
    }
}

void decodeClientEvent(const uint8_t *pb, uint32_t len)
{
    // Pass 1: find SUID (field 1) regardless of field ordering in the protobuf wire stream
    uint64_t suidLo = 0, suidHi = 0;
    bool hasSuid = false;
    {
        PbReader r1{pb, 0, len};
        while (r1.pos < r1.len) {
            uint64_t tag = 0;
            if (!r1.readVarint(tag)) break;
            const uint32_t field = static_cast<uint32_t>(tag >> 3);
            const uint32_t wire = static_cast<uint32_t>(tag & 7u);
            if (field == 1u && wire == 2u) {
                uint64_t slen = 0;
                if (!r1.readVarint(slen) || slen > r1.len - r1.pos) break;
                hasSuid = decodeSuidMsg(r1.buf + r1.pos, static_cast<uint32_t>(slen), suidLo, suidHi);
                r1.pos += static_cast<uint32_t>(slen);
            } else {
                if (!r1.skip(wire)) break;
            }
        }
    }
    if (hasSuid) gSens.lastIndSuidLo = suidLo;

    // Pass 2: decode all events (field 2)
    PbReader r{pb, 0, len};
    while (r.pos < r.len) {
        uint64_t tag = 0;
        if (!r.readVarint(tag)) return;
        const uint32_t field = static_cast<uint32_t>(tag >> 3);
        const uint32_t wire = static_cast<uint32_t>(tag & 7u);
        if (field == 2u && wire == 2u) {
            uint64_t elen = 0;
            if (!r.readVarint(elen) || elen > r.len - r.pos) return;
            PbReader er{r.buf + r.pos, 0, static_cast<uint32_t>(elen)};
            uint32_t msgId = 0;
            const uint8_t *payload = nullptr;
            uint32_t payLen = 0;
            while (er.pos < er.len) {
                uint64_t etag = 0;
                if (!er.readVarint(etag)) break;
                const uint32_t ef = static_cast<uint32_t>(etag >> 3);
                const uint32_t ew = static_cast<uint32_t>(etag & 7u);
                if (ef == 1u && ew == 5u) { if (!er.readFixed32(msgId)) break; }
                else if (ef == 1u && ew == 0u) { uint64_t v = 0; if (!er.readVarint(v)) break; msgId = static_cast<uint32_t>(v); }
                else if (ef == 3u && ew == 2u) {
                    uint64_t pl = 0;
                    if (!er.readVarint(pl) || pl > er.len - er.pos) break;
                    payload = er.buf + er.pos;
                    payLen = static_cast<uint32_t>(pl);
                    er.pos += payLen;
                } else {
                    if (!er.skip(ew)) break;
                }
            }
            if (msgId) gSens.lastIndEvtMsgId = msgId;
            if (hasSuid && payload && payLen) {
                if (suidLo == kSuidLookupLo && suidHi == kSuidLookupHi &&
                    (msgId == kSnsSuidEventMsgId || msgId == 1024u)) {
                    decodeSuidEvent(payload, payLen);
                } else if (gSens.sens[kSensHall].hasSuid &&
                           gSens.sens[kSensHall].suidLo == suidLo &&
                           gSens.sens[kSensHall].suidHi == suidHi) {
                    gSens.hallLastMsgId = msgId;
                    if (msgId == kSnsHallEventMsgId) {
                        decodeHallEvent(payload, payLen);
                    } else if (msgId == kSnsStdSensorEventMsgId) {
                        decodeStdSensorEvent(kSensHall, payload, payLen);
                    }
                } else if (msgId == kSnsStdSensorEventMsgId) {
                    for (unsigned i = 0; i < kSensCount; ++i) {
                        if (gSens.sens[i].hasSuid && gSens.sens[i].suidLo == suidLo && gSens.sens[i].suidHi == suidHi) {
                            decodeStdSensorEvent(i, payload, payLen);
                            break;
                        }
                    }
                }
            }
            r.pos += static_cast<uint32_t>(elen);
        } else {
            if (!r.skip(wire)) return;
        }
    }
}

void handleSscMessage(const uint8_t *data, uint32_t len)
{
    QmiMsg m{};
    if (!qmiParse(data, len, m)) return;
    if (m.type == 2u && m.msgId == kSscMsgReq) {
        gSens.sscResps++;
        uint32_t sz = 0;
        if (const uint8_t *cid = qmiTlv(m, 0x10u, sz); cid && sz == 8u) gSens.sscClientId = le64(cid);
        if (const uint8_t *res = qmiTlv(m, 0x11u, sz); res && sz == 4u) {
            gSens.sscLastResp = le32(res);
            if (gSens.sscLastResp != 0u) gSens.sscRespErrs++;
        } else if (const uint8_t *op = qmiTlv(m, 0x02u, sz); op && sz == 4u && le32(op) != 0u) {
            gSens.sscLastResp = le32(op);
            gSens.sscRespErrs++;
        }
    } else if (m.type == 4u && (m.msgId == kSscIndSmall || m.msgId == kSscIndLarge)) {
        gSens.sscInds++;
        gSens.lastIndQmi = m.msgId;
        uint32_t sz = 0;
        if (const uint8_t *cid = qmiTlv(m, 0x01u, sz); cid && sz == 8u) gSens.sscClientId = le64(cid);
        if (const uint8_t *arr = qmiTlv(m, 0x02u, sz); arr && sz >= 2u) {
            gSens.lastIndTlvLen = sz;
            const uint32_t copyN = sz < sizeof(gSens.lastIndRaw) ? sz : static_cast<uint32_t>(sizeof(gSens.lastIndRaw));
            memcpy(gSens.lastIndRaw, arr, copyN);
            gSens.lastIndRawLen = copyN;
            if (sz >= 2u && le16(arr) == sz - 2u) {
                decodeClientEvent(arr + 2u, sz - 2u);
            } else if (sz >= 4u && le32(arr) == sz - 4u) {
                decodeClientEvent(arr + 4u, sz - 4u);
            } else {
                decodeClientEvent(arr, sz);
            }
        }
    }
}

void handleRemoteServer(const uint8_t *w, bool add)
{
    const uint32_t svc = le32(w), inst = le32(w + 4), node = le32(w + 8), port = le32(w + 12);
    if (!svc && !inst && !node && !port) return;
    for (uint32_t i = 0; i < gSens.remoteCount; ++i) {
        if (gSens.remote[i].node != node || gSens.remote[i].port != port) continue;
        if (add) {
            gSens.remote[i].service = svc;
            gSens.remote[i].instance = inst;
        } else {
            gSens.remote[i] = gSens.remote[--gSens.remoteCount];
        }
        goto checkSsc;
    }
    if (add && gSens.remoteCount < kMaxRemoteSvcs) {
        gSens.remote[gSens.remoteCount++] = { svc, inst, node, port };
    }
checkSsc:
    if (svc == kSscService) {
        if (add) {
            gSens.sscFound = true;
            gSens.sscNode = node;
            gSens.sscPort = port;
            gSens.stage = 4;
        } else if (gSens.sscNode == node && gSens.sscPort == port) {
            gSens.sscFound = false;
            resetSensorsOnLinkReset();
        }
    }
}

void processQrtrPacket(const uint8_t *pkt, uint32_t len)
{
    if (len < kQrtrHeader || le32(pkt) != 1u) { gSens.qrtrBad++; return; }
    const uint32_t type = le32(pkt + 4u);
    const uint32_t srcNode = le32(pkt + 8u);
    const uint32_t srcPort = le32(pkt + 12u);
    const uint32_t confirm = le32(pkt + 16u);
    const uint32_t size = le32(pkt + 20u);
    const uint32_t dstNode = le32(pkt + 24u);
    const uint32_t dstPort = le32(pkt + 28u);
    if (size > len - kQrtrHeader) { gSens.qrtrBad++; return; }
    const uint8_t *data = pkt + kQrtrHeader;
    gSens.qrtrRx++;
    if (type == kQrtrData) {
        gSens.qrtrData++;
        if (dstPort == kLocatorPort) handleLocator(srcNode, srcPort, data, size);
        else if (dstPort == kSscClientPort) handleSscMessage(data, size);
        if (confirm) {
            // QRTR_TYPE_RESUME_TX carries the local client (dstNode, dstPort) whose RX flow window resumed.
            const uint32_t w[4] = { dstNode, dstPort, 0u, 0u };
            if (qrtrCtrl(kQrtrResumeTx, w) == 0) gSens.qrtrResumes++;
        }
        return;
    }
    if (size < 4u) { gSens.qrtrBad++; return; }
    switch (type) {
    case kQrtrHello:
        gSens.remoteNode = srcNode;
        if (!gSens.helloSent) {
            if (qrtrCtrl(kQrtrHello, nullptr) == 0) gSens.helloSent = true;
        }
        gSens.helloReceived = true;
        gSens.stage = 3;
        qrtrAnnounceLocal();
        break;
    case kQrtrNewServer:
    case kQrtrDelServer:
        if (size >= 20u) handleRemoteServer(data + 4u, type == kQrtrNewServer);
        break;
    case kQrtrNewLookup:
        if (size >= 12u) {
            gSens.lookupReqs++;
            gSens.lastLookupSvc = le32(data + 4u);
            gSens.lastLookupInst = le32(data + 8u);
            if (gSens.lastLookupSvc == kServlocService) {
                const uint32_t wLoc[4] = { kServlocService, kServlocInstance, kLocalNode, kLocatorPort };
                qrtrCtrl(kQrtrNewServer, wLoc);
            }
        }
        break;
    case kQrtrBye:
        gSens.remoteCount = 0;
        gSens.helloReceived = false;
        gSens.sscFound = false;
        resetSensorsOnLinkReset();
        break;
    default:
        break;
    }
}

void publishClamshell(bool closed)
{
    if (IOService *plat = IOService::getPlatform()) {
        plat->setProperty("AppleClamshellState", closed ? kOSBooleanTrue : kOSBooleanFalse);
    }
}

void applyHallState(bool closed)
{
    if (!closed) {
        gSens.hallBootClosed = false;
    }
    const uint32_t nextClosed = closed ? 1u : 0u;
    if (nextClosed == __atomic_load_n(&gSens.hallClosed, __ATOMIC_ACQUIRE)) return;
    __atomic_store_n(&gSens.hallClosed, nextClosed, __ATOMIC_RELEASE);
    gSens.hallChanges++;
    const int sleepEn = __atomic_load_n(&gSens.hallSleepEnabled, __ATOMIC_ACQUIRE);
    const bool suppressBootSleep = closed && gSens.hallBootClosed;
    IOLog("OPD2404 Hall: %s (chg=%u sleep_en=%d%s)\n",
          closed ? "closed" : "open", gSens.hallChanges, sleepEn,
          suppressBootSleep ? " boot-suppress" : "");
    publishClamshell(closed);
    if (sleepEn && !suppressBootSleep) {
        if (&opd2404_handle_lid_state) {
            opd2404_handle_lid_state(closed);
        } else if (opd2404_display_sleep_request) {
            opd2404_display_sleep_request(closed);
        }
    }
}

void initHallGpio()
{
    IODeviceMemory *mem = IODeviceMemory::withRange(kTlmmBase + static_cast<uint64_t>(kHallGpio) * 0x1000ULL, 0x1000ULL);
    if (!mem) return;
    gSens.hallMap = OSSharedPtr<IOMemoryMap>(mem->map(kIOMapAnywhere | kIOMapInhibitCache), OSNoRetain);
    mem->release();
    if (!gSens.hallMap) return;
    gSens.hallVa = static_cast<uintptr_t>(gSens.hallMap->getVirtualAddress());
    // func=0 (GPIO), pull=3 (上拉，适配开漏有源低 bu52053nvx), drv=0, oe=0 (输入)
    *reinterpret_cast<volatile uint32_t *>(gSens.hallVa + 0x00u) = 3u;
    __asm__ volatile("dsb sy" ::: "memory");
    gSens.hallCfg = *reinterpret_cast<volatile uint32_t *>(gSens.hallVa + 0x00u);
    const uint32_t raw = *reinterpret_cast<volatile uint32_t *>(gSens.hallVa + 0x04u) & 1u;
    gSens.hallBootRaw = raw;
    gSens.hallRaw = raw;
    // 保持 hallStableRaw=1 与 hallClosed=0 语义一致：合盖开机时允许 pollHallGpio() 防抖收敛到真实合盖态，
    // 同时以独立门禁 hallBootClosed 抑制开机瞬间强制休眠（直至首次开盖解除）。
    gSens.hallStableRaw = 1u;
    gSens.hallBootClosed = (raw == 0u);
    __atomic_store_n(&gSens.hallClosed, 0u, __ATOMIC_RELEASE);
    publishClamshell(false);
}

void pollHallGpio()
{
    if (!gSens.hallVa) return;
    const uint32_t raw = *reinterpret_cast<volatile uint32_t *>(gSens.hallVa + 0x04u) & 1u;
    gSens.hallRaw = raw;
    if (raw == gSens.hallStableRaw) {
        gSens.hallDebounce = 0u;
        return;
    }
    // Require 500 ms (10 x 50 ms) sustained magnet presence before sleeping, or
    // 1000 ms (20 x 50 ms) if active touch/keyboard input occurred in the last 1.5s,
    // so stray folio/keyboard/pencil magnets never blank an actively used display.
    // Opening/waking stays snappy at 150 ms (3 x 50 ms).
    unsigned needSamples = (raw == 0u) ? 10u : 3u;
    if (raw == 0u && opd2404_display_last_input_abs) {
        const uint64_t lastIn = opd2404_display_last_input_abs();
        const uint64_t nowAbs = mach_absolute_time();
        if (lastIn && nowAbs >= lastIn) {
            uint64_t ageNs = 0;
            absolutetime_to_nanoseconds(nowAbs - lastIn, &ageNs);
            if (ageNs < 1500000000ULL) needSamples = 20u;
        }
    }
    if (++gSens.hallDebounce < needSamples) return;
    gSens.hallDebounce = 0u;
    gSens.hallStableRaw = raw;
    // ROHM bu52053nvx is active-low open-drain (1=open, 0=magnet near/closed)
    applyHallState(raw == 0u);
}

bool sensorsPaused;
extern "C" void opd2404_sensors_system_sleep(bool pause)
{
    if (!gSens.lock) return;
    IOLockLock(gSens.lock);
    sensorsPaused = pause;
    if (!pause) {
        /* 通过原子代号通知 sensorsThread 单线程复位环境光滤波历史，避免跨线程数据竞争。 */
        __atomic_add_fetch(&gAlsResetGen, 1u, __ATOMIC_RELEASE);
    }
    IOLockWakeup(gSens.lock, &gSens.rxCount, false);
    IOLockUnlock(gSens.lock);
}

void sensorsThread(void *, wait_result_t)
{
    thread_set_thread_name(current_thread(), "opd2404-sensors");
    gSens.stage = 1;
    initHallGpio();

    if (opd2404_adsp_qrtr_attach) {
        opd2404_adsp_qrtr_attach(onQrtrState, onQrtrRx, nullptr);
    }
    if (opd2404_fastrpc_start) {
        opd2404_fastrpc_start();
    }

    uint32_t prevUp = 0, prevDown = 0;
    uint32_t seenAlsResetGen = __atomic_load_n(&gAlsResetGen, __ATOMIC_ACQUIRE);
    uint64_t nextHallMs = 0;

    for (;;) {
        IOLockLock(gSens.lock);
        while (sensorsPaused) IOLockSleep(gSens.lock, &gSens.rxCount, THREAD_UNINT);
        IOLockUnlock(gSens.lock);
        const uint32_t up = __atomic_load_n(&gSens.linkUpEvent, __ATOMIC_ACQUIRE);
        const uint32_t down = __atomic_load_n(&gSens.linkDownEvent, __ATOMIC_ACQUIRE);
        if (down != prevDown) {
            prevDown = down;
            gSens.linkDowns++;
            gSens.helloSent = false;
            gSens.helloReceived = false;
            gSens.remoteCount = 0;
            gSens.sscFound = false;
            resetSensorsOnLinkReset();
            gSens.stage = 1;
        }
        if (up != prevUp) {
            prevUp = up;
            gSens.linkUps++;
            gSens.helloSent = false;
            gSens.helloReceived = false;
            gSens.remoteNode = kQrtrNodeBroadcast;
            gSens.remoteCount = 0;
            gSens.sscFound = false;
            resetSensorsOnLinkReset();
            gSens.stage = 2;
            if (opd2404_adsp_qrtr_set_active) opd2404_adsp_qrtr_set_active(true);
            if (qrtrCtrl(kQrtrHello, nullptr) == 0) gSens.helloSent = true;
        }

        // 唤醒后在排空 rxRing 之前先复位环境光滤波历史与预热有效状态，并跳过休眠期间积压的旧代号 ALS 事件。
        const uint32_t alsGen = __atomic_load_n(&gAlsResetGen, __ATOMIC_ACQUIRE);
        if (alsGen != seenAlsResetGen) {
            seenAlsResetGen = alsGen;
            opd2404_als_filter_init(&gAlsFilter);
            gSens.alsPrimeValid = false;
        }
        // Drain all queued QRTR packets
        for (;;) {
            static uint8_t pkt[kQrtrMaxPkt];
            uint32_t len = 0;
            uint32_t pktAlsGen = seenAlsResetGen;
            IOSimpleLockLock(gSens.rxLock);
            if (gSens.rxCount) {
                auto &slot = gSens.rxRing[gSens.rxHead];
                len = slot.len;
                pktAlsGen = slot.alsGen;
                memcpy(pkt, slot.data, len);
                gSens.rxHead = (gSens.rxHead + 1u) % kRxRingSlots;
                gSens.rxCount--;
            }
            IOSimpleLockUnlock(gSens.rxLock);
            if (!len) break;
            const uint32_t curAlsGen = __atomic_load_n(&gAlsResetGen, __ATOMIC_ACQUIRE);
            if (curAlsGen != seenAlsResetGen) {
                seenAlsResetGen = curAlsGen;
                opd2404_als_filter_init(&gAlsFilter);
                gSens.alsPrimeValid = false;
            }
            gDropStaleAlsEvents = (pktAlsGen != seenAlsResetGen);
            processQrtrPacket(pkt, len);
            gDropStaleAlsEvents = false;
        }

        const uint64_t now = nowMs();

        const int rpcStage = opd2404_fastrpc_stage ? opd2404_fastrpc_stage() : 0;
        static uint64_t rpcReadyMs = 0;
        static bool requeriedSecond = false;
        if (rpcStage >= 5 && !rpcReadyMs) rpcReadyMs = now;

        // Once SEE (0x190) is announced, query SUIDs for all physical sensors
        if (gSens.sscFound) {
            if (!gSens.suidQueried) {
                queryAllSuids();
            } else if (!gSens.requeriedAfterRpc && rpcReadyMs && now > rpcReadyMs + 5000ULL) {
                gSens.requeriedAfterRpc = true;
                bool anySuid = false;
                for (unsigned i = 0; i < kSensCount; ++i) if (gSens.sens[i].hasSuid) anySuid = true;
                if (!anySuid) {
                    if (opd2404_adsp_qrtr_set_active) opd2404_adsp_qrtr_set_active(true);
                    IOSleep(10);
                    queryAllSuids();
                }
            } else if (gSens.requeriedAfterRpc && !requeriedSecond && rpcReadyMs && now > rpcReadyMs + 12000ULL) {
                requeriedSecond = true;
                bool anySuid = false;
                for (unsigned i = 0; i < kSensCount; ++i) if (gSens.sens[i].hasSuid) anySuid = true;
                if (!anySuid) {
                    if (opd2404_adsp_qrtr_set_active) opd2404_adsp_qrtr_set_active(true);
                    IOSleep(10);
                    queryAllSuids();
                }
            } else if (!gSens.triedAltMsgId && now > gSens.suidQueryMs + 6000ULL) {
                bool anySuid = false;
                for (unsigned i = 0; i < kSensCount; ++i) if (gSens.sens[i].hasSuid) anySuid = true;
                gSens.triedAltMsgId = true;
                if (!anySuid && gSens.sscInds == 0u) {
                    gSens.useVarintMsgId = !gSens.useVarintMsgId;
                    queryAllSuids();
                } else if (anySuid) {
                    // If ALS on-change got no events after 2.5s, try 2 Hz streaming
                    if (gSens.sens[kSensAls].hasSuid && !gSens.sens[kSensAls].events && !gSens.sens[kSensAls].subFallback) {
                        gSens.sens[kSensAls].subFallback = true;
                        subscribeSensor(kSensAls, true);
                    }
                    if (gSens.sens[kSensHall].hasSuid && !gSens.sens[kSensHall].events && !gSens.sens[kSensHall].subFallback) {
                        gSens.sens[kSensHall].subFallback = true;
                        subscribeSensor(kSensHall, true);
                    }
                    if (opd2404_adsp_qrtr_set_active) opd2404_adsp_qrtr_set_active(false);
                }
            } else if (gSens.triedAltMsgId && now > gSens.suidQueryMs + 15000ULL) {
                if (opd2404_adsp_qrtr_set_active) opd2404_adsp_qrtr_set_active(false);
            }
        }

        if (now >= nextHallMs) {
            pollHallGpio();
            nextHallMs = now + 50ULL;
        }
        if (__atomic_exchange_n(&gSens.wakeHallResubReq, 0u, __ATOMIC_ACQ_REL) != 0u &&
            gSens.sscFound && gSens.sens[kSensHall].hasSuid && !gSens.sens[kSensHall].events) {
            gSens.sens[kSensHall].subFallback = true;
            subscribeSensor(kSensHall, true);
        }
        // Keep AppleHIDALSService primed if PadAlsHid started after the initial ALS sample
        if (gSens.alsPrimeValid && gSens.sens[kSensAls].events && opd2404_als_hid_update && opd2404_als_hid_stats) {
            static uint64_t nextAlsSyncMs = 0;
            if (now >= nextAlsSyncMs) {
                uint32_t started = 0, reps = 0;
                opd2404_als_hid_stats(&started, &reps, nullptr, nullptr, nullptr, nullptr);
                if (started && reps == 0u) {
                    const int32_t primeMlux = gAlsFilter.initialized
                        ? gAlsFilter.last_pushed_mlux
                        : gSens.sens[kSensAls].valMilli[0];
                    opd2404_als_hid_update(primeMlux);
                }
                nextAlsSyncMs = now + 2000ULL;
            }
        }

        uint64_t deadline = 0;
        clock_interval_to_deadline(gSens.hallDebounce ? 50 : 200, kMillisecondScale, &deadline);
        IOLockLock(gSens.lock);
        if (!gSens.rxCount &&
            !__atomic_load_n(&gSens.wakeHallResubReq, __ATOMIC_ACQUIRE) &&
            __atomic_load_n(&gSens.linkUpEvent, __ATOMIC_ACQUIRE) == prevUp &&
            __atomic_load_n(&gSens.linkDownEvent, __ATOMIC_ACQUIRE) == prevDown) {
            IOLockSleepDeadline(gSens.lock, &gSens.rxCount, deadline, THREAD_UNINT);
        }
        IOLockUnlock(gSens.lock);
    }
}

} // namespace

extern "C" void opd2404_sensors_start(void)
{
    unsigned initial = 0;
    if (!__atomic_compare_exchange_n(&gSensStarted, &initial, 1u, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return;
    gSens.lock = IOLockAlloc();
    gSens.rxLock = IOSimpleLockAlloc();
    gSens.rxRing = IONewZero(RxSlot, kRxRingSlots);
    if (!gSens.lock || !gSens.rxLock || !gSens.rxRing) {
        gSens.stage = -1;
        return;
    }
    thread_t th = THREAD_NULL;
    if (kernel_thread_start(sensorsThread, nullptr, &th) == KERN_SUCCESS)
        thread_deallocate(th);
    else
        gSens.stage = -2;
}

extern "C" int32_t opd2404_sensors_get_lux_mlux(void)
{
    return (gSens.alsPrimeValid && gSens.sens[kSensAls].events) ? gSens.sens[kSensAls].valMilli[0] : -1;
}

extern "C" int opd2404_sensors_hall_closed(void)
{
    return static_cast<int>(__atomic_load_n(&gSens.hallClosed, __ATOMIC_ACQUIRE));
}

extern "C" int opd2404_sensors_refresh_hall_on_wake(void)
{
    if (!gSens.hallVa) {
        return static_cast<int>(__atomic_load_n(&gSens.hallClosed, __ATOMIC_ACQUIRE));
    }
    const uint32_t prevClosed = __atomic_load_n(&gSens.hallClosed, __ATOMIC_ACQUIRE);
    unsigned ones = 0u;
    for (unsigned i = 0u; i < 3u; ++i) {
        if (i) IODelay(80);
        ones += (*reinterpret_cast<volatile uint32_t *>(gSens.hallVa + 0x04u) & 1u);
    }
    const uint32_t raw = (ones >= 2u) ? 1u : 0u;
    const bool closed = (raw == 0u);
    const uint32_t nextClosed = closed ? 1u : 0u;
    gSens.hallRaw = raw;
    gSens.hallStableRaw = raw;
    gSens.hallDebounce = 0u;
    gSens.hallSeeCloseStreak = 0u;
    if (!closed) {
        gSens.hallBootClosed = false;
    }
    // 唤醒阶段仅同步刷新霍尔状态与 AppleClamshellState，禁止在清除 gSystemSleeping
    // 及恢复 GPU/GLINK/sensors/cpuidle 前提前触发亮屏或用户活跃请求；显示恢复统一由 PadSleep.cpp 编排。
    if (nextClosed != prevClosed) {
        __atomic_store_n(&gSens.hallClosed, nextClosed, __ATOMIC_RELEASE);
        gSens.hallChanges++;
        IOLog("OPD2404 Hall: %s on wake (chg=%u)\n", closed ? "closed" : "open", gSens.hallChanges);
    }
    publishClamshell(closed);
    // 唤醒请求无条件投递给 sensorsThread 单线程核验并重订阅，持锁唤醒以防 lost-wakeup 竞态。
    __atomic_store_n(&gSens.wakeHallResubReq, 1u, __ATOMIC_RELEASE);
    if (gSens.lock) {
        IOLockLock(gSens.lock);
        IOLockWakeup(gSens.lock, &gSens.rxCount, false);
        IOLockUnlock(gSens.lock);
    }
    return closed ? 1 : 0;
}

extern "C" int opd2404_sensors_get_hall_sleep(void)
{
    return __atomic_load_n(&gSens.hallSleepEnabled, __ATOMIC_ACQUIRE);
}

extern "C" void opd2404_sensors_set_hall_sleep(int enable)
{
    __atomic_store_n(&gSens.hallSleepEnabled, enable ? 1 : 0, __ATOMIC_RELEASE);
}

extern "C" unsigned opd2404_sensors_report(char *out, size_t room)
{
    const int32_t st = gSens.stage;
    if (!st) return 0;
    char glinkUnk[96]{};
    if (opd2404_adsp_glink_unknown_names) opd2404_adsp_glink_unknown_names(glinkUnk, sizeof(glinkUnk));
    int n = snprintf(
        out, room,
        "OPD2404 sensors: stage=%d hall_gpio66=(cfg=0x%x boot=%u raw=%u closed=%u chg=%u sleep_en=%d)\n"
        "  qrtr: up=%u/%u hello=%u/%u node=%d rx=%u(data=%u,bad=%u,drop=%u) tx=%u(fail=%u) loc=%u/%u lkp=%u(%x:%x) svcs=%u glink_unk='%s'\n"
        "  ssc(0x190): found=%u(%u:%u) vid=%u req=%u resp=%u(err=%u,last=0x%x) ind=%u(qmi=0x%x,tlv=%u,evt=%u,suid=0x%llx) reg=%u all=%u cid=0x%llx\n"
        "  als(tcs3701): suid=%u ev=%u mlux=%d raw=%d st=%u\n"
        "  accel(icm4x607): suid=%u ev=%u m_s2_milli=(%d,%d,%d) st=%u\n"
        "  gyro(icm4x607): suid=%u ev=%u rad_s_milli=(%d,%d,%d) st=%u\n"
        "  mag(mmc56x3x): suid=%u ev=%u uT_milli=(%d,%d,%d) st=%u\n"
        "  hall_see(bu52053): suid=%u ev=%u val=%d st=%u msg=%u\n",
        st, gSens.hallCfg, gSens.hallBootRaw, gSens.hallRaw,
        __atomic_load_n(&gSens.hallClosed, __ATOMIC_ACQUIRE), gSens.hallChanges,
        __atomic_load_n(&gSens.hallSleepEnabled, __ATOMIC_ACQUIRE),
        gSens.linkUps, gSens.linkDowns, gSens.helloSent ? 1u : 0u, gSens.helloReceived ? 1u : 0u,
        gSens.helloReceived ? static_cast<int>(gSens.remoteNode) : -1,
        gSens.qrtrRx, gSens.qrtrData, gSens.qrtrBad, gSens.rxDrops, gSens.qrtrTx, gSens.qrtrTxFail,
        gSens.locReqs, gSens.locAns, gSens.lookupReqs, gSens.lastLookupSvc, gSens.lastLookupInst, gSens.remoteCount,
        glinkUnk,
        gSens.sscFound ? 1u : 0u, gSens.sscNode, gSens.sscPort, gSens.useVarintMsgId ? 1u : 0u,
        gSens.sscReqs, gSens.sscResps, gSens.sscRespErrs, gSens.sscLastResp, gSens.sscInds,
        static_cast<unsigned>(gSens.lastIndQmi), gSens.lastIndTlvLen, gSens.lastIndEvtMsgId,
        static_cast<unsigned long long>(gSens.lastIndSuidLo), gSens.regSuidFound, gSens.allSuidCount,
        static_cast<unsigned long long>(gSens.sscClientId),
        gSens.sens[kSensAls].hasSuid ? 1u : 0u, gSens.sens[kSensAls].events,
        gSens.sens[kSensAls].valMilli[0], gSens.sens[kSensAls].valMilli[1], gSens.sens[kSensAls].status,
        gSens.sens[kSensAccel].hasSuid ? 1u : 0u, gSens.sens[kSensAccel].events,
        gSens.sens[kSensAccel].valMilli[0], gSens.sens[kSensAccel].valMilli[1], gSens.sens[kSensAccel].valMilli[2], gSens.sens[kSensAccel].status,
        gSens.sens[kSensGyro].hasSuid ? 1u : 0u, gSens.sens[kSensGyro].events,
        gSens.sens[kSensGyro].valMilli[0], gSens.sens[kSensGyro].valMilli[1], gSens.sens[kSensGyro].valMilli[2], gSens.sens[kSensGyro].status,
        gSens.sens[kSensMag].hasSuid ? 1u : 0u, gSens.sens[kSensMag].events,
        gSens.sens[kSensMag].valMilli[0], gSens.sens[kSensMag].valMilli[1], gSens.sens[kSensMag].valMilli[2], gSens.sens[kSensMag].status,
        gSens.sens[kSensHall].hasSuid ? 1u : 0u, gSens.sens[kSensHall].events,
        gSens.sens[kSensHall].valMilli[0], gSens.sens[kSensHall].status, gSens.hallLastMsgId);
    if (n <= 0 || static_cast<size_t>(n) >= room) return 0;
    size_t pos = static_cast<size_t>(n);
    if (opd2404_als_hid_stats && pos + 64 < room) {
        uint32_t stHid = 0, reps = 0, errs = 0, gets = 0, sets = 0, mlux = 0;
        opd2404_als_hid_stats(&stHid, &reps, &errs, &gets, &sets, &mlux);
        int w = snprintf(out + pos, room - pos,
                         "  als_hid: started=%u reports=%u errors=%u feat_get=%u feat_set=%u last_mlux=%u\n",
                         stHid, reps, errs, gets, sets, mlux);
        if (w > 0 && static_cast<size_t>(w) < room - pos) pos += static_cast<size_t>(w);
    }
    if (opd2404_fastrpc_report && pos + 32 < room) {
        pos += opd2404_fastrpc_report(out + pos, room - pos);
    }
    if (gSens.remoteCount && pos + 16 < room) {
        int w = snprintf(out + pos, room - pos, "  qrtr_svcs:");
        if (w > 0) pos += static_cast<size_t>(w);
        for (uint32_t i = 0; i < gSens.remoteCount && pos + 20 < room; ++i) {
            w = snprintf(out + pos, room - pos, " %x:%x", gSens.remote[i].service, gSens.remote[i].instance);
            if (w > 0) pos += static_cast<size_t>(w);
        }
        if (pos + 2 < room) { out[pos++] = '\n'; out[pos] = 0; }
    }
    if (gSens.lastIndRawLen && pos + 20 < room) {
        int w = snprintf(out + pos, room - pos, "  ind_raw:");
        if (w > 0) pos += static_cast<size_t>(w);
        for (uint32_t i = 0; i < gSens.lastIndRawLen && pos + 4 < room; ++i) {
            w = snprintf(out + pos, room - pos, " %02x", gSens.lastIndRaw[i]);
            if (w > 0) pos += static_cast<size_t>(w);
        }
        if (pos + 2 < room) { out[pos++] = '\n'; out[pos] = 0; }
    }
    return static_cast<unsigned>(pos);
}
