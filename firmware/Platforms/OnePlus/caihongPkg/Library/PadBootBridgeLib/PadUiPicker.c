/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * OPD2404 / OPD2403 UEFI 3K 暗色极简中英双语大卡片启动菜单渲染实现。
 * 视觉体系与文案由项目亲自设计，采用标准 GOP Blt 输出，兼容音量键/电源键、键盘与
 * EFI_ABSOLUTE_POINTER_PROTOCOL 触控命中回调。
 */
#include "PadUiPicker.h"

#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/PrintLib.h>

#if defined(__has_include)
# if __has_include(<PadBoot/ui_assets.h>)
#  include <PadBoot/ui_assets.h>
# else
#  include "../../../../../boot/ui_assets.h"
# endif
#else
# include <PadBoot/ui_assets.h>
#endif

#define PAD_PIX(r, g, b)  { (b), (g), (r), 0 }

enum {
  COL_BG = 0,
  COL_CARD_IDLE,
  COL_CARD_SEL,
  COL_BORDER,
  COL_BORDER_SEL,
  COL_ICON_WELL,
  COL_FG,
  COL_MUTED,
  COL_AMBER,
  COL_ACCENT
};

STATIC CONST EFI_GRAPHICS_OUTPUT_BLT_PIXEL  mPalette[] = {
  PAD_PIX (0x0A, 0x0C, 0x10), /* COL_BG         */
  PAD_PIX (0x14, 0x18, 0x21), /* COL_CARD_IDLE  */
  PAD_PIX (0x1E, 0x25, 0x36), /* COL_CARD_SEL   */
  PAD_PIX (0x28, 0x30, 0x40), /* COL_BORDER     */
  PAD_PIX (0xE8, 0xEE, 0xF7), /* COL_BORDER_SEL */
  PAD_PIX (0x1B, 0x21, 0x2E), /* COL_ICON_WELL  */
  PAD_PIX (0xF3, 0xF6, 0xFB), /* COL_FG         */
  PAD_PIX (0x8F, 0x99, 0xAB), /* COL_MUTED      */
  PAD_PIX (0xF5, 0xB9, 0x71), /* COL_AMBER      */
  PAD_PIX (0x4A, 0x8F, 0xF7), /* COL_ACCENT     */
};

STATIC EFI_GRAPHICS_OUTPUT_PROTOCOL   *mGop;
STATIC struct picker_layout           mLayout;
STATIC BOOLEAN                        mActive;
STATIC BOOLEAN                        mUsePrevSlot;
STATIC UINT32                         mMacAttempts;
STATIC UINT32                         mLastPhase;
STATIC enum picker_lang               mLang;
STATIC EFI_GRAPHICS_OUTPUT_BLT_PIXEL  mBlitBuf[PAD_UI_OS_ICON_PX * PAD_UI_OS_ICON_PX];

STATIC EFI_GRAPHICS_OUTPUT_BLT_PIXEL
Blend2Bit (
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Fg,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Bg,
  IN UINT8                          Alpha
  )
{
  EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Out;

  if (Alpha == 0) {
    return Bg;
  }
  if (Alpha >= 3) {
    return Fg;
  }
  Out.Blue     = (UINT8)((Fg.Blue * Alpha + Bg.Blue * (3 - Alpha) + 1) / 3);
  Out.Green    = (UINT8)((Fg.Green * Alpha + Bg.Green * (3 - Alpha) + 1) / 3);
  Out.Red      = (UINT8)((Fg.Red * Alpha + Bg.Red * (3 - Alpha) + 1) / 3);
  Out.Reserved = 0;
  return Out;
}

STATIC VOID
FillRect (
  IN UINTN                          X,
  IN UINTN                          Y,
  IN UINTN                          W,
  IN UINTN                          H,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Color
  )
{
  if (mGop == NULL || X >= mLayout.w || Y >= mLayout.h || W == 0 || H == 0) {
    return;
  }
  if (W > mLayout.w - X) {
    W = mLayout.w - X;
  }
  if (H > mLayout.h - Y) {
    H = mLayout.h - Y;
  }
  mGop->Blt (mGop, &Color, EfiBltVideoFill, 0, 0, X, Y, W, H, 0);
}

