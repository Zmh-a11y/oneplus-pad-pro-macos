// SPDX-License-Identifier: BSD-2-Clause-Patent
// Owner runtime compatibility dylib for Apple's signed identityservicesd on macOS
// boards without Apple SEP hardware. Provides:
//   1. MessageProtection software fallbacks when SEP key generation is unavailable:
//      - SecKeyP256Private -> Security.framework software P-256 (canonical Y <= (p-1)/2)
//      - Kyber1024ObjC / Kyber1024ObjCPrivateKey -> libcorecrypto cckem_kyber1024()
//        passed to Apple's native -[Kyber1024ObjCPrivateKey initWithApKeyBytes:error:]
//   2. SEP-absent BAA graceful degradation (matching non-T2 Macs):
//      - IDSBAASigner -isDeviceIdentitySupported -> NO when SEP is unavailable
//      - FTIDSMessage / IDSBaseMessage / IDSInitializeValidationMessage -wantsBAASigning -> NO
//      - FTAuthKitManager -anisetteHeadersForRequest:completionBlock: /
//        -anisetteHeadersWithSigningData:completion: strip x-apple-baa-* error headers from
//        akd replies while preserving all X-Apple-I-MD* / X-Apple-I-SDID Anisette headers
//        (eliminating guaranteed-to-fail sepk BAA XPC errors and x-apple-baa-error leakage)
//   3. Non-blocking unixnu-corefp-helper Unix-domain socket readiness probe.

#import <CoreFoundation/CoreFoundation.h>
#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#import <Security/Security.h>
#import <dispatch/dispatch.h>
#import <mach-o/dyld.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <os/log.h>

#include <dlfcn.h>
#include <errno.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#include <atomic>
#include <vector>

namespace {

constexpr size_t kSwP256MagicSize = 8;
constexpr size_t kX963PrivateKeySize = 97;  // 0x04 || X[32] || Y[32] || d[32]
constexpr size_t kSwP256BlobSize = kSwP256MagicSize + kX963PrivateKeySize;
constexpr uint8_t kSwP256Magic[kSwP256MagicSize] = {'U', 'X', 'S', 'W', 'P', '2', '5', '6'};
constexpr size_t kKyber1024PrivSize = 3168;
constexpr size_t kKyber1024PubSize = 1568;
constexpr size_t kKyber1024ApKeySize = kKyber1024PrivSize + kKyber1024PubSize;  // 4736
// NIST P-256 (p - 1) / 2 in big-endian: Apple's compact P-256 point representation encodes only the 32-byte X
// coordinate and always recovers the canonical root Y <= (p - 1) / 2. Generating keys whose public point satisfies
// Y <= (p - 1) / 2 guarantees signatures verify after SecKeyP256Public dataRepresentation -> initWithData:error:.
constexpr uint8_t kP256HalfP[32] = {
    0x7f, 0xff, 0xff, 0xff, 0x80, 0x00, 0x00, 0x00, 0x80, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x7f, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
};

using GenerateFn = id (*)(id, SEL);
using GenerateWithACFn = id (*)(id, SEL, id);
typedef NS_RETURNS_RETAINED id (*InitWithDataFn)(__attribute__((ns_consumed)) id, SEL, NSData *, NSError **);
typedef NS_RETURNS_RETAINED id (*InitWithSecKeyFn)(__attribute__((ns_consumed)) id, SEL, SecKeyRef);
typedef NS_RETURNS_RETAINED id (*InitNoArgFn)(__attribute__((ns_consumed)) id, SEL);
using GetPrivRefFn = id (*)(id, SEL, NSError **);
using KeychainDataFn = NSData *(*)(id, SEL);
using BoolNoArgFn = BOOL (*)(id, SEL);
using AnisetteHeadersCompletionBlock = void (^)(NSDictionary *headers);
using AnisetteHeadersFn = void (*)(id, SEL, id, AnisetteHeadersCompletionBlock);

Class g_pubCls = Nil;
Class g_kyberPrivCls = Nil;
Ivar g_ivarPrivateKey = nullptr;
Ivar g_ivarPrivateKeyBlob = nullptr;
Ivar g_ivarPublicKey = nullptr;

std::atomic<GenerateFn> g_origGenerate{nullptr};
std::atomic<GenerateWithACFn> g_origGenerateWithAC{nullptr};
std::atomic<GenerateWithACFn> g_origCompactWithAC{nullptr};
std::atomic<InitWithDataFn> g_origInitWithData{nullptr};
std::atomic<GetPrivRefFn> g_origGetPrivateKeyRef{nullptr};
std::atomic<KeychainDataFn> g_origKeychainData{nullptr};
std::atomic<GenerateFn> g_origKyberKeyGen{nullptr};
std::atomic<InitNoArgFn> g_origKyberPrivInit{nullptr};
std::atomic<BoolNoArgFn> g_origBaaIsDeviceIdentitySupported{nullptr};
std::atomic<BoolNoArgFn> g_origBaaIsDeviceIdentitySupportedClass{nullptr};
std::atomic<BoolNoArgFn> g_origFtIdsWantsBaaSigning{nullptr};
std::atomic<BoolNoArgFn> g_origFtIdsWantsBaaSigningClass{nullptr};
std::atomic<BoolNoArgFn> g_origIdsBaseWantsBaaSigning{nullptr};
std::atomic<BoolNoArgFn> g_origIdsBaseWantsBaaSigningClass{nullptr};
std::atomic<BoolNoArgFn> g_origInitValWantsBaaSigning{nullptr};
std::atomic<BoolNoArgFn> g_origInitValWantsBaaSigningClass{nullptr};
std::atomic<AnisetteHeadersFn> g_origAnisetteHeadersForRequest{nullptr};
std::atomic<AnisetteHeadersFn> g_origAnisetteHeadersWithSigningData{nullptr};

std::atomic<bool> g_hooksInstalled{false};
std::atomic<bool> g_forceSoftwareFallback{false};
std::atomic<bool> g_baaCompatDisabled{false};
std::atomic<uint32_t> g_swKeysGenerated{0};
std::atomic<uint32_t> g_swKeysImported{0};
std::atomic<uint32_t> g_swKyberGenerated{0};
std::atomic<uint32_t> g_baaSuppressedCount{0};

os_log_t compatLog(void) {
    static os_log_t log = nullptr;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        log = os_log_create("org.unixnu.ids-compat", "p256");
    });
    return log;
}

