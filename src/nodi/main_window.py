"""Programmatic AppKit settings-style main window for Nodi.

The window follows the Amical-inspired monochrome macOS Settings layout: a sidebar with
search and category rows on the left, and a scrollable detail pane with a page heading and
rounded card rows on the right. Surfaces, selection highlights, buttons and the large
capsule toggle switches use a calm black/white/grey palette (rainbow is reserved for the
app icon and a small brand accent). Everything uses AppKit controls, system fonts,
SF Symbols and NSVisualEffectView materials, so light and dark appearances work naturally.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import AppKit
import Foundation
import objc

from . import __version__, resources
from .hotkey import relevant_modifiers
from .input_device import (
    DeviceExclusionError,
    ExcludedDevice,
    HIDDeviceInfo,
    add_excluded_device,
    excluded_device_detail,
    excluded_device_from_detected,
    excluded_device_title,
    exclusion_key,
    hid_device_detail,
    normalize_excluded_devices,
    parse_manual_device_exclusion,
    remove_excluded_device,
)
from .login_item import DESCRIPTION as LOGIN_DESCRIPTION
from .ui_model import (
    RECORDER_ASSIGNED,
    RECORDER_CANCELLED,
    RECORDER_CLEARED,
    RECORDER_CONFLICT,
    RECORDER_ERROR,
    RECORDER_IGNORED,
    RECORDER_PREVIEW,
    SHORTCUT_ACTION_BY_ID,
    SHORTCUT_ACTION_INFOS,
    SIDEBAR_CATEGORIES,
    STATUS_DESCRIPTIONS,
    TONE_ACTIVE,
    TONE_ERROR,
    TONE_MUTED,
    TONE_NORMAL,
    TONE_WARNING,
    ShortcutRecorder,
    ShortcutRecorderResult,
    WindowActions,
    WindowSnapshot,
    default_shortcut_specs,
    filter_sidebar_categories,
    normalize_shortcut_specs,
    shortcut_conflict,
)

log = logging.getLogger(__name__)

_SIDEBAR_WIDTH = 208.0
_WINDOW_WIDTH = 900.0
_WINDOW_HEIGHT = 660.0
_MIN_WINDOW_HEIGHT = 560.0
_PROJECT_URL = "https://github.com/yukurust/keybind2me"

_STATUS_KEYS = ("calibration", "light", "cornix", "fine", "guard", "magnet", "camera")
_STATUS_TITLES = {
    "calibration": "位置合わせ",
    "light": "明るさ",
    "cornix": "Cornix キーボード",
    "fine": "微調整モード",
    "guard": "他の操作で一時停止",
    "magnet": "ボタンに吸着",
    "camera": "カメラ / 顔",
}
_PERMISSION_KEYS = ("camera", "accessibility", "input_monitoring")
_PERMISSION_STEPS = {
    "camera": "1.circle.fill",
    "accessibility": "2.circle.fill",
    "input_monitoring": "3.circle.fill",
}


def _primary_color(dark: bool = False) -> Any:
    """Monochrome accent (near-black in light mode, near-white in dark mode)."""
    if dark:
        return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.94, 0.94, 0.95, 1.0)
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.10, 0.10, 0.11, 1.0)


def _primary_text_color(dark: bool = False) -> Any:
    """Text colour drawn on top of :func:`_primary_color`."""
    if dark:
        return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.07, 0.07, 0.08, 1.0)
    return AppKit.NSColor.whiteColor()


def _toggle_on_color(dark: bool) -> Any:
    return _primary_color(dark)


def _toggle_off_color(dark: bool) -> Any:
    if dark:
        return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.33, 0.33, 0.36, 1.0)
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.80, 0.81, 0.84, 1.0)


class _FlippedStackView(AppKit.NSStackView):
    """Top-to-bottom stack used as a scroll view document view."""

    def isFlipped(self) -> bool:  # pragma: no cover - AppKit callback
        return True


class _DetailPanel(AppKit.NSView):
    def drawRect_(self, dirty_rect: Any) -> None:
        white = 0.10 if _view_is_dark(self) else 0.985
        AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(white, white, white, 1.0).setFill()
        AppKit.NSRectFill(dirty_rect)


class _PanelScrollView(AppKit.NSScrollView):
    def setScrollerStyle_(self, _style: int) -> None:
        # Keep the local overlay when AppKit reapplies the system preference.
        objc.super(_PanelScrollView, self).setScrollerStyle_(AppKit.NSScrollerStyleOverlay)


def _make_panel_scroll(frame: Any) -> Any:
    scroll = _PanelScrollView.alloc().initWithFrame_(frame)
    scroll.setDrawsBackground_(False)
    scroll.setAutomaticallyAdjustsContentInsets_(False)
    scroll.setHasVerticalScroller_(True)
    scroll.setScrollerStyle_(AppKit.NSScrollerStyleOverlay)
    scroll.verticalScroller().setControlSize_(AppKit.NSControlSizeSmall)
    scroll.setAutohidesScrollers_(True)
    scroll.setBorderType_(AppKit.NSNoBorder)
    scroll.setTranslatesAutoresizingMaskIntoConstraints_(False)
    return scroll


class _SettingsWindow(AppKit.NSWindow):
    def performKeyEquivalent_(self, event: Any) -> bool:
        flags = event.modifierFlags() & AppKit.NSEventModifierFlagDeviceIndependentFlagsMask
        key = event.charactersIgnoringModifiers()
        if flags == AppKit.NSEventModifierFlagCommand and key == "k":
            self.makeFirstResponder_(self.delegate()._search_field)
            return True
        return objc.super(_SettingsWindow, self).performKeyEquivalent_(event)


class _RainbowAccentView(AppKit.NSView):
    """Thin restrained rainbow accent used only as Nodi brand detailing."""

    @objc.python_method
    def configure(self, width: float = 120.0, height: float = 4.0) -> None:
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.widthAnchor().constraintEqualToConstant_(width).setActive_(True)
        self.heightAnchor().constraintEqualToConstant_(height).setActive_(True)
        self.setNeedsDisplay_(True)

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        try:
            bounds = self.bounds()
            if bounds.size.width <= 0 or bounds.size.height <= 0:
                return
            colors = [
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.23, 0.19, 1.0),
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.58, 0.0, 1.0),
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.80, 0.0, 1.0),
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.20, 0.78, 0.35, 1.0),
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.0, 0.68, 0.94, 1.0),
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.35, 0.34, 0.84, 1.0),
                AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.68, 0.32, 0.87, 1.0),
            ]
            path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                bounds, bounds.size.height / 2.0, bounds.size.height / 2.0
            )
            AppKit.NSGraphicsContext.saveGraphicsState()
            path.addClip()
            gradient = AppKit.NSGradient.alloc().initWithColors_(colors)
            gradient.drawInRect_angle_(bounds, 0.0)
            AppKit.NSGraphicsContext.restoreGraphicsState()
        except Exception:
            log.debug("could not draw rainbow accent", exc_info=True)


class ToggleSwitchView(AppKit.NSControl):
    """A large capsule toggle switch with a white knob, animation and VoiceOver support."""

    TRACK_WIDTH = 38.0
    TRACK_HEIGHT = 22.0
    KNOB_DIAMETER = 18.0
    HIT_WIDTH = 64.0
    HIT_HEIGHT = 40.0
    ANIMATION_SECONDS = 0.18

    @objc.python_method
    def configure(self, label: str, help_text: str = "") -> None:
        self._label_text = str(label)
        self._help_text = str(help_text)
        self._on = False
        self._progress = 0.0
        self._hovered = False
        self._pressed = False
        self._anim_timer: Any = None
        self._anim_from = 0.0
        self._anim_to = 0.0
        self._anim_start = 0.0
        self._tracking_area: Any = None
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.widthAnchor().constraintEqualToConstant_(self.HIT_WIDTH).setActive_(True)
        self.heightAnchor().constraintEqualToConstant_(self.HIT_HEIGHT).setActive_(True)
        try:
            self.setAccessibilityElement_(True)
            self.setAccessibilityRole_(AppKit.NSAccessibilityCheckBoxRole)
            self.setAccessibilityLabel_(self._label_text)
            self.setAccessibilityHelp_(self._help_text or self._label_text)
            self.setAccessibilityValue_(0)
            self.setAccessibilityEnabled_(True)
        except Exception:
            log.debug("could not configure toggle accessibility", exc_info=True)
        self.setToolTip_(self._label_text)
        try:
            self.setFocusRingType_(getattr(AppKit, "NSFocusRingTypeExterior", 2))
        except Exception:
            pass
        self.setNeedsDisplay_(True)

    @objc.python_method
    def _update_accessibility(self) -> None:
        try:
            self.setAccessibilityLabel_(self._label_text)
            self.setAccessibilityHelp_(self._help_text or self._label_text)
            self.setAccessibilityValue_(1 if self._on else 0)
            self.setAccessibilityEnabled_(bool(self.isEnabled()))
        except Exception:
            pass

    @objc.python_method
    def set_help_text(self, help_text: str) -> None:
        self._help_text = str(help_text)
        self._update_accessibility()

    @objc.python_method
    def is_on(self) -> bool:
        return bool(getattr(self, "_on", False))

    @objc.python_method
    def set_on(self, on: bool, animated: bool = False) -> bool:
        target_on = bool(on)
        target = 1.0 if target_on else 0.0
        if target_on == self._on:
            if self._anim_timer is not None:
                return False
            if abs(self._progress - target) < 0.001:
                return False
            self._progress = target
            self.setNeedsDisplay_(True)
            return False
        self._on = target_on
        self._update_accessibility()
        animate = bool(animated)
        if animate:
            try:
                window = self.window()
                animate = bool(window is not None and window.isVisible())
            except Exception:
                animate = False
        if animate:
            self._animate_to(target)
        else:
            self._stop_animation()
            self._progress = target
            self.setNeedsDisplay_(True)
        return True

    @objc.python_method
    def _stop_animation(self) -> None:
        timer = getattr(self, "_anim_timer", None)
        if timer is not None:
            try:
                timer.invalidate()
            except Exception:
                pass
        self._anim_timer = None

    @objc.python_method
    def _animate_to(self, target: float) -> None:
        self._stop_animation()
        if abs(target - self._progress) < 0.001:
            self._progress = target
            self.setNeedsDisplay_(True)
            return
        self._anim_from = self._progress
        self._anim_to = target
        self._anim_start = time.monotonic()
        try:
            self._anim_timer = (
                AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    1.0 / 120.0, self, "animateTick:", None, True
                )
            )
        except Exception:
            log.debug("could not start toggle animation", exc_info=True)
            self._anim_timer = None
            self._progress = target
            self.setNeedsDisplay_(True)

    def animateTick_(self, _timer: Any) -> None:  # pragma: no cover - timer callback
        elapsed = time.monotonic() - self._anim_start
        t = min(1.0, max(0.0, elapsed / self.ANIMATION_SECONDS))
        eased = 1.0 - (1.0 - t) ** 3
        self._progress = self._anim_from + (self._anim_to - self._anim_from) * eased
        self.setNeedsDisplay_(True)
        if t >= 1.0:
            self._progress = self._anim_to
            self._stop_animation()
            self.setNeedsDisplay_(True)

    @objc.python_method
    def _send_action(self) -> None:
        try:
            action = self.action()
            if action:
                AppKit.NSApplication.sharedApplication().sendAction_to_from_(
                    action, self.target(), self
                )
        except Exception:
            log.debug("could not send toggle action", exc_info=True)

    @objc.python_method
    def _user_toggle(self) -> None:
        if not self.isEnabled():
            return
        self.set_on(not self._on, animated=True)
        self._send_action()

    def performClick_(self, _sender: Any) -> None:
        self._user_toggle()

    def mouseDown_(self, event: Any) -> None:
        if not self.isEnabled():
            return
        self._pressed = True
        self.setNeedsDisplay_(True)
        window = self.window()
        if window is None:
            self._pressed = False
            self._user_toggle()
            return
        try:
            while True:
                next_event = window.nextEventMatchingMask_untilDate_inMode_dequeue_(
                    AppKit.NSEventMaskLeftMouseDragged | AppKit.NSEventMaskLeftMouseUp,
                    Foundation.NSDate.distantFuture(),
                    Foundation.NSDefaultRunLoopMode,
                    True,
                )
                if next_event is None:
                    break
                if next_event.type() == AppKit.NSEventTypeLeftMouseUp:
                    point = self.convertPoint_fromView_(next_event.locationInWindow(), None)
                    inside = AppKit.NSPointInRect(point, self.bounds())
                    self._pressed = False
                    self.setNeedsDisplay_(True)
                    if inside:
                        self._user_toggle()
                    break
        finally:
            if self._pressed:
                self._pressed = False
                self.setNeedsDisplay_(True)

    def updateTrackingAreas(self) -> None:
        try:
            objc.super(ToggleSwitchView, self).updateTrackingAreas()
        except Exception:
            pass
        area = getattr(self, "_tracking_area", None)
        if area is not None:
            try:
                self.removeTrackingArea_(area)
            except Exception:
                pass
        options = (
            AppKit.NSTrackingMouseEnteredAndExited
            | AppKit.NSTrackingActiveInKeyWindow
            | AppKit.NSTrackingInVisibleRect
        )
        area = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), options, self, None
        )
        self._tracking_area = area
        self.addTrackingArea_(area)

    def mouseEntered_(self, _event: Any) -> None:
        self._hovered = True
        self.setNeedsDisplay_(True)

    def mouseExited_(self, _event: Any) -> None:
        self._hovered = False
        self._pressed = False
        self.setNeedsDisplay_(True)

    def acceptsFirstResponder(self) -> bool:
        return True

    def acceptsFirstMouse_(self, _event: Any) -> bool:
        return True

    def keyDown_(self, event: Any) -> None:
        try:
            if int(event.keyCode()) in (49, 36):
                self._user_toggle()
                return
        except Exception:
            pass
        try:
            objc.super(ToggleSwitchView, self).keyDown_(event)
        except Exception:
            pass

    def accessibilityPerformPress(self) -> bool:
        self._user_toggle()
        return True

    @objc.python_method
    def _is_dark(self) -> bool:
        try:
            match = self.effectiveAppearance().bestMatchFromAppearancesWithNames_(
                [AppKit.NSAppearanceNameDarkAqua, AppKit.NSAppearanceNameAqua]
            )
            return str(match) == "NSAppearanceNameDarkAqua"
        except Exception:
            return False

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        try:
            bounds = self.bounds()
            hit_w = float(bounds.size.width)
            hit_h = float(bounds.size.height)
            track_w = self.TRACK_WIDTH
            track_h = self.TRACK_HEIGHT
            track_x = (hit_w - track_w) / 2.0
            track_y = (hit_h - track_h) / 2.0
            track_rect = AppKit.NSMakeRect(track_x, track_y, track_w, track_h)
            dark = self._is_dark()
            on_color = _toggle_on_color(dark)
            off_color = _toggle_off_color(dark)
            enabled = bool(self.isEnabled())
            progress = max(0.0, min(1.0, float(getattr(self, "_progress", 0.0))))
            hovered = bool(getattr(self, "_hovered", False))
            pressed = bool(getattr(self, "_pressed", False))
            if hovered and enabled:
                ring_rect = AppKit.NSInsetRect(track_rect, -3.5, -3.5)
                ring_color = (on_color if progress >= 0.5 else off_color).colorWithAlphaComponent_(
                    0.28 if pressed else 0.16
                )
                ring_color.setFill()
                AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    ring_rect, ring_rect.size.height / 2.0, ring_rect.size.height / 2.0
                ).fill()
            track_color = off_color.blendedColorWithFraction_ofColor_(progress, on_color)
            if not enabled:
                track_color = track_color.colorWithAlphaComponent_(0.45)
            track_color.setFill()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                track_rect, track_h / 2.0, track_h / 2.0
            ).fill()
            if dark:
                border_color = AppKit.NSColor.whiteColor().colorWithAlphaComponent_(0.14)
            else:
                border_color = AppKit.NSColor.blackColor().colorWithAlphaComponent_(0.10)
            if progress > 0.5:
                border_color = on_color.colorWithAlphaComponent_(0.35)
            if not enabled:
                border_color = border_color.colorWithAlphaComponent_(0.4)
            border_color.setStroke()
            border_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                AppKit.NSInsetRect(track_rect, 0.5, 0.5), track_h / 2.0 - 0.5, track_h / 2.0 - 0.5
            )
            border_path.setLineWidth_(1.0)
            border_path.stroke()
            knob_d = self.KNOB_DIAMETER
            if pressed and enabled:
                knob_d *= 0.94
            inset = 2.0
            off_x = track_x + inset
            on_x = track_x + track_w - inset - knob_d
            knob_x = off_x + (on_x - off_x) * progress
            knob_y = track_y + (track_h - knob_d) / 2.0
            knob_rect = AppKit.NSMakeRect(knob_x, knob_y, knob_d, knob_d)
            AppKit.NSGraphicsContext.saveGraphicsState()
            shadow = AppKit.NSShadow.alloc().init()
            shadow.setShadowBlurRadius_(4.0 if progress > 0.5 else 2.5)
            shadow.setShadowOffset_(AppKit.NSMakeSize(0.0, -1.0))
            shadow.setShadowColor_(
                AppKit.NSColor.blackColor().colorWithAlphaComponent_(0.34 if dark else 0.24)
            )
            shadow.set()
            if dark and progress >= 0.5:
                knob_color = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                    0.10, 0.10, 0.11, 1.0
                )
            else:
                knob_color = AppKit.NSColor.whiteColor()
            if not enabled:
                knob_color = knob_color.colorWithAlphaComponent_(0.75)
            knob_color.setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(knob_rect).fill()
            AppKit.NSGraphicsContext.restoreGraphicsState()
            AppKit.NSColor.blackColor().colorWithAlphaComponent_(0.06).setStroke()
            knob_border = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                AppKit.NSInsetRect(knob_rect, 0.5, 0.5)
            )
            knob_border.setLineWidth_(1.0)
            knob_border.stroke()
        except Exception:
            log.debug("could not draw toggle switch", exc_info=True)


class _BadgeView(AppKit.NSView):
    """Small tinted status pill (e.g. 許可済み / 未設定)."""

    @objc.python_method
    def configure(self, text: str = "", color: Any | None = None) -> None:
        self._color = color or AppKit.NSColor.secondaryLabelColor()
        self._text = text
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self._label = _make_label(
            text,
            size=11.0,
            weight=AppKit.NSFontWeightMedium,
            color=self._color,
            alignment=AppKit.NSTextAlignmentCenter,
        )
        self.addSubview_(self._label)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                self._label.leadingAnchor().constraintEqualToAnchor_constant_(
                    self.leadingAnchor(), 9.0
                ),
                self._label.trailingAnchor().constraintEqualToAnchor_constant_(
                    self.trailingAnchor(), -9.0
                ),
                self._label.centerYAnchor().constraintEqualToAnchor_(self.centerYAnchor()),
                self.heightAnchor().constraintEqualToConstant_(24.0),
                self.widthAnchor().constraintGreaterThanOrEqualToConstant_(58.0),
            ]
        )

    @objc.python_method
    def set_status(self, text: str, color: Any | None = None) -> None:
        self._text = text
        if color is not None:
            self._color = color
        self._label.setStringValue_(text)
        self._label.setTextColor_(self._color)
        self.setNeedsDisplay_(True)

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        try:
            color = getattr(self, "_color", AppKit.NSColor.secondaryLabelColor())
            color.colorWithAlphaComponent_(0.15).setFill()
            bounds = self.bounds()
            radius = bounds.size.height / 2.0
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                bounds, radius, radius
            ).fill()
        except Exception:
            log.debug("could not draw badge", exc_info=True)


def _view_is_dark(view: Any) -> bool:
    try:
        match = view.effectiveAppearance().bestMatchFromAppearancesWithNames_(
            [AppKit.NSAppearanceNameDarkAqua, AppKit.NSAppearanceNameAqua]
        )
        return str(match) == "NSAppearanceNameDarkAqua"
    except Exception:
        return False


class KeycapView(AppKit.NSView):
    """A keycap-style badge showing the shortcut for one action (or 未設定)."""

    @objc.python_method
    def configure(self, text: str = "未設定", unassigned: bool = True) -> None:
        self._text = str(text)
        self._unassigned = bool(unassigned)
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self._label = _make_label(
            self._text,
            size=13.0,
            weight=AppKit.NSFontWeightSemibold,
            color=(
                AppKit.NSColor.tertiaryLabelColor()
                if self._unassigned
                else AppKit.NSColor.labelColor()
            ),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        self.addSubview_(self._label)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                self._label.leadingAnchor().constraintEqualToAnchor_constant_(
                    self.leadingAnchor(), 12.0
                ),
                self._label.trailingAnchor().constraintEqualToAnchor_constant_(
                    self.trailingAnchor(), -12.0
                ),
                self._label.centerYAnchor().constraintEqualToAnchor_(self.centerYAnchor()),
                self.heightAnchor().constraintEqualToConstant_(28.0),
                self.widthAnchor().constraintGreaterThanOrEqualToConstant_(68.0),
            ]
        )
        try:
            self.setContentHuggingPriority_forOrientation_(
                760.0, AppKit.NSLayoutConstraintOrientationHorizontal
            )
            self.setContentCompressionResistancePriority_forOrientation_(
                760.0, AppKit.NSLayoutConstraintOrientationHorizontal
            )
        except Exception:
            pass
        self.setToolTip_(self._text)
        self.setNeedsDisplay_(True)

    @objc.python_method
    def set_key(self, text: str, unassigned: bool = False) -> None:
        self._text = str(text)
        self._unassigned = bool(unassigned)
        label = getattr(self, "_label", None)
        if label is not None:
            label.setStringValue_(self._text)
            label.setTextColor_(
                AppKit.NSColor.tertiaryLabelColor()
                if self._unassigned
                else AppKit.NSColor.labelColor()
            )
        self.setNeedsDisplay_(True)

    @objc.python_method
    def text(self) -> str:
        return str(getattr(self, "_text", ""))

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        try:
            bounds = self.bounds()
            if bounds.size.width <= 0 or bounds.size.height <= 0:
                return
            dark = _view_is_dark(self)
            rect = AppKit.NSInsetRect(bounds, 0.5, 0.5)
            radius = 7.0
            if getattr(self, "_unassigned", False):
                fill = AppKit.NSColor.labelColor().colorWithAlphaComponent_(
                    0.04 if dark else 0.03
                )
                border = AppKit.NSColor.separatorColor().colorWithAlphaComponent_(0.85)
            else:
                fill = AppKit.NSColor.labelColor().colorWithAlphaComponent_(
                    0.15 if dark else 0.07
                )
                border = AppKit.NSColor.separatorColor()
            fill.setFill()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                rect, radius, radius
            ).fill()
            border.setStroke()
            path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                AppKit.NSInsetRect(rect, 0.5, 0.5), radius - 0.5, radius - 0.5
            )
            path.setLineWidth_(1.0)
            path.stroke()
        except Exception:
            log.debug("could not draw keycap", exc_info=True)


class _RecorderKeyCardView(AppKit.NSView):
    """Large rounded key display used inside the shortcut recording sheet."""

    TONES = ("muted", "normal", "active", "warning", "error")

    @objc.python_method
    def configure(self) -> None:
        self._text = "—"
        self._tone = "muted"
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self._label = _make_label(
            "—",
            size=25.0,
            weight=AppKit.NSFontWeightBold,
            color=AppKit.NSColor.tertiaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        self.addSubview_(self._label)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                self._label.leadingAnchor().constraintEqualToAnchor_constant_(
                    self.leadingAnchor(), 16.0
                ),
                self._label.trailingAnchor().constraintEqualToAnchor_constant_(
                    self.trailingAnchor(), -16.0
                ),
                self._label.centerYAnchor().constraintEqualToAnchor_(self.centerYAnchor()),
                self.widthAnchor().constraintEqualToConstant_(320.0),
                self.heightAnchor().constraintEqualToConstant_(68.0),
            ]
        )
        self.setNeedsDisplay_(True)

    @objc.python_method
    def set_display(self, text: str, tone: str = "muted") -> None:
        self._text = str(text) if text else "—"
        self._tone = tone if tone in self.TONES else "normal"
        label = getattr(self, "_label", None)
        if label is not None:
            label.setStringValue_(self._text)
            dark = _view_is_dark(self)
            colors = {
                "muted": AppKit.NSColor.tertiaryLabelColor(),
                "normal": AppKit.NSColor.labelColor(),
                "active": _primary_color(dark),
                "warning": AppKit.NSColor.systemOrangeColor(),
                "error": AppKit.NSColor.systemRedColor(),
            }
            label.setTextColor_(colors.get(self._tone, AppKit.NSColor.labelColor()))
        self.setNeedsDisplay_(True)

    @objc.python_method
    def text(self) -> str:
        return str(getattr(self, "_text", ""))

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        try:
            bounds = self.bounds()
            if bounds.size.width <= 0 or bounds.size.height <= 0:
                return
            dark = _view_is_dark(self)
            rect = AppKit.NSInsetRect(bounds, 1.0, 1.0)
            radius = 12.0
            fill = AppKit.NSColor.labelColor().colorWithAlphaComponent_(
                0.17 if dark else 0.075
            )
            tone = getattr(self, "_tone", "muted")
            border_colors = {
                "muted": AppKit.NSColor.separatorColor(),
                "normal": AppKit.NSColor.separatorColor(),
                "active": _primary_color(dark).colorWithAlphaComponent_(0.75),
                "warning": AppKit.NSColor.systemOrangeColor().colorWithAlphaComponent_(0.85),
                "error": AppKit.NSColor.systemRedColor().colorWithAlphaComponent_(0.85),
            }
            border = border_colors.get(tone, AppKit.NSColor.separatorColor())
            AppKit.NSGraphicsContext.saveGraphicsState()
            shadow = AppKit.NSShadow.alloc().init()
            shadow.setShadowBlurRadius_(4.0)
            shadow.setShadowOffset_(AppKit.NSMakeSize(0.0, -1.5))
            shadow.setShadowColor_(
                AppKit.NSColor.blackColor().colorWithAlphaComponent_(0.28 if dark else 0.14)
            )
            shadow.set()
            fill.setFill()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                rect, radius, radius
            ).fill()
            AppKit.NSGraphicsContext.restoreGraphicsState()
            border.setStroke()
            path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                AppKit.NSInsetRect(rect, 0.5, 0.5), radius - 0.5, radius - 0.5
            )
            path.setLineWidth_(1.5)
            path.stroke()
        except Exception:
            log.debug("could not draw recorder key card", exc_info=True)


class _ShortcutRecorderWindow(AppKit.NSWindow):
    """Sheet window that routes Listen key/flags/mouse events to the recorder callbacks."""

    @objc.python_method
    def configure_callbacks(self, on_key: Any, on_flags: Any, on_mouse: Any = None) -> None:
        self._key_callback = on_key
        self._flags_callback = on_flags
        self._mouse_callback = on_mouse

    def canBecomeKeyWindow(self) -> bool:
        return True

    def canBecomeMainWindow(self) -> bool:
        return False

    def sendEvent_(self, event: Any) -> None:
        try:
            etype = event.type()
            if etype == AppKit.NSEventTypeKeyDown:
                callback = getattr(self, "_key_callback", None)
                if callback is not None:
                    callback(event)
                    return
            elif etype == AppKit.NSEventTypeFlagsChanged:
                callback = getattr(self, "_flags_callback", None)
                if callback is not None:
                    callback(event)
                    return
            elif etype in (
                AppKit.NSEventTypeLeftMouseDown,
                AppKit.NSEventTypeRightMouseDown,
                AppKit.NSEventTypeOtherMouseDown,
            ):
                callback = getattr(self, "_mouse_callback", None)
                if callback is not None:
                    # Let clicks on sheet buttons (置き換える / キャンセル etc.) reach AppKit.
                    point = event.locationInWindow()
                    hit = self.contentView().hitTest_(point) if self.contentView() else None
                    view = hit
                    on_button = False
                    while view is not None:
                        if isinstance(view, AppKit.NSButton):
                            on_button = True
                            break
                        view = view.superview()
                    if not on_button:
                        callback(event)
                        return
        except Exception:
            log.debug("shortcut recorder event handling failed", exc_info=True)
        try:
            objc.super(_ShortcutRecorderWindow, self).sendEvent_(event)
        except Exception:
            log.debug("could not forward key event", exc_info=True)


class ShortcutRecorderSheet(Foundation.NSObject):
    """Modal sheet that records a shortcut for one action and saves it immediately."""

    WIDTH = 500.0
    HEIGHT = 420.0
    MESSAGE_WIDTH = 420.0

    @objc.python_method
    def _setup(
        self,
        action_id: str,
        specs: dict[str, str],
        save_callback: Any,
        on_saved: Any,
        on_closed: Any = None,
        *,
        mouse_triggers_enabled: bool = False,
    ) -> None:
        self._action_id = action_id
        self._all_specs = normalize_shortcut_specs(specs)
        self._mouse_triggers_enabled = bool(mouse_triggers_enabled)
        self._recorder = ShortcutRecorder(
            action_id,
            self._all_specs,
            mouse_triggers_enabled=self._mouse_triggers_enabled,
        )
        self._save_callback = save_callback
        self._on_saved = on_saved
        self._on_closed = on_closed
        self._window: Any = None
        self._closed = False
        self._mode = "recording"
        self._pending_spec = ""
        self._parent_window: Any = None
        self._build()

    # ------------------------------------------------------------------ building
    @objc.python_method
    def _build(self) -> None:
        info = SHORTCUT_ACTION_BY_ID[self._action_id]
        rect = AppKit.NSMakeRect(0.0, 0.0, self.WIDTH, self.HEIGHT)
        style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskFullSizeContentView
        window = _ShortcutRecorderWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, style, AppKit.NSBackingStoreBuffered, False
        )
        window.setTitle_("")
        window.setTitlebarAppearsTransparent_(True)
        window.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        window.setReleasedWhenClosed_(False)
        window.setHasShadow_(True)
        window.configure_callbacks(
            self._handle_key_event, self._handle_flags_event, self._handle_mouse_event
        )
        try:
            window.setOpaque_(False)
            window.setBackgroundColor_(AppKit.NSColor.clearColor())
        except Exception:
            pass

        root = AppKit.NSVisualEffectView.alloc().initWithFrame_(rect)
        root.setMaterial_(AppKit.NSVisualEffectMaterialWindowBackground)
        root.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        root.setState_(AppKit.NSVisualEffectStateActive)
        root.setWantsLayer_(True)
        try:
            layer = root.layer()
            if layer is not None:
                layer.setCornerRadius_(16.0)
                layer.setMasksToBounds_(True)
        except Exception:
            log.debug("could not configure recorder sheet rounding", exc_info=True)
        window.setContentView_(root)
        self._window = window
        self._root = root

        stack = _vstack(11.0, alignment=AppKit.NSLayoutAttributeCenterX)
        root.addSubview_(stack)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                stack.leadingAnchor().constraintEqualToAnchor_constant_(
                    root.leadingAnchor(), 28.0
                ),
                stack.trailingAnchor().constraintEqualToAnchor_constant_(
                    root.trailingAnchor(), -28.0
                ),
                stack.topAnchor().constraintEqualToAnchor_constant_(root.topAnchor(), 24.0),
                stack.bottomAnchor().constraintLessThanOrEqualToAnchor_constant_(
                    root.bottomAnchor(), -20.0
                ),
            ]
        )

        caption = _make_label(
            "Listen — ショートカットを設定",
            size=12.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        action_title = _make_label(
            info.title,
            size=18.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        self._instruction_label = _make_label(
            "Listen 中 — 次に入力するキー / マウスボタンを待っています",
            size=22.0,
            weight=AppKit.NSFontWeightBold,
            color=AppKit.NSColor.labelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        self._key_card = _RecorderKeyCardView.alloc().init()
        self._key_card.configure()
        self._key_card.set_display(self._recorder.current_spec or "—", "muted")
        self._hint_label = _make_label(
            "修飾キー（⌃ ⌥ ⇧ ⌘）と組み合わせるか、F13〜F20 などのファンクションキーを"
            "押してください。クリックをトリガーとして有効にしている場合は、マウスボタンでも"
            "設定できます。Esc でキャンセル、Delete で未割り当てにします。",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
            wraps=True,
            max_lines=0,
        )
        self._hint_label.setPreferredMaxLayoutWidth_(self.MESSAGE_WIDTH)
        self._hint_label.widthAnchor().constraintEqualToConstant_(self.MESSAGE_WIDTH).setActive_(
            True
        )
        self._current_label = _make_label(
            "",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        self._message_label = _make_label(
            "",
            size=12.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
            wraps=True,
            max_lines=0,
        )
        self._message_label.setPreferredMaxLayoutWidth_(self.MESSAGE_WIDTH)
        self._message_label.widthAnchor().constraintEqualToConstant_(
            self.MESSAGE_WIDTH
        ).setActive_(True)
        self._message_label.setHidden_(True)

        self._replace_button = _make_primary_button(
            "置き換える",
            symbol="arrow.triangle.2.circlepath",
            target=self,
            action="onReplace:",
            tooltip="このキーを優先し、ほかのコマンドの割り当てを外します",
            min_width=128.0,
        )
        self._replace_button.setHidden_(True)
        self._clear_button = _make_button(
            "未割り当てにする",
            target=self,
            action="onClear:",
            tooltip="このコマンドのキーを未設定にします（Delete キーでも可）",
            min_width=124.0,
        )
        self._reset_button = _make_button(
            "初期値に戻す",
            target=self,
            action="onReset:",
            tooltip="このコマンドの既定のキーに戻します",
            min_width=104.0,
        )
        self._cancel_button = _make_button(
            "キャンセル",
            target=self,
            action="onCancel:",
            tooltip="変更せずに閉じます（Esc）",
            min_width=80.0,
        )
        buttons = _hstack(8.0)
        buttons.setDetachesHiddenViews_(True)
        buttons.addArrangedSubview_(self._replace_button)
        buttons.addArrangedSubview_(self._clear_button)
        buttons.addArrangedSubview_(self._reset_button)
        buttons.addArrangedSubview_(self._cancel_button)
        self._buttons_row = buttons

        for child in (
            caption,
            action_title,
            self._instruction_label,
            self._key_card,
            self._hint_label,
            self._current_label,
            self._message_label,
            buttons,
        ):
            stack.addArrangedSubview_(child)
        self._refresh_current_label()
        self._update_buttons()
        root.layoutSubtreeIfNeeded()

    @objc.python_method
    def _refresh_current_label(self) -> None:
        spec = self._recorder.current_spec
        self._current_label.setStringValue_(f"現在: {spec or '未設定'}")

    @objc.python_method
    def _update_buttons(self) -> None:
        conflict = self._mode == "conflict"
        self._replace_button.setHidden_(not conflict)
        self._clear_button.setHidden_(conflict)
        has_default = bool(self._recorder.default_spec)
        self._reset_button.setHidden_(conflict or not has_default)
        self._reset_button.setEnabled_(
            has_default and self._recorder.current_spec != self._recorder.default_spec
        )
        try:
            self._buttons_row.layoutSubtreeIfNeeded()
        except Exception:
            pass

    @objc.python_method
    def _set_message(self, text: str, tone: str) -> None:
        label = self._message_label
        if not text:
            label.setStringValue_("")
            label.setHidden_(True)
            return
        label.setStringValue_(text)
        label.setToolTip_(text)
        colors = {
            "error": AppKit.NSColor.systemRedColor(),
            "warning": AppKit.NSColor.systemOrangeColor(),
            "secondary": AppKit.NSColor.secondaryLabelColor(),
        }
        label.setTextColor_(colors.get(tone, AppKit.NSColor.secondaryLabelColor()))
        label.setHidden_(False)
        try:
            self._root.layoutSubtreeIfNeeded()
        except Exception:
            pass

    # ------------------------------------------------------------------ event handling
    @objc.python_method
    def _handle_key_event(self, event: Any) -> None:
        try:
            keycode = int(event.keyCode())
            flags = int(event.modifierFlags())
            is_repeat = bool(event.isARepeat())
        except Exception:
            return
        self.handle_key(keycode, flags, is_repeat)

    @objc.python_method
    def _handle_flags_event(self, event: Any) -> None:
        try:
            flags = int(event.modifierFlags())
        except Exception:
            return
        self.handle_modifiers(flags)

    @objc.python_method
    def _handle_mouse_event(self, event: Any) -> None:
        try:
            button = int(event.buttonNumber())
        except Exception:
            return
        self.handle_mouse(button)

    @objc.python_method
    def handle_mouse(self, button: int) -> ShortcutRecorderResult | None:
        """Record a mouse button press as this action's trigger (Listen mode)."""
        if self._closed:
            return None
        result = self._recorder.mouse_pressed(button)
        if result.status == RECORDER_ERROR:
            self._mode = "recording"
            self._pending_spec = ""
            self._key_card.set_display(result.preview or "—", "error")
            self._set_message(result.message, "error")
            self._update_buttons()
            return result
        if result.status == RECORDER_ASSIGNED:
            self._mode = "recording"
            self._pending_spec = ""
            self._key_card.set_display(result.preview, "active")
            self._set_message("", "secondary")
            self._update_buttons()
            self._commit(result.spec)
            return result
        if result.status == RECORDER_CONFLICT:
            self._mode = "conflict"
            self._pending_spec = result.spec
            self._key_card.set_display(result.preview, "warning")
            self._set_message(result.message, "warning")
            self._update_buttons()
            return result
        return result

    @objc.python_method
    def handle_modifiers(self, modifier_flags: int) -> ShortcutRecorderResult | None:
        if self._closed or self._mode != "recording":
            return None
        result = self._recorder.modifiers_changed(modifier_flags)
        if result.preview:
            self._key_card.set_display(result.preview, "active")
        else:
            self._key_card.set_display("—", "muted")
        self._set_message(result.message, "secondary")
        return result

    @objc.python_method
    def handle_key(
        self, keycode: int, modifier_flags: int, is_repeat: bool = False
    ) -> ShortcutRecorderResult | None:
        if self._closed:
            return None
        if (
            self._mode == "conflict"
            and self._pending_spec
            and int(keycode) in (36, 76)
            and relevant_modifiers(modifier_flags) == 0
        ):
            # Return / Enter confirms the highlighted 置き換える button.
            result = ShortcutRecorderResult(
                RECORDER_ASSIGNED, preview=self._pending_spec, spec=self._pending_spec
            )
            self._mode = "recording"
            self._pending_spec = ""
            self._key_card.set_display(result.preview, "active")
            self._set_message("", "secondary")
            self._update_buttons()
            self._commit(result.spec)
            return result
        result = self._recorder.key_pressed(keycode, modifier_flags, is_repeat)
        if result.status == RECORDER_IGNORED:
            return result
        if result.status == RECORDER_CANCELLED:
            self.close()
            return result
        if result.status == RECORDER_CLEARED:
            self._key_card.set_display("未設定", "warning")
            self._set_message("", "secondary")
            self._commit("")
            return result
        if result.status == RECORDER_ERROR:
            self._mode = "recording"
            self._pending_spec = ""
            self._key_card.set_display(result.preview or "—", "error")
            self._set_message(result.message, "error")
            self._update_buttons()
            return result
        if result.status == RECORDER_ASSIGNED:
            self._mode = "recording"
            self._pending_spec = ""
            self._key_card.set_display(result.preview, "active")
            self._set_message("", "secondary")
            self._update_buttons()
            self._commit(result.spec)
            return result
        if result.status == RECORDER_CONFLICT:
            self._mode = "conflict"
            self._pending_spec = result.spec
            self._key_card.set_display(result.preview, "warning")
            self._set_message(result.message, "warning")
            self._update_buttons()
            return result
        if result.status == RECORDER_PREVIEW:
            self.handle_modifiers(modifier_flags)
            return result
        return result

    @objc.python_method
    def _commit(self, spec: str) -> bool:
        new_specs = self._recorder.resolved_for(spec)
        error = None
        if self._save_callback is not None:
            try:
                error = self._save_callback(new_specs)
            except Exception as e:
                log.exception("shortcut save callback failed")
                error = f"ショートカットを保存できませんでした: {e}"
        if error:
            self._mode = "recording"
            self._pending_spec = ""
            self._set_message(str(error), "error")
            self._update_buttons()
            return False
        self._mode = "saved"
        if self._on_saved is not None:
            try:
                self._on_saved(new_specs)
            except Exception:
                log.exception("shortcut saved callback failed")
        self.close()
        return True

    # ------------------------------------------------------------------ lifecycle
    @objc.python_method
    def show(self, parent_window: Any = None) -> None:
        if self._window is None:
            return
        self._parent_window = parent_window
        if parent_window is not None:
            try:
                visible = bool(parent_window.isVisible())
            except Exception:
                visible = False
            if visible:
                try:
                    parent_window.beginSheet_completionHandler_(self._window, None)
                except Exception:
                    try:
                        parent_window.beginSheet_completionHandler_(
                            self._window, lambda _response: None
                        )
                    except Exception:
                        log.debug("could not begin shortcut sheet", exc_info=True)
                        self._window.makeKeyAndOrderFront_(None)
                return
        self._window.makeKeyAndOrderFront_(None)

    @objc.python_method
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        window = self._window
        parent = self._parent_window
        try:
            if parent is not None and window is not None:
                try:
                    if parent.attachedSheet() is window:
                        parent.endSheet_(window)
                    else:
                        window.orderOut_(None)
                except Exception:
                    window.orderOut_(None)
            elif window is not None:
                window.orderOut_(None)
        except Exception:
            log.debug("could not close shortcut sheet", exc_info=True)
        callback = self._on_closed
        if callback is not None:
            try:
                callback()
            except Exception:
                log.debug("shortcut sheet closed callback failed", exc_info=True)

    @objc.python_method
    def is_open(self) -> bool:
        return not self._closed

    @objc.python_method
    def action_id(self) -> str:
        return self._action_id

    @objc.python_method
    def mode(self) -> str:
        return self._mode

    @objc.python_method
    def preview_text(self) -> str:
        return self._key_card.text()

    @objc.python_method
    def message_text(self) -> str:
        try:
            return str(self._message_label.stringValue())
        except Exception:
            return ""

    @objc.python_method
    def instruction_text(self) -> str:
        return str(self._instruction_label.stringValue())

    # ------------------------------------------------------------------ button actions
    def onReplace_(self, _sender: Any) -> None:
        if self._pending_spec:
            self._commit(self._pending_spec)

    def onClear_(self, _sender: Any) -> None:
        self._commit("")

    def onReset_(self, _sender: Any) -> None:
        default = self._recorder.default_spec
        if not default:
            return
        conflict = shortcut_conflict(self._all_specs, self._action_id, default)
        if conflict is not None:
            other_id, other_title = conflict
            self._mode = "conflict"
            self._pending_spec = default
            self._key_card.set_display(default, "warning")
            self._set_message(
                f"「{default}」は「{other_title}」に割り当てられています。"
                f"置き換えると「{other_title}」は未割り当てになります。",
                "warning",
            )
            self._update_buttons()
            return
        self._commit(default)

    def onCancel_(self, _sender: Any) -> None:
        self.close()


