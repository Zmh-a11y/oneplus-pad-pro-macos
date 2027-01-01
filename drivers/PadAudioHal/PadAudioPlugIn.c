// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 CoreAudio HAL AudioServerPlugIn:
//   - Device 2 ("OnePlus Pad Pro Speakers"): stereo 48 kHz onboard 6-speaker output (AW88261)
//   - Device 19 ("OnePlus Pad Pro Microphone"): stereo 48 kHz dual-mic (AMIC1+AMIC3) WCD939x input
//   - Device 6 ("DisplayPort Audio" / EDID monitor name): dynamic stereo 48 kHz DisplayPort external audio output
//   - Device 9 ("External Headphones"): dynamic stereo 48 kHz USB-C analog headset (WCD939x RX + WCD-USBSS) output
#include <CoreAudio/AudioHardware.h>
#include <CoreAudio/AudioServerPlugIn.h>
#include <TargetConditionals.h>
#include <CoreFoundation/CoreFoundation.h>
#include <dlfcn.h>
#if __has_feature(ptrauth_calls)
#include <ptrauth.h>
#endif
#include <IOKit/IOKitLib.h>
#include <mach/mach_time.h>
#include <mach/mach.h>
#include <mach/thread_policy.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <sys/mman.h>
#include <math.h>
#include <stddef.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <string.h>
#include <unistd.h>
#include <os/log.h>
#include "PadAudioAbi.h"
#include "PadAudioVolume.h"

enum {
    kPlugIn       = kAudioObjectPlugInObject,
    kDevice       = 2,
    kOutStream    = 3,
    kInStream     = 4,
    kVolume       = 5,
    kDpDevice     = 6,
    kDpOutStream  = 7,
    kDpVolume     = 8,
    kHphDevice    = 9,
    kHphOutStream = 10,
    kHphVolume    = 11,
    kMute         = 12,
    kVolumeL      = 13,
    kVolumeR      = 14,
    kInVolume     = 15,
    kInMute       = 16,
    kDpMute       = 17,
    kHphMute      = 18,
    kMicDevice    = 19,
    kOutDataSource = 20,
    kMicDataSource = 21,
    kMaxObject     = 21,
};

static const UInt32 kPadDataSourceInternalSpeaker = 0x6973706bu; /* 'ispk' */
static const UInt32 kPadDataSourceInternalMic     = 0x696d6963u; /* 'imic' */

#define kDeviceUID "ShengAudioDevice"
#define kModelUID "ShengAudioModel"
#define kMicDeviceUID "OPD2404BuiltInMicDevice"
#define kMicModelUID "OPD2404BuiltInMicModel"
#define kDpDeviceUID "OPD2404DisplayPortAudio"
#define kDpModelUID "OPD2404DisplayPortModel"
#define kHphDeviceUID "OPD2404ExternalHeadphones"
#define kHphModelUID "OPD2404ExternalHeadphonesModel"
static const Float64 kRate = SHENG_AUDIO_RATE;
static const UInt32 kZeroPeriod = PAD_AUDIO_ZTS_PERIOD_FRAMES;

static _Atomic uint64_t gLocalAnchor[PadAudioClkCount];
_Static_assert(__atomic_always_lock_free(sizeof(PadAudioClkSnapshot), 0),
               "CoreAudio timestamps require lock-free pair updates");
static PadAudioClkSnapshot gLastValidClk[PadAudioClkCount];
/* UINT64_MAX means that the built-in device is clocking silence. */
static _Atomic uint64_t gSpeakerOffset = UINT64_MAX;
static _Atomic uint64_t gMicOffset = UINT64_MAX;
static atomic_bool gInputActive = true;
static atomic_bool gInputStarted;

static AudioServerPlugInHostRef gHost;
static pthread_mutex_t gLock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t gPersistLock = PTHREAD_MUTEX_INITIALIZER;
static atomic_uint gPersistGen = 0;
static atomic_uint gRefs = 1;
static io_connect_t gConnect;
static _Atomic(ShengAudioControl *) gControl;
static PadAudioDpState *gDpCtl;
static PadAudioHphState *gHphCtl;
static PadAudioClockEntry *gClk;
static PadAudioDspControl *gDspCtl;
static int16_t *gOut, *gIn, *gDpOut, *gHphOut;
static int32_t *gOutQ28;
static atomic_uint gIoUsers, gMicIoUsers, gDpIoUsers, gHphIoUsers;
static _Atomic Float32 gVolume = 1.0f;
static _Atomic Float32 gVolumeL = 1.0f;
static _Atomic Float32 gVolumeR = 1.0f;
static _Atomic UInt32  gMute = 0;
static _Atomic Float32 gInVolume = 0.5f;
static _Atomic UInt32  gInMute = 0;
static _Atomic Float32 gDpVolume = 1.0f;
static _Atomic UInt32  gDpMute = 0;
static _Atomic Float32 gHphVolume = 1.0f;
static _Atomic UInt32  gHphMute = 0;
static UInt32  gBufferFrames = 512;
static Float64 gHostTicksPerFrame;
static atomic_uint gDitherRng = 0x12345678u;
static atomic_int gDpAdvertised = 0;
static atomic_int gHphAdvertised = 0;
static atomic_int gMicAdvertised = 0;
static atomic_uint gDpLastNameSeq = 0;
static int gWatchStarted = 0;

static UInt32 inChannels(void) {
    return (gControl && gControl->in_channels >= 1u && gControl->in_channels <= 2u)
               ? gControl->in_channels
               : PAD_AUDIO_IN_CHANNELS;
}

static int mapType(uint32_t type, void **out) {
    mach_vm_address_t address = 0;
    mach_vm_size_t size = 0;
    if (IOConnectMapMemory64(gConnect, type, mach_task_self(), &address, &size, kIOMapAnywhere) != kIOReturnSuccess) return -1;
    *out = (void *)(uintptr_t)address;
    return 0;
}

static void syncSpeakerDspControls(void);
static bool loadPersistedSpeakerState(PadAudioPersistedState *out);

static int connectService(void) {
    if (gControl) return 0;
    io_service_t service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(SHENG_AUDIO_CLASS));
    if (!service) return -1;
    kern_return_t kr = IOServiceOpen(service, mach_task_self(), 0, &gConnect);
    IOObjectRelease(service);
    if (kr != KERN_SUCCESS) return -1;
    void *control = NULL, *out = NULL, *in = NULL, *dpOut = NULL, *hphOut = NULL, *outQ28 = NULL;
    if (mapType(ShengAudioMemoryControl, &control) ||
        mapType(ShengAudioMemoryOutput, &out)) goto failed;
    ShengAudioControl *c = control;
    if (c->magic != SHENG_AUDIO_MAGIC || c->version != SHENG_AUDIO_VERSION) goto failed;
    /* A capture mapping failure must not discard a usable output ring. */
    if (c->state & ShengAudioInputReady) (void)mapType(ShengAudioMemoryInput, &in);
    if (mapType(PadAudioMemoryDpOutput, &dpOut) == 0) {
        gDpOut = dpOut;
    }
    if (mapType(PadAudioMemoryHphOutput, &hphOut) == 0) {
        gHphOut = hphOut;
    }
    if (mapType(PadAudioMemorySpeakerQ28, &outQ28) == 0) {
        gOutQ28 = outQ28;
    }
    gOut = out;
    gIn = in;
    gDpCtl = (PadAudioDpState *)((uint8_t *)c + PAD_AUDIO_DP_OFFSET);
    gHphCtl = (PadAudioHphState *)((uint8_t *)c + PAD_AUDIO_HPH_OFFSET);
    gClk = (PadAudioClockEntry *)((uint8_t *)c + PAD_AUDIO_CLK_OFFSET);
    gDspCtl = (PadAudioDspControl *)((uint8_t *)c + PAD_AUDIO_DSP_OFFSET);
    ShengAudioDiag *diag = (ShengAudioDiag *)((uint8_t *)c + SHENG_AUDIO_DIAG_OFFSET);
    diag->host_clock_result = -2;
    diag->loads += 1;
    diag->volume_milli = (UInt32)(gVolume * 1000.0f);
    gDpCtl->dp_volume_milli = (UInt32)(gDpVolume * 1000.0f);
    gHphCtl->hph_volume_milli = (UInt32)(gHphVolume * 1000.0f);
    if (gDspCtl) {
        syncSpeakerDspControls();
        __atomic_store_n(&gDspCtl->q28_active, gOutQ28 ? 1u : 0u, __ATOMIC_RELEASE);
    }
    /* Publish the mappings together. The clock rate comes from Mach and
     * must not change halfway through a software-clocked session. */
    atomic_store(&gControl, c);
    return 0;

failed:
    if (out) IOConnectUnmapMemory64(gConnect, ShengAudioMemoryOutput, mach_task_self(), (uintptr_t)out);
    if (control) IOConnectUnmapMemory64(gConnect, ShengAudioMemoryControl, mach_task_self(), (uintptr_t)control);
    IOServiceClose(gConnect);
    gConnect = 0;
    return -1;
}

static kern_return_t call(uint32_t selector) {
    return gConnect ? IOConnectCallScalarMethod(gConnect, selector, NULL, 0, NULL, NULL) : KERN_FAILURE;
}

/* gLock serializes stream activation, client changes and service discovery.
 * 内置麦克风（kMicDevice）与内置扬声器（kDevice）完全解耦：启动麦克风绝不唤醒扬声器功放。 */
