// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 / SM8650，PMK8550 SDAM2 单次启动请求和 Direct-UFS 启动记录。
#include <IOKit/IOLib.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <libkern/c++/OSSharedPtr.h>
#include <pexpert/pexpert.h>
#include <sys/errno.h>
#include <sys/proc.h>
#include <sys/sysctl.h>
#include <sys/systm.h>
#include "../boot/stage0/handoff.h"
#include "../boot/guard/boot_guard.h"

extern "C" int opd2404_nvram_guard_io(int, unsigned, uint8_t[64]) __attribute__((weak_import));
extern "C" { uint32_t opd2404_boot_confirmed; }

namespace {
constexpr unsigned kSdamPpid = 0x071;
constexpr unsigned kRequest = 0x50;
constexpr const char *targets[] = {"none", "android", "macos", nullptr, "menu", "fastboot"};
uint8_t sdamBusy, guardBusy;

OSSharedPtr<IOMemoryMap> mapRegion(uint64_t address, size_t size, bool writable = false)
{
    OSSharedPtr<IOMemoryDescriptor> desc(IOMemoryDescriptor::withPhysicalAddress(
        address, size, writable ? kIODirectionInOut : kIODirectionIn), OSNoRetain);
    return OSSharedPtr<IOMemoryMap>(desc ? desc->map(kIOMapInhibitCache |
        (writable ? 0 : kIOMapReadOnly)) : nullptr, OSNoRetain);
}

using Registers = volatile uint32_t *;

Registers regs(const OSSharedPtr<IOMemoryMap> &map)
{
    return reinterpret_cast<Registers>(map->getVirtualAddress());
}

int sdamApid()
{
    auto core = mapRegion(0x0c400000, 0x3000);
    auto config = mapRegion(0x0c42d000, 0x1000);
    if (!core || !config || (regs(core)[0] >> 28) != 7) return -1;
    const unsigned count = regs(core)[1] & 0x7ff;
    if (count > 1024) return -1;
    for (unsigned i = 0; i < count; ++i) {
        const unsigned entry = regs(core)[0x2000 / 4 + i];
        if (((entry >> 8) & 0xfff) == kSdamPpid && (regs(config)[i] & 7) == 0)
            return static_cast<int>(i);
    }
    return -1;
}

int command(Registers channel, bool read, unsigned offset, unsigned bytes)
{
    stage0_mb();
    channel[0] = (read ? 1u << 27 : 0u) | (offset << 4) | (bytes - 1);
    stage0_mb();
    for (unsigned i = 0; i < 1000; ++i) {
        const unsigned status = channel[0x08 / 4];
        if (status & 1) return (status & 0x0e) ? EIO : 0;
        IODelay(1);
    }
    return EIO;
}

int sdamRequest(bool write, unsigned &target)
{
    const int apid = sdamApid();
    if (apid < 0) return ENODEV;
    auto observer = mapRegion(0x0c440000, (apid + 1) * 0x20, true);
    if (!observer) return EIO;
    Registers obs = regs(observer) + apid * (0x20 / 4);
    if (command(obs, true, 0x44, 1) || (obs[0x18 / 4] & 0xff) != 0x04) return EIO;
    uint8_t expected[2] = {};
    if (write) {
        if (target) stage0_pair_encode(static_cast<uint8_t>(target), expected);
        auto writer = mapRegion(0x0c500000 + apid * 0x1000, 0x1000, true);
        if (!writer) return EIO;
        Registers ch = regs(writer);
        ch[0x10 / 4] = expected[0] | (unsigned(expected[1]) << 8);
        if (command(ch, false, kRequest, 2)) return EIO;
    }
    if (command(obs, true, kRequest, 2)) return EIO;
    const uint32_t pair = obs[0x18 / 4];
    const uint8_t actual[] = {uint8_t(pair), uint8_t(pair >> 8)};
    if (write && memcmp(actual, expected, 2)) return EIO;
    if (!stage0_sdam_decode_request(actual, &target) || !targets[target]) target = STAGE0_ID_NONE;
    return 0;
}

int input(struct sysctl_req *req, char *text, size_t capacity)
{
    if (proc_suser(current_proc()) != 0) return EPERM;
    const size_t size = req->newlen;
    if (!size || size >= capacity) return EINVAL;
    int error = SYSCTL_IN(req, text, size);
    if (error) return error;
    text[size] = 0;
    return strlen(text) < size - 1 ? EINVAL : 0;
}

int guardRead(void *ctx, unsigned slot, uint8_t *record)
{
    int error = opd2404_nvram_guard_io(0, slot, record);
    if (error) *static_cast<int *>(ctx) = error;
    return error;
}

int guardWrite(void *ctx, unsigned slot, const uint8_t *record)
{
    int &error = *static_cast<int *>(ctx);
    if (error) return error;
    uint8_t data[BOOT_GUARD_RECORD_BYTES];
    memcpy(data, record, sizeof(data));
    error = opd2404_nvram_guard_io(1, slot, data);
    if (!error) {
        error = guardRead(ctx, slot, data);
        if (!error && memcmp(data, record, sizeof(data)) != 0) error = EIO;
    }
    return error;
}
} // namespace

