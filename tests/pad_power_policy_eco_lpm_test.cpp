// SPDX-License-Identifier: BSD-2-Clause-Patent
// C++17 宿主真实回归测试：PowerPolicy.h Eco + LPM 频率上限叠加与原值 0 无损恢复（C-P2-9）。
#include <cassert>
#include <cstdio>
#include "userland/powerd/PowerPolicy.h"

int main() {
    // 1. 内核默认配置（hw.opd2404_cpu_lpm_max_mhz = 1800）：
    //    开启 Eco（1600 MHz）后再叠加系统 LPM（1800 MHz），必须保持 1600 MHz 不得抬高至 1800；
    //    切回均衡但仍开系统 LPM 放宽至 1800；完全退出后无损恢复原值 1800。
    {
        PadPerfState st;
        opd2404_perf_init(&st);

        // 1a) 进入 Eco（无系统 LPM）：写 1600 MHz，保存原值 1800
        PadPerfPlan pEco = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_ECO, /*system_lpm=*/false, /*thermal_level=*/0,
            /*have_lpm=*/true, /*cur_lpm=*/0,
            /*have_cpu=*/true, /*cur_cpu_mhz=*/1800,
            /*have_gpu=*/true, /*cur_gpu_level=*/0);
        assert(!pEco.defer_commit);
        assert(pEco.effective_profile == PAD_PERF_PROFILE_ECO);
        assert(pEco.write_lpm_flag && pEco.lpm_flag == 1);
        assert(pEco.write_cpu_cap && pEco.cpu_cap_mhz == 1600);
        assert(pEco.next_state.has_saved_max_mhz);
        assert(pEco.next_state.saved_cpu_cap_mhz == 1800);
        opd2404_perf_commit(&st, &pEco, true);

        // 1b) 在 Eco（当前 1600 MHz）基础上叠加开启系统 LPM（1800 MHz）：
        //     绝不能反向抬高到 1800 MHz，保持 1600 MHz 且保留 saved=1800
        PadPerfPlan pEcoLpm = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_ECO, /*system_lpm=*/true, /*thermal_level=*/0,
            /*have_lpm=*/true, /*cur_lpm=*/1,
            /*have_cpu=*/true, /*cur_cpu_mhz=*/1600,
            /*have_gpu=*/true, /*cur_gpu_level=*/OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(!pEcoLpm.defer_commit);
        assert(pEcoLpm.effective_profile == PAD_PERF_PROFILE_ECO);
        assert(!pEcoLpm.write_cpu_cap);
        assert(pEcoLpm.next_state.applied_cpu_cap_mhz == 1600);
        assert(pEcoLpm.next_state.has_saved_max_mhz && pEcoLpm.next_state.saved_cpu_cap_mhz == 1800);
        opd2404_perf_commit(&st, &pEcoLpm, true);

        // 1c) 切回均衡档但仍开系统 LPM：放宽至 LPM 甜点 1800 MHz
        PadPerfPlan pLpmOnly = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_BALANCED, /*system_lpm=*/true, /*thermal_level=*/0,
            /*have_lpm=*/true, /*cur_lpm=*/1,
            /*have_cpu=*/true, /*cur_cpu_mhz=*/1600,
            /*have_gpu=*/true, /*cur_gpu_level=*/OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(!pLpmOnly.defer_commit);
        assert(pLpmOnly.write_cpu_cap && pLpmOnly.cpu_cap_mhz == OPD2404_LPM_CPU_SWEETSPOT_MHZ);
        assert(pLpmOnly.cpu_cap_mhz == 1800);
        opd2404_perf_commit(&st, &pLpmOnly, true);

        // 1d) 关闭系统 LPM 回到均衡档：无损还原 1800 与 GPU=0
        PadPerfPlan pRestore = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_BALANCED, /*system_lpm=*/false, /*thermal_level=*/0,
            /*have_lpm=*/true, /*cur_lpm=*/1,
            /*have_cpu=*/true, /*cur_cpu_mhz=*/1800,
            /*have_gpu=*/true, /*cur_gpu_level=*/OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(!pRestore.defer_commit);
        assert(pRestore.effective_profile == PAD_PERF_PROFILE_BALANCED);
        assert(pRestore.write_lpm_flag && pRestore.lpm_flag == 0);
        assert(pRestore.write_gpu && pRestore.gpu_max_level == 0);
        opd2404_perf_commit(&st, &pRestore, true);
        assert(!st.active_cap && !st.cpu_cap_overridden && !st.has_saved_max_mhz);
    }

    // 2. 用户显式配置原值 0（关闭系统 LPM CPU 限频）：
    //    开启 Eco（1600 MHz）必须经 has_saved_max_mhz 准确保存原值 0；
    //    叠加系统 LPM 保持 1600 MHz；退出 Eco 仅剩系统 LPM 或回到均衡档均精准无损还原 0。
    {
        PadPerfState st;
        opd2404_perf_init(&st);

        PadPerfPlan pEco = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_ECO, false, 0,
            true, 0, true, 0, true, 0);
        assert(pEco.write_cpu_cap && pEco.cpu_cap_mhz == 1600);
        assert(pEco.next_state.has_saved_max_mhz && pEco.next_state.saved_cpu_cap_mhz == 0);
        opd2404_perf_commit(&st, &pEco, true);

        // 叠加系统 LPM：保持 1600 MHz 且不丢失原值 0
        PadPerfPlan pEcoLpm = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_ECO, true, 0,
            true, 1, true, 1600, true, OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(!pEcoLpm.write_cpu_cap);
        assert(pEcoLpm.next_state.applied_cpu_cap_mhz == 1600);
        assert(pEcoLpm.next_state.has_saved_max_mhz && pEcoLpm.next_state.saved_cpu_cap_mhz == 0);
        opd2404_perf_commit(&st, &pEcoLpm, true);

        // 退出 Eco 仅剩系统 LPM（用户原本关闭 LPM CPU 限频 = 0）：精准还原 0
        PadPerfPlan pLpmOnly = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_BALANCED, true, 0,
            true, 1, true, 1600, true, OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(pLpmOnly.write_cpu_cap && pLpmOnly.cpu_cap_mhz == 0);
        opd2404_perf_commit(&st, &pLpmOnly, true);
        assert(!st.cpu_cap_overridden && !st.has_saved_max_mhz);

        // 再次进入 Eco+LPM 后直接退至均衡非 LPM：精准还原 0
        PadPerfPlan pEco2 = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_ECO, true, 0,
            true, 1, true, 0, true, OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(pEco2.write_cpu_cap && pEco2.cpu_cap_mhz == 1600);
        assert(pEco2.next_state.has_saved_max_mhz && pEco2.next_state.saved_cpu_cap_mhz == 0);
        opd2404_perf_commit(&st, &pEco2, true);

        PadPerfPlan pOut = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_BALANCED, false, 0,
            true, 1, true, 1600, true, OPD2404_PERF_ECO_GPU_MAX_LEVEL);
        assert(pOut.write_cpu_cap && pOut.cpu_cap_mhz == 0);
        opd2404_perf_commit(&st, &pOut, true);
        assert(!st.active_cap && !st.cpu_cap_overridden && !st.has_saved_max_mhz);
    }

    // 3. 用户原本已设更严格上限 1400 MHz 时，Eco+LPM 既不拔高也不覆写
    {
        PadPerfState st;
        opd2404_perf_init(&st);

        PadPerfPlan p = opd2404_perf_plan(
            &st, PAD_PERF_PROFILE_ECO, true, 0,
            true, 0, true, 1400, true, 2);
        assert(!p.defer_commit);
        assert(!p.write_cpu_cap);
        assert(!p.write_gpu);
        assert(!p.next_state.cpu_cap_overridden);
        assert(!p.next_state.has_saved_max_mhz);
    }

    std::puts("PASS: pad_power_policy_eco_lpm_test");
    return 0;
}