bool isSoftwareP256Blob(NSData *data) {
    if (!data || ![data isKindOfClass:[NSData class]] || data.length != kSwP256BlobSize) {
        return false;
    }
    const auto *bytes = static_cast<const uint8_t *>(data.bytes);
    return bytes != nullptr && memcmp(bytes, kSwP256Magic, kSwP256MagicSize) == 0 &&
           bytes[kSwP256MagicSize] == 0x04;
}

SecKeyRef createSoftwareP256Key(NSData *__autoreleasing *outBlob, NSError *__autoreleasing *outError) {
    NSDictionary *attrs = @{
        (__bridge id)kSecAttrKeyType : (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeySizeInBits : @256,
    };
    for (int attempt = 0; attempt < 64; ++attempt) {
        CFErrorRef cfErr = nullptr;
        SecKeyRef priv = SecKeyCreateRandomKey((__bridge CFDictionaryRef)attrs, &cfErr);
        if (!priv) {
            if (outError && cfErr) {
                *outError = (__bridge_transfer NSError *)cfErr;
            } else if (cfErr) {
                CFRelease(cfErr);
            }
            return nullptr;
        }
        CFDataRef extRep = SecKeyCopyExternalRepresentation(priv, &cfErr);
        if (!extRep) {
            CFRelease(priv);
            if (outError && cfErr) {
                *outError = (__bridge_transfer NSError *)cfErr;
            } else if (cfErr) {
                CFRelease(cfErr);
            }
            return nullptr;
        }
        NSData *raw = (__bridge_transfer NSData *)extRep;
        if (raw.length != kX963PrivateKeySize) {
            CFRelease(priv);
            continue;
        }
        const auto *rawBytes = static_cast<const uint8_t *>(raw.bytes);
        if (rawBytes[0] != 0x04 || memcmp(rawBytes + 33, kP256HalfP, sizeof(kP256HalfP)) > 0) {
            CFRelease(priv);
            continue;
        }
        NSMutableData *blob = [NSMutableData dataWithCapacity:kSwP256BlobSize];
        [blob appendBytes:kSwP256Magic length:kSwP256MagicSize];
        [blob appendData:raw];
        if (outBlob) {
            *outBlob = [blob copy];
        }
        return priv;
    }
    if (outError) {
        *outError = [NSError errorWithDomain:@"org.unixnu.ids-compat" code:1 userInfo:nil];
    }
    return nullptr;
}

SecKeyRef importSoftwareP256Key(NSData *blob, NSError *__autoreleasing *outError) {
    if (!isSoftwareP256Blob(blob)) {
        if (outError) {
            *outError = [NSError errorWithDomain:@"org.unixnu.ids-compat" code:2 userInfo:nil];
        }
        return nullptr;
    }
    NSData *raw = [blob subdataWithRange:NSMakeRange(kSwP256MagicSize, kX963PrivateKeySize)];
    NSDictionary *attrs = @{
        (__bridge id)kSecAttrKeyType : (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
        (__bridge id)kSecAttrKeyClass : (__bridge id)kSecAttrKeyClassPrivate,
        (__bridge id)kSecAttrKeySizeInBits : @256,
    };
    CFErrorRef cfErr = nullptr;
    SecKeyRef priv = SecKeyCreateWithData((__bridge CFDataRef)raw, (__bridge CFDictionaryRef)attrs, &cfErr);
    if (!priv) {
        if (outError && cfErr) {
            *outError = (__bridge_transfer NSError *)cfErr;
        } else if (cfErr) {
            CFRelease(cfErr);
        }
        return nullptr;
    }
    return priv;
}

id createPublicKeyWrapper(NSData *blob, SecKeyRef privRef) {
    if (!g_pubCls) {
        return nil;
    }
    // Prefer -initWithData:error: with the 32-byte compact X coordinate (blob[8] is 0x04, blob[9..41] is X[32]).
    // Because createSoftwareP256Key enforces Y <= (p - 1) / 2, SecKeyP256Public reconstructs the exact (X, Y)
    // public point and manages _publicKeyRef and _serializedKey lifetimes itself.
    if (isSoftwareP256Blob(blob)) {
        NSData *xCoord = [blob subdataWithRange:NSMakeRange(kSwP256MagicSize + 1, 32)];
        SEL initDataSel = @selector(initWithData:error:);
        if ([g_pubCls instancesRespondToSelector:initDataSel]) {
            NSError *pubErr = nil;
            auto initFn = reinterpret_cast<InitWithDataFn>(objc_msgSend);
            id pubObj = initFn([g_pubCls alloc], initDataSel, xCoord, &pubErr);
            if (pubObj) {
                return pubObj;
            }
        }
    }
    if (!privRef) {
        return nil;
    }
    SecKeyRef pubRef = SecKeyCopyPublicKey(privRef);
    if (!pubRef) {
        return nil;
    }
    id pubObj = nil;
    SEL initRefSel = @selector(initWithSecKeyRef:);
    if ([g_pubCls instancesRespondToSelector:initRefSel]) {
        // SecKeyP256Public -initWithSecKeyRef: takes ownership of pubRef without retaining it.
        auto initRefFn = reinterpret_cast<InitWithSecKeyFn>(objc_msgSend);
        pubObj = initRefFn([g_pubCls alloc], initRefSel, pubRef);
    }
    if (!pubObj) {
        CFRelease(pubRef);
    }
    return pubObj;
}

bool populateSoftwareInstance(id instance, SecKeyRef privRef, NSData *blob) {
    if (!instance || !privRef || !isSoftwareP256Blob(blob)) {
        return false;
    }
    id pubObj = createPublicKeyWrapper(blob, privRef);
    if (!pubObj) {
        return false;
    }
    object_setIvar(instance, g_ivarPrivateKey, (__bridge id)privRef);
    object_setIvar(instance, g_ivarPrivateKeyBlob, [blob copy]);
    object_setIvar(instance, g_ivarPublicKey, pubObj);
    return true;
}

id makeSoftwareP256Instance(Class cls) {
    NSData *blob = nil;
    NSError *err = nil;
    SecKeyRef privRef = createSoftwareP256Key(&blob, &err);
    if (!privRef) {
        os_log_error(compatLog(), "software P-256 generation failed: %{public}ld",
                     static_cast<long>(err ? err.code : -1));
        return nil;
    }
    id instance = [[cls alloc] init];
    bool ok = populateSoftwareInstance(instance, privRef, blob);
    CFRelease(privRef);
    if (!ok) {
        os_log_error(compatLog(), "software P-256 wrapper initialization failed");
        return nil;
    }
    uint32_t count = g_swKeysGenerated.fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1) {
        os_log_info(compatLog(), "generated software P-256 key fallback for SecKeyP256Private");
    }
    return instance;
}

id swizzled_generate(id self, SEL _cmd) {
    GenerateFn origFn = g_origGenerate.load(std::memory_order_acquire);
    if (!g_forceSoftwareFallback.load(std::memory_order_relaxed) && origFn) {
        id orig = origFn(self, _cmd);
        if (orig) {
            return orig;
        }
    }
    return makeSoftwareP256Instance(static_cast<Class>(self));
}

id swizzled_generateWithAC(id self, SEL _cmd, id accessControl) {
    GenerateWithACFn origFn = g_origGenerateWithAC.load(std::memory_order_acquire);
    if (!g_forceSoftwareFallback.load(std::memory_order_relaxed) && origFn) {
        id orig = origFn(self, _cmd, accessControl);
        if (orig) {
            return orig;
        }
    }
    return makeSoftwareP256Instance(static_cast<Class>(self));
}

id swizzled_compactWithAC(id self, SEL _cmd, id accessControl) {
    GenerateWithACFn origFn = g_origCompactWithAC.load(std::memory_order_acquire);
    if (!g_forceSoftwareFallback.load(std::memory_order_relaxed) && origFn) {
        id orig = origFn(self, _cmd, accessControl);
        if (orig) {
            return orig;
        }
    }
    // +compactPrivateKeyWithAccessControl: returns the serialized private key NSData blob (passed to -initWithData:error:).
    NSData *blob = nil;
    NSError *err = nil;
    SecKeyRef privRef = createSoftwareP256Key(&blob, &err);
    if (!privRef) {
        os_log_error(compatLog(), "software compact P-256 generation failed: %{public}ld",
                     static_cast<long>(err ? err.code : -1));
        return nil;
    }
    CFRelease(privRef);
    uint32_t count = g_swKeysGenerated.fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1) {
        os_log_info(compatLog(), "generated software P-256 key fallback for SecKeyP256Private");
    }
    return blob;
}