static void syncInput(void) {
    if (gInputActive && gMicIoUsers && gIn && gControl && (gControl->state & ShengAudioInputReady)) {
        if (!gInputStarted) {
            if (call(ShengAudioStartInput) == KERN_SUCCESS) {
                const uint64_t origin = gLocalAnchor[PadAudioClkMic];
                const uint64_t start = gClk[PadAudioClkMic].anchor_host;
                gMicOffset = start > origin ? (uint64_t)((start - origin) / gHostTicksPerFrame) : 0;
                gInputStarted = true;
            }
        }
    } else if (atomic_exchange(&gInputStarted, false)) {
        gMicOffset = UINT64_MAX;
        call(ShengAudioStopInput);
    }
}

static void attachSpeaker(void) {
    if (!gIoUsers || !gControl) return;
    if (gSpeakerOffset == UINT64_MAX) {
        if (call(ShengAudioStartOutput) != KERN_SUCCESS) return;
        const uint64_t origin = gLocalAnchor[PadAudioClkSpeaker];
        const uint64_t start = gClk[PadAudioClkSpeaker].anchor_host;
        gSpeakerOffset = start > origin ? (uint64_t)((start - origin) / gHostTicksPerFrame) : 0;
    }
}

static void attachMic(void) {
    if (!gMicIoUsers || !gControl) return;
    syncInput();
}

static int dpAvailable(void) {
    return atomic_load(&gDpAdvertised) != 0;
}

static int hphAvailable(void) {
    return atomic_load(&gHphAdvertised) != 0;
}

static int micAvailable(void) {
    return atomic_load(&gMicAdvertised) != 0;
}

/* Under gLock. The ADSP may publish a usable speaker without a mic graph. */
static int micMapped(void) {
    return gControl && gIn && (gControl->state & ShengAudioInputReady);
}

static void *dpWatchThread(void *arg) {
    (void)arg;
    for (;;) {
        usleep(500000);
        pthread_mutex_lock(&gLock);
        if (!gControl) (void)connectService();
        attachSpeaker();
        attachMic();
        const int nowAvail = (gControl && gDpOut && (gControl->state & PadAudioDpAvailable)) ? 1 : 0;
        const int nowHph = (gControl && gHphOut && (gControl->state & PadAudioHphAvailable)) ? 1 : 0;
        const uint32_t seq = gDpCtl ? gDpCtl->dp_name_seq : 0;
        const int prevAvail = atomic_exchange(&gDpAdvertised, nowAvail);
        const int prevHph = atomic_exchange(&gHphAdvertised, nowHph);
        const int nowMic = micMapped();
        const int prevMic = atomic_exchange(&gMicAdvertised, nowMic);
        const uint32_t prevSeq = atomic_exchange(&gDpLastNameSeq, seq);
        AudioServerPlugInHostRef host = gHost;
        pthread_mutex_unlock(&gLock);
        if (host && (nowAvail != prevAvail || nowHph != prevHph || nowMic != prevMic)) {
            AudioObjectPropertyAddress changed[2] = {
                {kAudioPlugInPropertyDeviceList, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain},
                {kAudioObjectPropertyOwnedObjects, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain},
            };
            host->PropertiesChanged(host, kPlugIn, 2, changed);
            if (nowMic != prevMic) {
                AudioObjectPropertyAddress related = {
                    kAudioDevicePropertyRelatedDevices, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain
                };
                host->PropertiesChanged(host, kDevice, 1, &related);
            }
        }
        if (host && nowAvail && seq != prevSeq) {
            AudioObjectPropertyAddress changed[1] = {
                {kAudioObjectPropertyName, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain},
            };
            host->PropertiesChanged(host, kDpDevice, 1, changed);
        }
    }
    return NULL;
}

static AudioStreamBasicDescription format(UInt32 channels) {
    AudioStreamBasicDescription f = {0};
    f.mSampleRate = kRate;
    f.mFormatID = kAudioFormatLinearPCM;
    f.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagsNativeEndian | kAudioFormatFlagIsPacked;
    f.mBytesPerPacket = 4 * channels;
    f.mFramesPerPacket = 1;
    f.mBytesPerFrame = 4 * channels;
    f.mChannelsPerFrame = channels;
    f.mBitsPerChannel = 32;
    return f;
}

#define REPLY(type, value) do { if (inDataSize < sizeof(type)) return kAudioHardwareBadPropertySizeError; *(type *)outData = (value); *outDataSize = sizeof(type); return 0; } while (0)
#define REPLY_STR(text) REPLY(CFStringRef, CFSTR(text))
static UInt32 latencyFrames(AudioObjectPropertyScope scope) {
    if (scope == kAudioObjectPropertyScopeInput) {
        return 2u * SHENG_AUDIO_PERIOD_FRAMES;
    }
    return PAD_AUDIO_OUT_LATENCY_FRAMES;
}

static HRESULT QueryInterface(void *self, REFIID uuid, LPVOID *out);
static ULONG AddRef(void *self) { (void)self; return atomic_fetch_add(&gRefs, 1) + 1; }
static ULONG Release(void *self) { (void)self; UInt32 r = atomic_load(&gRefs); if (r) r = atomic_fetch_sub(&gRefs, 1) - 1; return r; }

static void keepImageResident(void) {
    Dl_info info;
    if (!dladdr((const void *)&keepImageResident, &info) || !info.dli_fbase) return;
    const struct mach_header_64 *header = info.dli_fbase;
    if (header->magic != MH_MAGIC_64) return;
    intptr_t slide = 0;
    const struct load_command *command = (const struct load_command *)(header + 1);
    const struct load_command *first = command;
    for (uint32_t i = 0; i < header->ncmds; ++i, command = (const struct load_command *)((const uint8_t *)command + command->cmdsize)) {
        const struct segment_command_64 *segment = (const struct segment_command_64 *)command;
        if (command->cmd == LC_SEGMENT_64 && !strcmp(segment->segname, "__TEXT")) slide = (intptr_t)header - (intptr_t)segment->vmaddr;
    }
    command = first;
    for (uint32_t i = 0; i < header->ncmds; ++i, command = (const struct load_command *)((const uint8_t *)command + command->cmdsize)) {
        const struct segment_command_64 *segment = (const struct segment_command_64 *)command;
        if (command->cmd != LC_SEGMENT_64 || !segment->vmsize || !strcmp(segment->segname, "__LINKEDIT")) continue;
        (void)mlock((const void *)(uintptr_t)(segment->vmaddr + (uint64_t)slide), (size_t)segment->vmsize);
    }
}

static OSStatus Initialize(AudioServerPlugInDriverRef d, AudioServerPlugInHostRef host) {
    keepImageResident();
    (void)d;
    gHost = host;
    PadAudioPersistedState saved = { 1.0f, 1.0f, 1.0f, 0u };
    const bool hasSaved = loadPersistedSpeakerState(&saved);
    pthread_mutex_lock(&gLock);
    if (hasSaved) {
        gVolume = saved.volume;
        gVolumeL = saved.volume_l;
        gVolumeR = saved.volume_r;
        gMute = saved.mute;
    }
    const int connected = connectService();
    if (!connected) {
        gDpAdvertised = gDpOut && (gControl->state & PadAudioDpAvailable);
        gHphAdvertised = gHphOut && (gControl->state & PadAudioHphAvailable);
        gMicAdvertised = micMapped();
        gDpLastNameSeq = gDpCtl->dp_name_seq;
    }
    if (!gWatchStarted) {
        pthread_t th;
        if (pthread_create(&th, NULL, dpWatchThread, NULL) == 0) {
            pthread_detach(th);
            gWatchStarted = 1;
        }
    }
    const int hasQ28 = (gOutQ28 != NULL);
    pthread_mutex_unlock(&gLock);
    os_log_error(OS_LOG_DEFAULT, "OPD2404Audio: loaded, service %{public}s (dp=%d hph=%d q28=%d)",
                 connected ? "not connected" : "connected", dpAvailable(), hphAvailable(), hasQ28);
    return 0;
}

static OSStatus CreateDevice(AudioServerPlugInDriverRef d, CFDictionaryRef desc, const AudioServerPlugInClientInfo *c, AudioObjectID *o) { (void)d; (void)desc; (void)c; (void)o; return kAudioHardwareUnsupportedOperationError; }
static OSStatus DestroyDevice(AudioServerPlugInDriverRef d, AudioObjectID o) { (void)d; (void)o; return kAudioHardwareUnsupportedOperationError; }
static OSStatus AddDeviceClient(AudioServerPlugInDriverRef d, AudioObjectID o, const AudioServerPlugInClientInfo *c) { (void)d; (void)o; (void)c; return 0; }
static OSStatus RemoveDeviceClient(AudioServerPlugInDriverRef d, AudioObjectID o, const AudioServerPlugInClientInfo *c) { (void)d; (void)o; (void)c; return 0; }
static OSStatus PerformDeviceConfigurationChange(AudioServerPlugInDriverRef d, AudioObjectID o, UInt64 a, void *i) { (void)d; (void)o; (void)a; (void)i; return 0; }
static OSStatus AbortDeviceConfigurationChange(AudioServerPlugInDriverRef d, AudioObjectID o, UInt64 a, void *i) { (void)d; (void)o; (void)a; (void)i; return 0; }

static Boolean HasProperty(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a);
static OSStatus GetPropertyDataSize(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a,
                                    UInt32 qs, const void *q, UInt32 *size);
