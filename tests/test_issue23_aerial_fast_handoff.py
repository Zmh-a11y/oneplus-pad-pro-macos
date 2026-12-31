#!/usr/bin/env python3
"""Issue #23: 验证航拍动态壁纸快速重建（直通预取 2 槽、异步后台回收、Client 生命周期解耦及热缓冲池约束）。"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.build_pad_iris_video import DEVICE, IRIS_PATCHES, stage_iris_sources
from tests.test_pad_video_size_change import IRIS

REPLACED = {
    "surfaceRoot": "return nullptr;",
    "openSurfaceClient": "return new IOUserClient;",
    "surfaceMethod": "return 0;",
    "processSurfaceClient": "return nullptr;",
    "lookupSurface": """
        static uint8_t fakePool[64 * 4096] __attribute__((aligned(4096)));
        view = {};
        view.id = id;
        view.base = uintptr_t(fakePool);
        view.size = 64 * 4096;
        view.format = 875704438; // '420v'
        view.planes = 2;
        view.plane[0].offset = 0;
        view.plane[0].bytesPerRow = 128;
        view.plane[1].offset = 128 * 96;
        view.plane[1].bytesPerRow = 128;
        return true;
    """,
    "copyFrame": "",
}

HARNESS = r"""
#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>
using std::chrono::steady_clock;
constexpr uint64_t Speed = 1;

