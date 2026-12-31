/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* 参考 yzddmr6/onepluspad-2pro-macos 的 BootHandoff.h，按同卷 EFI/PREV 布局适配。 */
#ifndef OPD2404_HANDOFF_POLICY_H
#define OPD2404_HANDOFF_POLICY_H

#if defined(__has_include)
# if __has_include(<PadBoot/stage0/handoff.h>)
#  include <PadBoot/stage0/handoff.h>
#  include <PadBoot/guard/boot_guard.h>
#  include <PadBoot/picker_ui.h>
# endif
#endif
#ifndef BOOT_STAGE0_HANDOFF_H
#include "stage0/handoff.h"
#endif
#ifndef BOOT_GUARD_H
#include "guard/boot_guard.h"
#endif
#ifndef OPD2404_PICKER_UI_H
#include "picker_ui.h"
#endif

#define PAD_DARWIN_PRIMARY_KERNEL "\\EFI\\UniXNU\\Payloads\\kernel.macho"
#define PAD_DARWIN_PREV_KERNEL    "\\EFI\\PREV\\UniXNU\\Payloads\\kernel.macho"
#define PAD_MAINTENANCE_DIR       "\\EFI\\MAINT"
#define PAD_MAINTENANCE_IMAGE     "\\EFI\\MAINT\\installer.img"
#define PAD_MAINTENANCE_MANIFEST  "\\EFI\\MAINT\\manifest.json"
#define PAD_MAINTENANCE_REQUEST   "\\EFI\\MAINT\\oneshot.req"
#define PAD_STAGE0_MAILBOX_BASE   0x81CF2000ULL

/* XNU arm64 Boot_Video packs the UI scale minus one at bits 16..23.
 * Encode only the native panel with plain GOP depth. Never derive pixel
 * stride from this field or override an existing rotation/scale policy. */
static inline stage0_u64 pad_boot_video_depth(stage0_u64 width, stage0_u64 height, stage0_u64 depth)
{
    return width == PICKER_PANEL_W && height == PICKER_PANEL_H && depth == 32u
        ? depth | (1u << 16) : depth;
}

static inline int pad_consume_stage0_record(volatile void *mailbox_base, struct stage0_record *out)
{
    /* 共用 +0x40 槽的校验、清除 magic 和写屏障。无效记录不交给菜单。 */
    struct stage0_record record;
    if (!out || !stage0_handoff_consume(mailbox_base, &record))
        return 0;
    *out = record;
    return 1;
}

static inline unsigned pad_path_fold(unsigned ch)
{
    if (ch == '/') return '\\';
    return ch >= 'a' && ch <= 'z' ? ch - 'a' + 'A' : ch;
}

/* 容量按字符计。逆向复制后缀，允许原地改写，保留非 ASCII 文件名。 */
#define PAD_DEFINE_REWRITE(name, type)                                               \
static inline int name(const type *path, type *out, unsigned out_cap)                \
{                                                                                    \
    static const char prefix[] = "\\EFI\\UNIXNU\\";                                  \
    static const char prev[] = "\\EFI\\PREV\\UniXNU\\";                              \
    unsigned i, n, extra = sizeof(prev) - sizeof(prefix);                            \
    if (!out || !out_cap) return 0;                                                  \
    if (!path || out_cap < sizeof(prev)) goto fail;                                  \
    for (i = 0; prefix[i]; ++i)                                                      \
        if (pad_path_fold((unsigned)path[i]) != (unsigned)prefix[i]) goto fail;      \
    for (n = i; path[n]; ++n)                                                       \
        if (n >= out_cap - extra - 1u) goto fail;                                    \
    out[n + extra] = 0;                                                              \
    while (n > i) {                                                                  \
        --n;                                                                         \
        out[n + extra] = path[n] == '/' ? (type)'\\' : path[n];                      \
    }                                                                                \
    for (i = 0; prev[i]; ++i) out[i] = (type)prev[i];                                \
    return 1;                                                                        \
fail:                                                                                \
    out[0] = 0;                                                                      \
    return 0;                                                                        \
}

PAD_DEFINE_REWRITE(pad_rewrite_prev_path, char)
PAD_DEFINE_REWRITE(pad_rewrite_prev_path16, unsigned short)
#undef PAD_DEFINE_REWRITE

enum pad_darwin_slot { PAD_SLOT_PRIMARY, PAD_SLOT_PREV };