class DeviceExclusionSheet(Foundation.NSObject):
    """Sheet for adding an input-guard exclusion from detected HID devices or manually."""

    WIDTH = 564.0
    MARGIN = 28.0
    MESSAGE_WIDTH = WIDTH - MARGIN * 2

    @objc.python_method
    def _setup(
        self,
        devices: Any,
        existing: Any,
        save_callback: Any,
        on_saved: Any,
        on_closed: Any = None,
    ) -> None:
        self._devices: tuple[HIDDeviceInfo, ...] = tuple(devices or ())
        self._existing: tuple[ExcludedDevice, ...] = normalize_excluded_devices(
            existing or ()
        )
        self._save_callback = save_callback
        self._on_saved = on_saved
        self._on_closed = on_closed
        self._window: Any = None
        self._root: Any = None
        self._closed = False
        self._parent_window: Any = None
        self._detected_buttons: list[Any] = []
        self._build()

    # ------------------------------------------------------------------ building
    @objc.python_method
    def _make_text_field(self, placeholder: str, width: float) -> Any:
        field = AppKit.NSTextField.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, width, 30.0)
        )
        field.setPlaceholderString_(placeholder)
        field.setFont_(AppKit.NSFont.systemFontOfSize_(13.0))
        field.setBezeled_(True)
        field.setEditable_(True)
        field.setSelectable_(True)
        try:
            field.setBezelStyle_(AppKit.NSTextFieldRoundedBezel)
        except Exception:
            pass
        field.setTranslatesAutoresizingMaskIntoConstraints_(False)
        field.heightAnchor().constraintEqualToConstant_(30.0).setActive_(True)
        field.widthAnchor().constraintEqualToConstant_(width).setActive_(True)
        return field

    @objc.python_method
    def _make_device_row(
        self,
        title: str,
        description: str,
        symbol: str,
        accessory: Any | None = None,
        *,
        min_height: float = 44.0,
    ) -> Any:
        row = _hstack(10.0)
        row.setEdgeInsets_(AppKit.NSEdgeInsetsMake(6.0, 12.0, 6.0, 12.0))
        row.heightAnchor().constraintGreaterThanOrEqualToConstant_(min_height).setActive_(True)
        row.addArrangedSubview_(
            _make_icon_view(symbol, 16.0, tint=AppKit.NSColor.secondaryLabelColor())
        )
        text_stack = _vstack(1.0)
        title_label = _make_label(
            title,
            size=13.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        desc_label = _make_label(
            description,
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
        )
        desc_label.setToolTip_(description)
        text_stack.addArrangedSubview_(title_label)
        text_stack.addArrangedSubview_(desc_label)
        _pin_width(desc_label, text_stack)
        row.addArrangedSubview_(text_stack)
        row.addArrangedSubview_(_make_spacer(8.0))
        if accessory is not None:
            row.addArrangedSubview_(accessory)
        return row

    @objc.python_method
    def _device_already_excluded(self, device: HIDDeviceInfo) -> bool:
        try:
            rule = excluded_device_from_detected(device)
        except DeviceExclusionError:
            return False
        key = exclusion_key(rule)
        return any(exclusion_key(item) == key for item in self._existing)

    @objc.python_method
    def _build(self) -> None:
        content_w = self.WIDTH - self.MARGIN * 2
        if self._devices:
            list_height = max(56.0, min(196.0, len(self._devices) * 44.0 + 8.0))
        else:
            list_height = 64.0
        window_height = 392.0 + list_height
        rect = AppKit.NSMakeRect(0.0, 0.0, self.WIDTH, window_height)
        style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskFullSizeContentView
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, style, AppKit.NSBackingStoreBuffered, False
        )
        window.setTitle_("")
        window.setTitlebarAppearsTransparent_(True)
        window.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        window.setReleasedWhenClosed_(False)
        window.setHasShadow_(True)
        try:
            window.setOpaque_(False)
            window.setBackgroundColor_(AppKit.NSColor.clearColor())
        except Exception:
            pass

        root = AppKit.NSVisualEffectView.alloc().initWithFrame_(rect)
        root.setMaterial_(AppKit.NSVisualEffectMaterialWindowBackground)
        root.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        root.setState_(AppKit.NSVisualEffectStateActive)
        root.setWantsLayer_(True)
        try:
            layer = root.layer()
            if layer is not None:
                layer.setCornerRadius_(16.0)
                layer.setMasksToBounds_(True)
        except Exception:
            log.debug("could not configure device sheet rounding", exc_info=True)
        window.setContentView_(root)
        self._window = window
        self._root = root

        stack = _vstack(10.0, alignment=AppKit.NSLayoutAttributeLeading)
        root.addSubview_(stack)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                stack.leadingAnchor().constraintEqualToAnchor_constant_(
                    root.leadingAnchor(), self.MARGIN
                ),
                stack.trailingAnchor().constraintEqualToAnchor_constant_(
                    root.trailingAnchor(), -self.MARGIN
                ),
                stack.topAnchor().constraintEqualToAnchor_constant_(root.topAnchor(), 24.0),
                stack.bottomAnchor().constraintLessThanOrEqualToAnchor_constant_(
                    root.bottomAnchor(), -20.0
                ),
            ]
        )

        caption = _make_label(
            "入力ガードの除外機器",
            size=12.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.secondaryLabelColor(),
        )
        title = _make_label(
            "除外する機器を追加",
            size=20.0,
            weight=AppKit.NSFontWeightBold,
            color=AppKit.NSColor.labelColor(),
        )
        lead = _make_label(
            "ここに追加した機器からのクリック・スクロール・移動では、入力ガードによる"
            "一時停止が起きなくなります。",
            size=12.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=True,
            max_lines=0,
        )
        lead.setPreferredMaxLayoutWidth_(content_w)
        lead.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        stack.addArrangedSubview_(caption)
        stack.addArrangedSubview_(title)
        stack.addArrangedSubview_(lead)

        detected_heading = _make_label(
            "接続中の HID 機器",
            size=12.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.secondaryLabelColor(),
        )
        stack.addArrangedSubview_(detected_heading)

        scroll = _make_panel_scroll(
            AppKit.NSMakeRect(0.0, 0.0, content_w, list_height)
        )
        scroll.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        scroll.heightAnchor().constraintEqualToConstant_(list_height).setActive_(True)
        doc = _FlippedStackView.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, content_w, 10.0)
        )
        doc.setOrientation_(AppKit.NSUserInterfaceLayoutOrientationVertical)
        doc.setAlignment_(AppKit.NSLayoutAttributeLeading)
        doc.setSpacing_(0.0)
        doc.setDetachesHiddenViews_(True)
        if self._devices:
            for index, device in enumerate(self._devices):
                if index:
                    _add_fill(doc, _make_inset_separator(inset=12.0))
                already = self._device_already_excluded(device)
                add_button = _make_button(
                    "追加済み" if already else "追加",
                    target=self,
                    action="onAddDetected:",
                    tooltip=(
                        "この機器はすでに除外されています"
                        if already
                        else "この機器を入力ガードの除外対象に追加します"
                    ),
                    min_width=72.0,
                )
                add_button.setTag_(index)
                add_button.setEnabled_(not already)
                self._detected_buttons.append(add_button)
                _add_fill(
                    doc,
                    self._make_device_row(
                        device.display_name,
                        hid_device_detail(device),
                        "keyboard",
                        add_button,
                    ),
                )
        else:
            _add_fill(
                doc,
                self._make_device_row(
                    "接続中の HID 機器は見つかりませんでした",
                    "下の手動入力から名前や VendorID / ProductID を指定して追加できます",
                    "info.circle",
                ),
            )
        doc.layoutSubtreeIfNeeded()
        fitted = max(1.0, float(doc.fittingSize().height))
        doc.setFrameSize_(AppKit.NSMakeSize(content_w, fitted))
        scroll.setDocumentView_(doc)
        stack.addArrangedSubview_(scroll)

        manual_heading = _make_label(
            "接続中の機器にない場合（手動で追加）",
            size=12.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.secondaryLabelColor(),
        )
        stack.addArrangedSubview_(manual_heading)

        self._name_field = self._make_text_field(
            "名前（部分一致・大文字小文字は区別しません）", content_w
        )
        half = (content_w - 10.0) / 2.0
        self._vendor_field = self._make_text_field("VendorID（例: 0xE118 / 57624）", half)
        self._product_field = self._make_text_field("ProductID（例: 0x0001 / 1）", half)
        fields_row = _hstack(10.0)
        fields_row.addArrangedSubview_(self._vendor_field)
        fields_row.addArrangedSubview_(self._product_field)
        fields_row.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        stack.addArrangedSubview_(self._name_field)
        stack.addArrangedSubview_(fields_row)

        manual_hint = _make_label(
            "名前だけ / VendorID と ProductID だけ / すべて のいずれでも指定できます。"
            "指定した項目すべてに一致する機器を除外します。",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=True,
            max_lines=0,
        )
        manual_hint.setPreferredMaxLayoutWidth_(content_w)
        manual_hint.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        stack.addArrangedSubview_(manual_hint)

        manual_add = _make_button(
            "手動で追加",
            symbol="plus",
            target=self,
            action="onManualAdd:",
            tooltip="入力した条件で機器を除外対象に追加します",
            min_width=108.0,
        )
        manual_row = _hstack(8.0)
        manual_row.addArrangedSubview_(_make_spacer(1.0))
        manual_row.addArrangedSubview_(manual_add)
        manual_row.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        stack.addArrangedSubview_(manual_row)

        self._message_label = _make_label(
            "",
            size=12.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.systemRedColor(),
            wraps=True,
            max_lines=0,
        )
        self._message_label.setPreferredMaxLayoutWidth_(content_w)
        self._message_label.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        self._message_label.setHidden_(True)
        stack.addArrangedSubview_(self._message_label)

        close_button = _make_button(
            "閉じる",
            target=self,
            action="onClose:",
            tooltip="変更せずに閉じます",
            min_width=84.0,
        )
        buttons_row = _hstack(8.0)
        buttons_row.addArrangedSubview_(_make_spacer(1.0))
        buttons_row.addArrangedSubview_(close_button)
        buttons_row.widthAnchor().constraintEqualToConstant_(content_w).setActive_(True)
        stack.addArrangedSubview_(buttons_row)
        root.layoutSubtreeIfNeeded()

    # ------------------------------------------------------------------ actions
    @objc.python_method
    def _set_message(self, text: str, *, error: bool = True) -> None:
        label = self._message_label
        if not text:
            label.setStringValue_("")
            label.setHidden_(True)
        else:
            label.setStringValue_(text)
            label.setToolTip_(text)
            label.setTextColor_(
                AppKit.NSColor.systemRedColor()
                if error
                else AppKit.NSColor.systemOrangeColor()
            )
            label.setHidden_(False)
        try:
            self._root.layoutSubtreeIfNeeded()
        except Exception:
            pass

    @objc.python_method
    def _commit_device(self, rule: ExcludedDevice) -> bool:
        key = exclusion_key(rule)
        if any(exclusion_key(item) == key for item in self._existing):
            self._set_message("同じ条件の機器はすでに除外されています。", error=False)
            return False
        new_list = add_excluded_device(self._existing, rule)
        if new_list == self._existing:
            self._set_message("同じ条件の機器はすでに除外されています。", error=False)
            return False
        error = None
        if self._save_callback is not None:
            try:
                error = self._save_callback(new_list)
            except Exception as e:
                log.exception("guard exclusion save callback failed")
                error = f"除外機器を保存できませんでした: {e}"
        if error:
            self._set_message(str(error), error=True)
            return False
        self._existing = new_list
        if self._on_saved is not None:
            try:
                self._on_saved(new_list)
            except Exception:
                log.exception("guard exclusion saved callback failed")
        self.close()
        return True

    @objc.python_method
    def add_detected(self, index: int) -> bool:
        if not 0 <= index < len(self._devices):
            return False
        try:
            rule = excluded_device_from_detected(self._devices[index])
        except DeviceExclusionError as e:
            self._set_message(str(e), error=True)
            return False
        return self._commit_device(rule)

    @objc.python_method
    def add_manual(self, name: str, vendor_text: str, product_text: str) -> bool:
        try:
            rule = parse_manual_device_exclusion(name, vendor_text, product_text)
        except DeviceExclusionError as e:
            self._set_message(str(e), error=True)
            return False
        return self._commit_device(rule)

    # ------------------------------------------------------------------ lifecycle
    @objc.python_method
    def show(self, parent_window: Any = None) -> None:
        if self._window is None:
            return
        self._parent_window = parent_window
        if parent_window is not None:
            try:
                visible = bool(parent_window.isVisible())
            except Exception:
                visible = False
            if visible:
                try:
                    parent_window.beginSheet_completionHandler_(self._window, None)
                except Exception:
                    try:
                        parent_window.beginSheet_completionHandler_(
                            self._window, lambda _response: None
                        )
                    except Exception:
                        log.debug("could not begin device sheet", exc_info=True)
                        self._window.makeKeyAndOrderFront_(None)
                try:
                    self._window.makeFirstResponder_(self._name_field)
                except Exception:
                    pass
                return
        self._window.makeKeyAndOrderFront_(None)

    @objc.python_method
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        window = self._window
        parent = self._parent_window
        try:
            if parent is not None and window is not None:
                try:
                    if parent.attachedSheet() is window:
                        parent.endSheet_(window)
                    else:
                        window.orderOut_(None)
                except Exception:
                    window.orderOut_(None)
            elif window is not None:
                window.orderOut_(None)
        except Exception:
            log.debug("could not close device sheet", exc_info=True)
        callback = self._on_closed
        if callback is not None:
            try:
                callback()
            except Exception:
                log.debug("device sheet closed callback failed", exc_info=True)

    @objc.python_method
    def is_open(self) -> bool:
        return not self._closed

    @objc.python_method
    def message_text(self) -> str:
        try:
            return str(self._message_label.stringValue())
        except Exception:
            return ""

    @objc.python_method
    def detected_devices(self) -> tuple[HIDDeviceInfo, ...]:
        return self._devices

    @objc.python_method
    def detected_buttons(self) -> tuple[Any, ...]:
        return tuple(self._detected_buttons)

    def onAddDetected_(self, sender: Any) -> None:
        try:
            index = int(sender.tag())
        except Exception:
            return
        self.add_detected(index)

    def onManualAdd_(self, _sender: Any) -> None:
        try:
            name = str(self._name_field.stringValue() or "")
            vendor = str(self._vendor_field.stringValue() or "")
            product = str(self._product_field.stringValue() or "")
        except Exception:
            return
        self.add_manual(name, vendor, product)

    def onClose_(self, _sender: Any) -> None:
        self.close()