STATIC VOID
BlitRle (
  IN UINTN                          X,
  IN UINTN                          Y,
  IN UINTN                          W,
  IN UINTN                          H,
  IN CONST ui_u8                    *Rle,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Fg,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Bg
  )
{
  UINTN  Total = W * H;
  UINTN  Idx   = 0;

  if (mGop == NULL || Total == 0 || Total > ARRAY_SIZE (mBlitBuf) ||
      X + W > mLayout.w || Y + H > mLayout.h) {
    return;
  }
  while (Idx < Total) {
    UINT8                          Byte = *Rle++;
    UINTN                          Run  = (UINTN)(Byte >> 2) + 1U;
    EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Pix  = Blend2Bit (Fg, Bg, (UINT8)(Byte & 3U));
    while (Run-- > 0 && Idx < Total) {
      mBlitBuf[Idx++] = Pix;
    }
  }
  mGop->Blt (mGop, mBlitBuf, EfiBltBufferToVideo, 0, 0, X, Y, W, H, W * sizeof (mBlitBuf[0]));
}

STATIC VOID
DrawRoundedRect (
  IN UINTN                          X,
  IN UINTN                          Y,
  IN UINTN                          W,
  IN UINTN                          H,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Fill,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Border,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Bg,
  IN BOOLEAN                        WithBorder
  )
{
  CONST UINTN  R = PAD_UI_CORNER_R;
  UINTN        Quad, Dy, Dx;

  if (W < 2 * R + 4 || H < 2 * R + 4) {
    FillRect (X, Y, W, H, Fill);
    return;
  }
  FillRect (X + R, Y, W - 2 * R, H, WithBorder ? Border : Fill);
  FillRect (X, Y + R, W, H - 2 * R, WithBorder ? Border : Fill);
  if (WithBorder) {
    FillRect (X + R, Y + 2, W - 2 * R, H - 4, Fill);
    FillRect (X + 2, Y + R, W - 4, H - 2 * R, Fill);
  }
  for (Quad = 0; Quad < 4; ++Quad) {
    UINTN  Cx = (Quad & 1) ? (X + W - R) : X;
    UINTN  Cy = (Quad & 2) ? (Y + H - R) : Y;
    for (Dy = 0; Dy < R; ++Dy) {
      UINTN  My = (Quad & 2) ? (R - 1 - Dy) : Dy;
      for (Dx = 0; Dx < R; ++Dx) {
        UINTN    Mx   = (Quad & 1) ? (R - 1 - Dx) : Dx;
        UINT8    A    = g_pad_ui_corner[My][Mx];
        BOOLEAN  Edge = WithBorder && A > 0 &&
                        (Mx < 2 || My < 2 || g_pad_ui_corner[My - 2][Mx] == 0 || g_pad_ui_corner[My][Mx - 2] == 0);
        mBlitBuf[Dy * R + Dx] = Blend2Bit (Edge ? Border : Fill, Bg, A);
      }
    }
    mGop->Blt (mGop, mBlitBuf, EfiBltBufferToVideo, 0, 0, Cx, Cy, R, R, R * sizeof (mBlitBuf[0]));
  }
}

STATIC VOID
DrawTextUtf8 (
  IN UINTN                          X,
  IN UINTN                          Y,
  IN UINTN                          MaxX,
  IN CONST CHAR8                    *Text,
  IN BOOLEAN                        IsTitle,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Fg,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Bg
  )
{
  CONST struct pad_ui_glyph  *Table = IsTitle ? g_pad_ui_title_glyphs : g_pad_ui_body_glyphs;
  CONST ui_u8                *Rle   = IsTitle ? g_pad_ui_title_rle : g_pad_ui_body_rle;
  ui_u32                     Count  = IsTitle ? PAD_UI_TITLE_COUNT : PAD_UI_BODY_COUNT;
  CONST CHAR8                *Cursor = Text;

  while (Cursor != NULL && *Cursor != '\0') {
    ui_u32                     Cp = pad_ui_utf8_next (&Cursor);
    CONST struct pad_ui_glyph  *G;
    INTN                       Gx, Gy;

    if (Cp == 0U) {
      break;
    }
    G  = pad_ui_find_glyph (Table, Count, (ui_u16)((Cp <= 0xFFFFU) ? Cp : '?'));
    Gx = (INTN)X + (INTN)G->dx;
    Gy = (INTN)Y + (INTN)G->dy;
    if (G->w > 0 && G->h > 0 && Gx >= 0 && Gy >= 0 &&
        (UINTN)Gx + G->w <= MaxX && (UINTN)Gy + G->h <= mLayout.h) {
      BlitRle ((UINTN)Gx, (UINTN)Gy, G->w, G->h, &Rle[G->off], Fg, Bg);
    }
    X += G->adv;
  }
}