id swizzled_initWithData(__attribute__((ns_consumed)) id self, SEL _cmd, NSData *data, NSError **error) NS_RETURNS_RETAINED {
    if (isSoftwareP256Blob(data)) {
        if (!self) {
            return nil;
        }
        NSError *importErr = nil;
        SecKeyRef privRef = importSoftwareP256Key(data, &importErr);
        if (!privRef) {
            if (error) {
                *error = importErr;
            }
            return nil;
        }
        bool ok = populateSoftwareInstance(self, privRef, data);
        CFRelease(privRef);
        if (!ok) {
            if (error) {
                *error = [NSError errorWithDomain:@"org.unixnu.ids-compat" code:3 userInfo:nil];
            }
            return nil;
        }
        g_swKeysImported.fetch_add(1, std::memory_order_relaxed);
        return self;
    }
    InitWithDataFn origFn = g_origInitWithData.load(std::memory_order_acquire);
    if (origFn) {
        return origFn(self, _cmd, data, error);
    }
    return nil;
}

id swizzled_getPrivateKeyRef(id self, SEL _cmd, NSError **error) {
    id blobObj = object_getIvar(self, g_ivarPrivateKeyBlob);
    if ([blobObj isKindOfClass:[NSData class]] && isSoftwareP256Blob(static_cast<NSData *>(blobObj))) {
        id privObj = object_getIvar(self, g_ivarPrivateKey);
        if (privObj) {
            return privObj;
        }
        NSError *importErr = nil;
        SecKeyRef privRef = importSoftwareP256Key(static_cast<NSData *>(blobObj), &importErr);
        if (!privRef) {
            if (error) {
                *error = importErr;
            }
            return nil;
        }
        object_setIvar(self, g_ivarPrivateKey, (__bridge id)privRef);
        id retained = (__bridge_transfer id)privRef;
        return retained;
    }
    GetPrivRefFn origFn = g_origGetPrivateKeyRef.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd, error) : nil;
}

NSData *swizzled_keychainData(id self, SEL _cmd) {
    id blobObj = object_getIvar(self, g_ivarPrivateKeyBlob);
    if ([blobObj isKindOfClass:[NSData class]] && isSoftwareP256Blob(static_cast<NSData *>(blobObj))) {
        return static_cast<NSData *>(blobObj);
    }
    KeychainDataFn origFn = g_origKeychainData.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : nil;
}

bool isStandInKeyStorePresent(void) {
    void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_LAZY | RTLD_LOCAL);
    if (!iokit) {
        return false;
    }
    using EntryFromPathFn = io_registry_entry_t (*)(mach_port_t, const io_string_t);
    using CreateCFPropFn = CFTypeRef (*)(io_registry_entry_t, CFStringRef, CFAllocatorRef, IOOptionBits);
    using ObjectReleaseFn = kern_return_t (*)(io_object_t);
    auto entryFromPath = reinterpret_cast<EntryFromPathFn>(dlsym(iokit, "IORegistryEntryFromPath"));
    auto createCFProp = reinterpret_cast<CreateCFPropFn>(dlsym(iokit, "IORegistryEntryCreateCFProperty"));
    auto objectRelease = reinterpret_cast<ObjectReleaseFn>(dlsym(iokit, "IOObjectRelease"));
    bool isStandIn = false;
    if (entryFromPath && createCFProp && objectRelease) {
        const auto *mainPortPtr = static_cast<const mach_port_t *>(dlsym(iokit, "kIOMainPortDefault"));
        mach_port_t mainPort = mainPortPtr ? *mainPortPtr : MACH_PORT_NULL;
        io_registry_entry_t entry = entryFromPath(mainPort, "IOService:/IOResources/AppleKeyStore");
        if (entry != IO_OBJECT_NULL) {
            CFTypeRef prop = createCFProp(entry, CFSTR("NativeKeyStoreEvents"), kCFAllocatorDefault, 0);
            if (prop) {
                isStandIn = (prop == kCFBooleanTrue) ||
                            (CFGetTypeID(prop) == CFBooleanGetTypeID() &&
                             CFBooleanGetValue(static_cast<CFBooleanRef>(prop)));
                CFRelease(prop);
            }
            (void)objectRelease(entry);
        }
    }
    dlclose(iokit);
    return isStandIn;
}

