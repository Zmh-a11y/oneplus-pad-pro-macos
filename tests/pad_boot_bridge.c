/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Compile the real bridge transfer, policy, rendering and handoff functions
 * against a ten-page RAM disk and the same glyph atlas as the boot menu. */
#include <assert.h>
#include <stdio.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include "boot/handoff_policy.h"
#include "boot/ui_assets.h"
#define STATIC static
#define CONST const
#define VOID void
#define IN
#define OUT
#define OPTIONAL
#define EFIAPI
#define EFI_ERROR(s) ((s) != EFI_SUCCESS)
#define DEBUG(x) ((void)0)
#define MAX(a,b) ((a)>(b)?(a):(b))
#define ZeroMem(p,n) memset(p,0,n)
#define CopyMem memcpy
#define CompareMem memcmp
#define AsciiStrLen strlen
#define AllocateAlignedPages(n,a) calloc(n,a)
#define FreeAlignedPages(p,n) free(p)
typedef unsigned char UINT8;
typedef unsigned UINT32;
typedef size_t UINTN, EFI_LBA;
typedef int EFI_STATUS, BOOLEAN, INTN;
typedef char CHAR8;
typedef void *EFI_HANDLE;
typedef void *EFI_EVENT;
enum { FALSE, TRUE };
enum { EFI_SUCCESS, EFI_DEVICE_ERROR, EFI_OUT_OF_RESOURCES, EFI_MEDIA_CHANGED,
       EFI_NO_MEDIA, EFI_COMPROMISED_DATA, EFI_CRC_ERROR, EFI_PAGE_SIZE = 4096 };
enum { TICK_MS = 100 };
static unsigned kicks, waited;
static void PadBootBridgeWatchdogKick(void) { ++kicks; }
static int stall(UINTN micros)
{
    assert(kicks==++waited && micros==100000);
    return EFI_SUCCESS;
}
static int wait_input(UINTN count, EFI_EVENT *events, UINTN *signaled)
{
    assert(kicks==++waited && count==1 && events);
    *signaled=0;
    return EFI_DEVICE_ERROR;
}
static struct services {
    int (*Stall)(UINTN);
    int (*WaitForEvent)(UINTN,EFI_EVENT *,UINTN *);
} services = { stall, wait_input }, *gBS = &services;
/* WAIT */
typedef struct { unsigned MediaId, MediaPresent, BlockSize, LastBlock, IoAlign; } EFI_BLOCK_IO_MEDIA;
typedef struct Block EFI_BLOCK_IO_PROTOCOL;
typedef int (*transfer)(struct Block *, unsigned, EFI_LBA, UINTN, UINT8 *);
struct Block { EFI_BLOCK_IO_MEDIA *Media; transfer ReadBlocks, WriteBlocks; int (*FlushBlocks)(struct Block *); };
static UINT8 pages[10][4096];
static unsigned read_fail, lose_write, flush_fail, writes, live_reads;
static int read_disk(struct Block *b, unsigned id, EFI_LBA lba, UINTN size, UINT8 *page)
{
    assert(id == b->Media->MediaId && size == 4096);
    UINTN slot = lba * b->Media->BlockSize / size;
    assert(slot < 2 || slot == 9);
    if (slot == 9) ++live_reads;
    if ((1u << slot) & read_fail) return EFI_DEVICE_ERROR;
    memcpy(page, pages[slot], size);
    return EFI_SUCCESS;
}
static int write_disk(struct Block *b, unsigned id, EFI_LBA lba, UINTN size, UINT8 *page)
{
    assert(id == b->Media->MediaId && size == 4096);
    UINTN slot = lba * b->Media->BlockSize / size;
    assert(slot < 2);
    ++writes;
    if (!lose_write) memcpy(pages[slot], page, size);
    return EFI_SUCCESS;
}
static int flush_disk(struct Block *b) { (void)b; return flush_fail ? EFI_DEVICE_ERROR : EFI_SUCCESS; }
static EFI_BLOCK_IO_MEDIA media = { 1, 1, 512, 79, 8 };
static struct Block block = { &media, read_disk, write_disk, flush_disk };
/* DISK */
static int PadBootBridgeInit(void)
{
    memset(&mDisk, 0, sizeof(mDisk));
    mDisk.Block = &block;
    mDisk.MediaId = 1;
    return EFI_SUCCESS;
}
static int PadBootBridgeHasPrevSlot(void *volume) { return volume != NULL; }
/* SLOTS */
/* GUARD */
/* MENU */

