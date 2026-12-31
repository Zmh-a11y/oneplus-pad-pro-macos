/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include "PadBootBridgeLib.h"
#include <Library/ArmSmcLib.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/DebugLib.h>
#include <Library/IoLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiRuntimeServicesTableLib.h>
#include <Protocol/BlockIo.h>
#include <Protocol/PartitionInfo.h>
#include <Protocol/SimpleFileSystem.h>

/* 每个固件映像独立定位分区。介质改变或双槽均读取失败时禁止回写；单槽读异常不封死另一冗余槽。 */
typedef struct {
  EFI_BLOCK_IO_PROTOCOL *Block;
  UINT32 MediaId;
  EFI_STATUS Error;
  EFI_STATUS FatalError;
  EFI_STATUS SlotReadErr[BOOT_GUARD_SLOTS];
} PAD_DISK;

STATIC PAD_DISK mDisk;

EFI_STATUS EFIAPI
PadBootBridgeInit (VOID)
{
  STATIC CONST UINT8 Type[] = BOOT_GUARD_PART_TYPE_GPT;
  EFI_HANDLE *Handles;
  EFI_PARTITION_INFO_PROTOCOL *Info;
  EFI_BLOCK_IO_PROTOCOL *Block;
  EFI_BLOCK_IO_MEDIA *Media;
  EFI_STATUS Status;
  UINTN Count, Index;

  if (mDisk.Block != NULL) {
    // 前一次写入失败不应屏蔽下一次读取，尤其是只读介质上的暂停计数。
    if (mDisk.Block->Media->MediaId != mDisk.MediaId) {
      return EFI_MEDIA_CHANGED;
    }
    mDisk.Error = EFI_SUCCESS;
    mDisk.FatalError = EFI_SUCCESS;
    mDisk.SlotReadErr[0] = EFI_SUCCESS;
    mDisk.SlotReadErr[1] = EFI_SUCCESS;
    return EFI_SUCCESS;
  }
  Status = gBS->LocateHandleBuffer (ByProtocol, &gEfiPartitionInfoProtocolGuid,
                                   NULL, &Count, &Handles);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  Status = EFI_NOT_FOUND;
  for (Index = 0; Index < Count; ++Index) {
    if (EFI_ERROR (gBS->HandleProtocol (Handles[Index], &gEfiPartitionInfoProtocolGuid, (VOID **)&Info)) ||
        Info->Type != PARTITION_TYPE_GPT ||
        CompareMem (Info->Info.Gpt.PartitionName, L"macos_nvram", sizeof (L"macos_nvram")) != 0 ||
        CompareMem (&Info->Info.Gpt.PartitionTypeGUID, Type, sizeof (Type)) != 0) {
      continue;
    }
    if (mDisk.Block != NULL) {
      Status = EFI_COMPROMISED_DATA;
      break;
    }
    Status = gBS->HandleProtocol (Handles[Index], &gEfiBlockIoProtocolGuid, (VOID **)&Block);
    if (EFI_ERROR (Status)) {
      break;
    }
    Media = Block->Media;
    if (!Media->MediaPresent || !Media->LogicalPartition || Media->BlockSize == 0 ||
        BOOT_GUARD_SLOT_BYTES % Media->BlockSize != 0 ||
        Media->LastBlock < BOOT_GUARD_SLOTS * (BOOT_GUARD_SLOT_BYTES / Media->BlockSize) - 1 ||
        (Media->IoAlign > 1 && (Media->IoAlign & (Media->IoAlign - 1)) != 0)) {
      Status = EFI_UNSUPPORTED;
      break;
    }
    mDisk.Block = Block;
    mDisk.MediaId = Media->MediaId;
    mDisk.Error = EFI_SUCCESS;
    mDisk.FatalError = EFI_SUCCESS;
    mDisk.SlotReadErr[0] = EFI_SUCCESS;
    mDisk.SlotReadErr[1] = EFI_SUCCESS;
  }
  FreePool (Handles);
  if (EFI_ERROR (Status)) {
    mDisk.Block = NULL;
  }
  return Status;
}

STATIC BOOLEAN
AllSlotsReadFailed (CONST PAD_DISK *Disk)
{
  unsigned i;
  for (i = 0; i < BOOT_GUARD_SLOTS; ++i) {
    if (!EFI_ERROR (Disk->SlotReadErr[i])) {
      return FALSE;
    }
  }
  return TRUE;
}

