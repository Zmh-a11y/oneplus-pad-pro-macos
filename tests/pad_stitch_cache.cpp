// SPDX-License-Identifier: BSD-2-Clause-Patent
// Exercise the staged driver header without Foundation or a GPU.
#include "PadStitchCache.hpp"
#include <atomic>
#include <cassert>
#include <future>
#include <vector>

static std::atomic<int> arrivals{0};
static thread_local bool checking = false;
struct Hash {
    size_t operator()(const std::array<uint8_t, 32> &key) const noexcept {
        // Count a waiter only once it is in the lock-protected lookup.
        if (checking) {
            checking = false;
            ++arrivals;
        }
        return key[0];
    }
};
struct Result {
    int library = 0;
    int error = 0;
    std::shared_ptr<void> resource;
    explicit operator bool() const { return library != 0; }
};
using Cache = PadStitchCache<Result, Hash>;
static Cache::Key key(int i) {
    return {static_cast<uint8_t>(i), static_cast<uint8_t>(i >> 8)};
}

static void checkCoalescing(bool fail, bool unload) {
    Cache cache;
    std::promise<void> entered, resume;
    std::atomic<int> builds{0};
    auto build = [&] {
        ++builds;
        entered.set_value();
        resume.get_future().wait();
        return fail ? Result{0, 9} : Result{7};
    };
    auto leader = std::async(std::launch::async, [&] { return cache.get(key(1), build); });
    entered.get_future().wait();
    arrivals = 0;
    std::vector<std::future<Result>> waiters;
    for (int n = 0; n < 8; ++n)
        waiters.emplace_back(std::async(std::launch::async, [&] {
            checking = true;
            return cache.get(key(1), [&] { ++builds; return Result{99}; });
        }));
    while (arrivals < 8) std::this_thread::yield();
    // Another key can finish while the first compilation is blocked.
    assert(cache.get(key(257), [] { return Result{2}; }).library == 2);
    if (unload) {
        cache.clear();
        assert(cache.get(key(1), [] { return Result{3}; }).library == 3);
    }
    resume.set_value();
    const Result expected = leader.get();
    for (auto &w : waiters) {
        auto r = w.get();
        assert(r.library == expected.library && r.error == expected.error);
    }
    assert(builds == 1);
    const auto after = cache.get(key(1), [] { return Result{4}; });
    assert(after.library == (unload ? 3 : fail ? 4 : 7));
}

int main() {
    Cache cache;
    int builds = 0;
    auto use = [&](int index) {
        return cache.get(key(index), [&] { ++builds; return Result{index + 1}; });
    };
    for (int i = 0; i < 64; ++i) use(i);
    use(0);
    use(64);
    use(0);
    assert(builds == 65);
    use(1);
    assert(builds == 66);
    cache.clear();
    builds = 0;
    for (int round = 0; round < 128; ++round) {
        for (int i = 0; i < 32; ++i) use(i);
        use(32 + round);
    }
    assert(builds == 160);
    // Re-entry from the same thread must not wait for itself.
    cache.get(key(500), [&] {
        assert(!use(500));
        auto callback = std::async(std::launch::async, [&] {
            Cache::CompilerScope worker;
            assert(!use(500));  // the calling thread is waiting for this worker
            assert(!use(501));  // do not block a second worker on a new request
            assert(use(0));     // a ready result is still safe
        });
        callback.get();
        assert(!Cache::CompilerScope::active);
        return Result{501};
    });
    cache.clear();
    bool released = false;
    cache.get(key(0), [&] {
        return Result{1, 0, std::shared_ptr<void>(nullptr, [&](void *) {
            released = true;
            cache.clear();  // would deadlock if the library was released under lock
        })};
    });
    for (int i = 1; i <= 64; ++i) use(i);
    assert(released);
    checkCoalescing(false, false);
    checkCoalescing(true, false);
    checkCoalescing(false, true);
    checkCoalescing(true, true);
}