def _symbol_image_colored(name: str, size: float, color: Any) -> Any | None:
    image = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    if image is None:
        return None
    try:
        base = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(size, 0.0)
        tinted = AppKit.NSImageSymbolConfiguration.configurationWithHierarchicalColor_(color)
        combined = base.configurationByApplyingConfiguration_(tinted)
        configured = image.imageWithSymbolConfiguration_(combined)
        if configured is not None:
            return configured
    except Exception:
        log.debug("could not tint symbol %s", name, exc_info=True)
    return image


class PrimaryActionButton(AppKit.NSButton):
    """A prominent blue capsule button with white SF Symbol + title and press/hover feedback."""

    HEIGHT = 38.0

    @objc.python_method
    def configure(self, title: str, symbol: str | None = None, help_text: str = "") -> None:
        self._primary_title = str(title)
        self._primary_symbol = str(symbol or "")
        self._hovered = False
        self._pressed = False
        self._tracking_area: Any = None
        self.setBordered_(False)
        try:
            self.setTransparent_(True)
        except Exception:
            pass
        self.setTitle_("")
        self.setImage_(None)
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.heightAnchor().constraintEqualToConstant_(self.HEIGHT).setActive_(True)
        try:
            self.setAccessibilityElement_(True)
            self.setAccessibilityRole_(AppKit.NSAccessibilityButtonRole)
            self.setAccessibilityLabel_(self._primary_title)
            if help_text:
                self.setAccessibilityHelp_(help_text)
        except Exception:
            log.debug("could not configure primary button accessibility", exc_info=True)
        self.setNeedsDisplay_(True)

    @objc.python_method
    def set_primary_content(self, title: str, symbol: str | None = None) -> None:
        self._primary_title = str(title)
        self._primary_symbol = str(symbol or "")
        try:
            self.setAccessibilityLabel_(self._primary_title)
        except Exception:
            pass
        self.setNeedsDisplay_(True)

    @objc.python_method
    def set_help_text(self, help_text: str) -> None:
        try:
            self.setAccessibilityHelp_(help_text)
        except Exception:
            pass

    @objc.python_method
    def _is_dark(self) -> bool:
        try:
            match = self.effectiveAppearance().bestMatchFromAppearancesWithNames_(
                [AppKit.NSAppearanceNameDarkAqua, AppKit.NSAppearanceNameAqua]
            )
            return str(match) == "NSAppearanceNameDarkAqua"
        except Exception:
            return False

    def updateTrackingAreas(self) -> None:
        try:
            objc.super(PrimaryActionButton, self).updateTrackingAreas()
        except Exception:
            pass
        area = getattr(self, "_tracking_area", None)
        if area is not None:
            try:
                self.removeTrackingArea_(area)
            except Exception:
                pass
        options = (
            AppKit.NSTrackingMouseEnteredAndExited
            | AppKit.NSTrackingActiveInKeyWindow
            | AppKit.NSTrackingInVisibleRect
        )
        area = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), options, self, None
        )
        self._tracking_area = area
        self.addTrackingArea_(area)

    def mouseEntered_(self, _event: Any) -> None:
        self._hovered = True
        self.setNeedsDisplay_(True)

    def mouseExited_(self, _event: Any) -> None:
        self._hovered = False
        self.setNeedsDisplay_(True)

    def mouseDown_(self, event: Any) -> None:
        self._pressed = True
        self.setNeedsDisplay_(True)
        try:
            objc.super(PrimaryActionButton, self).mouseDown_(event)
        finally:
            self._pressed = False
            self.setNeedsDisplay_(True)

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        try:
            bounds = self.bounds()
            width = float(bounds.size.width)
            height = float(bounds.size.height)
            enabled = bool(self.isEnabled())
            dark = self._is_dark()
            color = _primary_color(dark)
            if getattr(self, "_pressed", False) or self.isHighlighted():
                color = color.blendedColorWithFraction_ofColor_(0.16, AppKit.NSColor.blackColor())
            elif getattr(self, "_hovered", False):
                color = color.blendedColorWithFraction_ofColor_(0.10, AppKit.NSColor.whiteColor())
            if not enabled:
                color = color.colorWithAlphaComponent_(0.45)
            rect = AppKit.NSMakeRect(0.0, 0.0, width, height)
            radius = min(10.0, height / 2.0)
            AppKit.NSGraphicsContext.saveGraphicsState()
            shadow = AppKit.NSShadow.alloc().init()
            shadow.setShadowBlurRadius_(3.0)
            shadow.setShadowOffset_(AppKit.NSMakeSize(0.0, -1.0))
            shadow.setShadowColor_(AppKit.NSColor.blackColor().colorWithAlphaComponent_(0.18))
            shadow.set()
            color.setFill()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                rect, radius, radius
            ).fill()
            AppKit.NSGraphicsContext.restoreGraphicsState()
            border = AppKit.NSColor.whiteColor().colorWithAlphaComponent_(0.16 if dark else 0.22)
            border.setStroke()
            border_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                AppKit.NSInsetRect(rect, 0.5, 0.5), radius - 0.5, radius - 0.5
            )
            border_path.setLineWidth_(1.0)
            border_path.stroke()
            if not enabled:
                return
            title_color = _primary_text_color(dark)
            font = AppKit.NSFont.systemFontOfSize_weight_(14.0, AppKit.NSFontWeightSemibold)
            attrs = Foundation.NSAttributedString.alloc().initWithString_attributes_(
                self._primary_title,
                {
                    AppKit.NSFontAttributeName: font,
                    AppKit.NSForegroundColorAttributeName: title_color,
                },
            )
            text_size = attrs.size()
            image = None
            if self._primary_symbol:
                image = _symbol_image_colored(self._primary_symbol, 14.0, title_color)
            image_size = image.size() if image is not None else AppKit.NSMakeSize(0.0, 0.0)
            spacing = 8.0 if image is not None and text_size.width > 0 else 0.0
            total = image_size.width + spacing + text_size.width
            x = (width - total) / 2.0
            if image is not None:
                image_rect = AppKit.NSMakeRect(
                    x,
                    (height - image_size.height) / 2.0,
                    image_size.width,
                    image_size.height,
                )
                image.drawInRect_fromRect_operation_fraction_respectFlipped_hints_(
                    image_rect,
                    AppKit.NSZeroRect,
                    AppKit.NSCompositingOperationSourceOver,
                    1.0,
                    False,
                    None,
                )
                x += image_size.width + spacing
            if text_size.width > 0:
                text_rect = AppKit.NSMakeRect(
                    x,
                    (height - text_size.height) / 2.0,
                    text_size.width,
                    text_size.height,
                )
                attrs.drawInRect_(text_rect)
        except Exception:
            log.debug("could not draw primary button", exc_info=True)


