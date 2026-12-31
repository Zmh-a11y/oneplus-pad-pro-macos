// SPDX-License-Identifier: BSD-2-Clause-Patent
// Only the IOKit environment, clock and command transport are simulated.
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <sys/types.h>
#include "../package/PadUfsRetry.h"

#ifdef _MSC_VER
#define __atomic_load_n(p, order) (*(p))
#define __atomic_store_n(p, v, order) (*(p) = (v))
#define __atomic_fetch_add(p, v, order) (*(p) += (v))
#endif
#ifndef NODEV
#define NODEV static_cast<dev_t>(-1)
#endif
#ifndef makedev
#define makedev(maj, min) (((maj) << 24) | (min))
#endif
#define OSDynamicCast(type, obj) dynamic_cast<type *>(obj)
#define OSTypeAlloc(type) new type()
#define OSSafeReleaseNULL(p) do { if (p) (p)->release(); (p) = nullptr; } while (0)
static void IOLog(const char *, ...) {}
static const char kIOBSDNameKey[] = "BSD Name", kIOBSDMajorKey[] = "Major", kIOBSDMinorKey[] = "Minor";
static const char uuid[] = "12345678-1111-1111-1111-111111111111";
static uint64_t now, slowScan;
constexpr unsigned kMillisecondScale = 1;
static uint64_t mach_absolute_time() { return now; }
static void clock_interval_to_deadline(unsigned ms, unsigned, uint64_t *deadline) { *deadline = now + ms; }
static void IOSleep(unsigned ms) { now += ms; }

struct OSObject {
    virtual ~OSObject() = default;
    void release() { delete this; }
};
struct OSDictionary : OSObject {};
struct OSBoolean : OSObject {};
static OSBoolean yes;
static OSBoolean *const kOSBooleanTrue = &yes;
struct OSString : OSObject {
    const char *text;
    explicit OSString(const char *s) : text(s) {}
    size_t getLength() const { return strlen(text); }
    const char *getCStringNoCopy() const { return text; }
};
struct OSNumber : OSObject {
    uint32_t n;
    explicit OSNumber(uint32_t value) : n(value) {}
    uint32_t unsigned32BitValue() const { return n; }
    uint64_t unsigned64BitValue() const { return n; }
};
static unsigned scans, invalidThrough, liveIters;
static OSObject *entries[5];
static void (*onScan)();
struct OSIterator : OSObject {
    unsigned index = 0;
    OSIterator() { ++liveIters; }
    ~OSIterator() { --liveIters; }
    OSObject *getNextObject() { return entries[index++]; }
    bool isValid() const { return scans > invalidThrough; }
};
struct IOService : OSObject {
    IOService *provider;
    const char *name;
    OSString bsd, identity{"random"};
    OSNumber majorNo{1}, minorNo{3}, role{0};
    bool active = true, apfs = true, leaf = true, whole = false, registered = true;
    IOService(IOService *parent = nullptr, const char *label = "Data", const char *path = "disk4s1")
        : provider(parent), name(label), bsd(path) {}
    static OSDictionary *serviceMatching(const char *) { return new OSDictionary; }
    static OSIterator *getMatchingServices(OSDictionary *) {
        assert(!liveIters);
        ++scans;
        now += slowScan;
        if (onScan) onScan();
        return new OSIterator;
    }
    IOService *getProvider() { return provider; }
    const char *getName() { return name; }
    bool isInactive() const { return !active; }
    IOService *metaCast(const char *type) { return apfs && !strcmp(type, "AppleAPFSVolume") ? this : nullptr; }
    OSObject *getProperty(const char *key) {
        if (!strcmp(key, "UUID")) return &identity;
        if (!strcmp(key, "RoleValue")) return &role;
        if (!strcmp(key, "Leaf")) return leaf ? &yes : nullptr;
        if (!strcmp(key, "Whole")) return whole ? &yes : nullptr;
        if (!registered) return nullptr;
        if (!strcmp(key, kIOBSDNameKey)) return &bsd;
        if (!strcmp(key, kIOBSDMajorKey)) return &majorNo;
        if (!strcmp(key, kIOBSDMinorKey)) return &minorNo;
        return nullptr;
    }
};
static bool diskStarts;
struct NativeUfsBlock : IOService {
    bool data = true;
    bool init(OSDictionary *) { return true; }
    bool configure(const char *, uint64_t, uint64_t, bool isData, bool = false) { data = isData; return true; }
    bool attach(IOService *) { return true; }
    void detach(IOService *) {}
    bool start(IOService *) { return diskStarts; }
    bool isDataPartition() const { return data; }
};

