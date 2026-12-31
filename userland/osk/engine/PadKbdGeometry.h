// SPDX-License-Identifier: BSD-2-Clause-Patent
// 一加平板 Pro（OPD2404 / 3000×2120 @ 2x -> 1500×1060 pt 144Hz）
// Liquid Glass 虚拟键盘三形态几何规划、磁吸避让、连续捏合形变插值与 WCAG 2.1 配色引擎（纯 C++17，零框架依赖）。
#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>

namespace pad::osk {

struct Point {
    double x = 0.0;
    double y = 0.0;
};

struct Size {
    double width = 0.0;
    double height = 0.0;
};

struct Rect {
    double x = 0.0;
    double y = 0.0;
    double width = 0.0;
    double height = 0.0;

    constexpr double minX() const { return x; }
    constexpr double minY() const { return y; }
    constexpr double maxX() const { return x + width; }
    constexpr double maxY() const { return y + height; }
    constexpr double midX() const { return x + width * 0.5; }
    constexpr double midY() const { return y + height * 0.5; }
    constexpr bool isEmpty() const { return width <= 0.0 || height <= 0.0; }

    constexpr bool contains(Point p) const {
        return !isEmpty() && p.x >= x && p.x <= maxX() && p.y >= y && p.y <= maxY();
    }

    constexpr Rect insetBy(double dx, double dy) const {
        const double nw = width - dx * 2.0;
        const double nh = height - dy * 2.0;
        return {x + dx, y + dy, nw > 0.0 ? nw : 0.0, nh > 0.0 ? nh : 0.0};
    }

    constexpr Rect expandedBy(double dx, double dy) const {
        return {x - dx, y - dy, width + dx * 2.0, height + dy * 2.0};
    }

    double intersectionArea(const Rect &other) const {
        if (isEmpty() || other.isEmpty()) return 0.0;
        const double ix0 = std::max(minX(), other.minX());
        const double iy0 = std::max(minY(), other.minY());
        const double ix1 = std::min(maxX(), other.maxX());
        const double iy1 = std::min(maxY(), other.maxY());
        if (ix1 <= ix0 || iy1 <= iy0) return 0.0;
        return (ix1 - ix0) * (iy1 - iy0);
    }
};

// 三大核心形态：横屏底部停靠 / 悬浮迷你 / 竖屏底部全宽
enum class PresentationMode : int {
    Docked = 0,
    Floating = 1,
    Portrait = 2,
};

// 横屏底部停靠子布局：舒适精简 / Pro 完整桌面布局
enum class LandscapeStyle : int {
    Comfort = 0,
    Pro = 1,
};

// sRGB 色彩结构体，支持 WCAG 2.1 相对亮度与对比度计算
struct RGBA {
    double r = 0.0;
    double g = 0.0;
    double b = 0.0;
    double a = 1.0;

    RGBA over(const RGBA &bg) const {
        const double inv = 1.0 - a;
        return {r * a + bg.r * inv, g * a + bg.g * inv, b * a + bg.b * inv, 1.0};
    }

    static double linearize(double c) {
        return c <= 0.04045 ? (c / 12.92) : std::pow((c + 0.055) / 1.055, 2.4);
    }

    double relativeLuminance() const {
        return 0.2126 * linearize(r) + 0.7152 * linearize(g) + 0.0722 * linearize(b);
    }

    static double contrastRatio(const RGBA &c1, const RGBA &c2) {
        const double l1 = std::max(c1.relativeLuminance(), c2.relativeLuminance());
        const double l2 = std::min(c1.relativeLuminance(), c2.relativeLuminance());
        return (l1 + 0.05) / (l2 + 0.05);
    }
};

struct KbdPalette {
    RGBA backdropTint;
    RGBA backdropStroke;
    RGBA standardKeyBg;
    RGBA standardKeyPressedBg;
    RGBA functionKeyBg;
    RGBA functionKeyPressedBg;
    RGBA accentKeyBg;
    RGBA accentKeyPressedBg;
    RGBA shortcutKeyBg;
    RGBA primaryFg;
    RGBA secondaryFg;
    RGBA accentFg;
    RGBA grabberFill;