class _SidebarItemView(AppKit.NSView):
    """A rounded selectable sidebar row (icon + title) with an invisible click button."""

    @objc.python_method
    def configure(self, key: str, title: str, symbol: str, callback: Any) -> None:
        self._key = key
        self._callback = callback
        self._selected = False
        self.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self._icon = _make_icon_view(symbol, 18.0, tint=AppKit.NSColor.secondaryLabelColor())
        self._label = _make_label(
            title,
            size=13.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.labelColor(),
        )
        row = _hstack(10.0)
        row.setEdgeInsets_(AppKit.NSEdgeInsetsMake(0.0, 10.0, 0.0, 10.0))
        row.addArrangedSubview_(self._icon)
        row.addArrangedSubview_(self._label)
        row.addArrangedSubview_(_make_spacer(1.0))
        row.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.addSubview_(row)
        button = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 10.0, 34.0))
        button.setBordered_(False)
        try:
            button.setTransparent_(True)
        except Exception:
            pass
        button.setTitle_("")
        button.setTarget_(self)
        button.setAction_("onClick:")
        button.setToolTip_(title)
        button.setAccessibilityLabel_(title)
        button.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.addSubview_(button)
        self._button = button
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                row.leadingAnchor().constraintEqualToAnchor_(self.leadingAnchor()),
                row.trailingAnchor().constraintEqualToAnchor_(self.trailingAnchor()),
                row.topAnchor().constraintEqualToAnchor_(self.topAnchor()),
                row.bottomAnchor().constraintEqualToAnchor_(self.bottomAnchor()),
                button.leadingAnchor().constraintEqualToAnchor_(self.leadingAnchor()),
                button.trailingAnchor().constraintEqualToAnchor_(self.trailingAnchor()),
                button.topAnchor().constraintEqualToAnchor_(self.topAnchor()),
                button.bottomAnchor().constraintEqualToAnchor_(self.bottomAnchor()),
                self.heightAnchor().constraintEqualToConstant_(34.0),
            ]
        )

    def drawRect_(self, _dirty_rect: Any) -> None:  # pragma: no cover - AppKit callback
        if getattr(self, "_selected", False):
            AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.10).setFill()
            path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                self.bounds(), 7.0, 7.0
            )
            path.fill()

    def onClick_(self, _sender: Any) -> None:
        callback = getattr(self, "_callback", None)
        if callback is not None:
            callback(self._key)

    @objc.python_method
    def set_selected(self, selected: bool) -> None:
        self._selected = bool(selected)
        label = getattr(self, "_label", None)
        icon = getattr(self, "_icon", None)
        if label is not None:
            weight = AppKit.NSFontWeightSemibold if selected else AppKit.NSFontWeightMedium
            label.setFont_(AppKit.NSFont.systemFontOfSize_weight_(13.0, weight))
        if icon is not None:
            tint = AppKit.NSColor.labelColor() if selected else AppKit.NSColor.secondaryLabelColor()
            icon.setContentTintColor_(tint)
        self._button.setAccessibilitySelected_(selected)
        try:
            self.setNeedsDisplay_(True)
        except Exception:
            pass


def _tone_color(tone: str) -> Any:
    if tone == TONE_NORMAL:
        return AppKit.NSColor.labelColor()
    if tone == TONE_ACTIVE:
        return _primary_color()
    if tone == TONE_WARNING:
        return AppKit.NSColor.systemOrangeColor()
    if tone == TONE_ERROR:
        return AppKit.NSColor.systemRedColor()
    return AppKit.NSColor.secondaryLabelColor()


def _row_icon_color(tone: str) -> Any:
    if tone == TONE_ACTIVE:
        return _primary_color()
    if tone == TONE_WARNING:
        return AppKit.NSColor.systemOrangeColor()
    if tone == TONE_ERROR:
        return AppKit.NSColor.systemRedColor()
    if tone == TONE_MUTED:
        return AppKit.NSColor.tertiaryLabelColor()
    return AppKit.NSColor.secondaryLabelColor()


def _value_color(tone: str) -> Any:
    if tone == TONE_ACTIVE:
        return AppKit.NSColor.labelColor()
    if tone == TONE_WARNING:
        return AppKit.NSColor.systemOrangeColor()
    if tone == TONE_ERROR:
        return AppKit.NSColor.systemRedColor()
    if tone == TONE_MUTED:
        return AppKit.NSColor.tertiaryLabelColor()
    return AppKit.NSColor.secondaryLabelColor()


def _symbol_image(name: str, size: float = 14.0) -> Any | None:
    image = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    if image is None:
        image = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
            "questionmark.circle", None
        )
    if image is None:
        return None
    try:
        config = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(size, 0.0)
        if config is not None:
            configured = image.imageWithSymbolConfiguration_(config)
            if configured is not None:
                image = configured
    except Exception:
        log.debug("could not configure symbol %s", name, exc_info=True)
    try:
        image.setTemplate_(True)
    except Exception:
        pass
    return image


def _make_label(
    text: str = "",
    *,
    size: float = 13.0,
    weight: float = AppKit.NSFontWeightRegular,
    color: Any | None = None,
    alignment: int = AppKit.NSTextAlignmentLeft,
    wraps: bool = False,
    selectable: bool = False,
    max_lines: int = 1,
) -> Any:
    field = AppKit.NSTextField.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 10.0, 10.0))
    field.setStringValue_(text)
    field.setBezeled_(False)
    field.setDrawsBackground_(False)
    field.setEditable_(False)
    field.setSelectable_(selectable)
    field.setAlignment_(alignment)
    field.setFont_(AppKit.NSFont.systemFontOfSize_weight_(size, weight))
    field.setTextColor_(color or AppKit.NSColor.labelColor())
    if wraps:
        field.setLineBreakMode_(AppKit.NSLineBreakByWordWrapping)
        field.setMaximumNumberOfLines_(max_lines)
        try:
            field.cell().setWraps_(True)
        except Exception:
            pass
    else:
        field.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
        field.setMaximumNumberOfLines_(1)
    field.setTranslatesAutoresizingMaskIntoConstraints_(False)
    return field


def _make_spacer(min_width: float = 8.0) -> Any:
    view = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, min_width, 1.0))
    view.setTranslatesAutoresizingMaskIntoConstraints_(False)
    try:
        view.setContentHuggingPriority_forOrientation_(
            1.0, AppKit.NSLayoutConstraintOrientationHorizontal
        )
    except Exception:
        pass
    view.widthAnchor().constraintGreaterThanOrEqualToConstant_(min_width).setActive_(True)
    return view


def _make_button(
    title: str,
    *,
    symbol: str | None = None,
    target: Any | None = None,
    action: str | None = None,
    tooltip: str | None = None,
    control_size: int = AppKit.NSControlSizeRegular,
    min_width: float | None = None,
) -> Any:
    button = AppKit.NSButton.buttonWithTitle_target_action_(title, target, action)
    try:
        button.setBezelStyle_(AppKit.NSBezelStyleAccessoryBarAction)
    except Exception:
        pass
    button.setControlSize_(control_size)
    button.setTranslatesAutoresizingMaskIntoConstraints_(False)
    if symbol:
        image = _symbol_image(symbol, 13.0)
        if image is not None:
            button.setImage_(image)
            button.setImagePosition_(AppKit.NSImageLeading)
    if tooltip:
        button.setToolTip_(tooltip)
    if min_width is not None:
        button.widthAnchor().constraintGreaterThanOrEqualToConstant_(min_width).setActive_(True)
    return button


def _make_primary_button(
    title: str,
    *,
    symbol: str | None = None,
    target: Any | None = None,
    action: str | None = None,
    tooltip: str | None = None,
    min_width: float = 136.0,
) -> Any:
    button = PrimaryActionButton.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 136.0, 38.0))
    button.configure(title, symbol, tooltip or title)
    if target is not None:
        button.setTarget_(target)
    if action:
        button.setAction_(action)
    if tooltip:
        button.setToolTip_(tooltip)
    button.widthAnchor().constraintGreaterThanOrEqualToConstant_(min_width).setActive_(True)
    return button


def _make_link_button(
    title: str,
    *,
    symbol: str | None = None,
    target: Any | None = None,
    action: str | None = None,
    tooltip: str | None = None,
) -> Any:
    button = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 10.0, 20.0))
    button.setBordered_(False)
    button.setTitle_(title)
    button.setFont_(AppKit.NSFont.systemFontOfSize_(12.0))
    button.setTarget_(target)
    button.setAction_(action)
    if symbol:
        image = _symbol_image(symbol, 12.0)
        if image is not None:
            button.setImage_(image)
            button.setImagePosition_(AppKit.NSImageLeading)
    if tooltip:
        button.setToolTip_(tooltip)
    button.setTranslatesAutoresizingMaskIntoConstraints_(False)
    return button


def _vstack(spacing: float = 0.0, alignment: int = AppKit.NSLayoutAttributeLeading) -> Any:
    stack = AppKit.NSStackView.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 100.0, 10.0))
    stack.setOrientation_(AppKit.NSUserInterfaceLayoutOrientationVertical)
    stack.setAlignment_(alignment)
    stack.setSpacing_(spacing)
    stack.setDetachesHiddenViews_(True)
    stack.setTranslatesAutoresizingMaskIntoConstraints_(False)
    return stack


def _hstack(spacing: float = 8.0, alignment: int = AppKit.NSLayoutAttributeCenterY) -> Any:
    stack = AppKit.NSStackView.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 100.0, 20.0))
    stack.setOrientation_(AppKit.NSUserInterfaceLayoutOrientationHorizontal)
    stack.setAlignment_(alignment)
    stack.setDistribution_(AppKit.NSStackViewDistributionFill)
    stack.setSpacing_(spacing)
    stack.setTranslatesAutoresizingMaskIntoConstraints_(False)
    return stack


def _pin_width(view: Any, stack: Any, offset: float = 0.0) -> None:
    AppKit.NSLayoutConstraint.activateConstraints_(
        [view.widthAnchor().constraintEqualToAnchor_constant_(stack.widthAnchor(), offset)]
    )


def _add_fill(stack: Any, view: Any) -> None:
    stack.addArrangedSubview_(view)
    _pin_width(view, stack)


def _make_icon_view(symbol: str, size: float = 16.0, tint: Any | None = None) -> Any:
    view = AppKit.NSImageView.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, size, size))
    view.setImage_(_symbol_image(symbol, max(10.0, size - 3.0)))
    view.setImageScaling_(AppKit.NSImageScaleProportionallyUpOrDown)
    view.setTranslatesAutoresizingMaskIntoConstraints_(False)
    view.widthAnchor().constraintEqualToConstant_(size).setActive_(True)
    view.heightAnchor().constraintEqualToConstant_(size).setActive_(True)
    if tint is not None:
        try:
            view.setContentTintColor_(tint)
        except Exception:
            pass
    return view


