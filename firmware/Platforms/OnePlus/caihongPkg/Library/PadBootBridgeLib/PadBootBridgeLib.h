/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef PAD_BOOT_BRIDGE_LIB_H
#define PAD_BOOT_BRIDGE_LIB_H

#include <Uefi.h>
#include <Protocol/SimpleTextIn.h>
#include <PadBoot/handoff_policy.h>

EFI_STATUS EFIAPI PadBootBridgeInit (VOID);
BOOLEAN EFIAPI PadBootBridgeKeysInit (VOID);
BOOLEAN EFIAPI PadBootBridgePollKey (OUT EFI_INPUT_KEY *Key);
BOOLEAN EFIAPI PadBootBridgeConsumeHandoff (OUT struct stage0_record *Record);
EFI_STATUS EFIAPI PadBootBridgeReadGuard (OUT struct boot_guard *Guard);
EFI_STATUS EFIAPI PadBootBridgeRecordDarwinAttempt (IN BOOLEAN UsedPrev, OUT UINT32 *Sequence);
EFI_STATUS EFIAPI PadBootBridgeRecordLinuxAttempt (VOID);
EFI_STATUS EFIAPI PadBootBridgeClearLauncher (VOID);
BOOLEAN EFIAPI PadBootBridgeHasPrevSlot (IN EFI_HANDLE Volume);
BOOLEAN EFIAPI PadBootBridgeResolveKernelPath (
  IN EFI_HANDLE Volume, IN CONST CHAR16 *Primary, IN BOOLEAN Retry,
  OUT CHAR16 *Previous, IN UINTN Capacity
  );
EFI_STATUS EFIAPI PadBootBridgeRequestAndroidAndReset (VOID);
EFI_STATUS EFIAPI PadBootBridgeRequestFastbootAndReset (VOID);
VOID EFIAPI PadBootBridgeWatchdogKick (VOID);
struct pad_menu_decision EFIAPI PadBootBridgeEvaluateMenu (
  IN CONST CHAR8 *CONST *Ids, IN UINTN Count, IN UINTN DefaultIndex, IN INTN Timeout,
  IN CONST struct stage0_record *Handoff OPTIONAL, IN EFI_HANDLE MacVolume
  );

#endif
