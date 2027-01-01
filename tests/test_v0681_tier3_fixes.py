# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.81 第三梯队核心修复验证：夜览 DSPP/loc=9、两层合成切换、ColorOS 17 f2fs_shrunk、macOS ioreg -l、Chrome 隔离解除与 IRIS33 缓存一致性。"""

import hashlib
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from installer import f2fs_shrink, usb_transport

ROOT = Path(__file__).resolve().parents[1]
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)


DPU_COLOR_HARNESS = r"""
#undef NDEBUG
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <unordered_map>

#include "package/PadDpuColor.h"
#include "package/PadColorPolicy.h"

// 模拟 PadDpuColor.inc 运行所需的最小 IOKit / DPU 寄存器桩
using IOReturn = int;
using IOOptionBits = uint32_t;
using IOByteCount = uint64_t;
static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnBadArgument = -1;
static constexpr IOReturn kIOReturnNotReady = -2;
static constexpr IOReturn kIOReturnUnsupported = -3;
static constexpr IOReturn kIOReturnTimeout = -4;
static constexpr IOReturn kIOReturnNoMemory = -5;
static constexpr IOReturn kIOReturnIOError = -6;
static constexpr uint32_t kDisplayColorID = 100u;
static constexpr IOOptionBits kIOMapInhibitCache = 0;
static constexpr IOOptionBits kIODirectionOut = 0;
static constexpr IOOptionBits kIOMemoryMapperNone = 0;
static int kernel_task = 0;

struct OSObject { void release() {} };
struct OSArray { bool setObject(OSObject *) { return true; } };
struct IOMemoryMap : OSObject { uintptr_t getVirtualAddress() { return 0; } };
struct IOBufferMemoryDescriptor : OSObject {
    static IOBufferMemoryDescriptor *inTaskWithOptions(int, IOOptionBits, size_t, size_t) { return nullptr; }
    void *getBytesNoCopy() { return nullptr; }
    uint64_t getPhysicalSegment(uint64_t, IOByteCount *, IOOptionBits) { return 0; }
};
struct IOWorkLoop {
    using Action = IOReturn (*)(OSObject *, void *, void *, void *, void *);
    IOReturn runAction(Action fn, OSObject *o, void *arg) { return fn(o, arg, nullptr, nullptr, nullptr); }
};

#define IOMallocZero(n) calloc(1, (n))
#define OSSafeReleaseNULL(p) do { (p) = nullptr; } while (0)
static inline void IOSleep(unsigned) {}
static inline void flush_dcache64(uintptr_t, size_t, bool) {}

namespace pad_dpu::lutdma {
constexpr uint64_t kPhys = 0;
constexpr size_t kBytes = 4096;
constexpr size_t kBufBytes = 4096;
constexpr uint32_t kLastCmdOff = 4080;
constexpr uint32_t kMdpClkCtrlOff = 0;
constexpr uint32_t kMdpClkCtrlBit = 0;
constexpr uint32_t kSbBase = 0;
constexpr uint32_t kOpModeOff = 0;
constexpr uint32_t kIntr4St = 0;
constexpr uint32_t kIntr4Clr = 0;
constexpr uint32_t kCtl0IntrClr = 0;
constexpr uint32_t kCtl0IntrSt = 0;
constexpr uint32_t kDoneQ1Mask = 1;
constexpr uint32_t kCtl0Q1Cmd0 = 0;
constexpr uint32_t kCtl0Q1Cmd1 = 0;
constexpr unsigned kIgcEntries = 257;
static inline void emitLastCmd(uint32_t *) {}
static inline uint32_t cmd1Word(uint32_t, bool) { return 0; }
static inline uint32_t buildIgc(uint8_t *, uint32_t, bool, const uint16_t *, const uint16_t *, const uint16_t *) { return 0; }
static inline uint32_t buildGamut(uint8_t *, uint32_t, uint32_t) { return 0; }
static inline uint32_t buildGamutTable(uint8_t *, uint32_t, const uint16_t *) { return 0; }
} // namespace pad_dpu::lutdma

static bool padQdcmAvailable = false;
static const uint8_t padQdcmDitherMatrix[16] = {};
static const uint16_t padQdcmStdIgcR[257] = {}, padQdcmStdIgcG[257] = {}, padQdcmStdIgcB[257] = {};
static const uint16_t padQdcmHdrIgcR[257] = {}, padQdcmHdrIgcG[257] = {}, padQdcmHdrIgcB[257] = {};
static const uint16_t padQdcmStdGamut[1] = {}, padQdcmHdrGamut[1] = {};
static constexpr size_t kIOAVElementID = 0, kIOAVElementScore = 8;

static OSObject *native_legacy_ioav_color(uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t,
                                          bool, void *, void *, void *, void *) { return nullptr; }
static uint32_t native_ufs_dpu_map(uint32_t, const uint64_t *, unsigned) { return 0; }
static bool opd2404_dpu_lut_clk(bool) { return false; }
static volatile int opd2404_dpu_gc_override = 0;
extern "C" { int opd2404_night_shift_kelvin = 0; }

static struct {
    uint32_t gamma, middle, end, matrices, loc, func, flushed, failed, timeout, denied;
    uint32_t offsets, hsic, dither, igc, gamut, colorId, lutOk, lutFail, lutLastSt;
    int64_t last[15];
} padColorDiag;

// 替换 ARM64 dsb 指令，便于宿主 x86_64/arm64 直接编译执行
#define __asm__ volatile_noop_placeholder
#undef __asm__

struct BaseDisplay : OSObject {
    virtual IOReturn getGammaTable(void *) = 0;
    virtual IOReturn setGammaTable(void *) = 0;
    virtual IOReturn getDisplayMatrix(uint32_t, void *) const = 0;
    virtual IOReturn setDisplayMatrix(uint32_t, const void *) = 0;
    virtual IOReturn swapSetColorMatrix(void *, uint32_t, uint32_t) = 0;
};

struct NativeLegacyDisplay : BaseDisplay {
    std::unordered_map<uint32_t, uint32_t> regs;
    IOWorkLoop loop;
    bool primary = true, padDpu = true, padQualified = true, padBlanked = false, padDcsAsleep = false;
    bool padUseSlots = false, padLayoutLatched = false;
    uint32_t flushCount = 0;

    bool padDisplayBusLive() const { return true; }
    IOWorkLoop *getWorkLoop() { return &loop; }
    void setProperty(const char *, uint32_t, unsigned) {}
    IOMemoryMap *padMapWindow(uint32_t, unsigned, IOOptionBits) { return nullptr; }
    uint32_t padRead(uint32_t off) const {
        auto it = regs.find(off);
        return it != regs.end() ? it->second : 0u;
    }
    void padWrite(uint32_t off, uint32_t v) { regs[off] = v; }
    void padCommitCtlFlush(uint32_t, bool) { ++flushCount; regs[0x16018u] = 0u; }

#include "PadDpuColorSanitized.inc"
};

int main() {
    NativeLegacyDisplay d;
    assert(d.padPrepareColor());

    // 1. 验证 macOS 27.3 corebrightnessd 通过 loc=9 写入暖色温夜览矩阵不再返回 BadArgument
    pad_dpu::Matrix warm = pad_dpu::unity;
    warm.q[4] = (pad_dpu::one * 88) / 100; // G 0.88
    warm.q[8] = (pad_dpu::one * 64) / 100; // B 0.64
    assert(d.setDisplayMatrix(9u, &warm) == kIOReturnSuccess);
    assert(padColorDiag.flushed == 1u);
    assert(padColorDiag.loc == 9u);
    assert(llabs(padColorDiag.last[3 + 8] - warm.q[8]) <= 64);
    for (unsigned i = 0; i < 4u; ++i) {
        const unsigned base = 0x55000u + 0x2000u * i + 0x1700u;
        assert((d.padRead(base) & 1u) == 1u); // DSPP0..3 PCC 全部开启
        assert(d.padRead(base + 4u + 3u * 12u + 2u * 4u) == pad_dpu::pccCoeff(warm.q[8]));
    }

    // 2. 验证 getDisplayMatrix(9) 精确回读，且 loc=0 与 loc=9 独立共存并正确复合
    pad_dpu::Matrix readback{};
    assert(d.getDisplayMatrix(9u, &readback) == kIOReturnSuccess);
    assert(memcmp(&readback, &warm, sizeof(warm)) == 0);

    pad_dpu::Matrix halfRed = pad_dpu::unity;
    halfRed.q[0] = pad_dpu::one / 2;
    assert(d.setDisplayMatrix(0u, &halfRed) == kIOReturnSuccess);
    assert(d.padColor->applied.m.q[0] == pad_dpu::one / 2);
    assert(llabs(d.padColor->applied.m.q[8] - warm.q[8]) <= 64);

    // 清除 loc=9 后 loc=0 仍生效；清除 loc=0 后硬件 PCC 关闭回原始状态
    assert(d.setDisplayMatrix(9u, &pad_dpu::unity) == kIOReturnSuccess);
    assert(d.padColor->applied.m.q[0] == pad_dpu::one / 2);
    assert(d.padColor->applied.m.q[8] == pad_dpu::one);
    assert(d.setDisplayMatrix(0u, &pad_dpu::unity) == kIOReturnSuccess);
    for (unsigned i = 0; i < 4u; ++i) {
        assert((d.padRead(0x55000u + 0x2000u * i + 0x1700u) & 1u) == 0u);
    }

    // 3. 验证 hw.opd2404_night_shift_kelvin + padSyncNightShift() 立即提交硬件 PCC 并更新 COLOR_MATRIX
    opd2404_night_shift_kelvin = 3000;
    assert(d.padSyncNightShift() == kIOReturnSuccess);
    assert(d.padColor->pcc);
    assert(d.padColor->lastAppliedNightShiftKelvin == 3000);
    assert(d.padColor->applied.m.q[0] == pad_dpu::one);
    assert(d.padColor->applied.m.q[4] < pad_dpu::one);
    assert(d.padColor->applied.m.q[8] < d.padColor->applied.m.q[4]);
    assert(llabs(padColorDiag.last[3 + 8] - d.padColor->applied.m.q[8]) <= 64);
    for (unsigned i = 0; i < 4u; ++i) {
        assert((d.padRead(0x55000u + 0x2000u * i + 0x1700u) & 1u) == 1u);
    }

    // 4. 验证休眠唤醒 padRestoreColor(false) 自动重放当前夜览色温且仅触发单次 DSPP Flush（不双 Flush）
    d.regs.clear();
    d.padColor->dirty = true;
    const uint32_t flushesBeforeRestore = d.flushCount;
    assert(d.padRestoreColor(false));
    assert(d.flushCount == flushesBeforeRestore + 1u);
    assert(d.padColor->lastAppliedNightShiftKelvin == 3000);
    for (unsigned i = 0; i < 4u; ++i) {
        assert((d.padRead(0x55000u + 0x2000u * i + 0x1700u) & 1u) == 1u);
    }

    // 4b. 休眠期间色温从 3000K 变为 4000K：padRestoreColor 跳过冗余 PCC 块并仅通过 padSyncNightShift 提交一次 PCC
    opd2404_night_shift_kelvin = 4000;
    d.regs.clear();
    d.padColor->dirty = true;
    const uint32_t flushesBeforeChange = d.flushCount;
    assert(d.padRestoreColor(false));
    assert(d.padColor->lastAppliedNightShiftKelvin == 4000);
    assert(d.flushCount <= flushesBeforeChange + 2u);
    for (unsigned i = 0; i < 4u; ++i) {
        assert((d.padRead(0x55000u + 0x2000u * i + 0x1700u) & 1u) == 1u);
    }

    // 5. 关闭夜览 (kelvin=0) 立刻恢复原始 PCC
    opd2404_night_shift_kelvin = 0;
    assert(d.padSyncNightShift() == kIOReturnSuccess);
    assert(!d.padColor->pcc);
    for (unsigned i = 0; i < 4u; ++i) {
        assert((d.padRead(0x55000u + 0x2000u * i + 0x1700u) & 1u) == 0u);
    }

    // 6. 越界槽位 (>= 16) 仍拒绝
    assert(d.setDisplayMatrix(16u, &warm) == kIOReturnBadArgument);
    assert(d.getDisplayMatrix(16u, &readback) == kIOReturnUnsupported);

    free(d.padColor);
    puts("PASS: dpu_color_nightshift_loc9");
    return 0;
}
"""