STATIC VOID
DrawCenteredBand (
  IN UINTN                          Y,
  IN CONST CHAR8                    *Text,
  IN EFI_GRAPHICS_OUTPUT_BLT_PIXEL  Fg
  )
{
  UINTN  FontH = PAD_UI_BODY_FONT_H;
  UINTN  BandH = FontH + 16;

  FillRect (0, Y, mLayout.w, BandH, mPalette[COL_BG]);
  if (Text != NULL && Text[0] != '\0') {
    UINTN  Tw = pad_ui_text_width_utf8 (Text, 0);
    UINTN  Sx = (Tw < mLayout.w) ? (mLayout.w - Tw) / 2 : 24;
    DrawTextUtf8 (Sx, Y + 8, mLayout.w - 24, Text, FALSE, Fg, mPalette[COL_BG]);
  }
}

STATIC BOOLEAN
AsciiEqCi (
  IN CONST CHAR8  *A,
  IN CONST CHAR8  *B
  )
{
  if (A == NULL || B == NULL) {
    return FALSE;
  }
  while (*A != '\0' && *B != '\0') {
    CHAR8  Ca = (*A >= 'A' && *A <= 'Z') ? (CHAR8)(*A + 32) : *A;
    CHAR8  Cb = (*B >= 'A' && *B <= 'Z') ? (CHAR8)(*B + 32) : *B;
    if (Ca != Cb) {
      return FALSE;
    }
    ++A;
    ++B;
  }
  return *A == *B;
}

BOOLEAN EFIAPI
PadUiPickerInit (
  IN EFI_GRAPHICS_OUTPUT_PROTOCOL  *Gop,
  IN UINT32                        Width,
  IN UINT32                        Height,
  IN UINT32                        EntryCount,
  IN UINT32                        UtilMask,
  IN BOOLEAN                       UsePrevSlot,
  IN UINT32                        MacAttempts,
  IN UINT32                        LastPhase,
  IN enum picker_lang              InitialLang
  )
{
  mActive      = FALSE;
  mGop         = Gop;
  mUsePrevSlot = UsePrevSlot;
  mMacAttempts = MacAttempts;
  mLastPhase   = LastPhase;
  mLang        = (InitialLang == PICKER_LANG_EN) ? PICKER_LANG_EN : PICKER_LANG_ZH;

  if (Gop == NULL) {
    return FALSE;
  }
  if (picker_compute_layout (Width, Height, EntryCount, UtilMask, &mLayout) == 0) {
    return FALSE;
  }
  mActive = TRUE;
  return TRUE;
}

BOOLEAN EFIAPI
PadUiPickerIsActive (VOID)
{
  return mActive;
}

UINT32 EFIAPI
PadUiPickerSlotCount (VOID)
{
  return mActive ? (UINT32)mLayout.count : 0U;
}

UINT32 EFIAPI
PadUiPickerLangSlot (VOID)
{
  return mActive ? (UINT32)mLayout.lang_slot : 0U;
}

enum picker_lang EFIAPI
PadUiPickerGetLang (VOID)
{
  return mLang;
}

VOID EFIAPI
PadUiPickerToggleLang (VOID)
{
  mLang = picker_toggle_lang (mLang);
}

VOID EFIAPI
PadUiPickerDrawFrame (
  IN CONST CHAR8           *BoardTitleUtf8,
  IN enum picker_notice_id NoticeId
  )
{
  CONST struct picker_strings  *Str;
  CONST CHAR8                  *Title;
  UINTN                        TitleY;

  if (!mActive) {
    return;
  }
  Str   = picker_get_strings (mLang);
  Title = (BoardTitleUtf8 != NULL && BoardTitleUtf8[0] != '\0') ? BoardTitleUtf8 : Str->title;

  FillRect (0, 0, mLayout.w, mLayout.h, mPalette[COL_BG]);
  TitleY = (mLayout.top_h > PAD_UI_TITLE_FONT_H) ? (mLayout.top_h - PAD_UI_TITLE_FONT_H) / 2 : 12;
  DrawTextUtf8 (72, TitleY, mLayout.w - 320, Title, TRUE, mPalette[COL_FG], mPalette[COL_BG]);

  {
    UINTN  SubW = pad_ui_text_width_utf8 (Str->title, 0);
    UINTN  SubX = (mLayout.w > SubW + 72) ? (mLayout.w - SubW - 72) : 72;
    UINTN  SubY = (mLayout.top_h > PAD_UI_BODY_FONT_H) ? (mLayout.top_h - PAD_UI_BODY_FONT_H) / 2 : 16;
    DrawTextUtf8 (SubX, SubY, mLayout.w - 48, Str->title, FALSE, mPalette[COL_MUTED], mPalette[COL_BG]);
  }
  FillRect (0, mLayout.top_h - 1, mLayout.w, 1, mPalette[COL_BORDER]);
  PadUiPickerDrawNotice (NoticeId);
}