static inline enum pad_darwin_slot pad_darwin_select_slot(stage0_u32 boot_bin_attempts, int has_macos_prev)
{
    return has_macos_prev && boot_bin_attempts >= BOOT_GUARD_MAX_ATTEMPTS
        ? PAD_SLOT_PREV : PAD_SLOT_PRIMARY;
}

static inline int pad_darwin_store_attempt(const struct boot_guard_io *io,
                                           struct boot_guard_state *state, int used_prev)
{
    struct boot_guard next = state->g;
    next.launcher = 0;
    if (!used_prev)
        next.boot_bin = boot_guard_inc(next.boot_bin);
    else if (next.boot_bin < BOOT_GUARD_MAX_ATTEMPTS)
        next.boot_bin = BOOT_GUARD_MAX_ATTEMPTS;
    next.macos = boot_guard_inc(next.macos);
    return boot_guard_store(io, state, &next);
}

static inline int pad_darwin_record_attempt(const struct boot_guard_io *io, int used_prev)
{
    struct boot_guard_state state;
    if (!io || !io->read || !io->write) return -1;
    boot_guard_load(io, &state);
    return pad_darwin_store_attempt(io, &state, used_prev);
}

/* macos_nvram slot 9, PadBootTraceSample. Never render strings read from disk.
 * Require a complete first line, the binary/text heartbeat sequence and the
 * exact guard generation recorded by DarwinBoot. Older kernels have no tag. */
#define PAD_BOOT_LIVE_SLOT 9u
static inline int pad_live_decimal(const boot_guard_u8 *p, unsigned n, boot_guard_u32 *out)
{
    unsigned i;
    boot_guard_u32 v = 0;
    if (!n || n > 10u) return 0;
    for (i = 0; i < n; ++i) {
        unsigned d = (unsigned)p[i] - '0';
        if (d > 9u || v > (0xffffffffu - d) / 10u) return 0;
        v = v * 10u + d;
    }
    *out = v;
    return 1;
}

static inline unsigned pad_live_phase(const boot_guard_u8 *page, unsigned bytes,
                                       const struct boot_guard_state *state)
{
    static const char header[] = "OPD2404 LIVE: ";
    static const char *const keys[] = {"seq=", "phase=", "guard_seq="};
    const boot_guard_u8 *text;
    boot_guard_u32 fields[3] = {0, 0, 0};
    unsigned n, i, seen = 0;
    if (!page || bytes != BOOT_GUARD_SLOT_BYTES || !state || state->slot < 0 ||
        !state->g.macos || !state->g.boot_bin || state->g.macos == BOOT_GUARD_CAP) return 0;
    for (i = 0; i < 8u; ++i)
        if (page[i] != (boot_guard_u8)"PADBTLIV"[i]) return 0;
    if (boot_guard_get32(page + 8) != 0x3430344cu || boot_guard_get32(page + 12) != 0x4f504432u)
        return 0;
    n = boot_guard_get32(page + 20);
    if (n < sizeof(header) || n >= bytes - 32u) return 0;
    text = page + 32;
    for (i = 0; header[i]; ++i)
        if (text[i] != (boot_guard_u8)header[i]) return 0;
    while (i < n && text[i] != '\n') {
        unsigned k, begin = i;
        while (i < n && text[i] != ' ' && text[i] != '\n') {
            if (text[i] < 33u || text[i] > 126u) return 0;
            ++i;
        }
        for (k = 0; k < 3u; ++k) {
            unsigned j = 0;
            while (keys[k][j] && begin + j < i && text[begin + j] == (boot_guard_u8)keys[k][j]) ++j;
            if (keys[k][j]) continue;
            if ((seen & (1u << k)) || !pad_live_decimal(text + begin + j, i - begin - j, &fields[k])) return 0;
            seen |= 1u << k;
        }
        if (i < n && text[i] == ' ') ++i;
    }
    if (i == n || seen != 7u || !fields[0] || fields[0] != boot_guard_get32(page + 16) ||
        fields[2] != state->sequence || fields[1] > 8u) return 0;
    return fields[1];
}

static inline int pad_id_equal(const char *a, const char *b)
{
    if (!a || !b) return 0;
    while (*a && *a == *b) { ++a; ++b; }
    return *a == *b;
}