def _make_inset_separator(inset: float = 16.0) -> Any:
    container = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 10.0, 1.0))
    container.setTranslatesAutoresizingMaskIntoConstraints_(False)
    sep = AppKit.NSBox.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 10.0, 1.0))
    sep.setBoxType_(AppKit.NSBoxSeparator)
    sep.setTranslatesAutoresizingMaskIntoConstraints_(False)
    container.addSubview_(sep)
    AppKit.NSLayoutConstraint.activateConstraints_(
        [
            sep.leadingAnchor().constraintEqualToAnchor_constant_(container.leadingAnchor(), inset),
            sep.trailingAnchor().constraintEqualToAnchor_constant_(
                container.trailingAnchor(), -inset
            ),
            sep.topAnchor().constraintEqualToAnchor_(container.topAnchor()),
            sep.bottomAnchor().constraintEqualToAnchor_(container.bottomAnchor()),
            container.heightAnchor().constraintEqualToConstant_(1.0),
        ]
    )
    return container


def _make_card() -> tuple[Any, Any]:
    box = AppKit.NSBox.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, 100.0, 10.0))
    box.setBoxType_(AppKit.NSBoxCustom)
    box.setTitlePosition_(AppKit.NSNoTitle)
    box.setBorderType_(AppKit.NSLineBorder)
    box.setCornerRadius_(12.0)
    box.setFillColor_(AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.025))
    box.setBorderColor_(AppKit.NSColor.separatorColor())
    box.setBorderWidth_(0.5)
    box.setTranslatesAutoresizingMaskIntoConstraints_(False)
    inner = _vstack(0.0)
    box.addSubview_(inner)
    AppKit.NSLayoutConstraint.activateConstraints_(
        [
            inner.leadingAnchor().constraintEqualToAnchor_(box.leadingAnchor()),
            inner.trailingAnchor().constraintEqualToAnchor_(box.trailingAnchor()),
            inner.topAnchor().constraintEqualToAnchor_constant_(box.topAnchor(), 4.0),
            inner.bottomAnchor().constraintEqualToAnchor_constant_(box.bottomAnchor(), -4.0),
        ]
    )
    return box, inner


def _app_icon_image() -> Any | None:
    for parts in (("assets", "AppIcon.icns"), ("assets", "icon-1024.png")):
        path = resources.find_resource(*parts)
        if path is None:
            continue
        image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(path))
        if image is not None:
            return image
    return AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
        "cursorarrow.rays", "Nodi"
    )


def _make_app_icon_view(size: float) -> Any:
    view = AppKit.NSImageView.alloc().initWithFrame_(AppKit.NSMakeRect(0.0, 0.0, size, size))
    view.setImage_(_app_icon_image())
    view.setImageScaling_(AppKit.NSImageScaleProportionallyUpOrDown)
    view.setTranslatesAutoresizingMaskIntoConstraints_(False)
    view.widthAnchor().constraintEqualToConstant_(size).setActive_(True)
    view.heightAnchor().constraintEqualToConstant_(size).setActive_(True)
    return view