VOID EFIAPI
PadUiPickerDrawSlot (
  IN UINT32       SlotIndex,
  IN CONST CHAR8  *EntryId,
  IN CONST CHAR8  *FallbackTitleUtf8,
  IN BOOLEAN      Selected
  )
{
  CONST struct picker_slot     *S;
  CONST struct picker_strings  *Str;
  EFI_GRAPHICS_OUTPUT_BLT_PIXEL Fill, Border, Fg;
  CONST CHAR8                  *Label;
  CONST CHAR8                  *SubLabel = NULL;

  if (!mActive || SlotIndex >= mLayout.count) {
    return;
  }
  S      = &mLayout.slots[SlotIndex];
  Str    = picker_get_strings (mLang);
  Fill   = mPalette[Selected ? COL_CARD_SEL : COL_CARD_IDLE];
  Border = mPalette[Selected ? COL_BORDER_SEL : COL_BORDER];
  Fg     = mPalette[Selected ? COL_FG : COL_MUTED];

  DrawRoundedRect (S->x, S->y, S->w, S->h, Fill, Border, mPalette[COL_BG], TRUE);

  if (S->kind == PICKER_SLOT_OS) {
    UINTN  WellSize = (S->h >= 420U) ? 210U : 156U;
    UINTN  WellX    = S->x + (S->w - WellSize) / 2;
    UINTN  WellY    = S->y + (S->h - WellSize) / 4;
    UINTN  IconId   = AsciiEqCi (EntryId, "android") ? PAD_ICON_ANDROID : PAD_ICON_MACOS;
    UINTN  LabelY   = WellY + WellSize + 36;
    UINTN  Tw;

    if (AsciiEqCi (EntryId, "macos")) {
      Label    = Str->os_macos;
      SubLabel = mUsePrevSlot ? Str->os_macos_prev_tag : NULL;
    } else if (AsciiEqCi (EntryId, "android")) {
      Label = Str->os_android;
    } else {
      Label = (FallbackTitleUtf8 != NULL && FallbackTitleUtf8[0] != '\0') ? FallbackTitleUtf8 : "OS";
    }

    DrawRoundedRect (WellX, WellY, WellSize, WellSize, mPalette[COL_ICON_WELL], mPalette[COL_ICON_WELL], Fill, FALSE);
    BlitRle (
      WellX + (WellSize - PAD_UI_OS_ICON_PX) / 2,
      WellY + (WellSize - PAD_UI_OS_ICON_PX) / 2,
      PAD_UI_OS_ICON_PX,
      PAD_UI_OS_ICON_PX,
      &g_pad_ui_os_icon_rle[g_pad_ui_os_icon_off[IconId]],
      Selected ? mPalette[COL_FG] : mPalette[COL_MUTED],
      mPalette[COL_ICON_WELL]
      );

    Tw = pad_ui_text_width_utf8 (Label, 1);
    DrawTextUtf8 (
      S->x + ((Tw < S->w) ? (S->w - Tw) / 2 : 16),
      LabelY,
      S->x + S->w - 16,
      Label,
      TRUE,
      Fg,
      Fill
      );

    if (SubLabel != NULL) {
      UINTN  Sw = pad_ui_text_width_utf8 (SubLabel, 0);
      DrawTextUtf8 (
        S->x + ((Sw < S->w) ? (S->w - Sw) / 2 : 16),
        LabelY + PAD_UI_TITLE_FONT_H + 10,
        S->x + S->w - 16,
        SubLabel,
        FALSE,
        mPalette[COL_AMBER],
        Fill
        );
    }
  } else {
    UINTN  IconId;
    UINTN  Tw, TotalW, StartX, TextY;

    if (S->kind == PICKER_SLOT_LANG) {
      IconId = PAD_UICON_LANG;
      Label  = Str->util_lang;
    } else if (AsciiEqCi (EntryId, "fastboot")) {
      IconId = PAD_UICON_FASTBOOT;
      Label  = Str->util_fastboot;
    } else if (AsciiEqCi (EntryId, "reboot") || AsciiEqCi (EntryId, "reset")) {
      IconId = PAD_UICON_POWER;
      Label  = Str->util_reboot;
    } else {
      IconId = PAD_UICON_POWER;
      Label  = Str->util_poweroff;
    }

    Tw     = pad_ui_text_width_utf8 (Label, 0);
    TotalW = PAD_UI_UTIL_ICON_PX + 14 + Tw;
    StartX = S->x + ((TotalW < S->w) ? (S->w - TotalW) / 2 : 16);
    TextY  = S->y + ((S->h > PAD_UI_BODY_FONT_H) ? (S->h - PAD_UI_BODY_FONT_H) / 2 : 8);

    BlitRle (
      StartX,
      S->y + (S->h - PAD_UI_UTIL_ICON_PX) / 2,
      PAD_UI_UTIL_ICON_PX,
      PAD_UI_UTIL_ICON_PX,
      &g_pad_ui_util_icon_rle[g_pad_ui_util_icon_off[IconId]],
      Fg,
      Fill
      );
    DrawTextUtf8 (StartX + PAD_UI_UTIL_ICON_PX + 14, TextY, S->x + S->w - 12, Label, FALSE, Fg, Fill);
  }
}