bool isSepUnavailable(void) {
    if (g_forceSoftwareFallback.load(std::memory_order_relaxed)) {
        return true;
    }
    if (g_swKeysGenerated.load(std::memory_order_relaxed) > 0) {
        return true;
    }
    static bool sepUnavailable = false;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        if (isStandInKeyStorePresent()) {
            sepUnavailable = true;
            return;
        }
        NSDictionary *attrs = @{
            (__bridge id)kSecAttrKeyType : (__bridge id)kSecAttrKeyTypeECSECPrimeRandom,
            (__bridge id)kSecAttrKeySizeInBits : @256,
            (__bridge id)kSecAttrTokenID : (__bridge id)kSecAttrTokenIDSecureEnclave,
        };
        CFErrorRef cfErr = nullptr;
        SecKeyRef probe = SecKeyCreateRandomKey((__bridge CFDictionaryRef)attrs, &cfErr);
        if (probe) {
            CFRelease(probe);
            sepUnavailable = false;
        } else {
            if (cfErr) {
                CFRelease(cfErr);
            }
            sepUnavailable = true;
        }
    });
    return sepUnavailable;
}

struct CoreCryptoKemApi {
    const void *(*kyber1024)(void) = nullptr;
    size_t (*sizeofFullCtx)(const void *) = nullptr;
    void (*fullCtxInit)(void *, const void *) = nullptr;
    void *(*ccrng)(int *) = nullptr;
    int (*generateKey)(void *, void *) = nullptr;
    int (*exportPriv)(const void *, size_t *, void *) = nullptr;
    int (*exportPub)(const void *, size_t *, void *) = nullptr;
    bool ready = false;
};

const CoreCryptoKemApi &kemApi(void) {
    static CoreCryptoKemApi api;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        void *cc = dlopen("/usr/lib/system/libcorecrypto.dylib", RTLD_LAZY | RTLD_LOCAL);
        if (!cc) {
            return;
        }
        api.kyber1024 = reinterpret_cast<const void *(*)(void)>(dlsym(cc, "cckem_kyber1024"));
        api.sizeofFullCtx = reinterpret_cast<size_t (*)(const void *)>(dlsym(cc, "cckem_sizeof_full_ctx"));
        api.fullCtxInit = reinterpret_cast<void (*)(void *, const void *)>(dlsym(cc, "cckem_full_ctx_init"));
        api.ccrng = reinterpret_cast<void *(*)(int *)>(dlsym(cc, "ccrng"));
        api.generateKey = reinterpret_cast<int (*)(void *, void *)>(dlsym(cc, "cckem_generate_key"));
        api.exportPriv = reinterpret_cast<int (*)(const void *, size_t *, void *)>(dlsym(cc, "cckem_export_privkey"));
        api.exportPub = reinterpret_cast<int (*)(const void *, size_t *, void *)>(dlsym(cc, "cckem_export_pubkey"));
        api.ready = (api.kyber1024 && api.sizeofFullCtx && api.fullCtxInit && api.ccrng && api.generateKey &&
                     api.exportPriv && api.exportPub);
    });
    return api;
}

void secureZero(void *ptr, size_t len) {
    volatile auto *p = static_cast<volatile uint8_t *>(ptr);
    for (size_t i = 0; i < len; ++i) {
        p[i] = 0;
    }
}

NSData *generateSoftwareKyber1024ApBytes(void) {
    const CoreCryptoKemApi &api = kemApi();
    if (!api.ready) {
        os_log_error(compatLog(), "libcorecrypto cckem_kyber1024 symbols unavailable");
        return nil;
    }
    const void *info = api.kyber1024();
    if (!info) {
        return nil;
    }
    int rngErr = 0;
    void *rng = api.ccrng(&rngErr);
    if (!rng) {
        os_log_error(compatLog(), "libcorecrypto ccrng failed: %{public}d", rngErr);
        return nil;
    }
    size_t ctxSize = api.sizeofFullCtx(info);
    if (ctxSize == 0 || ctxSize > 65536) {
        return nil;
    }
    std::vector<uint8_t> ctx(ctxSize, 0);
    api.fullCtxInit(ctx.data(), info);
    int rc = api.generateKey(ctx.data(), rng);
    if (rc != 0) {
        secureZero(ctx.data(), ctx.size());
        os_log_error(compatLog(), "cckem_generate_key failed: %{public}d", rc);
        return nil;
    }
    uint8_t blob[kKyber1024ApKeySize];
    size_t privLen = kKyber1024PrivSize;
    size_t pubLen = kKyber1024PubSize;
    int rcPriv = api.exportPriv(ctx.data(), &privLen, blob);
    int rcPub = api.exportPub(ctx.data(), &pubLen, blob + kKyber1024PrivSize);
    secureZero(ctx.data(), ctx.size());
    if (rcPriv != 0 || rcPub != 0 || privLen != kKyber1024PrivSize || pubLen != kKyber1024PubSize) {
        secureZero(blob, sizeof(blob));
        os_log_error(compatLog(), "cckem export failed: priv=%{public}d(%zu) pub=%{public}d(%zu)", rcPriv, privLen,
                     rcPub, pubLen);
        return nil;
    }
    NSData *data = [NSData dataWithBytes:blob length:sizeof(blob)];
    secureZero(blob, sizeof(blob));
    return data;
}