class MainWindowController(Foundation.NSObject):
    """Owns the settings-style main window and syncs it with a :class:`WindowSnapshot`."""

    @objc.python_method
    def _setup(self, actions: WindowActions) -> None:
        self._actions = actions
        self._window = None
        self._root = None
        self._scroll = None
        self._pages: dict[str, Any] = {}
        self._current_page_key = "home"
        self._sidebar_rows: dict[str, Any] = {}
        self._no_results_label: Any = None
        self._search_field: Any = None
        self._row_views: dict[str, list[dict[str, Any]]] = {}
        self._permission_views: dict[str, dict[str, Any]] = {}
        self._switches: dict[str, list[Any]] = {}
        self._switch_captions: dict[str, list[Any]] = {}
        self._cal_buttons: list[Any] = []
        self._cal_captions: dict[str, Any] = {}
        self._header_symbol: Any = None
        self._header_status: Any = None
        self._header_detail: Any = None
        self._pause_button: Any = None
        self._pause_hotkey: Any = None
        self._about_description: Any = None
        self._wrapping_labels: list[Any] = []
        self._permission_wrap_labels: list[Any] = []
        self._reload_button: Any = None
        self._open_config_button: Any = None
        self._quit_button: Any = None
        self._project_button: Any = None
        self._back_button: Any = None
        self._alignment_value_label: Any = None
        self._setup_incomplete: Any = None
        self._setup_complete_view: Any = None
        self._setup_rows: dict[str, dict[str, Any]] = {}
        self._details_card: Any = None
        self._details_button: Any = None
        self._details_expanded = False
        self._shortcut_keycaps: dict[str, Any] = {}
        self._shortcut_buttons: dict[str, Any] = {}
        self._shortcut_specs: dict[str, str] = default_shortcut_specs()
        self._shortcut_warning_card: Any = None
        self._shortcut_warning_label: Any = None
        self._shortcut_advanced_card: Any = None
        self._shortcut_advanced_button: Any = None
        self._shortcut_advanced_expanded = False
        self._shortcut_reset_button: Any = None
        self._shortcut_save_error = ""
        self._recorder_sheet: Any = None
        self._recording_action_id: str | None = None
        self._mouse_triggers_enabled = False
        self._click_output_enabled = True
        self._cornix_enabled = False
        self._permission_row_views: dict[str, tuple[Any, Any | None]] = {}
        self._optional_permission_note: Any = None
        self._excluded_devices: tuple[ExcludedDevice, ...] = ()
        self._excluded_devices_signature: tuple[Any, ...] | None = None
        self._excluded_card_inner: Any = None
        self._excluded_delete_buttons: list[Any] = []
        self._excluded_add_button: Any = None
        self._guard_exclusions_error = ""
        self._device_sheet: Any = None
        self._last_snapshot: WindowSnapshot | None = None
        self._build_window()

    # ------------------------------------------------------------------ window shell
    @objc.python_method
    def _build_window(self) -> None:
        rect = AppKit.NSMakeRect(0.0, 0.0, _WINDOW_WIDTH, _WINDOW_HEIGHT)
        style = (
            AppKit.NSWindowStyleMaskTitled
            | AppKit.NSWindowStyleMaskClosable
            | AppKit.NSWindowStyleMaskMiniaturizable
            | AppKit.NSWindowStyleMaskResizable
            | AppKit.NSWindowStyleMaskFullSizeContentView
        )
        window = _SettingsWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, style, AppKit.NSBackingStoreBuffered, False
        )
        window.setTitle_("Nodi 設定")
        window.setDelegate_(self)
        window.setReleasedWhenClosed_(False)
        window.setTitlebarAppearsTransparent_(True)
        window.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        try:
            window.setMovableByWindowBackground_(True)
        except Exception:
            pass

        root = AppKit.NSVisualEffectView.alloc().initWithFrame_(rect)
        root.setMaterial_(AppKit.NSVisualEffectMaterialSidebar)
        root.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        root.setState_(AppKit.NSVisualEffectStateFollowsWindowActiveState)
        root.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        window.setContentView_(root)
        self._window = window
        self._root = root

        sidebar = self._build_sidebar()
        detail = self._build_detail()
        sidebar.setTranslatesAutoresizingMaskIntoConstraints_(False)
        detail.setTranslatesAutoresizingMaskIntoConstraints_(False)
        root.addSubview_(sidebar)
        root.addSubview_(detail)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                sidebar.leadingAnchor().constraintEqualToAnchor_(root.leadingAnchor()),
                sidebar.topAnchor().constraintEqualToAnchor_(root.topAnchor()),
                sidebar.bottomAnchor().constraintEqualToAnchor_(root.bottomAnchor()),
                sidebar.widthAnchor().constraintEqualToConstant_(_SIDEBAR_WIDTH),
                detail.leadingAnchor().constraintEqualToAnchor_(sidebar.trailingAnchor()),
                detail.trailingAnchor().constraintEqualToAnchor_constant_(
                    root.trailingAnchor(), -8
                ),
                detail.topAnchor().constraintEqualToAnchor_constant_(root.topAnchor(), 8),
                detail.bottomAnchor().constraintEqualToAnchor_constant_(root.bottomAnchor(), -8),
            ]
        )

        width = _WINDOW_WIDTH
        height = _WINDOW_HEIGHT
        try:
            screen = AppKit.NSScreen.mainScreen()
            if screen is not None:
                visible = screen.visibleFrame()
                width = min(width, max(780.0, float(visible.size.width) - 40.0))
                height = min(height, max(_MIN_WINDOW_HEIGHT, float(visible.size.height) - 40.0))
        except Exception:
            log.debug("could not read screen size", exc_info=True)
        window.setContentSize_(AppKit.NSMakeSize(width, height))
        window.setContentMinSize_(AppKit.NSMakeSize(780.0, _MIN_WINDOW_HEIGHT))
        window.setInitialFirstResponder_(self._sidebar_rows["home"]._button)
        window.center()
        self.select_page("home")
        window.contentView().layoutSubtreeIfNeeded()
        self._layout_scroll_content()

    # ------------------------------------------------------------------ sidebar
    @objc.python_method
    def _build_sidebar(self) -> Any:
        sidebar = AppKit.NSView.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, _SIDEBAR_WIDTH, _WINDOW_HEIGHT)
        )

        heading = _make_label(
            "設定",
            size=19.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        sidebar.addSubview_(heading)

        search = AppKit.NSSearchField.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, 180.0, 28.0)
        )
        search.setPlaceholderString_("検索")
        search.setControlSize_(AppKit.NSControlSizeLarge)
        search.setAccessibilityLabel_("設定項目を検索")
        try:
            search.setSendsSearchStringImmediately_(True)
            search.setSendsWholeSearchString_(False)
            search.setFont_(AppKit.NSFont.systemFontOfSize_(13.0))
        except Exception:
            log.debug("could not configure sidebar search field", exc_info=True)
        search.setTarget_(self)
        search.setAction_("onSearch:")
        search.setToolTip_("設定項目を検索")
        search.setTranslatesAutoresizingMaskIntoConstraints_(False)
        try:
            search.setContentHuggingPriority_forOrientation_(1.0, 0)
        except Exception:
            pass
        self._search_field = search

        search_row = _hstack(6.0)
        search_row.addArrangedSubview_(search)
        shortcut = _make_label(
            "⌘K",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentRight,
        )
        search_row.addArrangedSubview_(shortcut)
        sidebar.addSubview_(search_row)

        categories = _vstack(2.0)
        sidebar.addSubview_(categories)
        for category in SIDEBAR_CATEGORIES:
            row = _SidebarItemView.alloc().init()
            row.configure(category.key, category.title, category.symbol, self.select_page)
            self._sidebar_rows[category.key] = row
            _add_fill(categories, row)

        no_results = _make_label(
            "一致する項目はありません",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
        )
        no_results.setHidden_(True)
        sidebar.addSubview_(no_results)
        self._no_results_label = no_results

        back_button = _make_link_button(
            "メニューバーに戻る",
            symbol="chevron.left",
            target=self,
            action="onBackToApp:",
            tooltip="ウィンドウを閉じてメニューバー常駐に戻る",
        )
        sidebar.addSubview_(back_button)
        self._back_button = back_button

        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                heading.leadingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.leadingAnchor(), 20.0
                ),
                heading.topAnchor().constraintEqualToAnchor_constant_(sidebar.topAnchor(), 46.0),
                heading.trailingAnchor().constraintLessThanOrEqualToAnchor_constant_(
                    sidebar.trailingAnchor(), -16.0
                ),
                search_row.leadingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.leadingAnchor(), 16.0
                ),
                search_row.trailingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.trailingAnchor(), -16.0
                ),
                search_row.topAnchor().constraintEqualToAnchor_constant_(
                    heading.bottomAnchor(), 12.0
                ),
                search.heightAnchor().constraintGreaterThanOrEqualToConstant_(26.0),
                categories.leadingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.leadingAnchor(), 10.0
                ),
                categories.trailingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.trailingAnchor(), -10.0
                ),
                categories.topAnchor().constraintEqualToAnchor_constant_(
                    search_row.bottomAnchor(), 10.0
                ),
                no_results.leadingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.leadingAnchor(), 20.0
                ),
                no_results.trailingAnchor().constraintLessThanOrEqualToAnchor_constant_(
                    sidebar.trailingAnchor(), -16.0
                ),
                no_results.topAnchor().constraintEqualToAnchor_constant_(
                    categories.bottomAnchor(), 12.0
                ),
                back_button.leadingAnchor().constraintEqualToAnchor_constant_(
                    sidebar.leadingAnchor(), 14.0
                ),
                back_button.bottomAnchor().constraintEqualToAnchor_constant_(
                    sidebar.bottomAnchor(), -12.0
                ),
            ]
        )
        return sidebar

    # ------------------------------------------------------------------ detail pane
    @objc.python_method
    def _build_detail(self) -> Any:
        detail = _DetailPanel.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, _WINDOW_WIDTH - _SIDEBAR_WIDTH, _WINDOW_HEIGHT)
        )
        detail.setWantsLayer_(True)
        detail.layer().setCornerRadius_(14.0)
        detail.layer().setMasksToBounds_(True)
        scroll = _make_panel_scroll(
            AppKit.NSMakeRect(0.0, 0.0, _WINDOW_WIDTH - _SIDEBAR_WIDTH, _WINDOW_HEIGHT)
        )
        detail.addSubview_(scroll)
        AppKit.NSLayoutConstraint.activateConstraints_(
            [
                scroll.leadingAnchor().constraintEqualToAnchor_(detail.leadingAnchor()),
                scroll.trailingAnchor().constraintEqualToAnchor_(detail.trailingAnchor()),
                scroll.topAnchor().constraintEqualToAnchor_(detail.topAnchor()),
                scroll.bottomAnchor().constraintEqualToAnchor_(detail.bottomAnchor()),
            ]
        )
        self._scroll = scroll

        self._pages["home"] = self._build_home_page()
        self._pages["motion"] = self._build_motion_page()
        self._pages["alignment"] = self._build_alignment_page()
        self._pages["shortcuts"] = self._build_shortcuts_page()
        self._pages["preparation"] = self._build_preparation_page()
        self._pages["about"] = self._build_about_page()
        return detail

    @objc.python_method
    def _make_page_stack(self) -> Any:
        stack = _FlippedStackView.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, _WINDOW_WIDTH - _SIDEBAR_WIDTH, 10.0)
        )
        stack.setOrientation_(AppKit.NSUserInterfaceLayoutOrientationVertical)
        stack.setAlignment_(AppKit.NSLayoutAttributeLeading)
        stack.setSpacing_(20.0)
        stack.setDetachesHiddenViews_(True)
        stack.setEdgeInsets_(AppKit.NSEdgeInsetsMake(42.0, 32.0, 32.0, 32.0))
        return stack

    @objc.python_method
    def _make_page_heading(self, title: str, subtitle: str) -> Any:
        header = _vstack(4.0)
        title_label = _make_label(
            title,
            size=23.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        subtitle_label = _make_label(
            subtitle, size=13.0, color=AppKit.NSColor.secondaryLabelColor()
        )
        header.addArrangedSubview_(title_label)
        header.addArrangedSubview_(subtitle_label)
        _pin_width(subtitle_label, header)
        return header

    @objc.python_method
    def _add_page_item(self, page: Any, view: Any) -> None:
        page.addArrangedSubview_(view)
        _pin_width(view, page, -64.0)

    @objc.python_method
    def _add_page_section(self, page: Any, heading: str | None, card: Any) -> None:
        section = _vstack(7.0)
        if heading:
            row = _hstack(0.0)
            row.setEdgeInsets_(AppKit.NSEdgeInsetsMake(0.0, 4.0, 0.0, 0.0))
            label = _make_label(
                heading,
                size=12.0,
                weight=AppKit.NSFontWeightSemibold,
                color=AppKit.NSColor.secondaryLabelColor(),
            )
            row.addArrangedSubview_(label)
            row.addArrangedSubview_(_make_spacer(1.0))
            section.addArrangedSubview_(row)
            _pin_width(row, section)
        section.addArrangedSubview_(card)
        _pin_width(card, section)
        self._add_page_item(page, section)

    @objc.python_method
    def _make_row(
        self,
        title: str,
        description: str,
        *,
        symbol: str | None = None,
        accessory: Any | None = None,
        wraps: bool = False,
        min_height: float = 46.0,
        title_size: float = 14.0,
    ) -> tuple[Any, Any, Any, Any]:
        row = _hstack(10.0)
        row.setEdgeInsets_(AppKit.NSEdgeInsetsMake(8.0, 16.0, 8.0, 16.0))
        row.heightAnchor().constraintGreaterThanOrEqualToConstant_(min_height).setActive_(True)
        icon = None
        if symbol:
            icon = _make_icon_view(symbol, 18.0, tint=AppKit.NSColor.secondaryLabelColor())
            row.addArrangedSubview_(icon)
        text_stack = _vstack(1.0)
        title_label = _make_label(
            title,
            size=title_size,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        desc_label = _make_label(
            description,
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=wraps,
            max_lines=0 if wraps else 1,
        )
        desc_label.setToolTip_(description)
        text_stack.addArrangedSubview_(title_label)
        text_stack.addArrangedSubview_(desc_label)
        _pin_width(desc_label, text_stack)
        if wraps:
            try:
                text_stack.setContentHuggingPriority_forOrientation_(1.0, 0)
            except Exception:
                pass
            self._wrapping_labels.append(desc_label)
        row.addArrangedSubview_(text_stack)
        if not wraps:
            row.addArrangedSubview_(_make_spacer(8.0))
        elif accessory is not None:
            row.addArrangedSubview_(_make_spacer(8.0))
        if accessory is not None:
            row.addArrangedSubview_(accessory)
        return row, title_label, desc_label, icon

    @objc.python_method
    def _make_status_row(self, key: str) -> Any:
        value_label = _make_label(
            "",
            size=13.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentRight,
        )
        value_label.setContentCompressionResistancePriority_forOrientation_(
            AppKit.NSLayoutPriorityDefaultHigh, 0
        )
        row, title_label, desc_label, icon = self._make_row(
            _STATUS_TITLES.get(key, key),
            STATUS_DESCRIPTIONS.get(key, ""),
            symbol="circle",
            accessory=value_label,
        )
        self._row_views.setdefault(key, []).append(
            {
                "title": title_label,
                "description": desc_label,
                "value": value_label,
                "icon": icon,
            }
        )
        return row

    @objc.python_method
    def _make_switch_row(
        self,
        key: str,
        title: str,
        description: str,
        symbol: str,
        action: str,
        min_height: float = 52.0,
    ) -> Any:
        switch = ToggleSwitchView.alloc().init()
        switch.configure(title, description)
        switch.setTarget_(self)
        switch.setAction_(action)
        row, _title_label, desc_label, _icon = self._make_row(
            title, description, symbol=symbol, accessory=switch, min_height=min_height
        )
        self._switches.setdefault(key, []).append(switch)
        self._switch_captions.setdefault(key, []).append(desc_label)
        return row

    @objc.python_method
    def _make_action_row(
        self,
        key: str,
        symbol: str,
        title: str,
        description: str,
        action: str,
        tooltip: str,
    ) -> Any:
        button = _make_button("開始", target=self, action=action, tooltip=tooltip, min_width=64.0)
        row, _title_label, desc_label, _icon = self._make_row(
            title, description, symbol=symbol, accessory=button
        )
        self._cal_buttons.append(button)
        self._cal_captions[key] = desc_label
        return row

    @objc.python_method
    def _make_value_row(self, title: str, description: str, value: str) -> Any:
        value_label = _make_label(
            value,
            size=12.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentRight,
        )
        row, _t, _d, _i = self._make_row(title, description, accessory=value_label)
        return row

    @objc.python_method
    def _make_note_card(self, title: str, text: str, symbol: str = "info.circle") -> Any:
        box, inner = _make_card()
        row, _title_label, desc_label, _icon = self._make_row(
            title, text, symbol=symbol, wraps=True, min_height=44.0, title_size=13.0
        )
        _add_fill(inner, row)
        desc_label.setPreferredMaxLayoutWidth_(460.0)
        return box

    @objc.python_method
    def _build_hero_row(self) -> Any:
        hero = _hstack(16.0)
        hero.setEdgeInsets_(AppKit.NSEdgeInsetsMake(16.0, 18.0, 16.0, 18.0))
        icon = _make_app_icon_view(88.0)
        text_stack = _vstack(3.0)
        try:
            text_stack.setContentHuggingPriority_forOrientation_(1.0, 0)
        except Exception:
            pass
        name = _make_label(
            "Nodi",
            size=17.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        status_row = _hstack(8.0)
        self._header_symbol = _make_icon_view(
            "checkmark.circle.fill", 22.0, tint=_tone_color(TONE_NORMAL)
        )
        self._header_status = _make_label(
            "動いています",
            size=22.0,
            weight=AppKit.NSFontWeightBold,
            color=AppKit.NSColor.labelColor(),
        )
        status_row.addArrangedSubview_(self._header_symbol)
        status_row.addArrangedSubview_(self._header_status)
        status_row.addArrangedSubview_(_make_spacer(1.0))
        text_stack.addArrangedSubview_(name)
        text_stack.addArrangedSubview_(status_row)
        _pin_width(status_row, text_stack)
        self._header_detail = _make_label(
            "頭の向きに合わせて、カーソルをやさしく動かしています。",
            size=12.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=True,
            max_lines=3,
        )
        self._header_detail.setPreferredMaxLayoutWidth_(330.0)
        text_stack.addArrangedSubview_(self._header_detail)
        _pin_width(self._header_detail, text_stack)
        hero.addArrangedSubview_(icon)
        hero.addArrangedSubview_(text_stack)

        action_stack = _vstack(5.0, alignment=AppKit.NSLayoutAttributeCenterX)
        self._pause_button = _make_primary_button(
            "一時停止",
            symbol="pause.fill",
            target=self,
            action="onPause:",
            tooltip="一時停止 / 再開",
            min_width=132.0,
        )
        action_stack.addArrangedSubview_(self._pause_button)
        self._pause_hotkey = _make_label(
            "",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
        )
        action_stack.addArrangedSubview_(self._pause_hotkey)
        hero.addArrangedSubview_(action_stack)
        return hero

    @objc.python_method
    def _make_setup_check_row(
        self, key: str, title: str, description: str, number_symbol: str
    ) -> Any:
        badge = _BadgeView.alloc().init()
        badge.configure("未設定", AppKit.NSColor.systemOrangeColor())
        button = _make_button(
            "設定を開く",
            target=self,
            action="onOpenPermission:",
            tooltip="システム設定のプライバシーとセキュリティを開きます",
            min_width=84.0,
        )
        button.setTag_(_PERMISSION_KEYS.index(key))
        access = _hstack(8.0)
        access.addArrangedSubview_(badge)
        access.addArrangedSubview_(button)
        row, title_label, desc_label, icon = self._make_row(
            title, description, symbol=number_symbol, accessory=access, min_height=44.0
        )
        self._setup_rows[key] = {
            "icon": icon,
            "title": title_label,
            "description": desc_label,
            "badge": badge,
            "button": button,
            "number_symbol": number_symbol,
        }
        return row

    @objc.python_method
    def _build_setup_card(self) -> Any:
        box, inner = _make_card()
        incomplete = _vstack(8.0)
        header_row = _hstack(10.0)
        header_row.setEdgeInsets_(AppKit.NSEdgeInsetsMake(10.0, 16.0, 8.0, 16.0))
        icon = _make_icon_view("hand.wave.fill", 24.0, tint=_primary_color())
        title_stack = _vstack(2.0)
        try:
            title_stack.setContentHuggingPriority_forOrientation_(1.0, 0)
        except Exception:
            pass
        title = _make_label(
            "Nodi へようこそ",
            size=15.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        lead = _make_label(
            "はじめに、次の許可を確認しましょう。許可がそろうと、すぐに使い始められます。",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=True,
            max_lines=2,
        )
        lead.setPreferredMaxLayoutWidth_(480.0)
        self._wrapping_labels.append(lead)
        title_stack.addArrangedSubview_(title)
        title_stack.addArrangedSubview_(lead)
        _pin_width(lead, title_stack)
        header_row.addArrangedSubview_(icon)
        header_row.addArrangedSubview_(title_stack)
        _add_fill(incomplete, header_row)
        _add_fill(incomplete, _make_inset_separator())
        _add_fill(
            incomplete,
            self._make_setup_check_row(
                "camera",
                "カメラを許可",
                "顔の向きを読み取るために使います",
                "1.circle.fill",
            ),
        )
        _add_fill(incomplete, _make_inset_separator())
        _add_fill(
            incomplete,
            self._make_setup_check_row(
                "accessibility",
                "アクセシビリティを許可",
                "カーソルを動かしたり、ショートカットを使うために必要です",
                "2.circle.fill",
            ),
        )
        _add_fill(incomplete, _make_inset_separator())
        optional_note = _make_label(
            "「入力監視」は、Cornix のキーで微調整モードを使う場合だけ必要です（任意）。",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=True,
            max_lines=2,
        )
        optional_note.setPreferredMaxLayoutWidth_(480.0)
        self._wrapping_labels.append(optional_note)
        note_row = _hstack(0.0)
        note_row.setEdgeInsets_(AppKit.NSEdgeInsetsMake(6.0, 46.0, 8.0, 16.0))
        note_row.addArrangedSubview_(optional_note)
        _add_fill(incomplete, note_row)
        self._optional_permission_note = note_row
        _add_fill(inner, incomplete)
        self._setup_incomplete = incomplete

        complete = _hstack(12.0)
        complete.setEdgeInsets_(AppKit.NSEdgeInsetsMake(14.0, 16.0, 14.0, 16.0))
        check = _make_icon_view(
            "checkmark.circle.fill", 26.0, tint=AppKit.NSColor.systemGreenColor()
        )
        complete_text = _vstack(2.0)
        try:
            complete_text.setContentHuggingPriority_forOrientation_(1.0, 0)
        except Exception:
            pass
        complete_title = _make_label(
            "準備ができました",
            size=15.0,
            weight=AppKit.NSFontWeightSemibold,
            color=AppKit.NSColor.labelColor(),
        )
        complete_desc = _make_label(
            "Nodi を使う準備が整いました。いつでも「一時停止」で止められます。",
            size=11.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            wraps=True,
            max_lines=2,
        )
        complete_desc.setPreferredMaxLayoutWidth_(460.0)
        self._wrapping_labels.append(complete_desc)
        complete_text.addArrangedSubview_(complete_title)
        complete_text.addArrangedSubview_(complete_desc)
        _pin_width(complete_desc, complete_text)
        complete.addArrangedSubview_(check)
        complete.addArrangedSubview_(complete_text)
        complete.setHidden_(True)
        _add_fill(inner, complete)
        self._setup_complete_view = complete
        return box

    # ------------------------------------------------------------------ pages
    @objc.python_method
    def _build_home_page(self) -> Any:
        page = self._make_page_stack()
        self._add_page_item(
            page,
            self._make_page_heading("ホーム", "Nodi の状態を確認しましょう。"),
        )
        hero_box, hero_inner = _make_card()
        _add_fill(hero_inner, self._build_hero_row())
        self._add_page_item(page, hero_box)
        self._add_page_item(page, self._build_setup_card())

        quick_box, quick_inner = _make_card()
        _add_fill(
            quick_inner,
            self._make_switch_row(
                "magnet",
                "ボタンに吸着",
                "近くのボタンやリンクにカーソルを合わせやすくします",
                "pin",
                "onMagnetSwitch:",
            ),
        )
        _add_fill(quick_inner, _make_inset_separator())
        _add_fill(
            quick_inner,
            self._make_switch_row(
                "guard",
                "マウス・トラックパッド操作で一時停止",
                "マウスやトラックパッドを操作したとき、2 秒間カーソルを止めます",
                "hand.point.up.left",
                "onGuardSwitch:",
            ),
        )
        self._add_page_section(page, "よく使う設定", quick_box)
        return page

    @objc.python_method
    def _build_motion_page(self) -> Any:
        page = self._make_page_stack()
        self._add_page_item(
            page,
            self._make_page_heading(
                "動き", "カーソルを動かすときの動きを調整します。"
            ),
        )
        box, inner = _make_card()
        _add_fill(
            inner,
            self._make_switch_row(
                "magnet",
                "ボタンに吸着",
                "近くのボタンやリンクにカーソルを合わせやすくします",
                "pin",
                "onMagnetSwitch:",
            ),
        )
        _add_fill(inner, _make_inset_separator())
        _add_fill(
            inner,
            self._make_switch_row(
                "guard",
                "マウス・トラックパッド操作で一時停止",
                "マウスやトラックパッドを操作したとき、2 秒間カーソルを止めます",
                "hand.point.up.left",
                "onGuardSwitch:",
            ),
        )
        _add_fill(inner, _make_inset_separator())
        _add_fill(
            inner,
            self._make_switch_row(
                "fine",
                "微調整モード",
                "キーを押している間、ゆっくり動かします",
                "tortoise",
                "onFineSwitch:",
            ),
        )
        self._add_page_section(page, "オン / オフ", box)

        options_box, options_inner = _make_card()
        _add_fill(
            options_inner,
            self._make_switch_row(
                "cornix",
                "Cornix / Vial Raw HID 連携を有効にする",
                "Cornix LP の自動アンロック・微調整キーを使います（任意・既定オフ）",
                "keyboard",
                "onCornixSwitch:",
            ),
        )
        _add_fill(options_inner, _make_inset_separator())
        _add_fill(
            options_inner,
            self._make_switch_row(
                "click_triggers",
                "クリックをショートカットのトリガーにする",
                "LISTEN 中にマウスの左・右・中クリックを割り当てます（任意・既定オフ）",
                "cursorarrow.click",
                "onClickTriggersSwitch:",
            ),
        )
        _add_fill(options_inner, _make_inset_separator())
        _add_fill(
            options_inner,
            self._make_switch_row(
                "click_output",
                "クリック出力コマンドを有効にする",
                "左・右・中クリックを生成します。Vial 側でクリックを使う場合はオフに（既定オン）",
                "cursorarrow.click.2",
                "onClickOutputSwitch:",
            ),
        )
        _add_fill(options_inner, _make_inset_separator())
        _add_fill(
            options_inner,
            self._make_switch_row(
                "external_drag",
                "外部機器の左ボタンでドラッグ",
                "入力ガードをオンにし、下の除外機器に登録した機器で左ボタンを押しながら頭を動かします",
                "hand.draw",
                "onExternalDragSwitch:",
            ),
        )
        self._add_page_section(page, "オプション機能", options_box)

        excluded_box, excluded_inner = _make_card()
        self._excluded_card_inner = excluded_inner
        self._add_page_section(page, "入力ガードの除外機器", excluded_box)
        self._refresh_excluded_devices(())

        self._add_page_section(
            page,
            None,
            self._make_note_card(
                "設定について",
                "「オン / オフ」の変更はアプリを開いている間だけ有効です。"
                "元に戻したいときは「このアプリについて」の「設定を再読み込み」を押してください。"
                "「オプション機能」と「入力ガードの除外機器」の変更はすぐに保存されます。",
            ),
        )
        return page

    @objc.python_method
    def _build_alignment_page(self) -> Any:
        page = self._make_page_stack()
        self._add_page_item(
            page,
            self._make_page_heading(
                "位置合わせ", "頭の向きと画面上のカーソル位置を合わせます。"
            ),
        )
        status_box, status_inner = _make_card()
        self._alignment_value_label = _make_label(
            "位置合わせは完了しています",
            size=13.0,
            weight=AppKit.NSFontWeightMedium,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentRight,
        )
        self._alignment_value_label.setContentCompressionResistancePriority_forOrientation_(
            AppKit.NSLayoutPriorityDefaultHigh, 0
        )
        status_row, _t, _d, _icon = self._make_row(
            "現在の位置合わせ",
            "位置合わせはいつでもやり直せます",
            symbol="scope",
            accessory=self._alignment_value_label,
        )
        _add_fill(status_inner, status_row)
        self._add_page_section(page, "現在の状態", status_box)

        action_box, action_inner = _make_card()
        _add_fill(
            action_inner,
            self._make_action_row(
                "simple",
                "viewfinder",
                "かんたん位置合わせ",
                "画面中央を約 1.2 秒見るだけで、基準と動く範囲を合わせます",
                "onSimpleCalibrate:",
                "画面中央を見るだけで、中立と角度範囲を合わせます",
            ),
        )
        _add_fill(action_inner, _make_inset_separator())
        _add_fill(
            action_inner,
            self._make_action_row(
                "recenter",
                "scope",
                "中央に戻す",
                "座り直したときなどに、動く範囲はそのままで中央だけ合わせ直します（約 1 秒）",
                "onRecenter:",
                "角度範囲を保ったまま中立だけを合わせ直します",
            ),
        )
        _add_fill(action_inner, _make_inset_separator())
        _add_fill(
            action_inner,
            self._make_action_row(
                "full",
                "target",
                "5 点位置合わせ",
                "画面の中央と四隅を順に約 22 秒見て、動く範囲をしっかり測定します",
                "onFullCalibrate:",
                "中央・左右・上下の 5 点を測定して保存します",
            ),
        )
        self._add_page_section(page, "位置合わせを実行", action_box)
        self._add_page_section(
            page,
            None,
            self._make_note_card(
                "どれを選ぶ？",
                "はじめての方や、なるべく簡単に済ませたい方は「かんたん位置合わせ」がおすすめです。"
                "座り直しただけなら「中央に戻す」を使ってください。",
            ),
        )
        return page

    @objc.python_method
    def _make_shortcut_row(self, info: Any) -> Any:
        keycap = KeycapView.alloc().init()
        keycap.configure("未設定", True)
        edit_button = _make_button(
            "Listen",
            target=self,
            action="onEditShortcut:",
            tooltip=f"「{info.title}」のキー / 入力を Listen して変更します",
            min_width=64.0,
        )
        try:
            index = SHORTCUT_ACTION_INFOS.index(info)
        except ValueError:  # pragma: no cover - defensive
            index = 0
        edit_button.setTag_(index)
        accessory = _hstack(8.0)
        accessory.addArrangedSubview_(keycap)
        accessory.addArrangedSubview_(edit_button)
        row, _title_label, _desc_label, _icon = self._make_row(
            info.title,
            info.description,
            symbol=info.symbol,
            accessory=accessory,
            min_height=54.0,
        )
        self._shortcut_keycaps[info.action_id] = keycap
        self._shortcut_buttons[info.action_id] = edit_button
        return row

    @objc.python_method
    def _build_shortcuts_page(self) -> Any:
        page = self._make_page_stack()
        self._add_page_item(
            page,
            self._make_page_heading(
                "ショートカット",
                "よく使うコマンドに、好きなキーを割り当てられます。",
            ),
        )

        warning_box, warning_inner = _make_card()
        warning_row, _wt, warning_label, warning_icon = self._make_row(
            "設定ファイルの警告",
            "",
            symbol="exclamationmark.triangle.fill",
            wraps=True,
            min_height=44.0,
            title_size=13.0,
        )
        if warning_icon is not None:
            try:
                warning_icon.setContentTintColor_(AppKit.NSColor.systemOrangeColor())
            except Exception:
                pass
        _add_fill(warning_inner, warning_row)
        warning_box.setHidden_(True)
        self._shortcut_warning_card = warning_box
        self._shortcut_warning_label = warning_label
        self._add_page_item(page, warning_box)

        primary_box, primary_inner = _make_card()
        primary_infos = [info for info in SHORTCUT_ACTION_INFOS if not info.advanced]
        for index, info in enumerate(primary_infos):
            if index:
                _add_fill(primary_inner, _make_inset_separator())
            _add_fill(primary_inner, self._make_shortcut_row(info))
        self._add_page_section(page, "よく使うコマンド", primary_box)

        advanced_toggle_box, advanced_toggle_inner = _make_card()
        self._shortcut_advanced_button = _make_button(
            "表示",
            target=self,
            action="onToggleAdvancedShortcuts:",
            tooltip="オン / オフを個別に切り替えるコマンドの割り当てを表示します",
            min_width=64.0,
        )
        toggle_row, _at, _ad, _ai = self._make_row(
            "詳しいコマンド",
            "オン / オフを個別に切り替えるコマンドの割り当て（上級者向け）",
            symbol="slider.horizontal.3",
            accessory=self._shortcut_advanced_button,
        )
        _add_fill(advanced_toggle_inner, toggle_row)
        self._add_page_section(page, "詳しいコマンド（上級者向け）", advanced_toggle_box)

        advanced_box, advanced_inner = _make_card()
        advanced_infos = [info for info in SHORTCUT_ACTION_INFOS if info.advanced]
        for index, info in enumerate(advanced_infos):
            if index:
                _add_fill(advanced_inner, _make_inset_separator())
            _add_fill(advanced_inner, self._make_shortcut_row(info))
        advanced_box.setHidden_(True)
        self._shortcut_advanced_card = advanced_box
        self._add_page_item(page, advanced_box)

        reset_box, reset_inner = _make_card()
        self._shortcut_reset_button = _make_button(
            "初期値に戻す",
            target=self,
            action="onResetAllShortcuts:",
            tooltip="すべての割り当てを既定の状態に戻します",
            min_width=108.0,
        )
        reset_row, _rt, _rd, _ri = self._make_row(
            "すべて初期値に戻す",
            "主要な 5 つのコマンドを既定のキーに戻し、ほかの割り当ては未設定にします",
            symbol="arrow.counterclockwise",
            accessory=self._shortcut_reset_button,
        )
        _add_fill(reset_inner, reset_row)
        self._add_page_section(page, None, reset_box)

        self._add_page_section(
            page,
            None,
            self._make_note_card(
                "キーの選び方",
                "単独の文字キーは誤爆防止のため使えません。⌃・⌥・⇧・⌘ の修飾キーと"
                "組み合わせるか、F13〜F20 などのファンクションキーを使ってください。"
                "同じキーをほかのコマンドに割り当てると警告が出て、置き換えると相手側は"
                "未設定になります。変更はすぐに反映され、設定ファイルに保存されます。",
            ),
        )
        return page

    @objc.python_method
    def _make_permission_row(
        self,
        key: str,
        title: str,
        detail: str,
        symbol: str,
        number_symbol: str,
    ) -> Any:
        badge = _BadgeView.alloc().init()
        badge.configure("確認中", AppKit.NSColor.secondaryLabelColor())
        button = _make_button(
            "システム設定を開く",
            target=self,
            action="onOpenPermission:",
            tooltip="システム設定のプライバシーとセキュリティを開きます",
            min_width=124.0,
        )
        button.setTag_(_PERMISSION_KEYS.index(key))
        access = _hstack(8.0)
        access.addArrangedSubview_(badge)
        access.addArrangedSubview_(button)
        row, title_label, desc_label, icon = self._make_row(
            title, detail, symbol=number_symbol, accessory=access, wraps=True, min_height=52.0
        )
        self._permission_wrap_labels.append(desc_label)
        self._permission_views[key] = {
            "title": title_label,
            "description": desc_label,
            "badge": badge,
            "icon": icon,
            "button": button,
            "number_symbol": number_symbol,
        }
        return row

    @objc.python_method
    def _build_preparation_page(self) -> Any:
        page = self._make_page_stack()
        self._add_page_item(
            page,
            self._make_page_heading(
                "使い始める準備",
                "Nodi を使うために、次の許可を確認しましょう。",
            ),
        )
        box, inner = _make_card()
        rows = (
            (
                "camera",
                "カメラを許可",
                "顔の向きを読み取るために使います。映像はこの Mac の中だけで処理されます。",
                "camera",
                "1.circle.fill",
            ),
            (
                "accessibility",
                "アクセシビリティを許可",
                "カーソルを動かしたり、キーボードショートカットを使うために必要です。",
                "lock.shield.fill",
                "2.circle.fill",
            ),
            (
                "input_monitoring",
                "入力監視を許可（任意）",
                "Cornix キーボードのキーで微調整モードを使う場合に必要です。"
                "使わない場合は設定しなくて大丈夫です。",
                "keyboard.fill",
                "3.circle.fill",
            ),
        )
        for index, (key, title, detail, symbol, number_symbol) in enumerate(rows):
            sep = None
            if index:
                sep = _make_inset_separator()
                _add_fill(inner, sep)
            row = self._make_permission_row(key, title, detail, symbol, number_symbol)
            _add_fill(inner, row)
            self._permission_row_views[key] = (row, sep)
        self._add_page_section(page, "許可の状態", box)
        startup, startup_inner = _make_card()
        _add_fill(
            startup_inner,
            self._make_switch_row(
                "login", "ログイン時に起動", LOGIN_DESCRIPTION,
                "power", "onLoginSwitch:",
            ),
        )
        self._add_page_section(page, "起動", startup)
        self._add_page_section(
            page,
            None,
            self._make_note_card(
                "許可を変えたあとは",
                "許可を変更したあとは、Nodi を再起動してください。Nodi.app から起動した"
                "場合は Nodi アプリに、ターミナルから起動した場合は実行元のターミナルアプリに"
                "許可が必要です。",
            ),
        )
        return page

    @objc.python_method
    def _build_about_page(self) -> Any:
        page = self._make_page_stack()
        self._add_page_item(
            page,
            self._make_page_heading(
                "このアプリについて", "Nodi のバージョンや設定ファイルについての情報です。"
            ),
        )
        hero = _vstack(6.0, alignment=AppKit.NSLayoutAttributeCenterX)
        hero.addArrangedSubview_(_make_app_icon_view(128.0))
        accent = _RainbowAccentView.alloc().init()
        accent.configure(132.0, 4.0)
        hero.addArrangedSubview_(accent)
        hero.addArrangedSubview_(
            _make_label(
                "Nodi",
                size=24.0,
                weight=AppKit.NSFontWeightBold,
                color=AppKit.NSColor.labelColor(),
                alignment=AppKit.NSTextAlignmentCenter,
            )
        )
        hero.addArrangedSubview_(
            _make_label(
                f"バージョン {__version__}",
                size=12.0,
                color=AppKit.NSColor.secondaryLabelColor(),
                alignment=AppKit.NSTextAlignmentCenter,
            )
        )
        self._about_description = _make_label(
            "頭の向きだけで、macOS のカーソルを思いどおりの場所へ動かせるアプリです。"
            "クリック出力はオプションでオン / オフでき、既定ではカーソル移動だけを行います。",
            size=12.0,
            color=AppKit.NSColor.secondaryLabelColor(),
            alignment=AppKit.NSTextAlignmentCenter,
            wraps=True,
            max_lines=0,
        )
        self._about_description.setPreferredMaxLayoutWidth_(440.0)
        hero.addArrangedSubview_(self._about_description)
        self._add_page_item(page, hero)

        info_box, info_inner = _make_card()
        _add_fill(
            info_inner,
            self._make_value_row("バージョン", "アプリのビルドバージョン", __version__),
        )
        _add_fill(info_inner, _make_inset_separator())
        _add_fill(
            info_inner,
            self._make_value_row(
                "顔モデル",
                "MediaPipe Face Landmarker（オフラインで使えるよう同梱）",
                "MediaPipe",
            ),
        )
        _add_fill(info_inner, _make_inset_separator())
        _add_fill(
            info_inner,
            self._make_value_row(
                "ライセンス", "依存ライブラリはそれぞれのライセンスに従います", "オープンソース"
            ),
        )
        self._add_page_section(page, "アプリ情報", info_box)

        link_box, link_inner = _make_card()
        self._project_button = _make_button(
            "GitHub を開く",
            symbol="link",
            target=self,
            action="onOpenProject:",
            tooltip="GitHub のプロジェクトページをブラウザで開きます",
            min_width=108.0,
        )
        row, _t, _d, _i = self._make_row(
            "GitHub プロジェクト",
            "ソースコードや更新情報をブラウザで開きます",
            symbol="globe",
            accessory=self._project_button,
        )
        _add_fill(link_inner, row)
        self._add_page_section(page, "リンク", link_box)
        self._add_page_section(
            page,
            None,
            self._make_note_card(
                "プライバシー",
                "顔の映像と頭の向きはこの Mac 上だけで処理され、保存や送信は行いません。",
            ),
        )

        details_box, details_inner = _make_card()
        self._details_button = _make_button(
            "表示",
            target=self,
            action="onToggleDetails:",
            tooltip="技術的な状態の詳細を表示します",
            min_width=64.0,
        )
        row, _t, _d, _i = self._make_row(
            "詳しい情報",
            "アプリの内部状態を確認できます（上級者向け）",
            symbol="info.circle",
            accessory=self._details_button,
        )
        _add_fill(details_inner, row)
        self._add_page_section(page, None, details_box)

        self._details_card, detail_inner = _make_card()
        for index, key in enumerate(_STATUS_KEYS):
            if index:
                _add_fill(detail_inner, _make_inset_separator())
            _add_fill(detail_inner, self._make_status_row(key))
        self._details_card.setHidden_(True)
        self._add_page_item(page, self._details_card)

        advanced_box, advanced_inner = _make_card()
        self._reload_button = _make_button(
            "再読み込み",
            target=self,
            action="onReload:",
            tooltip="設定ファイルとキーボードショートカットを読み込み直します",
            min_width=108.0,
        )
        reload_row, _t, _d, _i = self._make_row(
            "設定を再読み込み",
            "設定ファイルとキーボードショートカットを読み込み直します",
            symbol="arrow.clockwise",
            accessory=self._reload_button,
        )
        _add_fill(advanced_inner, reload_row)
        _add_fill(advanced_inner, _make_inset_separator())
        self._open_config_button = _make_button(
            "開く",
            target=self,
            action="onOpenConfig:",
            tooltip="config.json をテキストエディタで開きます",
            min_width=72.0,
        )
        open_row, _t, _d, _i = self._make_row(
            "設定ファイルを開く",
            "上級者向けの設定ファイル（config.json）を開きます",
            symbol="doc.text",
            accessory=self._open_config_button,
        )
        _add_fill(advanced_inner, open_row)
        _add_fill(advanced_inner, _make_inset_separator())
        self._quit_button = _make_button(
            "終了",
            target=self,
            action="onQuit:",
            tooltip="Nodi を終了します",
            min_width=72.0,
        )
        quit_row, _t, _d, _i = self._make_row(
            "Nodi を終了",
            "カーソル制御を止めてアプリを終了します",
            symbol="power",
            accessory=self._quit_button,
        )
        _add_fill(advanced_inner, quit_row)
        self._add_page_section(page, "詳しい設定（上級者向け）", advanced_box)
        return page

    # ------------------------------------------------------------------ navigation
    @objc.python_method
    def select_page(self, key: str) -> None:
        page = self._pages.get(key)
        if page is None:
            return
        self._current_page_key = key
        for row_key, row in self._sidebar_rows.items():
            row.set_selected(row_key == key)
        scroll = self._scroll
        if scroll is not None:
            scroll.setDocumentView_(page)
            try:
                clip = scroll.contentView()
                clip.scrollToPoint_(AppKit.NSMakePoint(0.0, 0.0))
                scroll.reflectScrolledClipView_(clip)
            except Exception:
                log.debug("could not scroll the detail page to top", exc_info=True)
        self._layout_page(page)

    @objc.python_method
    def _prepare_page_widths(self, width: float) -> None:
        hero_text_width = max(180.0, width - 64.0 - 36.0 - 88.0 - 16.0 - 140.0 - 16.0)
        if self._header_detail is not None:
            self._header_detail.setPreferredMaxLayoutWidth_(hero_text_width)
        if self._about_description is not None:
            self._about_description.setPreferredMaxLayoutWidth_(
                max(240.0, min(460.0, width - 64.0 - 80.0))
            )
        note_width = max(200.0, width - 64.0 - 32.0 - 18.0 - 10.0)
        for label in self._wrapping_labels:
            try:
                label.setPreferredMaxLayoutWidth_(note_width)
            except Exception:
                pass
        permission_width = max(160.0, width - 64.0 - 32.0 - 18.0 - 10.0 - 8.0 - 214.0)
        for label in self._permission_wrap_labels:
            try:
                label.setPreferredMaxLayoutWidth_(permission_width)
            except Exception:
                pass

    @objc.python_method
    def _layout_page(self, page: Any | None) -> None:
        if page is None or self._scroll is None:
            return
        try:
            clip = self._scroll.contentView()
            width = max(320.0, float(clip.bounds().size.width))
            if width <= 320.0 and self._window is not None:
                width = max(320.0, float(self._window.frame().size.width) - _SIDEBAR_WIDTH)
            self._prepare_page_widths(width)
            page.setFrameSize_(AppKit.NSMakeSize(width, max(10.0, page.frame().size.height)))
            page.layoutSubtreeIfNeeded()
            fitted = float(page.fittingSize().height)
            page.setFrameSize_(AppKit.NSMakeSize(width, max(1.0, fitted)))
            page.layoutSubtreeIfNeeded()
        except Exception:
            log.debug("could not lay out the detail page", exc_info=True)

    @objc.python_method
    def _layout_scroll_content(self) -> None:
        if self._window is None:
            return
        try:
            self._window.contentView().layoutSubtreeIfNeeded()
        except Exception:
            log.debug("could not lay out the window", exc_info=True)
        self._layout_page(self._pages.get(self._current_page_key))

    @objc.python_method
    def _sidebar_filter(self, query: str) -> None:
        allowed = set(filter_sidebar_categories(query))
        for key, row in self._sidebar_rows.items():
            row.setHidden_(key not in allowed)
        if self._no_results_label is not None:
            self._no_results_label.setHidden_(bool(allowed) or not query.strip())
        if allowed and self._current_page_key not in allowed:
            for category in SIDEBAR_CATEGORIES:
                if category.key in allowed:
                    self.select_page(category.key)
                    break

    @objc.python_method
    def _toggle_details(self) -> None:
        if self._details_card is None:
            return
        self._details_expanded = not self._details_expanded
        self._details_card.setHidden_(not self._details_expanded)
        if self._details_button is not None:
            self._details_button.setTitle_("隠す" if self._details_expanded else "表示")
            image = _symbol_image(
                "chevron.down" if self._details_expanded else "chevron.right", 11.0
            )
            if image is not None:
                self._details_button.setImage_(image)
                self._details_button.setImagePosition_(AppKit.NSImageLeading)
        self._layout_scroll_content()

    @objc.python_method
    def _toggle_advanced_shortcuts(self) -> None:
        if self._shortcut_advanced_card is None:
            return
        self._shortcut_advanced_expanded = not self._shortcut_advanced_expanded
        expanded = self._shortcut_advanced_expanded
        self._shortcut_advanced_card.setHidden_(not expanded)
        if self._shortcut_advanced_button is not None:
            self._shortcut_advanced_button.setTitle_("隠す" if expanded else "表示")
            image = _symbol_image("chevron.down" if expanded else "chevron.right", 11.0)
            if image is not None:
                self._shortcut_advanced_button.setImage_(image)
                self._shortcut_advanced_button.setImagePosition_(AppKit.NSImageLeading)
        self._layout_scroll_content()

    @objc.python_method
    def _refresh_shortcut_ui(self, specs: Any) -> None:
        self._shortcut_specs = normalize_shortcut_specs(specs)
        for action_id, spec in self._shortcut_specs.items():
            info = SHORTCUT_ACTION_BY_ID.get(action_id)
            if info is None:
                continue
            display = spec or "未設定"
            keycap = self._shortcut_keycaps.get(action_id)
            if keycap is not None:
                keycap.set_key(display, unassigned=not spec)
                keycap.setToolTip_(f"{info.title}: {display}")
            button = self._shortcut_buttons.get(action_id)
            if button is not None:
                listening = self._recording_action_id == action_id
                button.setTitle_("Listen 中…" if listening else "Listen")
                if listening:
                    tip = (
                        f"「{info.title}」の入力を Listen 中です（Esc でキャンセル）"
                    )
                else:
                    tip = (
                        f"「{info.title}」のキー / 入力を Listen して変更します"
                        f"（現在: {display}）"
                    )
                button.setToolTip_(tip)

    @objc.python_method
    def _set_shortcut_warning(self, text: str, *, error: bool = False) -> None:
        if error:
            self._shortcut_save_error = text
        display = self._shortcut_save_error or text
        is_error = bool(self._shortcut_save_error)
        label = self._shortcut_warning_label
        if label is not None:
            label.setStringValue_(display)
            label.setToolTip_(display)
            label.setTextColor_(
                AppKit.NSColor.systemRedColor()
                if is_error
                else AppKit.NSColor.secondaryLabelColor()
            )
        card = self._shortcut_warning_card
        if card is not None:
            card.setHidden_(not bool(display))

    @objc.python_method
    def _apply_shortcuts(self, snapshot: WindowSnapshot) -> None:
        self._refresh_shortcut_ui(
            {row.action_id: row.shortcut for row in snapshot.shortcuts}
        )
        self._set_shortcut_warning(snapshot.shortcut_warning.strip())

    @objc.python_method
    def _on_shortcuts_saved(self, specs: Any) -> None:
        self._shortcut_save_error = ""
        self._refresh_shortcut_ui(specs)
        self._set_shortcut_warning("")

    @objc.python_method
    def _on_recorder_closed(self) -> None:
        self._recording_action_id = None
        for button in self._shortcut_buttons.values():
            try:
                button.setTitle_("Listen")
            except Exception:
                pass
        self._recorder_sheet = None

    @objc.python_method
    def _open_recorder(self, action_id: str) -> Any:
        if action_id not in SHORTCUT_ACTION_BY_ID:
            return None
        if self._recorder_sheet is not None:
            try:
                self._recorder_sheet.close()
            except Exception:
                log.debug("could not close previous shortcut sheet", exc_info=True)
            self._recorder_sheet = None
        save_callback = self._actions.save_shortcuts
        if save_callback is None:
            def save_callback(_specs: dict[str, str]) -> str:
                return "ショートカットを保存できませんでした: 保存機能が利用できません"
        sheet = ShortcutRecorderSheet.alloc().init()
        self._recording_action_id = action_id
        button = self._shortcut_buttons.get(action_id)
        if button is not None:
            try:
                button.setTitle_("Listen 中…")
                button.setToolTip_(
                    f"「{SHORTCUT_ACTION_BY_ID[action_id].title}」の入力を Listen 中です"
                    "（Esc でキャンセル）"
                )
            except Exception:
                pass
        sheet._setup(
            action_id,
            dict(self._shortcut_specs),
            save_callback,
            self._on_shortcuts_saved,
            self._on_recorder_closed,
            mouse_triggers_enabled=self._mouse_triggers_enabled,
        )
        self._recorder_sheet = sheet
        try:
            sheet.show(self._window)
        except Exception:
            log.exception("could not show the shortcut recorder")
            self._recording_action_id = None
            if button is not None:
                try:
                    button.setTitle_("Listen")
                except Exception:
                    pass
            self._recorder_sheet = None
            return None
        return sheet

    @objc.python_method
    def _reset_all_shortcuts(self) -> bool:
        specs = default_shortcut_specs()
        save_callback = self._actions.save_shortcuts
        if save_callback is None:
            self._set_shortcut_warning(
                "ショートカットを保存できませんでした: 保存機能が利用できません", error=True
            )
            return False
        error = None
        try:
            error = save_callback(specs)
        except Exception as e:
            log.exception("could not reset shortcuts")
            error = f"ショートカットを保存できませんでした: {e}"
        if error:
            self._set_shortcut_warning(str(error), error=True)
            return False
        self._on_shortcuts_saved(specs)
        return True

    @objc.python_method
    def _refresh_excluded_devices(self, devices: Any) -> None:
        normalized = normalize_excluded_devices(devices or ())
        inner = self._excluded_card_inner
        if inner is None:
            self._excluded_devices = normalized
            return
        signature = (normalized, self._guard_exclusions_error)
        if self._excluded_devices_signature == signature:
            return
        self._excluded_devices_signature = signature
        self._excluded_devices = normalized
        self._excluded_delete_buttons = []
        self._excluded_add_button = None
        for view in list(inner.arrangedSubviews()):
            inner.removeArrangedSubview_(view)
            view.removeFromSuperview()

        def add_separator() -> None:
            _add_fill(inner, _make_inset_separator())

        if self._guard_exclusions_error:
            error_row, _et, _ed, _ei = self._make_row(
                "保存できませんでした",
                self._guard_exclusions_error,
                symbol="exclamationmark.triangle.fill",
                min_height=46.0,
                title_size=13.0,
            )
            _add_fill(inner, error_row)
            add_separator()

        if not normalized:
            empty_row, _nt, _nd, _ni = self._make_row(
                "除外している機器はありません",
                "「機器を追加…」から、入力ガードの対象外にする機器を選べます",
                symbol="checkmark.shield",
                min_height=48.0,
            )
            _add_fill(inner, empty_row)
            add_separator()
        else:
            for index, device in enumerate(normalized):
                title = excluded_device_title(device)
                delete_button = _make_button(
                    "削除",
                    target=self,
                    action="onRemoveExcludedDevice:",
                    tooltip=f"「{title}」を入力ガードの除外対象から外します",
                    min_width=60.0,
                )
                delete_button.setTag_(index)
                self._excluded_delete_buttons.append(delete_button)
                row, _rt, _rd, _ri = self._make_row(
                    title,
                    excluded_device_detail(device),
                    symbol="keyboard",
                    accessory=delete_button,
                    min_height=50.0,
                )
                _add_fill(inner, row)
                add_separator()

        add_button = _make_button(
            "追加…",
            target=self,
            action="onAddExcludedDevice:",
            tooltip="接続中の HID 機器から選ぶか、手動で入力して追加します",
            min_width=76.0,
        )
        self._excluded_add_button = add_button
        add_row, _at, _ad, _ai = self._make_row(
            "機器を追加…",
            "接続中の HID 機器から選ぶか、名前・VendorID・ProductID を手動で入力して追加します",
            symbol="plus.circle",
            accessory=add_button,
            min_height=50.0,
        )
        _add_fill(inner, add_row)
        if self._pages.get("motion") is not None:
            self._layout_scroll_content()

    @objc.python_method
    def _apply_excluded_devices(self, snapshot: WindowSnapshot) -> None:
        self._refresh_excluded_devices(snapshot.guard_excluded_devices)

    @objc.python_method
    def _on_excluded_devices_saved(self, devices: Any) -> None:
        self._guard_exclusions_error = ""
        self._refresh_excluded_devices(devices)

    @objc.python_method
    def _on_device_sheet_closed(self) -> None:
        self._device_sheet = None

    @objc.python_method
    def _apply_guard_exclusions_change(self, devices: Any) -> bool:
        normalized = normalize_excluded_devices(devices or ())
        save_callback = self._actions.save_guard_exclusions
        if save_callback is None:
            self._guard_exclusions_error = (
                "除外機器を保存できませんでした: 保存機能が利用できません"
            )
            self._refresh_excluded_devices(self._excluded_devices)
            return False
        error = None
        try:
            error = save_callback(normalized)
        except Exception as e:
            log.exception("could not save guard exclusions")
            error = f"除外機器を保存できませんでした: {e}"
        if error:
            self._guard_exclusions_error = str(error)
            self._refresh_excluded_devices(self._excluded_devices)
            return False
        self._guard_exclusions_error = ""
        self._refresh_excluded_devices(normalized)
        return True

    @objc.python_method
    def _remove_excluded_device_at(self, index: int) -> bool:
        current = self._excluded_devices
        if not 0 <= index < len(current):
            return False
        return self._apply_guard_exclusions_change(
            remove_excluded_device(current, index)
        )

    @objc.python_method
    def _open_add_device_sheet(self) -> Any:
        if self._device_sheet is not None:
            try:
                self._device_sheet.close()
            except Exception:
                log.debug("could not close previous device sheet", exc_info=True)
            self._device_sheet = None
        devices: list[HIDDeviceInfo] = []
        lister = self._actions.list_hid_devices
        if lister is not None:
            try:
                devices = list(lister() or [])
            except Exception:
                log.debug("could not list HID devices", exc_info=True)
                devices = []
        save_callback = self._actions.save_guard_exclusions
        if save_callback is None:
            def save_callback(_devices: tuple[ExcludedDevice, ...]) -> str:
                return "除外機器を保存できませんでした: 保存機能が利用できません"
        sheet = DeviceExclusionSheet.alloc().init()
        sheet._setup(
            tuple(devices),
            tuple(self._excluded_devices),
            save_callback,
            self._on_excluded_devices_saved,
            self._on_device_sheet_closed,
        )
        self._device_sheet = sheet
        try:
            sheet.show(self._window)
        except Exception:
            log.exception("could not show the device exclusion sheet")
            self._device_sheet = None
            return None
        return sheet

    # ------------------------------------------------------------------ AppKit window delegate
    @objc.python_method
    def _refresh_login_item(self, enabled: bool | None = None) -> None:
        if self._actions.login_item is None:
            return
        state = self._actions.login_item(enabled)
        switch = self._switches["login"][0]
        switch.set_on(state.enabled, animated=True)
        switch.setEnabled_(state.editable)
        caption = state.message or LOGIN_DESCRIPTION
        switch.set_help_text(caption)
        label = self._switch_captions["login"][0]
        label.setStringValue_(caption)
        label.setToolTip_(caption)

    def windowDidBecomeKey_(self, _notification: Any) -> None:
        self._refresh_login_item()

    def onLoginSwitch_(self, sender: Any) -> None:
        self._refresh_login_item(self._switch_value(sender))

    def windowDidResize_(self, _notification: Any) -> None:  # pragma: no cover - AppKit
        self._layout_scroll_content()

    # ------------------------------------------------------------------ public API
    @objc.python_method
    def is_visible(self) -> bool:
        try:
            return bool(self._window is not None and self._window.isVisible())
        except Exception:
            return False

    @objc.python_method
    def show(self) -> None:
        if self._window is None:
            return
        app = AppKit.NSApplication.sharedApplication()
        try:
            if self._window.isMiniaturized():
                self._window.deminiaturize_(None)
        except Exception:
            log.debug("could not deminiaturize main window", exc_info=True)
        self._window.makeKeyAndOrderFront_(None)
        try:
            app.activateIgnoringOtherApps_(True)
        except Exception:
            try:
                app.activate()
            except Exception:
                log.debug("could not activate app", exc_info=True)
        self._layout_scroll_content()

    @objc.python_method
    def hide(self) -> None:
        if self._window is not None:
            self._window.orderOut_(None)

    @objc.python_method
    def apply(self, snapshot: WindowSnapshot) -> None:
        """Render a new snapshot. Never raises: UI update failures are logged and ignored."""
        self._last_snapshot = snapshot
        try:
            self._apply_header(snapshot)
            self._apply_rows(snapshot)
            self._apply_actions(snapshot)
            self._apply_permissions(snapshot)
            self._apply_setup(snapshot)
            self._apply_alignment(snapshot)
            self._apply_shortcuts(snapshot)
            self._apply_excluded_devices(snapshot)
            self._layout_scroll_content()
        except Exception:
            log.exception("could not update main window state")

    @objc.python_method
    def _apply_header(self, snapshot: WindowSnapshot) -> None:
        header = snapshot.header
        if self._header_symbol is not None:
            self._header_symbol.setImage_(_symbol_image(header.symbol, 19.0))
            try:
                self._header_symbol.setContentTintColor_(_tone_color(header.tone))
            except Exception:
                pass
        if self._header_status is not None:
            self._header_status.setStringValue_(header.title)
            self._header_status.setTextColor_(
                AppKit.NSColor.systemRedColor()
                if header.tone == TONE_ERROR
                else AppKit.NSColor.labelColor()
            )
        if self._header_detail is not None:
            self._header_detail.setStringValue_(header.detail)
            self._header_detail.setToolTip_(header.detail)
        if self._pause_button is not None:
            setter = getattr(self._pause_button, "set_primary_content", None)
            if callable(setter):
                setter(header.button_title, header.button_symbol)
            else:
                self._pause_button.setTitle_(header.button_title)
                image = _symbol_image(header.button_symbol, 14.0)
                if image is not None:
                    self._pause_button.setImage_(image)
                    self._pause_button.setImagePosition_(AppKit.NSImageLeading)
            self._pause_button.setEnabled_(bool(header.button_enabled))
            shortcut = f"（{header.pause_hotkey}）" if header.pause_hotkey else ""
            tooltip = f"一時停止 / 再開{shortcut}"
            self._pause_button.setToolTip_(tooltip)
            help_setter = getattr(self._pause_button, "set_help_text", None)
            if callable(help_setter):
                help_setter(tooltip)
        if self._pause_hotkey is not None:
            self._pause_hotkey.setStringValue_(header.pause_hotkey or "")

    @objc.python_method
    def _apply_rows(self, snapshot: WindowSnapshot) -> None:
        for row in snapshot.rows:
            views = self._row_views.get(row.key, [])
            for entry in views:
                entry["title"].setStringValue_(row.title)
                entry["description"].setStringValue_(row.description)
                entry["description"].setToolTip_(row.description)
                entry["value"].setStringValue_(row.value)
                entry["value"].setTextColor_(_value_color(row.tone))
                entry["value"].setToolTip_(row.value)
                icon = entry["icon"]
                if icon is not None:
                    icon.setImage_(_symbol_image(row.symbol, 15.0))
                    try:
                        icon.setContentTintColor_(_row_icon_color(row.tone))
                    except Exception:
                        pass

    @objc.python_method
    def _apply_actions(self, snapshot: WindowSnapshot) -> None:
        can_control = bool(snapshot.can_control)
        states = {
            "magnet": snapshot.magnet_enabled,
            "guard": snapshot.guard_enabled,
            "fine": snapshot.fine_mode_on,
            "cornix": snapshot.cornix_enabled,
            "click_triggers": snapshot.click_triggers_enabled,
            "external_drag": snapshot.external_drag,
            "click_output": snapshot.click_output_enabled,
        }
        captions = {
            "magnet": snapshot.magnet_caption,
            "guard": snapshot.guard_caption,
            "fine": snapshot.fine_caption,
            "click_output": snapshot.click_caption,
        }
        self._mouse_triggers_enabled = bool(snapshot.click_triggers_enabled)
        self._click_output_enabled = bool(snapshot.click_output_enabled)
        self._cornix_enabled = bool(snapshot.cornix_enabled)
        for key, state in states.items():
            for switch in self._switches.get(key, []):
                switch.setEnabled_(can_control)
                switch.set_on(bool(state), animated=True)
                switch.set_help_text(captions.get(key, ""))
            for caption in self._switch_captions.get(key, []):
                text = captions.get(key, "")
                if text:
                    caption.setStringValue_(text)
                    caption.setToolTip_(text)

        for button in self._cal_buttons:
            button.setEnabled_(can_control)
        simple = self._cal_captions.get("simple")
        recenter = self._cal_captions.get("recenter")
        simple_text = "画面中央を約 1.2 秒見るだけで、基準と動く範囲を合わせます"
        recenter_text = (
            "座り直したときなどに、動く範囲はそのままで中央だけ合わせ直します（約 1 秒）"
        )
        if snapshot.simple_hotkey:
            simple_text = f"{simple_text}（{snapshot.simple_hotkey}）"
        if snapshot.recenter_hotkey:
            recenter_text = f"{recenter_text}（{snapshot.recenter_hotkey}）"
        if simple is not None:
            simple.setStringValue_(simple_text)
            simple.setToolTip_(simple_text)
        if recenter is not None:
            recenter.setStringValue_(recenter_text)
            recenter.setToolTip_(recenter_text)

    @objc.python_method
    def _apply_permissions(self, snapshot: WindowSnapshot) -> None:
        present = {row.key for row in snapshot.permissions}
        for key, (row_view, sep) in self._permission_row_views.items():
            visible = key in present
            row_view.setHidden_(not visible)
            if sep is not None:
                sep.setHidden_(not visible)
        for row in snapshot.permissions:
            views = self._permission_views.get(row.key)
            if views is None:
                continue
            optional = row.key == "input_monitoring"
            if row.granted is True:
                color = AppKit.NSColor.systemGreenColor()
            elif optional:
                color = AppKit.NSColor.secondaryLabelColor()
            else:
                color = AppKit.NSColor.systemOrangeColor()
            views["badge"].set_status(row.value, color)
            icon = views.get("icon")
            if icon is not None:
                if row.granted is True:
                    icon.setImage_(_symbol_image("checkmark.circle.fill", 15.0))
                    tint = AppKit.NSColor.systemGreenColor()
                else:
                    icon.setImage_(
                        _symbol_image(views.get("number_symbol", "circle"), 15.0)
                    )
                    tint = color
                try:
                    icon.setContentTintColor_(tint)
                except Exception:
                    pass
            button = views["button"]
            button.setEnabled_(bool(row.settings_url))
            if not row.settings_url:
                button.setTitle_("利用できません")
            else:
                button.setTitle_("システム設定を開く")
                button.setToolTip_("システム設定のプライバシーとセキュリティを開きます")

    @objc.python_method
    def _apply_setup(self, snapshot: WindowSnapshot) -> None:
        if self._optional_permission_note is not None:
            self._optional_permission_note.setHidden_(not bool(snapshot.cornix_enabled))
        complete = bool(snapshot.setup_complete)
        if self._setup_incomplete is not None:
            self._setup_incomplete.setHidden_(complete)
        if self._setup_complete_view is not None:
            self._setup_complete_view.setHidden_(not complete)
        by_key = {row.key: row for row in snapshot.permissions}
        for key in ("camera", "accessibility"):
            views = self._setup_rows.get(key)
            row = by_key.get(key)
            if views is None or row is None:
                continue
            granted = row.granted is True
            if granted:
                color = AppKit.NSColor.systemGreenColor()
                icon_symbol = "checkmark.circle.fill"
            else:
                color = AppKit.NSColor.systemOrangeColor()
                icon_symbol = views.get("number_symbol", "circle")
            views["badge"].set_status(row.value, color)
            icon = views.get("icon")
            if icon is not None:
                icon.setImage_(_symbol_image(icon_symbol, 15.0))
                try:
                    icon.setContentTintColor_(color)
                except Exception:
                    pass
            button = views["button"]
            button.setHidden_(granted)
            button.setEnabled_(bool(row.settings_url))

    @objc.python_method
    def _apply_alignment(self, snapshot: WindowSnapshot) -> None:
        label = self._alignment_value_label
        if label is None:
            return
        text = snapshot.alignment_status
        label.setStringValue_(text)
        label.setToolTip_(text)
        if text.startswith("まだ"):
            label.setTextColor_(AppKit.NSColor.systemOrangeColor())
        else:
            label.setTextColor_(AppKit.NSColor.secondaryLabelColor())

    # ------------------------------------------------------------------ AppKit actions
    @objc.python_method
    def _invoke(self, callback: Any, *args: Any) -> None:
        try:
            callback(*args)
        except Exception:
            log.exception("main window action failed")

    @objc.python_method
    def _switch_value(self, sender: Any) -> bool:
        is_on = getattr(sender, "is_on", None)
        if callable(is_on):
            try:
                return bool(is_on())
            except Exception:
                return False
        try:
            return bool(sender.state())
        except Exception:
            return False

    def onPause_(self, _sender: Any) -> None:
        self._invoke(self._actions.toggle_pause)

    def onMagnetSwitch_(self, sender: Any) -> None:
        self._invoke(self._actions.set_magnet, self._switch_value(sender))

    def onGuardSwitch_(self, sender: Any) -> None:
        self._invoke(self._actions.set_guard, self._switch_value(sender))

    def onFineSwitch_(self, sender: Any) -> None:
        self._invoke(self._actions.set_fine_mode, self._switch_value(sender))

    def onCornixSwitch_(self, sender: Any) -> None:
        callback = self._actions.set_cornix
        if callback is not None:
            self._invoke(callback, self._switch_value(sender))

    def onClickTriggersSwitch_(self, sender: Any) -> None:
        callback = self._actions.set_click_triggers
        if callback is not None:
            self._invoke(callback, self._switch_value(sender))

    def onExternalDragSwitch_(self, sender: Any) -> None:
        if self._actions.set_external_drag is not None:
            self._invoke(self._actions.set_external_drag, self._switch_value(sender))

    def onClickOutputSwitch_(self, sender: Any) -> None:
        callback = self._actions.set_click_output
        if callback is not None:
            self._invoke(callback, self._switch_value(sender))

    def onSimpleCalibrate_(self, _sender: Any) -> None:
        self._invoke(self._actions.simple_calibrate)

    def onRecenter_(self, _sender: Any) -> None:
        self._invoke(self._actions.recenter)

    def onFullCalibrate_(self, _sender: Any) -> None:
        self._invoke(self._actions.full_calibrate)

    def onReload_(self, _sender: Any) -> None:
        self._invoke(self._actions.reload_config)

    def onOpenConfig_(self, _sender: Any) -> None:
        self._invoke(self._actions.open_config)

    def onQuit_(self, _sender: Any) -> None:
        self._invoke(self._actions.quit)

    def onOpenPermission_(self, sender: Any) -> None:
        try:
            index = int(sender.tag())
            key = _PERMISSION_KEYS[index]
        except Exception:
            return
        self._invoke(self._actions.open_privacy_settings, key)

    def onOpenProject_(self, _sender: Any) -> None:
        self._invoke(self._actions.open_project)

    def onToggleDetails_(self, _sender: Any) -> None:
        try:
            self._toggle_details()
        except Exception:
            log.exception("could not toggle details section")

    def onEditShortcut_(self, sender: Any) -> None:
        try:
            index = int(sender.tag())
            info = SHORTCUT_ACTION_INFOS[index]
        except Exception:
            return
        try:
            self._open_recorder(info.action_id)
        except Exception:
            log.exception("could not open the shortcut recorder")

    def onToggleAdvancedShortcuts_(self, _sender: Any) -> None:
        try:
            self._toggle_advanced_shortcuts()
        except Exception:
            log.exception("could not toggle advanced shortcuts")

    def onResetAllShortcuts_(self, _sender: Any) -> None:
        try:
            alert = AppKit.NSAlert.alloc().init()
            alert.setMessageText_("すべてのショートカットを初期値に戻しますか？")
            alert.setInformativeText_(
                "変更した割り当ては失われ、主要な 5 つのコマンドが既定のキーに戻ります。"
            )
            alert.addButtonWithTitle_("戻す")
            alert.addButtonWithTitle_("キャンセル")
            if alert.runModal() != AppKit.NSAlertFirstButtonReturn:
                return
            self._reset_all_shortcuts()
        except Exception:
            log.exception("could not reset shortcuts")

    def onAddExcludedDevice_(self, _sender: Any) -> None:
        try:
            self._open_add_device_sheet()
        except Exception:
            log.exception("could not open the device exclusion sheet")

    def onRemoveExcludedDevice_(self, sender: Any) -> None:
        try:
            index = int(sender.tag())
        except Exception:
            return
        try:
            self._remove_excluded_device_at(index)
        except Exception:
            log.exception("could not remove excluded device")

    def onBackToApp_(self, _sender: Any) -> None:
        try:
            if self._window is not None:
                self._window.performClose_(None)
        except Exception:
            log.debug("could not close the main window", exc_info=True)

    def onSearch_(self, sender: Any) -> None:
        try:
            query = str(sender.stringValue() or "")
        except Exception:
            query = ""
        self._sidebar_filter(query)


def create_main_window(actions: WindowActions) -> MainWindowController:
    """Construct the AppKit settings window (must be called on the main thread)."""
    controller = MainWindowController.alloc().init()
    controller._setup(actions)
    return controller
