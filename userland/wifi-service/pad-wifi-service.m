// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 native macOS Wi-Fi userland coordination service:
//   - `kick`: verifies airportd adoption of en0 once per boot (restarting airportd if needed)
//             and triggers the optional first-boot Known Network importer (`org.opd2404.wifi-join`).
//   - `controls`: hands off the boot-ON power guard (`machdep.opd2404_wifi_power_explicit=1`)
//                 once a real console desktop user and SCDynamicStore AirPort state are stable,
//                 with a bounded timeout fallback so user power-off is never permanently blocked.
//   - `join`: imports an optional root-only installer profile (`/private/var/db/opd2404-wifi/profile`)
//             into macOS System.keychain + CoreWLAN Known Networks AT MOST ONCE, immediately
//             shredding and unlinking the seeded profile after consumption.

#import <Foundation/Foundation.h>
#import <CoreFoundation/CoreFoundation.h>
#import <SystemConfiguration/SystemConfiguration.h>
#import <CoreWLAN/CoreWLAN.h>
#import <Security/Security.h>
#import <IOKit/IOKitLib.h>

#include "DesktopGate.h"
#include "WifiProfile.h"

#include <errno.h>
#include <fcntl.h>
#include <libproc.h>
#include <signal.h>
#include <spawn.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/wait.h>
#include <syslog.h>
#include <time.h>
#include <unistd.h>

__attribute__((used)) static const char kWifiServiceABI[] = "opd2404-wifi-v3-service-r2";

extern char **environ;

static const char kMigrationStatusPath[] = "/private/var/db/opd2404-wifi-migration";
static const char kSeedInstallPath[] = OPD2404_WIFI_PROFILE_DIR "/install-id";
static const char kBootInstallPath[] = "/private/var/ngpu/etc/wifi/install-id";
static const char kSeedReceiptPath[] = OPD2404_WIFI_PROFILE_DIR "/first-boot";
static const char kRestartReceiptPath[] = "/private/var/run/opd2404-airportd-restart";
static const char kKickReceiptPath[] = "/private/var/run/opd2404-airportd-kick";

struct apple80211_wire_req {
    char name[16];
    int32_t type;
    int32_t value;
    uint32_t length;
    uint32_t pad;
    uint64_t data;
};
_Static_assert(sizeof(struct apple80211_wire_req) == 40 &&
               offsetof(struct apple80211_wire_req, data) == 32,
               "Apple80211 ioctl request ABI");

static void secure_wipe(void *ptr, size_t len)
{
    volatile uint8_t *p = (volatile uint8_t *)ptr;
    while (len--) *p++ = 0u;
}

static int read_sysctl_int(const char *name, int *out)
{
    int val = 0;
    size_t sz = sizeof(val);
    if (sysctlbyname(name, &val, &sz, NULL, 0) != 0 || sz != sizeof(val)) return -1;
    if (out) *out = val;
    return 0;
}

static int write_sysctl_int(const char *name, int val)
{
    return sysctlbyname(name, NULL, NULL, &val, sizeof(val));
}

static int read_boot_uuid(char out[64])
{
    size_t sz = 64;
    memset(out, 0, 64);
    if (sysctlbyname("kern.bootsessionuuid", out, &sz, NULL, 0) != 0) return -1;
    if (sz < 36 || out[0] == '\0') return -1;
    out[63] = '\0';
    return 0;
}

static CFStringRef copy_wifi_bsd_name(void)
{
    const char *classes[] = { "ShengEthernet", "IO80211Controller" };
    for (size_t i = 0; i < sizeof(classes) / sizeof(classes[0]); ++i) {
        io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(classes[i]));
        if (!svc) continue;
        CFTypeRef prop = IORegistryEntrySearchCFProperty(
            svc, kIOServicePlane, CFSTR("BSD Name"), kCFAllocatorDefault, kIORegistryIterateRecursively);
        IOObjectRelease(svc);
        if (prop && CFGetTypeID(prop) == CFStringGetTypeID()) {
            return (CFStringRef)prop;
        }
        if (prop) CFRelease(prop);
    }
    return CFSTR("en0");
}

static int raw_apple80211(int type, void *data, uint32_t length, int is_set)
{
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) return errno;
    struct apple80211_wire_req req;
    memset(&req, 0, sizeof(req));
    req.type = type;
    req.length = length;
    req.data = (uintptr_t)data;

    CFStringRef bsd = copy_wifi_bsd_name();
    Boolean ok = bsd && CFStringGetCString(bsd, req.name, sizeof(req.name), kCFStringEncodingASCII);
    if (bsd) CFRelease(bsd);
    if (!ok) strlcpy(req.name, "en0", sizeof(req.name));

    const unsigned long cmd = is_set ? 0x802869c8UL : 0xc02869c9UL;
    int err = ioctl(fd, cmd, &req) ? errno : 0;
    close(fd);
    return err;
}

static pid_t find_daemon_pid(const char *target_name)
{
    const int est = proc_listallpids(NULL, 0);
    if (est <= 0) return 0;
    const int cap = est + 64;
    pid_t *pids = (pid_t *)calloc((size_t)cap, sizeof(pid_t));
    if (!pids) return 0;
    const int listed = proc_listallpids(pids, cap * (int)sizeof(pid_t));
    const int count = opd2404_wifi_clamp_pid_count(listed, cap);
    pid_t found = 0;
    for (int i = 0; i < count; ++i) {
        if (pids[i] <= 0) continue;
        char name[64] = {0};
        if (proc_name(pids[i], name, sizeof(name)) > 0 && strcmp(name, target_name) == 0) {
            found = pids[i];
            break;
        }
    }
    free(pids);
    return found;
}