typedef int IOReturn, kern_return_t, wait_result_t;
typedef uint32_t IOOptionBits, mach_port_t, mach_port_name_t;
typedef uint64_t AbsoluteTime;
typedef void *task_t, *ipc_space_t;
typedef std::thread *thread_t;
enum {
    kIOReturnSuccess = 0, KERN_SUCCESS = 0, THREAD_TIMED_OUT = 1, THREAD_AWAKENED = 0, THREAD_UNINT = 0,
    kIODirectionInOut = 3, kIODirectionIn = 1, kIODirectionOut = 2,
    kIOMemoryPageable = 0x10000, kIOMemoryPersistent = 0x00010000,
    kIOMemoryIncoherentIOFlush = 1, kIOMemoryPhysicallyContiguous = 16,
    kIOMemoryKernelUserShared = 0, kMillisecondScale = 1000000, kIOMapAnywhere = 1,
    kIOMapPrefault = 0x10000000,
    kIOExternalMethodArgumentsCurrentVersion = 2
};
static task_t kernel_task;
static uint64_t mach_absolute_time() { return uint64_t(steady_clock::now().time_since_epoch().count()) * Speed; }
static void nanoseconds_to_absolutetime(uint64_t n, uint64_t *t) { *t = n; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *n) { *n = t; }
static void clock_interval_to_deadline(uint32_t n, uint32_t scale, uint64_t *t) { *t = mach_absolute_time() + uint64_t(n) * scale; }
static void IOSleep(unsigned ms) { std::this_thread::sleep_for(std::chrono::nanoseconds(uint64_t(ms) * 1000000 / Speed)); }
struct IOLock { std::mutex m; std::condition_variable c; };
static IOLock *IOLockAlloc() { return new IOLock; }
static void IOLockFree(IOLock *l) { delete l; }
static void IOLockLock(IOLock *l) { l->m.lock(); }
static void IOLockUnlock(IOLock *l) { l->m.unlock(); }
static void IOLockWakeup(IOLock *l, void *, bool) { l->c.notify_all(); }
static int IOLockSleep(IOLock *l, void *, int) { std::unique_lock<std::mutex> u(l->m, std::adopt_lock); l->c.wait(u); u.release(); return 0; }
static int IOLockSleepDeadline(IOLock *l, void *, uint64_t t, int) {
    std::unique_lock<std::mutex> u(l->m, std::adopt_lock);
    const bool late = l->c.wait_until(u, steady_clock::time_point(steady_clock::duration(t / Speed))) == std::cv_status::timeout;
    u.release();
    return late ? THREAD_TIMED_OUT : 0;
}
static void *IOMalloc(size_t n) { return malloc(n); }
static void *IOMallocZero(size_t n) { return calloc(1, n); }
static void IOFree(void *p, size_t) { free(p); }
#define IOMallocData IOMalloc
#define IOFreeData IOFree
static void IOLog(const char *, ...) {}
static int kernel_thread_start(void (*f)(void *, int), void *a, thread_t *t) { std::thread(f, a, 0).detach(); *t = nullptr; return 0; }
static void thread_deallocate(thread_t) {}
static thread_t current_thread() { return nullptr; }
static void thread_terminate(thread_t) {}
typedef void *thread_call_param_t;
typedef void (*thread_call_func_t)(thread_call_param_t, thread_call_param_t);
struct thread_call {
    thread_call_func_t func = nullptr;
    thread_call_param_t param0 = nullptr;
    std::mutex m;
    std::condition_variable cv;
    bool active = false;
    bool cancelled = false;
    uint64_t deadline = 0;
    std::thread worker;
};
typedef thread_call *thread_call_t;
static thread_call_t thread_call_allocate(thread_call_func_t func, thread_call_param_t param0) {
    auto *tc = new thread_call;
    tc->func = func;
    tc->param0 = param0;
    return tc;
}
static bool thread_call_enter_delayed(thread_call_t tc, uint64_t deadline) {
    if (!tc) return false;
    std::unique_lock<std::mutex> u(tc->m);
    const bool wasPending = tc->active;
    tc->deadline = deadline;
    tc->cancelled = false;
    if (!tc->active) {
        if (tc->worker.joinable()) tc->worker.join();
        tc->active = true;
        tc->worker = std::thread([tc] {
            for (;;) {
                std::unique_lock<std::mutex> l(tc->m);
                if (tc->cancelled) { tc->active = false; tc->cv.notify_all(); return; }
                const uint64_t now = mach_absolute_time();
                if (now >= tc->deadline) {
                    l.unlock();
                    tc->func(tc->param0, nullptr);
                    l.lock();
                    tc->active = false;
                    tc->cv.notify_all();
                    return;
                }
                const uint64_t waitNs = (tc->deadline - now) / Speed;
                tc->cv.wait_for(l, std::chrono::nanoseconds(waitNs));
            }
        });
    } else {
        tc->cv.notify_all();
    }
    return wasPending;
}
static bool thread_call_cancel_wait(thread_call_t tc) {
    if (!tc) return false;
    std::thread toJoin;
    bool result = false;
    {
        std::unique_lock<std::mutex> u(tc->m);
        if (tc->active) {
            result = true;
            tc->cancelled = true;
            tc->cv.notify_all();
            tc->cv.wait(u, [tc] { return !tc->active; });
        }
        if (tc->worker.joinable()) toJoin = std::move(tc->worker);
    }
    if (toJoin.joinable()) toJoin.join();
    return result;
}
static bool thread_call_free(thread_call_t tc) {
    if (!tc) return false;
    thread_call_cancel_wait(tc);
    delete tc;
    return true;
}
static task_t current_task() { return nullptr; }
static bool OSCompareAndSwapPtr(void *a, void *b, void *p) { return __sync_bool_compare_and_swap(static_cast<void **>(p), a, b); }
static int gVtDirect = 0;
template <class T> static bool PE_parse_boot_argn(const char *name, T *v, size_t) {
    if (strcmp(name, "vt-direct")) return false;
    *v = static_cast<T>(gVtDirect);
    return true;
}
static char *strnstr(const char *a, const char *b, size_t) { return const_cast<char *>(strstr(a, b)); }
#define OSSafeReleaseNULL(p) do { if (p) { (p)->release(); (p) = nullptr; } } while (0)
struct OSObject { virtual ~OSObject() {} void retain() {} void release() { delete this; } };
struct IOMemoryMap : OSObject { uint64_t getAddress() { return 0; } uint64_t getVirtualAddress() { return 0; } };
struct IOMemoryDescriptor : OSObject {
    int prepare(int = 0) { return 0; }
    int complete(int = 0) { return 0; }
    int performOperation(int, uint64_t, uint64_t) { return 0; }
    static IOMemoryDescriptor *withAddressRange(uint64_t, uint64_t, int, task_t) { return new IOMemoryDescriptor; }
    IOMemoryMap *map(int = 0) { return new IOMemoryMap; }
    IOMemoryMap *createMappingInTask(task_t, uint64_t, int, uint64_t = 0, uint64_t = 0) { return new IOMemoryMap; }
    uint64_t getLength() { return 0; }
    uint64_t getPhysicalSegment(uint64_t, uint64_t *, int = 0) { return 0; }
    uint64_t readBytes(uint64_t, void *, uint64_t) { return 0; }
};
struct IOBufferMemoryDescriptor : IOMemoryDescriptor {
    std::vector<uint8_t> bytes;
    static IOBufferMemoryDescriptor *inTaskWithOptions(task_t, IOOptionBits, uint64_t n, uint64_t = 0) { auto *b = new IOBufferMemoryDescriptor; b->bytes.resize(n); return b; }
    static IOBufferMemoryDescriptor *inTaskWithPhysicalMask(task_t t, IOOptionBits o, uint64_t n, uint64_t) { return inTaskWithOptions(t, o, n); }
    void *getBytesNoCopy() { return bytes.data(); }
};
struct IOService : OSObject {};
struct IOUserClient : OSObject { int clientClose() { return 0; } };

