<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# OPD2404 兼容层优化与复测

后续排查见[启动诊断](boot-diagnostics.md)和[一加平板 2 Pro 修复对照](compatibility-audit.md)。

本次修改基于主仓 `1da3143`，沿用原生 16 KiB 页和 arm64e。板级补丁在构建副本中应用，独立的 UniXNU、ShengUfs 和 NativeMetal 检出目录保持原样。

## 行为变化

| 范围 | 处理方式 | 复测重点 |
| --- | --- | --- |
| 刷新率 | 面板接受时序后再提交自动或固定策略。同频切换也重新发布属性。 | 空闲 30 Hz 请求固定 120 Hz 时注入忙碌或超时，确认失败后自动提频仍可用。反向切换失败应保留固定档。 |
| 手写笔 | 相同范围状态只通知一次。临时切到 120 Hz 后保留原固定档，离笔恢复遇忙时有限重试。长录屏、退帧和唤醒另有事件触发。用户主动改档优先。 | 固定 60 和 144 Hz 分别测试连续落笔、离笔时换帧或录屏、书写中主动改档和睡眠恢复。 |
| UFS | 同步和异步请求按本次响应的剩余字节数判定。无请求时等待事件，成功提交唤醒，存在未完成请求时按 2 ms 的绝对期限检查遗漏的完成中断。 | 混合正常和短传输，覆盖提交与睡眠交错、持续中断、丢中断、复位和每个请求只完成一次。 |
| Core Image | 在进程内编译服务或工作槽不可用时，用系统原生函数走系统滤镜链接接口。保留正常的编译错误，拒绝跨设备函数。 | 两种编译路径分别建库并检查输出，服务不可用与着色器语法错误分开测试。 |
| 拼接库缓存 | 每设备保留最多 64 个成功结果，按最近使用顺序淘汰。合并同键并发请求，失败可重试，清理后旧请求不回填。编译线程重入时允许命中，避免等待原调用方。 | 并发同键、构建失败、内存压力清理、锁外析构、同线程和跨工作线程重入。 |
| 旋屏 | 自动旋转保留 100 ms 采样。方向稳定锁定、键盘吸合或显示休眠时，3 s 检查一次。显示重配置、会话切换、唤醒、键盘和偏好变化触发即时检查。 | 连续锁定和解锁、键盘拆装、唤醒及外接屏重配置，验证触控方向同步和后台唤醒次数。 |
| 向量异步 I/O | `aio_readv`、`aio_writev` 及对应 `lio_listio` 操作在提交时复制向量描述符，共用原有 AIO 队列及 VFS 的向量操作。 | 短读、零长度片段、超限、追加写、取消、队列拒绝、信号与 kevent 完成通知。 |

向量接口参照 [Darwin SDK 的 aiocb 与列表操作定义](https://github.com/ziglang/zig/blob/18ce961fca33704095d3d09ddbc34703164812d0/lib/libc/include/any-darwin-any/sys/aio.h#L65-L117) 和 [macOS aio_readv 手册](https://keith.github.io/xcode-man-pages/aio_read.2.html)。补丁针对 [XNU 12377.121.6 的队列实现](https://github.com/apple-oss-distributions/xnu/blob/ac9718fb1af618d5ce8678d0dc6e8a58f252216f/bsd/kern/kern_aio.c)，须在系统配置的 `darwin26-syscalls.patch` 之后应用。本地默认的 `refer/xnu` 是较早的 10063 版，不能用它验证本补丁。

## 主机复测

在主仓根目录运行，需设置 `UNIXNU_NATIVE_METAL` 指向锁定的 NativeMetal 检出目录。C/C++ 模拟需要主机编译器。下列命令使用 POSIX shell，Windows 上可用 Python 的相同模块名分组执行。

```sh
python3 -X utf8 -B -m unittest -v \
  tests.test_auto_rotate_policy \
  tests.test_pad_aio_vectors \
  tests.test_xnu_darwin26_contract.Darwin26PatchTests \
  tests.test_pad_ufs_recover.UfsReset.test_partitions_share_recovery \
  tests.test_pad_ufs_recover.UfsReset.test_sequence \
  tests.test_wave1_kernel_guards.Wave1KernelGuardsTests.test_xnu_patch_order_and_context \
  tests.test_display_mode_contract.DisplayModes.test_24bpp_link_cannot_negotiate_hdr \
  tests.test_panel_refresh_policy \
  tests.test_pad_ufs_completion \
  tests.test_native_metal_patches \
  tests.test_wave4_kernel_display_sleep_codex_r1.Wave4KernelDisplaySleepCodexR1Tests.test_wave4a_idle_30hz_and_pen_120hz_sysctls_and_hooks \
  tests.test_wave5_kernel_charge_crashlog_lifecycle.Wave5KernelChargeCrashlogLifecycleTests.test_cross_end_panel_auto_min_hz_accepts_30_60_120 \
  tests.test_wave6_kernel_pen_audio_hardening.Wave6KernelPenAudioHardeningTests.test_pen_status_sysctl_and_dual_screen_internal_binding \
  tests.test_wave6_kernel_pen_audio_hardening.Wave6KernelPenAudioHardeningTests.test_codex_r2_kernel_and_driver_closure
```

Windows 主机使用 Clang 19 和 MSVC 2022 分组运行上述 35 项，33 项通过。两项跳过的是 Linux 专用 PM4 顶点取数测试和需要 macOS AIR 宿主程序的真实 Core Image 链接测试。另对锁定的 XNU 四个相关文件按顺序应用补丁，检查反向应用，并用打补丁后的函数重跑向量测试。完整 XNU 的其他源码契约需提供 `OPD2404_XNU_TREE`，指向已经应用全部补丁的源树。

缓存测试每轮依次访问固定的 32 个键和 1 个新键，共 128 轮。旧策略模拟出现 256 次未命中，新缓存头文件在同序列下调用构建函数 160 次。工作集始终小于容量时两者差异可能很小。这项实验没有测量 GPU 帧率、实际着色器耗时或续航。

## 尚待验证

尚未构建完整内核、用户态组件和安装镜像。主机模拟不能确认实际硬件时序、跨进程编译服务、应用兼容性或功耗。真机 GPU 验收仅在明确要求后执行，按 [GPU 验收标准](gpu-acceptance-criteria.md) 对比同温、同画质表现，并检查 WindowServer、GPU 重置和显示压缩状态。
