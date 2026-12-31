// SPDX-License-Identifier: BSD-2-Clause-Patent
// The integrated NT36532 digitizer has its own pen transducer beside the fingers.
#include "PadTouchRotation.h"
extern "C" int opd2404_touch_get_rotation(void) __attribute__((weak_import));
extern "C" void opd2404_panel_pen_activity(bool inRange) __attribute__((weak_import));
extern "C" bool opd2404_dp_is_ready(void) __attribute__((weak_import));
extern "C" int opd2404_pen_120hz __attribute__((weak_import));
extern "C" int opd2404_sensors_hall_closed(void) __attribute__((weak_import));
extern "C" bool opd2404_pencil_dock_state(bool *attachedOut, int *socOut) __attribute__((weak_import));

class PadPanelPen : public PadTouchPointer {
    OSDeclareDefaultStructors(PadPanelPen)
    uint8_t last[10] = {1};
public:
    OSString *newProductString() const override { return OSString::withCString("OPD2404 NT36532 pen"); }
    bool start(IOService *provider) override {
        char uuid[37]{};
        if (opd2404_builtin_display_uuid(uuid))
            setProperty("displayUUID", uuid);
        setProperty("Built-In", true);
        setProperty("HIDDefaultBehavior", true);
        return setProperty("DisplayIntegrated", true) && PadTouchPointer::start(provider);
    }
    IOReturn newReportDescriptor(IOMemoryDescriptor **out) const override {
        if (!out) return kIOReturnBadArgument;
        static const uint8_t bytes[] = {
            0x05,0x0d, 0x09,0x02, 0xa1,0x01, 0x85,0x01, // Digitizers/Pen, report 1
            0x09,0x20, 0xa1,0x00,                       // Stylus physical collection
            0x09,0x42, 0x09,0x32, 0x09,0x44, 0x09,0x5a, // tip, in range, two barrel switches
            0x15,0x00, 0x25,0x01, 0x75,0x01, 0x95,0x04, 0x81,0x02,
            0x81,0x03,                                   // four padding bits
            0x05,0x01, 0x55,0x0e, 0x65,0x11,             // GenericDesktop, Exp -2 (0.1mm), cm
            0x09,0x30, 0x15,0x00, 0x26,0x2f,0x75,        // X logical 0..29999
            0x35,0x00, 0x46,0xc4,0x09,                   // X physical 0..2500 (250.0mm)
            0x75,0x10, 0x95,0x01, 0x81,0x02,
            0x09,0x31, 0x26,0xcf,0x52,                   // Y logical 0..21199
            0x46,0xea,0x06, 0x81,0x02,                   // Y physical 0..1770 (177.0mm)
            0x55,0x00, 0x65,0x00, 0x35,0x00, 0x45,0x00,  // reset unit & physical globals
            0x05,0x0d, 0x09,0x30, 0x26,0xff,0x3f, 0x81,0x02, // tip pressure 0..16383
            0x09,0x3d, 0x09,0x3e, 0x15,0xc4, 0x25,0x3c, // X/Y tilt -60..60 degrees
            0x35,0xc4, 0x45,0x3c, 0x65,0x14, 0x75,0x08, 0x95,0x02, 0x81,0x02,
            0xc0,0xc0
        };
        *out = IOBufferMemoryDescriptor::withBytes(bytes, sizeof(bytes), kIODirectionNone);
        return *out ? kIOReturnSuccess : kIOReturnNoMemory;
    }
    void publish(const uint8_t (&report)[10]) {
        if (!memcmp(report, last, sizeof(last))) return;
        if (send(report, sizeof(last)) == kIOReturnSuccess) {
            memcpy(last, report, sizeof(last));
            __atomic_add_fetch(&reports, 1u, __ATOMIC_RELAXED);
        } else __atomic_add_fetch(&errors, 1u, __ATOMIC_RELAXED);
    }
    bool hasActiveReport() const { return last[1] != 0; }
    void leaveRange() {
        if (!last[1]) return;
        const uint8_t lift[] = {1, 0, last[2], last[3], last[4], last[5], 0, 0, 0, 0};
        publish(lift);
    }
    unsigned reports = 0, errors = 0;
};
OSDefineMetaClassAndStructors(PadPanelPen, PadTouchPointer)

