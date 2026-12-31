# SPDX-License-Identifier: BSD-2-Clause-Patent
"""IRIS33 access units, IOSurface mapping, decoder discovery and Data staging."""
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from installer import assemble, macos_online_update, prebuilt
from scripts import (
    build_pad_audio_hal as audio, build_pad_boot_switch as signing,
    build_pad_companion as companion, build_pad_osk as osk, build_pad_wifi_service as wifi,
    build_pad_release as release, build_pad_video_service as video, stage_pad_dualmode as stage,
)
from tests.synthetic_fixtures import (
    make_baa_compat_libs, make_board_userland, make_gpu_bundle,
    make_minimal_arm64_macho as _make_minimal_arm64_macho, make_supplicant,
)
from tests.test_osk_and_bare_tablet_seed import signed_package
from tests.test_wave1_kernel_guards import _verify_unified_diff_hunks

ROOT = Path(__file__).resolve().parents[1]
CXX = shutil.which("c++") or shutil.which("clang++")
VT_PATCH = ROOT / "patches/iris33/caihong-av1-decode.patch"


@unittest.skipUnless(CXX, "C++ compiler required")
class IrisInputTests(unittest.TestCase):
    def run_cpp(self, code):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "iris"
            subprocess.run([CXX, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-O2",
                            "-I", ROOT / "package", "-x", "c++", "-", "-o", exe],
                           input=code, text=True, check=True)
            subprocess.run([exe], check=True, timeout=5)

    def test_complete_frames_replay_and_truncated_samples(self):
        self.run_cpp(r"""
            #include "PadIrisAccessUnit.h"
            #include <cassert>
            #include <cstring>
            int main() {
                pad_iris::AccessUnit unit;
                uint8_t out[32] = {};
                const uint8_t config[] = {0,0,0,1,0x67};
                uint8_t avc[] = {1,0x06,2,0x65,0xaa};
                const uint8_t annex[] = {0,0,0,1,0x67,0,0,0,1,0x06,0,0,0,1,0x65,0xaa};
                assert(!unit.plan(avc,5,5,15,false,false,false,1));
                assert(unit.plan(avc,5,5,16,false,false,false,1));
                assert(unit.bytes == 16 && unit.prefix == 5);
                assert(unit.write(out,avc,5,config) && !memcmp(out,annex,16));
                avc[2] = 9;
                assert(!unit.write(out,avc,5,config));
                assert(!unit.plan(avc,5,5,32,false,false,false,1));
                assert(unit.plan(annex+5,11,5,16,false,false,false,4,true));
                assert(unit.write(out,annex+5,11,config) && !memcmp(out,annex,16));
                // A valid first VCL followed by a truncated NAL must never reach the queue.
                const uint8_t tail[] = {0,0,0,2,0x65,0xaa,0,0,0,8,0x61};
                assert(unit.plan(tail,6,0,32,false,false,false,4));
                assert(!unit.plan(tail,7,0,32,false,false,false,4));
                assert(!unit.plan(tail,11,0,32,false,false,false,4));
                assert(!unit.plan(tail,6,0,32,false,false,false,0));
                assert(!unit.plan(tail,6,UINT32_MAX,UINT32_MAX,false,false,false,4));
                assert(!unit.plan(config,5,0,32,false,false,false,4));
                const uint8_t hevc[] = {0,3,0x26,3,0x42};
                assert(unit.plan(hevc,5,0,7,false,false,true,2));
                assert(unit.tid == 2 && unit.bytes == 7 && unit.write(out,hevc,5,nullptr));
                assert(out[3] == 1 && out[4] == 0x26 && out[6] == 0x42);
                const uint8_t vp9[] = {0x82,0x49,0x83,0x42};
                assert(unit.plan(vp9,4,0,4,false,true,false,0));
                assert(unit.write(out,vp9,4,nullptr) && !memcmp(out,vp9,4));
                return 0;
            }
        """)

    def test_av1_delimiter_precedes_configuration_and_is_not_duplicated(self):
        self.run_cpp(r"""
            #include "PadIrisAccessUnit.h"
            #include <cassert>
            #include <cstring>
            int main() {
                pad_iris::AccessUnit unit;
                pad_iris::Av1Sample scan;
                const uint8_t full[] = {0x12,0,0x0a,1,0x18,0x32,1,0};
                const uint8_t td[] = {0x12,0,0x32,1,0};
                const uint8_t bad[] = {0x32,1,0,0x0a,0x80};
                uint8_t out[8] = {};
                assert(pad_iris::scanAv1(full,8,scan) && scan.key && scan.sequence);
                assert(!pad_iris::scanAv1(bad,5,scan));
                assert(!unit.plan(full,7,3,8,true,false,false,0));
                assert(!unit.plan(full,5,0,8,true,false,false,0));
                assert(!unit.plan(td,5,3,7,true,false,false,0));
                assert(unit.plan(td,5,3,8,true,false,false,0));
                assert(unit.prefix == 5 && unit.bytes == 8);
                assert(unit.write(out,td,5,full+2) && !memcmp(out,full,8));
                assert(unit.plan(full,8,3,8,true,false,false,0));
                assert(unit.prefix == 2 && unit.write(out,full,8,nullptr) && !memcmp(out,full,8));
                assert(unit.plan(full+5,3,3,8,true,false,false,0,true));
                assert(unit.write(out,full+5,3,full+2) && !memcmp(out,full,8));
                return 0;
            }
        """)

    def test_av1_reconfigure_without_config_obus_discards_previous_prefix(self):
        patch_text = VT_PATCH.read_text(encoding="utf-8")
        start = patch_text.index('+    if (d.codec == cc("av01")) {')
        branch = patch_text[start:patch_text.index("     return false;\n }", start)]
        self.run_cpp(r"""
            #include <cassert>
            #include <cstdint>
            #include <cstdlib>
            #include <cstring>
            #include <initializer_list>
            #define IOMalloc malloc
            #define IOFree(p, n) free(p)
            constexpr unsigned OutputBytes = 1024;
            struct Session {
                uint8_t *parameterSets = nullptr;
                uint32_t parameterSetsSize = 0, parameterSetsCapacity = 0, nalLength = 4;
                bool tenBit = false;
            };
            struct Record { const uint8_t *body; uint32_t size; };
            struct Description { char codec; const uint8_t *extensions; uint32_t extensionsSize; };
            char cc(const char *name) { return name[3]; }
            bool find(const uint8_t *p, uint32_t n, char type, Record &r) {
                r = {p, n};
                return p && type == 'C';
            }
            bool configure(Session *s, Description d) {
                Record ext;
        """ + "\n".join(line[1:] for line in branch.splitlines()) + r"""
                return false;
            }
            int main() {
                Session session;
                const uint8_t config[] = {0x81, 0, 0x0c, 0, 0x0a, 1, 0x18};
                for (unsigned size : {0u, 3u, 4u}) {
                    assert(configure(&session, {'1', config, sizeof(config)}));
                    assert(session.parameterSetsSize == 3 && session.parameterSets[0] == 0x0a);
                    assert(configure(&session, {'1', size ? config : nullptr, size}));
                    assert(!session.parameterSetsSize && !session.nalLength);
                }
                free(session.parameterSets);
            }
        """)

    def test_iosurface_changed_or_empty_segments_do_not_reach_mmu(self):
        src = (ROOT / "package/PadIrisVideoProbe.cpp").read_text(encoding="utf-8")
        self.run_cpp(r"""
            #include <cassert>
            #include <cerrno>
            #include <cstdint>
            #include <cstddef>
            using IOByteCount = uint64_t;
            using addr64_t = uint64_t;
            constexpr int kIOMemoryMapperNone = 0;
            struct qcom_iris_segment { uint64_t pa, bytes; };
            struct Mmu { struct { struct { unsigned output_bits = 36; } config; } arena; };
            struct { Mmu mmu; } v;
            #define IONewData(T,n) new T[n]
            #define IODeleteData(p,T,n) delete[] p
            struct IOMemoryDescriptor {
                uint64_t lengths[4];
                unsigned n = 0;
                uint64_t getPhysicalSegment(uint64_t at, uint64_t *length, int) {
                    assert(n < 4);
                    *length = lengths[n++];
                    return 0x4000 + at;
                }
            };
            int calls = 0;
            int qcom_iris_mmu_map(Mmu *, qcom_iris_segment *p, size_t n, uint32_t, uint32_t *) {
                assert(n == 2 && p[0].bytes == 16384 && p[1].bytes == 4096);
                ++calls;
                return 0;
            }
        """ + src[src.index("int mapPrepared("):src.index("bool startPlatform()")] + r"""
            int main() {
                IOMemoryDescriptor valid{{16384,17,16384,17}}, stalled{{8192,0}},
                    split{{8192,4096}}, merged{{4096,4096,8192}}, gap{{3000}};
                assert(mapPrepared(&valid,0,16401,4096,nullptr) == 0);
                assert(mapPrepared(&stalled,0,8192,4096,nullptr) == -EFAULT);
                assert(mapPrepared(&split,0,8192,4096,nullptr) == -EFAULT);
                assert(mapPrepared(&merged,0,8192,4096,nullptr) == -EFAULT);
                assert(mapPrepared(&gap,0,8192,4096,nullptr) == -EFAULT);
                assert(calls == 1);
                return 0;
            }
        """)


class VideoServiceTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "C compiler required")
    def test_xpc_factory_selects_only_the_named_host_decoder(self):
        src = video.SRC.read_text(encoding="utf-8")
        code = r"""
            #include <assert.h>
            #include <string.h>
            typedef int CMVideoCodecType, OSStatus;
            typedef const char *CFStringRef;
            typedef const void *CFAllocatorRef, *CFDictionaryRef, *CFTypeRef;
            enum { kCMVideoCodecType_H264, kCMVideoCodecType_HEVC, kCMVideoCodecType_VP9,
                   kCMVideoCodecType_AV1, kVTParameterErr, kVTAllocationFailedErr,
                   kVTCouldNotFindVideoDecoderErr };
            #define CFSTR(s) (s)
            static int kCFTypeDictionaryKeyCallBacks, kCFTypeDictionaryValueCallBacks;
            static CFStringRef key = "DecoderID", *symbol = &key;
            #define kVTVideoDecoderSpecification_DecoderID (*symbol)
            static int calls, releases;
            static CFDictionaryRef CFDictionaryCreate(CFAllocatorRef a, const void **keys,
                    const void **values, int n, int *k, int *v) {
                assert(!a && k && v && n == 1 && keys[0] == key);
                return values[0];
            }
            static void CFRelease(CFTypeRef obj) { assert(obj); ++releases; }
            static OSStatus (*VTSelectAndCreateVideoDecoderInstance)(
                CMVideoCodecType, CFAllocatorRef, CFDictionaryRef, CFTypeRef *);
            static OSStatus selectDecoder(int codec, CFAllocatorRef a, CFDictionaryRef d, CFTypeRef *out) {
                const char *names[] = {"avc", "hevc", "vp9", "av1"};
                const char prefix[] = "paravirtualized:com.unixnu.videodecoder.iris.";
                assert(!a && d && !strncmp(d,prefix,sizeof(prefix)-1));
                assert(!strcmp((const char *)d + sizeof(prefix)-1,names[codec]));
                ++calls;
                if (codec == kCMVideoCodecType_AV1) return -12906;
                *out = names[codec];
                return 0;
            }
        """ + src[src.index("static CFStringRef irisDecoder("):] + r"""
            int main(void) {
                CFTypeRef decoder = key;
                assert(PadIrisCreateDecoder(0,NULL,&decoder) == kVTCouldNotFindVideoDecoderErr && !decoder);
                VTSelectAndCreateVideoDecoderInstance = selectDecoder;
                assert(PadIrisCreateDecoder(99,NULL,&decoder) == kVTCouldNotFindVideoDecoderErr);
                assert(PadIrisCreateDecoder(0,NULL,NULL) == kVTParameterErr && !calls);
                for (int i=0; i<3; ++i) assert(!PadIrisCreateDecoder(i,NULL,&decoder) && decoder);
                assert(PadIrisCreateDecoder(3,NULL,&decoder) == -12906 && !decoder);
                assert(calls == 4 && releases == 4);
                return 0;
            }
        """
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "factory"
            subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", exe],
                           input=code, text=True, check=True)
            subprocess.run([exe], check=True, timeout=5)

    def test_service_inventory_matches_iris_host_and_addon(self):
        host = VT_PATCH.read_text(encoding="utf-8")
        factory = video.SRC.read_text(encoding="utf-8")
        binding = ROOT / "patches/xnu/opd2404-iris-video-service.patch"
        for path in (VT_PATCH, binding):
            _verify_unified_diff_hunks(path)
        self.assertIn(binding.name, (binding.parent / "series").read_text(encoding="utf-8").splitlines())
        self.assertIn('/private/var/ngpu/video-plugins', binding.read_text(encoding="utf-8"))
        self.assertIn('/System/Library/Video/Plug-Ins', binding.read_text(encoding="utf-8"))
        self.assertEqual(host.count("pad_iris::AccessUnit unit;"), 2)
        entries = video.info_plist()["CMClassImplementations"]
        codecs = {"avc1": "avc", "hvc1": "hevc", "vp09": "vp9", "av01": "av1"}
        self.assertEqual({e["CMMatchingInfo"]["VTCodecType"][0] for e in entries}, set(codecs))
        for entry in entries:
            match = entry["CMMatchingInfo"]
            codec, = match["VTCodecType"]
            target = "com.unixnu.videodecoder.iris." + codecs[codec]
            self.assertIn(f'"{codec}", "{target}"', host)
            self.assertIn(f'"paravirtualized:{target}"', factory)
            self.assertIn(entry["CMFactoryFunction"] + "(", factory)
            self.assertLess(match["VTRating"], 400)
        with tempfile.TemporaryDirectory() as tmp:
            kernel = Path(tmp) / "mach.release"
            for partial in (host.encode(), binding.read_bytes()):
                kernel.write_bytes(partial)
                with self.assertRaisesRegex(ValueError, "iris33"):
                    video.require_iris_host(kernel)
            kernel.write_bytes(host.encode() + binding.read_bytes())
            video.require_iris_host(kernel)

    def build_media(self, hal, service):
        # Substitute only the SDK tools. Exercise real signing, report validation,
        # file modes, and the release path using a minimal arm64e MH_BUNDLE.
        def tool(cmd, **kwargs):
            if Path(cmd[0]).name == "ldid-metal":
                raw = bytearray(_make_minimal_arm64_macho())
                struct.pack_into("<I", raw, 12, 8)
                Path(cmd[-1]).write_bytes(raw)

        with patch.object(subprocess, "run", tool), patch("builtins.print"):
            audio.build_bundle(hal, audio.SRC, audio.BUNDLE_REL, dict(
                CFBundleExecutable="OPD2404Audio", CFBundleIdentifier=audio.IDENT), [])
            audio.build_bundle(service, video.SRC, video.BUNDLE_REL, video.info_plist(), [])

    def test_media_defaults_required_flags_and_atomic_replacement(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(stage, "ROOT", Path(tmp)):
            args = stage._parse_args([])
            self.assertIsNone(args.audio_hal)
            self.assertIsNone(args.video_service)
            for option in ("audio-hal", "video-service"):
                with self.assertRaises(FileNotFoundError):
                    stage._parse_args(["--require-" + option])
                with self.assertRaises(FileNotFoundError):
                    stage._parse_args(["--" + option, str(Path(tmp) / "missing")])
            hal = Path(tmp) / "out/power-caihong/audio-hal"
            service = Path(tmp) / "out/power-caihong/video-service"
            self.build_media(hal, service)
            args = stage._parse_args([])
            self.assertEqual((args.audio_hal, args.video_service), (hal, service))
            old = {spec.BUNDLE_REL + "/stale": (0o644, b"old") for spec in (audio, video)}
            keep = audio.BUNDLE_REL + ".other/file"
            old[keep] = (0o644, b"other")
            files, hashes, payload = old.copy(), [], {}
            for spec, folder in ((audio, hal), (video, service)):
                manifest = folder / "report.json"
                original = manifest.read_bytes()
                for name in (spec.BINARY, spec.PLIST, spec.SEAL):
                    report = json.loads(original)
                    del report["files"][name]
                    manifest.write_text(json.dumps(report))
                    with self.subTest(name=name), self.assertRaises(ValueError):
                        stage.stage_media_into_addon(files, hashes, hal, service, payload=payload)
                    self.assertEqual((files, hashes, payload), (old, [], {}))
                manifest.write_bytes(original)
            stage.stage_media_into_addon(files, hashes, hal, service, payload=payload)
            self.assertEqual(set(files) & set(old), {keep})
            self.assertEqual([payload["audio_hal_cdhash"], payload["video_service_cdhash"]], hashes)
            self.assertEqual(len(hashes), 2)

    def test_release_signs_stages_and_checks_media_bundles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addon, hashes, dest = root / "base", root / "hashes.json", root / "release"
            packages = [root / spec.IDENT for spec in (signing, companion, osk, wifi)]
            trusted = [make_supplicant(addon), make_gpu_bundle(addon), *make_baa_compat_libs(addon)]
            for spec, path in zip((signing, companion, osk, wifi), packages):
                trusted.append(signed_package(spec, path))
            hashes.write_text(json.dumps(trusted))
            hal, service = root / "audio", root / "video"
            self.build_media(hal, service)
            for spec in (audio, video):
                (addon / spec.BUNDLE_REL).mkdir(parents=True)
                (addon / spec.BUNDLE_REL / "stale").write_bytes(b"old")
            release._stage_userland(dest, addon, hashes, *packages, audio_hal=hal, video_service=service)
            trusted = json.loads((dest / "cdhashes.json").read_bytes())
            files, actual = {}, []
            stage.stage_media_into_addon(files, actual, hal, service)
            self.assertEqual(len(actual), 2)
            for spec, folder in ((video, service), (audio, hal)):
                self.assertFalse((dest / "addon" / spec.BUNDLE_REL / "stale").exists())
                report = json.loads((folder / "report.json").read_bytes())
                self.assertIn(report["cdhash"], trusted)
                self.assertIn(report["cdhash"], actual)
                for name in (spec.BINARY, spec.PLIST, spec.SEAL):
                    self.assertEqual(files[name][0], 0o755 if name == spec.BINARY else 0o644)
                    self.assertEqual(files[name][1], (dest / "addon" / name).read_bytes())
                with self.assertRaises(ValueError):
                    signing.verify_macho_cdhash(files[spec.BINARY][1], spec.IDENT)
            info = video.info_plist()
            info["CMClassImplementations"] = []
            altered = plistlib.dumps(info)
            (service / video.PLIST).write_bytes(altered)
            report = json.loads((service / "report.json").read_bytes())
            report["files"][video.PLIST] = hashlib.sha256(altered).hexdigest()
            (service / "report.json").write_text(json.dumps(report))
            files, actual = {}, []
            with self.assertRaises(ValueError):
                stage.stage_media_into_addon(files, actual, hal, service)
            self.assertEqual((files, actual), ({}, []))

    def test_inherited_media_archive_modes_and_cdhash_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base, dest = root / "userland", root / "release"
            make_board_userland(base)
            archive = dest / prebuilt.ARCHIVE_NAMES["userland"]
            prebuilt.pack_release({"userland": base}, dest)
            release._audit_userland_archive(archive, require_all_packages=True)
            for key in ("require_audio_hal", "require_video_service"):
                with self.assertRaises(prebuilt.ComplianceError):
                    release._audit_userland_archive(archive, **{key: True})

            hal, service = root / "hal", root / "service"
            self.build_media(hal, service)
            hashes_path = base / "cdhashes.json"
            hashes = json.loads(hashes_path.read_bytes())
            files = {}
            stage.stage_media_into_addon(files, hashes, hal, service)
            for name, (_, data) in files.items():
                path = base / "addon" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(0o644)  # No execute bits available on the packaging host.
            hashes_path.write_text(json.dumps(hashes))
            prebuilt.pack_release({"userland": base}, dest)
            prebuilt.verify_release_dir(dest)
            release._audit_userland_archive(archive, require_audio_hal=True, require_video_service=True)
            with prebuilt._audited(archive, "userland") as (_, members):
                modes = {m.name: m.mode for m in members}
            trust = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, trust), root)
            entries = macos_online_update.parse_ngpuadd2_entries(root / "addon.bin")
            for name, (mode, data) in files.items():
                self.assertEqual(modes["addon/" + name], mode)
                self.assertEqual(entries[name], (mode, data))
            for spec, folder in ((audio, hal), (video, service)):
                digest = json.loads((folder / "report.json").read_bytes())["cdhash"]
                self.assertIn(bytes.fromhex(digest), (root / "trustcache").read_bytes())
                hashes_path.write_text(json.dumps([h for h in hashes if h != digest]))
                prebuilt.pack_release({"userland": base}, dest)
                with self.assertRaisesRegex(prebuilt.ComplianceError, "cdhashes.json"):
                    prebuilt.verify_release_dir(dest)
                with self.assertRaisesRegex(prebuilt.ComplianceError, "cdhashes.json"):
                    release._audit_userland_archive(archive)
                with self.assertRaisesRegex(prebuilt.ComplianceError, "cdhashes.json"):
                    release._stage_userland(root / spec.IDENT, base / "addon", hashes_path,
                                            *(base / name for name in prebuilt.BOARD_PACKAGES))
                hashes_path.write_text(json.dumps(hashes))
                for rel in (spec.PLIST, spec.SEAL, spec.BINARY):
                    path = base / "addon" / rel
                    data = path.read_bytes()
                    if rel == spec.BINARY:
                        offset = data.index(struct.pack(">I", 0xFADE0C02)) + 8
                        path.write_bytes(data[:offset] + struct.pack(">I", 0x20300) + data[offset+4:])
                        error = "v0x20400"
                    else:
                        path.write_bytes(data + b"tampered")
                        error = "特殊槽位"
                    with self.subTest(rel=rel), self.assertRaisesRegex(prebuilt.ComplianceError, error):
                        prebuilt.require_board_userland(base)
                    path.unlink()
                    with self.assertRaises(prebuilt.ComplianceError):
                        prebuilt.require_board_userland(base)
                    path.write_bytes(data)
            hashes_path.unlink()
            with self.assertRaisesRegex(prebuilt.ComplianceError, "cdhashes.json"):
                prebuilt.require_board_userland(base)
