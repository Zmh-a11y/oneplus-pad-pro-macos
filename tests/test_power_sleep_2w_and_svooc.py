"""Host-only fixtures for the OPD2404 suspend and charging paths."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

HOST = r"""
#include <assert.h>
#include <string.h>
#include "PadRpmhSleepTcs.h"
#include "PadSmemSleepStats.h"
#include "PadUfsSleepPark.h"
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include "PadChargePolicy.h"

static void put(uint8_t *p, uint32_t n) {
    for (unsigned i=0;i<4;i++) p[i]=(uint8_t)(n>>(8*i));
}
static void db_entry(uint8_t *e, const char *id, unsigned a, unsigned n) {
    memcpy(e,id,strlen(id)); put(e+16,a);
    if ((a>>16)==5) { e[20]=8; e[22]=(uint8_t)(n*8); }
}
static void rpmh(void) {
    uint8_t db[512]={0};
    PadSleepCatalog c;
    PadSleepPlan p;
    put(db+4,0x0c0330db); db[8]=3; db[14]=5;
    db[24]=5; db[26]=120; db[28]=216; db[30]=4;
    const char *arc[]={"xo.lvl","cx.lvl","mx.lvl","mmcx.lvl","ebi.lvl"};
    for (unsigned i=0;i<5;i++) db_entry(db+144+24*i,arc[i],0x30000+4*i,0);
    db_entry(db+264,"CN0",0x50000,0);
    db_entry(db+288,"SH1",0x50004,1);
    db_entry(db+312,"QP0",0x50008,2);
    db_entry(db+336,"REMOTE",0x5000c,3);
    db[366]=3; db[374]=2; db[382]=2;
    assert(!padSleepCatalog(db,143,&c) && !padSleepCatalog(db,381,&c));
    assert(padSleepCatalog(db,sizeof db,&c));
    assert(c.count==3 && !c.bcm[0].keep && c.bcm[1].keep && c.bcm[2].keep);
    c.bcm[1].wake=123;
    c.arc[PadCx].wake=7;
    assert(padSleepPlan(&c,false,&p));
    assert(p.sleep[0].used==7 && p.wake[0].used==6);
    assert(!p.sleep[0].cmd[0].data && p.sleep[0].cmd[1].data==(1u<<30));
    assert(p.wake[0].cmd[0].addr==0x50008 && p.wake[0].cmd[0].data==0x6000007b);
    assert(p.wake[0].cmd[2].data==3 && p.wake[0].cmd[3].data==7);
    assert(p.sleep[0].cmd[6].addr==0x30010);
    assert(padSleepPlan(&c,true,&p) && p.sleep[0].cmd[6].addr==0x3000c);
    db[4]=0; assert(!padSleepCatalog(db,sizeof db,&c)); db[4]=0xdb;
    db[284]=9; assert(!padSleepCatalog(db,sizeof db,&c));
    memset(&c,0,sizeof c);
    c.count=17;
    for (unsigned i=0;i<17;i++) {
        c.bcm[i].addr=0x50000+4*i; c.bcm[i].keep=true; c.bcm[i].vcd=(i>=15);
    }
    assert(padSleepPlan(&c,true,&p));
    assert(p.sleep[0].used==15 && p.sleep[1].used==2 && p.wake[1].used==2);
    assert(p.sleep[1].cmd[0].addr==0x5003c && !p.sleep[1].cmd[0].data);
    assert(p.sleep[0].cmd[14].data==(1u<<30) && p.sleep[1].cmd[1].data==(1u<<30));
    c.bcm[16].vcd=0; assert(!padSleepPlan(&c,true,&p));
    c.bcm[15].vcd=0; assert(!padSleepPlan(&c,true,&p));
    c.count=33; assert(!padSleepPlan(&c,true,&p));
}
static void smem(void) {
    uint8_t raw[33]={0}, *p=raw+1;
    PadSmemStats s;
    put(p,0x4450); put(p+4,99); put(p+8,100); put(p+16,50); put(p+24,500);
    assert(!padSmemDecode(p,31,199,&s) && !padSmemDecode(p,32,99,&s));
    assert(padSmemDecode(p,32,199,&s) && s.count==99 && s.ticks==599);
    put(p+16,120); assert(padSmemDecode(p,32,199,&s) && s.ticks==500);
    put(p+16,0); memset(p+24,255,8); assert(!padSmemDecode(p,32,199,&s));
}
typedef struct { unsigned mask,n,seq[24]; } Trace;
static bool step(void *p,enum PadParkStep op) {
    Trace *t=(Trace *)p;
    assert(t->n<24); t->seq[t->n++]=op;
    if (!(t->mask & (1u<<op))) return true;
    t->mask &= ~(1u<<op);
    return false;
}
static void park(void) {
    assert(padParkRoute(true,true,7,7,7)==PadRouteCoherent);
    assert(padParkRoute(true,true,7,0,7)==PadRouteMaintain);
    assert(padParkRoute(true,true,7,7,0x107)==PadRouteMaintain);
    assert(padParkRoute(true,true,7,7,8)==PadRouteUnsafe);
    assert(padParkRoute(true,true,7,7,0x10007)==PadRouteUnsafe);
    assert(padParkRoute(false,true,7,7,7)==PadRouteUnsafe);
    assert(padParkRoute(true,false,7,7,7)==PadRouteUnsafe);
    for (unsigned i=0;i<=PadQuarantine;i++) {
        Trace t; PadParkState s;
        memset(&s,0,sizeof s); memset(&t,0,sizeof t);
        t.mask=1u<<i;
        if (i==PadRestart) t.mask|=1u<<PadNop;
        bool ok=padUfsPark(&s,step,&t);
        assert(ok==(i>PadGate));
        if (!ok) { assert(!s.held && !s.failed); continue; }
        assert(s.gated && s.held && s.asleep && !padUfsPark(&s,step,&t));
        ok=padUfsUnpark(&s,step,&t);
        if (i==PadExit || i==PadNop || i==PadQuarantine) {
            assert(ok && !s.held && !s.failed && !s.asleep && t.seq[t.n-1]==PadThaw);
            if (i==PadQuarantine) {
                assert(t.n==11);
                for (unsigned j=0;j<10;j++) assert(t.seq[j]==j);
            } else assert(t.seq[t.n-3]==PadRestart && t.seq[t.n-2]==PadNop);
            assert(padUfsUnpark(&s,step,&t));
        } else {
            assert(!ok && s.held && s.failed && t.seq[t.n-1]==PadQuarantine);
            assert(!padUfsUnpark(&s,step,&t));
        }
    }
}
static void ports(void) {
    for (unsigned a=0;a<256;a++) for (unsigned b=0;b<256;b++) {
        PadWcdRoute r=routeDpdm((uint8_t)a,(uint8_t)b,true);
        assert(r.enable==((a & 0x60)|0x98) && r.select==((b & ~0x3cu)|0x28));
        r=routeDpdm(r.enable,r.select,false);
        assert(r.enable==((a & 0x60)|0x98) && r.select==((b & ~0x3cu)|0x14));
    }
    assert(padWallSink(0x202a0804) && padWallSink(0x200a0804));
    for (unsigned partner=0;partner<8;partner++) for (unsigned m=0;m<16;m++)
        assert(padWallSink((partner<<29)|(m<<19))==(partner<=1 && (m==1 || m==5)));
    for (unsigned m=0;m<16;m++)
        assert(padWallPort(2,0,m&1,m&2,m&4,m&8)==(m==1));
    for (int id=0;id<=17;id++) for (int sub=-1;sub<=5;sub++)
        assert(padWallPort(id,sub,true,false,false,false)==
               ((id==2 || (id>=5 && id<=9)) && sub>=0 && sub<=4));
}
static bool send(PadSvoocState *s, PadSvoocInputs *p, uint8_t cmd) {
    return padVoocStep(s,p,(uint8_t)(0x80|(cmd<<1)),2,kCode67W);
}
static void model(PadSvoocState *s, PadSvoocInputs *p, uint8_t id) {
    assert(send(s,p,5) && !padVoocIdentified(s));
    assert(send(s,p,id>>4) && send(s,p,id&15) && s->model==id);
}
static void adapters(PadSvoocInputs *p) {
    const uint8_t cases[][3]={{0x2c,67,61},{0x4b,80,61},{0x3b,100,61},{0x14,65,59},
                              {0x1a,33,30},{0x6e,65,59},{0x51,125,61},{0x2b,66,60}};
    assert(!padVoocAdapterCap(0x13) && !padVoocAdapterWatts(0x6f));
    for (unsigned i=0;i<sizeof(cases)/sizeof(cases[0]);i++) for (int first=0;first<2;first++) {
        const uint8_t id=cases[i][0];
        assert(padVoocAdapterWatts(id)==cases[i][1] && padVoocAdapterCap(id)==cases[i][2]);
        assert(padVoocAdapter67(id)==(cases[i][1]==67));
        PadSvoocState s;
        memset(&s,0,sizeof s);
        s.challenge=0x1234;
        assert(padVoocStep(&s,p,0x54,2,kCode67W) && s.reply==padVoocWire(6,true));
        if (first) model(&s,p,id);
        for (int n=1;n<=3;n++) {
            assert(send(&s,p,12) && !s.checked && s.checkTries==n && send(&s,p,0));
            for (int j=3;j>=0;j--) assert(send(&s,p,(0x2468>>(j*4))&15));
            assert(s.checked && !padVoocIdentified(&s));
        }
        PadSvoocState bad=s;
        assert(!send(&bad,p,12) && bad.phase==PadVoocGiveBack);
        assert(send(&s,p,13));
        for (int j=0;j<6;j++) assert(send(&s,p,first ? 1+j/2 : 0));
        assert(padVoocIdentified(&s)==first);
        if (!first) model(&s,p,id);
        assert(padVoocIdentified(&s) && send(&s,p,4) && !s.allowed);
        s.buckReady=true;
        assert(send(&s,p,4) && s.allowed && send(&s,p,2) && s.phase==PadVoocRun);
        for (int j=0;j<24;j++) assert(send(&s,p,3) && s.code<=cases[i][2]);
        assert(s.code==cases[i][2] && padVoocIdentified(&s));
        assert(!padVoocStep(&s,p,0x51,2,kCode67W));
    }
}
static void charge(void) {
    assert(kCode67W==61 && kScVbatOvp==0x2e && kScIbusOcp==0x1b && kScWatchdog==0x13);
    assert(kScMasterOn==0x80 && kScMasterOff==0 && kScSlaveOn==0x81 && kScSlaveOff==1);
    for (int temp=-300;temp<=800;temp++) {
        assert(opd2404_charge_float_mv(temp)<=(temp>=450?4130u:4455u));
        assert(opd2404_charge_request_code(temp)<=61);
    }
    assert(opd2404_charge_float_mv(449)==4455 && opd2404_charge_float_mv(450)==4130);
    PadChargeLimitState st;
    memset(&st,0,sizeof st);
    assert(!opd2404_charge_policy_evaluate(&st,80,80,250,9,9000,true).allow_charging);
    assert(!opd2404_charge_limit_eval(&st,79,80) && opd2404_charge_limit_eval(&st,76,80));
    assert(padScAdc12(0xab,0xcd)==0xbcd);
    PadPumpAdc a=padScAdc(2400,1600,3200,60);
    assert(a.vbus==9000 && a.ibus==3000 && a.vbat==4000 && a.dieDeciC==300);
    PadSvoocInputs p={true,true,true,true,false,50,250,4000,{a,a},false};
    assert(padPumpPowerMw(p.leg)==54000 && padVoocCeiling(&p)==61);
    {
        PadSvoocInputs q=p;
        q.cellMv=q.leg[0].vbat=4138; q.leg[1].vbat=7;
        assert(padVoocCeiling(&q)==61);
        q.leg[1].dieDeciC=950; assert(!padVoocCeiling(&q));
        q.leg[1]=a; q.leg[1].vbat=499; assert(padVoocCeiling(&q)==61);
        q.leg[1].vbat=500; assert(!padVoocCeiling(&q));
        q.leg[1].vbat=4550; assert(!padVoocCeiling(&q));
        q.leg[1].vbat=4138; q.leg[0].vbat=7; assert(!padVoocCeiling(&q));
    }
    p.leg[0].vbus=p.leg[1].vbus=8150;
    adapters(&p);
    PadSvoocState s;
    memset(&s,0,sizeof s);
    s.challenge = 0x1234;
    assert(padVoocStep(&s,&p,0xa8,2,kCode67W) && s.reply==0x3002 && !s.allowed && !s.declined);
    assert(send(&s,&p,5) && s.reply==0x2802 && send(&s,&p,2) && send(&s,&p,12));
    assert(send(&s,&p,12) && send(&s,&p,0));
    PadSvoocState bad=s;
    for (int i=3;i>=0;i--) {
        unsigned nibble=(0x2468>>(4*i))&15;
        assert(send(&s,&p,nibble));
        assert(send(&bad,&p,nibble^2)==(i!=0));
    }
    assert(s.checked && !bad.checked && send(&s,&p,13));
    const unsigned rows[]={15,104,15,44,15,10};
    for (int i=0;i<6;i++) {
        bad=s;
        assert(!send(&bad,&p,2+i/2) && bad.phase==PadVoocGiveBack && !bad.curveSent);
        assert(!s.curveSent && send(&s,&p,1+i/2) && s.reply==padVoocWire(rows[i],false));
    }
    assert(padVoocIdentified(&s) && send(&s,&p,4) && !s.allowed);
    bad=s;
    assert(!send(&bad,&p,2));
    s.buckReady=true;
    assert(send(&s,&p,4) && s.allowed && s.reply==0x7002 && s.predata==0x2002);
    bad=s;
    assert(!send(&bad,&p,5) && !bad.allowed && bad.phase==PadVoocGiveBack);
    assert(padVoocStep(&s,&p,0x44,2,kCode67W) && s.reply==0x3801);
    p.cellMv=3900;
    assert(s.model==0x2c && send(&s,&p,1) && s.predata==padVoocWire(padVoocBits(59),false));
    assert(send(&s,&p,2) && s.phase==PadVoocRun && !s.code);
    p.leg[0].vsys=4100;
    assert(send(&s,&p,1) && s.predata==padVoocWire(padVoocBits(19),false));
    p.leg[0].vsys=0;
    assert(padVoocStep(&s,&p,0x41,2,kCode67W) && s.predata==padVoocWire(padVoocBits(22),true));
    for (unsigned high=0;high<2;high++) {
        PadSvoocInputs q=p;
        q.leg[0].vbus=q.leg[1].vbus=high ? 10500 : 7400;
        assert(send(&s,&q,1) && s.predata==padVoocWire(padVoocBits(high ? 125 : 0),false));
    }
    for (unsigned j=0;j<100;j++) assert(send(&s,&p,3) && s.code==(j<17 ? 10+3*j : 61));
    assert(send(&s,&p,1) && !s.changePolls && s.predata!=padVoocWire(127,false));
    bad=s;
    PadSvoocInputs warm=p;
    warm.tempDeciC=400;
    for (int j=0;j<5;j++) {
        assert(send(&bad,&warm,1) && bad.predata==padVoocWire(127,false));
        assert(bad.changePolls==j+1 && bad.code==61);
    }
    assert(send(&bad,&warm,1) && bad.predata!=padVoocWire(127,false) && bad.changePolls==5);
    assert(send(&bad,&warm,3) && !bad.changePolls && bad.code==30);
    assert(padVoocStep(&bad,&p,0x41,2,kCode67W) && bad.predata==padVoocWire(127,true));
    assert(send(&bad,&p,3) && !bad.changePolls && bad.code==33);
    for (unsigned i=0;i<2;i++) {
        PadSvoocInputs q=p;
        q.leg[i].dieDeciC=0; assert(padVoocCeiling(&q)==61);
        q.leg[i].dieDeciC=850; assert(padVoocCeiling(&q)==30);
        q.leg[i].dieDeciC=950; assert(!padVoocCeiling(&q));
        q=p; q.leg[1-i].ibus=1000;
        q.leg[i].ibus=4500; assert(padVoocCeiling(&q)==30);
        q.leg[i].ibus=4501; assert(!padVoocCeiling(&q));
        q=p; q.cellMv=4150; // 6 A input, about 12 A on the cell side.
        q.leg[i].vbat=4400; assert(padVoocCeiling(&q)==61);
        q.leg[i].vbat=4459; assert(padVoocCeiling(&q)==61);
        q.leg[i].vbat=4460; assert(padVoocCeiling(&q)==15);
        q.leg[i].vbat=4470; assert(padVoocCeiling(&q)==15);
        q.leg[i].vbat=4549; assert(padVoocCeiling(&q)==15);
        q.leg[i].vbat=4550; assert(!padVoocCeiling(&q));
        q=p; q.leg[i].vbat=q.cellMv+450; assert(padVoocCeiling(&q)==61);
        ++q.leg[i].vbat; assert(!padVoocCeiling(&q));
        q.leg[i].vbat=q.cellMv-450; assert(padVoocCeiling(&q)==61);
        --q.leg[i].vbat; assert(!padVoocCeiling(&q));
        q.cellMv=q.leg[1-i].vbat=3500;
        q.leg[i].vbat=3100; assert(padVoocCeiling(&q)==61);
        --q.leg[i].vbat; assert(!padVoocCeiling(&q));
        q=p; q.leg[i].vbus+=500; assert(padVoocCeiling(&q)==61);
        q.leg[i].vbus+=100; assert(padVoocCeiling(&q)==61);
        ++q.leg[i].vbus; assert(!padVoocCeiling(&q));
    }
    for (unsigned i=0;i<10;i++) {
        PadSvoocInputs q=p;
        switch (i) {
            case 0: q.wall=false; break;
            case 1: q.limitOk=false; break;
            case 2: q.fresh=false; break;
            case 3: q.dual=false; break;
            case 4: q.fault=true; break;
            case 5: q.tempDeciC=150; break;
            case 6: q.tempDeciC=450; break;
            case 7: q.cellMv=4455; q.leg[0].vbat=q.leg[1].vbat=4400; break;
            case 8: q.leg[1].ibus=3101; break;
            case 9: q.leg[1].vbus=11001; break;
        }
        PadSvoocState t=s;
        assert(!send(&t,&q,3) && t.phase==PadVoocGiveBack && !t.code && !send(&t,&p,3));
    }
    p.tempDeciC=381; assert(send(&s,&p,3) && s.code==30);
    assert(!padVoocStep(&s,&p,0x86,0x42,kCode67W));
    memset(&s,0,sizeof s);
    assert(send(&s,&p,4) && send(&s,&p,5) && send(&s,&p,7) && !send(&s,&p,7));
    memset(&s,0,sizeof s); assert(!send(&s,&p,3));
}
int main(void) { rpmh(); smem(); park(); ports(); charge(); return 0; }
"""


WCD = r"""
#include "PadWcdUsbss.h"
#include <cassert>
struct {
    bool lock=true, pumpOwned, audioOwned, altHpd, trained, phyAuxReady, wcdLastOri;
    uint8_t wcdR403, wcdR404;
} gDp;
bool locked,failAll,readback;
unsigned writes,failAt;
uint8_t regs[0x420];
void IOLockLock(bool) {assert(!locked); locked=true;}
void IOLockUnlock(bool) {assert(locked); locked=false;}
bool wcdReadReg(uint16_t reg,uint8_t &v) {
    assert(locked);
    v=regs[reg];
    if (readback) v^=reg==0x403 ? 7 : 3; // unrelated readback bits
    if (reg==0x404) readback=false;
    return true;
}
bool wcdWriteReg(uint16_t reg,uint8_t v) {
    assert(locked);
    if (++writes==failAt || failAll) return false;
    if (reg==0x404) assert((regs[0x403]&0x98)==0x80);
    if (reg==0x419) {assert((regs[0x403]&0x98)==0x98 && v==0x0d); readback=true;}
    regs[reg]=v;
    return true;
}
@ROUTE@
int main() {
    regs[0x403]=0x60;
    assert(!opd2404_wcd_route_dpdm(true) && !writes);
    assert(opd2404_wcd_usb_host() && regs[0x403]==0xf8 && regs[0x404]==0x14);
    regs[0x403]=0x07;
    assert(opd2404_wcd_route_dpdm(true) && gDp.pumpOwned && regs[0x404]==0x28);
    assert(opd2404_wcd_route_dpdm(false) && !gDp.pumpOwned);
    regs[0x403]=0; writes=0;
    assert(opd2404_wcd_route_dpdm(true) && writes==4 && regs[0x419]==0x0d);
    assert(gDp.pumpOwned && gDp.wcdR403==0x9f && gDp.wcdR404==0x2b && !opd2404_wcd_usb_host());
    assert(opd2404_wcd_route_dpdm(false) && !gDp.pumpOwned && regs[0x404]==0x14);
    for (failAt=1;failAt<=4;failAt++) {
        writes=0;
        assert(!opd2404_wcd_route_dpdm(true) && !gDp.pumpOwned && regs[0x404]==0x14);
    }
    failAt=0; failAll=true;
    assert(!opd2404_wcd_route_dpdm(true) && gDp.pumpOwned && !opd2404_wcd_usb_host());
    failAll=false;
    assert(opd2404_wcd_route_dpdm(false) && !gDp.pumpOwned && !locked);
}
"""


# Exercise the production GLINK decision and its command queue. The fake bus
# separates acknowledgements from measurements, including across a reconnect.
GLINK = r"""
#include "PadBattery.h"
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include <cassert>
constexpr unsigned kUsbSet=0x33, kUsbPropIcl=5, kBatterySet=0x31, kBattPropFv=8;
constexpr unsigned kBattPropPdConfig=25, kBattPropQcConfig=26, kBattPropChgEnable=24, kHvIdle=0, kMillisecondScale=1;
constexpr unsigned kBattPropFcc=10, kHvDropIcl=1, kHvWait9V=2, kHvActive9V=3, kHvFallback5V=4;
struct SetCmd { uint32_t op,id,value; };
struct Session {
    PadChargerState chg;
    SetCmd activeCmd, cmdQueue[16];
    uint8_t cmdHead,cmdTail;
    bool changed,cmdWaiting,otgOnline,otgInitPending,weSuspendedCharger,bypassActive,fastPollNeeded;
    uint32_t fastPollMs,attachPolls,hvWaitPolls;
    bool fccInitialized;
    @FIELDS@
};
unsigned generation=1, partner=0x202a0804;
int fastchgEnabled=1;
extern int opd2404_charge_limit_pct __attribute__((weak));
bool data, dp, live, available=true, identified, ready;
bool pdqcOk=true;
unsigned pdqcCalls;
bool opd2404_svooc_retry() {return true;}
uint64_t now=200;
uint64_t mach_absolute_time() {return now;}
void clock_interval_to_deadline(unsigned t,unsigned,uint64_t *d) {*d=now+t;}
void absolutetime_to_nanoseconds(uint64_t t,uint64_t *n) {*n=t*1000000;}
#define OPTIONAL __attribute__((weak))
OPTIONAL bool qcom_ucsi_connection(uint32_t *g,uint32_t *st);
OPTIONAL bool opd2404_usb_active();
OPTIONAL bool opd2404_usb_device_enumerated();
OPTIONAL bool opd2404_dp_is_active();
OPTIONAL bool opd2404_sc8547_eval_policy(int,int,uint8_t,uint32_t,uint32_t);
OPTIONAL void opd2404_sc8547_on_unplug(int,int);
OPTIONAL void opd2404_clamshell_reevaluate();
OPTIONAL bool opd2404_sc8547_set_pdqc_config();
extern int32_t opd2404_thermal_now[5] OPTIONAL;
bool opd2404_svooc_stopped(bool) {return !live;}
bool opd2404_svooc_available() {return available && !live;}
bool opd2404_svooc_update(const PadSvoocInputs *in,PadChargerState *out) {
    live=in && in->dual && in->wall && in->fresh && in->limitOk;
    if (out) out->voocIdentified = live && identified;
    ready=live && in->buckReady;
    if (ready) {out->mode=PadModeSupervooc; out->pumpIbusMa=3000; out->adapterRatedWatts=67;}
    return live;
}
@CONTROL@
int opd2404_charge_limit_pct=80;
OPTIONAL bool qcom_ucsi_connection(uint32_t *g,uint32_t *st) {*g=generation; *st=partner; return true;}
OPTIONAL bool opd2404_usb_active() {return true;}
OPTIONAL bool opd2404_usb_device_enumerated() {return data;}
OPTIONAL bool opd2404_dp_is_active() {return dp;}
OPTIONAL bool opd2404_sc8547_eval_policy(int,int,uint8_t,uint32_t,uint32_t) {return true;}
OPTIONAL bool opd2404_sc8547_set_pdqc_config() {++pdqcCalls; return !live && pdqcOk;}
static PadBatteryReading wall() {
    PadBatteryReading r{};
    r.valid=(1u<<FieldCount)-1;
    auto *v=r.value;
    v[Online]=v[Present]=v[Status]=1; v[Capacity]=5500;
    v[Temperature]=2500; v[Voltage]=3900000; v[UsbVoltage]=5000000;
    v[UsbLimit]=1000000; v[AdapterType]=2; v[BatteryVoltageMax]=4455000;
    return r;
}
static void prepare(Session &s, PadBatteryReading &r) {
    s.pollStart=now-100;
    assert(pumpControl(&s,r,false) && s.pumpAttempt && !live);
    assert(s.cmdTail==2 && s.cmdQueue[0].value==1000000 && s.cmdQueue[1].value==4455000);
    s.activeCmd=s.cmdQueue[0]; s.cmdHead=s.cmdTail;
    identified=false;
    pumpAck(&s,true);
}
static void request(Session &s, PadBatteryReading &r) {
    prepare(s,r);
    assert(pumpControl(&s,r,false) && live && !s.pumpIcl && s.cmdTail==2);
    identified=true;
    assert(pumpControl(&s,r,false) && live && s.pumpIcl && s.cmdTail==3);
    assert(s.pumpDeadline==now+1500 && s.fastPollMs==20);
    assert(s.cmdQueue[2].id==kUsbPropIcl && s.cmdQueue[2].value==0);
    live=false;
    s.activeCmd=s.cmdQueue[2]; s.cmdHead=s.cmdTail;
    r.value[UsbLimit]=0;
    assert(pumpControl(&s,r,false) && !live);
}
int main() {
    for (int mode=0;mode<9;mode++) {
        Session s{}; s.pollStart=100; auto r=wall();
        data=mode==0; dp=mode==1; available=mode!=2;
        if (mode==3) r.value[Capacity]=8000;
        if (mode==4) r.value[Temperature]=4500;
        if (mode==5) r.valid &= ~(1u<<AdapterType);
        if (mode==6) r.value[AdapterType]=17;
        if (mode==7) r.value[Current]=-13500001;
        assert(!pumpControl(&s,r,mode==8) && !s.cmdTail && !live);
    }
    // A higher user limit does not override the cell's own direct-charge cutoff.
    {
        Session s{}; s.pollStart=100; auto r=wall();
        opd2404_charge_limit_pct=100;
        r.value[Capacity]=9000;
        assert(!pumpControl(&s,r,false) && !s.pumpCandidate && !s.cmdTail);
        opd2404_charge_limit_pct=80;
    }
    // SET ACK, a lagging GET, a fresh GET before the 2s deadline, then
    // continued identification past that deadline. No change to the PHY timeout.
    for (int mode=0;mode<5;++mode) {
        Session s{}; auto r=wall(); prepare(s,r);
        const auto end=s.pumpDeadline;
        if (mode==0) r.valid &= ~(1u<<UsbLimit);
        if (mode==1) r.value[UsbLimit]=1500000;
        if (mode==2) r.valid &= ~(1u<<BatteryVoltageMax);
        if (mode==3) r.value[BatteryVoltageMax]=0;
        if (mode==4) r.value[BatteryVoltageMax]=4456000;
        now=end-100; s.pollStart=now-10;
        assert(pumpControl(&s,r,false) && !s.pumpPhyActive && !live && s.pumpAttempt);
        assert(s.pumpDeadline==end && s.fastPollMs==20 && s.cmdHead==s.cmdTail);
        r=wall(); now=end-1; s.pollStart=now-10;
        assert(pumpControl(&s,r,false) && s.pumpPhyActive && live);
        now=end+200; s.pollStart=now-10;
        assert(pumpControl(&s,r,false) && s.pumpPhyActive && live && !s.pumpIcl);
        identified=true;
        assert(pumpControl(&s,r,false) && s.pumpIcl && s.pumpDeadline==now+1500);
        pumpStop(&s); now=200;
    }
    for (int mode=0;mode<8;++mode) {
        Session s{}; auto r=wall(); prepare(s,r);
        if (mode==0) now=s.pumpDeadline;
        if (mode==1) { now=s.pumpDeadline; r.valid &= ~(1u<<UsbLimit); }
        if (mode==2) { now=s.pumpDeadline; r.valid &= ~(1u<<BatteryVoltageMax); }
        if (mode==3) r.value[UsbVoltage]=9000000;
        if (mode==4) ++s.chg.cmdErr;
        if (mode==5) ++s.chg.cmdTimeout;
        if (mode==6) ++generation;
        if (mode==7) s.prepareSleep=true;
        s.pollStart=now-10;
        pumpControl(&s,r,false);
        assert(s.pumpFailed && !s.pumpAttempt && !s.pumpPhyActive && !live && !s.retryAt);
        if (mode<=5) assert(s.chg.voocFault==PadVoocBuck);
        now=200;
    }
    // Losing the port while preparing must withdraw the queued hold/FV pair.
    for (unsigned consumed=0;consumed<2;consumed++) {
        Session s{}; s.pollStart=100; auto r=wall();
        assert(pumpControl(&s,r,false) && s.cmdTail==2);
        s.cmdHead=consumed;
        if (!consumed) pumpControl(&s,r,true);
        else { s.activeCmd=s.cmdQueue[0]; pumpAck(&s,false); }
        assert(s.cmdHead==s.cmdTail && !s.pumpAttempt && !live);
    }
    {
        Session t{}; t.pollStart=100; auto wallPd=wall();
        wallPd.value[AdapterType]=6; wallPd.value[AdapterSubtype]=2;
        wallPd.value[UsbVoltage]=9000000; wallPd.value[UsbMax]=3000000;
        assert(pumpControl(&t,wallPd,false) && t.cmdTail==2 && !t.pumpAttempt);
        assert(t.cmdQueue[1].id==kBattPropPdConfig && t.cmdQueue[1].value==5000);
        t.cmdHead=t.cmdTail; wallPd.value[UsbVoltage]=5000000;
        assert(pumpControl(&t,wallPd,false) && t.cmdQueue[2].value==2000000);
        t.activeCmd=t.cmdQueue[2]; pumpAck(&t,false);
        assert(!t.pumpAttempt && !live);
    }
    const PadVoocFault retryable[]={PadVoocTimeout,PadVoocArm};
    for (const auto fault : retryable) {
        Session t{}; auto r=wall();
        t.pumpGeneration=generation;
        for (unsigned retry=0;retry<3;++retry) {
            t.chg.voocFault=fault;
            t.pumpPhyActive=true;
            t.chg.voocSessionFrames=1;
            pumpStop(&t);
            if (retry==2) { assert(!t.retryAt && t.pumpFailed); break; }
            assert(t.retryAt==now+(1000u<<retry));
            now=t.retryAt-1; t.pollStart=now-1;
            assert(!pumpControl(&t,r,false) && t.pumpFailed);
            ++now;
            assert(pumpControl(&t,r,false) && t.pumpAttempt && !t.retryAt);
            assert(t.chg.voocRetries==retry+1);
            t.cmdHead=t.cmdTail;
        }
        now=200;
    }
    {
        Session t{};
        t.chg.voocFault=PadVoocProtection;
        t.pumpPhyActive=true;
        t.chg.voocSessionFrames=1;
        pumpStop(&t); assert(!t.retryAt);
        t.chg.voocFault=PadVoocArm; t.prepareSleep=t.pumpPhyActive=true;
        pumpStop(&t); assert(!t.retryAt);
    }
    // Silent PHY or absent dual-pump worker: resume ordinary PD/QC with
    // OVP and the 500mA readback. Never retry a silent probe on this cable.
    for (int mode=0;mode<6;mode++) {
        Session t{}; auto r=wall();
        const bool pd=!(mode&1);
        r.value[AdapterType]=pd ? 6 : 2;
        r.value[AdapterSubtype]=pd ? 0 : 4;
        t.classifyUntil=1;
        available=mode<2;
        if (available) {
            prepare(t,r);
            assert(pumpControl(&t,r,false) && live);
            t.chg.voocFault=PadVoocTimeout;
            pumpStop(&t);
            assert(!t.retryAt && !live && t.pumpFailed);
            now+=2500;
        }
        t.pollStart=now-10;
        assert(!pumpControl(&t,r,false) && !t.pumpAttempt);
        pdqcCalls=0; pdqcOk=mode<4;
        evaluateFastCharge(&t,r);
        assert(pdqcCalls==1);
        if (!pdqcOk) assert(t.chg.hvStage==kHvFallback5V);
        else {
            assert(t.chg.hvStage==kHvDropIcl);
            const auto &drop=t.cmdQueue[(t.cmdTail+15)&15];
            assert(drop.op==kUsbSet && drop.id==kUsbPropIcl && drop.value==500000);
            t.cmdHead=t.cmdTail; r.value[UsbLimit]=500000;
            assert(!pumpControl(&t,r,false));
            evaluateFastCharge(&t,r);
            assert(t.chg.hvStage==kHvWait9V);
            assert(t.cmdQueue[t.cmdHead].id==(pd?kBattPropPdConfig:kBattPropQcConfig));
            assert(t.cmdQueue[t.cmdHead].value==9000);
        }
        available=pdqcOk=true;
        now=200;
    }
    {
        Session t{}; t.pollStart=100; auto r=wall();
        r.value[AdapterSubtype]=4; r.value[UsbVoltage]=9000000;
        assert(pumpControl(&t,r,false) && !t.pumpAttempt && t.cmdTail==2);
        assert(t.cmdQueue[0].id==kUsbPropIcl && t.cmdQueue[0].value==500000);
        assert(t.cmdQueue[1].id==kBattPropQcConfig && t.cmdQueue[1].value==5000);
        assert(t.chg.qcRequestedMv==5000);
        t.cmdHead=t.cmdTail; r.value[UsbVoltage]=5000000; r.value[UsbLimit]=500000;
        assert(pumpControl(&t,r,false) && t.pumpAttempt && !live);
        t.activeCmd=t.cmdQueue[2]; t.cmdHead=t.cmdTail; pumpAck(&t,true);
        assert(pumpControl(&t,r,false) && live);
        pumpStop(&t);
    }
    // Classification timer expired, still waiting for the first valid ICL.
    // Only after a failed probe or outside the direct-charge range may QC/PD start.
    for (int mode=0;mode<3;mode++) {
        Session t{}; auto r=wall();
        t.classifyUntil=1; t.pollStart=100; t.attachPolls=2;
        r.value[AdapterType]=mode==2 ? 6 : 2;
        r.value[AdapterSubtype]=mode==1 ? 4 : 0;
        r.valid &= ~(1u<<UsbLimit);
        assert(!pumpControl(&t,r,false) && t.pumpCandidate);
        evaluateFastCharge(&t,r);
        assert(!t.chg.qcDetectSent && t.chg.hvStage==kHvIdle);
        t.cmdHead=t.cmdTail; r.valid |= 1u<<UsbLimit; r.value[UsbLimit]=500000;
        if (mode==2) r.value[Temperature]=1400;
        else t.pumpFailed=true;
        assert(!pumpControl(&t,r,false));
        evaluateFastCharge(&t,r);
        if (!mode) assert(t.chg.qcDetectSent);
        else {
            assert(t.chg.hvStage==kHvDropIcl);
            t.cmdHead=t.cmdTail;
            evaluateFastCharge(&t,r);
            assert(t.chg.hvStage==kHvWait9V && t.cmdQueue[t.cmdHead].value==9000);
        }
    }
    for (int mode=0;mode<6;mode++) {
        Session s{}; auto r=wall(); request(s,r);
        pumpAck(&s,mode!=0);
        if (mode==1) r.value[BatteryVoltageMax]=4456000;
        if (mode==2) r.valid &= ~(1u<<BatteryVoltageMax);
        if (mode==3) generation++;
        if (mode==4) s.chg.cmdErr++;
        if (mode==5) r.value[Temperature]=4500;
        pumpControl(&s,r,false);
        assert(!live && s.pumpFailed && !s.pumpAttempt);
    }
    for (int mode=0;mode<5;mode++) {
        Session t{}; auto r=wall(); request(t,r); pumpAck(&t,true);
        if (mode==0) r.value[UsbLimit]=500000;
        if (mode==1) r.value[UsbCurrent]=200000;
        if (mode==2) r.value[UsbCurrent]=-5001;
        if (mode==3) r.value[UsbCurrent]=5001;
        if (mode==4) r.valid &= ~(1u<<UsbCurrent);
        now=t.pumpDeadline-1; t.pollStart=now-1;
        assert(pumpControl(&t,r,false) && live && !ready && t.fastPollMs==20 && t.pumpAttempt);
        ++now;
        pumpControl(&t,r,false);
        assert(!live && t.pumpFailed && !t.pumpAttempt && t.chg.voocFault==PadVoocBuck);
        now=200;
    }
    Session s{}; auto r=wall(); request(s,r); pumpAck(&s,true);
    r.value[UsbCurrent]=200000;
    assert(pumpControl(&s,r,false) && live && !ready && s.pumpAttempt && s.fastPollMs==20);
    now+=20; r.value[UsbCurrent]=500;
    assert(pumpControl(&s,r,false) && ready && s.chg.mode==9 && s.chg.adapterRatedWatts==67);
    for (int ua=-5000;ua<=5000;ua+=10000) {
        r.value[UsbCurrent]=ua;
        assert(pumpControl(&s,r,false) && ready && s.fastPollMs==80);
    }
    s.prepareSleep=true; r.value[UsbVoltage]=8300000;
    assert(pumpControl(&s,r,false) && !live && !s.sleepSafe && s.cmdTail==4);
    assert(s.cmdQueue[3].id==kBattPropQcConfig && s.cmdQueue[3].value==5000);
    s.cmdHead=s.cmdTail;
    r.value[UsbVoltage]=5000000;
    assert(pumpControl(&s,r,false) && !s.sleepSafe && s.cmdQueue[4].value==500000);
    s.activeCmd=s.cmdQueue[4]; s.cmdHead=s.cmdTail; pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && !s.sleepSafe);
    s.cmdHead=s.cmdTail; r.value[UsbLimit]=500000;
    assert(pumpControl(&s,r,false) && s.sleepSafe && !s.pumpIcl);
    s={}; r=wall(); request(s,r); pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && live);
    assert(pumpControl(&s,r,true) && !live);
    r.value[UsbVoltage]=r.value[Online]=0;
    s.activeCmd=s.cmdQueue[3]; s.cmdHead=s.cmdTail; pumpAck(&s,true);
    pumpControl(&s,r,false);
    assert(!s.recovering && !s.pumpIcl);
    s={}; r=wall(); request(s,r); pumpAck(&s,true);
    assert(pumpControl(&s,r,false) && live);
    r.value[Capacity]=8000; r.value[ChargerEnabled]=1;
    assert(pumpControl(&s,r,false) && !live && s.weSuspendedCharger);
    assert(s.cmdQueue[3].id==kBattPropChgEnable && !s.cmdQueue[3].value);
    s.cmdHead=s.cmdTail; r.value[Online]=r.value[UsbVoltage]=0;
    assert(pumpControl(&s,r,true) && s.cmdQueue[4].value==500000);
    s.activeCmd=s.cmdQueue[4];s.cmdHead=s.cmdTail;pumpAck(&s,true);
    pumpControl(&s,r,true);
    assert(!s.pumpIcl && !s.recovering);
    s={}; r=wall(); r.value[UsbLimit]=0; s.pollStart=100;
    assert(pumpControl(&s,r,false) && s.recovering && s.cmdQueue[0].value==500000);
    // 纯 PD 9V 不强制打回 5V 盲试 VOOC
    s={}; r=wall(); s.pollStart=100;
    r.value[AdapterType]=6; r.value[AdapterSubtype]=0; r.value[UsbVoltage]=9000000; r.value[UsbMax]=3000000;
    assert(!pumpControl(&s,r,false) && s.pumpFailed && !s.cmdTail);
    evaluateFastCharge(&s,r);
    assert(s.chg.hvStage==kHvActive9V && !s.chg.pdRequestedMv);
    for (unsigned i=s.cmdHead;i<s.cmdTail;i++) assert(s.cmdQueue[i].id!=kBattPropPdConfig);
    // Taper and out-of-window voltage still request 5V.
    for (int mode=0;mode<2;++mode) {
        Session t{}; t.pollStart=100; auto p=r;
        if (mode==0) p.value[Voltage]=4421000;
        else p.value[UsbVoltage]=10010000;
        assert(!pumpControl(&t,p,false));
        evaluateFastCharge(&t,p);
        assert(t.chg.pdRequestedMv==5000);
    }
    // 外部 iclZero + 9V（安全窗 <=9600mV）不锁死 ICL=0（0.1W）
    s={}; r=wall(); s.pollStart=100;
    r.value[AdapterType]=6; r.value[AdapterSubtype]=0; r.value[UsbVoltage]=9000000; r.value[UsbLimit]=0;
    assert(pumpControl(&s,r,false) && s.recovering && s.recoverFromExternalIclZero);
    assert(s.cmdTail==1 && s.cmdQueue[0].id==kUsbPropIcl && s.cmdQueue[0].value==500000);
    // evaluateFastCharge 对 hwIcl==0 主动补发 ICL，并对 ChargerEnabled==0 自动恢复一次
    s={}; r=wall(); s.pollStart=100; s.pumpFailed=true; s.chg.appliedIclUa=2000000;
    r.value[AdapterType]=6; r.value[UsbVoltage]=9000000; r.value[UsbLimit]=0; r.value[UsbMax]=2000000;
    r.value[ChargerEnabled]=0;
    evaluateFastCharge(&s,r);
    bool sawChgEn=false, sawIcl=false;
    for (unsigned i=s.cmdHead; i<s.cmdTail; ++i) {
        if (s.cmdQueue[i].id==kBattPropChgEnable && s.cmdQueue[i].value==1u) sawChgEn=true;
        if (s.cmdQueue[i].id==kUsbPropIcl && s.cmdQueue[i].value>0u) sawIcl=true;
    }
    assert(sawChgEn && sawIcl);
}
"""


PHY = r"""
#include "PadSvoocProto.h"
#include "PadBattery.h"
#include "PadWcdUsbss.h"
#include <cassert>
constexpr unsigned kIOPMDriverAssertionCPUBit=1,kIOPMDriverAssertionLevelOn=255,kMillisecondScale=1;
bool asserted,held,routed,data;
unsigned now,generation,failedLeg=2;
unsigned tears,busReads,dischargeAt,liveReads;
uint8_t failPair,stuckSwitch;
bool stuckUcp;
uint8_t regs[2][256];
struct IOService {
    static IOService *getPMRootDomain() {static IOService root;return &root;}
    unsigned createPMAssertion(int,int,IOService *,const char *) {asserted=true;return 1;}
    void releasePMAssertion(unsigned) {asserted=false;}
};
void opd2404_cpuidle_latency_hold(uint32_t latency) {assert(latency<=44);held=true;}
void opd2404_cpuidle_latency_release() {held=false;}
bool opd2404_wcd_route_dpdm(bool on) {routed=on;return true;}
bool opd2404_wcd_pump_owned() {return routed;}
bool applyPdqcLocked() {return !routed;}
void adc(unsigned leg,unsigned addr,unsigned raw) {
    regs[leg][addr]=raw>>8; regs[leg][addr+1]=raw&255;
}
void IOSleep(unsigned t) {
    now+=t;
    if (dischargeAt && now>=dischargeAt) {
        assert(!routed);
        adc(0,0x15,1334); adc(1,0x15,1334);
    }
}
uint64_t mach_absolute_time() {return now;}
void clock_interval_to_deadline(unsigned t,unsigned,uint64_t *d) {*d=now+t;}
bool scReadReg(unsigned i,uint8_t reg,uint8_t &v) {
    v=regs[i][reg];
    if (reg==0x0d || reg==0x0e) ++liveReads;
    // Other switch bits can change, but a stuck enable bit must still fail.
    if (reg==7 || reg==0x2b) v ^= (reg==stuckSwitch ? 0x80 : 0x10);
    if (reg==5 && stuckUcp) v |= 0x80;
    if (reg==0x0f) {assert(now>=25 && regs[i][0x11]==0x80); regs[i][reg]=0;}
    return i!=failedLeg;
}
bool scWriteReg(unsigned i,uint8_t reg,uint8_t v) {
    if (i==failedLeg) return false;
    if (reg==8) assert((v&0x1f)==0x0c);
    if (reg==0x0d) {assert(v==0x70); v=0x78;} // live comparator bits
    if (reg==7 && (v&128))
        assert(held && routed && asserted && !data && regs[i][0]==0x2e &&
               regs[i][5]==0x9b && regs[i][8]==0x0c && regs[i][9]==0x13 &&
               regs[i][0x11]==0x80 && !regs[i][0x0f]);
    regs[i][reg]=v;
    return true;
}
bool scReadWord(unsigned i,uint8_t reg,uint16_t &w) {
    if (reg==failPair) return false;
    if (reg==0x0d || reg==0x0e) ++liveReads;
    w=regs[i][reg]|(regs[i][reg+1]<<8);
    if (reg==0x15) {
        ++busReads;
        if (tears) {--tears; ++regs[i][reg]; regs[i][reg+1]=0;}
    }
    return i!=failedLeg;
}
bool scWriteWord(uint8_t reg,uint16_t w) {
    return scWriteReg(0,reg,uint8_t(w)) && scWriteReg(0,reg+1,uint8_t(w>>8));
}
void phyInterruptEnable(bool) {}
extern int opd2404_charge_limit_pct __attribute__((weak));
#define OPTIONAL __attribute__((weak))
OPTIONAL bool opd2404_usb_active();
OPTIONAL bool opd2404_usb_device_enumerated();
OPTIONAL bool opd2404_dp_is_active();
OPTIONAL bool qcom_ucsi_connection(uint32_t *,uint32_t *);
OPTIONAL bool qcom_ucsi_power_source();
void IOLockLock(bool lock) {assert(lock);}
void IOLockUnlock(bool lock) {assert(lock);}
void IOLockWakeup(bool lock,bool *,bool) {assert(lock);}
struct Sim {
    bool lock=true, ready=true, present[2]={true,true};
    uint8_t reg04[2]={}, reg07[2]={}, reg2b[2]={};
    uint32_t activePowerMw=0, activeSessionPeakMw=0, peakPowerMw=0;
    @STATE@
} gSc;
@DRIVER@
int opd2404_charge_limit_pct=80;
bool opd2404_usb_active() {return true;}
bool opd2404_usb_device_enumerated() {return data;}
bool opd2404_dp_is_active() {return false;}
bool qcom_ucsi_power_source() {return false;}
bool qcom_ucsi_connection(uint32_t *gen,uint32_t *st) {*gen=generation; *st=0x202a0804; return true;}
bool tick(unsigned cmd) {
    regs[0][0x2e]=0x80|(cmd<<1);
    regs[0][0x2f]=cmd ? 2 : 0;
    if (!serviceLocked()) {giveBackLocked();return false;}
    return true;
}
void prepare() {
    assert(!asserted && !held && !routed);
    failedLeg=2; dischargeAt=now=liveReads=busReads=0;
    data=false; gSc=Sim{}; memset(regs,0,sizeof regs);
    for (unsigned j=0;j<2;j++) {
        adc(j,0x15,1334); adc(j,0x1b,3200); adc(j,0x1f,0); adc(j,0x19,3280);
        regs[j][8]=0x0c; regs[j][0x0e]=0xd8; regs[j][0x0f]=0x40;
        gSc.lastR0f[j]=0x80;
    }
    gSc.input.wall=gSc.input.fresh=gSc.input.limitOk=gSc.input.dual=true;
    gSc.input.soc=50; gSc.input.tempDeciC=250; gSc.input.cellMv=4000;
    gSc.gaugeUntil=900; gSc.workerStarted=true;
}
PadChargerState poll() {
    PadChargerState state{};
    const auto input=gSc.input;
    assert(opd2404_svooc_update(&input,&state));
    return state;
}
void identify() {
    assert(tick(4) && tick(5) && tick(2) && tick(12) && tick(12));
    for (unsigned j=0;j<5;j++) {
        regs[0][0x2e]=0x80 | ((j==4 ? 2 : 0)<<1);
        regs[0][0x2f]=2;
        assert(serviceLocked());
    }
    assert(gSc.phy.checked && tick(13));
    for (int j=0;j<6;j++) assert(tick(1+j/2));
    assert(tick(4) && !gSc.phy.allowed && !gSc.pumps);
    assert(gSc.phy.declined && gSc.rxUntil == gSc.identifyUntil);
}
void askDeadlines() {
    prepare(); assert(beginLocked() && tick(4));
    assert(!gSc.phy.declined && gSc.rxUntil==now+kScFrameTimeoutMs);
    now=gSc.rxUntil;
    assert(!tick(4) && gSc.fault==PadVoocTimeout);

    prepare(); assert(beginLocked()); identify();
    const auto end=gSc.identifyUntil;
    for (unsigned i=0;i<10;++i) {
        now+=100;
        if (i==5) gSc.input.buckReady=true;
        assert(poll().voocIdentified && tick(0) && gSc.rxUntil==end);
    }
    assert(tick(4) && gSc.phy.allowed && !gSc.phy.declined && gSc.rxUntil==now+650);
    now+=650;
    assert(!tick(2) && gSc.fault==PadVoocTimeout);

    prepare(); assert(beginLocked()); identify();
    for (int i=0;i<9;++i) {
        now+=400;
        assert(poll().voocIdentified && tick(4) && gSc.rxUntil==end);
    }
    now=end;
    assert(!tick(4) && gSc.fault==PadVoocTimeout && !gSc.pumps);
    prepare(); assert(beginLocked()); identify();
    now=gSc.gaugeUntil;
    assert(!tick(0) && gSc.fault==PadVoocGauge);
}
void startMaster(unsigned busRaw) {
    identify();
    gSc.input.buckReady=true;
    assert(tick(4) && gSc.phy.allowed && regs[0][0x31]==2 && regs[0][0x32]==0x20);
    assert(tick(2) && !gSc.pumps);
    adc(0,0x15,busRaw); adc(1,0x15,busRaw);
    regs[0][0x0f]=regs[1][0x0f]=0x40;
    regs[0][9]=regs[1][9]=0;
    assert(tick(2) && gSc.pumps && !gSc.slavePumps && regs[0][7]==kScMasterOn && regs[1][7]==kScSlaveOff);
    assert(gSc.reg07[0]==kScMasterOn && !regs[0][0x0f] && regs[1][0x0f]==0x40);
    for (int n=0;n<20;n++) assert(tick(3) && gSc.phy.code==kScStartCode);
    assert(!gSc.masterConfirmed && poll().mode!=PadModeSupervooc && padVoocAdapter67(gSc.phy.model));
    regs[0][6]=4;
}
void ramp() {
    assert(gSc.masterConfirmed && gSc.slaveConfirmed && gSc.phy.code<=kScSingleCode);
    for (unsigned i=0;i<20 && gSc.phy.code<61;++i) {
        const unsigned before=gSc.phy.code;
        now+=40;
        assert(tick(1) && gSc.phy.predata==padVoocWire(127,false));
        assert(tick(3) && gSc.phy.code>before && gSc.phy.code<=before+3);
        const unsigned next=gSc.phy.code;
        assert(tick(3) && gSc.phy.code==next);
        assert(poll().mode==PadModeSupervooc);
    }
    assert(gSc.phy.code==61 && poll().adapterRatedWatts==67);
}
void masterOnlyVbat() {
    prepare();
    adc(0,0x1b,3310); adc(1,0x1b,5); // Only the master has remote VBATSNS.
    adc(0,0x15,1319); adc(1,0x15,1323);
    adc(0,0x13,10); adc(1,0x13,10);
    assert(beginLocked() && gSc.armStep==12 && routed);
    assert(gSc.input.leg[0].vbat==4138 && gSc.input.leg[1].vbat==7);
    startMaster(2247); // 8426 mV
    adc(0,0x13,800); // 1500 mA
    adc(1,0x15,2193); now+=40; // 8223 mV, below the 8226 mV start threshold
    assert(tick(3) && gSc.input.leg[0].ibus>1400 && !gSc.slavePumps);
    adc(1,0x15,2194); now+=40;
    assert(tick(3) && gSc.slavePumps && regs[1][7]==kScSlaveOn);
    regs[0][6]=regs[1][6]=4;
    adc(0,0x13,1600); adc(1,0x13,1600); adc(1,0x15,2247);
    for (int n=0;n<2;n++) {
        now=gSc.feedAt;
        assert(tick(3) && gSc.session && gSc.pumps && gSc.slavePumps && !gSc.slaveSettleUntil);
        if (!n) ramp();
        assert(gSc.phy.phase==PadVoocRun && gSc.phy.code==61 && gSc.fault==PadVoocOk);
    }
    adc(1,0x15,2180); now+=40; // 8175 mV, just below the 8176 mV running threshold
    assert(!tick(3) && gSc.fault==PadVoocProtection && !gSc.pumps && !gSc.slavePumps);
}
void closedLoop() {
    prepare(); assert(beginLocked()); startMaster(2174);
    // Synthetic load follows the previous request. Each new ADC sample
    // permits one increase, even when several cmd3 frames arrive together.
    for (unsigned i=0;i<18;i++) {
        const unsigned before=gSc.phy.code;
        const unsigned raw=before*100u*1000u/1875u;
        adc(0,0x13,gSc.slavePumps ? raw/2 : raw);
        adc(1,0x13,gSc.slavePumps ? raw/2 : 0);
        regs[1][6]=gSc.slavePumps ? 4 : 0;
        now+=40;
        assert(tick(1) && gSc.masterConfirmed);
        if (before<61) assert(gSc.phy.predata==padVoocWire(127,false));
        assert(tick(3) && gSc.phy.code==(before>=58 ? 61 : before+3));
        assert(gSc.phy.code<=30 || gSc.slaveConfirmed);
        auto state=poll();
        assert(state.mode==PadModeSupervooc && state.adapterRatedWatts==67);
        assert(state.voocSessionFrames>0 && state.pumpPowerMw==gSc.activePowerMw);
    }
    assert(gSc.phy.code==61 && gSc.masterConfirmed && gSc.slaveConfirmed);
    adc(0,0x15,2800); adc(1,0x15,2800); now+=40;
    assert(tick(1) && poll().pumpPowerMw==64029); // 10500 mV * 6098 mA, synthetic
    auto last=poll();
    // Derate between ADC samples, with no cmd3 from the adapter.
    gSc.input.tempDeciC=400;
    assert(tick(1) && gSc.phy.predata==padVoocWire(127,false) && gSc.derateUntil==now+100);
    now+=99;
    assert(tick(1) && tick(3) && gSc.phy.code==30);
    now+=1;
    assert(!tick(0) && gSc.fault==PadVoocProtection && !gSc.pumps);
    assert(!gSc.masterConfirmed && !gSc.slaveConfirmed && !gSc.rampReady);
    assert(!opd2404_svooc_update(nullptr,&last) && !last.mode && !last.pumpPowerMw && !last.adapterRatedWatts);

    prepare(); assert(beginLocked()); startMaster(2174);
    gSc.input.buckReady=false;
    assert(!tick(0) && gSc.fault==PadVoocBuck);
    prepare(); assert(beginLocked()); startMaster(2174);
    failPair=0x1f; now+=40;
    assert(!tick(3) && gSc.fault==PadVoocProtection && !gSc.pumps && !gSc.session);
    failPair=0;
    prepare(); assert(beginLocked()); startMaster(2174);
    regs[0][7]=0x84; now+=40;
    assert(!tick(3) && gSc.fault==PadVoocProtection && !gSc.pumps);
    prepare(); assert(beginLocked()); startMaster(2174);
    adc(0,0x13,500); stuckUcp=true; now+=40;
    assert(!tick(3) && gSc.fault==PadVoocIo && !gSc.pumps && !gSc.masterConfirmed);
    stuckUcp=false;
}
int main() {
    PadPumpAdc sample{};
    adc(0,0x15,1023);
    tears=1;
    assert(sampleLeg(0,sample) && sample.vbus==3840 && busReads==2);
    tears=3; busReads=0;
    assert(!sampleLeg(0,sample) && !tears && busReads==3);
    adc(0,0x15,0xf400); adc(0,0x1f,0xfe3c);
    assert(sampleLeg(0,sample) && sample.vbus==3840 && sample.dieDeciC==300);
    adc(0,0x1f,0xff01);
    assert(sampleLeg(0,sample) && sample.dieDeciC==1285);
    failPair=0x1f; assert(!sampleLeg(0,sample));
    failPair=0x13; assert(!sampleLeg(0,sample));
    failPair=0x15; assert(!sampleLeg(0,sample));
    failPair=0x1b; assert(!sampleLeg(0,sample));
    failPair=0;
    adc(0,0x19,3280);
    assert(sampleLeg(0,sample) && sample.vsys==4100);
    failPair=0x19; assert(sampleLeg(0,sample) && sample.vsys==0); failPair=0;
    prepare(); stuckSwitch=7;
    assert(!beginLocked() && gSc.armStep==3 && gSc.fault==PadVoocArm);
    stuckSwitch=0; giveBackLocked();
    assert(opd2404_svooc_retry() && !gSc.giveBack && !opd2404_svooc_retry());
    prepare(); stuckSwitch=0x2b;
    assert(!beginLocked() && gSc.armStep==10 && gSc.fault==PadVoocArm);
    stuckSwitch=0; giveBackLocked();
    prepare(); adc(1,0x15,2400); dischargeAt=75;
    assert(beginLocked() && now==75 && busReads==6 && gSc.armStep==12);
    giveBackLocked();
    prepare(); adc(0,0x15,1493); // 5598 mV after the last resample
    assert(beginLocked() && now==175 && busReads==14);
    giveBackLocked();
    prepare(); adc(1,0x15,1494); // 5602 mV
    assert(!beginLocked() && now==175 && !routed && gSc.armStep==7 && gSc.fault==PadVoocProtection);
    giveBackLocked();
    assert(!opd2404_svooc_retry() && gSc.giveBack);
    askDeadlines();
    closedLoop();
    masterOnlyVbat();
    for (unsigned i=0;i<19;i++) {
        prepare();
        assert(beginLocked() && !gSc.pumps && asserted && held && routed);
        assert(now==25 && busReads==2 && !gSc.slavePumps && regs[1][0x3c]==0x40);
        assert(gSc.armStep==12 && gSc.reg04[0]==0x50 && gSc.reg04[1]==0x50 && gSc.reg2b[0]==0x81);
        assert(!gSc.lastR0f[0] && !gSc.lastR0f[1] && !liveReads);
        for (const auto &r : regs)
            assert(r[4]==0x50 && r[5]==0x9b && r[8]==0x0c && r[0x0d]==0x78 &&
                   r[0x0e]==0xd8 && !r[0x0f] && r[0x11]==0x80);
        if (i == 11) {
            adc(0,0x15,2400); adc(1,0x15,2400); now+=25;
            assert(!tick(4) && gSc.fault==PadVoocProtection && !gSc.pumps);
            continue;
        }
        startMaster(2174);
        regs[0][9]=0x03; // only the watchdog setting matters while running
        adc(0,0x13,320); now+=40;
        assert(tick(3) && !gSc.ucpArmed[0] && !gSc.slavePumps);
        adc(0,0x13,321); now+=40;
        assert(tick(3) && gSc.ucpArmed[0] && regs[0][5]==0x1b && regs[0][8]==0xec && !gSc.slavePumps);
        assert(regs[1][0x0f]==0x40);
        adc(1,0x15,2120); // 7950 mV = 2 * VBAT - 50 mV
        adc(0,0x13,800); now+=40;
        assert(tick(3) && gSc.slavePumps && regs[1][7]==kScSlaveOn && !gSc.ucpArmed[1]);
        assert(gSc.reg07[1]==kScSlaveOn && !regs[1][0x0f] && gSc.slaveSettleUntil==now+250);
        assert(!gSc.slaveConfirmed && gSc.phy.code<=kScSingleCode);
        adc(1,0x15,2174);
        adc(0,0x13,1600); adc(1,0x13,1600); now+=85;
        regs[1][0x06]=4;
        if (i == 10) {
            regs[0][0x06]=0;
            assert(!tick(3) && gSc.fault==PadVoocProtection && !gSc.pumps);
            continue;
        }
        regs[0][0x06]=4;
        if (i==17 || i==18) {
            const auto deadline=gSc.slaveSettleUntil;
            if (i==17) regs[1][0x06]=0;
            else adc(1,0x13,400);
            assert(now<deadline && tick(3) && gSc.slavePumps && gSc.slaveSettleUntil==deadline);
            now=gSc.feedAt;
            assert(now>=deadline);
            if (i==18) {
                assert(!tick(3) && gSc.fault==PadVoocProtection && !gSc.slaveSettleUntil);
                continue;
            }
            regs[1][0x06]=4;
        }
        assert(tick(3) && gSc.activePowerMw>48000 && gSc.feedAt>now && !gSc.slaveSettleUntil);
        ramp();
        assert(gSc.pumps && gSc.slavePumps && gSc.phy.code==61 && !liveReads);
        assert(regs[0][9]==kScWatchdog && regs[1][9]==kScWatchdog);
        assert(gSc.ucpArmed[1] && regs[1][5]==0x1b && regs[1][8]==0xec);
        assert(tick(1) && gSc.phy.predata==padVoocWire(padVoocBits(19),false));
        now+=45;
        switch (i) {
            case 0: adc(1,0x1f,170); assert(tick(3) && gSc.phy.code==30);
                    now+=41; adc(1,0x1f,190); break;
            case 1: adc(0,0x13,2401); adc(1,0x13,0); break;
            case 2: data=true; break;
            case 3: ++generation; break;
            case 4: now+=651; break;
            case 5: gSc.input.soc=80; break;
            case 6: regs[1][9]=0; break;
            case 7: failedLeg=0; break;
            case 8: regs[0][0x0f]=0x40; break;
            case 9: adc(1,0x1f,170); assert(tick(0)); now+=101; break;
            case 12: gSc.input.tempDeciC=400; assert(tick(3) && gSc.phy.code==30); now+=101; break;
            case 13:
                adc(0,0x13,250); adc(1,0x13,250);
                for (int n=1;n<=3;n++) {
                    assert(tick(0) && gSc.slavePumps && gSc.slaveLowStreak==n);
                    assert(tick(1) && gSc.slaveLowStreak==n);
                    now+=40;
                }
                assert(tick(0) && gSc.pumps && !gSc.slavePumps && !gSc.ucpArmed[1] && regs[1][7]==kScSlaveOff);
                assert(gSc.reg07[1]==kScSlaveOff && !gSc.slaveSettleUntil && !gSc.slaveConfirmed);
                adc(0,0x13,800); adc(1,0x13,0); now+=40;
                assert(tick(0) && gSc.slavePumps && !gSc.ucpArmed[1]);
                assert(gSc.slaveSettleUntil==now+250 && regs[1][8]==0x0c);
                data=true; break;
            case 14: regs[1][6]=0; now+=160; break;
            case 15: adc(1,0x13,400); now+=160; break;
            case 16: adc(1,0x15,2090); adc(0,0x15,2107); break;
            case 17: regs[1][0x0f]=0x08; break;
        }
        assert(!tick(0) && !gSc.pumps && !gSc.session && !routed && !asserted && !held);
        assert(!(regs[1][7]&128) && gSc.giveBack);
        assert(!gSc.slavePumps && !gSc.ucpArmed[0] && !gSc.ucpArmed[1] && !gSc.slaveLowStreak);
        assert(!gSc.slaveSettleUntil);
        if (i==4) assert(gSc.fault==PadVoocTimeout && opd2404_svooc_retry() && !gSc.giveBack);
        if (i==8) assert(gSc.lastR0f[0]==0x40 && gSc.fault==PadVoocProtection);
        if (i==17) assert(gSc.lastR0f[1]==0x08 && gSc.fault==PadVoocProtection);
        if (i==7) assert(gSc.stopFailed && regs[0][9]==0x13);
        else assert(!(regs[0][7]&128) && !gSc.stopFailed);
    }
}
"""


class PowerSleepTest(unittest.TestCase):
    def compile_run(self, compiler, standard, suffix, source=HOST):
        if not shutil.which(compiler):
            self.skipTest(f"missing {compiler}")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / ("host" + suffix)
            exe = Path(tmp) / "host.exe"
            src.write_text(source, encoding="utf-8")
            subprocess.run([compiler, "-std=" + standard, "-Wall", "-Wextra", "-Werror",
                            "-I", str(ROOT / "package"), str(src), "-o", str(exe)],
                           check=True, cwd=tmp)
            subprocess.run([str(exe)], check=True, cwd=tmp, timeout=10)

    def test_headers_c11(self):
        self.compile_run(os.environ.get("CC", "cc"), "c11", ".c")

    def test_headers_cpp17(self):
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp")

    def test_wcd_route_and_rollback(self):
        driver = (ROOT / "package/PadDp.cpp").read_text(encoding="utf-8")
        route = driver[driver.index("static bool wcdRouteDpdm("):driver.index("bool opd2404_wcd_usbss_set_audio(")]
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp", WCD.replace("@ROUTE@", route))

    def test_dual_pump_worker(self):
        driver = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf-8")
        state = driver[driver.index("bool workerStarted"):driver.index("bool present[2]")]
        state += driver[driver.index("bool masterConfirmed"):driver.index("uint32_t activeSessionPeakMw")]
        state = state.replace("IOPMDriverAssertionID", "unsigned")
        control = driver[driver.index("bool portClear()"):driver.index("void phyWorker(")]
        control += driver[driver.index('extern "C" bool opd2404_svooc_update('):
                          driver.index('extern "C" bool opd2404_svooc_available(')]
        code = PHY.replace("@STATE@", state).replace("@DRIVER@", control)
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp", code)

    def test_glink_handoff(self):
        driver = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        control = driver[driver.index("void resetFastChargeSession("):driver.index("void otgAck(")]
        fields = driver[driver.index("bool pumpIcl,"):driver.index("pumpErrors, pumpGeneration;")
                        + len("pumpErrors, pumpGeneration;")]
        code = GLINK.replace("@FIELDS@", fields).replace("@CONTROL@", control)
        self.compile_run(os.environ.get("CXX", "c++"), "c++17", ".cpp", code)

    def test_sleep_patches(self):
        for rel in ("xnu/opd2404-platform-sleep.patch", "armcpu/opd2404-spi-ipi-routes.patch"):
            patch = ROOT / "patches" / rel
            with tempfile.TemporaryDirectory() as tmp:
                stats = subprocess.check_output(["git", "apply", "--numstat", str(patch)], cwd=tmp)
                self.assertRegex(stats, rb"\d+\s+\d+\s+\S+")
            added = "\n".join(line[1:] for line in patch.read_text(encoding="utf-8").splitlines()
                              if line.startswith("+") and not line.startswith("+++"))
            if rel.startswith("xnu"):
                self.assertRegex(added, r"arm64_platform_sleep_hook\s*!=\s*NULL")
                self.assertIn("opd2404_sleep_ready", added)
                self.assertIn("opd2404-no-sleep", added)
                self.assertRegex(added, r"uint32_t\s+platformSleep\s*=\s*0")
                self.assertIn("hasPlatformSleep && platformSleep != 0 && noSleep == 0", added)
                self.assertIn("cpu_reset_handler = (uintptr_t)start_cpu_paddr", added)
                self.assertRegex(added, r"gSleepDisabledFlag\s*=\s*0")
            else:
                self.assertIn("opd2404_sleep_can_wait", added)
                self.assertIn("should_wake", added)
        board = (ROOT / "board.toml").read_text(encoding="utf-8")
        self.assertRegex(board, re.compile(r"^\s*sleep-disabled\s*=\s*1\b", re.M))

    def test_storage_and_battery_contracts(self):
        ufs = (ROOT / "package/PadUfsSleepPark.inc").read_text(encoding="utf-8")
        self.assertNotRegex(ufs, r"hostWrite\s*\(\s*0x18\b")
        for token in ("padSleepUic (0x17)", "padSleepUic (0x18)", "gPadMcq.coherentRings = false",
                      "opd2404_ufs_coherent_enable, 0", "padMcqSleepIdle"):
            self.assertIn(token, ufs)
        battery = (ROOT / "package/PadBattery.cpp").read_text(encoding="utf-8")
        for key in ("PumpVbusMV", "PumpIbusMA", "AdapterRatedWatts", "PowerTelemetryData",
                    "SystemVoltageIn", "SystemCurrentIn", "SystemPowerIn", "BatteryPower"):
            self.assertIn(f'"{key}"', battery)


if __name__ == "__main__":
    unittest.main()
