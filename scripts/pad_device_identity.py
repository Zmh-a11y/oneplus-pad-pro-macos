# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Generic tablet identity loader, local override manager and USB serial resolver."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "device.json"
LOCAL_CONFIG = ROOT / "device.local.json"
LOCK = ROOT / "private/device-session.lock"
EXCLUDED_SERIALS = frozenset()
DEFAULT_SUPPORTED_MODELS = ("OPD2404", "OPD2403")


class FastbootLinkError(RuntimeError):
    """Fastboot USB 链路异常（序列号显示为 ???????????? 或命令返回 no link）。"""


def is_broken_fastboot_serial(token: str) -> bool:
    """识别 SM8650 Android 暖复位进 Fastboot 后常见的纯问号异常序列号（如 ????????????）。"""
    cleaned = (token or "").strip()
    return len(cleaned) >= 4 and set(cleaned) == {"?"}


def is_fastboot_link_error_text(text: str) -> bool:
    lowered = (text or "").lower()
    return "no link" in lowered or "write to device failed" in lowered


def fastboot_warm_reboot_guidance(serial: str = "") -> str:
    target = serial or "目标平板"
    return (
        f"检测到设备 {target} 处于 Fastboot 异常 USB 链路状态（序列号显示为 ???????????? 或命令返回 no link）。\n"
        "该现象通常发生在 Android 系统内直接通过 `adb reboot bootloader` 暖复位进入 Fastboot 时，"
        "原厂 ABL USB 控制器未能完成干净复位。\n"
        "建议按以下方式恢复：\n"
        "1. 优先在 macOS 顶部状态栏控制面板底部点击「Fastboot」按钮重启进入；\n"
        "2. 若当前位于 Android，请先彻底关机，再长按「音量下键 + 电源键」冷启动进入 Fastboot；\n"
        "3. 若平板已停留在异常 Fastboot 界面，可尝试重新插拔 USB-C 数据线或更换电脑主板原生 USB 口，"
        "如仍无法识别请长按电源键强制关机后冷启动进入 Fastboot。"
    )


def load_identity():
    identity = json.loads(CONFIG.read_text(encoding="utf-8"))
    if LOCAL_CONFIG.is_file():
        local_data = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
        for key, value in local_data.items():
            if value is not None:
                identity[key] = value
    if identity.get("device_key") != "unixnupad":
        raise RuntimeError("device.json must identify unixnupad")
    return identity


def save_local_identity(updates):
    data = {}
    if LOCAL_CONFIG.is_file():
        data = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
    for key, value in updates.items():
        if value is not None:
            data[key] = value
    tmp = LOCAL_CONFIG.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(LOCAL_CONFIG)
    return LOCAL_CONFIG


def supported_models(identity=None):
    data = identity if identity is not None else load_identity()
    models = data.get("supported_models")
    if isinstance(models, list) and models:
        return tuple(str(m) for m in models)
    label = data.get("label")
    return (str(label),) if label else DEFAULT_SUPPORTED_MODELS


def validate_serial(serial, identity):
    excluded = EXCLUDED_SERIALS | set(identity.get("excluded_serials", []))
    if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", serial):
        raise RuntimeError("a local USB device serial is required")
    if serial in excluded:
        raise RuntimeError(f"refusing excluded device identity: {serial}")
    return serial


def bound_serial(transport):
    identity = load_identity()
    serial = identity.get(f"{transport}_serial")
    if not serial:
        raise RuntimeError(
            f"tablet {transport} serial has not been configured; "
            "run scripts/detect_pad_device.py --save or pass --serial"
        )
    return validate_serial(serial, identity)


def discover_usb_serials(transport="adb"):
    command = [transport, "devices", "-l"] if transport == "adb" else [transport, "devices"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        raise RuntimeError(f"{transport} device discovery failed: {result.stderr.strip()}")
    serials = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        fields = line.split()
        if len(fields) < 2:
            continue
        serial, state = fields[0], fields[1]
        if transport == "adb" and state not in ("device", "recovery"):
            continue
        if transport == "fastboot" and state != "fastboot":
            continue
        if ":" in serial:
            continue
        serials.append(serial)
    return serials


def has_only_broken_fastboot(target_serial: str = "") -> bool:
    """快检 fastboot devices：当未见目标真序列号但存在 ???????????? fastboot 时返回 True。"""
    try:
        res = subprocess.run(
            ["fastboot", "devices"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    has_target = False
    has_broken = False
    for line in (res.stdout or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "fastboot":
            if target_serial and fields[0] == target_serial:
                has_target = True
            elif is_broken_fastboot_serial(fields[0]):
                has_broken = True
    return has_broken and not has_target


def resolve_serial(transport="adb", explicit=None, autodetect=True, identity=None):
    data = identity if identity is not None else load_identity()
    for candidate in (
        explicit,
        os.environ.get("OPD2404_SERIAL"),
        os.environ.get("ANDROID_SERIAL"),
        data.get(f"{transport}_serial"),
        data.get("adb_serial") or data.get("fastboot_serial"),
    ):
        if candidate:
            return validate_serial(candidate.strip(), data)
    if not autodetect:
        return None
    excluded = EXCLUDED_SERIALS | set(data.get("excluded_serials", []))
    raw_candidates = [s for s in discover_usb_serials(transport) if s not in excluded]
    if transport == "fastboot":
        valid_candidates = [s for s in raw_candidates if not is_broken_fastboot_serial(s)]
        if not valid_candidates and any(is_broken_fastboot_serial(s) for s in raw_candidates):
            raise FastbootLinkError(fastboot_warm_reboot_guidance(""))
        candidates = valid_candidates
    else:
        candidates = raw_candidates
    if len(candidates) == 1:
        return validate_serial(candidates[0], data)
    if not candidates:
        raise RuntimeError(
            f"no {transport} USB tablet detected; connect the tablet or pass --serial"
        )
    raise RuntimeError(
        f"multiple {transport} USB devices detected ({', '.join(candidates)}); "
        "specify one with --serial or OPD2404_SERIAL"
    )


def expected_serial(explicit=None, identity=None):
    return resolve_serial("adb", explicit=explicit, autodetect=False, identity=identity)


def matches_expected_serial(observed, explicit=None, identity=None):
    if not isinstance(observed, str) or not observed.strip():
        return False
    expected = expected_serial(explicit=explicit, identity=identity)
    if expected:
        return observed == expected
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]+", observed))


def wifi_guid(explicit=None, identity=None):
    data = identity if identity is not None else load_identity()
    return explicit or os.environ.get("OPD2404_WIFI_GUID") or data.get("wifi_guid")


def ensure_evidence_dir():
    evidence = ROOT / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    return evidence
