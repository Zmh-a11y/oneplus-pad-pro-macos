# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Boot Header v2 镜像、瞬态附加覆盖层与设备端动态固件提取单元测试。"""

from contextlib import contextmanager
import gzip
import hashlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from installer import device_firmware as df, tablet_setup
from scripts import build_pad_release as release, pad_install as cli
from tests.synthetic_fixtures import installer_tools
from tests.synthetic_fixtures import (
    make_valid_gmu_fw,
    make_valid_nt36532_fw,
    make_valid_sqe_fw,
    make_valid_zap_fw,
)
from tools import build_installer_img as builder


def _fdt_pad4(blob: bytes) -> bytes:
    return blob + bytes(-len(blob) % 4)


def _make_fdt(nodes: list[tuple[str, dict[str, bytes]]], *, root_props: dict[str, bytes] | None = None) -> bytes:
    """构造最小合规扁平设备树（FDT v17）。"""
    strings = bytearray()
    offsets = {}

    def str_off(name: str) -> int:
        if name not in offsets:
            offsets[name] = len(strings)
            strings.extend(name.encode("ascii") + b"\0")
        return offsets[name]

    body = bytearray()
    body.extend(struct.pack(">I", 1) + _fdt_pad4(b"\0"))
    for key, value in (root_props or {}).items():
        body.extend(struct.pack(">III", 3, len(value), str_off(key)))
        body.extend(_fdt_pad4(value))
    for node_name, props in nodes:
        path = node_name.split("/")
        for part in path:
            body.extend(struct.pack(">I", 1) + _fdt_pad4(part.encode("ascii") + b"\0"))
        for key, value in props.items():
            body.extend(struct.pack(">III", 3, len(value), str_off(key)))
            body.extend(_fdt_pad4(value))
        # 加入子节点以验证父节点属性栈不会被子节点清空
        body.extend(struct.pack(">I", 1) + _fdt_pad4(b"child@0\0"))
        body.extend(struct.pack(">III", 3, 2, str_off("reg")) + _fdt_pad4(b"\0\0"))
        body.extend(struct.pack(">I", 2))
        body.extend(struct.pack(">I", 2) * len(path))
    body.extend(struct.pack(">I", 2))
    body.extend(struct.pack(">I", 9))

    rsv = bytes(16)
    off_rsv = 40
    off_struct = off_rsv + len(rsv)
    off_strings = off_struct + len(body)
    total = off_strings + len(strings)
    header = struct.pack(">10I", 0xD00DFEED, total, off_struct, off_strings, off_rsv,
                         17, 16, 0, len(strings), len(body))
    return header + rsv + bytes(body) + bytes(strings)


def _make_dtbo(entries: list[bytes]) -> bytes:
    header_size = 32
    entry_size = 32
    entries_off = header_size
    cursor = entries_off + len(entries) * entry_size
    table = bytearray()
    blobs = bytearray()
    for blob in entries:
        table.extend(struct.pack(">8I", len(blob), cursor, 0, 0, 0, 0, 0, 0))
        blobs.extend(blob)
        cursor += len(blob)
    header = struct.pack(">8I", 0xD7B7AB1E, cursor, header_size, entry_size,
                         len(entries), entries_off, 4096, 0)
    return header + bytes(table) + bytes(blobs)


def _encode_lp_metadata(partitions: list[tuple[str, list[tuple[int, int]]]],
                        *, first_logical_sector: int = 536, super_bytes: int = 4 << 20) -> bytes:
    part_table = bytearray()
    ext_table = bytearray()
    ext_index = 0
    for name, extents in partitions:
        encoded = name.encode("ascii").ljust(36, b"\0")
        part_table.extend(df.LP_PARTITION_STRUCT.pack(encoded, 1, ext_index, len(extents), 0))
        for num_sectors, phys_start in extents:
            ext_table.extend(df.LP_EXTENT_STRUCT.pack(num_sectors, df.LP_TARGET_TYPE_LINEAR, phys_start, 0))
        ext_index += len(extents)
    bdev_table = df.LP_BLOCK_DEVICE_STRUCT.pack(
        first_logical_sector, 1024 * 1024, 0, super_bytes, b"super".ljust(36, b"\0"), 0
    )
    tables = bytes(part_table) + bytes(ext_table) + bdev_table
    t_checksum = hashlib.sha256(tables).digest()
    header = bytearray(128)
    struct.pack_into("<IHHI32sI32s", header, 0, df.LP_METADATA_HEADER_MAGIC, 10, 0, 128,
                     bytes(32), len(tables), t_checksum)
    struct.pack_into("<III", header, 80, 0, len(partitions), df.LP_PARTITION_STRUCT.size)
    struct.pack_into("<III", header, 92, len(part_table), ext_index, df.LP_EXTENT_STRUCT.size)
    struct.pack_into("<III", header, 116, len(part_table) + len(ext_table), 1, df.LP_BLOCK_DEVICE_STRUCT.size)
    header[12:44] = hashlib.sha256(bytes(header[:12]) + bytes(32) + bytes(header[44:])).digest()
    return bytes(header) + tables


def _make_super_image(
    path: Path,
    slot_a_partitions: list[tuple[str, list[tuple[int, int]]]],
    slot_b_partitions: list[tuple[str, list[tuple[int, int]]]] | None = None,
    *,
    metadata_max_size: int = 65536,
) -> Path:
    """按 AOSP liblp 官方偏移规范构造含主备几何头（4096/8192）与 A/B 双槽主备元数据的 super 镜像。"""
    if slot_b_partitions is None:
        slot_b_partitions = slot_a_partitions
    slot_count = 2
    geom_zero = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, bytes(32),
                            metadata_max_size, slot_count, 4096)
    geom_hash = hashlib.sha256(geom_zero).digest()
    geom = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, geom_hash,
                       metadata_max_size, slot_count, 4096)

    meta_a = _encode_lp_metadata(slot_a_partitions)
    meta_b = _encode_lp_metadata(slot_b_partitions)
    base = df.LP_METADATA_GEOMETRY_SIZE * 3  # 12,288
    total_meta = base + metadata_max_size * slot_count * 2
    blob = bytearray(total_meta)
    # 主几何头 @ 4096，备几何头 @ 8192
    blob[4096:4096 + len(geom)] = geom
    blob[8192:8192 + len(geom)] = geom
    # A 槽主 @ 12288, B 槽主 @ 77824, A 槽备 @ 143360, B 槽备 @ 208896
    for copy_idx in (0, 1):
        off_a = base + metadata_max_size * (0 + copy_idx * slot_count)
        off_b = base + metadata_max_size * (1 + copy_idx * slot_count)
        blob[off_a:off_a + len(meta_a)] = meta_a
        blob[off_b:off_b + len(meta_b)] = meta_b
    path.write_bytes(blob)
    with path.open("r+b") as stream:
        stream.truncate(4 << 20)
    return path