static int run_launchctl(const char *arg1, const char *arg2, const char *arg3)
{
    const char *argv[5] = { "/bin/launchctl", arg1, arg2, arg3, NULL };
    pid_t pid = 0;
    if (posix_spawn(&pid, "/bin/launchctl", NULL, NULL, (char *const *)argv, environ) != 0) {
        return -1;
    }
    int status = 0;
    pid_t w;
    do {
        w = waitpid(pid, &status, 0);
    } while (w < 0 && errno == EINTR);
    if (w != pid || !WIFEXITED(status)) return -1;
    return WEXITSTATUS(status);
}

// Receipt and install checks return 1 for a match, 0 for absent or invalid
// evidence, and -1 only when an I/O error prevents a decision.
static int boot_receipt_status(const char *path, const char *boot_uuid)
{
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return (errno == ENOENT || errno == ENOTDIR) ? 0 : -1;
    struct stat st;
    char buf[80] = {0};
    if (fstat(fd, &st) != 0) {
        close(fd);
        return -1;
    }
    if (!S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & 077) != 0 ||
        st.st_size <= 0 || (size_t)st.st_size >= sizeof(buf)) {
        close(fd);
        return 0;
    }
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n != st.st_size) return -1;
    const size_t want = strlen(boot_uuid);
    return (size_t)n == want + 1 && buf[want] == '\n' && memcmp(buf, boot_uuid, want) == 0;
}

static int check_boot_receipt(const char *path, const char *boot_uuid)
{
    return boot_receipt_status(path, boot_uuid) == 1;
}

static int write_boot_receipt(const char *path, const char *boot_uuid)
{
    char tmp_path[1024];
    int n = snprintf(tmp_path, sizeof(tmp_path), "%s.XXXXXX", path);
    if (n < 0 || (size_t)n >= sizeof(tmp_path)) return -1;
    int fd = mkstemp(tmp_path);
    if (fd < 0) return -1;
    (void)fchmod(fd, 0600);
    char line[80];
    int len = snprintf(line, sizeof(line), "%s\n", boot_uuid);
    if (len <= 0 || (size_t)len >= sizeof(line) ||
        write(fd, line, (size_t)len) != len || fsync(fd) != 0) {
        close(fd);
        unlink(tmp_path);
        return -1;
    }
    close(fd);
    if (rename(tmp_path, path) != 0) {
        unlink(tmp_path);
        return -1;
    }
    return 0;
}

static uint64_t monotonic_ms(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_UPTIME_RAW, &ts) != 0) return 0u;
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)(ts.tv_nsec / 1000000L);
}

static int airportd_adopted_once(pid_t *adopted_out)
{
    pid_t live_pid = find_daemon_pid("airportd");
    int kern_pid = 0;
    if (live_pid > 0 &&
        read_sysctl_int("machdep.opd2404_wifi_airportd_pid", &kern_pid) == 0 &&
        kern_pid == (int)live_pid) {
        if (adopted_out) *adopted_out = live_pid;
        return 1;
    }
    return 0;
}

static int wait_for_airportd_adoption_ms(unsigned timeout_ms, pid_t *adopted_out)
{
    if (airportd_adopted_once(adopted_out)) return 1;
    if (timeout_ms == 0u) return 0;
    const uint64_t start = monotonic_ms();
    const unsigned max_iters = (timeout_ms + 99u) / 100u;
    for (unsigned i = 0; i < max_iters; ++i) {
        usleep(100u * 1000u);
        if (airportd_adopted_once(adopted_out)) return 1;
        const uint64_t now = monotonic_ms();
        if (start > 0u && now >= start && now - start >= (uint64_t)timeout_ms) break;
    }
    return 0;
}

// ---------------------------------------------------------------------------
// Subcommand 1: `kick`
// ---------------------------------------------------------------------------
static int check_seed_lifetime(const char *boot, int first_check);