static inline unsigned pad_entry_os_id(const char *id)
{
    if (pad_id_equal(id, "macos")) return STAGE0_ID_MACOS;
    if (pad_id_equal(id, "linux")) return STAGE0_ID_LINUX;
    if (pad_id_equal(id, "android")) return STAGE0_ID_ANDROID;
    return STAGE0_ID_NONE;
}

static inline int pad_entry_should_pause(const char *entry_id, const struct boot_guard *guard,
                                         int has_macos_prev)
{
    if (!guard) return 0;
    switch (pad_entry_os_id(entry_id)) {
    case STAGE0_ID_MACOS:
        if (has_macos_prev) return guard->macos >= 2u * BOOT_GUARD_MAX_ATTEMPTS;
        return guard->macos >= BOOT_GUARD_MAX_ATTEMPTS || guard->boot_bin >= BOOT_GUARD_MAX_ATTEMPTS;
    case STAGE0_ID_LINUX:
        return guard->linux_os >= BOOT_GUARD_MAX_ATTEMPTS;
    default:
        return 0;
    }
}

static inline int pad_handoff_wants_fastboot(const struct stage0_record *handoff)
{
    return handoff && handoff->target == STAGE0_ID_FASTBOOT &&
        !(handoff->flags & (STAGE0_HF_REQ_CLEAR_ERR | STAGE0_HF_FORCE_MENU)) &&
        !(handoff->keys & STAGE0_KEY_VOL_MASK);
}

struct pad_menu_decision {
    unsigned default_index;
    int menu_countdown_sec;
    enum picker_notice_id notice_id;
    int use_prev_slot;
    unsigned macos_attempts;
    unsigned last_phase;
};

static inline struct pad_menu_decision pad_apply_handoff_policy(
    const char *const *entry_ids, unsigned entry_count, unsigned current_default,
    int current_countdown_sec, const struct stage0_record *handoff,
    const struct boot_guard *guard, int has_macos_prev)
{
    struct pad_menu_decision d = {0, current_countdown_sec, PICKER_NOTICE_NONE, 0, 0, 0};
    const char *chosen;
    int macos;
    if (!entry_ids || !entry_count) {
        d.menu_countdown_sec = -1;
        d.notice_id = PICKER_NOTICE_TARGET_MISSING;
        return d;
    }
    if (current_default < entry_count) d.default_index = current_default;
    if (handoff) {
        int pause = handoff->target == STAGE0_ID_MENU ||
            (handoff->flags & STAGE0_HF_FORCE_MENU) || (handoff->keys & STAGE0_KEY_VOL_MASK);
        if (handoff->flags & STAGE0_HF_REQ_CLEAR_ERR) {
            d.menu_countdown_sec = -1;
            d.notice_id = PICKER_NOTICE_CLEAR_ERR;
        } else if (stage0_id_is_os(handoff->target)) {
            unsigned i;
            for (i = 0; i < entry_count; ++i)
                if (pad_entry_os_id(entry_ids[i]) == handoff->target) break;
            if (i < entry_count) {
                d.default_index = i;
                d.menu_countdown_sec = pause ? -1 : 0;
            } else {
                d.menu_countdown_sec = -1;
                d.notice_id = PICKER_NOTICE_TARGET_MISSING;
            }
        } else if (pause) {
            d.menu_countdown_sec = -1;
        } else if (pad_handoff_wants_fastboot(handoff)) {
            /* 正常的 Fastboot 请求会直接复位，返回菜单即为失败。 */
            d.menu_countdown_sec = -1;
            d.notice_id = PICKER_NOTICE_FASTBOOT_FAILED;
        }
    }
    chosen = entry_ids[d.default_index];
    macos = pad_entry_os_id(chosen) == STAGE0_ID_MACOS;
    d.use_prev_slot = macos && guard &&
        pad_darwin_select_slot(guard->boot_bin, has_macos_prev) == PAD_SLOT_PREV;
    if (d.notice_id == PICKER_NOTICE_NONE) {
        if (macos && guard && guard->macos) {
            d.macos_attempts = guard->macos;
            /* Leave time to read diagnostics and interrupt a zero-timeout retry. */
            if (d.menu_countdown_sec >= 0 && d.menu_countdown_sec < 5)
                d.menu_countdown_sec = 5;
        }
        if (pad_entry_should_pause(chosen, guard, has_macos_prev)) {
            d.menu_countdown_sec = -1;
            d.notice_id = macos ? PICKER_NOTICE_PAUSED_MACOS : PICKER_NOTICE_PAUSED_LINUX;
        } else if (d.use_prev_slot) {
            d.notice_id = PICKER_NOTICE_PREV_FALLBACK;
        }
    }
    return d;
}

