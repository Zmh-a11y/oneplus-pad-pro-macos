/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * OPD2404 / OPD2403 双语启动菜单布局、触控命中测试与克制文案表。
 * 布局算法参考 yzddmr6/onepluspad-2pro-macos (PickerLogic.h, BSD-2-Clause-Patent) 适配，
 * 针对一加平板 Pro 3000x2120 横屏与物理按键交互调整。
 * Freestanding C11 / C++17，无外部头文件依赖，供 UEFI 固件与主机测试共用。
 */
#ifndef OPD2404_PICKER_UI_H
#define OPD2404_PICKER_UI_H

#ifdef __cplusplus
extern "C" {
#endif

#ifdef __UINT32_TYPE__
typedef __UINT8_TYPE__  picker_u8;
typedef __UINT32_TYPE__ picker_u32;
#else
typedef unsigned char picker_u8;
typedef unsigned int  picker_u32;
#endif

#define PICKER_MAX_SLOTS    12U
#define PICKER_MAX_OS       4U
#define PICKER_MIN_W        1600U
#define PICKER_MIN_H        900U
#define PICKER_BAND_H       76U
#define PICKER_PANEL_W      3000U
#define PICKER_PANEL_H      2120U

enum picker_lang {
	PICKER_LANG_ZH = 0,
	PICKER_LANG_EN = 1,
	PICKER_LANG_COUNT = 2
};

enum picker_slot_kind {
	PICKER_SLOT_OS   = 0,
	PICKER_SLOT_UTIL = 1,
	PICKER_SLOT_LANG = 2
};

enum picker_tap_act {
	PICKER_TAP_NONE     = 0,
	PICKER_TAP_SELECT   = 1,
	PICKER_TAP_ACTIVATE = 2,
	PICKER_TAP_LANG     = 3
};

enum picker_key_code {
	PICKER_KEY_NONE     = 0,
	PICKER_KEY_VOL_UP   = 1,
	PICKER_KEY_VOL_DOWN = 2,
	PICKER_KEY_POWER    = 3
};

enum picker_key_act {
	PICKER_KEY_ACT_NONE     = 0,
	PICKER_KEY_ACT_PREV     = 1,
	PICKER_KEY_ACT_NEXT     = 2,
	PICKER_KEY_ACT_ACTIVATE = 3
};

enum picker_notice_id {
	PICKER_NOTICE_NONE              = 0,
	PICKER_NOTICE_PREV_FALLBACK     = 1,
	PICKER_NOTICE_PAUSED_MACOS      = 2,
	PICKER_NOTICE_PAUSED_LINUX      = 3,
	PICKER_NOTICE_PAUSED_GENERIC    = 4,
	PICKER_NOTICE_CLEAR_ERR         = 5,
	PICKER_NOTICE_TARGET_MISSING      = 6,
	PICKER_NOTICE_FASTBOOT_FAILED     = 7,
	PICKER_NOTICE_MAINTENANCE_MISSING = 8,
	PICKER_NOTICE_MAINTENANCE_ARMED   = 9,
	PICKER_NOTICE_GUARD_ERROR         = 10,
	PICKER_NOTICE_HANDOFF_FAILED      = 11
};

struct picker_slot {
	picker_u32 x;
	picker_u32 y;
	picker_u32 w;
	picker_u32 h;
	picker_u8  kind;
	picker_u8  entry_idx;
};

struct picker_layout {
	picker_u32         w;
	picker_u32         h;
	picker_u32         top_h;
	picker_u32         notice_y;
	picker_u32         status_y;
	picker_u32         hint_y;
	picker_u32         count;
	picker_u32         os_count;
	picker_u32         lang_slot;
	struct picker_slot slots[PICKER_MAX_SLOTS];
};

struct picker_strings {
	const char *title;
	const char *os_macos;
	const char *os_macos_prev_tag;
	const char *os_android;
	const char *os_linux;
	const char *util_fastboot;
	const char *util_reboot;
	const char *util_poweroff;
	const char *util_lang;
	const char *hint_keys;
	const char *countdown_prefix;
	const char *countdown_suffix;
	const char *util_maintenance;
};

static inline enum picker_lang picker_toggle_lang(enum picker_lang lang)
{
	return (lang == PICKER_LANG_ZH) ? PICKER_LANG_EN : PICKER_LANG_ZH;
}

static inline const struct picker_strings *picker_get_strings(enum picker_lang lang)
{
	static const struct picker_strings table[PICKER_LANG_COUNT] = {
		{
			/* PICKER_LANG_ZH */
			"启动选择",
			"macOS",
			"上一版本",
			"Android",
			"Linux",
			"进入 Fastboot",
			"重启",
			"关机",
			"English",
			"音量键切换 · 电源键确认",
			"将在 ",
			" 秒后自动启动",
			"维护与升级"
		},
		{
			/* PICKER_LANG_EN */
			"Boot Manager",
			"macOS",
			"Previous Version",
			"Android",
			"Linux",
			"Fastboot",
			"Reboot",
			"Power Off",
			"中文",
			"Volume to select · Power to boot",
			"Booting in ",
			" s",
			"Maintenance"
		}
	};

	return &table[(lang == PICKER_LANG_EN) ? PICKER_LANG_EN : PICKER_LANG_ZH];
}

static inline const char *picker_notice_text(enum picker_lang lang, enum picker_notice_id id)
{
	static const char *const zh[] = {
		(const char *)0,
		"当前版本连续启动未确认，已选上一版本",
		"macOS 连续启动失败，已暂停自动引导",
		"Linux 连续启动失败，已暂停自动引导",
		"连续启动失败，已暂停自动引导",
		"单次启动请求未能清除，已停留在启动菜单",
		"目标系统尚未安装",
		"无法进入 Fastboot 模式",
		"恢复与升级环境尚未安装，已停留在启动菜单",
		"将启动恢复与升级环境",
		"启动计数无法确认，已暂停自动引导。请连接电脑检查",
		"macOS 引导失败，已暂停自动引导。请连接电脑检查"
	};
	static const char *const en[] = {
		(const char *)0,
		"Previous macOS version selected after repeated failures",
		"Automatic boot paused after repeated macOS failures",
		"Automatic boot paused after repeated Linux failures",
		"Automatic boot paused after repeated failures",
		"Could not clear one-shot boot request",
		"Requested operating system is not installed",
		"Unable to enter Fastboot mode",
		"Maintenance image not found",
		"Entering maintenance environment",
		"Boot counter unavailable. Auto-boot paused. Check from a computer.",
		"macOS handoff failed. Auto-boot paused. Check from a computer."
	};

	if ((unsigned)id >= (sizeof(zh) / sizeof(zh[0]))) {
		return (const char *)0;
	}
	return (lang == PICKER_LANG_EN) ? en[id] : zh[id];
}

/* The labels describe the last sample, never the assumed cause of a reset. */
static inline const char *picker_boot_phase(enum picker_lang lang, unsigned phase)
{
	static const char *const zh[] = {
		"未知", "UFS 已启动", "已确认 APFS 数据卷", "GPU 已启动",
		"WindowServer 已启动", "loginwindow 已启动", "已推送至屏幕",
		"桌面或设置已启动", "UFS 错误"
	};
	static const char *const en[] = {
		"unknown", "UFS responded", "APFS Data found", "GPU ready",
		"WindowServer", "loginwindow", "frame submitted",
		"desktop or setup", "UFS error"
	};
	if (phase >= sizeof(zh) / sizeof(zh[0])) phase = 0;
	return lang == PICKER_LANG_EN ? en[phase] : zh[phase];
}

static inline const char *picker_boot_action(enum picker_lang lang, enum picker_notice_id id, unsigned phase)
{
	if (id == PICKER_NOTICE_PAUSED_MACOS || phase == 8u)
		return lang == PICKER_LANG_EN ? "Check from a computer" : "请连接电脑检查";
	if (id == PICKER_NOTICE_PREV_FALLBACK)
		return lang == PICKER_LANG_EN ? "Try previous version" : "可选上一版本";
	return lang == PICKER_LANG_EN ? "Retry macOS" : "可重试 macOS";
}

static inline int picker_compute_layout(
	picker_u32 w,
	picker_u32 h,
	picker_u32 entry_count,
	picker_u32 util_mask,
	struct picker_layout *out)
{
	picker_u32 os_n = 0U;
	picker_u32 ut_n = 0U;
	picker_u32 i;

	if (!out || w < PICKER_MIN_W || h < PICKER_MIN_H || w < h ||
	    entry_count == 0U || entry_count >= PICKER_MAX_SLOTS) {
		return 0;
	}

	for (i = 0U; i < entry_count; ++i) {
		if ((util_mask & (1U << i)) != 0U) {
			++ut_n;
		} else {
			++os_n;
		}
	}
	if (os_n == 0U || os_n > PICKER_MAX_OS) {
		return 0;
	}

	{
		picker_u32 hi_h     = (h >= 1600U);
		picker_u32 hi_w     = (w >= 2400U);
		picker_u32 top_h    = hi_h ? 104U : 84U;
		picker_u32 card_h   = hi_h ? 500U : 310U;
		picker_u32 card_gap = hi_w ? 64U : 32U;
		picker_u32 card_w   = hi_w ? 540U : 340U;
		picker_u32 max_cw   = (w - 160U - (os_n - 1U) * card_gap) / os_n;
		picker_u32 pills_n  = ut_n + 1U;
		picker_u32 pill_h   = 84U;
		picker_u32 pill_gap = hi_w ? 36U : 24U;
		picker_u32 pill_w   = hi_w ? 340U : 290U;
		picker_u32 max_pw   = (w - 160U - (pills_n - 1U) * pill_gap) / pills_n;
		picker_u32 notice_y;
		picker_u32 card_y;
		picker_u32 status_y;
		picker_u32 pill_y;
		picker_u32 hint_y;
		picker_u32 os_x;
		picker_u32 ut_x;
		picker_u32 oi = 0U;
		picker_u32 ui = 0U;

		if (card_w > max_cw) {
			card_w = max_cw;
		}
		if (pill_w > max_pw) {
			pill_w = max_pw;
		}
		if (card_w < 240U || pill_w < 270U) {
			return 0;
		}

		notice_y = top_h + 12U;
		card_y   = (h - card_h) / 2U - (hi_h ? 140U : 85U);
		status_y = card_y + card_h + (hi_h ? 72U : 20U);
		pill_y   = status_y + (hi_h ? 112U : 84U);
		hint_y   = h - 84U;

		if (notice_y + PICKER_BAND_H > card_y ||
		    status_y + PICKER_BAND_H > pill_y ||
		    pill_y + pill_h + 20U > hint_y ||
		    hint_y + PICKER_BAND_H > h) {
			return 0;
		}

		out->w         = w;
		out->h         = h;
		out->top_h     = top_h;
		out->notice_y  = notice_y;
		out->status_y  = status_y;
		out->hint_y    = hint_y;
		out->count     = entry_count + 1U;
		out->os_count  = os_n;
		out->lang_slot = entry_count;

		os_x = (w - (os_n * card_w + (os_n - 1U) * card_gap)) / 2U;
		ut_x = (w - (pills_n * pill_w + (pills_n - 1U) * pill_gap)) / 2U;

		for (i = 0U; i < entry_count; ++i) {
			if ((util_mask & (1U << i)) != 0U) {
				out->slots[i].x         = ut_x + ui * (pill_w + pill_gap);
				out->slots[i].y         = pill_y;
				out->slots[i].w         = pill_w;
				out->slots[i].h         = pill_h;
				out->slots[i].kind      = PICKER_SLOT_UTIL;
				out->slots[i].entry_idx = (picker_u8)i;
				++ui;
			} else {
				out->slots[i].x         = os_x + oi * (card_w + card_gap);
				out->slots[i].y         = card_y;
				out->slots[i].w         = card_w;
				out->slots[i].h         = card_h;
				out->slots[i].kind      = PICKER_SLOT_OS;
				out->slots[i].entry_idx = (picker_u8)i;
				++oi;
			}
		}

		out->slots[entry_count].x         = ut_x + ui * (pill_w + pill_gap);
		out->slots[entry_count].y         = pill_y;
		out->slots[entry_count].w         = pill_w;
		out->slots[entry_count].h         = pill_h;
		out->slots[entry_count].kind      = PICKER_SLOT_LANG;
		out->slots[entry_count].entry_idx = (picker_u8)entry_count;
	}
	return 1;
}

static inline int picker_hit_test(const struct picker_layout *layout, picker_u32 x, picker_u32 y)
{
	picker_u32 i;

	if (!layout) {
		return -1;
	}
	for (i = 0U; i < layout->count; ++i) {
		const struct picker_slot *s = &layout->slots[i];
		if (x >= s->x && x < s->x + s->w && y >= s->y && y < s->y + s->h) {
			return (int)i;
		}
	}
	return -1;
}

static inline enum picker_tap_act picker_resolve_tap(
	picker_u32 cur_slot,
	int hit_slot,
	picker_u32 lang_slot)
{
	if (hit_slot < 0) {
		return PICKER_TAP_NONE;
	}
	if ((picker_u32)hit_slot == lang_slot) {
		return PICKER_TAP_LANG;
	}
	return ((picker_u32)hit_slot == cur_slot) ? PICKER_TAP_ACTIVATE : PICKER_TAP_SELECT;
}

static inline enum picker_key_act picker_resolve_key(enum picker_key_code key)
{
	switch (key) {
	case PICKER_KEY_VOL_UP:
		return PICKER_KEY_ACT_PREV;
	case PICKER_KEY_VOL_DOWN:
		return PICKER_KEY_ACT_NEXT;
	case PICKER_KEY_POWER:
		return PICKER_KEY_ACT_ACTIVATE;
	default:
		return PICKER_KEY_ACT_NONE;
	}
}

static inline picker_u32 picker_step_focus(picker_u32 cur, picker_u32 count, enum picker_key_act act)
{
	if (count == 0U) {
		return 0U;
	}
	if (act == PICKER_KEY_ACT_PREV) {
		return (cur == 0U) ? (count - 1U) : (cur - 1U);
	}
	if (act == PICKER_KEY_ACT_NEXT) {
		return (cur + 1U) % count;
	}
	return (cur < count) ? cur : 0U;
}

static inline picker_u32 picker_scale_coord(
	unsigned long long cur,
	unsigned long long lo,
	unsigned long long hi,
	picker_u32 dim)
{
	if (dim == 0U || hi <= lo || cur <= lo) {
		return 0U;
	}
	if (cur >= hi) {
		return dim - 1U;
	}
	return (picker_u32)(((cur - lo) * (unsigned long long)(dim - 1U)) / (hi - lo));
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_PICKER_UI_H */