static int cmd_kick(void)
{
    if (geteuid() != 0) return 1;
    char boot[64];
    if (read_boot_uuid(boot) != 0) return 1;
    // Bound the seed even when the driver never starts or launchd cannot run join.
    if (check_seed_lifetime(boot, 1) < 0)
        fprintf(stderr, "pad-wifi-service kick: unable to bind first-boot profile\n");
    // The receipt proves adoption only. A failed launch must remain retryable.
    if (!check_boot_receipt(kKickReceiptPath, boot)) {

        int ready = 0;
        const uint64_t ready_start = monotonic_ms();
        for (unsigned i = 0; i < 900u; ++i) {
            if (read_sysctl_int("machdep.opd2404_wifi_ready", &ready) == 0 && ready == 1) {
                break;
            }
            const uint64_t now = monotonic_ms();
            if (ready_start > 0u && now >= ready_start && now - ready_start >= 180000u) break;
            usleep(200u * 1000u);
        }
        if (ready != 1) {
            fprintf(stderr, "pad-wifi-service kick: stage=driver_ready status=timeout after=180s\n");
            return 1;
        }
        fprintf(stdout, "pad-wifi-service kick: stage=driver_ready status=ok\n");
        fflush(stdout);

        pid_t adopted_pid = 0;
        const char *mode = "observed";
        if (!airportd_adopted_once(&adopted_pid)) {
            pid_t cur = find_daemon_pid("airportd");
            if (cur > 0) {
                // Fast probe (2s @ 100ms) instead of blindly waiting 12s before restarting
                // a pre-driver airportd instance that has not adopted en0 yet.
                if (!wait_for_airportd_adoption_ms(2000u, &adopted_pid)) {
                    // KeepAlive retries must never loop over hard restarts of a live daemon.
                    mode = "waiting";
                    if (!check_boot_receipt(kRestartReceiptPath, boot)) {
                        const int rc = run_launchctl("kickstart", "-k", "system/com.apple.airportd");
                        if (rc != 0) {
                            fprintf(stderr, "pad-wifi-service kick: stage=airportd_restart status=failed rc=%d\n", rc);
                            return 1;
                        }
                        if (write_boot_receipt(kRestartReceiptPath, boot) != 0) return 1;
                        mode = "restarted";
                    }
                    if (!wait_for_airportd_adoption_ms(30000u, &adopted_pid)) {
                        fprintf(stderr, "pad-wifi-service kick: stage=airportd_adoption status=timeout mode=%s\n", mode);
                        return 1;
                    }
                }
            } else {
                mode = "started";
                int start_rc = -1;
                for (unsigned attempt = 0; attempt < 3u; ++attempt) {
                    if (airportd_adopted_once(&adopted_pid)) {
                        start_rc = 0;
                        break;
                    }
                    start_rc = run_launchctl("kickstart", "system/com.apple.airportd", NULL);
                    if (start_rc == 0) break;
                    fprintf(stderr,
                            "pad-wifi-service kick: stage=airportd_start status=failed attempt=%u rc=%d\n",
                            attempt + 1u, start_rc);
                    if (attempt + 1u < 3u) usleep((attempt + 1u) * 500u * 1000u);
                }
                if (start_rc != 0 && !airportd_adopted_once(&adopted_pid)) {
                    return 1;
                }
                if (!adopted_pid && !wait_for_airportd_adoption_ms(30000u, &adopted_pid)) {
                    fprintf(stderr, "pad-wifi-service kick: stage=airportd_adoption status=timeout mode=%s\n", mode);
                    return 1;
                }
            }
        }

        if (write_boot_receipt(kKickReceiptPath, boot) != 0) return 1;
        fprintf(stdout, "pad-wifi-service kick: stage=airportd_adoption status=ok mode=%s airportd_pid=%d\n",
                mode, (int)adopted_pid);
        fflush(stdout);
    }

    // The driver's operation counter and boot record can appear after launchd.
    // Retry only on this boot, always against operation zero and the original deadline.
    for (unsigned retry = 0; ; ++retry) {
        int lifetime = check_seed_lifetime(boot, 1);
        if (lifetime >= 0) break;
        if (lifetime != -2 || retry == 60) return 1;
        sleep(1);
    }
    struct stat pst;
    if (lstat(OPD2404_WIFI_PROFILE_PATH, &pst) != 0) {
        if (errno != ENOENT) return 1;
        fprintf(stdout, "pad-wifi-service kick: stage=join_trigger status=skipped(no_profile)\n");
        fflush(stdout);
        return 0;
    }

    int launched = 0;
    for (unsigned i = 0; i < 15; ++i) {
        if (!launched)
            launched = run_launchctl("kickstart", "system/org.opd2404.wifi-join", NULL) == 0;
        sleep(1);
        if (lstat(OPD2404_WIFI_PROFILE_PATH, &pst) != 0 && errno == ENOENT) {
            fprintf(stdout, "pad-wifi-service kick: stage=join_trigger status=seed_retired\n");
            return 0;
        }
    }
    fprintf(stderr, "pad-wifi-service kick: stage=join_trigger status=unclaimed launched=%d\n", launched);
    return 1;
}

// ---------------------------------------------------------------------------
// Subcommand 2: `controls`
// ---------------------------------------------------------------------------
struct desktop_sample {
    uid_t uid;
    int desktop;
    int published;
    int power_on;
};

static struct desktop_sample sample_desktop_state(SCDynamicStoreRef store)
{
    struct desktop_sample s = { 0, 0, 0, 0 };
    gid_t gid = 0;
    CFStringRef user = SCDynamicStoreCopyConsoleUser(store, &s.uid, &gid);
    s.desktop = user && s.uid >= 501 &&
                !CFEqual(user, CFSTR("loginwindow")) &&
                !CFEqual(user, CFSTR("_mbsetupuser"));
    if (user) CFRelease(user);

    CFStringRef bsd = copy_wifi_bsd_name();
    CFStringRef key = bsd ? CFStringCreateWithFormat(
        NULL, NULL, CFSTR("State:/Network/Interface/%@/AirPort"), bsd) : NULL;
    CFPropertyListRef val = key ? SCDynamicStoreCopyValue(store, key) : NULL;
    if (key) CFRelease(key);
    if (bsd) CFRelease(bsd);
    s.published = val && CFGetTypeID(val) == CFDictionaryGetTypeID() &&
                  CFDictionaryGetCount((CFDictionaryRef)val) > 0;
    if (val) CFRelease(val);

    uint32_t power[6] = {0};
    s.power_on = (raw_apple80211(19, power, sizeof(power), 0) == 0 &&
                  power[0] == 1u && power[1] == 1u && power[2] == 1u);
    return s;
}

static int explicit_gate_armed(void)
{
    int val = 0;
    return read_sysctl_int("machdep.opd2404_wifi_power_explicit", &val) == 0 && val == 1;
}