static constexpr uint64_t kPadBootBlocks = 262144, kPadRootBlocks = 4456448, kPadMinDataBlocks = 8388608;
static constexpr uint64_t gPadNvramFirst = 0, gPadNvramLast = 0, gPadBootFirst = 16;
static constexpr uint64_t gPadBootLast = gPadBootFirst + kPadBootBlocks - 1, gPadGptLastUsable = 0xffffffffU;
static constexpr uint64_t gPadDataFirst = gPadBootLast + 1 + kPadRootBlocks;
static constexpr uint64_t gPadDataLast = gPadDataFirst + kPadMinDataBlocks - 1;
static struct { bool valid; uint64_t first, last; } gStoreGeometry{true, gPadBootLast + 1, gPadDataFirst - 1};
static uint64_t gStoreRegionFirst, gStoreRegionBlocks, gStoreFirst, gStoreBlocks, opd2404_ufs_unit_attentions;
static bool gStoreOpen, gHostPanic;
static struct { bool ready, poisoned; } gHost;
static struct { bool lost; } gPadUnsaved;
static struct { bool enabled; } gPadSlotCrypto[1];
static bool padNvramLayoutValid() { return false; }
static unsigned storeMode() { return 2; }
static unsigned opens, reads, probes, failures, borrowed;
static bool failRead, mismatch, poison, loseWrites, attention, corrupt;
static bool hostStoreOpen(uint64_t, uint64_t) { ++opens; gStoreOpen = true; return true; }
static void *IOMalloc(size_t bytes) { return malloc(bytes); }
static void IOFree(void *p, size_t) { free(p); }
using IOReturn = int;
constexpr int kIOReturnSuccess = 0;
static IOReturn hostRead4k(unsigned, uint64_t lba, unsigned count, uint8_t *dst) {
    assert(lba == gPadDataFirst && count == 1);
    ++reads;
    if (failRead && reads > 1) return -1;
    memcpy(dst + 32, corrupt ? "BAD!" : "NXSB", 4);
    return 0;
}
static uint32_t le32(uint8_t *) { return 4096; }
static uint64_t le64(uint8_t *) { return kPadMinDataBlocks - ((mismatch && reads > 1) ? 1 : 0); }
struct UfsSlot { unsigned index; };
static UfsSlot hostSlotTake(bool *) { assert(borrowed == 0); ++borrowed; return {0}; }
static void hostSlotGive(UfsSlot, bool) { --borrowed; }
static IOReturn hostScsiDir(UfsSlot, unsigned, const uint8_t *cdb, unsigned, unsigned, unsigned, unsigned, uint32_t *status) {
    assert(cdb[0] == 0 && borrowed == 1 && !gStoreOpen);
    if (poison) gHost.poisoned = true;
    if (loseWrites) gPadUnsaved.lost = true;
    if (++probes > failures) return 0;
    *status = attention ? (6U << 16) | 2U : PadUfsRetry::Busy;
    return -1;
}
static void padProbeUfsCoherence() {}
static void padUfsMcqInit() {}
static void padUfsWbInit() {}
static void padUfsIceInit() {}
static void padUfsAsyncInit() {}
static void padUfsParkInit() {}
static void padUfsRecoverInit() {}
#include "Boot.inc"