#include "IrisMedia.h"
#include "VtHost.inc"

struct Device {
    std::deque<std::pair<V4l2Buffer, std::vector<uint8_t>>> in;
    std::deque<V4l2Buffer> room;
    std::deque<std::pair<int64_t, bool>> ready;
    bool started = false, told = false;
    unsigned captureQueued = 0;
    std::set<uint32_t> captureSeen;
};
static std::recursive_mutex deviceLock;
static std::map<uint32_t, Device> devices;
static uint32_t opened, open_now;
static unsigned closeMs;
static std::atomic<int> streamonCaptureQueued{-1};
static std::atomic<unsigned> maxCaptureSlotsSeen{0};
static void (*sink)(void *, const uint8_t *, uint32_t);
static void tell(uint32_t kind, uint32_t id, const void *body, uint32_t n) {
    std::vector<uint8_t> e(8 + n);
    memcpy(e.data(), &kind, 4);
    memcpy(e.data() + 4, &id, 4);
    memcpy(e.data() + 8, body, n);
    std::thread([e] {
        std::this_thread::sleep_for(std::chrono::microseconds(100));
        sink(nullptr, e.data(), uint32_t(e.size()));
    }).detach();
}
static void tellBuffer(uint32_t id, const V4l2Buffer &b) { tell(1, id, &b, sizeof b); }
static void pump(uint32_t id, Device &d) {
    while (!d.in.empty()) {
        auto [b, bytes] = d.in.front();
        d.in.pop_front();
        const uint8_t *nal = bytes.data() + bytes.size() - 6;
        if (!d.told) {
            d.told = true;
            const uint32_t change[14] = {EventSourceChange};
            tell(2, id, change, sizeof change);
        }
        if (nal[1] == 0x88) d.started = true;
        if (d.started) d.ready.push_back({b.sec, false});
        tellBuffer(id, b);
    }
    while (!d.ready.empty() && !d.room.empty()) {
        V4l2Buffer b = d.room.front();
        d.room.pop_front();
        b.sec = d.ready.front().first;
        b.flags = d.ready.front().second ? uint32_t(BufFlagLast) : 0;
        b.plane.bytesused = d.ready.front().second ? 0 : 128 * 96 * 3 / 2;
        d.ready.pop_front();
        tellBuffer(id, b);
    }
}
unsigned iris_media_devices(void) { return 1; }
bool iris_media_is_up(unsigned) { return true; }
const char *iris_media_card(unsigned) { return "simulated decoder"; }
void iris_media_set_sink(unsigned, void (*f)(void *, const uint8_t *, uint32_t), void *) { sink = f; }
int iris_media_open(unsigned, uint32_t *id) {
    std::lock_guard g(deviceLock);
    *id = ++opened;
    ++open_now;
    devices[*id];
    return 0;
}
int iris_media_close(unsigned, uint32_t id) {
    IOSleep(closeMs);
    std::lock_guard g(deviceLock);
    devices.erase(id);
    --open_now;
    return 0;
}
int iris_media_qbuf(unsigned, uint32_t id, void *p, IOMemoryDescriptor *m) {
    std::lock_guard g(deviceLock);
    V4l2Buffer b;
    memcpy(&b, p, sizeof b);
    Device &d = devices[id];
    if (b.type == TypeOutputMplane) {
        const uint8_t *at = static_cast<uint8_t *>(static_cast<IOBufferMemoryDescriptor *>(m)->getBytesNoCopy());
        d.in.push_back({b, {at, at + b.plane.bytesused}});
    } else {
        d.room.push_back(b);
        d.captureQueued++;
        d.captureSeen.insert(b.index);
        if (d.captureSeen.size() > maxCaptureSlotsSeen.load())
            maxCaptureSlotsSeen = unsigned(d.captureSeen.size());
    }
    pump(id, d);
    return 0;
}
int iris_media_ioctl(unsigned, uint32_t id, uint32_t code, void *p, uint32_t, uint32_t) {
    std::lock_guard g(deviceLock);
    Device &d = devices[id];
    uint32_t w[2];
    switch (code) {
    case IocQuerybuf: {
        V4l2Buffer b;
        memcpy(&b, p, sizeof b);
        b.plane.length = b.type == TypeOutputMplane ? (1u << 20) : (128 * 96 * 2 + 4095) & ~4095u;
        memcpy(p, &b, sizeof b);
        return 0;
    }
    case IocGFmt: {
        V4l2Format f;
        memcpy(&f, p, sizeof f);
        f.width = 128; f.height = 96; f.pixelformat = cc("21VN");
        f.num_planes = 1; f.planes[0] = {(128 * 96 * 2 + 4095) & ~4095u, 128, {}};
        memcpy(p, &f, sizeof f);
        return 0;
    }
    case IocDecoderCmd:
        memcpy(w, p, 4);
        if (w[0] == DecCmdStop) { d.ready.push_back({0, true}); pump(id, d); }
        return 0;
    case IocGCtrl:
        memcpy(w, p, 8);
        w[1] = 6; // min buffers = 6 -> reqbufs 8, capped by CaptureInFlight (6)
        memcpy(p, w, 8);
        return 0;
    case IocStreamon:
        memcpy(w, p, 4);
        if (w[0] == TypeCaptureMplane && streamonCaptureQueued.load() < 0)
            streamonCaptureQueued = int(d.captureQueued);
        return 0;
    case IocStreamoff:
        memcpy(w, p, 4);
        if (w[0] == TypeCaptureMplane) d.room.clear();
        return 0;
    case IocEnumFramesizes:
    case IocGSelection:
        return 22;
    default:
        return 0;
    }
}