static int cmd_controls(int probe_only)
{
    SCDynamicStoreRef store = SCDynamicStoreCreate(NULL, CFSTR("Opd2404WifiControls"), NULL, NULL);
    if (!store) return 1;

    if (probe_only) {
        struct desktop_sample s = sample_desktop_state(store);
        printf("console_desktop=%s\nsc_published=%s\nraw_power_on=%s\nguard_armed=%s\n",
               s.desktop ? "yes" : "no",
               s.published ? "yes" : "no",
               s.power_on ? "yes" : "no",
               explicit_gate_armed() ? "yes" : "no");
        CFRelease(store);
        return 0;
    }

    if (geteuid() != 0) {
        CFRelease(store);
        return 1;
    }

    openlog("pad-wifi-controls", LOG_PID, LOG_DAEMON);
    struct opd2404_wifi_desktop_gate gate = { 0u, 0u };
    uint32_t desktop_ticks = 0u;
    uint32_t total_ticks = 0u;
    for (;;) {
        if (explicit_gate_armed()) break;
        struct desktop_sample s = sample_desktop_state(store);
        ++total_ticks;
        if (s.desktop) ++desktop_ticks;
        else desktop_ticks = 0u;

        if (opd2404_wifi_desktop_ready(&gate, (uint32_t)s.uid, s.desktop, s.published, s.power_on)) {
            struct desktop_sample again = sample_desktop_state(store);
            if (again.desktop && again.published && again.power_on &&
                (uint32_t)again.uid == gate.prior_uid) {
                if (write_sysctl_int("machdep.opd2404_wifi_power_explicit", 1) == 0 &&
                    explicit_gate_armed()) {
                    syslog(LOG_NOTICE,
                           "OPD2404 Wi-Fi desktop handoff=normal (uid=%u ticks=%u); menu bar power toggle unlocked",
                           (unsigned)s.uid, total_ticks);
                    break;
                }
            }
            gate.stable = 0u;
        } else if (opd2404_wifi_desktop_gate_timed_out(desktop_ticks, total_ticks)) {
            if (write_sysctl_int("machdep.opd2404_wifi_power_explicit", 1) == 0 &&
                explicit_gate_armed()) {
                syslog(LOG_WARNING,
                       "OPD2404 Wi-Fi desktop handoff=timeout_fallback (desktop=%d sc_published=%d raw_power_on=%d desktop_ticks=%u total_ticks=%u); unlocked menu bar power toggle",
                       s.desktop, s.published, s.power_on, desktop_ticks, total_ticks);
                break;
            }
        }
        sleep(2);
    }
    closelog();
    CFRelease(store);
    return 0;
}

// ---------------------------------------------------------------------------
// Subcommand 3: `join` (One-shot first-boot profile -> System.keychain & CoreWLAN)
// ---------------------------------------------------------------------------
extern OSStatus CWAddNetworkProfile(CWNetworkProfile *, SFAuthorization *);
extern OSStatus CWKeychainFindWiFiPassword(CWKeychainDomain, NSData *, NSString **);
extern OSStatus SecTrustedApplicationCreateApplicationGroup(
    const char *, SecCertificateRef, SecTrustedApplicationRef *);

@interface CWFNetworkProfile : NSObject
@property (readonly) NSData *SSID;
@property (readonly) uint64_t supportedSecurityTypes;
@property (readonly, getter=isSystemMode) BOOL systemMode;
@property (readonly, getter=isAutoJoinDisabled) BOOL autoJoinDisabled;
@property (readonly) NSDate *networkDisabledUntilDate;
@property (readonly) NSString *identifier;
- (instancetype)initWithExternalForm:(NSDictionary *)form;
@end

@interface CWNetworkProfile (Opd2404CoreWiFi)
- (CWFNetworkProfile *)coreWiFiNetworkProfile;
@end

@interface CWFKeyValueStore : NSObject
- (instancetype)initWithType:(NSInteger)type identifier:(NSString *)identifier;
- (void)activate;
- (NSDictionary *)dictionaryRepresentation;
@end

enum saved_state {
    kSavedReady = 0,
    kSavedUnavailable = 1,
    kSavedPreserved = 2,
};

enum known_state {
    kKnownUnavailable = 0,
    kKnownAbsent = 1,
    kKnownMatches = 2,
    kKnownPreserve = 3,
};