VOID EFIAPI
PadUiPickerDrawNotice (
  IN enum picker_notice_id NoticeId
  )
{
  CONST CHAR8  *Msg;
  CHAR8        Detail[192];
  UINTN        Y;

  if (!mActive) {
    return;
  }
  Msg = picker_notice_text (mLang, NoticeId);
  DrawCenteredBand (mLayout.notice_y, Msg, mPalette[COL_AMBER]);
  // Two 61px text bands fit above the cards even at the minimum height.
  // Clear the extra line when returning from a failed explicit boot.
  Y = mLayout.notice_y + (mLayout.h >= 1000U ? PICKER_BAND_H : 52U);
  if (mMacAttempts == 0 || (NoticeId != PICKER_NOTICE_NONE &&
      NoticeId != PICKER_NOTICE_PREV_FALLBACK && NoticeId != PICKER_NOTICE_PAUSED_MACOS)) {
    DrawCenteredBand (Y, NULL, mPalette[COL_MUTED]);
    return;
  }
  AsciiSPrint (Detail, sizeof (Detail),
               mLang == PICKER_LANG_EN ? "macOS × %u · Last stage %a · %a" :
                                         "macOS %u 次未确认 · 上次进度 %a · %a",
               mMacAttempts, picker_boot_phase (mLang, mLastPhase),
               picker_boot_action (mLang, NoticeId, mLastPhase));
  DrawCenteredBand (Msg == NULL ? mLayout.notice_y : Y, Detail,
                    mPalette[Msg == NULL ? COL_AMBER : COL_MUTED]);
}

VOID EFIAPI
PadUiPickerDrawStatus (
  IN CONST CHAR8  *TargetTitleUtf8,
  IN INT32        RemainingSeconds,
  IN BOOLEAN      HasInput
  )
{
  CONST struct picker_strings  *Str;
  CHAR8                        Line[160];

  if (!mActive) {
    return;
  }
  Str = picker_get_strings (mLang);
  if (RemainingSeconds >= 0) {
    CONST CHAR8  *Name = (TargetTitleUtf8 != NULL && TargetTitleUtf8[0] != '\0') ? TargetTitleUtf8 : "macOS";
    if (mLang == PICKER_LANG_ZH) {
      AsciiSPrint (Line, sizeof (Line), "%a%d%a · %a", Str->countdown_prefix, RemainingSeconds, Str->countdown_suffix, Name);
    } else {
      AsciiSPrint (Line, sizeof (Line), "%a %a%d%a", Name, Str->countdown_prefix, RemainingSeconds, Str->countdown_suffix);
    }
    DrawCenteredBand (mLayout.status_y, Line, mPalette[COL_FG]);
  } else {
    DrawCenteredBand (mLayout.status_y, Str->title, mPalette[COL_FG]);
  }
  DrawCenteredBand (mLayout.hint_y, HasInput ? Str->hint_keys : NULL, mPalette[COL_MUTED]);
}

INT32 EFIAPI
PadUiPickerHitTest (
  IN UINT32  X,
  IN UINT32  Y
  )
{
  if (!mActive) {
    return -1;
  }
  return (INT32)picker_hit_test (&mLayout, X, Y);
}