STATIC int
TransferSlot (PAD_DISK *Disk, unsigned Slot, UINT8 *Read, CONST UINT8 *Write)
{
  EFI_BLOCK_IO_PROTOCOL *Block = Disk->Block;
  EFI_LBA Lba;
  UINT8 *Page;
  EFI_STATUS Status;

  if (Slot >= BOOT_GUARD_SLOTS || Block == NULL) {
    return -1;
  }
  if (Write != NULL && (EFI_ERROR (Disk->FatalError) || AllSlotsReadFailed (Disk))) {
    return -1;
  }
  if (!Block->Media->MediaPresent || Block->Media->MediaId != Disk->MediaId) {
    Disk->Error = EFI_MEDIA_CHANGED;
    Disk->FatalError = EFI_MEDIA_CHANGED;
    return -1;
  }
  Lba = Slot * (BOOT_GUARD_SLOT_BYTES / Block->Media->BlockSize);
  Page = AllocateAlignedPages (1, MAX (EFI_PAGE_SIZE, Block->Media->IoAlign));
  if (Page == NULL) {
    Disk->Error = EFI_OUT_OF_RESOURCES;
    Disk->FatalError = EFI_OUT_OF_RESOURCES;
    return -1;
  }
  if (Write != NULL) {
    ZeroMem (Page, BOOT_GUARD_SLOT_BYTES);
    CopyMem (Page, Write, BOOT_GUARD_RECORD_BYTES);
    Status = Block->WriteBlocks (Block, Disk->MediaId, Lba, BOOT_GUARD_SLOT_BYTES, Page);
    if (!EFI_ERROR (Status)) {
      Status = Block->FlushBlocks (Block);
    }
    // A successful transfer alone must not authorize a handoff. Read the
    // alternate slot back, leaving the last known-good record untouched.
    if (!EFI_ERROR (Status)) {
      ZeroMem (Page, BOOT_GUARD_SLOT_BYTES);
      Status = Block->ReadBlocks (Block, Disk->MediaId, Lba, BOOT_GUARD_SLOT_BYTES, Page);
      if (!EFI_ERROR (Status) && CompareMem (Write, Page, BOOT_GUARD_RECORD_BYTES) != 0) {
        Status = EFI_CRC_ERROR;
      }
    }
  } else {
    Status = Block->ReadBlocks (Block, Disk->MediaId, Lba, BOOT_GUARD_SLOT_BYTES, Page);
    if (!EFI_ERROR (Status)) {
      CopyMem (Read, Page, BOOT_GUARD_RECORD_BYTES);
    }
  }
  FreeAlignedPages (Page, 1);
  if (EFI_ERROR (Status)) {
    Disk->Error = Status;
    if (Status == EFI_MEDIA_CHANGED || Status == EFI_NO_MEDIA) {
      Disk->FatalError = Status;
    } else if (Read != NULL) {
      Disk->SlotReadErr[Slot] = Status;
    }
    return -1;
  }
  if (Read != NULL) {
    Disk->SlotReadErr[Slot] = EFI_SUCCESS;
  }
  return 0;
}

STATIC int ReadSlot (void *Ctx, unsigned Slot, boot_guard_u8 *Record)
{
  return TransferSlot (Ctx, Slot, Record, NULL);
}

STATIC int WriteSlot (void *Ctx, unsigned Slot, const boot_guard_u8 *Record)
{
  return TransferSlot (Ctx, Slot, NULL, Record);
}

STATIC CONST struct boot_guard_io mGuard = {ReadSlot, WriteSlot, &mDisk};

BOOLEAN EFIAPI
PadBootBridgeConsumeHandoff (OUT struct stage0_record *Record)
{
  return (BOOLEAN)pad_consume_stage0_record ((volatile void *)(UINTN)PAD_STAGE0_MAILBOX_BASE, Record);
}

