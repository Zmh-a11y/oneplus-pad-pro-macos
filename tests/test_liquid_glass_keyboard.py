# SPDX-License-Identifier: BSD-2-Clause-Patent
"""轨道 E 专属单测：Liquid Glass 三形态多点虚拟键盘纯 C++17 核心引擎全覆盖测试 + AppKit 源码契约校验。"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

# Unicode Emoji 区间正则（确保全套 Liquid Glass 键盘零 Emoji，100% 原生 SF Symbols）
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]"
)

ENGINE_CPP_HARNESS = r'''
#undef NDEBUG
#include <cassert>
#include <cmath>
#include <iostream>
#include <string>
#include <vector>

#include "PadKbdEngine.h"
#include "PadKbdGeometry.h"
#include "PadKbdLayout.h"
#include "PadKbdQuickType.h"

using namespace pad::osk;

static KeyCell findCell(const std::vector<KeyCell> &cells, std::string_view id) {
    for (const auto &c : cells) {
        if (c.spec.id == id) return c;
    }
    assert(false && "key cell not found");
    return cells[0];
}

static bool hasCell(const std::vector<KeyCell> &cells, std::string_view id) {
    for (const auto &c : cells) {
        if (c.spec.id == id) return true;
    }
    return false;
}

static void test_three_modes_geometry_and_avoidance() {
    // OPD2404 横屏逻辑分辨率 1500×1060 pt、竖屏逻辑分辨率 1060×1500 pt
    const Rect landscape{0, 0, 1500, 1060};
    const Rect portrait{0, 0, 1060, 1500};

    // 1) 横屏底部停靠：宽 = 1500，高 = min(425, 1060 * 0.50) = 425，贴底 y = 0
    assert(Geometry::resolveEffectiveMode(PresentationMode::Docked, landscape) == PresentationMode::Docked);
    const Rect dockL = Geometry::dockedRect(landscape);
    assert(std::abs(dockL.width - 1500.0) < 0.5);
    assert(std::abs(dockL.height - 425.0) < 0.5);
    assert(std::abs(dockL.y - 0.0) < 0.5);

    // 2) 竖屏自动切换全宽停靠：宽 = 1060，高 = min(340, 1500 * 0.38) = 340
    assert(Geometry::resolveEffectiveMode(PresentationMode::Docked, portrait) == PresentationMode::Portrait);
    const Rect dockP = Geometry::dockedRect(portrait);
    assert(std::abs(dockP.width - 1060.0) < 0.5);
    assert(std::abs(dockP.height - 340.0) < 0.5);

    // 3) 横屏 Comfort vs Pro 与竖屏全宽布局差异
    const auto comfortRows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Comfort, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto proRows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Pro, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto portRows = LayoutBuilder::buildMainRows(
        PresentationMode::Portrait, LandscapeStyle::Pro, KeyLayer::Letters, InputContextKind::Normal, false);

    Rect topL, keysL;
    Geometry::dockedSubRegions({dockL.width, dockL.height}, topL, keysL);
    const auto comfortCells = LayoutBuilder::layoutKeyCells(comfortRows, keysL, false);
    const auto proCells = LayoutBuilder::layoutKeyCells(proRows, keysL, false);

    assert(!hasCell(comfortCells, "tab"));
    assert(!hasCell(comfortCells, "caps"));
    assert(!hasCell(comfortCells, "arr_l"));

    assert(hasCell(proCells, "tab"));
    assert(hasCell(proCells, "caps"));
    assert(hasCell(proCells, "arr_l"));
    assert(hasCell(proCells, "arr_u"));
    assert(hasCell(proCells, "arr_d"));
    assert(hasCell(proCells, "arr_r"));

    Rect topP, keysP;
    Geometry::dockedSubRegions({dockP.width, dockP.height}, topP, keysP);
    const auto portCells = LayoutBuilder::layoutKeyCells(portRows, keysP, false);
    assert(!hasCell(portCells, "tab"));
    assert(!hasCell(portCells, "caps"));
    assert(!hasCell(portCells, "arr_l"));
    const KeyCell &portSpace = findCell(portCells, "space");
    const double spaceRatio = portSpace.visualRect.width / keysP.width;
    assert(spaceRatio >= 0.40 && spaceRatio <= 0.50);

    // 4) 悬浮迷你 334×334（56 + 200 + 78 = 334）、左右 <= 15pt 磁吸贴边、底中回坞
    const Size flSz = Geometry::floatingSize(landscape);
    assert(std::abs(flSz.width - 334.0) < 0.5 && std::abs(flSz.height - 334.0) < 0.5);
    const auto sub = Geometry::floatingSubRegions(flSz);
    assert(std::abs(sub.topBar.height - 56.0) < 0.5);
    assert(std::abs(sub.keyplane.height - 200.0) < 0.5);
    assert(std::abs(sub.footer.height - 78.0) < 0.5);

    // 左边 12 pt 自动吸附到 0；右边 10 pt 自动吸附到 1500 - 334 = 1166
    const Rect snapL = Geometry::clampAndSnapFloating({12, 200, 334, 334}, landscape, true);
    assert(std::abs(snapL.x - 0.0) < 0.5);
    const Rect snapR = Geometry::clampAndSnapFloating({1500 - 334 - 10, 200, 334, 334}, landscape, true);
    assert(std::abs(snapR.x - (1500.0 - 334.0)) < 0.5);
    // 距离边缘 40 pt 不磁吸
    const Rect noSnap = Geometry::clampAndSnapFloating({40, 200, 334, 334}, landscape, true);
    assert(std::abs(noSnap.x - 40.0) < 0.5);

    // 拖入屏幕底部中央（|midX - 750| <= 250 且 y <= 30）触发自动回坞
    assert(Geometry::inDockingRegion({750 - 167, 22, 334, 334}, landscape) == true);
    assert(Geometry::inDockingRegion({750 - 167, 80, 334, 334}, landscape) == false);
    assert(Geometry::inDockingRegion({40, 10, 334, 334}, landscape) == false);

    // 5) 焦点输入框象限避让：当输入框位于右下角时，悬浮框必须避开右下改选左下
    const Rect focusBottomRight{1100, 40, 360, 120};
    const Point avoidPt = Geometry::planFloatingOriginAvoidFocus(focusBottomRight, flSz, landscape);
    const Rect placed{avoidPt.x, avoidPt.y, flSz.width, flSz.height};
    assert(placed.intersectionArea(focusBottomRight) < 1.0);
    assert(avoidPt.x < 100.0 && avoidPt.y < 100.0);

    // 6) 双指捏合/张开连续插值与 144Hz 弹簧步进收敛
    const double p0 = Geometry::pinchProgress(1.0, true, 1500.0);
    const double p1 = Geometry::pinchProgress(1500.0 / 334.0, true, 1500.0);
    assert(p0 <= 0.01 && p1 >= 0.99);
    const Rect midRect = Geometry::interpolateRect({1100, 100, 334, 334}, dockL, 0.5);
    assert(midRect.width > 334.0 && midRect.width < 1500.0);
    double val = 0.0, vel = 0.0;
    bool converged = false;
    for (int i = 0; i < 120; ++i) {
        if (Geometry::springStep(val, vel, 1.0, 380.0, 34.0, 1.0 / 144.0)) {
            converged = true;
            break;
        }
    }
    assert(converged && std::abs(val - 1.0) < 0.01);

    // 7) WCAG 2.1 对比度保障（深/浅主题标准键文字均 >= 4.5:1）
    for (bool dark : {true, false}) {
        const auto pal = KbdPalette::resolve(dark, false);
        const RGBA plate = pal.backdropTint.over(dark ? RGBA{1, 1, 1, 1} : RGBA{0, 0, 0, 1});
        const RGBA keyBg = pal.standardKeyBg.over(plate);
        assert(RGBA::contrastRatio(pal.primaryFg, keyBg) >= 4.5);
    }
}

static void test_drag_and_pinch_boundaries() {
    // 非零屏幕原点，拖动期间只限界，松手时才启用 15 pt 磁吸。
    const Rect screen{-1500, 80, 1500, 1060};
    const Rect dock = Geometry::dockedRect(screen);
    const double left = screen.minX(), right = screen.maxX() - 334;
    for (double edge : {left, right}) {
        const double sign = edge == left ? 1 : -1;
        Rect frame{edge + sign * 15, 0, 334, 334};
        const Rect moving = Geometry::clampAndSnapFloating(frame, screen, false);
        assert(moving.x == frame.x && moving.y == screen.minY());
        assert(Geometry::clampAndSnapFloating(moving, screen, true).x == edge);
        frame.x += sign;
        assert(Geometry::clampAndSnapFloating(frame, screen, true).x == frame.x);
        frame.x = edge - sign;
        frame.y = screen.maxY();
        const Rect clamped = Geometry::clampAndSnapFloating(frame, screen, false);
        assert(clamped.x == edge && clamped.maxY() == screen.maxY());
    }
    for (double sign : {-1.0, 1.0}) {
        Rect frame{screen.midX() + sign * 250 - 167, screen.y + 30, 334, 334};
        assert(Geometry::inDockingRegion(frame, screen));
        frame.x += sign;
        assert(!Geometry::inDockingRegion(frame, screen));
        frame.x -= sign;
        frame.y += 1;
        assert(!Geometry::inDockingRegion(frame, screen));
    }

    // 从悬浮张开和从停靠捏合应抵达同一帧，超出两端也不能外插。
    const Rect floating{left + 40, screen.y + 200, 334, 334};
    const double ratio = dock.width / floating.width;
    for (double t : {-0.1, 0.0, 0.25, 0.5, 0.75, 1.0, 1.1}) {
        const double grow = Geometry::pinchProgress(1 + t * (ratio - 1), true, dock.width);
        const double shrink = Geometry::pinchProgress(1 / ratio + t * (1 - 1 / ratio), false, dock.width);
        const double expected = std::clamp(t, 0.0, 1.0);
        assert(std::abs(grow - expected) < 1e-9 && std::abs(shrink - expected) < 1e-9);
        const Rect frame = Geometry::interpolateRect(floating, dock, t);
        assert(std::abs(frame.x - (floating.x - 40 * expected)) < 1e-9);
        assert(std::abs(frame.y - (floating.y - 200 * expected)) < 1e-9);
        assert(std::abs(frame.width - (334 + 1166 * expected)) < 1e-9);
        assert(std::abs(frame.height - (334 + 91 * expected)) < 1e-9);
    }
}

static void test_6kro_rollover_zero_drop() {
    const Rect keysRect{0, 0, 1500, 370};
    const auto rows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Comfort, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto cells = LayoutBuilder::layoutKeyCells(rows, keysRect, false);

    KeyStrokeEngine eng;
    std::string emitted;
    auto collect = [&](const std::vector<EngineAction> &acts) {
        for (const auto &a : acts) {
            if (a.kind == EngineActionKind::EmitHidKey || a.kind == EngineActionKind::EmitUnicode) {
                emitted += a.text;
            } else if (a.kind == EngineActionKind::EmitSpace) {
                emitted.push_back(' ');
            }
        }
    };

    // 连续 6 根手指并发按 "t", "h", "e", " ", "c", "a" 均未抬起，依靠 Rollover 按序抢先提交，零吞字零乱序
    const std::vector<std::string> seq = {"t", "h", "e", "space", "c", "a"};
    for (size_t i = 0; i < seq.size(); ++i) {
        const KeyCell &c = findCell(cells, seq[i]);
        collect(eng.touchDown(static_cast<int>(i + 1), {c.hitRect.midX(), c.hitRect.midY()}, 1.0 + i * 0.02, cells));
    }
    // 前 5 指必须已被抢先按序提交，第 6 指抬起时提交 'a'
    assert(emitted == "the c");
    assert(eng.activeTouchCount() == 6);
    for (size_t i = 0; i < seq.size(); ++i) {
        const KeyCell &c = findCell(cells, seq[i]);
        collect(eng.touchUp(static_cast<int>(i + 1), {c.hitRect.midX(), c.hitRect.midY()}, 1.20 + i * 0.01, cells));
    }
    assert(emitted == "the ca");
    assert(eng.activeTouchCount() == 0);

    // 验证 6KRO 报告合成器不因脉冲丢失长按修饰键
    HidReportComposer composer;
    composer.setHeld(HidMod::kCmd, {HidKey::kC});
    composer.beginPulse(HidMod::kShift, HidKey::kV);
    const auto rep = composer.effectiveReport();
    assert((rep.mods & HidMod::kCmd) != 0 && (rep.mods & HidMod::kShift) != 0);
    assert(rep.contains(HidKey::kC) && rep.contains(HidKey::kV));
    composer.endPulse();
    const auto repAfter = composer.effectiveReport();
    assert(repAfter.mods == HidMod::kCmd && repAfter.contains(HidKey::kC) && !repAfter.contains(HidKey::kV));
}

static void test_key_flicks_and_long_press_variants() {
    const Rect keysRect{0, 0, 1500, 370};
    const auto rows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Comfort, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto cells = LayoutBuilder::layoutKeyCells(rows, keysRect, false);

    KeyStrokeEngine eng;
    const KeyCell &keyQ = findCell(cells, "q");
    assert(keyQ.spec.flickLabel == "1");

    // 1) 正常下划 16 pt（夹角 ~10° <= ±35°）触发副标 '1'
    const Point qCenter{keyQ.hitRect.midX(), keyQ.hitRect.midY()};
    eng.touchDown(1, qCenter, 2.0, cells);
    auto acts = eng.touchMove(1, {qCenter.x + 3.0, qCenter.y + 16.5}, 2.08, cells);
    assert(acts.size() == 1 && acts[0].isFlick && acts[0].usage == HidKey::kNum1 && acts[0].text == "1");
    auto upActs = eng.touchUp(1, {qCenter.x + 3.0, qCenter.y + 16.5}, 2.10, cells);
    assert(upActs.empty());

    // 预览未到 15 pt 时不提交，跨过阈值只能提交一次，捏合接管后迟到的抬指无效。
    eng.touchDown(1, qCenter, 2.20, cells);
    assert(eng.touchMove(1, {qCenter.x, qCenter.y + 14}, 2.24, cells).empty());
    const auto commit = eng.touchMove(1, {qCenter.x, qCenter.y + 15}, 2.25, cells);
    assert(commit.size() == 1 && commit[0].isFlick && commit[0].usage == HidKey::kNum1);
    assert(eng.touchMove(1, {qCenter.x, qCenter.y + 30}, 2.26, cells).empty());
    eng.touchDown(2, qCenter, 2.27, cells);
    eng.resetAllTouches();
    assert(eng.activeTouchCount() == 0 && eng.pressedKeyIds().empty());
    assert(eng.touchUp(1, qCenter, 2.28, cells).empty());
    assert(eng.touchUp(2, qCenter, 2.29, cells).empty());

    // 2) 横向偏角过大（dx=25, dy=16，角度 > 35°）不触发 Flick
    const KeyCell &keyA = findCell(cells, "a");
    assert(keyA.spec.flickLabel == "@");
    const Point aCenter{keyA.hitRect.midX(), keyA.hitRect.midY()};
    eng.touchDown(2, aCenter, 3.0, cells);
    auto badFlick = eng.touchMove(2, {aCenter.x + 25.0, aCenter.y + 16.0}, 3.05, cells);
    assert(badFlick.empty());
    eng.touchCancel(2);

    // 3) 长按 440 ms 触发重音变体条，右滑选择 'á' 后松手上屏
    eng.touchDown(3, aCenter, 4.0, cells);
    assert(eng.tick(4.30).empty());
    auto showVar = eng.tick(4.46);
    assert(showVar.size() == 1 && showVar[0].kind == EngineActionKind::ShowVariants);
    assert(showVar[0].variants.size() >= 5 && showVar[0].variants[1].display == "á");
    auto moveVar = eng.touchMove(3, {aCenter.x + 38.0, aCenter.y}, 4.55, cells);
    assert(moveVar.size() == 1 && moveVar[0].kind == EngineActionKind::UpdateVariantIndex && moveVar[0].variantIndex == 1);
    auto commitVar = eng.touchUp(3, {aCenter.x + 38.0, aCenter.y}, 4.60, cells);
    assert(commitVar.size() >= 2 && commitVar[0].kind == EngineActionKind::EmitUnicode && commitVar[0].text == "á");
    assert(commitVar[1].kind == EngineActionKind::HideVariants);

    // 验证逗号/句号/问号中文全角标点变体表完整
    assert(LayoutBuilder::variantsForKey(",").size() >= 3);
    assert(LayoutBuilder::variantsForKey(".").size() >= 3);
    assert(LayoutBuilder::variantsForKey("?").size() >= 3);
}

static void test_space_2d_trackpad_and_selection() {
    const Rect keysRect{0, 0, 1500, 370};
    const auto rows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Comfort, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto cells = LayoutBuilder::layoutKeyCells(rows, keysRect, false);

    KeyStrokeEngine eng;
    const KeyCell &sp = findCell(cells, "space");
    const Point spCenter{sp.hitRect.midX(), sp.hitRect.midY()};

    eng.touchDown(10, spCenter, 5.0, cells);
    assert(eng.tick(5.15).empty());
    assert(!eng.isCursorTrackpadActive());

    // 220 ms 激活 2D 光标触控板
    auto began = eng.tick(5.24);
    assert(began.size() == 1 && began[0].kind == EngineActionKind::CursorTrackpadBegan);
    assert(eng.isCursorTrackpadActive());

    // 水平移动 24 pt（stepX=11pt -> 至少右移 2 步），垂直移动 -20 pt（stepY=18pt -> 上移 1 步），无 Shift
    auto mv1 = eng.touchMove(10, {spCenter.x + 24.0, spCenter.y - 20.0}, 5.34, cells);
    assert(mv1.size() == 1 && mv1[0].kind == EngineActionKind::EmitCursorStep);
    assert(mv1[0].cursorDx >= 2 && mv1[0].cursorDy <= -1 && !mv1[0].shiftSelection);

    // 第 2 指按下开启 Shift 选区模式
    eng.touchDown(11, {200, 100}, 5.40, cells);
    assert(eng.isTrackpadSelectionActive());
    auto mv2 = eng.touchMove(10, {spCenter.x + 40.0, spCenter.y - 20.0}, 5.48, cells);
    assert(mv2.size() == 1 && mv2[0].kind == EngineActionKind::EmitCursorStep);
    assert(mv2[0].cursorDx >= 1 && mv2[0].shiftSelection);

    // 抬起辅助指退出选区、抬起主指退出触控板
    eng.touchUp(11, {200, 100}, 5.52, cells);
    assert(!eng.isTrackpadSelectionActive());
    auto ended = eng.touchUp(10, {spCenter.x + 40.0, spCenter.y - 20.0}, 5.55, cells);
    assert(ended.size() == 1 && ended[0].kind == EngineActionKind::CursorTrackpadEnded);
    assert(!eng.isCursorTrackpadActive());

    // 系统取消主指时，选区、触控板和按键高亮也要退出，迟到的抬手不能再提交空格。
    eng.touchDown(12, spCenter, 6.0, cells);
    eng.tick(6.3);
    eng.touchDown(13, {200, 100}, 6.4, cells);
    assert(eng.isTrackpadSelectionActive());
    auto cancelled = eng.touchCancel(12);
    assert(cancelled.size() == 1 && cancelled[0].kind == EngineActionKind::CursorTrackpadEnded);
    assert(!eng.isTrackpadSelectionActive() && !eng.isCursorTrackpadActive());
    eng.touchCancel(13);
    assert(eng.touchUp(12, spCenter, 6.5, cells).empty());
    assert(eng.activeTouchCount() == 0 && eng.pressedKeyIds().empty());
}

static void test_modifiers_chord_slide_and_backspace_swipe() {
    const Rect keysRect{0, 0, 1500, 370};
    const auto rows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Pro, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto cells = LayoutBuilder::layoutKeyCells(rows, keysRect, false);

    KeyStrokeEngine eng;
    const KeyCell &shift = findCell(cells, "lshift");
    const KeyCell &cmd = findCell(cells, "cmd_l");
    const KeyCell &keyC = findCell(cells, "c");
    const KeyCell &keyA = findCell(cells, "a");
    const KeyCell &bs = findCell(cells, "bs");

    // 1) Shift 单击一次有效（One-Shot），输入 'a' 后自动归零
    eng.touchDown(1, {shift.hitRect.midX(), shift.hitRect.midY()}, 10.0, cells);
    eng.touchUp(1, {shift.hitRect.midX(), shift.hitRect.midY()}, 10.06, cells);
    assert(eng.modifiers.state(HidMod::kShift) == ModifierState::OneShot);
    eng.touchDown(2, {keyA.hitRect.midX(), keyA.hitRect.midY()}, 10.12, cells);
    auto aUp = eng.touchUp(2, {keyA.hitRect.midX(), keyA.hitRect.midY()}, 10.16, cells);
    assert(!aUp.empty() && aUp[0].text == "A" && (aUp[0].mods & HidMod::kShift) != 0);
    assert(eng.modifiers.state(HidMod::kShift) == ModifierState::Off);

    // 2) Shift 双击锁定（Locked），再单击解除
    eng.touchDown(3, {shift.hitRect.midX(), shift.hitRect.midY()}, 11.0, cells);
    eng.touchUp(3, {shift.hitRect.midX(), shift.hitRect.midY()}, 11.05, cells);
    eng.touchDown(4, {shift.hitRect.midX(), shift.hitRect.midY()}, 11.15, cells);
    eng.touchUp(4, {shift.hitRect.midX(), shift.hitRect.midY()}, 11.20, cells);
    assert(eng.modifiers.state(HidMod::kShift) == ModifierState::Locked);
    eng.touchDown(5, {shift.hitRect.midX(), shift.hitRect.midY()}, 11.40, cells);
    eng.touchUp(5, {shift.hitRect.midX(), shift.hitRect.midY()}, 11.45, cells);
    assert(eng.modifiers.state(HidMod::kShift) == ModifierState::Off);

    // 3) Chord Slide：按住 Cmd 直接滑向 C 松手触发 Cmd+C
    eng.touchDown(6, {cmd.hitRect.midX(), cmd.hitRect.midY()}, 12.0, cells);
    eng.touchMove(6, {keyC.hitRect.midX(), keyC.hitRect.midY()}, 12.10, cells);
    auto chordUp = eng.touchUp(6, {keyC.hitRect.midX(), keyC.hitRect.midY()}, 12.15, cells);
    bool foundCmdC = false;
    for (const auto &a : chordUp) {
        if (a.kind == EngineActionKind::EmitHidKey && a.usage == HidKey::kC && (a.mods & HidMod::kCmd) != 0) {
            foundCmdC = true;
        }
    }
    assert(foundCmdC);
    assert(std::string(ModifierTracker::cmdShortcutHint("c", true)) == "复制");

    // 4) 退格左滑整词删除（Option+Backspace）与密码框安全降级
    const Point bsPt{bs.hitRect.midX(), bs.hitRect.midY()};
    auto bsDown = eng.touchDown(7, bsPt, 13.0, cells);
    assert(bsDown.size() == 1 && bsDown[0].kind == EngineActionKind::EmitBackspace && !bsDown[0].wordLevel);
    auto bsSwipe = eng.touchMove(7, {bsPt.x - 36.0, bsPt.y}, 13.08, cells);
    assert(bsSwipe.size() == 1 && bsSwipe[0].kind == EngineActionKind::EmitBackspace &&
           bsSwipe[0].wordLevel && bsSwipe[0].mods == HidMod::kOpt);
    eng.touchUp(7, {bsPt.x - 36.0, bsPt.y}, 13.12, cells);

    // 密码框左滑删词安全降级为单字符删除
    eng.setContextKind(InputContextKind::Password);
    eng.touchDown(8, bsPt, 14.0, cells);
    auto pwSwipe = eng.touchMove(8, {bsPt.x - 36.0, bsPt.y}, 14.08, cells);
    assert(pwSwipe.size() == 1 && pwSwipe[0].kind == EngineActionKind::EmitBackspace && !pwSwipe[0].wordLevel);
    eng.touchUp(8, {bsPt.x - 36.0, bsPt.y}, 14.12, cells);
}

static void test_quicktype_and_password_circuit_breaker() {
    // 1) Normal 模式高频前缀推荐（最多 3 候选，保留首字母大写）
    const auto c1 = QuickTypeEngine::suggest("hel", InputContextKind::Normal, 3);
    assert(!c1.empty() && c1.size() <= 3);
    bool hasHello = false;
    for (const auto &w : c1) {
        if (w == "hello") hasHello = true;
    }
    assert(hasHello);

    const auto cCap = QuickTypeEngine::suggest("Hel", InputContextKind::Normal, 3);
    bool hasCapHello = false;
    for (const auto &w : cCap) {
        if (w == "Hello") hasCapHello = true;
    }
    assert(hasCapHello);

    // 2) Password 模式硬熔断：严格返回 0 候选，且顶栏不出现任何 QuickType 项
    assert(QuickTypeEngine::suggest("hel", InputContextKind::Password, 3).empty());
    assert(QuickTypeEngine::suggest("pass", InputContextKind::Password, 3).empty());
    const auto pwBar = LayoutBuilder::buildTopBarItems(
        InputContextKind::Password, {"hello", "help"}, PresentationMode::Docked,
        LandscapeStyle::Comfort, false, "", true);
    for (const auto &it : pwBar) {
        assert(it.kind != TopBarActionKind::QuickTypeCandidate);
    }

    // 3) 6 上下文顶栏与动态回车键标题覆盖
    const auto urlBar = LayoutBuilder::buildTopBarItems(
        InputContextKind::URL, {}, PresentationMode::Docked, LandscapeStyle::Comfort, false, "", true);
    bool hasHttps = false;
    for (const auto &it : urlBar) if (it.payload == "https://") hasHttps = true;
    assert(hasHttps);
    assert(std::string(LayoutBuilder::returnMeta(InputContextKind::URL).enTitle) == "Go");

    const auto termBar = LayoutBuilder::buildTopBarItems(
        InputContextKind::Terminal, {}, PresentationMode::Docked, LandscapeStyle::Pro, true, "", true);
    bool hasF12 = false;
    for (const auto &it : termBar) if (it.title == "F12") hasF12 = true;
    assert(hasF12);

    // 4) 自动句首大写与双空格句号
    assert(QuickTypeEngine::shouldAutoCapitalize("", InputContextKind::Normal));
    assert(QuickTypeEngine::shouldAutoCapitalize("hi. ", InputContextKind::Normal));
    assert(!QuickTypeEngine::shouldAutoCapitalize("", InputContextKind::Password));
    assert(QuickTypeEngine::shouldConvertDoubleSpaceToPeriod("hello ", 0.25, true, InputContextKind::Normal));
    assert(!QuickTypeEngine::shouldConvertDoubleSpaceToPeriod("hello ", 0.25, true, InputContextKind::Password));

    // 5) 双空格转句号后不得立刻吞掉句首 Shift OneShot，下一字母自动大写（Gemini-R1-03）
    const Rect keysRect{0, 0, 1500, 370};
    const auto rows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Comfort, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto cells = LayoutBuilder::layoutKeyCells(rows, keysRect, false);
    KeyStrokeEngine eng;
    auto tapKey = [&](const std::string &id, double t) {
        const KeyCell &c = findCell(cells, id);
        Point p{c.hitRect.midX(), c.hitRect.midY()};
        eng.touchDown(1, p, t, cells);
        return eng.touchUp(1, p, t + 0.03, cells);
    };
    tapKey("h", 1.0);
    tapKey("i", 1.1);
    tapKey("space", 1.2);
    auto periodActs = tapKey("space", 1.35);
    bool gotPeriod = false;
    for (const auto &a : periodActs) {
        if (a.kind == EngineActionKind::EmitDoubleSpacePeriod) gotPeriod = true;
    }
    assert(gotPeriod);
    assert((eng.modifiers.effectiveMask() & HidMod::kShift) != 0);
    auto nextActs = tapKey("w", 1.5);
    assert(!nextActs.empty() && nextActs[0].text == "W");

    // 从普通输入切入密码框后清空上文，按键仍发出，候选替换与双空格均不得写回。
    assert(!eng.typedBuffer().empty());
    eng.setContextKind(InputContextKind::Password);
    assert(eng.typedBuffer().empty());
    auto secure = tapKey("h", 1.6);
    assert(secure.size() == 1 && secure[0].kind == EngineActionKind::EmitHidKey);
    assert(secure[0].usage == HidKey::kH && eng.typedBuffer().empty());
    eng.replaceTrailingWord("hello");
    assert(eng.typedBuffer().empty());
    for (double t : {1.7, 1.8}) {
        auto space = tapKey("space", t);
        assert(space.size() == 1 && space[0].kind == EngineActionKind::EmitSpace);
        assert(eng.typedBuffer().empty());
    }
    eng.setContextKind(InputContextKind::Normal);
    assert(eng.typedBuffer().empty());

    // 6) 2D 空格光标触控板 / 方向键 / Cmd 快捷键必须立即清空 QuickType 词缓冲防误删（Codex-R1-02）
    const auto proRows = LayoutBuilder::buildMainRows(
        PresentationMode::Docked, LandscapeStyle::Pro, KeyLayer::Letters, InputContextKind::Normal, false);
    const auto proCells = LayoutBuilder::layoutKeyCells(proRows, keysRect, false);
    auto tapProKey = [&](const std::string &id, double t) {
        const KeyCell &c = findCell(proCells, id);
        Point p{c.hitRect.midX(), c.hitRect.midY()};
        eng.touchDown(1, p, t, proCells);
        return eng.touchUp(1, p, t + 0.03, proCells);
    };
    eng.clearContextBuffer();
    tapProKey("h", 2.0);
    tapProKey("e", 2.1);
    assert(eng.typedBuffer() == "he");
    const KeyCell &sp = findCell(proCells, "space");
    eng.touchDown(2, {sp.hitRect.midX(), sp.hitRect.midY()}, 2.2, proCells);
    auto tpBegan = eng.tick(2.5);
    assert(!tpBegan.empty() && tpBegan[0].kind == EngineActionKind::CursorTrackpadBegan);
    assert(eng.typedBuffer().empty());
    assert(QuickTypeEngine::trailingWordLength(eng.typedBuffer()) == 0);
    eng.touchUp(2, {sp.hitRect.midX(), sp.hitRect.midY()}, 2.6, proCells);
    tapProKey("l", 2.7);
    assert(eng.typedBuffer() == "l");
    tapProKey("arr_l", 2.8);
    assert(eng.typedBuffer().empty());

    // 6b) Cmd/Ctrl 组合退格、空格、回车必须立即失效 QuickType 词缓冲并透传修饰键（P2-03）
    const KeyCell &cmdL = findCell(proCells, "cmd_l");
    const KeyCell &ctrlL = findCell(proCells, "ctrl_l");
    const KeyCell &bsPro = findCell(proCells, "bs");
    const KeyCell &retPro = findCell(proCells, "ret");
    eng.clearContextBuffer();
    tapProKey("h", 2.81);
    tapProKey("i", 2.82);
    assert(eng.typedBuffer() == "hi");
    eng.touchDown(10, {cmdL.hitRect.midX(), cmdL.hitRect.midY()}, 2.83, proCells);
    auto cmdBs = eng.touchDown(11, {bsPro.hitRect.midX(), bsPro.hitRect.midY()}, 2.84, proCells);
    assert(!cmdBs.empty() && cmdBs[0].kind == EngineActionKind::EmitBackspace && (cmdBs[0].mods & HidMod::kCmd) != 0);
    assert(eng.typedBuffer().empty());
    eng.touchUp(11, {bsPro.hitRect.midX(), bsPro.hitRect.midY()}, 2.85, proCells);
    eng.touchUp(10, {cmdL.hitRect.midX(), cmdL.hitRect.midY()}, 2.86, proCells);

    tapProKey("o", 2.87);
    tapProKey("k", 2.88);
    assert(eng.typedBuffer() == "ok");
    eng.touchDown(12, {ctrlL.hitRect.midX(), ctrlL.hitRect.midY()}, 2.89, proCells);
    auto ctrlBs = eng.touchDown(13, {bsPro.hitRect.midX(), bsPro.hitRect.midY()}, 2.90, proCells);
    assert(!ctrlBs.empty() && ctrlBs[0].kind == EngineActionKind::EmitBackspace && (ctrlBs[0].mods & HidMod::kCtrl) != 0);
    assert(eng.typedBuffer().empty());
    eng.touchUp(13, {bsPro.hitRect.midX(), bsPro.hitRect.midY()}, 2.91, proCells);
    eng.touchUp(12, {ctrlL.hitRect.midX(), ctrlL.hitRect.midY()}, 2.92, proCells);

    tapProKey("g", 2.93);
    eng.touchDown(14, {cmdL.hitRect.midX(), cmdL.hitRect.midY()}, 2.94, proCells);
    eng.touchDown(15, {sp.hitRect.midX(), sp.hitRect.midY()}, 2.95, proCells);
    auto cmdSp = eng.touchUp(15, {sp.hitRect.midX(), sp.hitRect.midY()}, 2.96, proCells);
    assert(!cmdSp.empty() && cmdSp[0].kind == EngineActionKind::EmitSpace && (cmdSp[0].mods & HidMod::kCmd) != 0);
    assert(eng.typedBuffer().empty());
    eng.touchUp(14, {cmdL.hitRect.midX(), cmdL.hitRect.midY()}, 2.965, proCells);

    tapProKey("g", 2.97);
    eng.touchDown(16, {cmdL.hitRect.midX(), cmdL.hitRect.midY()}, 2.971, proCells);
    eng.touchDown(17, {retPro.hitRect.midX(), retPro.hitRect.midY()}, 2.972, proCells);
    auto cmdRet = eng.touchUp(17, {retPro.hitRect.midX(), retPro.hitRect.midY()}, 2.973, proCells);
    assert(!cmdRet.empty() && cmdRet[0].kind == EngineActionKind::EmitReturn && (cmdRet[0].mods & HidMod::kCmd) != 0);
    assert(eng.typedBuffer().empty());
    eng.touchUp(16, {cmdL.hitRect.midX(), cmdL.hitRect.midY()}, 2.974, proCells);

    tapProKey("g", 2.975);
    eng.touchDown(18, {ctrlL.hitRect.midX(), ctrlL.hitRect.midY()}, 2.976, proCells);
    eng.touchDown(19, {retPro.hitRect.midX(), retPro.hitRect.midY()}, 2.977, proCells);
    auto ctrlRet = eng.touchUp(19, {retPro.hitRect.midX(), retPro.hitRect.midY()}, 2.978, proCells);
    assert(!ctrlRet.empty() && ctrlRet[0].kind == EngineActionKind::EmitReturn && (ctrlRet[0].mods & HidMod::kCtrl) != 0);
    assert(eng.typedBuffer().empty());
    eng.touchUp(18, {ctrlL.hitRect.midX(), ctrlL.hitRect.midY()}, 2.979, proCells);

    // 7) 6KRO 并发按住两键仅抬起一键时，pressedKeyIds 仍保留另一键（Gemini-R1-04）
    const KeyCell &keyT = findCell(cells, "t");
    const KeyCell &keyH = findCell(cells, "h");
    eng.touchDown(31, {keyT.hitRect.midX(), keyT.hitRect.midY()}, 3.0, cells);
    eng.touchDown(32, {keyH.hitRect.midX(), keyH.hitRect.midY()}, 3.02, cells);
    eng.touchUp(31, {keyT.hitRect.midX(), keyT.hitRect.midY()}, 3.08, cells);
    const auto remaining = eng.pressedKeyIds();
    assert(std::find(remaining.begin(), remaining.end(), "h") != remaining.end());
    assert(std::find(remaining.begin(), remaining.end(), "t") == remaining.end());
    eng.touchUp(32, {keyH.hitRect.midX(), keyH.hitRect.midY()}, 3.12, cells);
}

int main() {
    test_three_modes_geometry_and_avoidance();
    test_drag_and_pinch_boundaries();
    test_6kro_rollover_zero_drop();
    test_key_flicks_and_long_press_variants();
    test_space_2d_trackpad_and_selection();
    test_modifiers_chord_slide_and_backspace_swipe();
    test_quicktype_and_password_circuit_breaker();
    std::cout << "ALL_LIQUID_GLASS_ENGINE_TESTS_PASSED\n";
    return 0;
}
'''


def _objc_code(path: str) -> str:
    # 这些方法的控制流不依赖字符串。排除注释和字面量中的伪分支、花括号及消息。
    source = (ROOT / "userland/osk/app" / path).read_text(encoding="utf-8")
    return re.sub(r"""//[^\n]*|/\*.*?\*/|@?"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""", " ", source, flags=re.S)