static int pad_boot_next SYSCTL_HANDLER_ARGS
{
    unsigned target = STAGE0_ID_NONE;
    if (req->newptr) {
        char name[16];
        int error = input(req, name, sizeof(name));
        if (error) return error;
        for (; target <= STAGE0_ID_FASTBOOT; ++target)
            if (targets[target] && !strcmp(name, targets[target])) break;
        if (target > STAGE0_ID_FASTBOOT) return EINVAL;
    }
    if (__atomic_test_and_set(&sdamBusy, __ATOMIC_ACQUIRE)) return EBUSY;
    int error = sdamRequest(req->newptr != 0, target);
    __atomic_clear(&sdamBusy, __ATOMIC_RELEASE);
    if (error || req->newptr) return error;
    return SYSCTL_OUT(req, targets[target], strlen(targets[target]) + 1);
}

// The installer starts with a valid empty record at sequence 1. Cache the
// firmware handoff before the boot-success daemon can clear its counters.
// Reading the sysctl never confers eligibility on a later boot.
static int firstDarwin = -1; // guarded by guardBusy
static void rememberHandoff(const boot_guard_state &state, int error)
{
    if (firstDarwin < 0 && !error) {
        uint32_t recorded = 0;
        firstDarwin = PE_parse_boot_argn("pad-attempt", &recorded, sizeof(recorded)) &&
            recorded == 1 && state.slot == 1 && state.sequence == 2 &&
            !state.g.launcher && state.g.boot_bin == 1 && state.g.macos == 1 &&
            !state.g.linux_os;
    }
}

static int pad_first_darwin SYSCTL_HANDLER_ARGS
{
    if (!opd2404_nvram_guard_io) return ENOTSUP;
    if (__atomic_test_and_set(&guardBusy, __ATOMIC_ACQUIRE)) return EBUSY;
    int error = 0;
    if (firstDarwin < 0) {
        boot_guard_io io{guardRead, guardWrite, &error};
        boot_guard_state state{};
        boot_guard_load(&io, &state);
        rememberHandoff(state, error);
    }
    const int value = firstDarwin;
    __atomic_clear(&guardBusy, __ATOMIC_RELEASE);
    return error ? error : SYSCTL_OUT(req, &value, sizeof(value));
}

SYSCTL_PROC(_hw, OID_AUTO, opd2404_first_darwin, CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_LOCKED,
    NULL, 0, pad_first_darwin, "I", "OPD2404 first Darwin handoff");

static int pad_boot_guard SYSCTL_HANDLER_ARGS
{
    if (req->newptr) {
        char action[16];
        int error = input(req, action, sizeof(action));
        if (error) return error;
        if (strcmp(action, "clear")) return EINVAL;
    }
    if (!opd2404_nvram_guard_io) return ENOTSUP;
    int error = 0;
    boot_guard_io io{guardRead, guardWrite, &error};
    boot_guard_state state{};
    if (__atomic_test_and_set(&guardBusy, __ATOMIC_ACQUIRE)) return EBUSY;
    boot_guard_load(&io, &state);
    if (!error && state.slot < 0) error = EIO;
    rememberHandoff(state, error);
    if (req->newptr) {
        boot_guard cleared{};
        uint32_t expected = 0;
        if (!error && (state.g.launcher || state.g.boot_bin || state.g.macos || state.g.linux_os) &&
            PE_parse_boot_argn("pad-guard-seq", &expected, sizeof(expected)) &&
            state.sequence != expected) error = EBUSY;
        if (!error && boot_guard_store(&io, &state, &cleared) && !error) error = EIO;
        if (!error) __atomic_store_n(&opd2404_boot_confirmed, 1u, __ATOMIC_RELEASE);
    } else if (state.slot >= 0) {
        error = 0;
    }
    __atomic_clear(&guardBusy, __ATOMIC_RELEASE);
    if (error || req->newptr) return error;
    char text[80];
    const auto &g = state.g;
    snprintf(text, sizeof(text), "launcher=%u boot_bin=%u macos=%u linux=%u",
             unsigned(g.launcher), unsigned(g.boot_bin), unsigned(g.macos), unsigned(g.linux_os));
    return SYSCTL_OUT(req, text, strlen(text) + 1);
}

SYSCTL_PROC(_hw, OID_AUTO, opd2404_boot_next, CTLTYPE_STRING | CTLFLAG_RW | CTLFLAG_LOCKED,
            NULL, 0, pad_boot_next, "A", "OPD2404 next boot");
SYSCTL_PROC(_hw, OID_AUTO, opd2404_boot_guard, CTLTYPE_STRING | CTLFLAG_RW | CTLFLAG_LOCKED,
            NULL, 0, pad_boot_guard, "A", "OPD2404 boot counters");
