# SPDX-License-Identifier: BSD-2-Clause-Patent
"""只读解析一加平板 Pro 的 hw.opd2404_charger_status 快照。"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


KEY = "hw.opd2404_charger_status"
MODES = ("电池或未分类", "USB SDP", "USB CDP", "USB DCP", "USB-C",
         "PD 5 V", "PD 9 V", "QC 5 V", "QC 9 V", "SUPERVOOC", "VOOC 类型（主充）")
FAULTS = ("正常", "端口角色变化", "协议超时", "电量计读数无效", "充电策略限制",
          "I²C 通信失败", "电荷泵保护", "协议帧异常", "主充交接失败", "停泵失败", "初始化失败")
STAGES = {-1: "引脚配置失败", -2: "时钟配置失败", -3: "总线或电荷泵缺失",
          -4: "芯片型号不匹配", -5: "停泵或保护寄存器回读失败", -6: "工作线程未启动"}
NOTICE = ("快照无法确认充电头或线缆品牌。小米 100 W 等标称值、VOOC 型号额定值和请求档位"
          "均不能代替实测输入。峰值只覆盖本次提供的样本。")


def fields(line, keys):
    result = {}
    for token in line.split():
        key, _, value = token.partition("=")
        if key not in keys:
            continue
        if key in result:
            raise ValueError(f"快照含有重复字段 {key}")
        if key == "confirmed":
            if not re.fullmatch("[01]/[01]", value):
                raise ValueError("双路确认字段无效")
            result[key] = value
        elif key in ("valid", "model"):
            if not re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{1,8}", value):
                raise ValueError(f"十六进制字段 {key} 无效")
            result[key] = int(value, 16)
        else:
            if not re.fullmatch(r"-?[0-9]{1,10}", value):
                raise ValueError(f"数值字段 {key} 无效")
            result[key] = int(value)
    return result


def sample(pmic, sc):
    p = fields(pmic, {"valid", "online", "up", "mode", "fastchg", "usb_uv", "usb_ua", "therm_susp"})
    s = fields(sc, {"st", "pumps", "slv", "session", "confirmed", "input_mw", "off_err", "reason",
                    "code", "model", "rated_w", "valid_frames"})
    mode = p.get("mode")
    if mode is None or not 0 <= mode < len(MODES):
        raise ValueError("缺少可识别的充电模式")
    v = re.search(r"\bvooc\(phase=\d+/[\w-]+,fault=(\d{1,3})/[\w-]+,retries=\d+,mw=(\d{1,10})\)", pmic)
    otg = re.search(r"\botg\(([^)]*)\)", pmic)
    source = bool(otg and re.search(r"(?:^|,)(?:on|request|boost)=1(?:/|,|$)", otg[1]))
    valid = p.get("valid", 0)
    online = bool(valid & 1) and p.get("online") == 1 and p.get("up", 1) == 1 and not source
    # The two drivers are read under separate locks. A hardware protection
    # event must not be hidden by a simultaneous negotiation timeout.
    fault = (int(v[1]) if v else 0) or s.get("reason", 0)
    if s.get("off_err") == 1 or 9 in (fault, s.get("reason")):
        fault = 9
    elif 6 in (fault, s.get("reason")):
        fault = 6
    frames = s.get("valid_frames")
    active = s.get("session") == 1
    notes = []
    if source:
        notes.append("检测到 OTG 供电，排除本机输出")
    elif not online:
        notes.append("未接电或缺少有效的在线状态")
    if p.get("fastchg") == 0:
        notes.append("快充开关已关闭")
    if p.get("therm_susp") == 1:
        notes.append("温控已暂停充电")
    if sc == "sc8547=uninit":
        notes.append("电荷泵未初始化")
    stage = s.get("st")
    if stage in STAGES:
        notes.append(f"直充不可用，{STAGES[stage]}（{stage}）")
    if online and fault == 2 and frames == 0 and not active:
        notes.append("最近一次 VOOC 探测超时且没有有效回复，未确认 SUPERVOOC")
    elif fault:
        why = FAULTS[fault] if 0 < fault < len(FAULTS) else "未知故障"
        notes.append("直充故障记录为" + why)
    if active and not s.get("pumps"):
        notes.append("直充握手中，尚未确认电荷泵输入")
    measured = origin = rated = model = code = dual = None
    confirmed = s.get("confirmed")
    identified = online and active and stage in (None, 4) and (frames or 0) > 0 and not fault
    if identified:
        if 0 < s.get("model", 0) <= 255 and 0 < s.get("rated_w", 0) <= 255:
            model, rated = s["model"], s["rated_w"]
        if 0 < s.get("code", 0) <= 61:
            code = s["code"]
    if online and mode == 9:
        if identified and s.get("pumps") == 1:
            if confirmed is not None:
                dual = confirmed == "1/1" and s.get("slv") == 1
            if (confirmed in ("1/0", "1/1") and 0 < s.get("input_mw", 0) <= 67000
                    and p.get("therm_susp") != 1):
                measured, origin = s["input_mw"], "pump_adc"
        elif (stage in (None, 4) and not {"session", "confirmed", "valid_frames", "rated_w", "input_mw"}.intersection(s)
              and s.get("pumps") == 1 and v and not fault and p.get("therm_susp") != 1 and 0 < int(v[2]) <= 67000):
            measured, origin = int(v[2]), "legacy_pump"
        if measured is None:
            notes.append("直充读数未获确认，本条不计入峰值")
    elif online and mode:
        # PadBatteryField indexes 8 and 9 are voltage and current in µV/µA.
        uv, ua = p.get("usb_uv", 0), p.get("usb_ua", 0)
        if s.get("pumps") or s.get("off_err"):
            notes.append("主充与电荷泵状态不一致，本条不计入峰值")
        elif valid & 0x300 == 0x300 and 0 < uv <= 11000000 and 0 < ua <= 6100000:
            measured, origin = uv * ua // 1_000_000_000, "usb_vi"
        else:
            notes.append("没有有效的 USB 输入电压和电流")
    return dict(mode=mode, protocol=MODES[mode], input_mw=measured, source=origin,
                request_code=code, request_ma=code * 100 if code else None,
                dual_confirmed=dual, valid_frames=frames, vooc_model=model,
                rated_w=rated, fault=fault, notes=notes)


def parse(text):
    rows, pmic, sc = [], None, ""
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip().removeprefix(KEY + ":").strip()
        if not line:
            continue
        if line.startswith("OPD2404 pmic:"):
            if pmic:
                rows.append(sample(pmic, sc))
            pmic, sc = line, ""
        elif (line.startswith("sc8547:") or line == "sc8547=uninit") and pmic and not sc:
            sc = line
        elif line == "pending":
            raise ValueError("驱动尚未返回充电状态，请稍后重新采样")
        else:
            raise ValueError(f"请提供 sysctl -n {KEY} 的完整输出")
    if not pmic:
        raise ValueError("快照为空")
    rows.append(sample(pmic, sc))
    return rows


def summarize(rows):
    peak = max((i for i, row in enumerate(rows) if row["input_mw"] is not None),
               key=lambda i: rows[i]["input_mw"], default=None)
    return dict(sample_count=len(rows), peak_sample=peak + 1 if peak is not None else None,
                peak_input_mw=rows[peak]["input_mw"] if peak is not None else None,
                samples=rows, notice=NOTICE)


def render(report):
    lines = []
    for i, row in enumerate(report["samples"], 1):
        power = "未确认"
        if row["input_mw"] is not None:
            origin = {"usb_vi": "USB 电压 × 电流", "pump_adc": "电荷泵总输入", "legacy_pump": "旧版泵读数"}
            power = f'{row["input_mw"] / 1000:.3f} W（{origin[row["source"]]}）'
        dual = {None: "未知", True: "已确认", False: "未确认"}[row["dual_confirmed"]]
        request = f'{row["request_code"]}（{row["request_ma"]} mA）' if row["request_code"] else "未确认"
        rating = f'型号 0x{row["vooc_model"]:02x}，额定 {row["rated_w"]} W' if row["rated_w"] else "未确认"
        lines.extend([f'样本 {i}　驱动模式 {row["protocol"]}　输入 {power}',
                      f"  VOOC 请求档 {request}　双路 {dual}　适配器 {rating}"])
        if row["valid_frames"] is not None:
            lines.append(f'  最近一次探测记录了 {row["valid_frames"]} 个有效回复')
        lines.extend("  " + note for note in row["notes"])
    watt = report["peak_input_mw"]
    lines.append("样本峰值未确认" if watt is None else f'样本峰值 {watt / 1000:.3f} W，见样本 {report["peak_sample"]}')
    return "\n".join([*lines, NOTICE])


def read_local():
    if sys.platform != "darwin":
        raise ValueError("--local 仅适用于已运行该内核的 macOS 平板")
    try:
        return subprocess.run(["/usr/sbin/sysctl", "-n", KEY], capture_output=True,
                              text=True, check=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("无法读取本机充电状态，请确认板级内核已加载") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="一个或多个纯文本文件，- 表示标准输入")
    parser.add_argument("--local", action="store_true", help="只读查询本机 macOS 的充电状态")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    if bool(args.files) == args.local:
        parser.error("请提供快照文件或单独使用 --local")
    try:
        rows = parse(read_local()) if args.local else []
        for path in args.files:
            rows.extend(parse(sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8-sig")))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    report = summarize(rows)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))


if __name__ == "__main__":
    main()