    static KbdPalette resolve(bool isDark, bool isFloating) {
        if (isDark) {
            const double tintAlpha = isFloating ? 0.92 : 0.91;
            return {
                {0.138, 0.138, 0.140, tintAlpha},
                {1.0, 1.0, 1.0, 0.18},
                {1.0, 1.0, 1.0, 0.16},
                {1.0, 1.0, 1.0, 0.34},
                {0.12, 0.12, 0.13, 0.96},
                {0.42, 0.44, 0.49, 0.98},
                {0.03, 0.42, 0.88, 0.99},
                {0.02, 0.32, 0.74, 1.0},
                {0.22, 0.23, 0.26, 0.88},
                {0.99, 0.99, 1.0, 1.0},
                {0.76, 0.78, 0.82, 1.0},
                {1.0, 1.0, 1.0, 1.0},
                {1.0, 1.0, 1.0, 0.36},
            };
        }
        const double tintAlpha = isFloating ? 0.88 : 0.87;
        return {
            {0.870, 0.879, 0.897, tintAlpha},
            {1.0, 1.0, 1.0, 0.78},
            {1.0, 1.0, 1.0, 0.88},
            {0.0, 0.0, 0.0, 0.14},
            {0.70, 0.73, 0.78, 0.94},
            {0.98, 0.98, 0.99, 0.99},
            {0.03, 0.42, 0.88, 0.98},
            {0.02, 0.32, 0.74, 1.0},
            {0.94, 0.95, 0.97, 0.92},
            {0.05, 0.05, 0.07, 1.0},
            {0.28, 0.30, 0.34, 1.0},
            {1.0, 1.0, 1.0, 1.0},
            {0.18, 0.20, 0.24, 0.50},
        };
    }

    // 针对 NSVisualEffectView(HUDWindow) 透射率补偿计算半透明洗色层颜色
    static RGBA computeBackdropWash(const RGBA &tint, bool reduceTransparency) {
        const double transmission = reduceTransparency ? 0.0 : (1.0 - tint.a) * 255.0 / 133.0;
        const double alpha = std::clamp(1.0 - transmission, 0.05, 1.0);
        auto ch = [&](double v) {
            return std::clamp((v * tint.a - transmission * 40.0 / 255.0) / alpha, 0.0, 1.0);
        };
        return {ch(tint.r), ch(tint.g), ch(tint.b), alpha};
    }
};

// 悬浮迷你键盘内部分区矩形（采用键面内部 top-left 坐标系）
struct FloatingSubRegions {
    Rect topBar;
    Rect keyplane;
    Rect footer;
    Rect globeButton;
    Rect grabberPill;
    Rect dismissButton;
};

struct Geometry {
    // 核心尺寸与阈值常量（对齐 OPD2404 1500×1060 pt 与 OPPO Pad Mini Liquid Glass 规范）
    static constexpr double kDockedLandscapeMaxH = 425.0;
    static constexpr double kDockedLandscapeMaxRatio = 0.50;
    static constexpr double kDockedPortraitMaxH = 340.0;
    static constexpr double kDockedPortraitMaxRatio = 0.38;
    static constexpr double kDockedCornerRadius = 28.0;
    static constexpr double kDockedTopBarH = 54.0;

    static constexpr double kFloatingSide = 334.0;
    static constexpr double kFloatingCornerRadius = 27.0;
    static constexpr double kFloatingTopBarH = 56.0;
    static constexpr double kFloatingKeyplaneH = 200.0;
    static constexpr double kFloatingFooterH = 78.0;

    static constexpr double kMagneticEdgeMargin = 15.0;
    static constexpr double kDockRegionBottomMargin = 30.0;

    static bool isPortraitScreen(const Rect &screen) {
        return screen.height >= screen.width;
    }

    // 结合用户偏好与当前屏幕方向，解析最终生效形态
    static PresentationMode resolveEffectiveMode(PresentationMode preferred, const Rect &screen) {
        if (preferred == PresentationMode::Floating) {
            return PresentationMode::Floating;
        }
        return isPortraitScreen(screen) ? PresentationMode::Portrait : PresentationMode::Docked;
    }

    // 计算停靠态（横屏停靠或竖屏全宽）高度
    static double dockedHeight(const Rect &screen) {
        if (isPortraitScreen(screen)) {
            return std::round(std::min(kDockedPortraitMaxH, screen.height * kDockedPortraitMaxRatio));
        }
        return std::round(std::min(kDockedLandscapeMaxH, screen.height * kDockedLandscapeMaxRatio));
    }

    // 计算停靠态屏幕矩形（AppKit bottom-left 原点：底边贴齐 screen.y）
    static Rect dockedRect(const Rect &screen) {
        const double h = dockedHeight(screen);
        return {screen.x, screen.y, screen.width, h};
    }

    // 计算悬浮迷你尺寸（常规 334×334 pt，极小屏幕下等比收缩不溢出）
    static Size floatingSize(const Rect &screen) {
        const double side = std::min(kFloatingSide, std::min(screen.width, screen.height));
        return {std::round(side), std::round(side)};
    }