static void freshBoot() {
    assert(!borrowed);
    gHost = {true, false};
    mismatch = failRead = poison = loseWrites = attention = gStoreOpen = gPadUnsaved.lost = false;
    opens = reads = probes = failures = gPadDataTransportReady = 0;
    gStoreRegionBlocks = gStoreRegionFirst = now = 0;
    diskStarts = true;
}
static void checkPublication() {
    assert(opd2404_ufs_data_stage() == 0);
    freshBoot();
    gStoreGeometry.valid = false;
    assert(!native_ufs_pad_start_data(nullptr) && !reads && !opens);
    assert(opd2404_ufs_data_stage() == 0x81);
    gStoreGeometry.valid = true;
    corrupt = true;
    assert(!native_ufs_pad_start_data(nullptr) && reads == 1 && !opens && !probes);
    assert(opd2404_ufs_data_stage() == 0x82);
    corrupt = false;
    freshBoot();
    failures = 2;
    attention = true;
    assert(native_ufs_pad_start_data(nullptr) && gPadDataTransportReady && probes == 3 && reads == 1);
    assert(opd2404_ufs_unit_attentions == 2 && opd2404_ufs_data_stage() == 4);
    freshBoot();
    failures = 5;
    assert(native_ufs_pad_start_data(nullptr) && probes == 5 && reads == 2 && opens == 1);
    for (unsigned i = 0; i < 4; ++i) {
        freshBoot();
        failures = 5;
        failRead = i == 0;
        mismatch = i == 1;
        poison = i == 2;
        loseWrites = i == 3;
        assert(!native_ufs_pad_start_data(nullptr) && !gPadDataTransportReady && !opens);
        assert(opd2404_ufs_data_stage() == 0x83 && !borrowed && reads == (i < 2 ? 2U : 1U));
    }
    freshBoot();
    diskStarts = false;
    assert(!native_ufs_pad_start_data(nullptr) && !gStoreRegionBlocks && !gStoreOpen);
    assert(opd2404_ufs_data_stage() == 0x84);
    freshBoot();
    assert(native_ufs_pad_start_data(nullptr));
}
static void resolve(IOService &a, IOService *b, const char *expected, unsigned tries) {
    entries[0] = &a;
    entries[1] = b;
    now = scans = 0;
    char path[64] = "stale";
    dev_t device = 7;
    uint64_t size = 99;
    const int ok = native_ufs_pad_volume(uuid, &device, path, sizeof(path), &size);
    assert(!liveIters && scans == tries);
    if (expected) {
        assert(ok && opd2404_ufs_data_stage() == 6 && !strcmp(path, expected));
        assert(device != NODEV && size == kPadMinDataBlocks * 4096);
    } else {
        assert(!ok && opd2404_ufs_data_stage() == 0x85 && !path[0] && device == NODEV && !size);
    }
    onScan = nullptr;
    invalidThrough = 0;
    slowScan = 0;
}
int main() {
    checkPublication();
    NativeUfsBlock data, boot;
    boot.data = false;
    IOService a(&data), b(&data, "Data", "disk4s2"), foreign(&boot), old(&data, "Legacy");
    foreign.identity.text = uuid;
    resolve(a, &foreign, "/dev/disk4s1", 1);
    invalidThrough = 2;
    resolve(a, nullptr, "/dev/disk4s1", 3);
    resolve(a, &b, nullptr, 200);
    onScan = [] { if (scans == 4) static_cast<IOService *>(entries[0])->active = false; };
    resolve(a, &b, "/dev/disk4s2", 4);
    a.active = true;
    a.registered = false;
    resolve(a, &old, nullptr, 200); // Pending named Data blocks the four-second fallback.
    a.identity.text = uuid;
    a.name = "Renamed";
    onScan = [] { if (scans == 95) static_cast<IOService *>(entries[0])->registered = true; };
    resolve(a, &b, "/dev/disk4s1", 95); // Pending exact UUID outranks a ready label.
    b.identity.text = uuid;
    resolve(a, &b, nullptr, 200);
    resolve(old, nullptr, "/dev/disk4s1", 81);
    old.role.n = 4; // Recovery is not a legacy Data disk.
    resolve(old, nullptr, nullptr, 200);
    old.role.n = 0;
    old.apfs = false;
    resolve(old, nullptr, nullptr, 200);
    slowScan = 1000;
    resolve(old, nullptr, nullptr, 10);
    gPadUnsaved.lost = true;
    resolve(a, nullptr, nullptr, 0);
    assert(gPadUnsaved.lost);
}