static PadPanelPen *panelPen;
static PadTouchRotationState panelPenRot = {0u, 0u, 0u};
static bool panelPenTipDown = false;
static int panelPenKernelRotateMask = -1;
static volatile uint32_t gPenInRange = 0u;
static volatile uint64_t gPenLastContactAbs = 0ULL;
static volatile uint32_t gPenBoundInternalOnly = 1u;
static volatile uint32_t gPenDualScreenClamps = 0u;

// PadPanelPen 已发布 Built-In + DisplayIntegrated + 内屏 displayUUID，macOS 27 SkyLight
// 原生旋转触控笔坐标；支持 opd2404-kernel-touch-rotate=1（全角度）或指定角度（如 180）精准兜底。
static uint32_t padPanelPenKernelRotateMask(void)
{
    int cached = __atomic_load_n(&panelPenKernelRotateMask, __ATOMIC_ACQUIRE);
    if (cached < 0) {
        unsigned flag = 0;
        const uint32_t mask = PE_parse_boot_argn(OPD2404_KERNEL_TOUCH_ROTATE_ARG, &flag, sizeof(flag))
            ? opd2404_touch_rot_parse_kernel_flag(flag)
            : 0u;
        cached = static_cast<int>(mask);
        __atomic_store_n(&panelPenKernelRotateMask, cached, __ATOMIC_RELEASE);
    }
    return static_cast<uint32_t>(cached);
}

extern "C" void opd2404_pen_start(IOService *provider)
{
    auto *pen = new PadPanelPen;
    if (!pen) return;
    const bool attached = pen->init() && pen->attach(provider);
    if (attached && pen->start(provider)) {
        __atomic_store_n(&panelPen, pen, __ATOMIC_RELEASE);
    } else {
        if (attached) pen->detach(provider);
        pen->release();
    }
}

static void padPanelPenSetRange(uint32_t next)
{
    if (__atomic_exchange_n(&gPenInRange, next, __ATOMIC_ACQ_REL) != next &&
        &opd2404_panel_pen_activity)
        opd2404_panel_pen_activity(next != 0u);
}

template <typename PenT>
static auto padPanelPenHasActiveReport(const PenT *pen, int) -> decltype(pen->hasActiveReport())
{
    return pen && pen->hasActiveReport();
}

template <typename PenT>
static bool padPanelPenHasActiveReport(const PenT *, long)
{
    return false;
}

extern "C" void opd2404_pen_reset()
{
    panelPenTipDown = false;
    padPanelPenSetRange(0u);
    if (panelPen) panelPen->leaveRange();
}