    // 计算悬浮迷你内部三分区（顶部栏 56 pt + 四行紧凑键区 200 pt + 底部控制区 78 pt）
    static FloatingSubRegions floatingSubRegions(Size panelSize) {
        const double scaleY = panelSize.height / kFloatingSide;
        const double topH = std::round(kFloatingTopBarH * scaleY);
        const double keysH = std::round(kFloatingKeyplaneH * scaleY);
        const double footH = std::max(0.0, panelSize.height - topH - keysH);

        FloatingSubRegions out;
        out.topBar = {0.0, 0.0, panelSize.width, topH};
        out.keyplane = {0.0, topH, panelSize.width, keysH};
        out.footer = {0.0, topH + keysH, panelSize.width, footH};

        const double btnW = 48.0;
        const double btnH = 44.0;
        const double btnY = out.footer.y + std::round((footH - btnH) * 0.5);
        out.globeButton = {18.0, btnY, btnW, btnH};
        out.dismissButton = {panelSize.width - 18.0 - btnW, btnY, btnW, btnH};

        const double pillW = 92.0;
        const double pillH = 36.0;
        out.grabberPill = {
            std::round((panelSize.width - pillW) * 0.5),
            out.footer.y + std::round((footH - pillH) * 0.5),
            pillW,
            pillH,
        };
        return out;
    }

    // 停靠态内部分区（顶栏 54 pt + 主键面）
    static void dockedSubRegions(Size panelSize, Rect &outTopBar, Rect &outKeyplane) {
        const double topH = std::min(kDockedTopBarH, panelSize.height * 0.22);
        outTopBar = {0.0, 0.0, panelSize.width, std::round(topH)};
        outKeyplane = {0.0, outTopBar.height, panelSize.width, std::max(0.0, panelSize.height - outTopBar.height)};
    }

    // 判断悬浮框是否进入屏幕底部中央回坞热区：|midX - screenMidX| <= screenW/6 且距底边 <= 30 pt
    static bool inDockingRegion(const Rect &floatingFrame, const Rect &screen) {
        const double dxCenter = std::abs(floatingFrame.midX() - screen.midX());
        const double distBottom = floatingFrame.minY() - screen.minY();
        return dxCenter <= (screen.width / 6.0) && distBottom <= kDockRegionBottomMargin;
    }

    // 悬浮框边界钳制与左右 <= 15 pt 自动磁吸贴边
    static Rect clampAndSnapFloating(const Rect &frame, const Rect &screen, bool snap) {
        Rect r = frame;
        const double left = screen.minX();
        const double right = std::max(left, screen.maxX() - r.width);
        const double margin = snap ? kMagneticEdgeMargin : 0.0;
        if (r.x <= left + margin) {
            r.x = left;
        } else if (r.x >= right - margin) {
            r.x = right;
        }
        r.y = std::clamp(r.y, screen.minY(), std::max(screen.minY(), screen.maxY() - r.height));
        return r;
    }

    // 焦点输入框避让象限规划（AppKit bottom-left 坐标系，优先右下 -> 左下 -> 右上 -> 左上）
    static Point planFloatingOriginAvoidFocus(const Rect &focusedFrame,
                                              Size floatingSz,
                                              const Rect &visibleScreen,
                                              double edgeInset = 14.0,
                                              double margin = 16.0) {
        const double minX = visibleScreen.minX() + edgeInset;
        const double maxX = std::max(minX, visibleScreen.maxX() - floatingSz.width - edgeInset);
        const double minY = visibleScreen.minY() + edgeInset;
        const double maxY = std::max(minY, visibleScreen.maxY() - floatingSz.height - edgeInset);

        const Point candidates[4] = {
            {maxX, minY},  // 右下（默认首选）
            {minX, minY},  // 左下
            {maxX, maxY},  // 右上
            {minX, maxY},  // 左上
        };

        if (focusedFrame.isEmpty()) {
            return {std::round(candidates[0].x), std::round(candidates[0].y)};
        }

        const Rect avoid = focusedFrame.expandedBy(margin, margin);
        Point best = candidates[0];
        double bestOverlap = 1e30;
        for (const Point &pt : candidates) {
            const Rect candRect{pt.x, pt.y, floatingSz.width, floatingSz.height};
            const double area = candRect.intersectionArea(avoid);
            if (area < bestOverlap - 0.5) {
                bestOverlap = area;
                best = pt;
            }
        }
        return {std::round(best.x), std::round(best.y)};
    }