id initKyber1024WithSoftwareApBytes(__attribute__((ns_consumed)) id allocated) NS_RETURNS_RETAINED {
    if (!allocated) {
        return nil;
    }
    NSData *apBytes = generateSoftwareKyber1024ApBytes();
    if (!apBytes) {
        return nil;
    }
    SEL initApSel = @selector(initWithApKeyBytes:error:);
    NSError *err = nil;
    auto initFn = reinterpret_cast<InitWithDataFn>(objc_msgSend);
    id key = initFn(allocated, initApSel, apBytes, &err);
    if (!key) {
        os_log_error(compatLog(), "Kyber1024ObjCPrivateKey initWithApKeyBytes failed: %{public}ld",
                     static_cast<long>(err ? err.code : -1));
        return nil;
    }
    uint32_t count = g_swKyberGenerated.fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1) {
        os_log_info(compatLog(), "generated software AP Kyber1024 key fallback");
    }
    return key;
}

id swizzled_kyberKeyGen(id self, SEL _cmd) {
    if (isSepUnavailable() && g_kyberPrivCls) {
        return initKyber1024WithSoftwareApBytes([g_kyberPrivCls alloc]);
    }
    GenerateFn origFn = g_origKyberKeyGen.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : nil;
}

id swizzled_kyberPrivInit(__attribute__((ns_consumed)) id self, SEL _cmd) NS_RETURNS_RETAINED {
    if (isSepUnavailable()) {
        return initKyber1024WithSoftwareApBytes(self);
    }
    InitNoArgFn origFn = g_origKyberPrivInit.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : nil;
}

bool isBaaCompatActive(void) {
    return !g_baaCompatDisabled.load(std::memory_order_relaxed) && isSepUnavailable();
}

BOOL swizzled_baaIsDeviceIdentitySupported(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        uint32_t count = g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed) + 1;
        if (count == 1) {
            os_log_info(compatLog(), "SEP unavailable: reporting IDSBAASigner isDeviceIdentitySupported=NO");
        }
        return NO;
    }
    BoolNoArgFn origFn = g_origBaaIsDeviceIdentitySupported.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_baaIsDeviceIdentitySupportedClass(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        uint32_t count = g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed) + 1;
        if (count == 1) {
            os_log_info(compatLog(), "SEP unavailable: reporting +[IDSBAASigner isDeviceIdentitySupported]=NO");
        }
        return NO;
    }
    BoolNoArgFn origFn = g_origBaaIsDeviceIdentitySupportedClass.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_ftIdsWantsBaaSigning(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed);
        return NO;
    }
    BoolNoArgFn origFn = g_origFtIdsWantsBaaSigning.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_ftIdsWantsBaaSigningClass(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed);
        return NO;
    }
    BoolNoArgFn origFn = g_origFtIdsWantsBaaSigningClass.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_idsBaseWantsBaaSigning(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed);
        return NO;
    }
    BoolNoArgFn origFn = g_origIdsBaseWantsBaaSigning.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_idsBaseWantsBaaSigningClass(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed);
        return NO;
    }
    BoolNoArgFn origFn = g_origIdsBaseWantsBaaSigningClass.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_initValWantsBaaSigning(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed);
        return NO;
    }
    BoolNoArgFn origFn = g_origInitValWantsBaaSigning.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

BOOL swizzled_initValWantsBaaSigningClass(id self, SEL _cmd) {
    if (isBaaCompatActive()) {
        g_baaSuppressedCount.fetch_add(1, std::memory_order_relaxed);
        return NO;
    }
    BoolNoArgFn origFn = g_origInitValWantsBaaSigningClass.load(std::memory_order_acquire);
    return origFn ? origFn(self, _cmd) : NO;
}

bool isBaaHeaderKey(id key) {
    if (![key isKindOfClass:[NSString class]]) {
        return false;
    }
    NSString *lower = [static_cast<NSString *>(key) lowercaseString];
    return [lower hasPrefix:@"x-apple-baa-"] || [lower hasPrefix:@"x-apple-host-baa-"];
}

NSDictionary *stripBaaHeaders(NSDictionary *headers) {
    if (!headers || ![headers isKindOfClass:[NSDictionary class]] || headers.count == 0) {
        return headers;
    }
    bool foundBaa = false;
    for (id key in headers) {
        if (isBaaHeaderKey(key)) {
            foundBaa = true;
            break;
        }
    }
    if (!foundBaa) {
        return headers;
    }
    NSMutableDictionary *filtered = [NSMutableDictionary dictionaryWithCapacity:headers.count];
    uint32_t stripped = 0;
    for (id key in headers) {
        if (isBaaHeaderKey(key)) {
            ++stripped;
            continue;
        }
        filtered[key] = headers[key];
    }
    if (stripped > 0) {
        g_baaSuppressedCount.fetch_add(stripped, std::memory_order_relaxed);
    }
    return [filtered copy];
}

void swizzled_anisetteHeadersForRequest(id self, SEL _cmd, id request, AnisetteHeadersCompletionBlock completion) {
    AnisetteHeadersFn origFn = g_origAnisetteHeadersForRequest.load(std::memory_order_acquire);
    if (!origFn) {
        if (completion) {
            completion(nil);
        }
        return;
    }
    if (!completion || !isBaaCompatActive()) {
        origFn(self, _cmd, request, completion);
        return;
    }
    AnisetteHeadersCompletionBlock origCompletion = [completion copy];
    origFn(self, _cmd, request, ^(NSDictionary *headers) {
        origCompletion(stripBaaHeaders(headers));
    });
}

void swizzled_anisetteHeadersWithSigningData(id self,
                                             SEL _cmd,
                                             id signingData,
                                             AnisetteHeadersCompletionBlock completion) {
    AnisetteHeadersFn origFn = g_origAnisetteHeadersWithSigningData.load(std::memory_order_acquire);
    if (!origFn) {
        if (completion) {
            completion(nil);
        }
        return;
    }
    if (!completion || !isBaaCompatActive()) {
        origFn(self, _cmd, signingData, completion);
        return;
    }
    AnisetteHeadersCompletionBlock origCompletion = [completion copy];
    origFn(self, _cmd, signingData, ^(NSDictionary *headers) {
        origCompletion(stripBaaHeaders(headers));
    });
}

// Framed CFP1 wire header matching scripts/corefp-helper/corefp_ipc.h.
constexpr uint32_t kCoreFpIpcMagic = 0x43465031u;
constexpr uint16_t kCoreFpIpcVersion = 1u;
constexpr uint16_t kCoreFpOpStatus = 2u;
constexpr uint32_t kCoreFpMaxStatusLen = 64u * 1024u;
constexpr char kCoreFpDefaultSocketPath[] = "/private/var/run/unixnu-corefp-helper.sock";