static OSStatus GetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a, UInt32 qs,
                                const void *q, UInt32 inDataSize, UInt32 *outDataSize, void *outData);

static void trace(AudioObjectID o, const AudioObjectPropertyAddress *a, UInt32 kind, OSStatus r) {
    if (!gControl || !a) return;
    ShengAudioTrace *tr = (ShengAudioTrace *)((uint8_t *)gControl + SHENG_AUDIO_TRACE_OFFSET);
    const UInt32 info = (UInt32)o << 24 | (a->mScope >> 24) << 16 | kind | (r ? 2u : 0u);
    const UInt32 n = tr->count < SHENG_AUDIO_TRACE_SLOTS ? tr->count : SHENG_AUDIO_TRACE_SLOTS;
    for (UInt32 i = 0; i < n; ++i) if (tr->entry[i][0] == a->mSelector && tr->entry[i][1] == info) return;
    if (n < SHENG_AUDIO_TRACE_SLOTS) { tr->entry[n][0] = a->mSelector; tr->entry[n][1] = info; tr->count = n + 1; }
}

static const UInt32 kPadPropHogMode = 0x6f696e6bu;             /* kAudioDevicePropertyHogMode ('oink') */
static const UInt32 kPadPropBufferFrameSize = 0x6673697au;      /* kAudioDevicePropertyBufferFrameSize ('fsiz') */
static const UInt32 kPadPropBufferFrameSizeRange = 0x66737a23u; /* kAudioDevicePropertyBufferFrameSizeRange ('fsz#') */

static int isVolObj(AudioObjectID o) {
    return o == kVolume || o == kVolumeL || o == kVolumeR || o == kInVolume || o == kDpVolume || o == kHphVolume;
}
static int isMuteObj(AudioObjectID o) {
    return o == kMute || o == kInMute || o == kDpMute || o == kHphMute;
}

static OSStatus IsPropertySettable(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a, Boolean *out) {
    (void)d; (void)pid;
    if (!a || !out) return kAudioHardwareBadObjectError;
    *out = (isVolObj(o) && (a->mSelector == kAudioLevelControlPropertyScalarValue || a->mSelector == kAudioLevelControlPropertyDecibelValue)) ||
           (isMuteObj(o) && a->mSelector == kAudioBooleanControlPropertyValue) ||
           ((o == kOutStream || o == kInStream || o == kDpOutStream || o == kHphOutStream) &&
            (a->mSelector == kAudioStreamPropertyVirtualFormat || a->mSelector == kAudioStreamPropertyPhysicalFormat || a->mSelector == kAudioStreamPropertyIsActive)) ||
           ((o == kDevice || o == kMicDevice || o == kDpDevice || o == kHphDevice) &&
            (a->mSelector == kAudioDevicePropertyNominalSampleRate || a->mSelector == kPadPropBufferFrameSize || a->mSelector == kPadPropHogMode));
    return HasProperty(d, o, pid, a) ? 0 : kAudioHardwareUnknownPropertyError;
}

static const Float32 kMinDb = PAD_AUDIO_MIN_DB;
static Float32 toDb(Float32 scalar) { return pad_audio_vol_scalar_to_db(scalar); }
static Float32 toScalar(Float32 db) { return pad_audio_vol_db_to_scalar(db); }
static Float32 gainFor(Float32 vol) { return pad_audio_vol_scalar_to_gain(vol); }

static Float32 inToDb(Float32 s) {
    s = s < 0.0f ? 0.0f : s > 1.0f ? 1.0f : s;
    return s <= 0.5f ? (-24.0f * (0.5f - s) / 0.5f) : (12.0f * (s - 0.5f) / 0.5f);
}
static Float32 inToScalar(Float32 db) {
    if (db <= -24.0f) return 0.0f;
    if (db >= 12.0f) return 1.0f;
    return db <= 0.0f ? (0.5f + db / 48.0f) : (0.5f + db / 24.0f);
}

static void syncSpeakerDspControls(void) {
    if (!gDspCtl) return;
    const Float32 gl = gainFor(gVolumeL);
    const Float32 gr = gainFor(gVolumeR);
    const Float32 mx = gl > gr ? gl : gr;
    const Float32 effGain = gainFor(gVolume) * mx;
    uint32_t effVolMilli = 0u;
    int32_t bal = 0;
    if (gVolume > 0.0f && mx > 0.0f && effGain > 0.0f) {
        const Float32 effDb = 20.0f * log10f(effGain);
        if (effDb > kMinDb) {
            effVolMilli = (uint32_t)lroundf(toScalar(effDb) * 1000.0f);
            if (effVolMilli == 0u) effVolMilli = 1u;
            if (effVolMilli > 1000u) effVolMilli = 1000u;
        }
        bal = (int32_t)lroundf(((gr - gl) / mx) * 1000.0f);
        if (bal < -1000) bal = -1000;
        if (bal >  1000) bal =  1000;
    }
    __atomic_store_n(&gDspCtl->volume_milli, effVolMilli, __ATOMIC_RELAXED);
    __atomic_store_n(&gDspCtl->balance_milli, bal, __ATOMIC_RELAXED);
    __atomic_store_n(&gDspCtl->mute, gMute ? 1u : 0u, __ATOMIC_RELAXED);
    __atomic_store_n(&gDspCtl->in_gain_milli, (uint32_t)lroundf(gInVolume * 1000.0f), __ATOMIC_RELAXED);
    __atomic_store_n(&gDspCtl->in_mute, gInMute ? 1u : 0u, __ATOMIC_RELAXED);
}

#define kPadSpeakerStateKey CFSTR("OPD2404SpeakerStateV1")

static bool loadPersistedSpeakerState(PadAudioPersistedState *out) {
    if (!out || !gHost || !gHost->CopyFromStorage) return false;
    CFPropertyListRef raw = NULL;
    if (gHost->CopyFromStorage(gHost, kPadSpeakerStateKey, &raw) != 0 || !raw) return false;
    bool ok = false;
    if (CFGetTypeID(raw) == CFDataGetTypeID()) {
        CFDataRef data = (CFDataRef)raw;
        const CFIndex len = CFDataGetLength(data);
        if (len == (CFIndex)PAD_AUDIO_STATE_BYTES) {
            ok = pad_audio_state_decode(CFDataGetBytePtr(data), (uint32_t)len, out);
        }
    }
    CFRelease(raw);
    return ok;
}

static void persistSpeakerState(const PadAudioPersistedState *st, uint32_t gen) {
    if (!st || !gHost || !gHost->WriteToStorage) return;
    pthread_mutex_lock(&gPersistLock);
    if (atomic_load(&gPersistGen) == gen) {
        uint8_t buf[PAD_AUDIO_STATE_BYTES];
        pad_audio_state_encode(st, buf);
        CFDataRef data = CFDataCreate(kCFAllocatorDefault, buf, (CFIndex)sizeof(buf));
        if (data) {
            (void)gHost->WriteToStorage(gHost, kPadSpeakerStateKey, data);
            CFRelease(data);
        }
    }
    pthread_mutex_unlock(&gPersistLock);
}