extern "C" void opd2404_pen_frame(const uint8_t *p)
{
    if (!panelPen || (p[0] != 1 && p[0] != 0xff)) return;
    if (&opd2404_sensors_hall_closed && opd2404_sensors_hall_closed() != 0) {
        if (panelPenTipDown || __atomic_load_n(&gPenInRange, __ATOMIC_ACQUIRE) != 0u ||
            padPanelPenHasActiveReport(panelPen, 0)) {
            opd2404_pen_reset();
        }
        return;
    }
    uint8_t sum = 0;
    for (unsigned i = 0; i < 14; ++i) sum += p[i];
    if (sum) return;
    const unsigned pressure = (unsigned(p[5]) << 8) | p[6];
    if (p[0] == 0xff || (!pressure && !p[9] && !p[10])) {
        opd2404_pen_reset();
        return;
    }
    const unsigned x = (unsigned(p[1]) << 8) | p[2], y = (unsigned(p[3]) << 8) | p[4];
    const int tiltX = int8_t(p[7]), tiltY = int8_t(p[8]);
    if (x >= 21200 || y >= 30000 || pressure >= 16384 ||
        tiltX < -60 || tiltX > 60 || tiltY < -60 || tiltY > 60) return;
    __atomic_store_n(&gPenLastContactAbs, mach_absolute_time(), __ATOMIC_RELEASE);
    padPanelPenSetRange(1u);
    if (&opd2404_touch_get_rotation) {
        const int reqDeg = opd2404_touch_get_rotation();
        if (reqDeg >= 0) (void)opd2404_touch_rot_request(&panelPenRot, static_cast<uint32_t>(reqDeg));
    }
    const uint32_t shown = opd2404_touch_rot_latch(&panelPenRot, !panelPenTipDown);
    panelPenTipDown = (pressure != 0);
    uint32_t outX = y;
    uint32_t outY = 21199u - x;
    int outTiltX = tiltY;
    int outTiltY = -tiltX;
    if (shown != 0u && opd2404_touch_rot_mask_matches(padPanelPenKernelRotateMask(), shown)) {
        // 仅在显式开启 opd2404-kernel-touch-rotate=1 兜底开关时执行内核侧坐标与倾角旋转。
        const uint32_t inverse = (360u - shown) % 360u;
        opd2404_touch_map_scaled(inverse, outX, outY, OPD2404_PANEL_LOGICAL_W, OPD2404_PANEL_LOGICAL_H,
                                 29999u, 21199u, &outX, &outY);
        opd2404_pen_rotate_tilt(inverse, outTiltX, outTiltY, &outTiltX, &outTiltY);
    }
    /* 外接 DP 显示器激活时强制将手写笔坐标钳制并绑定在内屏逻辑坐标域内防跨屏漂移 */
    const bool extDp = (&opd2404_dp_is_ready != nullptr) && opd2404_dp_is_ready();
    __atomic_store_n(&gPenBoundInternalOnly, 1u, __ATOMIC_RELEASE);
    if (outX > 29999u) { outX = 29999u; if (extDp) __atomic_fetch_add(&gPenDualScreenClamps, 1u, __ATOMIC_RELAXED); }
    if (outY > 21199u) { outY = 21199u; if (extDp) __atomic_fetch_add(&gPenDualScreenClamps, 1u, __ATOMIC_RELAXED); }
    const uint8_t flags = uint8_t(2 | (pressure != 0) | ((p[11] & 3) << 2));
    const uint8_t report[] = {1, flags, uint8_t(outX), uint8_t(outX >> 8),
        uint8_t(outY), uint8_t(outY >> 8), p[6], p[5], uint8_t(outTiltX), uint8_t(outTiltY)};
    panelPen->publish(report);
}

extern "C" void opd2404_pen_stats(unsigned *reports, unsigned *errors)
{
    auto *pen = __atomic_load_n(&panelPen, __ATOMIC_ACQUIRE);
    *reports = pen ? __atomic_load_n(&pen->reports, __ATOMIC_RELAXED) : 0;
    *errors = pen ? __atomic_load_n(&pen->errors, __ATOMIC_RELAXED) : 0;
}

extern "C" unsigned opd2404_pen_status_report(char *out, size_t room)
{
    if (!out || !room) return 0;
    bool attached = false;
    int soc = -1;
    if (&opd2404_pencil_dock_state) {
        (void)opd2404_pencil_dock_state(&attached, &soc);
    }
    const uint64_t lastAbs = __atomic_load_n(&gPenLastContactAbs, __ATOMIC_ACQUIRE);
    uint64_t lastMs = 0ULL;
    if (lastAbs) {
        uint64_t ns = 0ULL;
        absolutetime_to_nanoseconds(lastAbs, &ns);
        lastMs = ns / 1000000ULL;
    }
    unsigned reports = 0u, errors = 0u;
    opd2404_pen_stats(&reports, &errors);
    const int pen120 = (&opd2404_pen_120hz != nullptr)
        ? __atomic_load_n(&opd2404_pen_120hz, __ATOMIC_ACQUIRE) : 1;
    const bool extDp = (&opd2404_dp_is_ready != nullptr) && opd2404_dp_is_ready();
    const int n = snprintf(out, room,
        "pen: attached=%u soc=%d in_range=%u last_contact_ms=%llu pen_120hz=%d "
        "ext_dp=%u bound_internal=%u clamps=%u reports=%u errors=%u\n",
        attached ? 1u : 0u, soc,
        __atomic_load_n(&gPenInRange, __ATOMIC_ACQUIRE),
        static_cast<unsigned long long>(lastMs),
        pen120, extDp ? 1u : 0u,
        __atomic_load_n(&gPenBoundInternalOnly, __ATOMIC_ACQUIRE),
        __atomic_load_n(&gPenDualScreenClamps, __ATOMIC_RELAXED),
        reports, errors);
    return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
}