def _compact(code: str) -> str:
    # 保留相邻标识符的分隔，尤其是 ObjC 消息接收者和选择器之间的空格。
    return re.sub(r"(?<!\w) | (?!\w)", "", " ".join(code.split()))


def _block(code: str, header: str) -> str:
    matches = list(re.finditer(header + r"\s*\{", code))
    if len(matches) != 1:
        raise AssertionError(f"期望唯一的代码块 {header}，实际为 {len(matches)} 个")
    start = matches[0].end()
    depth = 1
    for pos in range(start, len(code)):
        if code[pos] == "{":
            depth += 1
        elif code[pos] == "}":
            depth -= 1
            if not depth:
                return code[start:pos]
    raise AssertionError(f"未闭合的代码块 {header}")


def _method(code: str, selector: str, result: str = "void") -> str:
    return _block(code, rf"-\s*\(\s*{result}\s*\)\s*{selector}\b[^;{{}}]*")


def _branch(code: str, condition: str) -> str:
    return _block(_compact(code), r"\b" + re.escape(_compact(f"if ({condition})")))


def _focus_harness(code: str) -> str:
    # 只替换 ObjC 消息和宿主缺失的 API，保留真实的计时、命中、抑制和重唤分支。
    constants = re.findall(r"constexpr\s+(?:CFTimeInterval|CGFloat)\s+k(?:DoubleTapMaxGapSec|"
                           r"DoubleTapMaxDistPt|ManualDismissCooldownSec|RefocusTapTolerancePt)\s*=[^;]+;", code)
    # 命中检测可以内联矩形校验，也可以交给同文件的纯几何函数。
    rect_helpers = [
        header + "{" + _block(code, re.escape(header)) + "}"
        for header in re.findall(r"static\s+(?:BOOL|NSRect)\s+\w+\s*\(\s*NSRect\s+\w+\s*\)(?=\s*\{)", code)
    ]
    calls = {
        "self.delegate focusMonitor:self pointIsInsideKeyboard:loc": "onKeyboard",
        "self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self": "++invalidations",
        "self pointHitsCachedFocusedField:loc": "cachedHit(loc)",
        "self probeAxEditableAtScreenPoint:loc fallbackCached:YES": "++axQueries",
        "self probeFocusedElementAsyncForceReopen:YES": "++reopens",
    }
    messages = {_compact(msg): expr for msg, expr in calls.items()}
    down = re.sub(r"\[([^\[\]]+)\]", lambda m: messages[_compact(m[1])],
                  _method(code, "handleExternalPointerDownAt"))
    return r'''
#undef NDEBUG
#include <cassert>
#include <cmath>
using BOOL = bool;
using CGFloat = double;
using CFTimeInterval = double;
constexpr bool YES = true, NO = false;
struct NSPoint { double x, y; };
struct NSRect { NSPoint origin; struct { double width, height; } size; };
inline constexpr NSRect NSZeroRect{};
NSRect NSMakeRect(double x, double y, double w, double h) { return {{x, y}, {w, h}}; }
bool NSIsEmptyRect(NSRect r) { return r.size.width <= 0 || r.size.height <= 0; }
bool NSEqualRects(NSRect a, NSRect b) {
    return a.origin.x == b.origin.x && a.origin.y == b.origin.y &&
           a.size.width == b.size.width && a.size.height == b.size.height;
}
NSRect NSInsetRect(NSRect r, double dx, double dy) {
    return NSMakeRect(r.origin.x + dx, r.origin.y + dy, r.size.width - 2*dx, r.size.height - 2*dy);
}
bool NSPointInRect(NSPoint p, NSRect r) {
    return p.x >= r.origin.x && p.x < r.origin.x + r.size.width &&
           p.y >= r.origin.y && p.y < r.origin.y + r.size.height;
}
double CACurrentMediaTime() { return 0; }
static bool gLockScreenActive = false;
static bool isInNativeLockScreen() { return gLockScreenActive; }
''' + "\n".join(constants + rect_helpers) + r'''
struct Monitor {
    NSRect _lastFocusedFrameInScreen = {{100, 100}, {200, 20}};
    NSPoint _lastTapPt{};
    double _lastTapSec = -10, _lastManualDismissSec = -10, _lastForceReopenSec = -10;
    int _focusEpoch = 0, _lastElementHash = 42, _suppressedElementHash = 0;
    bool _imkEditable = true, _secureActive = false, _manuallyDismissed = false;
    bool _focusedFrameIsCaretOnly = false, trusted = false, onKeyboard = false;
    int invalidations = 0, axQueries = 0, reopens = 0;
    bool AXIsProcessTrusted() const { return trusted; }
    Monitor() {''' + _method(code, "notifyManualDismiss") + r'''}
    bool cachedHit(NSPoint loc) {''' + _method(code, "pointHitsCachedFocusedField", "BOOL") + r'''}
    bool strictHit(NSPoint loc) {''' + _method(code, "pointHitsStrictDismissExemptRect", "BOOL") + r'''}
    void tap(NSPoint loc, double now, int clickCount = 1) {''' + down + r'''}
};

int main() {
    const NSPoint inside{125, 110};
    Monitor early;
    assert(early._manuallyDismissed && early._suppressedElementHash == 42 && early._focusEpoch == 1);
    early.tap(inside, 0.449);
    assert(!early.reopens && early._manuallyDismissed && early._suppressedElementHash == 42);
    Monitor same;
    same.tap(inside, 0.45);
    assert(same.reopens == 1 && !same._manuallyDismissed && !same._suppressedElementHash);
    assert(same._lastForceReopenSec == 0.45 && same.invalidations == 1 && same._focusEpoch == 2);
    same.tap(inside, 1.0);
    assert(same.reopens == 1);

    Monitor outside;
    assert(outside.cachedHit({86, 110}) && !outside.cachedHit({85, 110}));
    outside.tap({85, 110}, 1.0);
    assert(!outside.reopens && outside._manuallyDismissed);
    Monitor inert;
    inert._imkEditable = false;
    inert.tap(inside, 1.0);
    assert(!inert.reopens && inert._manuallyDismissed);
    inert._secureActive = true;
    inert.tap(inside, 2.0);
    assert(inert.reopens == 1 && !inert._manuallyDismissed);

    Monitor ax;
    ax.trusted = true;
    ax.tap(inside, 1.0);
    assert(ax.axQueries == 1 && !ax.reopens && ax._manuallyDismissed);
    Monitor keyboard;
    keyboard.onKeyboard = true;
    keyboard.tap(inside, 1.0);
    assert(!keyboard.invalidations && !keyboard.reopens && keyboard._focusEpoch == 1);

    Monitor caret;
    caret._focusedFrameIsCaretOnly = true;
    caret._lastFocusedFrameInScreen = NSZeroRect;
    assert(!caret.cachedHit({0, 0}) && !caret.strictHit({0, 0}));
    caret._lastFocusedFrameInScreen = NSMakeRect(100, 100, 2, 20);
    assert(caret.cachedHit({180, 110}) && !caret.strictHit({180, 110}));
    assert(!caret.cachedHit({240, 110}) && !caret.cachedHit({110, 160}));
    caret.tap({180, 110}, 1.0);
    assert(caret.reopens == 1);

    gLockScreenActive = true;
    Monitor locked;
    locked.tap(inside, 1.0);
    assert(!locked.reopens && !locked.invalidations && locked._focusEpoch == 1);
    gLockScreenActive = false;
}
'''