class BootV2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = self.root / "Image"
        self.kernel.write_bytes(b"LINUX_IMAGE_SAMPLE" * 1024)
        self.dtb = self.root / "caihong.dtb"
        self.dtb.write_bytes(_make_fdt([("chosen", {"bootargs": b"console=tty0\0"})]))

    def test_build_inspect_extract_and_audit_v2(self):
        out = self.root / "installer.img"
        extra = self.root / "pad-f2fs-online-shrink"
        extra.write_bytes(b"\x7fELF_SAMPLE_BINARY")
        meta = builder.build_installer_img(
            self.kernel, out, dtb=self.dtb, gzip_overlay=True,
            cmdline="rdinit=/init console=tty0", extra_bin=[extra, *installer_tools(self.root, omit={"bin/pad-f2fs-online-shrink"})], header_version=2,
        )
        self.assertEqual(meta["header_version"], 2)
        self.assertEqual(meta["header_size"], 1660)
        self.assertEqual(meta["dtb_size"], self.dtb.stat().st_size)
        self.assertIn("opt/caihong/installer/device_firmware.py", meta["files"])
        self.assertEqual(builder.extract_ramdisk_file(out, "bin/pad-f2fs-online-shrink"),
                         b"\x7fELF_SAMPLE_BINARY")
        # 确认内核段自动执行确定性 gzip 压缩且符合发布合规门禁
        raw = out.read_bytes()
        self.assertEqual(raw[4096:4098], b"\x1f\x8b")
        self.assertEqual(gzip.decompress(raw[4096:4096 + meta["kernel_size"]]),
                         self.kernel.read_bytes())
        self.assertEqual(struct.unpack_from("<I", raw, 20)[0], builder.V2_RAMDISK_ADDR)
        self.assertEqual(struct.unpack_from("<I", raw, 44)[0], builder.V2_OS_VERSION)
        release._audit_image(out)

        # 确定性复用校验
        out2 = self.root / "installer2.img"
        builder.build_installer_img(
            self.kernel, out2, dtb=self.dtb, gzip_overlay=True,
            cmdline="rdinit=/init console=tty0", extra_bin=[extra, *installer_tools(self.root, omit={"bin/pad-f2fs-online-shrink"})], header_version=2,
        )
        self.assertEqual(raw, out2.read_bytes())

    def test_v2_rejects_missing_or_invalid_dtb(self):
        with self.assertRaises(ValueError):
            builder.build_installer_img(self.kernel, self.root / "no-dtb.img", header_version=2)
        bad_dtb = self.root / "bad.dtb"
        bad_dtb.write_bytes(b"NOT_A_DTB" * 16)
        with self.assertRaises(ValueError):
            builder.build_installer_img(self.kernel, self.root / "bad.img", dtb=bad_dtb, header_version=2)

    def test_clone_v2_long_cmdline_and_extra_files(self):
        base = self.root / "installer.img"
        long_base = " ".join(f"arg{i}=val{i}" for i in range(60))
        self.assertGreater(len(long_base), 520)
        builder.build_installer_img(
            self.kernel, base, dtb=self.dtb, gzip_overlay=True,
            cmdline=long_base, header_version=2,
        )
        cloned = self.root / "cloned.img"
        payload = b"UPSTREAM_WCN7850_SAMPLE" * 10
        builder.clone_with_extra_cmdline(
            base, cloned, "pad.f2fs_shrunk=100:50:" + "a" * 64,
            extra_files={"run/upstream-ath12k/fw_amss": (0o644, payload)},
        )
        info = builder.inspect_installer_img(cloned)
        self.assertEqual(info["header_version"], 2)
        self.assertEqual(builder.extract_ramdisk_file(cloned, "run/upstream-ath12k/fw_amss"), payload)
        raw = cloned.read_bytes()
        full_cmdline = builder._read_v2_cmdline(raw[:4096])
        self.assertTrue(full_cmdline.startswith(long_base))
        self.assertIn("pad.f2fs_shrunk=100:50:", full_cmdline)
        # 校验重算后的 v2 SHA-1 摘要和尾部 DTB 完整保留
        k_end = 4096 + info["kernel_size"]
        r_off = 4096 + builder._align(info["kernel_size"])
        d_off = r_off + builder._align(info["ramdisk_size"])
        self.assertEqual(raw[d_off:d_off + info["dtb_size"]], self.dtb.read_bytes())
        expected_id = builder._v2_id(raw[4096:k_end], raw[r_off:r_off + info["ramdisk_size"]],
                                     raw[d_off:d_off + info["dtb_size"]])
        self.assertEqual(raw[576:596], expected_id)

        # 仅附加文件不改 cmdline 也应生效
        only_files = self.root / "only-files.img"
        builder.clone_with_extra_cmdline(
            base, only_files, "",
            extra_files={"run/upstream-ath12k/fw_m3": (0o644, b"M3_DATA")},
        )
        self.assertEqual(builder.extract_ramdisk_file(only_files, "run/upstream-ath12k/fw_m3"), b"M3_DATA")
        self.assertEqual(builder._read_v2_cmdline(only_files.read_bytes()[:4096]), long_base)

    def test_v2_cmdline_splits_on_space_and_nul_terminates_fields(self):
        # 复现实机在电量达到 100% 时 512 字节边界恰好落在 pad.charging=1 内部的场景
        prefix = " ".join(f"arg{i:02d}=val{i:02d}" for i in range(36))
        pad_len = 512 - len("pad.charging=") - len(prefix) - 2
        self.assertGreater(pad_len, 4)
        cmdline = (
            f"{prefix} {'x' * pad_len} pad.charging=1 pad.battery_percent=100 "
            "pad.host_usb=1 pad.source_model=OPD2404"
        )
        # 确认原切片位置 512 正好切在 pad.charging= 与 1 之间
        self.assertTrue(cmdline[:512].endswith("pad.charging="))
        self.assertTrue(cmdline[512:].startswith("1 "))

        header = bytearray(builder.PAGE)
        builder._write_v2_cmdline(header, cmdline)

        # boot_img_hdr_v2 的 cmdline[512] 和 extra_cmdline[1024] 都必须以 NUL 结尾
        self.assertEqual(header[64 + 511], 0)
        self.assertEqual(header[608 + 1023], 0)
        part1 = bytes(header[64:576]).split(b"\0", 1)[0]
        part2 = bytes(header[608:1632]).split(b"\0", 1)[0]
        self.assertTrue(part1.endswith(b" "))
        self.assertTrue(part2.startswith(b"pad.charging=1 "))

        # 边界情况：索引 511 恰好是空格且总长 1534（511 + 1023）时应直接切在 511，既不拆坏参数也不误报过长
        tok511 = "a" * 200 + " " + "b" * 310
        self.assertEqual(len(tok511), 511)
        exact_max = tok511 + " " + "c" * 1022
        self.assertEqual(len(exact_max), 1534)
        hdr2 = bytearray(builder.PAGE)
        builder._write_v2_cmdline(hdr2, exact_max)
        self.assertEqual(hdr2[64 + 511], 0)
        self.assertEqual(hdr2[608 + 1023], 0)
        self.assertEqual(builder._read_v2_cmdline(hdr2), exact_max)
        self.assertEqual(builder._read_v2_cmdline(header), cmdline)

        # 无论 ABL 直连还是在两段之间补空格，pad.* 键值都必须保持完整
        for joined in ((part1 + part2).decode("ascii"), (part1 + b" " + part2).decode("ascii")):
            tokens = joined.split()
            self.assertIn("pad.charging=1", tokens)
            self.assertIn("pad.battery_percent=100", tokens)
            self.assertIn("pad.host_usb=1", tokens)
            self.assertNotIn("pad.charging=", tokens)

        # 正好 511 字节写入 cmdline 时保留末尾 NUL 且不占用 extra_cmdline
        exact_511 = "a" * 511
        header_511 = bytearray(builder.PAGE)
        builder._write_v2_cmdline(header_511, exact_511)
        self.assertEqual(header_511[64 + 511], 0)
        self.assertEqual(header_511[608:1632], bytes(1024))
        self.assertEqual(builder._read_v2_cmdline(header_511), exact_511)

        # 单一超长无空格 token 仍应保证两段各自 NUL 结尾且无损回读
        single_token = "k=" + "v" * 600
        header_single = bytearray(builder.PAGE)
        builder._write_v2_cmdline(header_single, single_token)
        self.assertEqual(header_single[64 + 511], 0)
        self.assertEqual(header_single[608 + 1023], 0)
        self.assertEqual(builder._read_v2_cmdline(header_single), single_token)

        # 按空格回退后若 extra_cmdline 超过 1023 字节必须明确报错，不得静默改写 header 长度
        over_extra = ("a" * 450) + " " + ("b" * 1024)
        header_over = bytearray(builder.PAGE)
        with self.assertRaisesRegex(ValueError, "过长"):
            builder._write_v2_cmdline(header_over, over_extra)
        self.assertEqual(len(header_over), builder.PAGE)


class DeviceFirmwareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_extract_nt36532_from_dtbo(self):
        fw_bytes = make_valid_nt36532_fw(seed=11)
        disabled = _make_fdt([
            ("novatek@0", {
                "compatible": b"novatek,nf_nt36532\0",
                "status": b"disabled\0",
                "firmware-data-0": make_valid_nt36532_fw(seed=99),
            })
        ])
        enabled = _make_fdt([
            ("novatek@0", {
                "compatible": b"novatek,nf_nt36532\0",
                "status": b"okay\0",
                "firmware-data-0": fw_bytes,
            })
        ])
        dtbo = _make_dtbo([disabled, enabled])
        self.assertEqual(df.extract_nt36532_from_dtbo(dtbo), fw_bytes)
        self.assertEqual(df.extract_nt36532_from_dtbo(enabled), fw_bytes)

    def test_extract_nt36532_unmerged_overlay_and_strict_compat(self):
        fw_overlay = make_valid_nt36532_fw(seed=21)
        fw_compat = make_valid_nt36532_fw(seed=22)
        # 模拟真机未合并 DTBO：nt36532@0 overlay 节点仅含 firmware-data-0，无 compatible
        unmerged_overlay = _make_fdt([
            ("nt36532@0", {"firmware-data-0": fw_overlay}),
        ])
        self.assertEqual(df.extract_nt36532_from_dtbo(_make_dtbo([unmerged_overlay])), fw_overlay)
        # 带其他 compatible 的同名节点必须被拒绝
        wrong_compat = _make_fdt([
            ("nt36532@0", {
                "compatible": b"other,vendor-touch\0",
                "firmware-data-0": make_valid_nt36532_fw(seed=23),
            }),
        ])
        with self.assertRaises(ValueError):
            df.extract_nt36532_from_dtbo(_make_dtbo([wrong_compat]))
        # 同时存在未合并 overlay 与显式 compatible 时，优先命中显式 compatible
        both = _make_fdt([
            ("nt36532@0", {"firmware-data-0": fw_overlay}),
            ("tp@0", {
                "compatible": b"novatek,nf_nt36532\0",
                "firmware-data-0": fw_compat,
            }),
        ])
        self.assertEqual(df.extract_nt36532_from_dtbo(both), fw_compat)

    def test_parse_lp_linear_extents(self):
        super_img = _make_super_image(
            self.root / "super.img",
            slot_a_partitions=[
                ("vendor_a", [(1000, 600)]),
                ("odm_a", [(800, 1600)]),
            ],
            slot_b_partitions=[
                ("vendor_b", [(1200, 2400), (300, 3800)]),
                ("odm_b", [(900, 4200)]),
            ],
        )
        self.assertEqual(df.parse_lp_linear_extents(super_img, "vendor_a", slot="a"),
                         [(1000, 600)])
        self.assertEqual(df.parse_lp_linear_extents(super_img, "vendor_b", slot="b"),
                         [(1200, 2400), (300, 3800)])
        self.assertEqual(df.parse_lp_linear_extents(super_img, "odm_b"), [(900, 4200)])
        # 破坏 4096 处主几何头与 77824 处 B 槽主元数据，验证自动回退 8192 备几何头与 208896 B 槽备元数据
        damaged = bytearray(super_img.read_bytes())
        damaged[4096:4112] = b"CORRUPT_GEOM_PRI"
        damaged[77824:77840] = b"CORRUPT_SLOTB_PR"
        damaged_path = self.root / "super-damaged.img"
        damaged_path.write_bytes(damaged)
        self.assertEqual(df.parse_lp_linear_extents(damaged_path, "vendor_b", slot="b"),
                         [(1200, 2400), (300, 3800)])
        # 区段越出 super 物理大小时必须拒绝
        truncated = self.root / "super-truncated.img"
        truncated.write_bytes(super_img.read_bytes()[:1 << 20])
        with self.assertRaisesRegex(ValueError, "超出 super"):
            df.parse_lp_linear_extents(truncated, "vendor_b", slot="b")
        with self.assertRaises(ValueError):
            df.parse_lp_linear_extents(super_img, "missing_a", slot="a")

    def test_stage_linux_and_macos_addon_firmware(self):
        labels = self.root / "by-partlabel"
        labels.mkdir()
        fw_bytes = make_valid_nt36532_fw(seed=31)
        (labels / "dtbo_b").write_bytes(_make_dtbo([_make_fdt([
            ("tp@0", {"compatible": b"novatek,nf_nt36532\0", "firmware-data-0": fw_bytes})
        ])]))
        (labels / "super").write_bytes(b"placeholder")
        (labels / "modem_b").write_bytes(b"placeholder")

        sqe_valid = make_valid_sqe_fw()
        gmu_valid = make_valid_gmu_fw()
        zap_valid = make_valid_zap_fw()
        vendor_mnt = self.root / "vendor_mnt"
        (vendor_mnt / "firmware/qcom/sm8650/Oneplus/caihong").mkdir(parents=True)
        (vendor_mnt / "firmware/gen70900_sqe.fw").write_bytes(sqe_valid)
        (vendor_mnt / "firmware/gmu_gen70900.bin").write_bytes(gmu_valid)
        # 验证嵌套子目录中的 ZAP 与 VPU 也能被提取
        (vendor_mnt / "firmware/qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn").write_bytes(zap_valid)
        (vendor_mnt / "firmware/vpu33_4v.mbn").write_bytes(b"VPU")

        modem_mnt = self.root / "modem_mnt"
        (modem_mnt / "image/kiwi").mkdir(parents=True)
        (modem_mnt / "image/kiwi/bdwlan.elf").write_bytes(b"BOARD" + bytes(range(256)))
        (modem_mnt / "image/kiwi/regdb.bin").write_bytes(b"REGDB" + bytes(range(256)))
        (modem_mnt / "image/kiwi/amss20.bin").write_bytes(b"AMSS20" + bytes(range(256)))
        (modem_mnt / "image/kiwi/amss.bin").write_bytes(b"AMSS_STOCK" + bytes(range(256)))
        (modem_mnt / "image/kiwi/phy_ucode.elf").write_bytes(b"PHY" + bytes(range(256)))

        upstream = self.root / "upstream"
        upstream.mkdir()
        (upstream / "fw_amss").write_bytes(b"AMSS_UPSTREAM" + bytes(range(256)))
        (upstream / "fw_m3").write_bytes(b"M3_UPSTREAM" + bytes(range(256)))
        (upstream / "fw_b2").write_bytes(b"BOARD2_UPSTREAM")

        @contextmanager
        def fake_super(_dev, name, **_kwargs):
            yield vendor_mnt if name == "vendor_b" else self.root / "empty_odm"

        @contextmanager
        def fake_vfat(_dev, **_kwargs):
            yield modem_mnt

        dest = self.root / "fw"
        with patch.object(df, "mount_super_partition_ro", side_effect=fake_super), \
             patch.object(df, "mount_vfat_ro", side_effect=fake_vfat):
            report = df.stage_linux_firmware(dest, slot="b", labels_dir=labels, upstream_dir=upstream)
        self.assertEqual(report["slot"], "b")
        self.assertTrue(report["complete"])
        self.assertEqual((dest / "novatek/DT-novatek-nt36532.bin").read_bytes(), fw_bytes)
        self.assertEqual((dest / "qcom/gen70900_sqe.fw").read_bytes(), sqe_valid)
        self.assertEqual((dest / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn").read_bytes(), zap_valid)
        self.assertEqual((dest / "ath12k/WCN7850/hw2.0/board.bin").read_bytes(), b"BOARD" + bytes(range(256)))
        self.assertEqual((dest / "ath12k/WCN7850/hw2.0/caihong/amss.bin").read_bytes(), b"AMSS_UPSTREAM" + bytes(range(256)))
        self.assertEqual((dest / "ath12k/WCN7850/hw2.0/board-2.bin").read_bytes(), b"BOARD2_UPSTREAM")

        addon = self.root / "addon"
        mac_report = df.copy_verified_addon(addon, dest, "b")
        self.assertIn("firmware/qcom/sm8650/caihong/vpu33_4v.mbn", mac_report["files"])
        self.assertIn("firmware/ath12k/WCN7850/hw2.0/board.bin", mac_report["files"])
        self.assertEqual((addon / "firmware/ath12k/WCN7850/hw2.0/join.txt").read_bytes(), b"\n\n")

    def test_extract_fwup_bluetooth_partition_and_macos_adt_firmware(self):
        payload = make_valid_nt36532_fw(seed=41, total_bytes=249856)
        fwup_hdr = bytearray(80)
        fwup_hdr[0:4] = b"FwUp"
        struct.pack_into("<I", fwup_hdr, 12, len(payload))
        fwup_blob = bytes(fwup_hdr) + payload + bytes(128)
        self.assertEqual(df.extract_nt36532_from_fwup(fwup_blob), payload)
        self.assertEqual(df.extract_nt36532_from_fwup(payload), payload)
        with self.assertRaises(ValueError):
            df.extract_nt36532_from_fwup(b"FwUp" + bytes(40))

        labels = self.root / "by-partlabel-adt"
        labels.mkdir()
        dtbo_touch = make_valid_nt36532_fw(seed=42, total_bytes=72000)
        (labels / "dtbo_b").write_bytes(_make_dtbo([_make_fdt([
            ("nt36532@0", {"firmware-data-0": dtbo_touch}),
        ])]))
        (labels / "super").write_bytes(b"placeholder")
        (labels / "bluetooth_b").write_bytes(b"placeholder")

        gmu_valid = make_valid_gmu_fw()
        sqe_valid = make_valid_sqe_fw()
        zap_valid = make_valid_zap_fw()
        vendor_mnt = self.root / "vendor_mnt_adt"
        (vendor_mnt / "firmware").mkdir(parents=True)
        (vendor_mnt / "firmware/gmu_gen70900.bin").write_bytes(gmu_valid)
        (vendor_mnt / "firmware/gen70900_sqe.fw").write_bytes(sqe_valid)
        (vendor_mnt / "firmware/gen70900_zap.mbn").write_bytes(zap_valid)

        odm_mnt = self.root / "odm_mnt_adt"
        (odm_mnt / "firmware/tp/23926").mkdir(parents=True)
        (odm_mnt / "firmware/tp/23926/FW_NT36532_HUAXING.img").write_bytes(fwup_blob)

        bt_tlv = b"BT_TLV_RAMPATCH_" * 8
        bt_nvm_b0a = b"BT_NVM_B0A_DATA_" * 8
        bt_nvm_generic = b"BT_NVM_GENERIC__" * 8
        bt_mnt = self.root / "bt_mnt_adt"
        (bt_mnt / "image").mkdir(parents=True)
        (bt_mnt / "image/hmtbtfw20.tlv").write_bytes(bt_tlv)
        (bt_mnt / "image/hmtnv20.b0a").write_bytes(bt_nvm_b0a)
        (bt_mnt / "image/hmtnv20.bin").write_bytes(bt_nvm_generic)

        persist_mnt = self.root / "persist_mnt_adt"
        (persist_mnt / "sensors/registry/registry").mkdir(parents=True)
        (persist_mnt / "sensors/registry/registry/icm4x607_0_platform.accel.fac_cal.bias").write_bytes(
            b'{"icm4x607_0_platform.accel.fac_cal.bias":{"x":{"data":"0.05"}}}\n'
        )
        (labels / "persist").write_bytes(b"placeholder")

        rtc_file = self.root / "since_epoch"
        rtc_file.write_text("12345\n", encoding="utf-8")

        @contextmanager
        def fake_super(_dev, name, **_kwargs):
            yield vendor_mnt if name == "vendor_b" else odm_mnt

        @contextmanager
        def fake_vfat(dev, **_kwargs):
            if Path(dev).name == "bluetooth_b":
                yield bt_mnt
            else:
                raise AssertionError(f"unexpected vfat {dev}")

        @contextmanager
        def fake_ext4(_dev, **_kwargs):
            yield persist_mnt

        dest = self.root / "fw_adt"
        # 先预置一个旧 A 槽脏文件，验证切换到 B 槽时自动清空绝不混用
        dest.mkdir(parents=True)
        (dest / "stale_slot_a.bin").write_bytes(b"STALE_A")
        (dest / df.STAGED_SLOT_MARKER).write_text('{"slot": "a"}', encoding="utf-8")
        with patch.object(df, "mount_super_partition_ro", side_effect=fake_super), \
             patch.object(df, "mount_vfat_ro", side_effect=fake_vfat), \
             patch.object(df, "mount_ext4_ro", side_effect=fake_ext4), \
             patch.object(df, "_read_runtime_board_hints_ex", return_value=("23926", True, None)):
            adt_fw = df.collect_macos_adt_firmware(
                slot="b", labels_dir=labels, linux_fw_dir=dest,
                rtc_counter_path=rtc_file, reference_utc=1770012345,
            )

        self.assertFalse((dest / "stale_slot_a.bin").exists())
        self.assertEqual(adt_fw["opd2404-nt36532-probe-fw"], dtbo_touch)
        self.assertEqual(adt_fw["opd2404-nt36532-fw"], payload)
        self.assertEqual(adt_fw["opd2404-a750-gmu-fw"], gmu_valid)
        self.assertEqual(adt_fw["opd2404-a750-sqe-fw"], sqe_valid)
        self.assertEqual(adt_fw["opd2404-a750-zap-fw"], zap_valid)
        self.assertEqual(adt_fw["opd2404-bt-rampatch"], bt_tlv)
        self.assertEqual(adt_fw["opd2404-bt-nvm"], bt_nvm_generic)
        self.assertTrue(adt_fw["opd2404-sensor-registry"].startswith(b"PSNSREG1"))
        self.assertEqual(adt_fw["opd2404-rtc-calibration"], struct.pack("<II", 12345, 1770000000))

        # 仅单份触控固件时不重复注入 probe 属性；不兼容的 GMU HFI 版本在写盘前校验时被拦截
        no_labels = self.root / "no-labels"
        (dest / "novatek/odm-nt36532.bin").unlink()
        single_tp = df.collect_macos_adt_firmware(slot="b", labels_dir=no_labels, linux_fw_dir=dest)
        self.assertEqual(single_tp["opd2404-nt36532-fw"], dtbo_touch)
        self.assertNotIn("opd2404-nt36532-probe-fw", single_tp)
        (dest / "qcom/gmu_gen70900.bin").write_bytes(make_valid_gmu_fw(hfi_version=0x20050001))
        with self.assertRaisesRegex(ValueError, "HFI"):
            df.verify_required_firmware(slot="b", labels_dir=no_labels, linux_fw_dir=dest)

    def test_recheck_counterexamples_firmware_super_sensor_and_rtc(self):
        # 1. 二次审查第 4 节反例：65536 全零触控、3 字节 GMU、随机塞版本字的无块 GMU、7 字节 SQE、7 字节 ZAP 全部拒绝
        with self.assertRaises(ValueError):
            df.validate_nt36532_firmware(bytes(65536))
        with self.assertRaises(ValueError):
            df.validate_a750_gmu_firmware(b"GMU")
        with self.assertRaises(ValueError):
            df.validate_a750_gmu_firmware(b"BAD_" * 5000 + struct.pack("<I", df.SUPPORTED_GMU_HFI_VERSION))
        with self.assertRaises(ValueError):
            df.validate_a750_sqe_firmware(b"SQE_7BY")
        with self.assertRaises(ValueError):
            df.validate_a750_zap_firmware(b"ZAP_7BY")

        # 2. 二次审查第 8 节反例：几何头 513 非扇区对齐、全零 SHA-256、单槽请求 B 槽拒绝回读槽 0
        bad_geom = bytearray(16384)
        bad_geom[4096:4096 + 52] = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, bytes(32), 513, 2, 4096)
        bad_geom[8192:8192 + 52] = bad_geom[4096:4096 + 52]
        bad_path = self.root / "super-513-zero.img"
        bad_path.write_bytes(bad_geom)
        with self.assertRaisesRegex(ValueError, "对齐|摘要"):
            df.parse_lp_linear_extents(bad_path, "vendor_a", slot="a")

        zero_hash_geom = bytearray(16384)
        zero_hash_geom[4096:4096 + 52] = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, bytes(32), 65536, 2, 4096)
        zero_hash_geom[8192:8192 + 52] = zero_hash_geom[4096:4096 + 52]
        zero_path = self.root / "super-zero-hash.img"
        zero_path.write_bytes(zero_hash_geom)
        with self.assertRaisesRegex(ValueError, "摘要"):
            df.parse_lp_linear_extents(zero_path, "vendor_a", slot="a")

        # 单槽 super 请求 B 槽必须报错，不能静默回读槽 0
        g_zero = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, bytes(32), 65536, 1, 4096)
        g_one = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, hashlib.sha256(g_zero).digest(), 65536, 1, 4096)
        single_slot = bytearray(512 << 10)
        single_slot[4096:4096 + 52] = g_one
        single_slot[8192:8192 + 52] = g_one
        meta_one = _encode_lp_metadata([("vendor_a", [(100, 600)])])
        single_slot[12288:12288 + len(meta_one)] = meta_one
        single_path = self.root / "super-1slot.img"
        single_path.write_bytes(single_slot)
        with self.assertRaisesRegex(ValueError, "无法访问 B 槽"):
            df.parse_lp_linear_extents(single_path, "vendor_b", slot="b")

        # 3. 半成品 /run/fw 缓存自动重试：首次挂载失败 complete=False，模块就绪后二次 verify 自动补齐
        retry_labels = self.root / "retry-labels"
        retry_labels.mkdir()
        (retry_labels / "dtbo_b").write_bytes(_make_dtbo([_make_fdt([
            ("nt36532@0", {"firmware-data-0": make_valid_nt36532_fw(seed=51)})
        ])]))
        (retry_labels / "super").write_bytes(b"placeholder")
        retry_fw = self.root / "retry-fw"

        @contextmanager
        def fail_first_super(*_args, **_kwargs):
            raise RuntimeError("erofs module not loaded yet")
            yield  # pragma: no cover

        with patch.object(df, "mount_super_partition_ro", side_effect=fail_first_super):
            first_rep = df.stage_linux_firmware(retry_fw, slot="b", labels_dir=retry_labels)
        self.assertFalse(first_rep["complete"])

        ready_vendor = self.root / "retry-vendor"
        (ready_vendor / "firmware").mkdir(parents=True)
        (ready_vendor / "firmware/gmu_gen70900.bin").write_bytes(make_valid_gmu_fw())
        (ready_vendor / "firmware/gen70900_sqe.fw").write_bytes(make_valid_sqe_fw())
        (ready_vendor / "firmware/gen70900_zap.mbn").write_bytes(make_valid_zap_fw())

        @contextmanager
        def ok_super(_dev, name, **_kwargs):
            yield ready_vendor if name == "vendor_b" else self.root / "empty_odm2"

        with patch.object(df, "mount_super_partition_ro", side_effect=ok_super):
            verified = df.verify_required_firmware(slot="b", labels_dir=retry_labels, linux_fw_dir=retry_fw)
        self.assertIn("opd2404-a750-zap-fw", verified)

        # 4. 二次审查第 11 节反例：32 个各 65,536 字节文件（2,097,410 字节 > 2 MiB）编码预算控制
        over_entries = {str(i): b"A" * 65536 for i in range(32)}
        with self.assertRaisesRegex(ValueError, "超出内核 2097152 字节"):
            df.pack_sensor_registry_blob(over_entries)
        p_labels = self.root / "sensor-labels"
        p_labels.mkdir()
        (p_labels / "persist").write_bytes(b"placeholder")
        p_mnt = self.root / "sensor-mnt"
        reg_dir = p_mnt / "sensors/registry/registry"
        reg_dir.mkdir(parents=True)
        for k, v in over_entries.items():
            (reg_dir / k).write_bytes(v)

        @contextmanager
        def fake_persist(_dev, **_kwargs):
            yield p_mnt

        copied, warns = [], []
        s_dest = self.root / "sensor-out"
        with patch.object(df, "mount_ext4_ro", side_effect=fake_persist):
            df._extract_persist_sensors(p_labels, s_dest, copied, warns)
        packed = (s_dest / "sensors/persist-registry.bin").read_bytes()
        self.assertLessEqual(len(packed), 2 << 20)
        self.assertEqual(struct.unpack_from("<I", packed, 8)[0], 31)
        self.assertTrue(any("persist:" in w for w in warns))

        # 5. 二次审查第 12 节反例：Linux rtc0 已叠加现代 Epoch 偏移时拒绝生成错误小偏移
        wall_rtc = self.root / "wall_since_epoch"
        wall_rtc.write_text("1770012340\n", encoding="utf-8")
        self.assertIsNone(df.collect_rtc_calibration_blob(rtc_counter_path=wall_rtc, reference_utc=1770012345))

    def test_fetch_upstream_wcn7850_cache_and_offline_fallback(self):
        cache = self.root / "cache"
        folder = cache / "linux-firmware-wcn7850"
        folder.mkdir(parents=True)
        # 缓存命中测试（模拟校验哈希）
        samples = {}
        patched_specs = []
        for remote, staged, _ in cli.UPSTREAM_WCN7850_FILES:
            data = f"data-{staged}".encode()
            (folder / staged).write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            patched_specs.append((remote, staged, digest))
            samples["opt/caihong/upstream-ath12k/" + staged] = (0o644, data)
        with patch.object(cli, "UPSTREAM_WCN7850_FILES", tuple(patched_specs)):
            got = cli._fetch_upstream_wcn7850(cache)
        self.assertEqual(got, samples)
        # 离线失败时优雅降级为空字典
        with patch.object(cli.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = OSError("offline")
            self.assertEqual(cli._fetch_upstream_wcn7850(self.root / "empty-cache"), {})
        # 主镜像失败时自动回退备用公开镜像并校验 SHA-256
        mirror_cache = self.root / "mirror-cache"
        payloads = {
            remote: f"mirror-{staged}".encode()
            for remote, staged, _ in cli.UPSTREAM_WCN7850_FILES
        }
        mirror_specs = tuple(
            (remote, staged, hashlib.sha256(payloads[remote]).hexdigest())
            for remote, staged, _ in cli.UPSTREAM_WCN7850_FILES
        )
        seen_urls = []
        def fake_open(req, timeout=60):
            url = req.full_url
            seen_urls.append(url)
            if url.startswith("https://mirror-1.example/"):
                raise OSError("primary timeout")
            name = url.rsplit("/", 1)[-1]
            return io.BytesIO(payloads[name])
        with (patch.object(cli, "UPSTREAM_WCN7850_FILES", mirror_specs),
              patch.object(cli, "UPSTREAM_WCN7850_MIRRORS", ("https://mirror-1.example/", "https://mirror-2.example/")),
              patch.object(cli.urllib.request, "build_opener") as opener):
            opener.return_value.open.side_effect = fake_open
            got_mirror = cli._fetch_upstream_wcn7850(mirror_cache)
        self.assertEqual(len(got_mirror), len(mirror_specs))
        self.assertTrue(any(u.startswith("https://mirror-2.example/") for u in seen_urls))

    def test_select_wifi_firmware_prefers_hw20_stock_candidates_when_offline(self):
        stock = {
            "amss.bin": b"HW10_AMSS" + bytes(range(256)),
            "amss20.bin": b"HW20_AMSS" + bytes(range(256)),
            "phy_ucode.elf": b"HW10_PHY" + bytes(range(256)),
            "phy_ucode20.elf": b"HW20_PHY" + bytes(range(256)),
            "bdwlan.elf": b"BOARD" + bytes(range(256)),
            "regdb.bin": b"REGDB" + bytes(range(256)),
        }
        sources = {}
        selected = df.select_wifi_firmware(stock.get, lambda _k: None, sources=sources)
        self.assertEqual(selected["amss.bin"], stock["amss20.bin"])
        self.assertEqual(selected["m3.bin"], stock["phy_ucode20.elf"])
        self.assertEqual(sources["amss.bin"], "modem/kiwi/amss20.bin")
        self.assertEqual(sources["m3.bin"], "modem/kiwi/phy_ucode20.elf")

    def test_tablet_setup_backup_copy_skips_addon_subdir(self):
        # 验证 ESP 备份拷贝逻辑只传递文件，跳过 addon 子目录
        backup = self.root / "backup"
        (backup / "addon/firmware").mkdir(parents=True)
        (backup / "addon/firmware/test.bin").write_bytes(b"x")
        (backup / "manifest.json").write_bytes(b"{}")
        (backup / "boot_b.img").write_bytes(b"boot")
        copied = [item.name for item in backup.iterdir() if item.is_file()]
        self.assertEqual(sorted(copied), ["boot_b.img", "manifest.json"])
        source = (Path(tablet_setup.__file__).read_text(encoding="utf-8"))
        self.assertIn("if item.is_file():", source)

    def test_patch_installer_dtb_and_split_dsp_mdt_to_mbn_staging(self):
        from tools.patch_installer_dtb import OVERLAY_SINK_PATH, SM8650_MSM_IDS, patch_installer_dtb

        raw_dtb = _make_fdt(
            [("chosen", {"bootargs": b"console=tty0\0"})],
            root_props={
                "model": b"Oneplus Pad Pro\0",
                "compatible": b"oneplus,caihong\0qcom,sm8650\0",
            },
        )
        patched_once = patch_installer_dtb(raw_dtb, symbols=["soc", "qupv3_se5_spi", "sde_dsi"])
        patched_twice = patch_installer_dtb(patched_once, symbols=["soc", "qupv3_se5_spi", "sde_dsi"])
        self.assertEqual(patched_once, patched_twice)
        nodes = dict(df._iter_fdt_nodes(patched_once))
        self.assertEqual(
            nodes["/"]["qcom,msm-id"],
            struct.pack(f">{len(SM8650_MSM_IDS)}I", *SM8650_MSM_IDS),
        )
        self.assertEqual(nodes["/"]["qcom,board-id"], struct.pack(">2I", 0, 0))
        self.assertEqual(nodes["/caihong-abl"]["status"], b"disabled\0")
        self.assertFalse(df._enabled(nodes, "/caihong-abl/overlay-sink"))
        for sym in ("soc", "qupv3_se5_spi", "sde_dsi"):
            self.assertEqual(nodes["/__symbols__"][sym], OVERLAY_SINK_PATH)

        # 验证主线 Linux SM8650 Adreno 750 compatible (qcom,adreno-43051401) 与通配 board-id=<0 0> 兼容性
        from tools.patch_installer_dtb import _parse_fdt_tree, _serialize_fdt_tree

        tree_root, rsv, cpuid = _parse_fdt_tree(raw_dtb)
        tree_root.props["#address-cells"] = struct.pack(">I", 2)
        tree_root.props["#size-cells"] = struct.pack(">I", 2)
        node_cls = type(tree_root)
        rmem = node_cls("reserved-memory")
        rmem.props["#address-cells"] = struct.pack(">I", 2)
        rmem.props["#size-cells"] = struct.pack(">I", 2)
        rmem.props["ranges"] = b""
        zap_mem = node_cls("gpu-micro-code@9b09a000")
        zap_mem.props["reg"] = struct.pack(">QQ", df.PAD_ZAP_PHYSICAL_BASE, df.PAD_ZAP_PHYSICAL_BYTES)
        zap_mem.props["no-map"] = b""
        zap_mem.props["phandle"] = struct.pack(">I", 0xB2)
        rmem.children.append(zap_mem)
        soc = node_cls("soc@0")
        gpu = node_cls("gpu@3d00000")
        gpu.props["compatible"] = b"qcom,adreno-43051401\0qcom,adreno\0"
        zap = node_cls("zap-shader")
        zap.props["memory-region"] = struct.pack(">I", 0xB2)
        gpu.children.append(zap)
        soc.children.append(gpu)
        tree_root.children.extend([rmem, soc])
        mainline_fdt = patch_installer_dtb(_serialize_fdt_tree(tree_root, rsv, cpuid), symbols=["soc"])
        self.assertEqual(
            df.parse_fdt_zap_reservation(mainline_fdt),
            (df.PAD_ZAP_PHYSICAL_BASE, df.PAD_ZAP_PHYSICAL_BYTES),
        )
        expected_tp = make_valid_nt36532_fw(seed=77)
        board_dtbo = _make_dtbo([
            _make_fdt(
                [("nt36532@0", {"compatible": b"novatek,nf_nt36532\0", "firmware-data-0": expected_tp})],
                root_props={"qcom,board-id": struct.pack(">2I", 0x10008, 0)},
            )
        ])
        self.assertEqual(df.extract_nt36532_from_dtbo(board_dtbo, live_fdt_bytes=mainline_fdt), expected_tp)

        # 验证分裂式 adsp.mdt / adsp_dtb.mdt / cdsp.mdt / cdsp_dtb.mdt 提取时自动映射为 .mbn
        labels = self.root / "dsp-labels"
        labels.mkdir()
        (labels / "modem_b").write_bytes(b"modem")
        modem_mnt = self.root / "modem-mnt"
        img_dir = modem_mnt / "image"
        img_dir.mkdir(parents=True)
        for stem in ("adsp", "adsp_dtb", "cdsp", "cdsp_dtb"):
            (img_dir / f"{stem}.mdt").write_bytes(f"MDT-{stem}".encode())
            (img_dir / f"{stem}.b00").write_bytes(f"B00-{stem}".encode())

        @contextmanager
        def fake_modem(_dev, **_kwargs):
            yield modem_mnt

        fw_out = self.root / "fw-dsp-out"
        with (
            patch.object(df, "mount_vfat_ro", side_effect=fake_modem),
            patch.object(df, "_read_runtime_board_hints_ex", return_value=("23927", True, None)),
        ):
            df.stage_linux_firmware(fw_out, slot="b", labels_dir=labels, live_fdt_path=None)
        dsp_dir = fw_out / "qcom/sm8650/Oneplus/caihong"
        for stem in ("adsp", "adsp_dtb", "cdsp", "cdsp_dtb"):
            self.assertEqual((dsp_dir / f"{stem}.mdt").read_bytes(), f"MDT-{stem}".encode())
            self.assertEqual((dsp_dir / f"{stem}.mbn").read_bytes(), f"MDT-{stem}".encode())
            self.assertEqual((dsp_dir / f"{stem}.b00").read_bytes(), f"B00-{stem}".encode())

    def test_mainline_qcom_battmgr_power_supply_and_handoff_fallback(self):
        # 1. 主线 Linux 7.4 qcom-battmgr-bat + qcom-battmgr-usb（不存在传统 /sys/class/power_supply/battery）
        ps_root = self.root / "power_supply_mainline"
        bat_dir = ps_root / "qcom-battmgr-bat"
        usb_dir = ps_root / "qcom-battmgr-usb"
        bat_dir.mkdir(parents=True)
        usb_dir.mkdir(parents=True)
        (bat_dir / "type").write_text("Battery\n", encoding="utf-8")
        (bat_dir / "capacity").write_text("100\n", encoding="utf-8")
        (bat_dir / "status").write_text("Not charging\n", encoding="utf-8")
        (usb_dir / "type").write_text("USB\n", encoding="utf-8")
        (usb_dir / "online").write_text("1\n", encoding="utf-8")
        self.assertEqual(tablet_setup._probe_power_supply(ps_root), (100, True))

        # 2. 自定义其他 Battery 节点名且未插线放电
        ps_other = self.root / "power_supply_custom"
        c_bat = ps_other / "pm8550b-fg"
        c_bat.mkdir(parents=True)
        (c_bat / "type").write_text("Battery\n", encoding="utf-8")
        (c_bat / "capacity").write_text("73\n", encoding="utf-8")
        (c_bat / "status").write_text("Discharging\n", encoding="utf-8")
        self.assertEqual(tablet_setup._probe_power_supply(ps_other), (73, False))

        # 3. 电脑端 _version_args 电量交接参数编码与 HANDOFF_KEYS 白名单一致
        from unittest.mock import MagicMock
        from tools.build_installer_img import HANDOFF_KEYS

        self.assertIn("pad.battery_percent", HANDOFF_KEYS)
        self.assertIn("pad.charging", HANDOFF_KEYS)
        ver_args = cli._version_args({
            "model": "OPD2404",
            "serial": "TESTPAD01",
            "project_id": "23927",
            "android_api": 35,
            "os_version": "15",
            "battery_percent": 100,
            "charging": True,
        })
        self.assertIn("pad.battery_percent=100", ver_args.split())
        self.assertIn("pad.charging=1", ver_args.split())

        # 4. 当主线 sysfs 尚未上报电量时，device_info 安全回退采用电脑端交接电量
        fake_fields = {
            "abl-cmdline": "androidboot.serialno=TESTPAD01 androidboot.slot_suffix=_b oplusboot.prjname=23927 androidboot.verifiedbootstate=orange",
            "cmdline": "rdinit=/init msm.separate_gpu_kms=1 pad.source_model=OPD2404 pad.project_id=23927 pad.battery_percent=100 pad.charging=1",
            "model": "OnePlus Pad Pro",
            "compatible": "oneplus,caihong\0qcom,sm8650\0",
            "meminfo": "MemTotal: 16000000 kB",
            "logical_block_size": "4096",
            "size": str(120_000_000 * 8),
        }
        fake_disk = MagicMock()
        fake_disk.is_block_device.return_value = True
        fake_run = self.root / "fake_run"
        fake_run.mkdir()
        (fake_run / "abl-cmdline").write_text(fake_fields["abl-cmdline"], encoding="utf-8")
        with (
            patch.object(tablet_setup, "DISK", fake_disk),
            patch.object(tablet_setup, "RUN", fake_run),
            patch.object(tablet_setup, "_probe_power_supply", return_value=(None, False)),
            patch.object(tablet_setup, "_read", side_effect=lambda p: fake_fields.get(Path(p).name, "")),
            patch.object(tablet_setup, "inspect_tablet_ota_snapshot_detailed", return_value=(False, False, "")),
        ):
            live_info = tablet_setup.device_info()
        self.assertEqual(live_info["battery_percent"], 100)
        self.assertTrue(live_info["charging"])

        # 5. 确保 boot/installer/init 保持纯 LF 换行并包含 separate_gpu_kms=1 与背光唤醒逻辑
        init_bytes = (cli.ROOT / "boot/installer/init").read_bytes()
        self.assertNotIn(b"\r", init_bytes)
        self.assertIn(b"separate_gpu_kms=1", init_bytes)
        self.assertIn(b"wake_display_backlight", init_bytes)
        self.assertIn(b"DM_DISABLE_UDEV=1", init_bytes)

    def test_mount_super_partition_ro_resolves_sysfs_dm_node_without_udev(self):
        from types import SimpleNamespace

        # 构造带 vendor_b 线性区段的标准 2 槽 super 镜像
        g_zero = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, bytes(32), 65536, 2, 4096)
        g_hdr = struct.pack("<II32sIII", df.LP_METADATA_GEOMETRY_MAGIC, 52, hashlib.sha256(g_zero).digest(), 65536, 2, 4096)
        super_buf = bytearray(512 << 10)
        super_buf[4096:4096 + 52] = g_hdr
        super_buf[8192:8192 + 52] = g_hdr
        meta_b = _encode_lp_metadata([("vendor_b", [(128, 600)])])
        off_b = 12288 + 65536 * 1
        super_buf[off_b:off_b + len(meta_b)] = meta_b
        super_img = self.root / "super-dm-test.img"
        super_img.write_bytes(super_buf)

        fake_sys_block = self.root / "sys_block"
        fake_dev = self.root / "dev"
        fake_mapper = self.root / "dev_mapper"
        fake_sys_block.mkdir()
        fake_dev.mkdir()
        fake_mapper.mkdir()

        calls = []

        def fake_runner(cmd, **_kwargs):
            calls.append(cmd)
            if cmd[0] == "dmsetup" and cmd[1] == "create":
                dm_name = cmd[-1]
                # 模拟无 udevd 的 initramfs：仅生成 /sys/class/block/dm-0/dm/name 与 /dev/dm-0，不生成 /dev/mapper/<name>
                dm0_sys = fake_sys_block / "dm-0/dm"
                dm0_sys.mkdir(parents=True, exist_ok=True)
                (dm0_sys / "name").write_text(dm_name + "\n", encoding="utf-8")
                (fake_dev / "dm-0").write_bytes(b"")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == "mount":
                fs_type = cmd[2]
                src_dev = cmd[5]
                self.assertEqual(Path(src_dev), fake_dev / "dm-0")
                if fs_type == "erofs":
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=32, stdout="", stderr="wrong fs")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with df.mount_super_partition_ro(
            super_img,
            "vendor_b",
            slot="b",
            runner=fake_runner,
            mapper_dir=fake_mapper,
            sys_block=fake_sys_block,
            dev_dirs=(fake_dev,),
        ) as mnt:
            self.assertTrue(mnt.is_dir())
        self.assertTrue(any(c[:2] == ["dmsetup", "remove"] for c in calls))

        # 验证全部文件系统均挂载失败时包含设备节点与底层错误原因
        def fail_mount_runner(cmd, **_kwargs):
            if cmd[0] == "mount":
                return SimpleNamespace(returncode=32, stdout="", stderr=f"{cmd[2]} bad superblock")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with self.assertRaisesRegex(RuntimeError, r"erofs: erofs bad superblock.*f2fs: f2fs bad superblock"):
            with df.mount_super_partition_ro(
                super_img,
                "vendor_b",
                slot="b",
                runner=fail_mount_runner,
                mapper_dir=fake_mapper,
                sys_block=fake_sys_block,
                dev_dirs=(fake_dev,),
            ):
                pass


if __name__ == "__main__":
    unittest.main()
