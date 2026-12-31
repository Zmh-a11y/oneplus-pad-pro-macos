/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* OPD2404 / OPD2403 UEFI 3K 暗色双语大卡片图形启动菜单渲染接口。 */
#ifndef PAD_UI_PICKER_H
#define PAD_UI_PICKER_H

#include <Uefi.h>
#include <Protocol/GraphicsOutput.h>

#if defined(__has_include)
# if __has_include(<PadBoot/picker_ui.h>)
#  include <PadBoot/picker_ui.h>
# else
#  include "../../../../../boot/picker_ui.h"
# endif
#else
# include <PadBoot/picker_ui.h>
#endif

BOOLEAN EFIAPI PadUiPickerInit (
  IN EFI_GRAPHICS_OUTPUT_PROTOCOL  *Gop,
  IN UINT32                        Width,
  IN UINT32                        Height,
  IN UINT32                        EntryCount,
  IN UINT32                        UtilMask,
  IN BOOLEAN                       UsePrevSlot,
  IN UINT32                        MacAttempts,
  IN UINT32                        LastPhase,
  IN enum picker_lang              InitialLang
  );

BOOLEAN EFIAPI PadUiPickerIsActive (VOID);

UINT32 EFIAPI PadUiPickerSlotCount (VOID);

UINT32 EFIAPI PadUiPickerLangSlot (VOID);

enum picker_lang EFIAPI PadUiPickerGetLang (VOID);

VOID EFIAPI PadUiPickerToggleLang (VOID);

VOID EFIAPI PadUiPickerDrawFrame (
  IN CONST CHAR8           *BoardTitleUtf8,
  IN enum picker_notice_id NoticeId
  );

VOID EFIAPI PadUiPickerDrawSlot (
  IN UINT32       SlotIndex,
  IN CONST CHAR8  *EntryId,
  IN CONST CHAR8  *FallbackTitleUtf8,
  IN BOOLEAN      Selected
  );

VOID EFIAPI PadUiPickerDrawNotice (
  IN enum picker_notice_id NoticeId
  );

VOID EFIAPI PadUiPickerDrawStatus (
  IN CONST CHAR8  *TargetTitleUtf8,
  IN INT32        RemainingSeconds,
  IN BOOLEAN      HasInput
  );

INT32 EFIAPI PadUiPickerHitTest (
  IN UINT32  X,
  IN UINT32  Y
  );

#endif /* PAD_UI_PICKER_H */