struct CoreFpIpcHeader {
    uint32_t magic;
    uint16_t version;
    uint16_t opcode;
    uint32_t status;
    uint32_t session_id;
    uint32_t payload_len;
    uint32_t reserved;
};
static_assert(sizeof(CoreFpIpcHeader) == 24, "CoreFpIpcHeader must be 24 bytes");

bool writeAllFd(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        off += static_cast<size_t>(n);
    }
    return true;
}

bool readAllFd(int fd, uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = read(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        off += static_cast<size_t>(n);
    }
    return true;
}

// Non-blocking (bounded 500 ms timeout) status probe of pure-arm64 unixnu-corefp-helper.
int probeCoreFpHelperStatus(const char *socketPath, char *outJson, size_t outCap) {
    if (!socketPath || socketPath[0] == '\0' || !outJson || outCap == 0) {
        return -1;
    }
    outJson[0] = '\0';
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    if (strlen(socketPath) >= sizeof(addr.sun_path)) {
        return -1;
    }
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        return -1;
    }
    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
    struct timeval tv;
    tv.tv_sec = 0;
    tv.tv_usec = 500000;
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    addr.sun_family = AF_UNIX;
    strlcpy(addr.sun_path, socketPath, sizeof(addr.sun_path));
    if (connect(fd, reinterpret_cast<struct sockaddr *>(&addr), sizeof(addr)) != 0) {
        close(fd);
        return -1;
    }

    CoreFpIpcHeader req;
    memset(&req, 0, sizeof(req));
    req.magic = kCoreFpIpcMagic;
    req.version = kCoreFpIpcVersion;
    req.opcode = kCoreFpOpStatus;

    if (!writeAllFd(fd, reinterpret_cast<const uint8_t *>(&req), sizeof(req))) {
        close(fd);
        return -1;
    }
    CoreFpIpcHeader resp;
    if (!readAllFd(fd, reinterpret_cast<uint8_t *>(&resp), sizeof(resp))) {
        close(fd);
        return -1;
    }
    if (resp.magic != kCoreFpIpcMagic || resp.version != kCoreFpIpcVersion ||
        resp.opcode != kCoreFpOpStatus || resp.status != 0 ||
        resp.payload_len == 0 || resp.payload_len > kCoreFpMaxStatusLen ||
        resp.payload_len >= outCap) {
        close(fd);
        return -1;
    }
    std::vector<uint8_t> body(resp.payload_len + 1u, 0);
    if (!readAllFd(fd, body.data(), resp.payload_len)) {
        close(fd);
        return -1;
    }
    close(fd);
    if (memchr(body.data(), '\0', resp.payload_len) != nullptr) {
        return -1;
    }
    memcpy(outJson, body.data(), resp.payload_len);
    outJson[resp.payload_len] = '\0';
    return 0;
}

template <typename Fn>
bool swizzleMethod(Class cls, SEL sel, Fn replacement, std::atomic<Fn> *outOriginal) {
    Method m = class_getInstanceMethod(cls, sel);
    if (!m) {
        return false;
    }
    IMP orig = method_getImplementation(m);
    if (!orig) {
        return false;
    }
    IMP replImp = reinterpret_cast<IMP>(replacement);
    if (orig == replImp) {
        return true;
    }
    if (outOriginal) {
        outOriginal->store(reinterpret_cast<Fn>(orig), std::memory_order_release);
    }
    IMP prev = method_setImplementation(m, replImp);
    if (outOriginal && prev && prev != orig && prev != replImp) {
        outOriginal->store(reinterpret_cast<Fn>(prev), std::memory_order_release);
    }
    return prev != nullptr;
}

template <typename Fn>
bool swizzleNonRootMethod(Class cls, SEL sel, bool isClassMethod, Fn replacement, std::atomic<Fn> *outOriginal) {
    if (!cls) {
        return false;
    }
    Class target = isClassMethod ? object_getClass(cls) : cls;
    Class root = isClassMethod ? object_getClass([NSObject class]) : [NSObject class];
    if (!target || target == root) {
        return false;
    }
    Method m = nullptr;
    for (Class cur = target; cur && cur != root; cur = class_getSuperclass(cur)) {
        unsigned int count = 0;
        Method *methods = class_copyMethodList(cur, &count);
        if (!methods) {
            continue;
        }
        for (unsigned int i = 0; i < count; ++i) {
            if (method_getName(methods[i]) == sel) {
                m = methods[i];
                break;
            }
        }
        free(methods);
        if (m) {
            break;
        }
    }
    if (!m) {
        return false;
    }
    IMP orig = method_getImplementation(m);
    if (!orig) {
        return false;
    }
    IMP replImp = reinterpret_cast<IMP>(replacement);
    if (orig == replImp) {
        return true;
    }
    if (outOriginal) {
        outOriginal->store(reinterpret_cast<Fn>(orig), std::memory_order_release);
    }
    IMP prev = method_setImplementation(m, replImp);
    if (outOriginal && prev && prev != orig && prev != replImp) {
        outOriginal->store(reinterpret_cast<Fn>(prev), std::memory_order_release);
    }
    return prev != nullptr;
}

