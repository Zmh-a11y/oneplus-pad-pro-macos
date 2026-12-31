// SPDX-License-Identifier: BSD-2-Clause-Patent
// 专用 NT36532 SPI 引脚由引导固件默认置为 GPIO 模式：用于芯片探测，以及在 GENI GPI DMA
// （PadTouchGpiWire.inc）被禁用或异常回退时作为兜底软模拟 SPI（Mode 0，1 us 半周期）。
struct PadTouchWire {
    void *pins, *panel;
    uint32_t config[5], output[5], irqConfig;
    nvt_chip *loading;
    uint32_t irqSense;
    bool edgeCapture, fastEvents, gpi;
};
static uint32_t padTouchBusState, padTouchFw, padTouchFwInverse, padTouchPid, padTouchProtocol, padTouchTrim, padTouchReset;
static uint32_t padTouchPackets, padTouchContacts, padTouchBadPackets;
static uint32_t padTouchHeartbeat, padTouchWdt, padTouchEmptyBus, padTouchChecksum, padTouchIrqHigh, padTouchEdges, padTouchSense;
static uint32_t padTouchControllerState, padTouchModeAcks, padTouchRecovery, padTouchFaultState, padTouchFaultCode;
static uint32_t padTouchHistory, padTouchBadHeader;
static uint32_t padTouchReloadsSpared;
static uint32_t padTouchProbeFw, padTouchRecoveryDeferred;
static uint32_t padTouchSuspendAcks, padTouchResumes, padTouchResumeErrors, padTouchGestureWakes;
static int padTouchCharger = -1;
extern "C" void opd2404_touch_power_connected(bool connected)
{
    __atomic_store_n(&padTouchCharger, connected ? 1 : 0, __ATOMIC_RELEASE);
}
static uint32_t padTouchDownloadStage, padTouchAttempt, padTouchWritten, padTouchId;
static int32_t padTouchDownloadResult;
// 总线只由触控线程访问，冷启动和休眠手势不受唤醒中止条件影响。
static bool padTouchResumeLoading;
static uint32_t padTouchLightResumes, padTouchWakeStatus;
static inline uint32_t padTouchResumeBackoffMs(unsigned round)
{
    if (round <= 1u) return 200u;
    if (round == 2u) return 500u;
    if (round == 3u) return 1000u;
    return 2000u;
}
extern "C" IOReturn armcpu_spi_share(uint32_t, void (*)(void *), void *);
static IOSimpleLock *padTouchIrqLock;
static void *padTouchIrqPanel;
static unsigned padTouchIrqs, padTouchWaits, padTouchTimeouts, padTouchPolls;

// GPIO162 has its own falling-edge status. Only acknowledge this pin on the
// shared TLMM summary (stock SPI 208). Its target field starts at bit 8.
static void padTouchInterrupt(void *)
{
    auto state = IOSimpleLockLockDisableInterrupt(padTouchIrqLock);
    const bool ours = padTouchIrqPanel && (readRegister(padTouchIrqPanel, 4096 + 12) & 1)
        && (readRegister(padTouchIrqPanel, 4096 + 8) & 1);
    if (ours) {
        writeRegister(padTouchIrqPanel, 4096 + 12, 0);
        __atomic_add_fetch(&padTouchIrqs, 1u, __ATOMIC_RELEASE);
    }
    IOSimpleLockUnlockEnableInterrupt(padTouchIrqLock, state);
    if (ours) thread_wakeup((event_t)&padTouchIrqs);
}

static bool padTouchArmInterrupt(PadTouchWire &wire)
{
    if (!wire.edgeCapture) return false;
    padTouchIrqLock = IOSimpleLockAlloc();
    if (!padTouchIrqLock) return false;
    if (armcpu_spi_share(32 + 208, padTouchInterrupt, nullptr) != kIOReturnSuccess) {
        IOSimpleLockFree(padTouchIrqLock);
        padTouchIrqLock = nullptr;
        return false;
    }
    auto state = IOSimpleLockLockDisableInterrupt(padTouchIrqLock);
    const uint32_t raw = readRegister(wire.panel, 4096 + 8);
    const uint32_t route = (raw & ~(7u << 8)) | (3u << 8) | 1u;
    writeRegister(wire.panel, 4096 + 8, route);
    const bool enabled = (readRegister(wire.panel, 4096 + 8) & 0x71fu) == (route & 0x71fu);
    if (enabled) padTouchIrqPanel = wire.panel;
    else writeRegister(wire.panel, 4096 + 8, raw);
    IOSimpleLockUnlockEnableInterrupt(padTouchIrqLock, state);
    return enabled;
}

// Keep RAW_STATUS enabled so a fresh edge stays latched while the worker
// services a fault. Only mask the forwarding bit of GPIO162.
static void padTouchForward(PadTouchWire &wire, bool enabled)
{
    auto state = IOSimpleLockLockDisableInterrupt(padTouchIrqLock);
    uint32_t cfg = readRegister(wire.panel, 4096 + 8);
    writeRegister(wire.panel, 4096 + 8, enabled ? cfg | 1u : cfg & ~1u);
    IOSimpleLockUnlockEnableInterrupt(padTouchIrqLock, state);
}

