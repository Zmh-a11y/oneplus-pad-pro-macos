// SPDX-License-Identifier: BSD-2-Clause-Patent
// Built by test_supervooc_session.py. Only the register bus, clock, OS and
// external power supply are simulated. Both sides of the handoff are real.
/* PMIC_TYPES */
#include <cstdio>
#include <cstring>

using IOLock = int;
using IOPMDriverAssertionID = unsigned;
struct Region { uintptr_t va{}; };
struct GeniI2c {};
/* STATE */
constexpr unsigned kIOPMDriverAssertionCPUBit=1, kIOPMDriverAssertionLevelOn=255;
bool asserted, held, routed, data, dropOvp;
uint64_t now;
unsigned generation=1, dischargeAt, busFails[2], probes[2], writes[2], threadFails;
uint8_t regs[2][256];
bool scReadReg(unsigned i,uint8_t reg,uint8_t &v) {
    v=regs[i][reg];
    if (reg==0x0f) regs[i][reg]=0;
    return true;
}
bool scWriteReg(unsigned i,uint8_t reg,uint8_t v) {
    ++writes[i];
    if (!(dropOvp && reg==4 && i==1)) regs[i][reg]=v;
    return true;
}
bool scReadWord(unsigned i,uint8_t reg,uint16_t &w) {
    w=regs[i][reg]|(regs[i][reg+1]<<8);
    return true;
}
/* STUBS */
bool setupPins() {return true;}
bool setupClocks() {return true;}
bool setupBus(unsigned i) {return ++probes[i]>busFails[i];}
constexpr unsigned kTlmm=0, kIOReturnSuccess=0, KERN_SUCCESS=0, THREAD_NULL=0;
bool mapRegion(uint64_t,uint64_t,Region &) {return false;}
uint32_t rd32(uintptr_t,unsigned) {return 0;}
void wr32(uintptr_t,unsigned,unsigned) {}
void phyInterrupt(void *) {}
OPTIONAL int armcpu_spi_share(unsigned,void (*)(void *),void *) {return -1;}
using thread_t = int;
void phyWorker() {}
int kernel_thread_start(void (*)(),void *,thread_t *) {return gSc.workerAttempts<=threadFails ? 1 : 0;}
void thread_deallocate(thread_t) {}
IOLock *IOLockAlloc() {static IOLock lock; return &lock;}
void IOLockFree(IOLock *) {}
void IOLockLock(IOLock *l) {assert(l);}
void IOLockUnlock(IOLock *l) {assert(l);}
void IOLockWakeup(IOLock *,bool *,bool) {}
void absolutetime_to_nanoseconds(uint64_t t,uint64_t *n) {*n=t*1000000;}
int fastchgEnabled=1;
OPTIONAL int32_t opd2404_thermal_now[5]={};
OPTIONAL void opd2404_clamshell_reevaluate() {}
extern "C" {
OPTIONAL bool opd2404_sc8547_eval_policy(int,int,uint8_t,uint32_t,uint32_t);
OPTIONAL void opd2404_sc8547_on_unplug(int,int);
OPTIONAL bool opd2404_sc8547_set_pdqc_config();
OPTIONAL unsigned opd2404_sc8547_report(char *,size_t);
}
/* PUMP */
/* PMIC */
struct GprSpfProbe {};
int step=3;
/* TRACE */
/* REPORT */
/* WALL */
/* FIXTURE */

