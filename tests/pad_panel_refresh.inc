// SPDX-License-Identifier: BSD-2-Clause-Patent
// Exercise actual board pen-refresh helpers from package/PadDpuPanel.inc on a mock panel.
#include <cassert>
#include <cstdint>
#include <utility>
#ifdef _MSC_VER
#define __atomic_exchange_n(p,x,o) std::exchange(*p,x)
#define __atomic_store_n(p,x,o) (*(p)=(x))
#define __atomic_load_n(p,o) (*(p))
#define __atomic_fetch_add(p,x,o) (*(p)+=(x))
#endif

using IOReturn = int;
enum { kIOReturnSuccess, kIOReturnBusy, kIOReturnNotReady, kIOReturnBadArgument, kIOReturnIOError };
int opd2404_panel_auto_hz = 0, opd2404_pen_120hz = 1, opd2404_idle_30hz = 1, opd2404_panel_auto_min_hz = 30;
struct { bool penInRange; } padVblank{};
uint64_t gNowNs = 10000000000ULL;
uint64_t mach_absolute_time() { return gNowNs; }
void absolutetime_to_nanoseconds(uint64_t t, uint64_t *v) { *v = t; }
bool gBusLive = true, gDsiLive = true;
bool opd2404_dpu_dsi_live_fast() { return gDsiLive; }

struct MockPanelDisplay {
    unsigned padActivePanelHz = 144;
    bool padPending = false, padBlanked = false, padDcsAsleep = false, padDeepAsleep = false;
    IOReturn nextSwitchRc = kIOReturnSuccess;
    unsigned switchCalls = 0, lastTargetHz = 0;

    bool padDisplayBusLive() const { return gBusLive; }
    IOReturn padSwitchPanelHzAsync(unsigned hz, unsigned) {
        ++switchCalls;
        lastTargetHz = hz;
        if (nextSwitchRc == kIOReturnSuccess) padActivePanelHz = hz;
        return nextSwitchRc;
    }

@PEN_PANEL@
};

int main() {
    MockPanelDisplay d{};

    // 1. 固定 144 Hz 下落笔应切至 120 Hz 并记录原始 144 Hz
    padVblank.penInRange = true;
    d.padObservePenActivity();
    assert(d.padActivePanelHz == 120u && d.padPenSavedHz == 144u && !d.padPenCapPending);

    // 2. 抬笔时若 DPU 遇忙，保留 padPenSavedHz 供后续空闲/唤醒恢复
    padVblank.penInRange = false;
    d.nextSwitchRc = kIOReturnBusy;
    d.padObservePenActivity();
    assert(d.padActivePanelHz == 120u && d.padPenSavedHz == 144u);

    // 3. 抬笔 1.5s 缓冲窗内，自适应模式上限应钳制在 120 Hz；超过 1.5s 后恢复 144 Hz
    assert(d.padResolvePenCapHz(144u, gNowNs + 500000000ULL) == 120u);
    assert(d.padResolvePenCapHz(144u, gNowNs + 1600000000ULL) == 144u);

    // 4. 写回/休眠结束后通过 padResumePenRefresh 立即恢复原 144 Hz
    d.nextSwitchRc = kIOReturnSuccess;
    d.padResumePenRefresh();
    assert(d.padActivePanelHz == 144u && d.padPenSavedHz == 0u);

    // 5. 瞬态总线错误应有界重试（不立即丢失 padPenSavedHz），达到上限后安全清空
    d.padActivePanelHz = 60u;
    padVblank.penInRange = true;
    d.padObservePenActivity();
    assert(d.padActivePanelHz == 120u && d.padPenSavedHz == 60u);
    padVblank.penInRange = false;
    d.nextSwitchRc = kIOReturnNotReady;
    for (unsigned i = 1; i < 5u; ++i) {
        d.padObservePenActivity();
        assert(d.padPenSavedHz == 60u && d.padPenRestoreRetries == i);
    }
    d.padObservePenActivity();
    assert(d.padPenSavedHz == 0u && d.padPenRestoreRetries == 0u);

    // 6. 休眠状态下 padResumePenRefresh 不触发任何切换
    d.padActivePanelHz = 144u;
    d.nextSwitchRc = kIOReturnSuccess;
    padVblank.penInRange = true;
    d.padObservePenActivity();
    padVblank.penInRange = false;
    d.padBlanked = true;
    const unsigned before = d.switchCalls;
    d.padResumePenRefresh();
    assert(d.switchCalls == before && d.padPenSavedHz == 144u);
    d.padBlanked = false;
    d.padResumePenRefresh();
    assert(d.padActivePanelHz == 144u && d.padPenSavedHz == 0u);
    return 0;
}