static int safe_open_profile(const char *path)
{
    char dir[1024];
    const size_t len = strlen(path);
    if (len == 0 || len >= sizeof(dir)) return -1;
    memcpy(dir, path, len + 1);
    char *slash = strrchr(dir, '/');
    if (!slash || slash == dir) return -1;
    *slash = '\0';

    struct stat ds;
    if (lstat(dir, &ds) != 0) return errno == ENOENT ? -2 : -1;
    if (!S_ISDIR(ds.st_mode) || ds.st_uid != 0 || (ds.st_mode & 077) != 0) {
        fprintf(stderr, "pad-wifi-service join: directory must be root-owned mode 0700\n");
        return -1;
    }
    int fd = open(path, O_RDWR | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return errno == ENOENT ? -2 : -1;
    struct stat fs;
    if (fstat(fd, &fs) != 0 || !S_ISREG(fs.st_mode) || fs.st_uid != 0 ||
        (fs.st_mode & 077) != 0 || fs.st_size <= 0 || fs.st_size > 4096) {
        fprintf(stderr, "pad-wifi-service join: profile must be root-owned mode 0600 regular file <= 4096B\n");
        close(fd);
        return -1;
    }
    return fd;
}

// Remove the pathname before provisioning, then zero and sync the open file.
static int consume_and_shred_profile(const char *path, int fd)
{
    struct stat fs, entry;
    if (fstat(fd, &fs) != 0 || lstat(path, &entry) != 0 ||
        fs.st_dev != entry.st_dev || fs.st_ino != entry.st_ino ||
        !S_ISREG(fs.st_mode) || fs.st_nlink != 1 || fs.st_size <= 0 || fs.st_size > 4096)
        return -1;
    // Unlink first: even if the importer terminates while waiting for
    // System.keychain, a later boot must not re-add a forgotten network.
    if (unlink(path) != 0) return -1;
    if (!strcmp(path, OPD2404_WIFI_PROFILE_PATH) &&
        unlink(kSeedReceiptPath) != 0 && errno != ENOENT)
        fprintf(stderr, "pad-wifi-service join: cannot remove first-boot receipt\n");
    if (!strcmp(path, OPD2404_WIFI_PROFILE_PATH) &&
        unlink(kSeedInstallPath) != 0 && errno != ENOENT)
        fprintf(stderr, "pad-wifi-service join: cannot remove install marker\n");
    uint8_t zeros[512] = {0};
    for (off_t off = 0; off < fs.st_size;) {
        size_t size = (size_t)(fs.st_size - off);
        if (size > sizeof(zeros)) size = sizeof(zeros);
        ssize_t n = pwrite(fd, zeros, size, off);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        off += n;
    }
    if (fsync(fd) != 0) return -1;
    char dir[1024];
    const size_t len = strlen(path);
    if (len > 1 && len < sizeof(dir)) {
        memcpy(dir, path, len + 1);
        char *slash = strrchr(dir, '/');
        if (slash && slash != dir) {
            *slash = '\0';
            (void)rmdir(dir);
        }
    }
    return 0;
}

// Use boot identity and uptime rather than wall time (unreliable before network time sync).
// Firmware, not launchd ordering, determines the eligible boot.
static int current_install_seed(void)
{
    // Fresh Data and the boot addon carry the same random identifier.
    // Upgrade replaces the addon marker even if an older seed survived.
    int fd = open(kBootInstallPath, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return (errno == ENOENT || errno == ENOTDIR) ? 0 : -1;
    struct stat st;
    char id[34] = {0};
    if (fstat(fd, &st) != 0) {
        close(fd);
        return -1;
    }
    int valid = S_ISREG(st.st_mode) && st.st_uid == 0 && !(st.st_mode & 022) && st.st_size == 33;
    ssize_t n = valid ? read(fd, id, sizeof(id)) : 0;
    close(fd);
    if (valid && n != 33) return -1;
    if (!valid || id[32] != '\n' || strspn(id, "0123456789abcdef") != 32) return 0;
    id[32] = 0;
    return boot_receipt_status(kSeedInstallPath, id);
}

static int check_seed_lifetime(const char *boot, int first_check)
{
    int fd = safe_open_profile(OPD2404_WIFI_PROFILE_PATH);
    if (fd == -2) return 0;
    if (fd < 0) return -1;
    struct timespec uptime;
    if (clock_gettime(CLOCK_UPTIME_RAW, &uptime) != 0) {
        close(fd);
        return -1;
    }
    struct stat st;
    int first = 0, operation = -1;
    const int observed = read_sysctl_int("hw.opd2404_first_darwin", &first);
    const int operationStatus = read_sysctl_int("machdep.opd2404_wifi_operation", &operation);
    // A known later boot or a user operation is conclusive even if the other
    // sysctl is not ready. Missing evidence never authorizes joining.
    const int retired = uptime.tv_sec >= 600 || (!observed && first != 1) ||
                        (!operationStatus && operation != 0);
    if (!retired && (observed || operationStatus)) {
        close(fd);
        return -2;
    }
    const int bound = retired ? 0 : current_install_seed();
    if (bound < 0) {
        close(fd);
        return -2;
    }
    // Only a matching install may create or reuse a first-boot receipt.
    // A missing install-id retires the seed on this pass, even on first boot.
    if (bound == 1 && first_check && lstat(kSeedReceiptPath, &st) != 0) {
        if (errno != ENOENT && errno != ENOTDIR) {
            close(fd);
            return -2;
        }
        if (errno == ENOENT && write_boot_receipt(kSeedReceiptPath, boot) != 0) {
            close(fd);
            return -1;
        }
    }
    int result = 0;
    const int receipt = bound == 1 ? boot_receipt_status(kSeedReceiptPath, boot) : 0;
    if (receipt < 0) {
        close(fd);
        return -2;
    }
    if (!receipt) {
        if (write_boot_receipt(kMigrationStatusPath, "manual-join-required") != 0)
            fprintf(stderr, "pad-wifi-service join: cannot save expiry status\n");
        result = consume_and_shred_profile(OPD2404_WIFI_PROFILE_PATH, fd) == 0 ? 1 : -1;
        fprintf(stderr, "pad-wifi-service join: unbound or expired installer seed, retired=%d\n", result > 0);
    }
    close(fd);
    return result;
}

static enum known_state inspect_known_networks(NSDictionary *records, NSData *ssid, uint64_t mask, BOOL exact)
{
    if (!records) return kKnownUnavailable;
    Class cls = NSClassFromString(@"CWFNetworkProfile");
    if (!cls) return kKnownUnavailable;

    NSUInteger count = 0;
    BOOL matches = NO;
    for (NSString *key in records) {
        if (![key hasPrefix:@"wifi.network.ssid."] || ![records[key] isKindOfClass:NSDictionary.class]) {
            continue;
        }
        CWFNetworkProfile *prof = [[cls alloc] initWithExternalForm:records[key]];
        if (![prof.SSID isEqualToData:ssid]) continue;
        ++count;
        const uint64_t sec = prof.supportedSecurityTypes;
        matches = [prof.identifier isEqualToString:key] &&
                  prof.isSystemMode &&
                  !prof.isAutoJoinDisabled &&
                  [prof.networkDisabledUntilDate timeIntervalSinceNow] <= 0 &&
                  (exact ? (sec == mask) : ((sec & mask) == mask));
    }
    if (count == 0) return kKnownAbsent;
    return (count == 1 && matches) ? kKnownMatches : kKnownPreserve;
}

static CWFKeyValueStore *open_known_store(void)
{
    Class cls = NSClassFromString(@"CWFKeyValueStore");
    if (!cls) return nil;
    CWFKeyValueStore *store = [[cls alloc] initWithType:1 identifier:@"com.apple.wifi.known-networks"];
    [store activate];
    return store;
}

static BOOL migration_allowed(CWInterface *iface, int baseline, int installer)
{
    int current = -1;
    if (!iface || !iface.powerOn || iface.ssidData.length || baseline < 0) return NO;
    if (installer) {
        // 一旦桌面门控开放或驱动出现过任意人工操作计数，即把网络选择权完整交还给用户；
        // 默认自动登录进入桌面但门控尚未交接且零操作时，仍允许完成首启凭据导入。
        int handedOff = 0;
        if (baseline != 0 ||
            read_sysctl_int("machdep.opd2404_wifi_power_explicit", &handedOff) != 0 || handedOff) return NO;
    }
    return read_sysctl_int("machdep.opd2404_wifi_operation", &current) == 0 && current == baseline;
}

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
static OSStatus create_airport_keychain_item(SecKeychainRef keychain, NSData *ssid, NSData *password,
    CWInterface *iface, int baseline, int installer)
{
    const char *apps[] = { NULL, "/usr/libexec/airportd" };
    NSMutableArray *trusted = [NSMutableArray array];
    for (size_t i = 0; i < sizeof(apps) / sizeof(apps[0]); ++i) {
        SecTrustedApplicationRef app = NULL;
        OSStatus st = SecTrustedApplicationCreateFromPath(apps[i], &app);
        if (st != errSecSuccess) return st;
        [trusted addObject:CFBridgingRelease(app)];
    }
    SecTrustedApplicationRef group = NULL;
    OSStatus st = SecTrustedApplicationCreateApplicationGroup("AirPort", NULL, &group);
    if (st != errSecSuccess) return st;
    [trusted addObject:CFBridgingRelease(group)];

    SecAccessRef access = NULL;
    st = SecAccessCreate(CFSTR("AirPort"), (__bridge CFArrayRef)trusted, &access);
    if (st != errSecSuccess) return st;

    static const char kSvc[] = "AirPort";
    static const char kDesc[] = "AirPort network password";
    SecKeychainAttribute attrs[] = {
        { kSecServiceItemAttr, (UInt32)(sizeof(kSvc) - 1), (void *)kSvc },
        { kSecAccountItemAttr, (UInt32)ssid.length, (void *)ssid.bytes },
        { kSecLabelItemAttr, (UInt32)ssid.length, (void *)ssid.bytes },
        { kSecDescriptionItemAttr, (UInt32)(sizeof(kDesc) - 1), (void *)kDesc },
    };
    SecKeychainAttributeList list = {
        (UInt32)(sizeof(attrs) / sizeof(attrs[0])),
        attrs,
    };
    if (!migration_allowed(iface, baseline, installer)) {
        CFRelease(access);
        return errSecUserCanceled;
    }
    st = SecKeychainItemCreateFromContent(
        kSecGenericPasswordItemClass, &list,
        (UInt32)password.length, password.bytes,
        keychain, access, NULL);
    CFRelease(access);
    return st;
}

static enum saved_state ensure_system_keychain_password(NSData *ssid, NSString *password,
    CWInterface *iface, int baseline, int installer)
{
    if (SecKeychainSetUserInteractionAllowed(false) != errSecSuccess) return kSavedUnavailable;
    SecKeychainRef keychain = NULL;
    if (SecKeychainOpen("/Library/Keychains/System.keychain", &keychain) != errSecSuccess) {
        return kSavedUnavailable;
    }
    OSStatus st = SecKeychainUnlock(keychain, 0, NULL, false);
    NSString *stored = nil;
    if (st == errSecSuccess) {
        st = CWKeychainFindWiFiPassword(kCWKeychainDomainSystem, ssid, &stored);
    }
    if (st == errSecAuthFailed || st == errSecInteractionNotAllowed) {
        SecKeychainItemRef item = NULL;
        OSStatus meta = SecKeychainFindGenericPassword(
            keychain, 7, "AirPort", (UInt32)ssid.length, ssid.bytes, NULL, NULL, &item);
        if (item) CFRelease(item);
        CFRelease(keychain);
        return meta == errSecSuccess ? kSavedPreserved : kSavedUnavailable;
    }
    if (st == errSecItemNotFound) {
        NSData *pwData = [password dataUsingEncoding:NSUTF8StringEncoding];
        if (!pwData) {
            CFRelease(keychain);
            return kSavedUnavailable;
        }
        st = create_airport_keychain_item(keychain, ssid, pwData, iface, baseline, installer);
        if (st == errSecSuccess || st == errSecDuplicateItem) {
            st = CWKeychainFindWiFiPassword(kCWKeychainDomainSystem, ssid, &stored);
        }
    }
    CFRelease(keychain);
    if (st == errSecUserCanceled) return kSavedPreserved;
    if (st != errSecSuccess) return kSavedUnavailable;
    return [stored isEqualToString:password] ? kSavedReady : kSavedPreserved;
}
#pragma clang diagnostic pop

static enum saved_state provision_known_network(const struct opd2404_wifi_profile *p,
    CWInterface *iface, int baseline, int installer)
{
    if (!iface) return kSavedUnavailable;
    if (!migration_allowed(iface, baseline, installer)) return kSavedPreserved;
    NSData *ssid = [NSData dataWithBytes:p->ssid length:p->ssid_len];
    CWMutableNetworkProfile *mutableProfile = [CWMutableNetworkProfile networkProfile];
    mutableProfile.ssidData = ssid;
    mutableProfile.security = (p->security == Opd2404WifiSecSae) ? kCWSecurityWPA3Personal
                            : (p->psk_len > 0) ? kCWSecurityWPA2Personal
                            : kCWSecurityNone;
    CWFNetworkProfile *native = [mutableProfile coreWiFiNetworkProfile];
    if (!native) return kSavedUnavailable;

    const uint64_t submitted = native.supportedSecurityTypes;
    const uint64_t compat = (p->security == Opd2404WifiSecSae) ? 0x40ULL
                          : (p->psk_len > 0) ? 0x10ULL
                          : submitted;
    if (![native.SSID isEqualToData:ssid] || !compat || (submitted & compat) != compat) {
        return kSavedUnavailable;
    }

    CWFKeyValueStore *store = open_known_store();
    enum known_state known = inspect_known_networks([store dictionaryRepresentation], ssid, compat, NO);
    if (known == kKnownUnavailable) return kSavedUnavailable;
    if (known == kKnownPreserve) return kSavedPreserved;

    if (p->psk_len > 0) {
        NSString *pw = [[NSString alloc] initWithBytes:p->psk length:p->psk_len encoding:NSUTF8StringEncoding];
        if (!pw) return kSavedUnavailable;
        enum saved_state cred = ensure_system_keychain_password(ssid, pw, iface, baseline, installer);
        if (cred != kSavedReady) return cred;
    }

    if (known == kKnownMatches) return kSavedReady;
    if (!migration_allowed(iface, baseline, installer)) return kSavedPreserved;
    if (CWAddNetworkProfile(mutableProfile, nil) != errSecSuccess) return kSavedUnavailable;

    store = open_known_store();
    for (unsigned i = 0; i < 8; ++i) {
        if (inspect_known_networks([store dictionaryRepresentation], ssid, submitted, YES) == kKnownMatches) {
            return kSavedReady;
        }
        if (i < 7) sleep(1);
    }
    return kSavedUnavailable;
}

static int cmd_join(const char *profile_path)
{
    if (geteuid() != 0) return 1;
    const int fd = safe_open_profile(profile_path);
    if (fd == -2) {
        // No installer Wi-Fi profile seeded (or already consumed on first boot); silent success.
        return 0;
    }
    if (fd < 0) return 1;

    char boot[64];
    if (read_boot_uuid(boot) != 0 || !check_boot_receipt(kKickReceiptPath, boot)) {
        close(fd);
        return 1;
    }

    if (!strcmp(profile_path, OPD2404_WIFI_PROFILE_PATH)) {
        const int lifetime = check_seed_lifetime(boot, 0);
        if (lifetime != 0) {
            close(fd);
            return lifetime < 0 ? 1 : 0;
        }
    }
    // Record no SSID or credentials. A crash after removal must not be
    // mistaken for a successful migration, and must never trigger re-seeding.
    const int installer_seed = !strcmp(profile_path, OPD2404_WIFI_PROFILE_PATH);
    if (installer_seed && write_boot_receipt(kMigrationStatusPath, "manual-join-required") != 0)
        fprintf(stderr, "pad-wifi-service join: cannot save migration status\n");
    uint8_t raw[4097];
    memset(raw, 0, sizeof(raw));
    const ssize_t got = pread(fd, raw, sizeof(raw), 0);
    struct stat file;
    if (got <= 0 || got == (ssize_t)sizeof(raw) || fstat(fd, &file) || got != file.st_size ||
        consume_and_shred_profile(profile_path, fd) != 0) {
        fprintf(stderr, "pad-wifi-service join: unable to read or retire installer seed\n");
        close(fd);
        secure_wipe(raw, sizeof(raw));
        return 1;
    }
    close(fd);
    struct opd2404_wifi_profile prof;
    const char *problem = opd2404_wifi_profile_parse(raw, (uint32_t)got, &prof);
    secure_wipe(raw, sizeof(raw));
    if (problem) {
        fprintf(stderr, "pad-wifi-service join: rejected corrupt profile (%s); shredding\n", problem);
        opd2404_wifi_profile_wipe(&prof);
        return 1;
    }

    alarm(180);
    @autoreleasepool {
        int initialOperation = 0;
        const int canObserve = installer_seed ||
            read_sysctl_int("machdep.opd2404_wifi_operation", &initialOperation) == 0;
        NSString *bsdName = CFBridgingRelease(copy_wifi_bsd_name());
        CWInterface *iface = [[CWWiFiClient sharedWiFiClient] interfaceWithName:bsdName];

        enum saved_state st = canObserve ?
            provision_known_network(&prof, iface, initialOperation, installer_seed) : kSavedPreserved;
        if (st == kSavedUnavailable) {
            // System.keychain 或 CoreWLAN 接口在首启瞬间可能尚未发布；等待 10s 后重新查询接口再试一次。
            sleep(10);
            bsdName = CFBridgingRelease(copy_wifi_bsd_name());
            iface = [[CWWiFiClient sharedWiFiClient] interfaceWithName:bsdName];
            st = provision_known_network(&prof, iface, initialOperation, installer_seed);
        }
        fprintf(stdout, "pad-wifi-service join: known-network state=%s\n",
                st == kSavedReady ? "verified" : (st == kSavedPreserved ? "preserved" : "unavailable"));
        fflush(stdout);

        if (st == kSavedUnavailable) {
            fprintf(stderr, "pad-wifi-service join: migration failed after retry, seed retired\n");
            opd2404_wifi_profile_wipe(&prof);
            return 1;
        }

        if (installer_seed && write_boot_receipt(kMigrationStatusPath,
                st == kSavedReady ? "saved" : "preserved") != 0)
            fprintf(stderr, "pad-wifi-service join: cannot confirm migration status\n");
        if (st == kSavedReady && canObserve && iface && iface.powerOn) {
            NSData *wantSsid = [NSData dataWithBytes:prof.ssid length:prof.ssid_len];
            CWMutableNetworkProfile *saved = [CWMutableNetworkProfile networkProfile];
            saved.ssidData = wantSsid;
            saved.security = (prof.security == Opd2404WifiSecSae) ? kCWSecurityWPA3Personal
                : (prof.psk_len ? kCWSecurityWPA2Personal : kCWSecurityNone);
            const uint64_t compat = [saved coreWiFiNetworkProfile].supportedSecurityTypes;
            // Wait up to 12s for airportd native Auto-Join. Stop immediately if the interface
            // connects to ANY network (never hijack an active user connection) or powers off.
            for (unsigned w = 0; w < 12; ++w) {
                if (!iface.powerOn || iface.ssidData.length > 0) {
                    opd2404_wifi_profile_wipe(&prof);
                    return 0;
                }
                sleep(1);
            }
            CWFKeyValueStore *store = open_known_store();
            if (!compat || !iface.powerOn || iface.ssidData.length > 0 ||
                inspect_known_networks([store dictionaryRepresentation], wantSsid, compat, YES) != kKnownMatches) {
                opd2404_wifi_profile_wipe(&prof);
                return 0;
            }
            NSError *scanErr = nil;
            NSSet<CWNetwork *> *nets = [iface scanForNetworksWithSSID:wantSsid error:&scanErr];
            if (!iface.powerOn || iface.ssidData.length > 0) {
                opd2404_wifi_profile_wipe(&prof);
                return 0;
            }
            CWNetwork *best = nil;
            for (CWNetwork *cand in nets) {
                if (![cand.ssidData isEqualToData:wantSsid] || ![cand supportsSecurity:saved.security]) continue;
                if (!best || cand.rssiValue > best.rssiValue) best = cand;
            }
            if (best) {
                store = open_known_store();
                    if (!migration_allowed(iface, initialOperation, installer_seed) ||
                    inspect_known_networks([store dictionaryRepresentation], wantSsid, compat, YES) != kKnownMatches) {
                    opd2404_wifi_profile_wipe(&prof);
                    return 0;
                }
                NSString *pw = prof.psk_len
                    ? [[NSString alloc] initWithBytes:prof.psk length:prof.psk_len encoding:NSUTF8StringEncoding]
                    : nil;
                NSError *joinErr = nil;
                BOOL ok = [iface associateToNetwork:best password:pw error:&joinErr];
                fprintf(stdout, "pad-wifi-service join: fallback associate=%s err=%ld\n",
                        ok ? "ok" : "failed", (long)(joinErr ? joinErr.code : 0));
                fflush(stdout);
            }
        }
    }

    opd2404_wifi_profile_wipe(&prof);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "status") == 0) {
        // Never open, reimport or print an installer profile in a status query.
        const char *states[] = {"saved", "preserved", "manual-join-required"};
        for (size_t i = 0; i < sizeof(states) / sizeof(states[0]); ++i) {
            if (check_boot_receipt(kMigrationStatusPath, states[i])) {
                puts(states[i]);
                return 0;
            }
        }
        puts("unknown");
        return 1;
    }
    if (argc >= 2 && strcmp(argv[1], "kick") == 0) {
        return cmd_kick();
    }
    if (argc >= 2 && strcmp(argv[1], "controls") == 0) {
        const int probe = (argc == 3 && strcmp(argv[2], "--probe") == 0);
        return cmd_controls(probe);
    }
    if (argc >= 2 && strcmp(argv[1], "join") == 0) {
        const char *path = (argc >= 3) ? argv[2] : OPD2404_WIFI_PROFILE_PATH;
        return cmd_join(path);
    }
    fprintf(stderr, "usage: pad-wifi-service <status|kick|controls [--probe]|join [profile]>\n");
    return 2;
}