void snapshot(const Session &s,const PadBatteryReading &r) {
    traceLock=IOLockAlloc();
    trace.up=1; trace.reading=r; trace.chg=s.chg;
    char text[2048];
    assert(opd2404_pmic_report(text,sizeof text));
    puts(text);
}
void resetBoard() {
    assert(!routed && !held && !asserted);
    now=0x8080;
    gSc=Sc8547State{};
    dropOvp=false;
    threadFails=0;
    memset(regs,0,sizeof regs);
    for (unsigned i=0;i<2;++i) {
        busFails[i]=probes[i]=writes[i]=0;
        regs[i][0x36]=0x67;
        adc(i,0x15,1334);
        adc(i,0x1b,3200);
        adc(i,0x19,3280);
        adc(i,0x1f,60);
    }
}
void probe() {
    resetBoard(); busFails[1]=threadFails=2;
    assert(opd2404_sc8547_init() && opd2404_svooc_available());
    assert(probes[0]==1 && probes[1]==3 && gSc.workerAttempts==3);
    assert(regs[0][4]==0x50 && regs[1][4]==0x50);
    resetBoard(); threadFails=4;
    assert(opd2404_sc8547_init() && !opd2404_svooc_available() && gSc.stage==-6);
    assert(opd2404_sc8547_set_pdqc_config() && gSc.workerAttempts==3);
    resetBoard(); regs[1][0x36]=0x66;
    assert(!opd2404_sc8547_init() && gSc.stage==-4 && !writes[1] && probes[1]==1);
    resetBoard(); busFails[1]=5; regs[0][7]=0x80;
    assert(!opd2404_sc8547_init() && gSc.stage==-3 && probes[1]==3 && !regs[0][7]);
    assert(!opd2404_sc8547_set_pdqc_config() && !opd2404_svooc_available());
    resetBoard(); dropOvp=true;
    assert(!opd2404_sc8547_init() && gSc.stage==-5 && !opd2404_svooc_stopped(true));
    resetBoard(); assert(opd2404_sc8547_init());
    regs[1][4]=0; dropOvp=true;
    Session s{}; auto r=wall();
    s.pollStart=now-10;
    assert(pumpControl(&s,r,false));
    s.activeCmd=s.cmdQueue[s.cmdHead]; s.cmdHead=s.cmdTail; pumpAck(&s,true);
    pumpControl(&s,r,false);
    assert(gSc.stopFailed && !routed && !held && !asserted && !gSc.pumps && !s.retryAt);
    resetBoard(); regs[0][7]=0x80;
    assert(opd2404_sc8547_init() && !opd2404_svooc_available() && !regs[0][7]);
    assert(opd2404_svooc_stopped(true) && opd2404_svooc_available());
}
void curve() {
    assert(padVoocCellCap(74,250,4000)==61 && padVoocCellCap(75,250,4000)==40);
    assert(padVoocCellCap(85,250,4000)==30 && !padVoocCellCap(90,250,4000));
    assert(padVoocCellCap(50,250,4250)==40 && padVoocCellCap(50,250,4400)==30);
    assert(padVoocCellCap(50,160,4000)<=40 && padVoocCellCap(50,420,4000)<=20);
    PadSvoocInputs p{};
    p.fresh=p.wall=p.limitOk=p.dual=true; p.cellMv=4000; p.soc=55; p.tempDeciC=250;
    for (auto &a:p.leg) {a.vbus=8152; a.vbat=4000; a.ibus=2500;}
    p.leg[0].ibus=3500; assert(padVoocCeiling(&p)==61);
    p.leg[0].ibus=3501; assert(padVoocCeiling(&p)==30);
    p.leg[0].ibus=3601; assert(!padVoocCeiling(&p));
}
bool poll(Session &s,PadBatteryReading &r) {
    s.pollStart=now-10;
    return pumpControl(&s,r,false);
}
void ack(Session &s) {
    assert(s.cmdHead!=s.cmdTail);
    s.activeCmd=s.cmdQueue[s.cmdHead]; s.cmdHead=s.cmdTail;
    pumpAck(&s,true);
}
void start(Session &s,PadBatteryReading &r) {
    resetBoard();
    assert(opd2404_sc8547_init() && poll(s,r) && s.pumpAttempt && !routed);
    ack(s);
    assert(poll(s,r) && gSc.session && routed);
}
void cancelBeforeSuspend() {
    Session s{}; auto r=wall(); start(s,r);
    identify();
    assert(poll(s,r) && s.pumpIcl && s.cmdHead!=s.cmdTail);
    const auto &cmd=s.cmdQueue[s.cmdHead];
    const unsigned sink=0x202a0804;
    assert(!stalePumpSuspend(&s,cmd,true,generation,sink,false));
    assert(stalePumpSuspend(&s,cmd,true,generation+1,sink,false));
    assert(stalePumpSuspend(&s,cmd,true,generation,sink,true));
    assert(stalePumpSuspend(&s,cmd,false,generation,sink,false));
    data=true;
    assert(stalePumpSuspend(&s,cmd,true,generation,sink,false));
    pumpStop(&s,PadVoocPort);
    assert(!poll(s,r) && !routed && !held && !asserted);
    assert(!s.pumpIcl && !s.recovering && !s.pumpAttempt && s.cmdHead==s.cmdTail);
}
void charge(bool hot) {
    Session s{}; auto r=wall(); start(s,r);
    identify();
    assert(poll(s,r) && s.chg.voocIdentified && s.pumpIcl && !gSc.pumps);
    ack(s);
    for (int i=0;i<10;++i) {
        now+=100;
        if (i==3) r.value[UsbLimit]=0;
        assert(poll(s,r) && tick(0) && !gSc.pumps);
    }
    assert(tick(4) && gSc.phy.allowed && tick(2));
    for (unsigned i=0;i<2;++i) adc(i,0x15,2174);
    r.value[UsbVoltage]=8152000;
    assert(tick(2) && gSc.pumps && !gSc.slavePumps);
    assert(poll(s,r) && s.chg.mode!=PadModeSupervooc);
    regs[0][6]=4; adc(0,0x13,800);
    now+=40;
    assert(tick(3) && gSc.slavePumps && !gSc.slaveConfirmed);
    regs[1][6]=4; adc(1,0x13,800);
    now+=40;
    assert(tick(3) && gSc.masterConfirmed && gSc.slaveConfirmed);
    for (unsigned i=0;i<20 && gSc.phy.code<61;++i) {
        now+=40;
        assert(tick(1) && tick(3) && poll(s,r));
    }
    adc(0,0x13,1600); adc(1,0x13,1600);
    now+=40;
    assert(tick(3) && poll(s,r) && s.chg.voocCode==61 && s.chg.mode==PadModeSupervooc);
    assert(s.chg.pumpPowerMw==48912 && s.chg.adapterRatedWatts==67);
    char report[1024];
    assert(opd2404_sc8547_report(report,sizeof report));
    assert(strstr(report,"confirmed=1/1") && strstr(report,"rated_w=67 input_mw=48912"));
    snapshot(s,r);
    if (hot) r.value[Temperature]=4400;
    else data=true;
    poll(s,r);
    assert(!routed && !asserted && !held && !gSc.session && !s.retryAt && s.recovering);
    assert(regs[0][7]==0 && regs[1][7]==1 && !s.chg.pumpPowerMw && !s.chg.adapterRatedWatts);
    assert(opd2404_sc8547_report(report,sizeof report) && strstr(report,"rated_w=0 input_mw=0"));
    // Once suspend was dispatched, wait for a real 5 V and 500 mA readback.
    s.cmdHead=s.cmdTail;
    r.value[UsbVoltage]=5000000;
    r.value[BatteryVoltageMax]=opd2404_charge_float_mv(r.value[Temperature]/10)*1000u;
    assert(poll(s,r) && s.recovering && s.cmdHead!=s.cmdTail);
    assert(s.cmdQueue[s.cmdHead].id==kUsbPropIcl && s.cmdQueue[s.cmdHead].value==500000);
    ack(s);
    r.value[UsbLimit]=500000;
    assert(!poll(s,r) && !s.pumpIcl && !s.recovering && !s.pumpAttempt);
}
void silent(bool pd,bool qc) {
    Session s{}; auto r=wall();
    r.value[AdapterType]=pd ? 6 : 2; r.value[AdapterSubtype]=qc ? 4 : 0;
    r.value[ChargerEnabled]=1;
    start(s,r);
    while (now+200<gSc.identifyUntil) {
        now+=200; assert(tick(0) && poll(s,r));
    }
    now=gSc.identifyUntil;
    assert(!tick(0) && !routed && !asserted && !held);
    assert(!poll(s,r) && s.pumpFailed && !s.retryAt && !s.chg.voocSessionFrames);
    evaluateFastCharge(&s,r);
    assert(s.chg.hvStage==kHvIdle);
    s.cmdHead=s.cmdTail;
    now+=2100;
    assert(!poll(s,r) && !s.pumpAttempt);
    evaluateFastCharge(&s,r);
    if (!pd && !qc) {
        assert(s.chg.hvStage==kHvIdle && !s.chg.pdRequestedMv && !s.chg.qcRequestedMv);
        return;
    }
    assert(s.chg.hvStage==kHvDropIcl && regs[0][4]==0x50 && regs[1][4]==0x50);
    const auto &drop=s.cmdQueue[(s.cmdTail+15)&15];
    assert(drop.id==kUsbPropIcl && drop.value==500000);
    s.cmdHead=s.cmdTail; r.value[UsbLimit]=500000;
    assert(!poll(s,r)); evaluateFastCharge(&s,r);
    assert(s.chg.hvStage==kHvWait9V);
    assert(s.cmdQueue[s.cmdHead].id==(pd?kBattPropPdConfig:kBattPropQcConfig));
    assert(s.cmdQueue[s.cmdHead].value==9000);
    s.cmdHead=s.cmdTail; r.value[UsbVoltage]=9000000; r.value[UsbCurrent]=1800000;
    assert(!poll(s,r)); evaluateFastCharge(&s,r);
    assert(s.chg.hvStage==kHvActive9V && !s.chg.adapterRatedWatts && !routed);
    snapshot(s,r);
}
int main(int argc,char **argv) {
    assert(argc==2);
    if (!strcmp(argv[1],"probe")) probe();
    else if (!strcmp(argv[1],"curve")) curve();
    else if (!strcmp(argv[1],"supervooc")) charge(false);
    else if (!strcmp(argv[1],"safety")) charge(true);
    else if (!strcmp(argv[1],"cancel")) cancelBeforeSuspend();
    else silent(!strcmp(argv[1],"pd"),!strcmp(argv[1],"qc"));
}