class LiquidGlassKeyboardTests(unittest.TestCase):
    def _run_cpp17(self, harness, include=ROOT):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "keyboard.cpp"
            exe = Path(tmp) / ("keyboard.exe" if os.name == "nt" else "keyboard")
            src.write_text(harness, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{include}", str(src), "-o", str(exe)],
                check=True,
            )
            return subprocess.run([str(exe)], check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout

    @unittest.skipUnless(CXX, "PATH 中没有 C++17 编译器")
    def test_cpp17_same_field_tap_after_manual_dismiss(self):
        self._run_cpp17(_focus_harness(_objc_code("PadFocusMonitor.mm")))

    @unittest.skipUnless(CXX, "PATH 中没有 C++17 编译器")
    def test_cpp17_core_engine_full_suite(self):
        output = self._run_cpp17(ENGINE_CPP_HARNESS, ROOT / "userland/osk/engine")
        self.assertIn("ALL_LIQUID_GLASS_ENGINE_TESTS_PASSED", output)

    def test_zero_emoji_across_all_liquid_glass_sources(self):
        files = list((ROOT / "userland/osk/engine").glob("*.h")) + \
                list((ROOT / "userland/osk/app").glob("*.h")) + \
                list((ROOT / "userland/osk/app").glob("*.mm"))
        self.assertGreaterEqual(len(files), 15)
        for path in files:
            content = path.read_text(encoding="utf-8")
            match = EMOJI_RE.search(content)
            self.assertIsNone(match, f"检测到禁止的 Emoji 字符于 {path}: {match.group(0) if match else ''}")

    def test_appkit_liquid_glass_and_multitouch_source_contracts(self):
        glass = (ROOT / "userland/osk/app/PadLiquidGlass.mm").read_text(encoding="utf-8")
        for token in (
            "NSWindowStyleMaskNonactivatingPanel",
            "NSWindowStyleMaskBorderless",
            "canBecomeKeyWindow",
            "canBecomeMainWindow",
            "kCGAssistiveTechHighWindowLevelKey",
            'NSClassFromString(@"NSGlassEffectView")',
            "NSVisualEffectMaterialHUDWindow",
            "NSVisualEffectBlendingModeBehindWindow",
            "kCACornerCurveContinuous",
            "imageWithSystemSymbolName:",
            "setContentView:",
            "_contentContainer",
            "addContentSubview:",
            "setTintColor:",
        ):
            self.assertIn(token, glass)

        mt = (ROOT / "userland/osk/app/PadMultiTouchView.mm").read_text(encoding="utf-8")
        for token in (
            "NSTouchTypeMaskDirect",
            "touchesBeganWithEvent:",
            "touchesMovedWithEvent:",
            "touchesEndedWithEvent:",
            "touchesCancelledWithEvent:",
            "contentsRect",
            "kMinHighlightDwellSec = 0.068",
            "didPinchScale:",
            "didDragFloatingDelta:",
            "_pinchFingerA",
            "_pinchFingerB",
            "samePair",
            "multiTouchViewDidCancelActiveModifiers:",
            "beforePressed",
            "afterPressed",
        ):
            self.assertIn(token, mt)
        # 禁止双重翻转（PadMultiTouchView 已 isFlipped=YES，子容器不可再设 geometryFlipped=YES）
        self.assertNotIn("geometryFlipped = YES", mt)

        focus = (ROOT / "userland/osk/app/PadFocusMonitor.mm").read_text(encoding="utf-8")
        for token in (
            "kAxMessagingTimeoutSec = 0.04f",
            "AXUIElementSetMessagingTimeout",
            "IsSecureEventInputEnabled",
            "kBlankTapHideDebounceMs = 160",
            "org.opd2404.touchkeyboard.axfocus",
            "syncSecureEventInputForceReopen:",
            "focusMonitorDidDetectCursorOrFocusInvalidation:",
            "addBackgroundTouchMonitorWithHandler:",
            "kASLaunchEvent",
        ):
            self.assertIn(token, focus)
        probe_slice = _compact(_method(_objc_code("PadFocusMonitor.mm"), "probeFocusedElementAsyncForceReopen"))
        self.assertLess(probe_slice.index("syncSecureEventInputForceReopen:forceReopen"),
                        probe_slice.index("AXIsProcessTrusted()"))
        self.assertNotIn("IsSecureEventInputEnabled()", probe_slice)

        hid = (ROOT / "userland/osk/app/PadHidInjector.mm").read_text(encoding="utf-8")
        for token in (
            "IOHIDUserDeviceCreateWithProperties",
            "QOS_CLASS_USER_INTERACTIVE",
            "CGEventKeyboardSetUnicodeString",
            "TISCopyCurrentKeyboardInputSource",
            "kTouchDescriptor",
            "TouchReport",
        ):
            self.assertIn(token, hid)
        self.assertNotIn("IOHIDManagerCreate", hid)

        main_mm = (ROOT / "userland/osk/app/TouchKeyboardMain.mm").read_text(encoding="utf-8")
        for token in (
            "TouchKeyboardController : IMKInputController",
            "NSApplicationDidChangeScreenParametersNotification",
            "OPD2404_ROTATED_DID_CHANGE_NOTIFY",
            "OPD2404_OSK_MODE_NOTIFY",
            "CADisplayLink",
            "handleDistributedModeNotification:",
            "focusMonitorDidDetectCursorOrFocusInvalidation:",
            "clearQuickTypeContext",
            "addContentSubview:_topBar",
            "addContentSubview:_keyView",
            "syncLockState",
            "multiTouchViewDidCancelActiveModifiers:",
            "focusMonitorCanAutoDismissOnExternalTap:",
            "focusMonitorIsKeyboardVisible:",
        ):
            self.assertIn(token, main_mm)
        self.assertNotIn("NSStatusBar", main_mm)
        self.assertNotIn("_statusItem", main_mm)
        globe = _method(_objc_code("TouchKeyboardMain.mm"), "multiTouchViewDidRequestGlobeCycle")
        self.assertIn("clearQuickTypeContext", globe)

        osk_m = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        for token in (
            "LiquidGlassDefaultMigratedV1",
            "migrateLiquidGlassDefaultOnce",
            "ensureTouchKeyboardAppLaunched",
        ):
            self.assertIn(token, osk_m)

        companion_m = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        for token in (
            "opd2404_osk_command_for_mode_key",
            "notify_register_check(OPD2404_OSK_MODE_NOTIFY_NAME",
            "notify_set_state(token, cmd)",
            "notify_post(OPD2404_OSK_MODE_NOTIFY_NAME)",
        ):
            self.assertIn(token, companion_m)

    @unittest.skipUnless(CXX, "PATH 中没有 C++17 编译器")
    def test_companion_and_osk_ipc_mode_command_contract(self):
        harness = r'''
#include <cassert>
#include <cstring>
#include "userland/pad-companion/CompanionPolicy.h"
#include "userland/osk/OskPolicy.h"

int main() {
    assert(std::strcmp(OPD2404_OSK_MODE_NOTIFY_NAME, OPD2404_OSK_MODE_NOTIFY) == 0);
    assert(static_cast<uint64_t>(OPD2404_OSK_CMD_TOGGLE_PRESENTATION) == static_cast<uint64_t>(PAD_OSK_CMD_TOGGLE_PRESENTATION));
    assert(static_cast<uint64_t>(OPD2404_OSK_CMD_DOCKED) == static_cast<uint64_t>(PAD_OSK_CMD_DOCKED));
    assert(static_cast<uint64_t>(OPD2404_OSK_CMD_FLOATING) == static_cast<uint64_t>(PAD_OSK_CMD_FLOATING));
    assert(static_cast<uint64_t>(OPD2404_OSK_CMD_TOGGLE_LAYOUT_STYLE) == static_cast<uint64_t>(PAD_OSK_CMD_TOGGLE_LAYOUT_STYLE));
    assert(static_cast<uint64_t>(OPD2404_OSK_CMD_TOGGLE_VISIBILITY) == static_cast<uint64_t>(PAD_OSK_CMD_TOGGLE_VISIBILITY));
    assert(opd2404_osk_command_for_mode_key("docked") == PAD_OSK_CMD_DOCKED);
    assert(opd2404_osk_command_for_mode_key("portrait") == PAD_OSK_CMD_DOCKED);
    assert(opd2404_osk_command_for_mode_key("floating") == PAD_OSK_CMD_FLOATING);
    assert(opd2404_osk_command_for_mode_key("layout") == PAD_OSK_CMD_TOGGLE_LAYOUT_STYLE);
    assert(opd2404_osk_command_for_mode_key("toggle") == PAD_OSK_CMD_TOGGLE_PRESENTATION);
    assert(opd2404_osk_command_for_mode_key(nullptr) == PAD_OSK_CMD_DOCKED);
    assert(opd2404_osk_command_for_mode_key("unknown") == PAD_OSK_CMD_DOCKED);

    assert(opd2404_osk_is_text_input_role("AXSecureTextField", nullptr, false));
    assert(opd2404_osk_is_text_input_role(nullptr, "AXSearchField", false));
    assert(!opd2404_osk_is_text_input_role("AXButton", nullptr, false));
    PadOskPolicy policy;
    opd2404_osk_init(&policy);
    auto focus = [&](PadOskFocusQuery query, bool visible, bool dismissed) {
        return opd2404_osk_evaluate_focus(&policy, 0, 0, visible, false, PAD_OSK_MODE_FOCUS,
                                           true, query, dismissed, false).action;
    };
    assert(focus(PAD_OSK_FOCUS_TEXT_INPUT, false, true) == PAD_OSK_NONE);
    assert(focus(PAD_OSK_FOCUS_TEXT_INPUT, false, false) == PAD_OSK_SHOW);
    assert(focus(PAD_OSK_FOCUS_QUERY_FAILED, true, false) == PAD_OSK_NONE);
    assert(focus(PAD_OSK_FOCUS_NOT_TEXT, true, false) == PAD_OSK_HIDE);
    return 0;
}
'''
        self._run_cpp17(harness)

    def test_pinch_takeover_and_finger_pair_reset(self):
        touches = _method(_objc_code("PadMultiTouchView.mm"), "handleDirectTouches")
        pair = _branch(touches, "!_engine.isCursorTrackpadActive() && !_draggingGrabber && active.count == 2")
        reset = _branch(_branch(pair, "!_pinching"), "!samePair || (_pinchInitialDist < 44.0 && dist >= 44.0)")
        self.assertIn("_pinchFingerA=id0;", reset)
        self.assertIn("_pinchFingerB=id1;", reset)
        self.assertIn("_pinchInitialDist=(dist>=44.0)?dist:0.0;", reset)
        ready = _branch(pair, "_pinchInitialDist >= 44.0")
        takeover = _branch(ready, "!_pinching && (scale <= 0.74 || scale >= 1.30)")
        self.assertLess(takeover.index("_engine.resetAllTouches()"),
                        takeover.index("multiTouchViewDidCancelActiveModifiers:self"))
        self.assertIn("didPinchScale:scale", _branch(ready, "_pinching"))
        ended = _branch(touches, "_pinching && active.count != 2")
        self.assertIn("_pinchFingerA=nil;", ended)
        self.assertIn("_pinchFingerB=nil;", ended)
        self.assertIn("didPinchScale:finalScale ended:YES", ended)

    def test_single_tap_focused_field_reopens_after_manual_dismiss(self):
        fm = _objc_code("PadFocusMonitor.mm")
        self.assertNotIn("mouseLocation", _method(fm, "handleBackgroundDirectTouch"))
        for name in ("pointHitsCachedFocusedField", "pointHitsStrictDismissExemptRect"):
            caret = _branch(_method(fm, name, "BOOL"), "_focusedFrameIsCaretOnly")
            self.assertIn("kRefocusTapTolerancePt", caret)
        down = _branch(_method(fm, "handleExternalPointerDownAt"),
                       "_manuallyDismissed && (now - _lastManualDismissSec) >= kManualDismissCooldownSec")
        self.assertIn("probeAxEditableAtScreenPoint:loc fallbackCached:YES", _branch(down, "AXIsProcessTrusted()"))
        self.assertIn("insideFocusedBox=[self pointHitsCachedFocusedField:loc]", down)
        press = _branch(down, "insideFocusedBox && (_imkEditable || _secureActive)")

        up = _compact(_method(fm, "handleExternalPointerUpAt"))
        self.assertIn("insideDismissExempt=[self pointHitsStrictDismissExemptRect:loc]", up)
        fallback = _branch(up, "!AXIsProcessTrusted()")
        release = _branch(fallback, "_manuallyDismissed && (_imkEditable || _secureActive) && insideFocusedBox && "
                                    "(tapSec - _lastManualDismissSec) >= kManualDismissCooldownSec")
        cooldown = _branch(fallback, "(tapSec - _lastForceReopenSec) < kManualDismissCooldownSec")
        self.assertEqual(cooldown, "return;")
        self.assertLess(fallback.index("_lastForceReopenSec"), fallback.index(release))
        self.assertTrue(release.endswith("return;"))
        for branch, timestamp in ((press, "now"), (release, "tapSec")):
            reopen = branch.index("[self probeFocusedElementAsyncForceReopen:YES]")
            for change in ("_manuallyDismissed=NO;", "_suppressedElementHash=0;", f"_lastForceReopenSec={timestamp};"):
                self.assertLess(branch.index(change), reopen)

        # AX 仅超时时允许使用缓存，异步结果须在应用前校验焦点代次。
        ax = _compact(_method(fm, "probeAxEditableAtScreenPoint"))
        self.assertIn("AXUIElementCopyElementAtPosition", ax)
        self.assertIn("kAXParentAttribute", ax)
        self.assertLess(ax.index("strong->_focusEpoch!=reqEpoch"), ax.index("shouldReopen="))
        self.assertIn(_compact("shouldReopen = hitEditable || (axTimedOut && fallbackCached && "
                               "[strong pointHitsCachedFocusedField:loc]);"), ax)
        self.assertLess(ax.index("if(!shouldReopen)return;"),
                        ax.index("[strong probeFocusedElementAsyncForceReopen:YES]"))

        main = _method(_objc_code("TouchKeyboardMain.mm"), "focusMonitor")
        editable = _branch(main, "editable")
        forced = _branch(editable, "forceReopen")
        self.assertIn("_lastManualShowSec=CACurrentMediaTime();", forced)
        self.assertLess(editable.index(forced), editable.index("[self showPanelAnimated:YES]"))


if __name__ == "__main__":
    unittest.main()