STATIC EFI_STATUS
LoadGuardState (OUT struct boot_guard_state *State)
{
  EFI_STATUS Status = PadBootBridgeInit ();
  if (EFI_ERROR (Status)) {
    return Status;
  }
  boot_guard_load (&mGuard, State);
  if (EFI_ERROR (mDisk.FatalError)) {
    return mDisk.FatalError;
  }
  if (State->slot >= 0) {
    // 单槽可读且 CRC 有效时，清除单槽读错误并允许后续写入另一冗余槽。
    mDisk.Error = EFI_SUCCESS;
    return EFI_SUCCESS;
  }
  if (AllSlotsReadFailed (&mDisk)) {
    return mDisk.SlotReadErr[0];
  }
  // 当两槽均未解码出有效记录且任一槽发生 I/O 读取异常时，不得伪装成全零初始状态，必须返回错误暂停自动引导。
  if (EFI_ERROR (mDisk.SlotReadErr[0])) {
    return mDisk.SlotReadErr[0];
  }
  if (EFI_ERROR (mDisk.SlotReadErr[1])) {
    return mDisk.SlotReadErr[1];
  }
  // Even a fresh install has a CRC-checked sequence 1 record. Do not
  // manufacture one from two corrupt records before menu evaluation.
  return EFI_COMPROMISED_DATA;
}

EFI_STATUS EFIAPI
PadBootBridgeReadGuard (OUT struct boot_guard *Guard)
{
  struct boot_guard_state State;
  EFI_STATUS Status = LoadGuardState (&State);
  boot_guard_zero (Guard);
  if (!EFI_ERROR (Status)) {
    *Guard = State.g;
  }
  return Status;
}

EFI_STATUS EFIAPI
PadBootBridgeRecordDarwinAttempt (IN BOOLEAN UsedPrev, OUT UINT32 *Sequence)
{
  struct boot_guard_state State;
  EFI_STATUS Status = LoadGuardState (&State);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  if (pad_darwin_store_attempt (&mGuard, &State, UsedPrev) != 0) {
    return EFI_DEVICE_ERROR;
  }
  *Sequence = State.sequence;
  return EFI_SUCCESS;
}

