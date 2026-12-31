// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <cassert>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include "package/PadBootHealth.h"
#include "boot/guard/boot_guard.h"

static uint8_t media[64];
static bool ignoreWrite, badRead;
static int opd2404_nvram_guard_io(int write, unsigned slot, uint8_t *data) {
    assert(slot == 1);
    if (write) {
        if (!ignoreWrite) memcpy(media, data, 64);
    } else {
        if (badRead) return EIO;
        memcpy(data, media, 64);
    }
    return 0;
}
/* GUARD */
static int closed, enabled, releases;
static int (*opd2404_sensors_hall_closed)() = [] {return closed;};
static int (*opd2404_sensors_get_hall_sleep)() = [] {return enabled;};
static void opd2404_digitizer_reset() { ++releases; }
/* LID */
static PadBootHealth h{};
static PadBootHealth padBootSnapshot() { return h; }
static bool arg;
static bool PE_parse_boot_argn(const char *name, uint32_t *value, size_t size) {
    assert(!strcmp(name, "pad-guard-seq") && size == 4);
    if (arg) *value = UINT32_MAX;
    return arg;
}
/* HEALTH */
int main() {
    PadBootFaultWindow w{};
    assert(!w.expired(true,0) && !w.expired(true,4000) && !w.expired(true,8000));
    assert(w.expired(true,12000) && !w.expired(false,14000));
    assert(!w.expired(true,15000) && !w.expired(true,25000) && !w.expired(true,29000));
    assert(!w.expired(true,10) && !w.expired(true,5000) && !w.expired(false,9000));
    assert(!w.expired(true,13000));
    char line[192]{}, suffix[32]{};
    padBootSequenceSuffix(suffix,sizeof(suffix));
    assert(!*suffix);
    arg = true;
    padBootSequenceSuffix(suffix,sizeof(suffix));
    assert(!strcmp(suffix," guard_seq=4294967295"));
    assert(h.phase()==0);
    h.ready=1; assert(h.phase()==1);
    h.data=6; assert(h.phase()==2);
    h.gpu=1; assert(h.phase()==3);
    h.session=1; assert(h.phase()==4);
    h.session=3; h.frames=24; assert(h.phase()==5);
    h.latches=1; assert(h.phase()==6);
    h.session=7; assert(h.phase()==7);
    h.data=133; assert(h.phase()==8);
    h.data=6; h.lost=1; assert(h.phase()==8);
    assert(!opd2404_boot_health_report(line,10));
    assert(opd2404_boot_health_report(line,sizeof(line)));
    assert(!strcmp(line,"phase=8 frames=24 gpu_ready=1 ufs_ready=1 ufs_p=0 ufs_l=1 data_stage=6 latches=1 copies=0"));
    uint8_t data[64]{};
    data[0]=1;
    int error=0;
    ignoreWrite=true; assert(guardWrite(&error,1,data)==EIO);
    error=0; ignoreWrite=false; assert(!guardWrite(&error,1,data));
    badRead=true; assert(guardWrite(&error,1,data)==EIO);
    bool blocked=false;
    closed=1; assert(!padTouchLidBlocked(blocked));
    enabled=1; assert(padTouchLidBlocked(blocked) && padTouchLidBlocked(blocked) && releases==1);
    closed=0; assert(!padTouchLidBlocked(blocked));
    closed=1; assert(padTouchLidBlocked(blocked) && releases==2);
    opd2404_sensors_hall_closed=nullptr; assert(!padTouchLidBlocked(blocked));
}