void installBaaCompatHooks(void) {
    Class baaSignerCls = objc_getClass("IDSBAASigner");
    if (!baaSignerCls) {
        (void)dlopen("/System/Library/PrivateFrameworks/IDS.framework/IDS", RTLD_LAZY | RTLD_LOCAL);
        baaSignerCls = objc_getClass("IDSBAASigner");
    }
    bool installedAny = false;
    if (baaSignerCls) {
        if (swizzleNonRootMethod(baaSignerCls, @selector(isDeviceIdentitySupported), false,
                                 swizzled_baaIsDeviceIdentitySupported, &g_origBaaIsDeviceIdentitySupported)) {
            installedAny = true;
        }
        if (swizzleNonRootMethod(baaSignerCls, @selector(isDeviceIdentitySupported), true,
                                 swizzled_baaIsDeviceIdentitySupportedClass,
                                 &g_origBaaIsDeviceIdentitySupportedClass)) {
            installedAny = true;
        }
    }

    Class ftIdsMsgCls = objc_getClass("FTIDSMessage");
    if (!ftIdsMsgCls) {
        (void)dlopen("/System/Library/PrivateFrameworks/FTServices.framework/FTServices", RTLD_LAZY | RTLD_LOCAL);
        ftIdsMsgCls = objc_getClass("FTIDSMessage");
    }
    if (ftIdsMsgCls) {
        if (swizzleNonRootMethod(ftIdsMsgCls, @selector(wantsBAASigning), false,
                                 swizzled_ftIdsWantsBaaSigning, &g_origFtIdsWantsBaaSigning)) {
            installedAny = true;
        }
        if (swizzleNonRootMethod(ftIdsMsgCls, @selector(wantsBAASigning), true,
                                 swizzled_ftIdsWantsBaaSigningClass, &g_origFtIdsWantsBaaSigningClass)) {
            installedAny = true;
        }
    }

    Class idsBaseMsgCls = objc_getClass("IDSBaseMessage");
    if (!idsBaseMsgCls) {
        (void)dlopen("/System/Library/PrivateFrameworks/IDSFoundation.framework/IDSFoundation",
                     RTLD_LAZY | RTLD_LOCAL);
        idsBaseMsgCls = objc_getClass("IDSBaseMessage");
    }
    if (idsBaseMsgCls) {
        if (swizzleNonRootMethod(idsBaseMsgCls, @selector(wantsBAASigning), false,
                                 swizzled_idsBaseWantsBaaSigning, &g_origIdsBaseWantsBaaSigning)) {
            installedAny = true;
        }
        if (swizzleNonRootMethod(idsBaseMsgCls, @selector(wantsBAASigning), true,
                                 swizzled_idsBaseWantsBaaSigningClass, &g_origIdsBaseWantsBaaSigningClass)) {
            installedAny = true;
        }
    }

    Class initValMsgCls = objc_getClass("IDSInitializeValidationMessage");
    if (initValMsgCls) {
        if (swizzleNonRootMethod(initValMsgCls, @selector(wantsBAASigning), false,
                                 swizzled_initValWantsBaaSigning, &g_origInitValWantsBaaSigning)) {
            installedAny = true;
        }
        if (swizzleNonRootMethod(initValMsgCls, @selector(wantsBAASigning), true,
                                 swizzled_initValWantsBaaSigningClass, &g_origInitValWantsBaaSigningClass)) {
            installedAny = true;
        }
    }

    Class authKitMgrCls = objc_getClass("FTAuthKitManager");
    if (authKitMgrCls) {
        if (swizzleMethod(authKitMgrCls, @selector(anisetteHeadersForRequest:completionBlock:),
                          swizzled_anisetteHeadersForRequest, &g_origAnisetteHeadersForRequest)) {
            installedAny = true;
        }
        if (swizzleMethod(authKitMgrCls, @selector(anisetteHeadersWithSigningData:completion:),
                          swizzled_anisetteHeadersWithSigningData, &g_origAnisetteHeadersWithSigningData)) {
            installedAny = true;
        }
    }

    if (installedAny) {
        os_log_info(compatLog(), "installed SEP-absent BAA graceful degradation hooks");
    }
}

void scheduleCoreFpHelperProbe(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        dispatch_async(dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_BACKGROUND, 0), ^{
            char statusBuf[1024];
            if (probeCoreFpHelperStatus(kCoreFpDefaultSocketPath, statusBuf, sizeof(statusBuf)) == 0) {
                bool loaded = (strstr(statusBuf, "\"lib_loaded\":true") != nullptr);
                os_log_info(compatLog(), "unixnu-corefp-helper reachable (lib_loaded=%{public}s)",
                            loaded ? "true" : "false");
            } else {
                os_log_info(compatLog(), "unixnu-corefp-helper not reachable (non-fatal)");
            }
        });
    });
}

bool installIdsCompatHooks(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        Class privCls = objc_getClass("SecKeyP256Private");
        if (!privCls) {
            (void)dlopen("/System/Library/PrivateFrameworks/MessageProtection.framework/MessageProtection",
                         RTLD_LAZY | RTLD_LOCAL);
            privCls = objc_getClass("SecKeyP256Private");
        }
        Class pubCls = objc_getClass("SecKeyP256Public");
        if (!privCls || !pubCls) {
            os_log_error(compatLog(), "MessageProtection P-256 classes unavailable");
            return;
        }
        Ivar ivarPriv = class_getInstanceVariable(privCls, "_privateKey");
        Ivar ivarBlob = class_getInstanceVariable(privCls, "_privateKeyBlob");
        Ivar ivarPub = class_getInstanceVariable(privCls, "_publicKey");
        if (!ivarPriv || !ivarBlob || !ivarPub) {
            os_log_error(compatLog(), "SecKeyP256Private ivar layout mismatch");
            return;
        }
        Class metaCls = object_getClass(privCls);
        Method mGen = metaCls ? class_getInstanceMethod(metaCls, @selector(generate)) : nullptr;
        Method mGenAC = metaCls ? class_getInstanceMethod(metaCls, @selector(generateWithAccessControl:)) : nullptr;
        Method mInitData = class_getInstanceMethod(privCls, @selector(initWithData:error:));
        Method mGetPrivRef = class_getInstanceMethod(privCls, @selector(getPrivateKeyRefWithError:));
        if (!mGen || !mGenAC || !mInitData || !mGetPrivRef ||
            !method_getImplementation(mGen) || !method_getImplementation(mGenAC) ||
            !method_getImplementation(mInitData) || !method_getImplementation(mGetPrivRef)) {
            os_log_error(compatLog(), "SecKeyP256Private required methods unavailable; aborting hook installation");
            return;
        }
        g_pubCls = pubCls;
        g_ivarPrivateKey = ivarPriv;
        g_ivarPrivateKeyBlob = ivarBlob;
        g_ivarPublicKey = ivarPub;

        bool ok = true;
        ok = swizzleMethod(metaCls, @selector(generate), swizzled_generate, &g_origGenerate) && ok;
        ok = swizzleMethod(metaCls, @selector(generateWithAccessControl:), swizzled_generateWithAC,
                           &g_origGenerateWithAC) && ok;
        // compactPrivateKeyWithAccessControl: is used by NGMFullPrekey +newCompactPrivateKey.
        (void)swizzleMethod(metaCls, @selector(compactPrivateKeyWithAccessControl:), swizzled_compactWithAC,
                            &g_origCompactWithAC);
        ok = swizzleMethod(privCls, @selector(initWithData:error:), swizzled_initWithData, &g_origInitWithData) && ok;
        ok = swizzleMethod(privCls, @selector(getPrivateKeyRefWithError:), swizzled_getPrivateKeyRef,
                           &g_origGetPrivateKeyRef) && ok;
        (void)swizzleMethod(privCls, @selector(keychainData), swizzled_keychainData, &g_origKeychainData);

        Class kyberCls = objc_getClass("MessageProtection.Kyber1024ObjC");
        Class kyberPrivCls = objc_getClass("MessageProtection.Kyber1024ObjCPrivateKey");
        if (!kyberPrivCls) {
            kyberPrivCls = objc_getClass("_TtC17MessageProtection23Kyber1024ObjCPrivateKey");
        }
        if (kyberCls && kyberPrivCls && [kyberPrivCls instancesRespondToSelector:@selector(initWithApKeyBytes:error:)]) {
            g_kyberPrivCls = kyberPrivCls;
            Class kyberMeta = object_getClass(kyberCls);
            bool kOk = swizzleMethod(kyberMeta, @selector(KeyGen), swizzled_kyberKeyGen, &g_origKyberKeyGen);
            (void)swizzleMethod(kyberPrivCls, @selector(init), swizzled_kyberPrivInit, &g_origKyberPrivInit);
            if (kOk) {
                os_log_info(compatLog(), "installed Kyber1024 AP software fallback");
            }
        }
        if (ok) {
            installBaaCompatHooks();
            g_hooksInstalled.store(true, std::memory_order_release);
            os_log_info(compatLog(), "installed SecKeyP256Private software fallback");
        } else {
            os_log_error(compatLog(), "failed to install one or more SecKeyP256Private hooks");
        }
    });
    return g_hooksInstalled.load(std::memory_order_acquire);
}