struct GuestState {
    std::mutex lock;
    std::condition_variable wake;
    std::map<uint64_t, int32_t> replies;
    std::deque<std::vector<uint8_t>> mail;
    std::map<int64_t, bool> pictures;
    std::atomic<uint64_t> nextRequest{100};
    std::atomic<bool> alive{true};
    std::atomic<unsigned> dbufCount{0};
    std::atomic<unsigned> dfubCount{0};
    void *host = nullptr;
};
static GuestState *gActiveGuest = nullptr;
static std::mutex gGuestPtrLock;

static bool fromHost(void *ctx, const uint8_t *m, uint32_t n) {
    GuestState *gs = static_cast<GuestState *>(ctx);
    if (!gs || !gs->alive) return false;
    std::lock_guard u(gs->lock);
    gs->mail.emplace_back(m, m + n);
    gs->wake.notify_all();
    return true;
}

static void mailman(GuestState *gs) {
    static uint8_t surfCounter = 1;
    for (;;) {
        std::vector<uint8_t> m;
        {
            std::unique_lock u(gs->lock);
            gs->wake.wait(u, [&] { return !gs->mail.empty() || !gs->alive; });
            if (gs->mail.empty() && !gs->alive) break;
            m = gs->mail.front();
            gs->mail.pop_front();
        }
        Header h;
        assert(header(m.data(), uint32_t(m.size()), h));
        if (h.flags & FlagReply) {
            int32_t e = 0;
            paramS32(m.data(), uint32_t(m.size()), cc(",err"), e);
            std::lock_guard u(gs->lock);
            gs->replies[h.request] = e;
            gs->wake.notify_all();
            continue;
        }
        if (h.type == cc("Demt")) {
            int64_t frame = -1;
            Param p;
            paramS64(m.data(), uint32_t(m.size()), cc(",frm"), frame);
            std::lock_guard u(gs->lock);
            gs->pictures[frame] = param(m.data(), uint32_t(m.size()), cc(",uui"), p);
            gs->wake.notify_all();
        } else if (h.type == cc("Dbuf")) {
            gs->dbufCount++;
        } else if (h.type == cc("Dfub")) {
            gs->dfubCount++;
        }
        if (!(h.flags & FlagHostRequest) || !h.request || !gs->alive) continue;
        uint8_t out[128];
        Writer w(out, sizeof out);
        w.header(h.type, FlagGuestReply, h.uuid, h.request);
        w.s32(cc(",err"), 0);
        uint8_t suuid[16] = {1, 2, 3, surfCounter++};
        if (h.type == cc("Dbuf")) w.uuid(cc(",uui"), suuid);
        const uint32_t surface = 7;
        std::lock_guard g(gGuestPtrLock);
        if (gs->alive && gs->host)
            vt_host_message(gs->host, out, w.size(), &surface, h.type == cc("Dbuf"));
    }
}