EFI_STATUS EFIAPI
PadBootBridgeRecordLinuxAttempt (VOID)
{
  struct boot_guard_state State;
  struct boot_guard Next;
  EFI_STATUS Status = LoadGuardState (&State);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  Next = State.g;
  Next.launcher = 0;
  Next.linux_os = boot_guard_inc (Next.linux_os);
  return boot_guard_store (&mGuard, &State, &Next) == 0 ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

EFI_STATUS EFIAPI
PadBootBridgeClearLauncher (VOID)
{
  struct boot_guard_state State;
  struct boot_guard Next;
  EFI_STATUS Status = LoadGuardState (&State);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  Next = State.g;
  Next.launcher = 0;
  return boot_guard_store (&mGuard, &State, &Next) == 0 ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

VOID EFIAPI
PadBootBridgeWatchdogKick (VOID)
{
  ArmCallSmc3 (0x86000007, NULL, NULL, NULL);
}

BOOLEAN EFIAPI
PadBootBridgeHasPrevSlot (IN EFI_HANDLE Volume)
{
  EFI_SIMPLE_FILE_SYSTEM_PROTOCOL *Fs;
  EFI_FILE_PROTOCOL *Root, *File;
  EFI_STATUS Status;

  if (Volume == NULL ||
      EFI_ERROR (gBS->HandleProtocol (Volume, &gEfiSimpleFileSystemProtocolGuid, (VOID **)&Fs)) ||
      EFI_ERROR (Fs->OpenVolume (Fs, &Root))) {
    return FALSE;
  }
  Status = Root->Open (Root, &File, L"\\EFI\\PREV\\UniXNU\\Payloads\\kernel.macho", EFI_FILE_MODE_READ, 0);
  if (!EFI_ERROR (Status)) {
    File->Close (File);
  }
  Root->Close (Root);
  return (BOOLEAN)!EFI_ERROR (Status);
}

BOOLEAN EFIAPI
PadBootBridgeResolveKernelPath (
  IN EFI_HANDLE Volume, IN CONST CHAR16 *Primary, IN BOOLEAN Retry,
  OUT CHAR16 *Previous, IN UINTN Capacity
  )
{
  struct boot_guard Guard;
  if (!Retry) {
    PadBootBridgeReadGuard (&Guard);
    if (pad_darwin_select_slot (Guard.boot_bin, 1) == PAD_SLOT_PRIMARY) {
      return FALSE;
    }
  }
  return (BOOLEAN)(Capacity <= MAX_UINT32 &&
    pad_rewrite_prev_path16 ((CONST unsigned short *)Primary, (unsigned short *)Previous, (unsigned)Capacity) &&
    PadBootBridgeHasPrevSlot (Volume));
}

/* Diagnostics are optional. Never touch pages 0..2 or change the guard
 * result if the older layout lacks slot 9 or a heartbeat read fails. */
STATIC UINT32
ReadLastPhase (CONST struct boot_guard_state *State)
{
  EFI_BLOCK_IO_PROTOCOL *Block = mDisk.Block;
  EFI_BLOCK_IO_MEDIA *Media = Block->Media;
  UINT8 *Page;
  EFI_LBA Lba;
  UINT32 Phase = 0;
  if (!Media->MediaPresent || Media->MediaId != mDisk.MediaId || Media->BlockSize == 0 ||
      BOOT_GUARD_SLOT_BYTES % Media->BlockSize != 0 ||
      Media->LastBlock < (PAD_BOOT_LIVE_SLOT + 1u) * (BOOT_GUARD_SLOT_BYTES / Media->BlockSize) - 1u) {
    return 0;
  }
  Page = AllocateAlignedPages (1, MAX (EFI_PAGE_SIZE, Media->IoAlign));
  if (Page != NULL) {
    Lba = PAD_BOOT_LIVE_SLOT * (BOOT_GUARD_SLOT_BYTES / Media->BlockSize);
    if (!EFI_ERROR (Block->ReadBlocks (Block, mDisk.MediaId, Lba, BOOT_GUARD_SLOT_BYTES, Page))) {
      Phase = pad_live_phase (Page, BOOT_GUARD_SLOT_BYTES, State);
    }
    FreeAlignedPages (Page, 1);
  }
  return Phase;
}

struct pad_menu_decision EFIAPI
PadBootBridgeEvaluateMenu (
  IN CONST CHAR8 *CONST *Ids, IN UINTN Count, IN UINTN DefaultIndex, IN INTN Timeout,
  IN CONST struct stage0_record *Handoff OPTIONAL, IN EFI_HANDLE MacVolume
  )
{
  struct boot_guard_state State;
  struct pad_menu_decision Decision;
  EFI_STATUS Status = LoadGuardState (&State);
  Decision = pad_apply_handoff_policy (Ids, (unsigned)Count, (unsigned)DefaultIndex, (int)Timeout,
                                       Handoff, EFI_ERROR (Status) ? NULL : &State.g,
                                       PadBootBridgeHasPrevSlot (MacVolume));
  if (EFI_ERROR (Status)) {
    DEBUG ((DEBUG_WARN, "macos_nvram: %r (pausing auto-boot)\n", Status));
    Decision.menu_countdown_sec = -1;
    if (Decision.notice_id == PICKER_NOTICE_NONE) {
      Decision.notice_id = PICKER_NOTICE_GUARD_ERROR;
    }
  } else if (Decision.macos_attempts != 0) {
    Decision.last_phase = ReadLastPhase (&State);
  }
  return Decision;
}

/* 对应 board.toml 的 SM8650 SPMI v7 窗口：写通道仅允许 EE 0 拥有的 PMK8550 SDAM2，按键走只读 Observer 通道。 */
#define SPMI_CORE           0x0C400000U
#define SPMI_CNFG           0x0C42D000U
#define SPMI_OBSV           0x0C440000U
#define SPMI_CHNL           0x0C500000U
#define SDAM_PPID           0x071U
#define PON_PPID            0x013U
#define VOL_DOWN_GPIO_PPID  0x18DU
#define PMIC_INT_RT_STS     0x10U
#define PON_POWER_BIT       0x80U
#define PON_VOL_UP_BIT      0x40U
#define GPIO_VOL_DOWN_BIT   0x01U

#define PAD_KEY_VOL_UP      (1U << 0)
#define PAD_KEY_VOL_DOWN    (1U << 1)
#define PAD_KEY_POWER       (1U << 2)
#define PAD_KEY_ALL_MASK    (PAD_KEY_VOL_UP | PAD_KEY_VOL_DOWN | PAD_KEY_POWER)

STATIC BOOLEAN mKeysReady;
STATIC UINTN   mPonApid;
STATIC BOOLEAN mHasVolDownApid;
STATIC UINTN   mVolDownApid;
STATIC UINT32  mHeldMask;
STATIC UINT32  mArmedMask;

STATIC EFI_STATUS
FindSdam (OUT UINTN *Apid)
{
  UINTN Index;
  UINT32 Count = MmioRead32 (SPMI_CORE + 4) & 0x7FF;
  if ((MmioRead32 (SPMI_CORE) >> 28) != 7 || Count > 1024) {
    return EFI_UNSUPPORTED;
  }
  for (Index = 0; Index < Count; ++Index) {
    if (((MmioRead32 (SPMI_CORE + 0x2000 + Index * 4) >> 8) & 0xFFF) == SDAM_PPID &&
        (MmioRead32 (SPMI_CNFG + Index * 4) & 7) == 0) {
      *Apid = Index;
      return EFI_SUCCESS;
    }
  }
  return EFI_NOT_FOUND;
}

STATIC EFI_STATUS
FindObserverApid (UINT16 Ppid, OUT UINTN *Apid)
{
  UINTN   Index;
  UINTN   Best      = 0;
  BOOLEAN Found     = FALSE;
  BOOLEAN BestIsEe0 = FALSE;
  UINT32  Count     = MmioRead32 (SPMI_CORE + 4) & 0x7FFU;

  if ((MmioRead32 (SPMI_CORE) >> 28) != 7U || Count == 0U || Count > 1024U) {
    return EFI_UNSUPPORTED;
  }
  for (Index = 0; Index < Count; ++Index) {
    UINT32 Entry = MmioRead32 (SPMI_CORE + 0x2000U + Index * 4U);
    UINT32 Owner;

    if (Entry == 0U || ((Entry >> 8) & 0xFFFU) != Ppid) {
      continue;
    }
    Owner = MmioRead32 (SPMI_CNFG + Index * 4U) & 7U;
    if (!Found || (Owner == 0U && !BestIsEe0)) {
      Best      = Index;
      Found     = TRUE;
      BestIsEe0 = (Owner == 0U);
    }
    if (Owner == 0U && (Entry & BIT24) != 0U) {
      *Apid = Index;
      return EFI_SUCCESS;
    }
  }
  if (!Found) {
    return EFI_NOT_FOUND;
  }
  *Apid = Best;
  return EFI_SUCCESS;
}

STATIC EFI_STATUS
SpmiCommand (UINTN Channel, UINT32 Command)
{
  UINTN Left;
  UINT32 Status;
  MmioWrite32 (Channel, Command);
  for (Left = 1000; Left != 0; --Left) {
    Status = MmioRead32 (Channel + 8);
    if (Status & 1) {
      return (Status & 0x0E) ? EFI_DEVICE_ERROR : EFI_SUCCESS;
    }
    gBS->Stall (1);
  }
  return EFI_TIMEOUT;
}

STATIC EFI_STATUS
ReadObserver8 (UINTN Apid, UINT8 Offset, OUT UINT8 *Value)
{
  UINTN      Read   = SPMI_OBSV + Apid * 0x20U;
  EFI_STATUS Status = SpmiCommand (Read, (1U << 27) | ((UINT32)Offset << 4));

  if (EFI_ERROR (Status)) {
    return Status;
  }
  *Value = (UINT8)MmioRead32 (Read + 0x18U);
  return EFI_SUCCESS;
}

STATIC BOOLEAN
SampleHardwareKeys (OUT UINT32 *OutMask)
{
  UINT8  Pon  = 0U;
  UINT8  Gpio = 0xFFU;
  UINT32 Mask = 0U;

  if (EFI_ERROR (ReadObserver8 (mPonApid, PMIC_INT_RT_STS, &Pon))) {
    return FALSE;
  }
  if ((Pon & PON_POWER_BIT) != 0U) {
    Mask |= PAD_KEY_POWER;
  }
  if ((Pon & PON_VOL_UP_BIT) != 0U) {
    Mask |= PAD_KEY_VOL_UP;
  }
  if (mHasVolDownApid && !EFI_ERROR (ReadObserver8 (mVolDownApid, PMIC_INT_RT_STS, &Gpio))) {
    if ((Gpio & GPIO_VOL_DOWN_BIT) == 0U) {
      Mask |= PAD_KEY_VOL_DOWN;
    }
  }
  *OutMask = Mask;
  return TRUE;
}

BOOLEAN EFIAPI
PadBootBridgeKeysInit (VOID)
{
  UINT32 First  = 0U;
  UINT32 Second = 0U;

  mKeysReady      = FALSE;
  mHasVolDownApid = !EFI_ERROR (FindObserverApid (VOL_DOWN_GPIO_PPID, &mVolDownApid));
  if (EFI_ERROR (FindObserverApid (PON_PPID, &mPonApid)) || !SampleHardwareKeys (&First)) {
    return FALSE;
  }
  if (First != 0U) {
    gBS->Stall (5000);
    if (SampleHardwareKeys (&Second)) {
      First |= Second;
    }
  }
  /* 进入菜单前已按住不放的按键需先观察到松开后才重新武装，防止开机长按进菜单时误触发移动或确认。 */
  mHeldMask  = First;
  mArmedMask = (~First) & PAD_KEY_ALL_MASK;
  mKeysReady = TRUE;
  return TRUE;
}

BOOLEAN EFIAPI
PadBootBridgePollKey (OUT EFI_INPUT_KEY *Key)
{
  UINT32 Mask1     = 0U;
  UINT32 Mask2     = 0U;
  UINT32 Stable    = 0U;
  UINT32 Triggered = 0U;

  if (!mKeysReady || Key == NULL || !SampleHardwareKeys (&Mask1)) {
    return FALSE;
  }
  Stable = Mask1;
  if (Mask1 != mHeldMask) {
    gBS->Stall (15000);
    if (!SampleHardwareKeys (&Mask2)) {
      return FALSE;
    }
    Stable = (mHeldMask & (Mask1 ^ Mask2)) | (Mask1 & Mask2);
  }
  mArmedMask |= (~Stable) & PAD_KEY_ALL_MASK;
  Triggered   = Stable & (~mHeldMask) & mArmedMask;
  mHeldMask   = Stable;

  if ((Triggered & PAD_KEY_VOL_UP) != 0U) {
    mArmedMask      &= ~PAD_KEY_VOL_UP;
    Key->ScanCode    = SCAN_UP;
    Key->UnicodeChar = CHAR_NULL;
    return TRUE;
  }
  if ((Triggered & PAD_KEY_VOL_DOWN) != 0U) {
    mArmedMask      &= ~PAD_KEY_VOL_DOWN;
    Key->ScanCode    = SCAN_DOWN;
    Key->UnicodeChar = CHAR_NULL;
    return TRUE;
  }
  if ((Triggered & PAD_KEY_POWER) != 0U) {
    mArmedMask      &= ~PAD_KEY_POWER;
    Key->ScanCode    = SCAN_NULL;
    Key->UnicodeChar = CHAR_CARRIAGE_RETURN;
    return TRUE;
  }
  return FALSE;
}

STATIC EFI_STATUS
WriteSdam (UINTN Apid, UINT8 Offset, UINT8 Value)
{
  UINTN Write = SPMI_CHNL + Apid * 0x1000;
  UINTN Read = SPMI_OBSV + Apid * 0x20;
  UINT32 Address = (UINT32)Offset << 4;
  EFI_STATUS Status;

  MmioWrite32 (Write + 0x10, Value);
  Status = SpmiCommand (Write, Address);
  if (!EFI_ERROR (Status)) {
    Status = SpmiCommand (Read, (1U << 27) | Address);
  }
  if (EFI_ERROR (Status)) {
    return Status;
  }
  return (UINT8)MmioRead32 (Read + 0x18) == Value ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

STATIC EFI_STATUS
ResetIfWritten (EFI_STATUS Status)
{
  if (EFI_ERROR (Status)) {
    return Status;
  }
  gRT->ResetSystem (EfiResetCold, EFI_SUCCESS, 0, NULL);
  return EFI_DEVICE_ERROR;
}

EFI_STATUS EFIAPI
PadBootBridgeRequestAndroidAndReset (VOID)
{
  UINTN Apid;
  stage0_u8 pair[STAGE0_SDAM_BYTES];
  EFI_STATUS Status = FindSdam (&Apid);
  stage0_pair_encode (STAGE0_ID_ANDROID, pair);
  /* 先写反码，再提交目标，与 Stage 0 的断电语义一致。 */
  if (!EFI_ERROR (Status)) {
    Status = WriteSdam (Apid, 0x51, pair[1]);
  }
  if (!EFI_ERROR (Status)) {
    Status = WriteSdam (Apid, 0x50, pair[0]);
  }
  return ResetIfWritten (Status);
}

EFI_STATUS EFIAPI
PadBootBridgeRequestFastbootAndReset (VOID)
{
  UINTN Apid;
  EFI_STATUS Status = FindSdam (&Apid);
  if (!EFI_ERROR (Status)) {
    Status = WriteSdam (Apid, 0x48, 0x02U << 1);
  }
  return ResetIfWritten (Status);
}