enum pad_auto_kind { PAD_AUTO_ENTRY, PAD_AUTO_TERMINAL };
struct pad_auto_target {
    enum pad_auto_kind kind;
    unsigned entry_index;
};

static inline struct pad_auto_target pad_select_auto_target(
    const char *const *entry_ids, unsigned entry_count, unsigned default_index,
    stage0_u64 failed_mask, const struct boot_guard *guard, int has_macos_prev, stage0_u32 installed_os)
{
    struct pad_auto_target result = {PAD_AUTO_TERMINAL, 0};
    unsigned i;
    if (!entry_ids) return result;
    for (i = 0; i < entry_count; ++i) {
        const char *id = entry_ids[i];
        if (i < 64u && (failed_mask & (1ULL << i))) continue;
        if (!stage0_os_installed(installed_os, pad_entry_os_id(id)) ||
            pad_entry_should_pause(id, guard, has_macos_prev)) continue;
        if (result.kind == PAD_AUTO_TERMINAL || i == default_index) {
            result.kind = PAD_AUTO_ENTRY;
            result.entry_index = i;
            if (i == default_index) break;
        }
    }
    return result;
}

enum pad_failure_action { PAD_FAIL_MENU_FALLBACK, PAD_FAIL_COLD_RESET };

static inline enum pad_failure_action pad_decide_after_failure(
    const char *entry_id, unsigned failed_index, unsigned default_index, int is_action_entry, int was_paused)
{
    unsigned os = pad_entry_os_id(entry_id);
    return !is_action_entry && !was_paused && failed_index == default_index &&
        (os == STAGE0_ID_MACOS || os == STAGE0_ID_LINUX)
        ? PAD_FAIL_COLD_RESET : PAD_FAIL_MENU_FALLBACK;
}

struct pad_maintenance_decision {
    int boot_maintenance;
    int menu_countdown_sec;
    enum picker_notice_id notice_id;
};

/*
 * 单次重启进入免电脑维护环境交接判定：
 * - 仅当维护镜像存在、单次请求存在、请求成功清除，且无音量键/强制菜单/清除失败标志时自动进入维护环境；
 * - 若单次请求清除失败，暂停菜单倒计时防止死循环；
 * - 若单次请求有效但维护镜像缺失，暂停菜单并提示缺失。
 */
static inline struct pad_maintenance_decision pad_apply_maintenance_handoff(
    int has_maintenance_image,
    int has_oneshot_request,
    int clear_ok,
    const struct stage0_record *handoff,
    int fallback_countdown_sec)
{
    struct pad_maintenance_decision d = {0, fallback_countdown_sec, PICKER_NOTICE_NONE};

    if (!has_oneshot_request) {
        return d;
    }
    if (handoff && ((handoff->flags & STAGE0_HF_REQ_CLEAR_ERR) != 0u)) {
        d.menu_countdown_sec = -1;
        d.notice_id = PICKER_NOTICE_CLEAR_ERR;
        return d;
    }
    if (!clear_ok) {
        d.menu_countdown_sec = -1;
        d.notice_id = PICKER_NOTICE_CLEAR_ERR;
        return d;
    }
    if (handoff && (((handoff->flags & STAGE0_HF_FORCE_MENU) != 0u) ||
                    ((handoff->keys & STAGE0_KEY_VOL_MASK) != 0u) ||
                    handoff->target == STAGE0_ID_MENU)) {
        d.menu_countdown_sec = -1;
        d.notice_id = PICKER_NOTICE_NONE;
        return d;
    }
    if (!has_maintenance_image) {
        d.menu_countdown_sec = -1;
        d.notice_id = PICKER_NOTICE_MAINTENANCE_MISSING;
        return d;
    }
    d.boot_maintenance = 1;
    d.menu_countdown_sec = 0;
    d.notice_id = PICKER_NOTICE_MAINTENANCE_ARMED;
    return d;
}

static inline int pad_maintenance_should_boot(
    int has_maintenance_image,
    int has_oneshot_request,
    int clear_ok,
    const struct stage0_record *handoff)
{
    return pad_apply_maintenance_handoff(
        has_maintenance_image, has_oneshot_request, clear_ok, handoff, -1).boot_maintenance;
}
#endif