static double nowMs() { return double(mach_absolute_time()) / 1e6; }
static void atom(std::vector<uint8_t> &v, uint32_t type, const std::vector<uint8_t> &b) {
    uint8_t h[8]; put32(h, uint32_t(b.size()) + 8); put32(h + 4, type);
    v.insert(v.end(), h, h + 8); v.insert(v.end(), b.begin(), b.end());
}
static void para(std::vector<uint8_t> &v, uint32_t key, uint32_t kind, const std::vector<uint8_t> &b) {
    std::vector<uint8_t> x(8); put32(x.data(), key); put32(x.data() + 4, kind);
    x.insert(x.end(), b.begin(), b.end()); atom(v, cc("para"), x);
}
static std::vector<uint8_t> be(uint64_t v, unsigned n) {
    std::vector<uint8_t> b(n);
    for (unsigned i = 0; i < n; ++i) b[i] = uint8_t(v >> (8 * (n - 1 - i)));
    return b;
}
static bool send(GuestState *gs, const uint8_t uuid[16], uint32_t type, const std::vector<uint8_t> &body, double limitMs, double *took = nullptr) {
    std::vector<uint8_t> m(HeaderBytes);
    uint8_t head[HeaderBytes];
    uint64_t request = gs->nextRequest++;
    Writer w(head, sizeof head);
    w.header(type, FlagRequest, uuid, request);
    memcpy(m.data(), head, HeaderBytes);
    m.insert(m.end(), body.begin(), body.end());
    const double t = nowMs();
    vt_host_message(gs->host, m.data(), uint32_t(m.size()), nullptr, 0);
    std::unique_lock u(gs->lock);
    const bool ok = gs->wake.wait_for(u, std::chrono::milliseconds(uint64_t(limitMs)), [&] { return gs->replies.count(request) != 0; });
    if (took) *took = nowMs() - t;
    return ok;
}
static void sendNoWait(GuestState *gs, const uint8_t uuid[16], uint32_t type, const std::vector<uint8_t> &body = {}) {
    std::vector<uint8_t> m(HeaderBytes);
    uint8_t head[HeaderBytes];
    uint64_t request = gs->nextRequest++;
    Writer w(head, sizeof head);
    w.header(type, FlagRequest, uuid, request);
    memcpy(m.data(), head, HeaderBytes);
    m.insert(m.end(), body.begin(), body.end());
    vt_host_message(gs->host, m.data(), uint32_t(m.size()), nullptr, 0);
}
static void openSession(GuestState *gs, const uint8_t uuid[16]) {
    std::vector<uint8_t> m;
    para(m, cc(",cod"), cc("=s32"), be(cc("avc1"), 4));
    assert(send(gs, uuid, cc("+dec"), m, 2000));
    const std::vector<uint8_t> sps = {0x67, 66, 0, 30, 0xf4, 0x0a, 0x0c, 0x80}, pps = {0x68, 0xce, 0x38, 0x80};
    std::vector<uint8_t> avcc = {1, 66, 0, 30, 0xff, 0xe1, 0, 8};
    avcc.insert(avcc.end(), sps.begin(), sps.end());
    avcc.insert(avcc.end(), {1, 0, 4});
    avcc.insert(avcc.end(), pps.begin(), pps.end());
    std::vector<uint8_t> d(86);
    put32(&d[4], cc("avc1"));
    d[33] = 128; d[35] = 96;
    atom(d, cc("avcC"), avcc);
    put32(&d[0], uint32_t(d.size()));
    m.clear();
    para(m, cc(",fds"), cc("=dat"), d);
    assert(send(gs, uuid, cc("dsta"), m, 2000));
}
static bool decodeFrame(GuestState *gs, const uint8_t uuid[16], int64_t frame, char kind) {
    std::vector<uint8_t> nal = be(6, 4), sbuf, m;
    nal.insert(nal.end(), {uint8_t(kind == 'K' ? 0x65 : 0x41), uint8_t(kind == 'P' ? 0x98 : 0x88), 0x55, 0x55, 0x55, 0x55});
    atom(sbuf, cc("sdat"), nal);
    std::vector<uint8_t> s;
    atom(s, cc("sbuf"), sbuf);
    para(m, cc(",frm"), cc("=s64"), be(uint64_t(frame), 8));
    para(m, cc(",sbf"), cc("=dat"), s);
    para(m, cc(",dfl"), cc("=s32"), be(0, 4));
    return send(gs, uuid, cc("dfrm"), m, 5000);
}
static unsigned openNow() { std::lock_guard g(deviceLock); return open_now; }
static int shown(GuestState *gs) {
    std::lock_guard g(gs->lock);
    int n = 0;
    for (auto &p : gs->pictures) n += p.second;
    return n;
}

