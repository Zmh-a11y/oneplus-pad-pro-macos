# SPDX-License-Identifier: BSD-2-Clause-Patent
"""ALS 环境光防跳变滤波、UFS 内置磁盘属性与三档性能模式内核契约回归测试。"""

import ast
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

ALS_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include "package/PadAlsFilter.h"

static void test_filter_boundaries(void) {
    PadAlsFilter f;
    int32_t out = -1;
    opd2404_als_filter_init(NULL);
    assert(!opd2404_als_filter_push(NULL, 1000, 0, &out) && out == -1);
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, INT32_MIN, 0, NULL) && f.last_pushed_mlux == 0);
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, INT32_MAX, 0, &out) && out == 100000000);

    assert(opd2404_als_threshold(5000) == 1200 && opd2404_als_threshold(5001) == 2500);
    assert(opd2404_als_threshold(25000) == 2500 && opd2404_als_threshold(25001) == 2083);
    assert(opd2404_als_threshold(200000) == 16666 && opd2404_als_threshold(200001) == 20000);

    /* 中值变化后的首次 EMA 分别为 1199 和 1200，只有达到阈值才上报。 */
    for (int32_t raw = 4799; raw <= 4800; ++raw) {
        opd2404_als_filter_init(&f);
        assert(opd2404_als_filter_push(&f, 0, 1000, &out));
        assert(!opd2404_als_filter_push(&f, raw, 1100, &out));
        assert(opd2404_als_filter_push(&f, raw, 1150, &out) == (raw == 4800));
        assert(out == (raw == 4800 ? 1200 : 0));
    }

    /* 限频期间继续平滑，但不能改写输出、上报值或上报时间。 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 0, 1000, &out));
    out = -1;
    assert(!opd2404_als_filter_push(&f, 20000, 1100, &out));
    assert(!opd2404_als_filter_push(&f, 20000, 1149, &out));
    assert(out == -1 && f.last_push_ms == 1000 && f.last_pushed_mlux == 0);
    assert(opd2404_als_filter_push(&f, 20000, 1150, &out) && out == 12500);
    assert(f.last_push_ms == 1150 && f.last_pushed_mlux == out);
    assert(!opd2404_als_filter_push(&f, 20000, 1149, &out) && out == 12500);

    /* 稳态不空报，微变恰好在 1500 ms 触发心跳。 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 15000, 1000, &out));
    assert(!opd2404_als_filter_push(&f, 15000, 2500, &out));
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 15000, 1000, &out));
    assert(!opd2404_als_filter_push(&f, 15400, 1500, &out));
    assert(!opd2404_als_filter_push(&f, 15400, 2499, &out) && out == 15000);
    assert(opd2404_als_filter_push(&f, 15400, 2500, &out) && out == 15175);
}

int main(void) {
    test_filter_boundaries();
    PadAlsFilter f;
    opd2404_als_filter_init(&f);
    int32_t out = -1;

    /* 1. 首帧立即推送且负值安全截断为 0 */
    assert(opd2404_als_filter_push(&f, -500, 1000ULL, &out) == true && out == 0);

    /* 2. 超大值截断 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, OPD2404_ALS_MAX_MLUX + 50000, 1000ULL, &out) == true);
    assert(out == OPD2404_ALS_MAX_MLUX);

    /* 3. 室内弱光防跳变 + 单帧尖峰被 3 点中值滤波吸收 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 15000, 1000ULL, &out) == true && out == 15000);
    /* 小幅 1.0 lux 波动不触发推送（弱光阈值 2.5 lux） */
    assert(opd2404_als_filter_push(&f, 16000, 1200ULL, &out) == false);
    /* 单帧手指遮挡归零尖峰被中值滤波吸收，不触发骤降 */
    assert(opd2404_als_filter_push(&f, 0, 1400ULL, &out) == false);
    /* 下一帧恢复正常，稳态维持 */
    assert(opd2404_als_filter_push(&f, 15200, 1600ULL, &out) == false);

    /* 4. 暗光区间（<=5 lux）阈值 1.2 lux，防止频闪抖动 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 3000, 1000ULL, &out) == true && out == 3000);
    assert(opd2404_als_filter_push(&f, 3800, 1200ULL, &out) == false);
    assert(opd2404_als_filter_push(&f, 3900, 1400ULL, &out) == false);

    /* 5. 连续 2 帧以上大变化（如从暗室到强光）快速收敛，且遵守 150ms 最小推送间隔 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 5000, 1000ULL, &out) == true && out == 5000);
    /* 第一帧 200000 仅进 ring，中值仍是 5000 */
    assert(opd2404_als_filter_push(&f, 200000, 1050ULL, &out) == false);
    /* 第二帧 200000 中值升至 200000，但距离 1000ms 仅 100ms（<150ms），受最小间隔限频 */
    assert(opd2404_als_filter_push(&f, 200000, 1100ULL, &out) == false);
    /* 达到最小间隔后应迅速推动大幅收敛 */
    assert(opd2404_als_filter_push(&f, 200000, 1200ULL, &out) == true && out > 50000);

    /* 6. 心跳保活（1500ms）在有微小差值时补推 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 15000, 1000ULL, &out) == true && out == 15000);
    assert(opd2404_als_filter_push(&f, 15400, 1500ULL, &out) == false);
    assert(opd2404_als_filter_push(&f, 15400, 2600ULL, &out) == true && out > 15000);

    /* 7. 唤醒复位后首帧直接收敛至新环境亮度 */
    opd2404_als_filter_init(&f);
    assert(opd2404_als_filter_push(&f, 500000, 5000ULL, &out) == true && out == 500000);
    return 0;
}
'''


def _ufs_driver_changes():
    # 不导入会立即启动构建的脚本，只取 direct_ufs 分支内写入 NativeUfs.cpp 的替换表。
    script = ROOT / "scripts/build_pad_source_storage.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    tables = [
        stmt.value
        for branch in tree.body
        if isinstance(branch, ast.If) and isinstance(branch.test, ast.Name) and branch.test.id == "direct_ufs"
        for stmt in branch.body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Dict)
        and any(isinstance(target, ast.Name) and target.id == "changes" for target in stmt.targets)
    ]
    if len(tables) != 1:
        raise AssertionError(f"期望唯一的 direct_ufs 驱动替换表，实际为 {len(tables)} 个")
    return ast.literal_eval(tables[0])


class AlsFilterAndUfsInternalTests(unittest.TestCase):
    def _run_als_filter(self, compiler, standard, suffix):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / f"als_filter.{suffix}"
            exe = Path(tmp) / ("als_filter.exe" if os.name == "nt" else "als_filter")
            src.write_text(ALS_HARNESS, encoding="utf-8")
            subprocess.run(
                [compiler, standard, "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_als_filter_c11(self):
        self._run_als_filter(CC, "-std=c11", "c")

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_als_filter_cpp17(self):
        self._run_als_filter(CXX, "-std=c++17", "cpp")

    def test_sensors_sleep_reset_and_prime_consistency(self):
        src = (ROOT / "package/PadSensors.cpp").read_text(encoding="utf-8")
        self.assertIn('#include "PadAlsFilter.h"', src)
        self.assertIn("static PadAlsFilter gAlsFilter;", src)
        self.assertIn("opd2404_als_filter_push(&gAlsFilter,", src)
        self.assertIn("opd2404_als_filter_init(&gAlsFilter);", src)
        self.assertIn("gAlsFilter.last_pushed_mlux", src)
        self.assertIn("static volatile uint32_t gAlsResetGen = 0u;", src)
        self.assertIn("__atomic_add_fetch(&gAlsResetGen, 1u, __ATOMIC_RELEASE);", src)
        self.assertIn("__atomic_load_n(&gAlsResetGen, __ATOMIC_ACQUIRE)", src)
        self.assertIn("__atomic_store_n(&gSens.hallClosed, nextClosed, __ATOMIC_RELEASE);", src)
        self.assertIn("return static_cast<int>(__atomic_load_n(&gSens.hallClosed, __ATOMIC_ACQUIRE));", src)
        self.assertNotIn(b"\r\n", (ROOT / "package/PadAlsFilter.h").read_bytes())

    def test_ufs_internal_disk_property_uses_sdk_safe_strings(self):
        src = (ROOT / "scripts/build_pad_source_storage.py").read_text(encoding="utf-8")
        self.assertNotIn("kIOPropertyPhysicalInterconnectTypeUFS", src)
        self.assertNotIn("kIOPropertyPhysicalInterconnectKey", src)
        changes = _ufs_driver_changes()
        registration = changes["  online = true;\n  registerService ();"]
        code = re.sub(r"//[^\n]*|/\*.*?\*/", "", registration, flags=re.S)
        # 协议属性属于所有卷，必须在 Data 专属配置之前、服务上线之前发布。
        match = re.fullmatch(
            r"\s*\{(?P<protocol>.*?)\}\s*if\s*\(\s*dataPartition\s*\)\s*\{.*\}"
            r"\s*online\s*=\s*true\s*;\s*registerService\s*\(\s*\)\s*;\s*", code, re.S,
        )
        self.assertIsNotNone(match)
        protocol = match["protocol"]
        strings = dict(re.findall(
            r'OSString\s*\*\s*(\w+)\s*=\s*OSString::withCString\s*\(\s*"([^"]+)"\s*\)', protocol,
        ))
        publish = re.search(
            r"if\s*\((?P<guard>[^{}]+)\)\s*\{\s*setProperty\s*\(\s*kIOPropertyProtocolCharacteristicsKey"
            r"\s*,\s*(?P<dict>\w+)\s*\)\s*;\s*\}", protocol,
        )
        self.assertIsNotNone(publish)
        dictionary = publish["dict"]
        declarations = protocol[:publish.start()]
        self.assertNotRegex(declarations, r"\b(?:if|return)\b")
        self.assertRegex(declarations, rf"OSDictionary\s*\*\s*{dictionary}\s*=\s*OSDictionary::withCapacity\b")
        guards = [term.strip() for term in publish["guard"].split("&&")]
        self.assertEqual(len(guards), 5)
        self.assertCountEqual(guards[:3], [dictionary, *strings])
        properties = {}
        for term in guards[3:]:
            item = re.fullmatch(rf'{dictionary}\s*->\s*setObject\s*\(\s*"([^"]+)"\s*,\s*(\w+)\s*\)', term)
            self.assertIsNotNone(item, term)
            properties[item[1]] = strings[item[2]]
        self.assertEqual(properties, {"Physical Interconnect": "UFS", "Physical Interconnect Location": "Internal"})
        released = re.findall(r"OSSafeReleaseNULL\s*\(\s*(\w+)\s*\)", protocol[publish.end():])
        self.assertCountEqual(released, [dictionary, *strings])

    def test_ufs_data_and_boot_configuration(self):
        changes = _ufs_driver_changes()
        declaration = changes["  bool configure (const char *name, uint64_t absoluteOffset, uint64_t size);"]
        self.assertRegex(declaration, r"bool\s+data\s*=\s*false\s*,\s*bool\s+boot\s*=\s*false\s*\)")
        setup = changes["  strlcpy (label, name, sizeof (label));"]
        self.assertEqual(dict(re.findall(r"(\w+Partition)\s*=\s*(\w+)\s*;", setup)),
                         {"dataPartition": "data", "bootPartition": "boot"})
        data = (ROOT / "package/DirectUfsData.inc").read_text(encoding="utf-8")
        data = re.sub(r"//[^\n]*|/\*.*?\*/", "", data, flags=re.S)
        calls = re.findall(r'->\s*configure\s*\(\s*"OPD2404 (Data|Boot)"\s*,\s*([^)]*)\)', data)
        self.assertEqual(len(calls), 2)
        arguments = {name: re.sub(r"\s+", "", args).split(",") for name, args in calls}
        self.assertEqual(arguments["Data"], ["gPadDataFirst*4096", "blocks*4096", "true"])
        self.assertEqual(arguments["Boot"], ["gPadBootFirst*4096", "kPadBootBlocks*4096", "false", "true"])

    def test_perf_profile_kernel_wiring_and_thermal_guard(self):
        cpufreq = (ROOT / "package/PadCpuFreq.cpp").read_text(encoding="utf-8")
        self.assertIn("volatile int opd2404_perf_profile = 1;", cpufreq)
        self.assertIn("const bool perfBoost = (!lpmActive && perfProfile == 2);", cpufreq)
        self.assertIn("perf=%d", cpufreq)

        dcvs = (ROOT / "package/PadA750Dcvs.inc").read_text(encoding="utf-8")
        self.assertIn("opd2404_perf_profile __attribute__((weak_import))", dcvs)
        self.assertIn("boostIbPct = perfBoostGpu ? 75u : 85u;", dcvs)
        self.assertIn("thermalCap < ceiling && cpuYieldCap == ceiling", dcvs)

        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("extern volatile int opd2404_perf_profile __attribute__((weak_import));", ks)
        self.assertIn("SYSCTL_PROC(_hw, OID_AUTO, opd2404_perf_profile,", ks)
        self.assertIn("if (val < 0 || val > 2) return EINVAL;", ks)


if __name__ == "__main__":
    unittest.main()