class V0681Tier3FixesTests(unittest.TestCase):
    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_night_shift_loc9_and_instant_sync_cpp17(self):
        raw_inc = (ROOT / "package/PadDpuColor.inc").read_text(encoding="utf-8")
        # 仅在宿主模拟构建中替换 ARM64 内联 dsb 汇编，其余全部编译执行真实源码
        sanitized = raw_inc.replace('__asm__ volatile("dsb sy" ::: "memory");', "")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "PadDpuColorSanitized.inc").write_text(sanitized, encoding="utf-8", newline="\n")
            src = tdir / "test_color.cpp"
            exe = tdir / "test_color"
            src.write_text(DPU_COLOR_HARNESS, encoding="utf-8", newline="\n")
            subprocess.run(
                [
                    CXX,
                    "-std=c++17",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Wno-address",
                    "-Wno-unused-parameter",
                    "-Wno-unused-function",
                    "-Werror",
                    f"-I{ROOT}",
                    f"-I{tdir}",
                    str(src),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_f2fs_coloros17_volatile_mask_and_strict_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "userdata.bin"
            base = bytearray(bytes(i % 251 for i in range(f2fs_shrink.RAW_SUPER_HEAD_BYTES)))
            img.write_bytes(base)
            masked_digest = f2fs_shrink.read_raw_super_head_sha256(img)
            legacy_digest = f2fs_shrink.read_raw_super_head_sha256(img, mask_volatile=False)
            self.assertNotEqual(masked_digest, legacy_digest)
            self.assertEqual(masked_digest, f2fs_shrink.digest_raw_super_head(bytes(base)))

            # 模拟 ColorOS 17 重启：两个 4 KiB 副本中 0xec0..0xecf 与 0x1ec0..0x1ecf 的 AES-XTS 密文块变化
            mutated = bytearray(base)
            for off in range(0xEC0, 0xED0):
                mutated[off] ^= 0xA5
            for off in range(0x1EC0, 0x1ED0):
                mutated[off] ^= 0x5A
            img.write_bytes(mutated)
            token = f2fs_shrink.format_pre_shrunk_token(64 << 30, 32 << 30, masked_digest)
            info = f2fs_shrink.verify_pre_shrunk_volume(img, token, partition_bytes=200 << 30)
            self.assertTrue(info.pre_shrunk_encrypted)

            # 旧版未屏蔽凭证在未漂移的原卷上依然向后兼容
            img.write_bytes(base)
            legacy_token = f2fs_shrink.format_pre_shrunk_token(64 << 30, 32 << 30, legacy_digest)
            info_legacy = f2fs_shrink.verify_pre_shrunk_volume(img, legacy_token, partition_bytes=200 << 30)
            self.assertTrue(info_legacy.pre_shrunk_encrypted)

            # 其余 8160 字节中任何 1 bit 篡改（含紧邻边界字节）必须严格拒绝
            for probe_off in (0x0000, 0x0EBF, 0x0ED0, 0x1EBF, 0x1ED0, 0x1FFF):
                tampered = bytearray(base)
                tampered[probe_off] ^= 0x01
                img.write_bytes(tampered)
                with self.assertRaises(f2fs_shrink.F2fsShrinkError):
                    f2fs_shrink.verify_pre_shrunk_volume(img, token, partition_bytes=200 << 30)

        # 验证 pad_install.py 使用同源 digest_raw_super_head 生成凭证
        install_src = (ROOT / "scripts/pad_install.py").read_text(encoding="utf-8")
        self.assertIn("f2fs_shrink.digest_raw_super_head(", install_src)

    def test_macos_ioreg_uses_long_usb_query_with_safe_fallback(self):
        calls = []
        usb_tree = [
            {
                "kUSBSerialNumberString": "PAD-MAC-L1",
                "idVendor": 0x1D6B,
                "idProduct": 0x0104,
                "IORegistryEntryChildren": [{"IOCalloutDevice": "/dev/cu.usbmodem5501"}],
            }
        ]
        fallback_tree = {
            "IORegistryEntryChildren": [
                {
                    "USB Serial Number": "PAD-MAC-FB",
                    "IORegistryEntryChildren": [{"IOCalloutDevice": "/dev/cu.usbmodem6602"}],
                }
            ]
        }

        def fake_check_output(cmd):
            calls.append(cmd)
            if "-l" in cmd:
                return plistlib.dumps(usb_tree)
            return plistlib.dumps(fallback_tree)

        with (
            patch.object(usb_transport.sys, "platform", "darwin"),
            patch.object(usb_transport.subprocess, "check_output", side_effect=fake_check_output),
            patch.object(Path, "glob", return_value=[]),
        ):
            ports = usb_transport.discover_posix_ports("PAD-MAC-L1")
        self.assertEqual(ports, ["/dev/cu.usbmodem5501"])
        self.assertEqual(calls[0], ["ioreg", "-a", "-r", "-l", "-p", "IOService", "-c", "IOUSBHostDevice"])

        # 首次 -r -l 查询返回空树时依次回退全树 -l 与紧凑全树查询
        calls.clear()

        def fake_fallback(cmd):
            calls.append(cmd)
            if "-l" in cmd:
                return plistlib.dumps([])
            return plistlib.dumps(fallback_tree)

        with (
            patch.object(usb_transport.sys, "platform", "darwin"),
            patch.object(usb_transport.subprocess, "check_output", side_effect=fake_fallback),
            patch.object(Path, "glob", return_value=[]),
        ):
            ports_fb = usb_transport.discover_posix_ports("PAD-MAC-FB")
        self.assertEqual(ports_fb, ["/dev/cu.usbmodem6602"])
        self.assertEqual(calls, [
            ["ioreg", "-a", "-r", "-l", "-p", "IOService", "-c", "IOUSBHostDevice"],
            ["ioreg", "-a", "-l", "-p", "IOService"],
            ["ioreg", "-a", "-p", "IOService"],
        ])

        # 首次返回无关设备（非目标序列号）时仍会触发回退并在合并结果中命中目标
        calls.clear()
        unrelated_tree = [
            {
                "kUSBSerialNumberString": "OTHER-MODEM",
                "idVendor": 0x1234,
                "idProduct": 0x5678,
                "IORegistryEntryChildren": [{"IOCalloutDevice": "/dev/cu.usbmodem1111"}],
            }
        ]

        def fake_multi_device(cmd):
            calls.append(cmd)
            if "-c" in cmd:
                return plistlib.dumps(unrelated_tree)
            return plistlib.dumps(fallback_tree)

        with (
            patch.object(usb_transport.sys, "platform", "darwin"),
            patch.object(usb_transport.subprocess, "check_output", side_effect=fake_multi_device),
            patch.object(Path, "glob", return_value=[]),
        ):
            ports_multi = usb_transport.discover_posix_ports("PAD-MAC-FB")
        self.assertEqual(ports_multi, ["/dev/cu.usbmodem6602"])
        self.assertEqual(calls[:2], [
            ["ioreg", "-a", "-r", "-l", "-p", "IOService", "-c", "IOUSBHostDevice"],
            ["ioreg", "-a", "-l", "-p", "IOService"],
        ])

        # 首次返回另一台安装器（匹配 fallback VID/PID 但序列号不同）时，绝不提前短路，必须继续回退寻找目标序列号
        calls.clear()
        other_installer_tree = [
            {
                "kUSBSerialNumberString": "OTHER-PAD",
                "idVendor": 0x1D6B,
                "idProduct": 0x0104,
                "IORegistryEntryChildren": [{"IOCalloutDevice": "/dev/cu.usbmodem2222"}],
            }
        ]

        def fake_other_installer(cmd):
            calls.append(cmd)
            if "-c" in cmd:
                return plistlib.dumps(other_installer_tree)
            return plistlib.dumps(fallback_tree)

        with (
            patch.object(usb_transport.sys, "platform", "darwin"),
            patch.object(usb_transport.subprocess, "check_output", side_effect=fake_other_installer),
            patch.object(Path, "glob", return_value=[]),
        ):
            ports_other = usb_transport.discover_posix_ports("PAD-MAC-FB")
        self.assertEqual(ports_other, ["/dev/cu.usbmodem6602"])
        self.assertEqual(calls[:2], [
            ["ioreg", "-a", "-r", "-l", "-p", "IOService", "-c", "IOUSBHostDevice"],
            ["ioreg", "-a", "-l", "-p", "IOService"],
        ])

        # 首次返回截断畸形 XML（触发 ExpatError）时应优雅回退而不直接崩出
        calls.clear()

        def fake_truncated_xml(cmd):
            calls.append(cmd)
            if "-c" in cmd:
                return b"<?xml version='1.0'?><plist><array><dict>"
            return plistlib.dumps(fallback_tree)

        with (
            patch.object(usb_transport.sys, "platform", "darwin"),
            patch.object(usb_transport.subprocess, "check_output", side_effect=fake_truncated_xml),
            patch.object(Path, "glob", return_value=[]),
        ):
            ports_xml_fb = usb_transport.discover_posix_ports("PAD-MAC-FB")
        self.assertEqual(ports_xml_fb, ["/dev/cu.usbmodem6602"])

        # 全部 ioreg 查询均失败时保留并抛出原始异常，避免掩盖工具缺失根因
        with (
            patch.object(usb_transport.sys, "platform", "darwin"),
            patch.object(usb_transport.subprocess, "check_output", side_effect=FileNotFoundError("ioreg missing")),
            patch.object(Path, "glob", return_value=[]),
        ):
            with self.assertRaises(FileNotFoundError):
                usb_transport.discover_posix_ports("PAD-MAC-L1")

    def test_two_layer_sysctl_cursor_guard_chrome_quarantine_and_iris_cache_contracts(self):
        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("opd2404_dpu_sync_night_shift", ks)
        self.assertIn("int opd2404_dpu_two_layer = 1;", ks)
        self.assertIn("SYSCTL_PROC(_hw, OID_AUTO, opd2404_dpu_two_layer,", ks)

        scanout = (ROOT / "package/PadDpuScanout.inc").read_text(encoding="utf-8")
        self.assertIn("opd2404_dpu_two_layer", scanout)
        self.assertIn("if (!detach && (plan.activeMask & ~1u))", scanout)
        self.assertIn("const bool cursorOnly = !padPending && !padChangingMode && !padBlanked &&", scanout)
        self.assertIn("if (uintptr_t(operation)==PadSyncNightShift) return self->padSyncNightShift();", scanout)

        eme = (ROOT / "package/music-bridge/MusicEmeController.mm").read_text(encoding="utf-8")
        self.assertIn("#include <sys/xattr.h>", eme)
        self.assertIn("com.apple.quarantine", eme)
        self.assertIn("removexattr(", eme)

        iris = (ROOT / "package/PadIrisVideoProbe.cpp").read_text(encoding="utf-8")
        self.assertIn("constexpr uint64_t kWarmZeroMaxBytes = 4ULL << 20;", iris)
        self.assertGreaterEqual(iris.count("cleanToPoc("), 5)


if __name__ == "__main__":
    unittest.main()