#define CHECK(x) do { if (!(x)) { printf("FAIL line %d: %s\n", __LINE__, #x); fflush(stdout); _Exit(1); } } while (0)

int main(int argc, char **argv) {
    const std::string mode = argc > 1 ? argv[1] : "";
    const uint8_t uuid1[16] = {0x11, 0x22, 0x33, 0x01};
    const uint8_t uuid2[16] = {0x11, 0x22, 0x33, 0x02};

    if (mode == "handoff") {
        gVtDirect = 0;
        closeMs = 60;
        GuestState *gs = new GuestState();
        gs->host = vt_host_client_open(gs, fromHost, nullptr, 1);
        std::thread mt(mailman, gs);
        openSession(gs, uuid1);
        CHECK(decodeFrame(gs, uuid1, 0, 'K'));
        CHECK(send(gs, uuid1, cc("dfin"), {}, 2000));
        CHECK(shown(gs) == 1);

        double dinvMs = 0;
        CHECK(send(gs, uuid1, cc("dinv"), {}, 2000, &dinvMs));
        CHECK(dinvMs < 25.0);

        // 后台仍在关闭旧会话时，立即重建新会话并解码首帧 IDR
        openSession(gs, uuid2);
        CHECK(decodeFrame(gs, uuid2, 10, 'K'));
        CHECK(send(gs, uuid2, cc("dfin"), {}, 2000));
        CHECK(shown(gs) == 2);

        CHECK(send(gs, uuid2, cc("dinv"), {}, 2000));
        for (int w = 0; w < 200 && openNow() != 0; ++w) IOSleep(10);
        CHECK(openNow() == 0);
        gs->alive = false;
        gs->wake.notify_all();
        mt.join();
        vt_host_client_close(gs->host);
        delete gs;
        puts("ok");
        return 0;
    }

    if (mode == "close_race") {
        gVtDirect = 0;
        closeMs = 150;
        GuestState *gs = new GuestState();
        void *host = vt_host_client_open(gs, fromHost, nullptr, 1);
        gs->host = host;
        std::thread mt(mailman, gs);
        openSession(gs, uuid1);
        CHECK(decodeFrame(gs, uuid1, 0, 'K'));
        CHECK(send(gs, uuid1, cc("dfin"), {}, 2000));

        // 异步回收尚未完成时立即 -dec 并关闭/销毁 Client
        const double t0 = nowMs();
        sendNoWait(gs, uuid1, cc("-dec"));
        const double dt = nowMs() - t0;
        CHECK(dt < 40.0);
        {
            std::lock_guard g(gGuestPtrLock);
            gs->alive = false;
            gs->host = nullptr;
        }
        gs->wake.notify_all();
        mt.join();
        vt_host_client_close(host);
        delete gs;

        for (int w = 0; w < 200 && openNow() != 0; ++w) IOSleep(10);
        CHECK(openNow() == 0);
        puts("ok");
        return 0;
    }

    if (mode == "direct_prefetch") {
        gVtDirect = 1;
        closeMs = 20;
        streamonCaptureQueued = -1;
        maxCaptureSlotsSeen = 0;
        GuestState *gs = new GuestState();
        gs->host = vt_host_client_open(gs, fromHost, nullptr, 1);
        std::thread mt(mailman, gs);
        openSession(gs, uuid1);
        for (int i = 0; i < 10; ++i)
            CHECK(decodeFrame(gs, uuid1, i, i ? 'P' : 'K'));
        CHECK(send(gs, uuid1, cc("dfin"), {}, 2000));
        CHECK(streamonCaptureQueued.load() == 6);
        CHECK(maxCaptureSlotsSeen.load() == 6);
        CHECK(shown(gs) == 10);

        double dinvMs = 0;
        CHECK(send(gs, uuid1, cc("dinv"), {}, 2000, &dinvMs));
        for (int w = 0; w < 200 && openNow() != 0; ++w) IOSleep(10);
        CHECK(openNow() == 0);
        gs->alive = false;
        gs->wake.notify_all();
        mt.join();
        vt_host_client_close(gs->host);
        delete gs;
        puts("ok");
        return 0;
    }
    return 2;
}
"""


@unittest.skipUnless(IRIS.is_dir(), "needs the pinned sources of the video driver")
class Issue23AerialFastHandoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        stage = cls.root / "stage"
        stage_iris_sources(IRIS, stage, IRIS_PATCHES)
        text = re.sub(r"(?m)^#include <(IOKit|libkern|kern|pexpert)/.*\n", "", (stage / "kernel/VtHost.cpp").read_text())
        for function, body in REPLACED.items():
            found = list(re.finditer(r"(?m)^(?!//)[\w_():*& ]*\b" + function + r"\([^;{]*\)\s*\{", text))
            assert len(found) == 1, function
            text = text[:found[0].end()] + " " + body + text[text.index("\n}\n", found[0].end()):]
        (stage / "kernel/VtHost.inc").write_text(text)
        harness = cls.root / "harness.cpp"
        harness.write_text(HARNESS)
        cls.program = cls.root / "issue23_test"
        subprocess.run(
            [
                "c++", "-std=gnu++20", "-w", "-g", "-O1", "-pthread", "-fsanitize=address,undefined",
                f"-I{stage / 'kernel'}", f"-I{stage / 'include'}",
                f"-I{DEVICE / 'package'}", f"-I{DEVICE / 'package/iris33'}",
                harness, "-o", cls.program,
            ],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def run_mode(self, mode):
        res = subprocess.run(
            [self.program, mode],
            text=True, capture_output=True, timeout=30,
            env={"ASAN_OPTIONS": "detect_leaks=0"},
        )
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "ok"), f"{mode}: {res.stdout}\n{res.stderr[-2000:]}")

    def test_dinv_fast_handoff_and_reopen(self):
        self.run_mode("handoff")

    def test_dec_and_client_close_during_async_reap(self):
        self.run_mode("close_race")

    def test_direct_prefetch_two_surfaces_and_lazy_fill(self):
        self.run_mode("direct_prefetch")


class Issue23WarmPoolStructure(unittest.TestCase):
    def test_warm_buffer_pool_guards(self):
        probe = (DEVICE / "package/PadIrisVideoProbe.cpp").read_text(encoding="utf-8")
        self.assertIn("kWarmPoolSlots = 24", probe)
        self.assertIn("kWarmPoolMaxBytes = 256ULL << 20", probe)
        self.assertIn("kWarmZeroMaxBytes = 4ULL << 20", probe)
        self.assertIn("!b->cpu || !warmLock || v.core.state != QcomIrisCoreInit || v.core.suspended", probe)
        self.assertIn("qcom_iris_core_recover(&v.core);", probe)
        self.assertIn("qcom_iris_core_autosuspend(&v.core);", probe)
        self.assertIn("flushWarmBufferPool();", probe)
        self.assertGreaterEqual(probe.count("flushWarmBufferPool();"), 2)


if __name__ == "__main__":
    unittest.main()