static int AsciiSPrint(char *dst, size_t len, const char *format, ...)
{
    char buffer[192];
    assert(strlen(format) < sizeof(buffer));
    strcpy(buffer, format);
    for (char *s = buffer; *s; ++s) if (s[0]=='%' && s[1]=='a') s[1]='s';
    va_list ap;
    va_start(ap,format);
    int n=vsnprintf(dst,len,buffer,ap);
    va_end(ap);
    assert(n > 0 && (size_t)n < len);
    return n;
}
static struct picker_layout mLayout;
static int mActive = 1;
static unsigned mMacAttempts, mLastPhase;
static enum picker_lang mLang;
enum { COL_AMBER, COL_MUTED };
static int mPalette[] = {0,1};
static int detail_seen;
static void DrawCenteredBand(unsigned y, const char *msg, int color)
{
    (void)color;
    if (!msg) return;
    assert(y + PAD_UI_BODY_FONT_H + 16 <= mLayout.slots[0].y);
    assert(pad_ui_text_width_utf8(msg, 0) <= mLayout.w - 48);
    if (strstr(msg, picker_boot_phase(mLang,mLastPhase))) ++detail_seen;
    while (*msg) {
        unsigned cp = pad_ui_utf8_next(&msg);
        assert(pad_ui_find_glyph(g_pad_ui_body_glyphs,PAD_UI_BODY_COUNT,cp)->cp == cp);
    }
}
/* RENDER */
struct args { char CommandLine[1024]; };
static void append_tag(struct args *Args, UINT32 GuardSequence)
{
    /* ARGS */
}
static void heartbeat(const char *suffix)
{
    UINT8 *p = pages[9];
    memcpy(p,"PADBTLIV",8);
    boot_guard_put32(p+8,0x3430344cu);
    boot_guard_put32(p+12,0x4f504432u);
    boot_guard_put32(p+16,5);
    boot_guard_put32(p+20,(unsigned)snprintf((char *)p+32,4064,"OPD2404 LIVE: seq=5 uptime_ms=4000 data_stage=2 %s",suffix));
}
static struct pad_menu_decision menu(int previous)
{
    const char *ids[] = {"macos","android"};
    return PadBootBridgeEvaluateMenu(ids,2,0,0,NULL,previous ? &media : NULL);
}
int main(void)
{
    EFI_EVENT timer = NULL;
    UINTN signaled = 1;
    assert(PadMenuWait(1,&timer,&signaled)==EFI_DEVICE_ERROR && !signaled);
    for (unsigned i=0;i<600;++i) assert(!PadMenuWait(0,NULL,NULL));
    assert(kicks==601 && waited==601);
    assert(pad_boot_video_depth(3000,2120,32) == 0x10020u);
    assert(pad_boot_video_depth(3000,2120,32 | 0x100) == 0x120u);
    assert(pad_boot_video_depth(2120,3000,32) == 32);
    assert(pad_boot_video_depth(1600,900,32) == 32);
    assert(pad_boot_video_depth(3000,2120,24) == 24);
    struct boot_guard g = {0};
    struct pad_menu_decision d;
    unsigned seq = 42;
    assert(menu(0).notice_id == PICKER_NOTICE_GUARD_ERROR && menu(0).menu_countdown_sec < 0);
    assert(PadBootBridgeClearLauncher() == EFI_COMPROMISED_DATA);
    pages[0][0] = 7;
    read_fail = 2;
    assert(PadBootBridgeClearLauncher() && PadBootBridgeRecordDarwinAttempt(0,&seq));
    assert(PadBootBridgeRecordLinuxAttempt() && writes == 0 && seq == 42);
    boot_guard_encode(&g,1,pages[0]);
    assert(!PadBootBridgeReadGuard(&g) && !g.macos);
    read_fail = 0;
    assert(!PadBootBridgeClearLauncher() && writes == 0 && !menu(0).menu_countdown_sec);
    lose_write = 1;
    assert(PadBootBridgeRecordDarwinAttempt(0,&seq) && seq == 42);
    assert(!PadBootBridgeReadGuard(&g) && !g.macos);
    lose_write = 0;
    assert(!PadBootBridgeRecordDarwinAttempt(0,&seq) && seq == 2);
    heartbeat("phase=4 guard_seq=2\n");
    d=menu(0);
    assert(d.last_phase==4 && d.macos_attempts==1 && d.menu_countdown_sec==5 && live_reads==1);
    media.LastBlock = 78;
    assert(!menu(0).last_phase && live_reads==1);
    media.LastBlock = 9;
    media.BlockSize = 4096;
    read_fail = 1u << 9;
    assert(!menu(0).last_phase && menu(0).menu_countdown_sec==5);
    read_fail=0;
    assert(menu(0).last_phase==4);
    const char *invalid[] = {"phase=1 guard_seq=1\n","phase=3\n","phase=5 guard_seq=2",
        "phase=4\nguard_seq=2\n","phase=4 guard_seq=4294967298\n","phase=8 guard_seq=2x\n",
        "phase=9 guard_seq=2\n","phase=4 phase=3 guard_seq=2\n","phase=-2 guard_seq=2\n"};
    for (unsigned i=0;i<sizeof(invalid)/sizeof(invalid[0]);++i) {
        heartbeat(invalid[i]);
        assert(!menu(0).last_phase);
    }
    heartbeat("phase=6 guard_seq=2\n");
    pages[9][20]=255; pages[9][21]=255;
    assert(!menu(0).last_phase);
    heartbeat("phase=6 guard_seq=2\n");
    assert(!PadBootBridgeRecordDarwinAttempt(0,&seq) && seq==3);
    assert(menu(0).menu_countdown_sec < 0 && !menu(0).last_phase);
    assert(menu(1).use_prev_slot && menu(1).menu_countdown_sec == 5);
    assert(!PadBootBridgeRecordDarwinAttempt(1,&seq) && seq==4);
    assert(!PadBootBridgeRecordDarwinAttempt(1,&seq) && seq==5);
    assert(menu(1).menu_countdown_sec < 0 && menu(1).macos_attempts==4);
    flush_fail = 1;
    assert(PadBootBridgeRecordDarwinAttempt(1,&seq) && seq==5);
    struct args a = {{0}};
    append_tag(&a,0xffffffffu);
    assert(!strcmp(a.CommandLine," pad-attempt=1 pad-guard-seq=4294967295"));
    memset(a.CommandLine,'x',1000); a.CommandLine[1000]=0;
    append_tag(&a,23);
    assert(!strcmp(a.CommandLine+1000," pad-attempt=1"));
    for (unsigned high=0;high<=1;high++) {
        assert(picker_compute_layout(high?3000:1600,high?2120:900,4,12,&mLayout));
        for (mLang=PICKER_LANG_ZH;mLang<PICKER_LANG_COUNT;mLang++) {
            mMacAttempts = 255;
            for (mLastPhase=0;mLastPhase<=8;mLastPhase++) {
                detail_seen=0;
                for (unsigned id=0;id<=PICKER_NOTICE_HANDOFF_FAILED;id++)
                    PadUiPickerDrawNotice((enum picker_notice_id)id);
                assert(detail_seen==3);
            }
        }
    }
    return 0;
}