static void padTouchWait(bool routed, unsigned generation)
{
    if (!routed) { __atomic_add_fetch(&padTouchPolls, 1u, __ATOMIC_RELAXED); IOSleep(5); return; }
    // GPIO162 also reads low at idle on stock Android. The deadline checks
    // display power changes; only a new falling edge warrants an SPI read.
    uint64_t deadline;
    clock_interval_to_deadline(100, kMillisecondScale, &deadline);
    if (assert_wait_deadline((event_t)&padTouchIrqs, THREAD_UNINT, deadline) != THREAD_WAITING) return;
    if (__atomic_load_n(&padTouchIrqs, __ATOMIC_ACQUIRE) != generation) {
        clear_wait(current_thread(), THREAD_AWAKENED);
        return;
    }
    __atomic_add_fetch(&padTouchWaits, 1u, __ATOMIC_RELAXED);
    if (thread_block(THREAD_CONTINUE_NULL) == THREAD_TIMED_OUT)
        __atomic_add_fetch(&padTouchTimeouts, 1u, __ATOMIC_RELAXED);
}

static void padTouchPin(PadTouchWire &w, unsigned pin, bool high)
{
    writeRegister(pin == 4 ? w.panel : w.pins, (pin == 4 ? 0 : pin * 4096) + 4, high ? 2 : 0);
}

#include "PadTouchGpiWire.inc"

static void padTouchResetController(PadTouchWire &wire)
{
    // The stock ts_reset_active pinctrl state drives the dedicated reset low;
    // nvt_power_control releases it before chip identification.
    padTouchPin(wire, 4, false);
    IOSleep(10);
    padTouchPin(wire, 4, true);
    IOSleep(30);
}

static void padTouchHalfPeriod(bool bulk)
{
    if (!bulk) { IODelay(1); return; }
    // SM8650 架构计时器频率为 19.2 MHz，4 个周期约 208 ns，满足面板 12 MHz 时序上限。
    // 使用换行分隔指令，避免 Apple Clang 汇编器将分号视为注释截断 mrs 指令。
    uint64_t begin, now;
    __asm__ volatile("isb\n\tmrs %0, cntpct_el0" : "=r"(begin));
    do {
        __asm__ volatile("isb\n\tmrs %0, cntpct_el0" : "=r"(now));
    } while (now - begin < 4);
}

extern "C" volatile uint32_t opd2404_panel_reset_gen __attribute__((weak_import));

// 仅大块 SRAM 写省略逐位屏障，片选、读包和普通命令仍由原接口同步。
static inline void padTouchPinWrite(PadTouchWire &w, unsigned pin, bool high, bool bulkWrite)
{
    if (!bulkWrite) { padTouchPin(w, pin, high); return; }
    *reinterpret_cast<volatile uint32_t *>(reinterpret_cast<uintptr_t>(w.pins) + pin * 4096u + 4u) = high ? 2u : 0u;
}

static int padTouchXfer(void *cookie, const uint8_t *tx, uint8_t *rx, size_t bytes)
{
    if (!tx || !bytes || bytes > NVT_TRANSFER_LEN + 1) return NVT_ERR_PARAM;
    auto &wire = *static_cast<PadTouchWire *>(cookie);
    if (padTouchResumeLoading && padDisplayAsleep()) return NVT_ERR_FW;
    if (wire.loading) {
        __atomic_store_n(&padTouchDownloadStage, wire.loading->dl_stage, __ATOMIC_RELAXED);
        __atomic_store_n(&padTouchAttempt, wire.loading->dl_attempt, __ATOMIC_RELAXED);
        if (wire.loading->dl_stage == 4 && !rx && bytes > 3)
            __atomic_add_fetch(&padTouchWritten, uint32_t(bytes - 1), __ATOMIC_RELAXED);
    }
    if (wire.gpi) {
        if (padGpiTransfer(wire, tx, rx, bytes)) return 0;
        if (padTouchResumeLoading && padDisplayAsleep()) return NVT_ERR_FW;
    }
    uint64_t timerHz;
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(timerHz));
    const bool bulkWrite = wire.loading != nullptr && !rx && bytes > 255 && wire.loading->dl_stage == 4 && timerHz == 19200000;
    const bool bulk = timerHz == 19200000 && (bulkWrite || wire.fastEvents);
    padTouchPin(wire, 3, false);
    IODelay(1);
    for (size_t n = 0; n < bytes; ++n) {
        if (bulkWrite && padTouchResumeLoading && !(n & 255u) && padDisplayAsleep()) {
            padTouchPin(wire, 3, true);
            IODelay(1);
            return NVT_ERR_FW;
        }
        uint8_t value = 0;
        for (unsigned bit = 0; bit < 8; ++bit) {
            padTouchPinWrite(wire, 1, (tx[n] & (0x80u >> bit)) != 0, bulkWrite);
            padTouchHalfPeriod(bulk);
            padTouchPinWrite(wire, 2, true, bulkWrite);
            padTouchHalfPeriod(bulk);
            if (rx) value = static_cast<uint8_t>((value << 1) | (readRegister(wire.pins, 4) & 1));
            padTouchPinWrite(wire, 2, false, bulkWrite);
        }
        if (rx) rx[n] = value;
    }
    IODelay(1);
    padTouchPin(wire, 3, true);
    IODelay(1);
    return 0;
}