static OSStatus setProperty(AudioObjectID o, const AudioObjectPropertyAddress *a, UInt32 size, const void *data) {
    if (!a || (size > 0 && !data)) return kAudioHardwareBadPropertySizeError;
    if (isVolObj(o) && size >= sizeof(Float32)) {
        Float32 v = *(const Float32 *)data;
        if (isnan(v)) return kAudioHardwareIllegalOperationError;
        if (a->mSelector == kAudioLevelControlPropertyDecibelValue) {
            v = (o == kInVolume) ? inToScalar(v) : toScalar(v);
        } else if (a->mSelector != kAudioLevelControlPropertyScalarValue) {
            return kAudioHardwareUnknownPropertyError;
        }
        if (isnan(v)) return kAudioHardwareIllegalOperationError;
        v = v < 0 ? 0 : v > 1 ? 1 : v;
        bool needPersist = false;
        PadAudioPersistedState snap = { 1.0f, 1.0f, 1.0f, 0u };
        uint32_t gen = 0u;
        pthread_mutex_lock(&gLock);
        if (o == kVolume) {
            gVolume = v;
            if (gControl) {
                ShengAudioDiag *diag = (ShengAudioDiag *)((uint8_t *)gControl + SHENG_AUDIO_DIAG_OFFSET);
                diag->volume_milli = (UInt32)(gVolume * 1000.0f);
                diag->volume_sets += 1;
            }
            syncSpeakerDspControls();
            needPersist = true;
        } else if (o == kVolumeL) {
            gVolumeL = v;
            syncSpeakerDspControls();
            needPersist = true;
        } else if (o == kVolumeR) {
            gVolumeR = v;
            syncSpeakerDspControls();
            needPersist = true;
        } else if (o == kInVolume) {
            gInVolume = v;
            syncSpeakerDspControls();
        } else if (o == kDpVolume) {
            gDpVolume = v;
            if (gDpCtl) gDpCtl->dp_volume_milli = (UInt32)(gDpVolume * 1000.0f);
        } else {
            gHphVolume = v;
            if (gHphCtl) gHphCtl->hph_volume_milli = (UInt32)(gHphVolume * 1000.0f);
        }
        if (needPersist) {
            snap = (PadAudioPersistedState){ gVolume, gVolumeL, gVolumeR, gMute };
            gen = atomic_fetch_add(&gPersistGen, 1u) + 1u;
        }
        pthread_mutex_unlock(&gLock);
        if (needPersist) persistSpeakerState(&snap, gen);
        AudioObjectPropertyAddress changed[2] = {
            {kAudioLevelControlPropertyScalarValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain},
            {kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain}
        };
        if (gHost) gHost->PropertiesChanged(gHost, o, 2, changed);
        return 0;
    }
    if (isMuteObj(o) && a->mSelector == kAudioBooleanControlPropertyValue && size >= sizeof(UInt32)) {
        const UInt32 m = (*(const UInt32 *)data) ? 1u : 0u;
        bool needPersist = false;
        PadAudioPersistedState snap = { 1.0f, 1.0f, 1.0f, 0u };
        uint32_t gen = 0u;
        pthread_mutex_lock(&gLock);
        if (o == kMute) {
            gMute = m;
            syncSpeakerDspControls();
            needPersist = true;
            snap = (PadAudioPersistedState){ gVolume, gVolumeL, gVolumeR, gMute };
            gen = atomic_fetch_add(&gPersistGen, 1u) + 1u;
        } else if (o == kInMute) {
            gInMute = m;
            syncSpeakerDspControls();
        } else if (o == kDpMute) {
            gDpMute = m;
        } else {
            gHphMute = m;
        }
        pthread_mutex_unlock(&gLock);
        if (needPersist) persistSpeakerState(&snap, gen);
        AudioObjectPropertyAddress changed[1] = {
            {kAudioBooleanControlPropertyValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain}
        };
        if (gHost) gHost->PropertiesChanged(gHost, o, 1, changed);
        return 0;
    }
    if ((o == kOutStream || o == kInStream || o == kDpOutStream || o == kHphOutStream) &&
        (a->mSelector == kAudioStreamPropertyVirtualFormat || a->mSelector == kAudioStreamPropertyPhysicalFormat)) {
        const AudioStreamBasicDescription *f = data;
        const UInt32 wantCh = (o == kInStream) ? inChannels() : 2u;
        return size >= sizeof *f && f->mSampleRate == kRate && f->mChannelsPerFrame == wantCh ? 0 : kAudioDeviceUnsupportedFormatError;
    }
    if ((o == kDevice || o == kMicDevice || o == kDpDevice || o == kHphDevice) && a->mSelector == kAudioDevicePropertyNominalSampleRate)
        return size >= sizeof(Float64) && *(const Float64 *)data == kRate ? 0 : kAudioDeviceUnsupportedFormatError;
    if ((o == kDevice || o == kMicDevice || o == kDpDevice || o == kHphDevice) && a->mSelector == kPadPropBufferFrameSize && size >= sizeof(UInt32)) {
        UInt32 bf = *(const UInt32 *)data;
        if (bf < 64u || bf > 4096u) return kAudioDeviceUnsupportedFormatError;
        gBufferFrames = bf;
        return 0;
    }
    if ((o == kDevice || o == kMicDevice || o == kDpDevice || o == kHphDevice) && a->mSelector == kPadPropHogMode)
        return size >= sizeof(pid_t) ? 0 : kAudioHardwareBadPropertySizeError;
    if ((o == kOutStream || o == kInStream || o == kDpOutStream || o == kHphOutStream) && a->mSelector == kAudioStreamPropertyIsActive) {
        if (size < sizeof(UInt32)) return kAudioHardwareBadPropertySizeError;
        if (o == kInStream) {
            const bool active = *(const UInt32 *)data != 0;
            pthread_mutex_lock(&gLock);
            const bool changed = atomic_exchange(&gInputActive, active) != active;
            syncInput();
            pthread_mutex_unlock(&gLock);
            if (changed && gHost) gHost->PropertiesChanged(gHost, o, 1, a);
        }
        return 0;
    }
    return kAudioHardwareUnknownPropertyError;
}

static OSStatus SetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a, UInt32 qs,
                                const void *q, UInt32 size, const void *data) {
    (void)d; (void)pid; (void)qs; (void)q;
    const OSStatus r = setProperty(o, a, size, data);
    trace(o, a, 1, r);
    return r;
}

static Boolean HasProperty(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a) {
    UInt32 size = 0;
    return GetPropertyDataSize(d, o, pid, a, 0, NULL, &size) == 0;
}

static OSStatus GetPropertyDataSize(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a,
                                    UInt32 qs, const void *q, UInt32 *size) {
    if (!a || !size) return kAudioHardwareBadObjectError;
    const AudioObjectPropertySelector s = a->mSelector;
    if (s == kAudioSelectorControlPropertyItemName && (o == kOutDataSource || o == kMicDataSource) && (!q || qs == 0)) {
        *size = sizeof(CFStringRef);
        return 0;
    }
    if (s == kAudioDevicePropertyDataSourceNameForIDCFString &&
        ((o == kDevice && a->mScope != kAudioObjectPropertyScopeInput) ||
         (o == kMicDevice && a->mScope != kAudioObjectPropertyScopeOutput))) {
        *size = sizeof(AudioValueTranslation);
        return 0;
    }
    UInt8 scratch[1024];
    UInt32 written = 0;
    OSStatus r = GetPropertyData(d, o, pid, a, qs, q, sizeof scratch, &written, scratch);
    if (r == 0) *size = written;
    return r;
}

static UInt32 objects(AudioObjectID o, AudioObjectPropertyScope scope, AudioObjectID *list) {
    UInt32 n = 0;
    if (o == kPlugIn) {
        list[n++] = kDevice;
        if (micAvailable()) list[n++] = kMicDevice;
        if (dpAvailable()) list[n++] = kDpDevice;
        if (hphAvailable()) list[n++] = kHphDevice;
    } else if (o == kDevice) {
        if (scope != kAudioObjectPropertyScopeInput) {
            list[n++] = kOutStream;
            list[n++] = kVolume;
            list[n++] = kMute;
            list[n++] = kVolumeL;
            list[n++] = kVolumeR;
            list[n++] = kOutDataSource;
        }
    } else if (o == kMicDevice) {
        if (scope != kAudioObjectPropertyScopeOutput) {
            list[n++] = kInStream;
            list[n++] = kInVolume;
            list[n++] = kInMute;
            list[n++] = kMicDataSource;
        }
    } else if (o == kDpDevice) {
        if (scope != kAudioObjectPropertyScopeInput) {
            list[n++] = kDpOutStream;
            list[n++] = kDpVolume;
            list[n++] = kDpMute;
        }
    } else if (o == kHphDevice) {
        if (scope != kAudioObjectPropertyScopeInput) {
            list[n++] = kHphOutStream;
            list[n++] = kHphVolume;
            list[n++] = kHphMute;
        }
    }
    return n;
}

static CFStringRef dpDeviceName(void) {
    if (gDpCtl && gDpCtl->dp_name[0]) {
        CFStringRef s = CFStringCreateWithCString(kCFAllocatorDefault, gDpCtl->dp_name, kCFStringEncodingUTF8);
        if (s) return s;
    }
    return CFSTR("DisplayPort Audio");
}

