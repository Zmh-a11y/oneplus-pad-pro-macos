<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# 一加平板 Pro 兼容性排查与 2 Pro 修复对照

本轮基线为 `1da3143`，版本文件为 `0.6.70`。调查对象是 OPD2404 的板级源码和安装链路。参照 [2 Pro 仓库的功能说明](https://github.com/yzddmr6/onepluspad-2pro-macos)、[1.1.0 更新记录](https://github.com/yzddmr6/onepluspad-2pro-macos/blob/main/CHANGELOG.md)及下列提交。两代平板的 SoC、GPU、无线芯片、外设与启动布局都有差异。这里只移植可验证的条件和流程，保留本机硬件表、16 KiB 页、分区布局与电源限制。

**当前结果仅在源码和主机回归中成立。** 上游发行包、论坛截图和这份本地工作区代表不同构建。未生成镜像或刷机，普通在线安装会下载发行版预编译件。未取得问题设备的日志，不能仅凭苹果标志断定卡在哪个模块。

## 对照后落地的修改

| 环节 | 2 Pro 的处理 | 本机采用的做法和验证范围 |
| --- | --- | --- |
| 引导画面与菜单 | [显示缩放](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/8adcd9662fd8acf0bc572e0d4f740c5ba4b5893e)、[菜单看门狗](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/ea9b0af363d78465078071da52ab78d529ba8f5e) | 只对原生 3000×2120、32 位且未指定缩放的面板设置 2×，保留旋转与行跨度。等待输入前刷新看门狗。计时器或事件失败时仍能用实体键，确认超时可取消。 |
| 安装与试启动 | [写入后校验](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/a2d3a8acf866e66d9855b9bba37a0691a3965526)、[统一试启动](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/1daefc5e80f79091a4d87b2f032ef9ef835234b3) | [组装器](../installer/assemble.py)核对关键元数据失效、发布的写入长度、落盘及回读。GPT 短写中止，Recovery 试启动要与预期匹配。本机没有照搬常驻安装器分区方案。 |
| 合盖误触 | [合盖后停用触控和笔](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/5d7229a54befafdd4f37c872b8ac83462125d6b6) | [触控循环](../package/PadTouchGpio.inc)读取防抖后的霍尔状态，合盖时释放触点并抑制笔、手势和误唤醒。尊重用户关闭合盖休眠的设置。外接显示器和真笔待测。 |
| 视频与高刷 | [视频夹杂界面重绘](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/3b47a26e7951103e2ed6e8d33bb5f15270974c6d)、[区分负载](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/c457af4a146a926ff89837d91d87a1f9b753f421) | [A750 调频](../package/PadA750Dcvs.inc)对低负载连续提交按采样时长和屏幕刷新率判断。短时突发、漏帧和高负载保留快速响应。未改电压和频率上限，未测帧率或续航。 |
| 蓝牙耳机 | [等待回复](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/c98454b044f72acd112cb1fb792dafaeddb489a9)、[发送堵塞时等待中断](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/140c90ea7b02afd40d731e578a44ef127d986a8b)、[H4 超长帧](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/6728e8517ee2aefb9539c86693694a2f4010d29f) | [WCN7850 传输层](../package/PadBluetooth.cpp)减少半帧和等待回复时的轮询，修正拥堵恢复、超时回复和被拒绝命令的状态更新。主机覆盖 4400 字节帧、16 KiB 缓冲、9000 字节超长帧后恢复，耳机配对、A2DP 播放和 HFP 通话仍待测。 |
| 音频 | [有符号样本舍入](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/5e7578b7cf5ce973b3d32d41c594bd4bb1c3a05c) | [DSP](../package/PadAudioDsp.c)修正负数偏差，遍历全部 65,536 个 16 位样本。本地另修正 [HAL](../drivers/PadAudioHal/PadAudioPlugIn.c)在采集通路未就绪时公布麦克风的问题。输出独立保留，录放音与声道仍待实测。 |
| AirDrop 与 Wi-Fi | [按需处理 AWDL 事件](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/fe34b3cb8c2433d885074f3c9698c447b50a6be9)、[按需申请 DMA](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/6483dc1e7c6fb8e290260cd675c7632a30f5e004) | [本机 AWDL](../package/PadWifiAwdl.cpp)在无线启动失败后按 250、500、1000、2000、4000 毫秒退避，成功、关闭或睡眠时重置。保留首个时钟校准事件并忽略关闭后的迟到事件。本机用 ath12k，未照搬另一款芯片的 DMA 或固件操作。 |

## 本机还发现了什么

- **苹果标志停留。** 固件计数、内核心跳、数据设备枚举、首次显示提交和用户会话分开记录。双槽写后回读，损坏或写失败时保护回退路径。UFS 探测有限重试，校验失败不能当作写入许可。用户态不再仅凭 WindowServer 的 PID 清零。见[诊断说明、阈值与示例命令](boot-diagnostics.md)。
- **快充。** [SC8547](../package/PadSc8547.cpp)保留未知型号，电荷泵模式不从 USB 上限补算额定功率。[状态栏](../userland/pad-companion/CompanionPolicy.h)优先使用输入遥测，没有输入读数时保留独立的电池功率。后续已修正 SC8547A 配置和握手时序，补充双泵升流、保护回退及[只读功率诊断](supervooc.md)。本版只有主机模拟，缺少独立连接器测温和实机验收，未实现 PPS 调压。
- **系统更新。** [项目更新器](../installer/macos_online_update.py)面向板级组件。Apple 系统在线升级仍未适配，2 Pro 的功能表也列为不支持。维护环境有请求生成逻辑和策略测试，未找到当前固件自动读取 `EFI/MAINT/oneshot.req` 并加载维护镜像的完整路径，不能依赖它救援。
- **AirDrop。** 本地有 AWDL 和协议入口，仍有未完成的处理分支。2 Pro 文档要求双方可被所有人发现，本机尚未做发现、双向收发、传输后普通 Wi-Fi 与睡眠恢复验证。现有 Wi-Fi、磁吸键盘、触控板、Safari、微信也没有本轮实机结论。
- **休眠、手电筒与相机。** [配置](../board.toml)和[预编译校验](../installer/prebuilt.py)默认要求 `sleep-disabled=1`，处理器空闲、熄屏和整机深睡需要分别验收。[常亮手电筒](../package/PadCamera.cpp)只配置 ch0 和 ch1，不能按硬件通道总数推断四路都工作。[虚拟 UVC](../package/PadVirtualUvc.cpp)的 720p 输出和镜头切换不能证明双摄可并发工作。
- **其他底层路径。** 前一轮的 UFS 完成通知、旋屏、刷新率、Core Image、缓存和异步 I/O 修改见[兼容层明细与复测](compatibility-optimizations.md)。外接显示的旧接口和平台电源的部分路径仍有显式保护分支，未在没有调用证据时移除。

## 全仓扫描与构建缺口

按 Git 文件清单扫描主仓，核对 Python 语法、JSON、TOML、plist、相对文档链接、引用路径、补丁顺序和板级弱符号。检查不包含生成后机器码或真机时序。259 个 Python 文件、19 个 plist、18 个 JSON 和 6 个 TOML 解析通过。配套目录的 56 个 Git 仓库逐个核对提交和树对象，全部与清单一致。上游锁定清单 12 项与安装环境 61 个包的清单校验通过。

| 发现 | 影响与处置 |
| --- | --- |
| 配套源码在相邻目录，12 个锁定项的默认路径均未映射 | 版本一致仍不能直接按默认路径完整构建。核验时显式使用配套源码及临时副本，未改独立上游目录。 |
| 参考 XNU 为 10063，目标补丁使用 12377.121.6 | 不能把参考树当作目标内核。部分 LLVM 和 Mesa 检出不完整，需在构建环境准备目标源码。 |
| 缺少 GOP 实机记录、APFS 布局记录、Linux 镜像工具记录、完整内核配置和已验证根卷输入 | [内核构建脚本](../scripts/build_pad_storage_kernel.py)和[镜像准备](../scripts/prepare_pad_images.py)有真实输入依赖。没有伪造设备参数或绕过校验。 |
| `porting.toml` 有 19 个领域，其中 3 个为 planned | 密钥状态与打包有部分实现，蜂窝没有匹配驱动。已将落空的网络通配符替换为实际 Wi-Fi、AWDL 等文件，并登记诊断入口。 |
| 生成文件、补丁符号和旧文档路径 | 探针镜像和 ath12k 回调在构建时生成。CPU 空闲、调度与背光入口由 XNU 补丁或初始化别名提供。旧文档的 `drivers/PadNativeMetal` 应结合独立 NativeMetal 源码查看。 |

下一次设备验证优先保留可用的上一版本，分别核对冷启动、首次设置、手动登录、自动登录和回退，再验证音频、蓝牙、合盖、普通 Wi-Fi、AWDL 和电源。图形性能按[原有验收标准](gpu-acceptance-criteria.md)单独进行。

## 主机回归记录

主仓文件清单共 922 个文件。以下定向回归在同一轮共执行 111 项，109 项通过，2 项由测试自身跳过。实际 PM4 包测试需要 Linux 与 Clang，Core Image 请求的运行时测试需要 macOS 和显式启用。之后对面板、触控、启动报告、蓝牙和音频重跑 20 项均通过，重跑不重复计数。

复测需正确配置 Python、C11、C++17、Git 和 sh，环境变量 `UNIXNU_NATIVE_METAL` 指向匹配的 NativeMetal 检出目录。此次在 Windows 使用 Clang 的 x86_64 MSVC 目标，音频测试从套件内锁定的 LLVM 源码提取原版 `stdatomic.h` 放入临时包含路径。以下为 POSIX shell 写法。

```sh
python3 -X utf8 -B -m unittest \
    tests.test_boot_report \
    tests.test_touch_wake_recovery \
    tests.test_pad_boot_bridge \
    tests.test_pad_ufs_boot \
    tests.test_pad_ufs_completion \
    tests.test_v0653_boot20_regressions \
    tests.test_boot_session_health \
    tests.test_boot_metadata_commit \
    tests.test_pad_awdl_airdrop \
    tests.test_wave1_kernel_guards.Wave1KernelGuardsTests.test_5_sysctl_suser_thermal_cap_camera_lock_and_dirent_bounds \
    tests.test_wave1_kernel_guards.Wave1KernelGuardsTests.test_6_boot_switch_hardening \
    tests.test_track2_bt_audio \
    tests.test_pad_bluetooth_shim \
    tests.test_boot_handoff_policy \
    tests.test_power_sleep_2w_and_svooc.PowerSleepTest.test_storage_and_battery_contracts \
    tests.test_native_wifi_menu_and_sleep.NativeWifiMenuAndSleepTests.test_patches_board_power_and_ath12k_invariants \
    tests.test_caihong_status_bento \
    tests.test_auto_rotate_policy \
    tests.test_pad_aio_vectors \
    tests.test_xnu_darwin26_contract.Darwin26PatchTests \
    tests.test_pad_ufs_recover.UfsReset.test_partitions_share_recovery \
    tests.test_pad_ufs_recover.UfsReset.test_sequence \
    tests.test_wave1_kernel_guards.Wave1KernelGuardsTests.test_xnu_patch_order_and_context \
    tests.test_display_mode_contract.DisplayModes.test_24bpp_link_cannot_negotiate_hdr \
    tests.test_panel_refresh_policy \
    tests.test_native_metal_patches \
    tests.test_wave4_kernel_display_sleep_codex_r1.Wave4KernelDisplaySleepCodexR1Tests.test_wave4a_idle_30hz_and_pen_120hz_sysctls_and_hooks \
    tests.test_wave5_kernel_charge_crashlog_lifecycle.Wave5KernelChargeCrashlogLifecycleTests.test_cross_end_panel_auto_min_hz_accepts_30_60_120 \
    tests.test_wave6_kernel_pen_audio_hardening.Wave6KernelPenAudioHardeningTests.test_pen_status_sysctl_and_dual_screen_internal_binding \
    tests.test_wave6_kernel_pen_audio_hardening.Wave6KernelPenAudioHardeningTests.test_codex_r2_kernel_and_driver_closure \
    tests.test_media_playback \
    tests.test_wave4_kernel_display_sleep_codex_r1.Wave4KernelDisplaySleepCodexR1Tests.test_codex_r1_16_audio_hal_seqlock_init_and_fallback \
    tests.test_wave4_kernel_display_sleep_codex_r1.Wave4KernelDisplaySleepCodexR1Tests.test_codex_r1_13_boot_healthy_same_pid_and_clear_retry \
    tests.test_upstream_sync_userland.UpstreamSyncUserlandTests.test_audio_hal_readonly_data_sources
```
