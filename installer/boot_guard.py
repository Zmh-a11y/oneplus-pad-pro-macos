# SPDX-License-Identifier: BSD-2-Clause-Patent
# 移植自 yzddmr6/onepluspad-2pro-macos @ f28ed30f854dd3304d0c65c71bffe3bf76ce8f70
"""与 boot/guard/boot_guard.h 共用的双槽启动计数格式。"""

from __future__ import annotations

from dataclasses import dataclass, replace
import struct
import zlib

PART_NAME = "macos_nvram"
PART_TYPE = "7e0056a9-c6bc-4a77-bdba-d5535f1c827b"
SLOT_BYTES = 4096
RECORD_BYTES = 64
BOOT_GUARD_MAX_ATTEMPTS = 2
COUNTERS = ("launcher", "boot_bin", "macos", "linux_os")
_BODY = struct.Struct("<4sII4B44x")


@dataclass(frozen=True)
class BootGuard:
    launcher: int = 0
    boot_bin: int = 0
    macos: int = 0
    linux_os: int = 0
    sequence: int = 0
    slot: int = -1


def encode(state: BootGuard) -> bytes:
    body = _BODY.pack(b"BGRD", 1, state.sequence, *(getattr(state, key) for key in COUNTERS))
    return body + struct.pack("<I", zlib.crc32(body))


def decode(record: bytes, slot: int = -1) -> BootGuard | None:
    if len(record) < RECORD_BYTES:
        return None
    magic, version, sequence, *counts = _BODY.unpack_from(record)
    if magic != b"BGRD" or version != 1:
        return None
    if zlib.crc32(record[:60]) != struct.unpack_from("<I", record, 60)[0]:
        return None
    return BootGuard(*counts, sequence, slot)


def initial_image(size: int) -> bytes:
    """Sequence 1 is the unbooted install. Only the first Darwin handoff can produce 2."""
    if size < 2 * SLOT_BYTES:
        raise ValueError("启动计数分区过小")
    return encode(BootGuard(sequence=1)).ljust(size, b"\0")


def load(data: bytes) -> BootGuard:
    """读取分区前两个槽，按有符号 32 位序号差处理回绕。"""
    current = BootGuard()
    for slot in range(2):
        start = slot * SLOT_BYTES
        candidate = decode(data[start:start + RECORD_BYTES], slot)
        if candidate is None:
            continue
        delta = (candidate.sequence - current.sequence) & 0xffffffff
        if current.slot < 0 or 0 < delta < 0x80000000:
            current = candidate
    return current


def next_slot(state: BootGuard) -> int:
    return 1 if state.slot == 0 else 0


def _store(state, **changes):
    updated = replace(state, **changes)
    if state.slot >= 0 and updated == state:
        return state
    return replace(updated, slot=next_slot(state), sequence=(state.sequence + 1) & 0xffffffff)


def _counter(target):
    name = "linux_os" if target == "linux" else target
    if name not in COUNTERS:
        raise ValueError("无效的启动计数器")
    return name


def note(state: BootGuard, target: str, *, used_prev: bool = False) -> BootGuard:
    """按上游 firmware/boot-manager/BootHandoff.h 记录一次启动。"""
    if target == "android":
        return state
    name = _counter(target)
    changes = {name: min(255, getattr(state, name) + 1)}
    if name != "launcher":
        changes["launcher"] = 0
    if name == "macos":
        changes["boot_bin"] = (max(state.boot_bin, BOOT_GUARD_MAX_ATTEMPTS) if used_prev
                               else min(255, state.boot_bin + 1))
    return _store(state, **changes)


def clear(state: BootGuard, target: str | None = None) -> BootGuard:
    names = COUNTERS if target is None else (_counter(target),)
    return _store(state, **dict.fromkeys(names, 0))


def decide_fallback(state: BootGuard, target: str) -> bool:
    """指定阶段已达到自动重试上限时返回 True。"""
    if target == "android":
        return False
    if target == "macos":
        return max(state.boot_bin, state.macos) >= BOOT_GUARD_MAX_ATTEMPTS
    return getattr(state, _counter(target)) >= BOOT_GUARD_MAX_ATTEMPTS


def macos_action(state: BootGuard, *, has_previous: bool) -> str:
    """主版本重试两次，有上一版本时再允许两次，之后暂停自动启动。"""
    if not has_previous:
        return "pause" if decide_fallback(state, "macos") else "primary"
    if state.macos >= 2 * BOOT_GUARD_MAX_ATTEMPTS:
        return "pause"
    return "previous" if decide_fallback(state, "boot_bin") else "primary"


def confirmed_trial(data: bytes, before: BootGuard) -> bool:
    """必须观察到本次 macOS 启动记录以及紧随其后的清零记录。"""
    latest = load(data)
    if latest.slot < 0 or any(getattr(latest, key) for key in COUNTERS):
        return False
    offset = next_slot(latest) * SLOT_BYTES
    prior = decode(data[offset:offset + RECORD_BYTES])
    return bool(prior and prior.macos and prior.boot_bin
                and latest.sequence == ((prior.sequence + 1) & 0xffffffff)
                and 0 < ((prior.sequence - before.sequence) & 0xffffffff) < 0x80000000)
