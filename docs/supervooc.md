<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# 一加平板 Pro 充电验证记录

范围为 OPD2404 / SM8650 的 macOS 板级驱动。当前完成主机模拟，未完成本版内核构建、刷机或实机功率验收。请勿将本页作刷机或快充放行依据。

## 小米 100 W 套装能验证什么

头线配套仍需平板与充电头支持相同协议。以[小米 MDY-19-ER 官方规格](https://www.mi.com/global/product/xiaomi-100w-charging-combo-type-a/specs/)为例，铭牌有 11 V / 6.1 A 一档，列出的兼容协议是 QC、PD、PPS。不能据此判断支持 SUPERVOOC，也不能假设手头的充电头就是这一款。可在设备操作结束后核对铭牌型号及接口。

- 能确认 PD 或 QC 时，[主充策略](../package/PadPmicGlink.cpp)可以按条件请求普通 9 V，当前输入限流目标最多 2 A，即标称 18 W。没有协议证据时保留普通供电。当前没有可编程 PPS 调压闭环，也没有小米私有协议支持。
- 要验证 SUPERVOOC，需另有已确认兼容的充电头和配套线缆作为对照。记录系统版本、头线型号、起始电量与温度、运行期间协议及功率。电脑 USB 数据口和 OTG 供电不能用作壁充对照。
- 当前双泵软件窗口为单路 VBUS 不超过 10.5 V、合计输入不超过 6.1 A。两项相乘得到 64.05 W 算术上界。原厂寄存器配置的 VBUS 过压保护标称 10 V，实际工作点还受电芯电压、温度、协议和线损约束。不能将上界、型号额定值或请求码当成设备实测值。

## 本版实现

| 场景 | 驱动行为及依据 |
| --- | --- |
| 两颗 SC8547A | 只对 ID 为 0x67 的器件操作。初始化最多尝试三次，已识别的一路先关闭。型号错误或无法确认停泵时停止。参考[原厂双泵拓扑与曲线](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/kernel_platform/qcom/proprietary/devicetree/oplus/oplus_chg/oplus-chg-23926.dtsi#L889-L964)。 |
| 主从配置 | 按 A 版分别使用 REG07 的 00/80 和 01/81，确认 REG06 实际转换及欠流保护。校验电池、总线过压和 ADC 使能。参考[主泵](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/vendor/oplus/kernel/charger/v2/ufcs_ic/oplus_hal_sc8547a.c#L1170-L1191)及[从泵](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/vendor/oplus/kernel/charger/v2/voocphy/phy/oplus_sc8547_slave.c#L478-L498)。 |
| 普通 PD/QC | 按[主泵](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/vendor/oplus/kernel/charger/v2/ufcs_ic/oplus_hal_sc8547a.c#L1220-L1232)和[从泵](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/vendor/oplus/kernel/charger/v2/voocphy/phy/oplus_sc8547_slave.c#L541-L551)配置 REG04 为 0x50 并回读。原先把设备树的电池过压字段 0x36 写给总线，对应 8.7 V。详见[寄存器定义](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/vendor/oplus/kernel/charger/v2/voocphy/phy/oplus_sc8547.h#L66-L76)。9 V 请求前还要验证主充限流回读已降至 500 mA 以内。 |
| 主充交接 | 5 V 初始配置最多等待 2 秒，确认限流和浮充电压。识别窗口 4 秒，挂起主充有独立的 1.5 秒确认窗口。挂起命令成功后还要看到限流为零且电流接近零。中断时撤销未发出的挂起命令，已发出的走恢复流程。 |
| 延迟与回退 | 参考一加平板 2 Pro 的[延迟再次询问](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/1f32a375685b49d2efda75b0595c3e7495186007)和[无回复时释放端口](https://github.com/yzddmr6/onepluspad-2pro-macos/commit/880d50458c3b9ed6ed68d4a1459b89a8bb3822d0)。仅在已完成识别、等待主充挂起时允许延迟询问，仍受绝对截止时间约束。正常通信超时仍为 650 ms。零有效回复时不重复抢占端口。 |
| 双泵与降额 | 首次请求最多 1 A，单泵最多 3 A。双路转换和分流确认后，依据新采样每步最多增加 300 mA。单路超过 3.5 A 立即收紧请求，合计超过 6.1 A、泵温读取失败或数据过期时停泵。电量达到 75% 和 85% 逐档收紧，90% 退出直充，用户设定更低时优先执行。策略只取[原厂曲线](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/kernel_platform/qcom/proprietary/devicetree/oplus/oplus_chg/oplus-chg-23926.dtsi#L999-L1117)的保守子集。 |

**仍缺失的保护证据**　原厂通过[独立 ADC 通道](https://github.com/OnePlusOSS/android_kernel_modules_and_devicetree_oneplus_sm8650/blob/11fc75bcb92d08e75a3d3e5bd2ac4c8bc09770cc/kernel_platform/qcom/proprietary/devicetree/oplus/oplus_chg/oplus-chg-23926.dtsi#L1309-L1390)采集 USB、电池连接器和 MOS 温度。当前移植只利用电池计量和两颗泵芯片温度，未接入这些独立测温通道。需核实实板 ADC 所有权、校准、断线判定和温升停充，再做持续高功率验证。禁止用电池温度代填连接器温度。

## 只读诊断

仅在已经运行对应板级 macOS 内核的平板上读取。系统降级、刷写和重启阶段不采集。Android 没有这个 sysctl。

```sh
sysctl -n hw.opd2404_charger_status > charge.txt
```

可将多次快照按时间顺序保存在同一文本中，也可以依次传入多个文件。电脑上离线解析不访问设备。

```sh
python -X utf8 -B scripts/pad_charge_report.py charge.txt
python -X utf8 -B scripts/pad_charge_report.py charge.txt --json
```

| 字段 | 含义 |
| --- | --- |
| `st` | 4 为已初始化。负值依次为 −1 引脚、−2 时钟、−3 总线或器件缺失、−4 型号错误、−5 停泵或配置回读失败、−6 工作线程未启动。 |
| `session`、`valid_frames`、`reason` | 当前探测是否活动、最近一次探测的有效帧数、最近故障。超时且零帧只能说明未收到有效响应。 |
| `rated_w`、`code` | 识别出的型号额定功率与请求码。61 表示请求上限 6100 mA。 |
| `confirmed`、`die_dc` | 主泵和从泵转换状态，1/1 表示双路确认。芯片温度单位为 0.1 °C。 |
| `input_mw` | 泵模式下将两路 VBUS × IBUS 分别计算后相加。普通模式从有效的 USB 电压、电流计算。无有效读数时不计入峰值。 |

## 可复现的主机验证

```sh
python -X utf8 -B -m unittest tests.test_power_sleep_2w_and_svooc tests.test_supervooc_session tests.test_pad_charge_report
```

联合用例复用驱动中的策略、交接和工作循环，用模拟总线、寄存器、时钟及供电端替代硬件。示例将两路输入均设为 8152 mV、3000 mA，得到 48.912 W。它验证不同字段的来源和单位。模拟不覆盖真机 I²C 时序、实际适配器互操作、NTC 校准或续充温升。