static OSStatus propertyData(AudioObjectID o, const AudioObjectPropertyAddress *a, UInt32 qs, const void *q, UInt32 inDataSize,
                             UInt32 *outDataSize, void *outData) {
    if (!a || !outDataSize || (inDataSize > 0 && !outData)) return kAudioHardwareBadPropertySizeError;
    const AudioObjectPropertySelector s = a->mSelector;
    if (o <= kMaxObject && (s == kAudioObjectPropertyCustomPropertyInfoList || ((s == kAudioPlugInPropertyBoxList ||
        s == kAudioPlugInPropertyClockDeviceList) && o == kPlugIn) ||
        ((s == 'taps') && (o == kOutStream || o == kInStream || o == kDpOutStream || o == kHphOutStream)))) {
        *outDataSize = 0;
        return 0;
    }
    switch (o) {
    case kPlugIn:
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioObjectClassID);
        case kAudioObjectPropertyClass: REPLY(AudioClassID, kAudioPlugInClassID);
        case kAudioObjectPropertyOwner: REPLY(AudioObjectID, kAudioObjectUnknown);
        case kAudioObjectPropertyManufacturer: REPLY_STR("UniXNU");
        case kAudioObjectPropertyOwnedObjects:
        case kAudioPlugInPropertyDeviceList: {
            AudioObjectID list[4];
            UInt32 n = objects(kPlugIn, kAudioObjectPropertyScopeGlobal, list);
            UInt32 out = 0;
            for (UInt32 i = 0; i < n && (out + 1) * sizeof(AudioObjectID) <= inDataSize; ++i)
                ((AudioObjectID *)outData)[out++] = list[i];
            *outDataSize = out * (UInt32)sizeof(AudioObjectID);
            return 0;
        }
        case kAudioPlugInPropertyTranslateUIDToDevice: {
            CFStringRef uid = (q && qs >= sizeof(CFStringRef)) ? *(const CFStringRef *)q : NULL;
            AudioObjectID id = kAudioObjectUnknown;
            if (uid && CFStringCompare(uid, CFSTR(kDeviceUID), 0) == kCFCompareEqualTo) id = kDevice;
            else if (uid && micAvailable() && CFStringCompare(uid, CFSTR(kMicDeviceUID), 0) == kCFCompareEqualTo) id = kMicDevice;
            else if (uid && dpAvailable() && CFStringCompare(uid, CFSTR(kDpDeviceUID), 0) == kCFCompareEqualTo) id = kDpDevice;
            else if (uid && hphAvailable() && CFStringCompare(uid, CFSTR(kHphDeviceUID), 0) == kCFCompareEqualTo) id = kHphDevice;
            REPLY(AudioObjectID, id);
        }
        case kAudioPlugInPropertyResourceBundle: REPLY_STR("");
        default: return kAudioHardwareUnknownPropertyError;
        }
    case kDevice:
    case kMicDevice:
    case kDpDevice:
    case kHphDevice: {
        const int isMic = (o == kMicDevice);
        const int isDp = (o == kDpDevice);
        const int isHph = (o == kHphDevice);
        const int isOutOnly = !isMic;
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioObjectClassID);
        case kAudioObjectPropertyClass: REPLY(AudioClassID, kAudioDeviceClassID);
        case kAudioObjectPropertyOwner: REPLY(AudioObjectID, kPlugIn);
        case kAudioObjectPropertyName:
            if (isMic) REPLY_STR("OnePlus Pad Pro Microphone");
            if (isDp) REPLY(CFStringRef, dpDeviceName());
            if (isHph) REPLY_STR("External Headphones");
            REPLY_STR("OnePlus Pad Pro Speakers");
        case kAudioObjectPropertyManufacturer: REPLY_STR("UniXNU");
        case kAudioDevicePropertyDeviceUID:
            if (isMic) REPLY_STR(kMicDeviceUID);
            if (isDp) REPLY_STR(kDpDeviceUID);
            if (isHph) REPLY_STR(kHphDeviceUID);
            REPLY_STR(kDeviceUID);
        case kAudioDevicePropertyModelUID:
            if (isMic) REPLY_STR(kMicModelUID);
            if (isDp) REPLY_STR(kDpModelUID);
            if (isHph) REPLY_STR(kHphModelUID);
            REPLY_STR(kModelUID);
        case kAudioObjectPropertyModelName:
            if (isMic) REPLY_STR("OnePlus Pad Pro Microphone");
            if (isDp) REPLY_STR("DisplayPort Audio");
            if (isHph) REPLY_STR("External Headphones");
            REPLY_STR("OnePlus Pad Pro Speakers");
        case kAudioObjectPropertySerialNumber:
            if (isMic) REPLY_STR("0004");
            if (isDp) REPLY_STR("0002");
            if (isHph) REPLY_STR("0003");
            REPLY_STR("0001");
        case kAudioObjectPropertyFirmwareVersion: REPLY_STR("1.0");
        case kAudioObjectPropertyIdentify: REPLY(UInt32, 0);
        case 'accs': REPLY(UInt32, 0);
        case 'auto': REPLY(UInt32, 0);
        case kAudioObjectPropertyElementName: REPLY_STR("");
        case kAudioDevicePropertyConfigurationApplication: REPLY_STR("com.apple.Preferences");
        case kAudioDevicePropertyTransportType:
            REPLY(UInt32, isDp ? kAudioDeviceTransportTypeDisplayPort :
                          isHph ? kAudioDeviceTransportTypeUSB :
                          kAudioDeviceTransportTypeBuiltIn);
        case kPadPropHogMode:
            REPLY(pid_t, -1);
        case kAudioDevicePropertyRelatedDevices:
            if (o == kDevice || o == kMicDevice) {
                const AudioObjectID rel[2] = { kDevice, kMicDevice };
                const UInt32 count = micAvailable() ? 2u : 1u;
                UInt32 out = 0;
                for (UInt32 i = 0; i < count && (out + 1) * sizeof(AudioObjectID) <= inDataSize; ++i)
                    ((AudioObjectID *)outData)[out++] = rel[i];
                *outDataSize = out * (UInt32)sizeof(AudioObjectID);
                return 0;
            }
            REPLY(AudioObjectID, o);
        case kAudioDevicePropertyClockDomain: REPLY(UInt32, 0);
        case kAudioDevicePropertyDeviceIsAlive:
            REPLY(UInt32, isDp ? (UInt32)dpAvailable() : isHph ? (UInt32)hphAvailable() :
                          isMic ? (UInt32)micAvailable() : 1u);
        case kAudioDevicePropertyDeviceIsRunning:
            REPLY(UInt32, (isMic ? gMicIoUsers : isDp ? gDpIoUsers : isHph ? gHphIoUsers : gIoUsers) > 0);
        case kAudioDevicePropertyDeviceCanBeDefaultDevice:
            if (isMic && !micAvailable()) REPLY(UInt32, 0);
            if (isMic && a->mScope == kAudioObjectPropertyScopeOutput) REPLY(UInt32, 0);
            if (isOutOnly && a->mScope == kAudioObjectPropertyScopeInput) REPLY(UInt32, 0);
            REPLY(UInt32, 1);
        case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice:
            if (isMic && !micAvailable()) REPLY(UInt32, 0);
            if (isMic && a->mScope == kAudioObjectPropertyScopeOutput) REPLY(UInt32, 0);
            if (isOutOnly && a->mScope == kAudioObjectPropertyScopeInput) REPLY(UInt32, 0);
            REPLY(UInt32, 1);
        case kAudioDevicePropertyLatency: REPLY(UInt32, latencyFrames(isMic ? kAudioObjectPropertyScopeInput : a->mScope));
        case kAudioDevicePropertySafetyOffset:
            /* Mic capture normally publishes 10 ms batches. Allow one
             * period for the batch to complete and one for delivery jitter.
             * Playback keeps its shorter write-ahead margin. */
            REPLY(UInt32, isMic ? 2u * SHENG_AUDIO_PERIOD_FRAMES : PAD_AUDIO_SAFETY_OFFSET_FRAMES);
        case kAudioDevicePropertyNominalSampleRate: REPLY(Float64, kRate);
        case kAudioDevicePropertyAvailableNominalSampleRates: REPLY(AudioValueRange, ((AudioValueRange){kRate, kRate}));
        case kPadPropBufferFrameSize: REPLY(UInt32, gBufferFrames);
        case kPadPropBufferFrameSizeRange: REPLY(AudioValueRange, ((AudioValueRange){64.0, 4096.0}));
        case kAudioDevicePropertyIsHidden: REPLY(UInt32, 0);
        case kAudioDevicePropertyZeroTimeStampPeriod: REPLY(UInt32, kZeroPeriod);
        case kAudioDevicePropertyClockIsStable: REPLY(UInt32, 1);
        case kAudioDevicePropertyClockAlgorithm: REPLY(UInt32, kAudioDeviceClockAlgorithmRaw);
        case kAudioDevicePropertyPreferredChannelsForStereo: {
            if (inDataSize < 2 * sizeof(UInt32)) return kAudioHardwareBadPropertySizeError;
            const UInt32 ch = isMic ? inChannels() : 2u;
            ((UInt32 *)outData)[0] = 1;
            ((UInt32 *)outData)[1] = ch >= 2 ? 2 : 1;
            *outDataSize = 2 * sizeof(UInt32);
            return 0;
        }
        case kAudioDevicePropertyPreferredChannelLayout: {
            const UInt32 channels = isMic ? inChannels() : 2u;
            const UInt32 bytes = (UInt32)(offsetof(AudioChannelLayout, mChannelDescriptions) + channels * sizeof(AudioChannelDescription));
            if (inDataSize < bytes) return kAudioHardwareBadPropertySizeError;
            AudioChannelLayout *l = outData;
            memset(l, 0, bytes);
            l->mChannelLayoutTag = kAudioChannelLayoutTag_UseChannelDescriptions;
            l->mNumberChannelDescriptions = channels;
            l->mChannelDescriptions[0].mChannelLabel = channels == 1 ? kAudioChannelLabel_Mono : kAudioChannelLabel_Left;
            if (channels == 2) l->mChannelDescriptions[1].mChannelLabel = kAudioChannelLabel_Right;
            *outDataSize = bytes;
            return 0;
        }
        case kAudioDevicePropertyDataSource:
        case kAudioDevicePropertyDataSources:
            if ((o != kDevice && o != kMicDevice) ||
                (isMic && a->mScope == kAudioObjectPropertyScopeOutput) ||
                (!isMic && a->mScope == kAudioObjectPropertyScopeInput)) {
                return kAudioHardwareUnknownPropertyError;
            }
            REPLY(UInt32, isMic ? kPadDataSourceInternalMic : kPadDataSourceInternalSpeaker);
        case kAudioDevicePropertyDataSourceNameForIDCFString: {
            if ((o != kDevice && o != kMicDevice) ||
                (isMic && a->mScope == kAudioObjectPropertyScopeOutput) ||
                (!isMic && a->mScope == kAudioObjectPropertyScopeInput)) {
                return kAudioHardwareUnknownPropertyError;
            }
            if (inDataSize < sizeof(AudioValueTranslation)) return kAudioHardwareBadPropertySizeError;
            AudioValueTranslation *tv = (AudioValueTranslation *)outData;
            if (!tv->mInputData || tv->mInputDataSize < sizeof(UInt32)) {
                return kAudioHardwareBadPropertySizeError;
            }
            if (!tv->mOutputData || tv->mOutputDataSize < sizeof(CFStringRef)) {
                return kAudioHardwareBadPropertySizeError;
            }
            const UInt32 itemId = isMic ? kPadDataSourceInternalMic : kPadDataSourceInternalSpeaker;
            if (*(const UInt32 *)tv->mInputData != itemId) {
                return kAudioHardwareIllegalOperationError;
            }
            CFStringRef name = isMic ? CFSTR("OnePlus Pad Pro Microphone") : CFSTR("OnePlus Pad Pro Speakers");
            CFRetain(name);
            *(CFStringRef *)tv->mOutputData = name;
            tv->mOutputDataSize = sizeof(CFStringRef);
            *outDataSize = sizeof(AudioValueTranslation);
            return 0;
        }
        case kAudioObjectPropertyOwnedObjects:
        case kAudioDevicePropertyStreams:
        case kAudioObjectPropertyControlList: {
            AudioObjectID list[12];
            UInt32 n = objects(o, a->mScope, list), out = 0;
            for (UInt32 i = 0; i < n; ++i) {
                const int isStream = (list[i] == kOutStream || list[i] == kInStream ||
                                      list[i] == kDpOutStream || list[i] == kHphOutStream);
                if (s == kAudioDevicePropertyStreams && !isStream) continue;
                if (s == kAudioObjectPropertyControlList && isStream) continue;
                if ((out + 1) * sizeof(AudioObjectID) > inDataSize) break;
                ((AudioObjectID *)outData)[out++] = list[i];
            }
            *outDataSize = out * (UInt32)sizeof(AudioObjectID);
            return 0;
        }
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    case kOutStream:
    case kInStream:
    case kDpOutStream:
    case kHphOutStream: {
        const UInt32 channels = (o == kInStream) ? inChannels() : 2u;
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioObjectClassID);
        case kAudioObjectPropertyClass: REPLY(AudioClassID, kAudioStreamClassID);
        case kAudioObjectPropertyOwner:
            REPLY(AudioObjectID, o == kInStream ? kMicDevice :
                                 o == kDpOutStream ? kDpDevice :
                                 o == kHphOutStream ? kHphDevice : kDevice);
        case kAudioObjectPropertyName:
            if (o == kOutStream) REPLY_STR("Speaker");
            if (o == kDpOutStream) REPLY_STR("DisplayPort Output");
            if (o == kHphOutStream) REPLY_STR("External Headphones");
            REPLY_STR("Microphone");
        case kAudioObjectPropertyOwnedObjects: *outDataSize = 0; return 0;
        case kAudioStreamPropertyIsActive: REPLY(UInt32, o == kInStream ? gInputActive : 1);
        case kAudioStreamPropertyDirection: REPLY(UInt32, o == kInStream);
        case kAudioStreamPropertyTerminalType:
            REPLY(UInt32, o == kInStream ? kAudioStreamTerminalTypeMicrophone :
                          o == kDpOutStream ? kAudioStreamTerminalTypeDisplayPort :
                          o == kHphOutStream ? kAudioStreamTerminalTypeHeadphones :
                          kAudioStreamTerminalTypeSpeaker);
        case kAudioStreamPropertyStartingChannel: REPLY(UInt32, 1);
        case kAudioStreamPropertyLatency: REPLY(UInt32, 0);
        case kAudioStreamPropertyVirtualFormat:
        case kAudioStreamPropertyPhysicalFormat: REPLY(AudioStreamBasicDescription, format(channels));
        case kAudioStreamPropertyAvailableVirtualFormats:
        case kAudioStreamPropertyAvailablePhysicalFormats: {
            AudioStreamRangedDescription r = {format(channels), {kRate, kRate}};
            REPLY(AudioStreamRangedDescription, r);
        }
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    case kVolume:
    case kVolumeL:
    case kVolumeR:
    case kInVolume:
    case kDpVolume:
    case kHphVolume: {
        const Float32 vol = (o == kDpVolume) ? gDpVolume :
                            (o == kHphVolume) ? gHphVolume :
                            (o == kVolumeL) ? gVolumeL :
                            (o == kVolumeR) ? gVolumeR :
                            (o == kInVolume) ? gInVolume : gVolume;
        const int isIn = (o == kInVolume);
        const AudioObjectPropertyElement elem =
            (o == kVolumeL) ? 1u : (o == kVolumeR) ? 2u : kAudioObjectPropertyElementMain;
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioLevelControlClassID);
        case kAudioObjectPropertyClass: REPLY(AudioClassID, kAudioVolumeControlClassID);
        case kAudioObjectPropertyOwner:
            REPLY(AudioObjectID, o == kInVolume ? kMicDevice :
                                 o == kDpVolume ? kDpDevice :
                                 o == kHphVolume ? kHphDevice : kDevice);
        case kAudioObjectPropertyOwnedObjects: *outDataSize = 0; return 0;
        case kAudioControlPropertyScope:
            REPLY(AudioObjectPropertyScope, isIn ? kAudioObjectPropertyScopeInput : kAudioObjectPropertyScopeOutput);
        case kAudioControlPropertyElement: REPLY(AudioObjectPropertyElement, elem);
        case kAudioLevelControlPropertyScalarValue: REPLY(Float32, vol);
        case kAudioLevelControlPropertyDecibelValue: REPLY(Float32, isIn ? inToDb(vol) : toDb(vol));
        case kAudioLevelControlPropertyDecibelRange:
            REPLY(AudioValueRange, isIn ? ((AudioValueRange){-24.0, 12.0}) : ((AudioValueRange){kMinDb, 0.0}));
        case kAudioLevelControlPropertyConvertScalarToDecibels:
            if (inDataSize < sizeof(Float32)) return kAudioHardwareBadPropertySizeError;
            *(Float32 *)outData = isIn ? inToDb(*(Float32 *)outData) : toDb(*(Float32 *)outData);
            *outDataSize = sizeof(Float32);
            return 0;
        case kAudioLevelControlPropertyConvertDecibelsToScalar:
            if (inDataSize < sizeof(Float32)) return kAudioHardwareBadPropertySizeError;
            *(Float32 *)outData = isIn ? inToScalar(*(Float32 *)outData) : toScalar(*(Float32 *)outData);
            *outDataSize = sizeof(Float32);
            return 0;
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    case kMute:
    case kInMute:
    case kDpMute:
    case kHphMute: {
        const UInt32 muted = (o == kDpMute) ? gDpMute :
                             (o == kHphMute) ? gHphMute :
                             (o == kInMute) ? gInMute : gMute;
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioBooleanControlClassID);
        case kAudioObjectPropertyClass: REPLY(AudioClassID, kAudioMuteControlClassID);
        case kAudioObjectPropertyOwner:
            REPLY(AudioObjectID, o == kInMute ? kMicDevice :
                                 o == kDpMute ? kDpDevice :
                                 o == kHphMute ? kHphDevice : kDevice);
        case kAudioObjectPropertyOwnedObjects: *outDataSize = 0; return 0;
        case kAudioControlPropertyScope:
            REPLY(AudioObjectPropertyScope, (o == kInMute) ? kAudioObjectPropertyScopeInput : kAudioObjectPropertyScopeOutput);
        case kAudioControlPropertyElement: REPLY(AudioObjectPropertyElement, kAudioObjectPropertyElementMain);
        case kAudioBooleanControlPropertyValue: REPLY(UInt32, muted);
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    case kOutDataSource:
    case kMicDataSource: {
        const int isMicSrc = (o == kMicDataSource);
        const UInt32 itemId = isMicSrc ? kPadDataSourceInternalMic : kPadDataSourceInternalSpeaker;
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioSelectorControlClassID);
        case kAudioObjectPropertyClass: REPLY(AudioClassID, kAudioDataSourceControlClassID);
        case kAudioObjectPropertyOwner: REPLY(AudioObjectID, isMicSrc ? kMicDevice : kDevice);
        case kAudioObjectPropertyOwnedObjects: *outDataSize = 0; return 0;
        case kAudioControlPropertyScope:
            REPLY(AudioObjectPropertyScope, isMicSrc ? kAudioObjectPropertyScopeInput : kAudioObjectPropertyScopeOutput);
        case kAudioControlPropertyElement: REPLY(AudioObjectPropertyElement, kAudioObjectPropertyElementMain);
        case kAudioSelectorControlPropertyCurrentItem:
        case kAudioSelectorControlPropertyAvailableItems:
            REPLY(UInt32, itemId);
        case kAudioSelectorControlPropertyItemName: {
            if (!q || qs < sizeof(UInt32)) return kAudioHardwareBadPropertySizeError;
            if (*(const UInt32 *)q != itemId) return kAudioHardwareIllegalOperationError;
            if (inDataSize < sizeof(CFStringRef)) return kAudioHardwareBadPropertySizeError;
            CFStringRef name = isMicSrc ? CFSTR("OnePlus Pad Pro Microphone") : CFSTR("OnePlus Pad Pro Speakers");
            CFRetain(name);
            *(CFStringRef *)outData = name;
            *outDataSize = sizeof(CFStringRef);
            return 0;
        }
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    default:
        return kAudioHardwareBadObjectError;
    }
}