    // 双指捏合/张开连续形变进退度（0.0 = Floating，1.0 = Docked）
    static double pinchProgress(double scale, bool fromFloating, double dockedWidth) {
        const double ratio = std::max(1.01, dockedWidth / kFloatingSide);
        const double endScale = fromFloating ? ratio : (1.0 / ratio);
        const double raw = (scale - 1.0) / (endScale - 1.0);
        const double clamped = std::clamp(raw, 0.0, 1.0);
        return fromFloating ? clamped : (1.0 - clamped);
    }

    // 根据 progress（0.0=Floating .. 1.0=Docked）线性插值面板矩形与圆角
    static Rect interpolateRect(const Rect &floatingRect, const Rect &dockedR, double progress) {
        const double t = std::clamp(progress, 0.0, 1.0);
        return {
            floatingRect.x + (dockedR.x - floatingRect.x) * t,
            floatingRect.y + (dockedR.y - floatingRect.y) * t,
            floatingRect.width + (dockedR.width - floatingRect.width) * t,
            floatingRect.height + (dockedR.height - floatingRect.height) * t,
        };
    }

    static double interpolateCornerRadius(double progress) {
        const double t = std::clamp(progress, 0.0, 1.0);
        return kFloatingCornerRadius + (kDockedCornerRadius - kFloatingCornerRadius) * t;
    }

    // TextInputUI 分段曲线：键面缩放与辅助行淡入进度
    static double keyplaneMorphProgress(double fullProgress) {
        const double t = std::clamp(fullProgress, 0.0, 1.0);
        if (t <= 0.5) {
            return std::clamp((t - 0.3) / 0.4, 0.0, 1.0);
        }
        return t;
    }

    static double rowMorphProgress(double fullProgress) {
        return std::clamp((fullProgress - 0.4) / 0.35, 0.0, 1.0);
    }

    static bool isFiniteRect(const Rect &r) {
        return std::isfinite(r.x) && std::isfinite(r.y) &&
               std::isfinite(r.width) && std::isfinite(r.height) &&
               r.width > 0.0 && r.height > 0.0;
    }

    // 校验停靠态面板几何是否完整贴底全宽，防止捏合中断/旋转残留半形变矩形。
    static bool isValidDockedFrame(const Rect &frame, const Rect &screen) {
        if (!isFiniteRect(frame) || !isFiniteRect(screen)) return false;
        const Rect want = dockedRect(screen);
        return std::abs(frame.x - want.x) <= 2.0 &&
               std::abs(frame.y - want.y) <= 2.0 &&
               std::abs(frame.width - want.width) <= 2.0 &&
               std::abs(frame.height - want.height) <= 2.0;
    }

    // 校验悬浮迷你面板几何是否处于屏幕可见范围且保持标准方形尺寸。
    static bool isValidFloatingFrame(const Rect &frame, const Rect &screen) {
        if (!isFiniteRect(frame) || !isFiniteRect(screen)) return false;
        const Size want = floatingSize(screen);
        if (std::abs(frame.width - want.width) > 2.0 || std::abs(frame.height - want.height) > 2.0) {
            return false;
        }
        return frame.minX() >= screen.minX() - 2.0 &&
               frame.minY() >= screen.minY() - 2.0 &&
               frame.maxX() <= screen.maxX() + 2.0 &&
               frame.maxY() <= screen.maxY() + 2.0;
    }

    // 几何健康自愈：任意非法、越界或半形变残留矩形均收敛为标准合法矩形。
    static Rect sanitizeFrameForMode(PresentationMode mode, const Rect &frame, const Rect &screen) {
        if (!isFiniteRect(screen)) return dockedRect({0.0, 0.0, 1500.0, 1060.0});
        if (mode == PresentationMode::Floating) {
            if (isValidFloatingFrame(frame, screen)) return frame;
            const Size fl = floatingSize(screen);
            if (isFiniteRect(frame)) {
                return clampAndSnapFloating({frame.x, frame.y, fl.width, fl.height}, screen, true);
            }
            const Point orig = planFloatingOriginAvoidFocus({}, fl, screen);
            return {orig.x, orig.y, fl.width, fl.height};
        }
        return isValidDockedFrame(frame, screen) ? frame : dockedRect(screen);
    }

    // 144 Hz 临界/微欠阻尼弹簧步进（返回是否已收敛）
    static bool springStep(double &value,
                           double &velocity,
                           double target,
                           double stiffness,
                           double damping,
                           double dt) {
        const double stepDt = std::clamp(dt, 0.001, 0.033);
        const double accel = -stiffness * (value - target) - damping * velocity;
        velocity += accel * stepDt;
        value += velocity * stepDt;
        if (std::abs(value - target) < 0.001 && std::abs(velocity) < 0.002) {
            value = target;
            velocity = 0.0;
            return true;
        }
        return false;
    }
};

}  // namespace pad::osk