static bool padTouchTakePins(PadTouchWire &w)
{
    for (unsigned i = 0; i < 5; ++i) {
        void *region = i == 4 ? w.panel : w.pins;
        const unsigned offset = i == 4 ? 0 : i * 4096;
        w.config[i] = readRegister(region, offset);
        w.output[i] = readRegister(region, offset + 4);
        // All five pins must already belong to GPIO. SCLK, MOSI and MISO
        // must be undriven when taking ownership of this board-only bus.
        if (w.config[i] == UINT32_MAX || w.output[i] == UINT32_MAX ||
            (w.config[i] & (15u << 2)) || (i < 3 && (w.config[i] & (1u << 9)))) return false;
    }
    w.irqConfig = readRegister(w.panel, 4096);
    // The stock IRQ pin uses GPIO input, no bias, 8 mA. Firmware left
    // the pad in pull-down, which can hold an undriven active-low IRQ low.
    if (w.irqConfig == UINT32_MAX || (w.irqConfig & ((15u << 2) | (1u << 9)))) return false;
    writeRegister(w.panel, 4096, (w.irqConfig & ~(3u | (7u << 6))) | (3u << 6));
    // The four stock SPI pads use 6 mA. Keep MISO undriven in GPIO mode.
    writeRegister(w.pins, 0, (w.config[0] & ~(3u | (7u << 6))) | (2u << 6));
    constexpr unsigned acquireOrder[]{3, 2, 1, 4};
    for (unsigned i : acquireOrder) {
        padTouchPin(w, i, i == 3);
        const uint32_t electrical = (w.config[i] & ~(3u | (7u << 6))) | ((i == 4 ? 3u : 2u) << 6);
        writeRegister(i == 4 ? w.panel : w.pins, i == 4 ? 0 : i * 4096, electrical | (1u << 9));
    }
    padTouchResetController(w);
    return true;
}

static void padTouchReleasePins(PadTouchWire &w)
{
    if (w.gpi) padGpiEnd(w, 3);
    padTouchPin(w, 3, true);
    if (w.edgeCapture) {
        writeRegister(w.panel, 4096 + 8, w.irqSense);
        writeRegister(w.panel, 4096 + 12, 0);
    }
    writeRegister(w.panel, 4096, w.irqConfig);
    writeRegister(w.pins, 0, w.config[0]);
    constexpr unsigned releaseOrder[]{4, 1, 2, 3};
    for (unsigned i : releaseOrder) {
        // Disable an originally undriven pin before restoring its output latch.
        if (!(w.config[i] & (1u << 9)))
            writeRegister(i == 4 ? w.panel : w.pins, i == 4 ? 0 : i * 4096, w.config[i]);
        padTouchPin(w, i, (w.output[i] & 2) != 0);
        if (w.config[i] & (1u << 9))
            writeRegister(i == 4 ? w.panel : w.pins, i == 4 ? 0 : i * 4096, w.config[i]);
    }
}


extern "C" void opd2404_hid_start(bool);
extern "C" void opd2404_digitizer_frame(const uint8_t *);
extern "C" void opd2404_pen_frame(const uint8_t *);
extern "C" void opd2404_digitizer_reset(void);
extern "C" bool opd2404_digitizer_wake_gesture(void);
extern "C" unsigned opd2404_digitizer_report(char *, size_t);

static bool padTouchValidFirmware(const uint8_t *info)
{
    // 校验 Novatek 固件信息头自反字节以及本板 CSOT/NT36532 协议与 PID，不限定特定 ColorOS 底包的固件版本号。
    return uint8_t(info[0] + info[1]) == 255 && info[0] != 0 &&
        info[12] == 0xf1 && info[34] == 0x91 && info[35] == 0x5f;
}