static OSStatus GetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a, UInt32 qs,
                                const void *q, UInt32 inDataSize, UInt32 *outDataSize, void *outData) {
    (void)d; (void)pid;
    const OSStatus r = propertyData(o, a, qs, q, inDataSize, outDataSize, outData);
    trace(o, a, 0, r);
    return r;
}

static void setClock(unsigned idx, uint64_t anchor) {
    PadAudioClkSnapshot initial = {0, anchor};
    gLocalAnchor[idx] = 0;
    __atomic_store(&gLastValidClk[idx], &initial, __ATOMIC_RELEASE);
    gLocalAnchor[idx] = anchor;
}

static OSStatus StartIO(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client) {
    (void)d; (void)client;
    if (o != kDevice && o != kMicDevice && o != kDpDevice && o != kHphDevice) return kAudioHardwareBadObjectError;
    pthread_mutex_lock(&gLock);
    OSStatus r = 0;
    if (o == kDevice) {
        if (gIoUsers++ == 0) {
            /* The speaker is always advertised. Do not wait for SPF, a
             * microphone, or a service that has not registered yet. */
            setClock(PadAudioClkSpeaker, mach_absolute_time());
            if (!gControl && !gWatchStarted) (void)connectService();
            attachSpeaker();
        }
    } else if (o == kMicDevice) {
        if (!gControl && !gWatchStarted) (void)connectService();
        if (!gControl || !gIn) {
            r = kAudioHardwareNotRunningError;
        } else if (gMicIoUsers++ == 0) {
            setClock(PadAudioClkMic, mach_absolute_time());
            attachMic();
        }
    } else {
        const bool dp = o == kDpDevice;
        atomic_uint *users = dp ? &gDpIoUsers : &gHphIoUsers;
        if (!*users) {
            const uint64_t anchor = mach_absolute_time();
            if (!gControl || !(dp ? dpAvailable() : hphAvailable()) ||
                call(dp ? PadAudioStartDpOutput : PadAudioStartHphOutput) != KERN_SUCCESS)
                r = kAudioHardwareNotRunningError;
            else
                setClock(dp ? PadAudioClkDp : PadAudioClkHph, anchor);
        }
        if (!r) ++*users;
    }
    pthread_mutex_unlock(&gLock);
    return r;
}