bool isIdentityServicesProcess(void) {
    const char *force = getenv("UNIXNU_IDS_COMPAT_FORCE");
    if (force && strcmp(force, "1") == 0) {
        return true;
    }
    CFBundleRef mainBundle = CFBundleGetMainBundle();
    CFStringRef bundleID = mainBundle ? CFBundleGetIdentifier(mainBundle) : nullptr;
    if (bundleID && CFEqual(bundleID, CFSTR("com.apple.identityservicesd"))) {
        return true;
    }
    char pathBuf[1024];
    uint32_t size = sizeof(pathBuf);
    if (_NSGetExecutablePath(pathBuf, &size) == 0) {
        static const char kSuffix[] = "/identityservicesd";
        size_t len = strlen(pathBuf);
        size_t slen = sizeof(kSuffix) - 1;
        if (len >= slen && strcmp(pathBuf + len - slen, kSuffix) == 0) {
            return true;
        }
    }
    return false;
}

void unixnu_ids_compat_entry(void) {
    const char *keepEnv = getenv("UNIXNU_IDS_COMPAT_KEEP_ENV");
    if (!keepEnv || strcmp(keepEnv, "1") != 0) {
        unsetenv("DYLD_INSERT_LIBRARIES");
    }
    const char *disabled = getenv("UNIXNU_IDS_COMPAT_DISABLE");
    if (disabled && strcmp(disabled, "1") == 0) {
        return;
    }
    const char *forceSw = getenv("UNIXNU_IDS_COMPAT_FORCE_SW");
    if (forceSw && strcmp(forceSw, "1") == 0) {
        g_forceSoftwareFallback.store(true, std::memory_order_relaxed);
    }
    const char *baaCompat = getenv("UNIXNU_IDS_COMPAT_BAA_COMPAT");
    if (baaCompat && strcmp(baaCompat, "0") == 0) {
        g_baaCompatDisabled.store(true, std::memory_order_relaxed);
    }
    if (!isIdentityServicesProcess()) {
        return;
    }
    if (installIdsCompatHooks()) {
        scheduleCoreFpHelperProbe();
    }
}

}  // namespace

extern "C" __attribute__((visibility("default"))) int unixnu_ids_compat_install_for_testing(int force_software) {
    g_forceSoftwareFallback.store(force_software != 0, std::memory_order_relaxed);
    const char *baaCompat = getenv("UNIXNU_IDS_COMPAT_BAA_COMPAT");
    g_baaCompatDisabled.store(baaCompat && strcmp(baaCompat, "0") == 0, std::memory_order_relaxed);
    return installIdsCompatHooks() ? 1 : 0;
}

extern "C" __attribute__((visibility("default"))) uint32_t unixnu_ids_compat_generated_count_for_testing(void) {
    return g_swKeysGenerated.load(std::memory_order_relaxed);
}

extern "C" __attribute__((visibility("default"))) uint32_t unixnu_ids_compat_imported_count_for_testing(void) {
    return g_swKeysImported.load(std::memory_order_relaxed);
}

extern "C" __attribute__((visibility("default"))) uint32_t unixnu_ids_compat_kyber_count_for_testing(void) {
    return g_swKyberGenerated.load(std::memory_order_relaxed);
}

extern "C" __attribute__((visibility("default"))) uint32_t unixnu_ids_compat_baa_suppressed_count_for_testing(void) {
    return g_baaSuppressedCount.load(std::memory_order_relaxed);
}

extern "C" __attribute__((visibility("default"))) int unixnu_ids_compat_probe_corefp_helper_for_testing(
    const char *socket_path,
    char *out_json,
    size_t out_cap) {
    return probeCoreFpHelperStatus(socket_path, out_json, out_cap);
}

extern "C" __attribute__((visibility("default"))) NSDictionary *unixnu_ids_compat_strip_baa_headers_for_testing(
    NSDictionary *headers) {
    return isBaaCompatActive() ? stripBaaHeaders(headers) : headers;
}

@interface UniXNUIdsCompatBootstrap : NSObject
@end

@implementation UniXNUIdsCompatBootstrap
+ (void)load {
    unixnu_ids_compat_entry();
}
@end