static bool padTouchLoadFirmware(nvt_chip &chip, uint8_t *info, bool probe = false)
{
    OSSharedPtr<IORegistryEntry> chosen(IORegistryEntry::fromPath("/chosen", gIODTPlane), OSNoRetain);
    const char *key = probe ? "opd2404-nt36532-probe-fw" : "opd2404-nt36532-fw";
    auto *data = chosen ? OSDynamicCast(OSData, chosen->getProperty(key)) : nullptr;
    if (!data && !probe && chosen)
        data = OSDynamicCast(OSData, chosen->getProperty("opd2404-nt36532-probe-fw"));
    const unsigned fwBytes = data ? data->getLength() : 0;
    if (!data || fwBytes < 65536u || fwBytes > 524288u) { padTouchDownloadResult = NVT_ERR_FW; return false; }
    const auto *img = static_cast<const uint8_t *>(data->getBytesNoCopy());
    // 兼容不同 ColorOS 底包版本的 NT36532 触控固件，依靠下方 nvt_fw_parse 分区结构与硬件 CRC 校验合法性。
    auto &line = *static_cast<PadTouchWire *>(chip.bus->ctx);
    padGpiAgain(line);
    const uint64_t began = padGpiPort.micros();
    // 仅在首次探测时识别芯片；看门狗恢复时由下载器走标准 bootloader 复位。
    int rc = chip.map ? 0 : nvt_identify(&chip);
    padTouchId = (uint32_t(chip.id[3]) << 16) | (uint32_t(chip.id[4]) << 8) | chip.id[5];
    padTouchDownloadResult = rc;
    if (rc || !chip.map || padTouchId != 0x326503) return false;
    static nvt_map boardMap;
    boardMap = *chip.map;
    boardMap.event_buf = 0x125800;  // stock NT36532 uses this base for both topologies
    chip.map = &boardMap;
    auto *tx = static_cast<uint8_t *>(IOMalloc(NVT_TRANSFER_LEN + 8));
    auto *rx = static_cast<uint8_t *>(IOMalloc(NVT_READ_MAX + 2));
    auto *fw = static_cast<nvt_fw *>(IOMalloc(sizeof(nvt_fw)));
    auto *originalTx = chip.scratch, *originalRx = chip.rxbuf;
    if (tx && rx && fw) {
        chip.scratch = tx;
        chip.rxbuf = rx;
        rc = nvt_fw_parse(fw, img, fwBytes);
        if (!rc && fw->count >= 2 && fw->count <= NVT_MAX_PARTITIONS) {
            for (unsigned i = 0; i < fw->count; ++i) {
                const auto &part = fw->part[i];
                if (part.size && uint64_t(part.bin_addr) + part.size > fw->size) rc = NVT_ERR_FW;
            }
            // The stock no-flash package carries both hardware CRC words in its header.
            for (unsigned i = 0; i < 2; ++i) {
                const uint8_t *w = img + 0x18 + 4 * i;
                fw->part[i].crc = uint32_t(w[0]) | uint32_t(w[1]) << 8 |
                    uint32_t(w[2]) << 16 | uint32_t(w[3]) << 24;
            }
            if (!rc) {
                __atomic_store_n(&padTouchBusState, 4u, __ATOMIC_RELEASE);
                auto *wire = static_cast<PadTouchWire *>(chip.bus->ctx);
                wire->loading = &chip;
                rc = nvt_download_firmware(&chip, fw);
                wire->loading = nullptr;
                __atomic_store_n(&padTouchDownloadStage, chip.dl_stage, __ATOMIC_RELAXED);
            }
            if (!rc) rc = nvt_read(&chip, boardMap.event_buf + 0x78, info, 38);
        } else if (!rc) rc = NVT_ERR_FW;
        chip.scratch = originalTx;
        chip.rxbuf = originalRx;
    } else rc = kIOReturnNoMemory;
    if (fw) IOFree(fw, sizeof(nvt_fw));
    if (rx) IOFree(rx, NVT_READ_MAX + 2);
    if (tx) IOFree(tx, NVT_TRANSFER_LEN + 8);
    padTouchDownloadResult = rc;
    padGpi.loadMs = uint32_t((padGpiPort.micros() - began) / 1000);
    return !rc && padTouchValidFirmware(info);
}

static bool padTouchCommand(nvt_chip &chip, const uint8_t *bytes, unsigned length)
{
    uint8_t reply = 0xff;
    if (nvt_write(&chip, 0x125850, bytes, length)) return false;
    for (unsigned i = 0; i < 5 && reply; ++i) {
        IOSleep(20);
        if (nvt_read(&chip, 0x125850, &reply, 1)) return false;
    }
    return !reply;
}

// 返回控制器是否已就绪。附加模式的应答单独按位记录。
static bool padTouchNormalModes(nvt_chip &chip, int &appliedPower, uint32_t &pending)
{
    struct Command { uint8_t bytes[3], length; };
    // 原厂横屏面板的初始化命令。
    const int online = __atomic_load_n(&padTouchCharger, __ATOMIC_ACQUIRE);
    const Command commands[] = {{{0x7c, 0x28, 0}, 2}, {{uint8_t(online ? 0x53 : 0x51), 0, 0}, uint8_t(online >= 0)},
        {{0x7e, 0, 0}, 1}, {{0x7f, 0x0d, 0xff}, 3}, {{0x7f, 0x0c, 0xff}, 3},
        {{0x7f, 0x11, 0}, 2}, {{0x7f, 0x07, 0}, 2}};
    constexpr unsigned count = sizeof(commands) / sizeof(commands[0]);
    if (!pending) {
        pending = (1u << count) - 1;
        appliedPower = -1;
        __atomic_store_n(&padTouchModeAcks, 0u, __ATOMIC_RELAXED);
    }
    uint8_t status = 0;
    for (unsigned i = 0; i < 100; ++i) {
        if (nvt_read(&chip, 0x125860, &status, 1)) return false;
        __atomic_store_n(&padTouchControllerState, uint32_t(status), __ATOMIC_RELAXED);
        if (status >= 0xa3 && status <= 0xaf) break;
        IOSleep(10);
    }
    if (!(status >= 0xa3 && status <= 0xaf)) return false;
    for (unsigned i = 0; i < count; ++i) {
        const auto &cmd = commands[i];
        if (!(pending & (1u << i))) continue;
        if (!cmd.length) { pending &= ~(1u << i); continue; }
        // 单条命令未确认时仍继续配置其余模式。
        if (padTouchCommand(chip, cmd.bytes, cmd.length)) {
            if (cmd.bytes[0] == 0x53 || cmd.bytes[0] == 0x51) appliedPower = online;
            pending &= ~(1u << i);
            __atomic_add_fetch(&padTouchModeAcks, 1u, __ATOMIC_RELAXED);
        }
    }
    return true;
}