static OSStatus StopIO(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client) {
    (void)d; (void)client;
    pthread_mutex_lock(&gLock);
    if (o == kDevice && gIoUsers && --gIoUsers == 0) {
        if (atomic_exchange(&gSpeakerOffset, UINT64_MAX) != UINT64_MAX)
            call(ShengAudioStopOutput);
        setClock(PadAudioClkSpeaker, 0);
    } else if (o == kMicDevice && gMicIoUsers && --gMicIoUsers == 0) {
        syncInput();
        setClock(PadAudioClkMic, 0);
    } else if (o == kDpDevice && gDpIoUsers && --gDpIoUsers == 0) {
        call(PadAudioStopDpOutput);
        setClock(PadAudioClkDp, 0);
    } else if (o == kHphDevice && gHphIoUsers && --gHphIoUsers == 0) {
        call(PadAudioStopHphOutput);
        setClock(PadAudioClkHph, 0);
    }
    pthread_mutex_unlock(&gLock);
    return 0;
}

static OSStatus GetZeroTimeStamp(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client, Float64 *sampleTime, UInt64 *hostTime, UInt64 *seed) {
    (void)d; (void)client;
    if (!sampleTime || !hostTime || !seed) return kAudioHardwareBadObjectError;
    if (o != kDevice && o != kMicDevice && o != kDpDevice && o != kHphDevice) return kAudioHardwareBadObjectError;
    const unsigned idx = (o == kMicDevice) ? PadAudioClkMic : (o == kDpDevice) ? PadAudioClkDp : (o == kHphDevice) ? PadAudioClkHph : PadAudioClkSpeaker;
    const uint64_t anchor = gLocalAnchor[idx];
    if (!anchor) return kAudioHardwareNotRunningError;
    const uint64_t offset = (o == kDevice) ? gSpeakerOffset : (o == kMicDevice) ? gMicOffset : 0;
    const PadAudioClockEntry *entry = offset != UINT64_MAX && gControl ? &gClk[idx] : NULL;
    const PadAudioClkSnapshot dma = padAudioDmaStamp(entry, anchor);
    const uint64_t period = (uint64_t)(gHostTicksPerFrame * kZeroPeriod + 0.5);
    PadAudioClkSnapshot last;
    __atomic_load(&gLastValidClk[idx], &last, __ATOMIC_ACQUIRE);
    if (anchor != gLocalAnchor[idx]) return kAudioHardwareNotRunningError;
    PadAudioClkSnapshot next = padAudioAdvance(last, dma, offset, mach_absolute_time(), period);
    /* A competing client may have published a newer pair. Return that
     * winner on contention, without spinning on an audio callback. */
    if (next.sample != last.sample &&
        __atomic_compare_exchange(&gLastValidClk[idx], &last, &next, false,
                                  __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) last = next;
    if (anchor != gLocalAnchor[idx]) return kAudioHardwareNotRunningError;
    *sampleTime = (Float64)last.sample;
    *hostTime = last.host;
    *seed = anchor;
    return 0;
}

static OSStatus WillDoIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client, UInt32 op, Boolean *will, Boolean *inPlace) {
    (void)d; (void)client;
    if (!will || !inPlace) return kAudioHardwareBadObjectError;
    if (o == kMicDevice) *will = (op == kAudioServerPlugInIOOperationReadInput);
    else *will = (op == kAudioServerPlugInIOOperationWriteMix);
    *inPlace = true;
    return 0;
}

static OSStatus BeginIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client, UInt32 op, UInt32 frames, const AudioServerPlugInIOCycleInfo *info) {
    (void)d; (void)o; (void)client; (void)op; (void)frames; (void)info; return 0;
}

static inline Float32 nextTpdf(uint32_t *st) {
    uint32_t x = *st;
    x ^= x << 13; x ^= x >> 17; x ^= x << 5;
    const Float32 r1 = (Float32)(x & 0xFFFFu) * (1.0f / 65536.0f);
    x ^= x << 13; x ^= x >> 17; x ^= x << 5;
    const Float32 r2 = (Float32)(x & 0xFFFFu) * (1.0f / 65536.0f);
    *st = x;
    return r1 - r2;
}

static inline int16_t toS16Dither(Float32 v, uint32_t *rng) {
    const Float32 scaled = v * 32767.0f + nextTpdf(rng);
    const int32_t iv = (int32_t)lroundf(scaled);
    return (int16_t)(iv > 32767 ? 32767 : iv < -32768 ? -32768 : iv);
}

/* Lock-free atomic stereo-pair saturating mix (DP & External Headphones, TPDF dithered) */
static inline void mixStereoAtomic(int16_t *dstPair, Float32 fl, Float32 fr, uint32_t *rng) {
    const int32_t dl = (int32_t)toS16Dither(fl, rng);
    const int32_t dr = (int32_t)toS16Dither(fr, rng);
    if (dl == 0 && dr == 0) return;
    _Atomic uint32_t *slot = (_Atomic uint32_t *)(void *)dstPair;
    uint32_t oldv = atomic_load_explicit(slot, memory_order_relaxed);
    for (;;) {
        int32_t l = (int32_t)(int16_t)(oldv & 0xFFFFu) + dl;
        int32_t r = (int32_t)(int16_t)(oldv >> 16) + dr;
        if (l > 32767) l = 32767; else if (l < -32768) l = -32768;
        if (r > 32767) r = 32767; else if (r < -32768) r = -32768;
        const uint32_t newv = ((uint32_t)(uint16_t)(int16_t)l) |
                              (((uint32_t)(uint16_t)(int16_t)r) << 16);
        if (atomic_compare_exchange_weak_explicit(slot, &oldv, newv,
                                                  memory_order_acq_rel,
                                                  memory_order_relaxed)) {
            break;
        }
    }
}

/* Lock-free atomic Q28 stereo accumulation (+18 dB multi-client mix headroom) */
static inline void mixStereoQ28Atomic(int32_t *dstPair, Float32 fl, Float32 fr) {
    if (fl == 0.0f && fr == 0.0f) return;
    if (fl >  4.0f) fl =  4.0f; else if (fl < -4.0f) fl = -4.0f;
    if (fr >  4.0f) fr =  4.0f; else if (fr < -4.0f) fr = -4.0f;
    const int32_t dl = (int32_t)llroundf(fl * 268435456.0f);
    const int32_t dr = (int32_t)llroundf(fr * 268435456.0f);
    if (dl) __atomic_fetch_add(&dstPair[0], dl, __ATOMIC_ACQ_REL);
    if (dr) __atomic_fetch_add(&dstPair[1], dr, __ATOMIC_ACQ_REL);
}

static inline void atomicMaxU64(volatile uint64_t *target, uint64_t val) {
    uint64_t cur = __atomic_load_n(target, __ATOMIC_RELAXED);
    while (val > cur && !__atomic_compare_exchange_n(target, &cur, val, 1, __ATOMIC_RELEASE, __ATOMIC_RELAXED)) {
    }
}

static OSStatus DoIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, AudioObjectID stream, UInt32 client, UInt32 op, UInt32 frames,
                              const AudioServerPlugInIOCycleInfo *info, void *main, void *secondary) {
    (void)d; (void)client; (void)secondary;
    if (!info || !main) return 0;
    const uint64_t offset = (o == kDevice) ? gSpeakerOffset : (o == kMicDevice) ? gMicOffset : 0;
    if (!gControl || offset == UINT64_MAX ||
        (op == kAudioServerPlugInIOOperationReadInput && (!gInputActive || !gInputStarted))) {
        if (op == kAudioServerPlugInIOOperationReadInput && stream == kInStream)
            memset(main, 0, (size_t)frames * inChannels() * sizeof(Float32));
        return 0;
    }
    const uint64_t host = mach_absolute_time();
    const uint64_t anchor = (o == kMicDevice)
        ? ((gClk && gClk[PadAudioClkMic].anchor_host) ? gClk[PadAudioClkMic].anchor_host : gControl->in_anchor_host)
        : ((gClk && gClk[PadAudioClkSpeaker].anchor_host) ? gClk[PadAudioClkSpeaker].anchor_host : gControl->out_anchor_host);
    const int64_t nowFrames = host > anchor ? (int64_t)((Float64)(host - anchor) / gHostTicksPerFrame) : 0;
    ShengAudioDiag *diag = (ShengAudioDiag *)((uint8_t *)gControl + SHENG_AUDIO_DIAG_OFFSET);
    if (op == kAudioServerPlugInIOOperationWriteMix && stream == kOutStream) {
        const int32_t ahead = (int32_t)((int64_t)info->mOutputTime.mSampleTime - (int64_t)offset - nowFrames);
        const int32_t skew = (int32_t)((int64_t)info->mCurrentTime.mSampleTime - (int64_t)offset - nowFrames);
        const uint32_t prevW = __atomic_fetch_add(&diag->writes, 1u, __ATOMIC_RELAXED);
        if (!prevW || skew < diag->skew_min) diag->skew_min = skew;
        if (!prevW || skew > diag->skew_max) diag->skew_max = skew;
        if (!prevW || ahead < diag->ahead_min) diag->ahead_min = ahead;
        if (!prevW || ahead > diag->ahead_max) diag->ahead_max = ahead;
        diag->io_frames = frames;
        const Float32 *src = main;
        const int64_t first = (int64_t)info->mOutputTime.mSampleTime - (int64_t)offset;
        if (first <= -(int64_t)frames) return 0;
        uint64_t t = first < 0 ? 0 : (uint64_t)first;
        Float32 peak = 0;
        for (UInt32 i = 0; i < 2 * frames; ++i) { const Float32 v = fabsf(src[i]); if (v > peak) peak = v; }
        const UInt32 p = (UInt32)(fminf(peak, 1.0f) * 32767.0f);
        if (p > diag->mix_peak) diag->mix_peak = p;
        const UInt32 startIdx = first < 0 ? (UInt32)-first : 0;
        if (gOutQ28) {
            for (UInt32 i = startIdx; i < frames; ++i, ++t) {
                mixStereoQ28Atomic(gOutQ28 + 2 * (t % SHENG_AUDIO_RING_FRAMES), src[2 * i], src[2 * i + 1]);
            }
        } else {
            uint32_t rng = atomic_fetch_add(&gDitherRng, 0x9e3779b9u) ^ (uint32_t)host;
            const Float32 gl = gMute ? 0.0f : (gainFor(gVolume) * gainFor(gVolumeL));
            const Float32 gr = gMute ? 0.0f : (gainFor(gVolume) * gainFor(gVolumeR));
            for (UInt32 i = startIdx; i < frames; ++i, ++t) {
                mixStereoAtomic(gOut + 2 * (t % SHENG_AUDIO_RING_FRAMES), src[2 * i] * gl, src[2 * i + 1] * gr, &rng);
            }
        }
        atomicMaxU64(&gControl->out_written, t);
        __atomic_store_n(&gControl->out_written_host, host, __ATOMIC_RELEASE);
    } else if (op == kAudioServerPlugInIOOperationWriteMix && stream == kDpOutStream && gDpOut && gDpCtl) {
        __atomic_fetch_add(&gDpCtl->dp_writes, 1u, __ATOMIC_RELAXED);
        const Float32 *src = main;
        uint64_t t = (uint64_t)info->mOutputTime.mSampleTime;
        const Float32 g = gDpMute ? 0.0f : gainFor(gDpVolume);
        uint32_t rng = atomic_fetch_add(&gDitherRng, 0x9e3779b9u) ^ (uint32_t)host;
        Float32 peak = 0;
        for (UInt32 i = 0; i < 2 * frames; ++i) { const Float32 v = fabsf(src[i]); if (v > peak) peak = v; }
        const UInt32 p = (UInt32)(fminf(peak, 1.0f) * 32767.0f);
        if (p > gDpCtl->dp_mix_peak) gDpCtl->dp_mix_peak = p;
        for (UInt32 i = 0; i < frames; ++i, ++t) {
            mixStereoAtomic(gDpOut + 2 * (t % SHENG_AUDIO_RING_FRAMES), src[2 * i] * g, src[2 * i + 1] * g, &rng);
        }
        atomicMaxU64(&gDpCtl->dp_out_written, t);
        __atomic_store_n(&gDpCtl->dp_out_written_host, host, __ATOMIC_RELEASE);
    } else if (op == kAudioServerPlugInIOOperationWriteMix && stream == kHphOutStream && gHphOut && gHphCtl) {
        __atomic_fetch_add(&gHphCtl->hph_writes, 1u, __ATOMIC_RELAXED);
        const Float32 *src = main;
        uint64_t t = (uint64_t)info->mOutputTime.mSampleTime;
        const Float32 g = gHphMute ? 0.0f : gainFor(gHphVolume);
        uint32_t rng = atomic_fetch_add(&gDitherRng, 0x9e3779b9u) ^ (uint32_t)host;
        Float32 peak = 0;
        for (UInt32 i = 0; i < 2 * frames; ++i) { const Float32 v = fabsf(src[i]); if (v > peak) peak = v; }
        const UInt32 p = (UInt32)(fminf(peak, 1.0f) * 32767.0f);
        if (p > gHphCtl->hph_mix_peak) gHphCtl->hph_mix_peak = p;
        for (UInt32 i = 0; i < frames; ++i, ++t) {
            mixStereoAtomic(gHphOut + 2 * (t % SHENG_AUDIO_RING_FRAMES), src[2 * i] * g, src[2 * i + 1] * g, &rng);
        }
        atomicMaxU64(&gHphCtl->hph_out_written, t);
        __atomic_store_n(&gHphCtl->hph_out_written_host, host, __ATOMIC_RELEASE);
    } else if (op == kAudioServerPlugInIOOperationReadInput && stream == kInStream) {
        const int64_t first = (int64_t)info->mInputTime.mSampleTime - (int64_t)offset;
        const int32_t behind = (int32_t)(nowFrames - first);
        if (!diag->behind_max || behind < diag->behind_min) diag->behind_min = behind;
        if (behind > diag->behind_max) diag->behind_max = behind;
        Float32 *dst = main;
        uint64_t t = (uint64_t)first; /* Negative preroll reads as silence until frame zero. */
        const uint64_t written = __atomic_load_n(&gControl->in_written, __ATOMIC_ACQUIRE);
        const uint64_t oldest = (written > SHENG_AUDIO_RING_FRAMES) ? (written - SHENG_AUDIO_RING_FRAMES) : 0ULL;
        if (t < oldest || t + frames > written) diag->in_misses += 1;
        const UInt32 ch = inChannels();
        if (ch == 2u) {
            for (UInt32 i = 0; i < frames; ++i, ++t) {
                if (t >= oldest && t < written) {
                    const uint64_t idx = (t % SHENG_AUDIO_RING_FRAMES) * 2u;
                    dst[2u * i] = gIn[idx] / 32768.0f;
                    dst[2u * i + 1u] = gIn[idx + 1u] / 32768.0f;
                } else {
                    dst[2u * i] = 0.0f;
                    dst[2u * i + 1u] = 0.0f;
                }
            }
        } else {
            for (UInt32 i = 0; i < frames; ++i, ++t) dst[i] = (t >= oldest && t < written) ? gIn[t % SHENG_AUDIO_RING_FRAMES] / 32768.0f : 0.0f;
        }
    }
    return 0;
}

static OSStatus EndIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client, UInt32 op, UInt32 frames, const AudioServerPlugInIOCycleInfo *info) {
    (void)d; (void)o; (void)client; (void)op; (void)frames; (void)info; return 0;
}

static AudioServerPlugInDriverInterface gInterface = {
    NULL, QueryInterface, AddRef, Release, Initialize, CreateDevice, DestroyDevice, AddDeviceClient, RemoveDeviceClient,
    PerformDeviceConfigurationChange, AbortDeviceConfigurationChange, HasProperty, IsPropertySettable, GetPropertyDataSize,
    GetPropertyData, SetPropertyData, StartIO, StopIO, GetZeroTimeStamp, WillDoIOOperation, BeginIOOperation, DoIOOperation, EndIOOperation
};
static AudioServerPlugInDriverInterface *gInterfacePtr = &gInterface;

static HRESULT QueryInterface(void *self, REFIID uuid, LPVOID *out) {
    if (!out) return E_POINTER;
    CFUUIDRef requested = CFUUIDCreateFromUUIDBytes(NULL, uuid);
    HRESULT r = E_NOINTERFACE;
    if (CFEqual(requested, IUnknownUUID) || CFEqual(requested, kAudioServerPlugInDriverInterfaceUUID)) {
        AddRef(self);
        *out = &gInterfacePtr;
        r = S_OK;
    }
    CFRelease(requested);
    return r;
}

__attribute__((visibility("default"))) void *ShengAudio_Create(CFAllocatorRef allocator, CFUUIDRef type) {
    (void)allocator;
    if (!CFEqual(type, kAudioServerPlugInTypeUUID)) return NULL;
    if (!gHostTicksPerFrame) {
        mach_timebase_info_data_t tb = {0};
        mach_timebase_info(&tb);
        gHostTicksPerFrame = tb.numer && tb.denom ? 1e9 / kRate * tb.denom / tb.numer : 500.0;
    }
    return &gInterfacePtr;
}