static void padRunTouchWire(const TouchTransport &s)
{
    if (s.result || !s.gpiRead || !s.streamScanned || s.gpiContext[0] || s.gpiContext[1] ||
        s.gpiContext[2] || s.streamMatches || (s.serialStatus & ((1u << 12) | GENI_STATUS_M_ACTIVE))) return;
    auto pins = mapRegion(0x0f130000, 4 * 4096, true);
    auto panel = mapRegion(0x0f1a1000, 2 * 4096, true);
    if (!pins || !panel) return;
    PadTouchWire wire{base(pins), base(panel), {}, {}, 0, nullptr, 0, false, false, false};
    __atomic_store_n(&padTouchBusState, 1u, __ATOMIC_RELEASE);
    if (!padTouchTakePins(wire)) return;
    nvt_bus bus{&wire, padTouchXfer, [](void *, unsigned ms) { IOSleep(ms); }};
    // nvt_read only touches len+2 bytes for these bounded event and identity reads.
    uint8_t scratch[128]{}, rx[128]{}, info[38]{}, trim[6]{}, packet[120]{};
    nvt_chip chip{}; chip.bus = &bus; chip.scratch = scratch; chip.rxbuf = rx;
    const int idStatus = nvt_read(&chip, 0x1fb104, trim, sizeof(trim));
    const int infoStatus = nvt_read(&chip, 0x125878, info, sizeof(info));
    __atomic_store_n(&padTouchTrim, idStatus ? 0 : (uint32_t(trim[3]) << 16 | uint32_t(trim[4]) << 8 | trim[5]), __ATOMIC_RELAXED);
    if (!idStatus) padGpiEnable(wire, chip, trim);
    __atomic_store_n(&padTouchReset, readRegister(wire.panel, 4) & 1, __ATOMIC_RELAXED);
    bool ready = !infoStatus && padTouchValidFirmware(info);
    OSSharedPtr<IORegistryEntry> chosen(IORegistryEntry::fromPath("/chosen", gIODTPlane), OSNoRetain);
    const bool hasProbe = chosen && chosen->getProperty("opd2404-nt36532-probe-fw");
    const bool hasMain = chosen && chosen->getProperty("opd2404-nt36532-fw");
    if (!ready) {
        bool initialized = !hasProbe || padTouchLoadFirmware(chip, info, true);
        if (initialized && hasProbe) __atomic_store_n(&padTouchProbeFw, uint32_t(info[0]), __ATOMIC_RELAXED);
        ready = initialized && padTouchLoadFirmware(chip, info, false);
    } else if (hasProbe && hasMain) {
        // 当存在双阶段不同固件时，避免前级引导遗留的探测态固件因满足协议与 PID 而跳过正式 ODM 固件加载。
        ready = padTouchLoadFirmware(chip, info, false);
    }
    __atomic_store_n(&padTouchFw, info[0], __ATOMIC_RELAXED);
    __atomic_store_n(&padTouchFwInverse, info[1], __ATOMIC_RELAXED);
    __atomic_store_n(&padTouchPid, (uint32_t(info[35]) << 8) | info[34], __ATOMIC_RELAXED);
    __atomic_store_n(&padTouchProtocol, info[12], __ATOMIC_RELAXED);
    if (!ready) {
        __atomic_store_n(&padTouchBusState, 2u, __ATOMIC_RELEASE);
        padTouchReleasePins(wire);
        return;
    }
    wire.fastEvents = true;
    int appliedPower = -1;
    uint32_t pendingModes = 0;
    padTouchNormalModes(chip, appliedPower, pendingModes);
    __atomic_store_n(&padTouchBusState, 3u, __ATOMIC_RELEASE);
    opd2404_hid_start(false);
    if (nvt_set_page(&chip, 0x125800)) { padTouchReleasePins(wire); return; }
    memset(scratch, 0, sizeof(scratch));
    // The stock interrupt is falling-edge, with an active low level. Latch
    // short pulses in the pin's own RAW_STATUS bit before enabling forwarding.
    wire.irqSense = readRegister(wire.panel, 4096 + 8);
    if (!(wire.irqSense & 0x11u) && !(readRegister(wire.panel, 4096 + 12) & 1u)) {
        const uint32_t falling = (wire.irqSense & ~0x0eu) | 0x1au;
        writeRegister(wire.panel, 4096 + 8, falling);
        wire.edgeCapture = (readRegister(wire.panel, 4096 + 8) & 0x1fu) == 0x1au;
        if (wire.edgeCapture) writeRegister(wire.panel, 4096 + 12, 0);
        else writeRegister(wire.panel, 4096 + 8, wire.irqSense);
    }
    const bool routed = padTouchArmInterrupt(wire);
    __atomic_store_n(&padTouchSense, routed ? 3u : wire.edgeCapture ? 2u : 1u, __ATOMIC_RELAXED);
    unsigned consecutiveWdt = 0, serviced = 0;
    unsigned failedReloads = 0;
    uint64_t nextReload = 0;
    uint64_t nextPowerAttempt = 0;
    bool forwarding = routed, gestureMode = false, resumePending = false;
    unsigned resumeRound = 0;
    uint64_t nextResume = 0;
    bool eventPage = true;
    bool displayAsleep = false;
    uint32_t lastResetGen = &opd2404_panel_reset_gen
        ? __atomic_load_n(&opd2404_panel_reset_gen, __ATOMIC_ACQUIRE) : 0u;
    bool forceFullReload = false;
    bool wasHigh = (readRegister(wire.panel, 4096 + 4) & 1) != 0;
    for (;;) {
        const bool asleep = padDisplayAsleep();
        if (displayAsleep != asleep) {
            displayAsleep = asleep;
            failedReloads = 0;
            consecutiveWdt = 0;
            opd2404_digitizer_reset();
            resumePending = !asleep;
            ready = false;
            pendingModes = 0;
            resumeRound = 0;
            nextResume = nextReload = 0;
            if (!asleep) {
                const uint32_t curResetGen = &opd2404_panel_reset_gen
                    ? __atomic_load_n(&opd2404_panel_reset_gen, __ATOMIC_ACQUIRE) : 0u;
                // 若熄屏期间发生过面板共享复位/深睡，或未成功进入手势待机，强制走完整固件重载
                if (curResetGen != lastResetGen || !gestureMode) {
                    forceFullReload = true;
                }
            }
            if (routed && !forwarding) { padTouchForward(wire, true); forwarding = true; }
            if (asleep) {
                // Keep the physical wake gesture available during display sleep.
                // The stock black-gesture path disconnects the pen, then sends 0x13.
                const uint8_t penOff[] = {0x7f, 0x11}, gesture = 0x13;
                const bool penAcknowledged = padTouchCommand(chip, penOff, sizeof(penOff));
                gestureMode = padTouchCommand(chip, &gesture, 1);
                if (penAcknowledged && gestureMode)
                    __atomic_add_fetch(&padTouchSuspendAcks, 1u, __ATOMIC_RELAXED);
                IOSleep(50);
                eventPage = nvt_set_page(&chip, 0x125800) == 0;
                memset(scratch, 0, sizeof(scratch));
            }
        }
        // 亮屏期间若 DPU ESD 等路径触发了面板共享复位，立即主动重载触控固件。
        if (!asleep && !resumePending && ready) {
            const uint32_t curResetGen = &opd2404_panel_reset_gen
                ? __atomic_load_n(&opd2404_panel_reset_gen, __ATOMIC_ACQUIRE) : 0u;
            if (curResetGen != lastResetGen) {
                ready = false;
                resumePending = true;
                forceFullReload = true;
                nextResume = 0;
            }
        }
        if ((resumePending || pendingModes || !eventPage) && !asleep && mach_absolute_time() >= nextResume) {
            padTouchResumeLoading = true;
            const uint32_t curResetGen = &opd2404_panel_reset_gen
                ? __atomic_load_n(&opd2404_panel_reset_gen, __ATOMIC_ACQUIRE) : 0u;
            const bool init = !ready;
            bool light = false;
            if (init) {
                uint8_t wstate = 0;
                const bool running = !nvt_read(&chip, 0x125860, &wstate, 1) && wstate >= 0xa3 && wstate <= 0xaf;
                __atomic_store_n(&padTouchWakeStatus, wstate, __ATOMIC_RELAXED);
                // 发生过共享复位/深睡、处于手势模式或此前轻量恢复失败时，禁止跳过固件下载
                light = running && !gestureMode && !forceFullReload;
                ready = light;
                if (!light && !padDisplayAsleep()) {
                    if (forwarding) { padTouchForward(wire, false); forwarding = false; }
                    wire.fastEvents = false;
                    ready = padTouchLoadFirmware(chip, info);
                    wire.fastEvents = true;
                }
                if (ready) { gestureMode = false; pendingModes = 0; }
            }
            if (ready && (init || pendingModes) && !padTouchNormalModes(chip, appliedPower, pendingModes))
                ready = false;
            if (ready && light && pendingModes != 0u) {
                // 芯片上报就绪态却拒答模式命令属于假就绪，立即升级为完整固件重载
                ready = false;
                forceFullReload = true;
            }
            eventPage = !padDisplayAsleep() && !nvt_set_page(&chip, 0x125800);
            memset(scratch, 0, sizeof(scratch));
            padTouchResumeLoading = false;
            if (routed && !forwarding) { padTouchForward(wire, true); forwarding = true; }
            if (padDisplayAsleep()) continue;
            if (resumePending && ready && eventPage && pendingModes == 0u) {
                if (light) __atomic_add_fetch(&padTouchLightResumes, 1u, __ATOMIC_RELAXED);
                __atomic_add_fetch(&padTouchResumes, 1u, __ATOMIC_RELAXED);
                __atomic_store_n(&padTouchBusState, 3u, __ATOMIC_RELEASE);
                __atomic_store_n(&padTouchRecoveryDeferred, 0u, __ATOMIC_RELAXED);
                resumePending = gestureMode = forceFullReload = false;
                resumeRound = 0;
                lastResetGen = curResetGen;
                consecutiveWdt = 0;
            }
            if (!ready || !eventPage || pendingModes) {
                // 只设置一次期限，退避期间继续按中断读包，独立于看门狗计数。
                if (resumeRound < 4) ++resumeRound;
                __atomic_add_fetch(&padTouchResumeErrors, 1u, __ATOMIC_RELAXED);
                clock_interval_to_deadline(padTouchResumeBackoffMs(resumeRound), kMillisecondScale, &nextResume);
            }
        }
        if (!eventPage) {
            IOSleep(20);
            continue;
        }
        const int online = __atomic_load_n(&padTouchCharger, __ATOMIC_ACQUIRE);
        if (!asleep && !resumePending && !consecutiveWdt && !(pendingModes & 2u) &&
            online >= 0 && online != appliedPower && mach_absolute_time() >= nextPowerAttempt) {
            const uint8_t cmd = online ? 0x53 : 0x51;
            if (padTouchCommand(chip, &cmd, 1)) appliedPower = online;
            clock_interval_to_deadline(1, kSecondScale, &nextPowerAttempt);
            eventPage = !nvt_set_page(&chip, 0x125800);
            memset(scratch, 0, sizeof(scratch));
            if (!eventPage) continue;
        }
        // GPIO162 is the stock active-low touch interrupt; read only real reports.
        const bool high = (readRegister(wire.panel, 4096 + 4) & 1) != 0;
        // Service the same latch under the IRQ lock on the watchdog path. An
        // edge arriving during SPI transfer remains pending for the next read.
        const auto lockState = routed ? IOSimpleLockLockDisableInterrupt(padTouchIrqLock) : false;
        const unsigned generation = __atomic_load_n(&padTouchIrqs, __ATOMIC_ACQUIRE);
        const bool raw = wire.edgeCapture && (readRegister(wire.panel, 4096 + 12) & 1);
        if (raw) writeRegister(wire.panel, 4096 + 12, 0);
        if (routed) IOSimpleLockUnlockEnableInterrupt(padTouchIrqLock, lockState);
        const bool latched = raw || generation != serviced || (!wire.edgeCapture && wasHigh && !high);
        wasHigh = high;
        serviced = generation;
        if (high) __atomic_fetch_add(&padTouchIrqHigh, 1u, __ATOMIC_RELAXED);
        if (latched) {
            __atomic_fetch_add(&padTouchEdges, 1u, __ATOMIC_RELAXED);
            // The stock IRQ handler reads offset zero without sending another
            // page-select transaction. Skip the address phase and its dummy byte.
            if (bus.xfer(bus.ctx, scratch, rx, sizeof(packet) + 2)) break;
            memcpy(packet, rx + 2, sizeof(packet));
            bool heartbeat = true, wdt = true;
            for (unsigned i = 0; i < 6; ++i) {
                heartbeat &= packet[i] == 0x77;
                wdt &= packet[i] == 0xfd || packet[i] == 0xfe;
            }
            bool idle = true;
            for (unsigned i = 0; i < 65 && idle; ++i) idle = packet[i] == 0xff;
            // The 14-byte pen subreport has its own checksum. Finger data may
            // be idle or corrupt while the pen is in range.
            if (!asleep && !heartbeat && !wdt) opd2404_pen_frame(packet + 65);
            consecutiveWdt = wdt ? consecutiveWdt + (consecutiveWdt < 4) : 0;
            // 熄屏时触控芯片先于显示睡眠标志约 180 ms 停机，先短时等待确认避免冗余重载。
            if (consecutiveWdt == 4 && !asleep && !resumePending) {
                for (unsigned i = 0; i < 15 && !padDisplayAsleep(); ++i) IOSleep(20);
                if (padDisplayAsleep()) { __atomic_add_fetch(&padTouchReloadsSpared, 1u, __ATOMIC_RELAXED); continue; }
            }
            // A stuck device must not keep downloading firmware to SRAM for
            // the life of a boot. Still accept valid packets (including wake).
            const bool defer = consecutiveWdt && (asleep || resumePending || failedReloads >= 3);
            __atomic_store_n(&padTouchRecoveryDeferred, unsigned(defer), __ATOMIC_RELAXED);
            if (consecutiveWdt == 4 && !defer && mach_absolute_time() >= nextReload) {
                __atomic_add_fetch(&padTouchRecovery, 1u, __ATOMIC_RELAXED);
                __atomic_store_n(&padTouchFaultCode, uint32_t(packet[0]), __ATOMIC_RELAXED);
                opd2404_digitizer_reset();
                if (packet[0] == 0xfe && chip.swrst_sif) {
                    nvt_write_byte(&chip, chip.swrst_sif, 0xaa);
                    IOSleep(15);
                }
                uint8_t status = 0;
                if (!nvt_read(&chip, 0x125860, &status, 1))
                    __atomic_store_n(&padTouchFaultState, uint32_t(status), __ATOMIC_RELAXED);
                if (chip.map) {
                    uint8_t history[4]{};
                    // MMAP_HISTORY_EVENT0 from the stock per-topology map.
                    if (!nvt_read(&chip, chip.cascade ? 0x121afc : 0x122930, history, sizeof(history)))
                        __atomic_store_n(&padTouchHistory, OSReadBigInt32(history, 0), __ATOMIC_RELAXED);
                }
                wire.fastEvents = false;
                if (forwarding) { padTouchForward(wire, false); forwarding = false; }
                if (failedReloads == 1) padTouchResetController(wire);
                ++failedReloads;
                clock_interval_to_deadline(500u << failedReloads, kMillisecondScale, &nextReload);
                if (!padTouchLoadFirmware(chip, info)) {
                    // Diagnostics in the downloader change the selected page.
                    nvt_set_page(&chip, 0x125800);
                    memset(scratch, 0, sizeof(scratch));
                    consecutiveWdt = 0;
                    IOSleep(250);
                    continue;
                }
                wire.fastEvents = true;
                pendingModes = 0;
                ready = padTouchNormalModes(chip, appliedPower, pendingModes);
                eventPage = !nvt_set_page(&chip, 0x125800);
                if (!eventPage) {
                    consecutiveWdt = 0;
                    IOSleep(250);
                    continue;
                }
                memset(scratch, 0, sizeof(scratch));
                if (routed) { padTouchForward(wire, true); forwarding = true; }
                consecutiveWdt = 0;
                __atomic_store_n(&padTouchBusState, 3u, __ATOMIC_RELEASE);
                continue;
            }
            if (heartbeat || wdt || idle) {
                __atomic_fetch_add(heartbeat ? &padTouchHeartbeat : wdt ? &padTouchWdt : &padTouchEmptyBus,
                    1u, __ATOMIC_RELAXED);
                if (wdt) {
                    if (forwarding) { padTouchForward(wire, false); forwarding = false; }
                    IOSleep(defer ? 100 : 50);
                } else padTouchWait(routed, serviced);
                continue;
            }
            uint8_t sum = 0;
            for (unsigned i = 0; i < 65; ++i) sum += packet[i];
            if (sum) {
                __atomic_store_n(&padTouchBadHeader, OSReadBigInt32(packet, 0), __ATOMIC_RELAXED);
                __atomic_store_n(&padTouchChecksum, uint32_t(sum), __ATOMIC_RELAXED);
                __atomic_fetch_add(&padTouchBadPackets, 1u, __ATOMIC_RELAXED);
            }
            else {
                failedReloads = 0;
                nextReload = 0;
                if (routed && !forwarding) { padTouchForward(wire, true); forwarding = true; }
                if (asleep) {
                    unsigned id = packet[0] >> 3;
                    if (id == 30 && packet[1] == 1) id = packet[2];
                    if (gestureMode && id == 15 && opd2404_digitizer_wake_gesture())
                        __atomic_add_fetch(&padTouchGestureWakes, 1u, __ATOMIC_RELAXED);
                    continue;
                }
                opd2404_digitizer_frame(packet);
                __atomic_fetch_add(&padTouchPackets, 1u, __ATOMIC_RELAXED);
                for (unsigned i = 0; i < 10; ++i) {
                    const unsigned tag = packet[6 * i], id = tag >> 3, state = tag & 7;
                    if (id && id <= 10 && (state == 1 || state == 2))
                        __atomic_fetch_add(&padTouchContacts, 1u, __ATOMIC_RELAXED);
                }
            }
        }
        if (routed && !forwarding) { padTouchForward(wire, true); forwarding = true; }
        padTouchWait(routed, serviced);
    }
    opd2404_digitizer_reset();
    __atomic_store_n(&padTouchBusState, 5u, __ATOMIC_RELEASE);
    if (routed) {
        auto state = IOSimpleLockLockDisableInterrupt(padTouchIrqLock);
        writeRegister(wire.panel, 4096 + 8, wire.irqSense);
        padTouchIrqPanel = nullptr;
        IOSimpleLockUnlockEnableInterrupt(padTouchIrqLock, state);
    }
    padTouchReleasePins(wire);
}
