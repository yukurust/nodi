"""Input guard: pause cursor control for a while after external pointer input.

Monitors global pointer events (mouse/trackpad movement, clicks, drags, scroll
wheel, pinch/rotate/swipe gestures) through NSEvent global monitors, the same
mechanism as the global hotkeys. Keyboard events are intentionally ignored so
Cornix fine mode and nodi hotkeys do not trigger the guard.

Synthesized pointer movements, clicks and drags carry a
private source marker, so physical input remains detectable during output.

Physical HID timestamps also cover motion missed by AppKit. Session-level Nodi
output does not advance these timestamps, even without an event monitor.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .cursor import SELF_GENERATED_EVENT_USER_DATA
from .input_device import (
    ExcludedDevice,
    HIDDeviceInfo,
    IOKitEventDeviceResolver,
    is_device_excluded,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MS = 2000.0

MOVE = "move"
DRAG = "drag"
CLICK = "click"
SCROLL = "scroll"
GESTURE = "gesture"

# AppKit NSEventType values used to classify pointer input without importing
# AppKit at module import time. Keyboard types (10/11) are deliberately absent.
_MOVE_TYPES = frozenset({5})  # NSEventTypeMouseMoved
_DRAG_TYPES = frozenset({6, 7, 27})  # left/right/other mouse dragged
_CLICK_TYPES = frozenset({1, 2, 3, 4, 25, 26})  # left/right/other down/up
_SCROLL_TYPES = frozenset({22})  # NSEventTypeScrollWheel
# These NSEvent types have the same numeric values as their CGEvent counterparts.
_HID_TYPES = _MOVE_TYPES | _DRAG_TYPES | _CLICK_TYPES | _SCROLL_TYPES
_GESTURE_TYPES = frozenset(
    {
        18,  # rotate
        19, 20,  # begin/end gesture
        23, 24,  # tablet point/proximity
        29,  # gesture
        30,  # magnify (pinch)
        31,  # swipe
        32,  # smart magnify
        34,  # pressure
    }
)

# NSEventMask names for every pointer event the guard listens to.
_MASK_NAMES = (
    "NSEventMaskMouseMoved",
    "NSEventMaskLeftMouseDown",
    "NSEventMaskLeftMouseUp",
    "NSEventMaskLeftMouseDragged",
    "NSEventMaskRightMouseDown",
    "NSEventMaskRightMouseUp",
    "NSEventMaskRightMouseDragged",
    "NSEventMaskOtherMouseDown",
    "NSEventMaskOtherMouseUp",
    "NSEventMaskOtherMouseDragged",
    "NSEventMaskScrollWheel",
    "NSEventMaskMagnify",
    "NSEventMaskRotate",
    "NSEventMaskSwipe",
    "NSEventMaskSmartMagnify",
    "NSEventMaskGesture",
    "NSEventMaskBeginGesture",
    "NSEventMaskEndGesture",
    "NSEventMaskPressure",
    "NSEventMaskTabletPoint",
    "NSEventMaskTabletProximity",
)


@dataclass(frozen=True)
class InputGuardSettings:
    enabled: bool = True
    timeout_ms: float = DEFAULT_TIMEOUT_MS
    excluded_devices: tuple[ExcludedDevice, ...] = ()
    external_drag: bool = False


@dataclass(frozen=True)
class PointerEvent:
    """Semantic pointer event used by the filter (independent of AppKit)."""

    kind: str
    delta_x: float = 0.0
    delta_y: float = 0.0


def classify_event_type(event_type: int) -> str | None:
    """Map an AppKit NSEventType value to a pointer input kind (or None)."""
    if event_type in _MOVE_TYPES:
        return MOVE
    if event_type in _DRAG_TYPES:
        return DRAG
    if event_type in _CLICK_TYPES:
        return CLICK
    if event_type in _SCROLL_TYPES:
        return SCROLL
    if event_type in _GESTURE_TYPES:
        return GESTURE
    return None


def is_external_input(event: PointerEvent) -> bool:
    """True when the event is real external pointer input, not a self-warp artifact.

    Cursor warps can at most show up as a zero-delta move/drag event (and on
    tested macOS versions they show up as no event at all). Tagged events are
    filtered before classification, so remaining clicks always count.
    """
    if event.kind in (MOVE, DRAG):
        return event.delta_x != 0.0 or event.delta_y != 0.0
    if event.kind in (CLICK, SCROLL, GESTURE):
        return True
    return False


def _event_mask(appkit: Any) -> int:
    mask = 0
    for name in _MASK_NAMES:
        value = getattr(appkit, name, None)
        if value is not None:
            mask |= int(value)
    return mask


def _load_appkit() -> Any:
    import AppKit

    return AppKit


def _format_seconds(timeout_ms: float) -> str:
    seconds = timeout_ms / 1000.0
    return f"{seconds:g}s"


def format_guard_status(
    settings: InputGuardSettings,
    warning: str | None = None,
    *,
    active: bool = False,
) -> str:
    """Human-readable menu label for the input guard state row."""
    if not settings.enabled:
        return "Guard: off"
    if warning:
        return f"⚠️ Guard: unavailable ({warning})"
    state = "active" if active else "on"
    return f"Guard: {state} ({_format_seconds(settings.timeout_ms)})"


def is_self_generated(event: Any) -> bool:
    """True when *event* was posted by Nodi's own pointer output."""
    try:
        cg_event = event.CGEvent()
    except Exception:
        return False
    if cg_event is None:
        return False
    try:
        import Quartz

        field = getattr(Quartz, "kCGEventSourceUserData", None)
        if field is None:
            return False
        value = Quartz.CGEventGetIntegerValueField(cg_event, field)
        return int(value) == SELF_GENERATED_EVENT_USER_DATA
    except Exception:
        return False


def is_capture_overlay(window: Any, pids: set[int]) -> bool:
    # On macOS 27 the selector belongs to screencapture (1498), the toolbar
    # to Screenshot (1499). Its background at level 24 lingers after Escape.
    return window["kCGWindowLayer"] > 24 and (
        window["kCGWindowOwnerPID"] in pids or window.get("kCGWindowOwnerName") == "screencapture"
    )


class InputGuardMonitor:
    """Global pointer input monitor holding the time of the last external input."""

    def __init__(
        self,
        settings: InputGuardSettings | None = None,
        *,
        on_input: Callable[[], None] | None = None,
        clock: Callable[[], float] | None = None,
        device_resolver: Any | None = None,
    ):
        self._settings = settings or InputGuardSettings()
        self._on_input = on_input
        self._clock = clock or time.monotonic
        self._device_resolver = device_resolver
        self._default_resolver: IOKitEventDeviceResolver | None = None
        self._lock = threading.Lock()
        self._last_input_at: float | None = None
        self._last_kind: str | None = None
        self._excluded_buttons: set[int] = set()
        self._excluded_at: dict[int, float] = {}
        self._external_down_at: float | None = None
        self._warning: str | None = None
        self._monitors: list[Any] = []
        self._started = False
        self._installed = False
        self._warned = False

    # ------------------------------------------------------------------ state
    @property
    def settings(self) -> InputGuardSettings:
        with self._lock:
            return self._settings

    @property
    def last_input_at(self) -> float | None:
        with self._lock:
            return self._last_input_at

    @property
    def last_input_kind(self) -> str | None:
        with self._lock:
            return self._last_kind

    @property
    def warning(self) -> str | None:
        with self._lock:
            return self._warning

    @property
    def running(self) -> bool:
        with self._lock:
            return self._started

    @property
    def installed(self) -> bool:
        with self._lock:
            return self._installed

    def set_on_input(self, callback: Callable[[], None] | None) -> None:
        with self._lock:
            self._on_input = callback

    def reserves_left_down(self, event: Any) -> bool:
        """Filter click shortcuts independently of NSEvent monitor callback order."""
        settings = self.settings
        if not settings.enabled or not settings.external_drag or int(event.type()) != 1:
            return False
        device = self._resolve_device(event)
        return device is not None and is_device_excluded(device, settings.excluded_devices)

    def cancel_external_drag(self) -> None:
        """Forget ownership without releasing a physical button."""
        with self._lock:
            if self._external_down_at is not None:
                self._external_down_at = None
                self._excluded_buttons.discard(0)

    def external_drag_active(self) -> bool:
        """Require both a matched down and a live physical hold, even after a lost up."""
        with self._lock:
            if self._external_down_at is None:
                return False
            try:
                import Quartz as q

                if self._clock() - self._external_down_at < 120 and q.CGEventSourceButtonState(
                    q.kCGEventSourceStateHIDSystemState, 0
                ):
                    return True
            except Exception:
                log.debug("cannot verify physical hold", exc_info=True)
            self._external_down_at = None
            self._excluded_buttons.discard(0)
            return False

    def recent_physical_input(self) -> bool:
        """Cover missing/delayed AppKit callbacks, including moves with zero delta."""
        with self._lock:
            settings = self._settings
            if not settings.enabled:
                return False
            excluded_at = self._excluded_at.copy()
            last = self._last_input_at
        now = self._clock()
        timeout = settings.timeout_ms / 1000
        if last is not None and now - last < timeout:
            return True
        try:
            import Quartz as q

            # Session state would count our own hover, click and drag events.
            for kind in _HID_TYPES:
                age = q.CGEventSourceSecondsSinceLastEventType(
                    q.kCGEventSourceStateHIDSystemState, kind
                )
                if 0 <= age < timeout:
                    # A matched exclusion covers only events of this type up to
                    # its delivery. A later movement from another device still wins.
                    if kind not in excluded_at or now - age > excluded_at[kind]:
                        return True
        except Exception:
            log.debug("physical pointer timestamps unavailable", exc_info=True)
        return False

    def system_input_active(self) -> bool:
        """Also cover input captured by macOS before it reaches NSEvent monitors."""
        import AppKit
        import objc
        import Quartz as q

        with objc.autorelease_pool():
            apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(
                "com.apple.screencaptureui"
            )
            if apps:
                # A process can outlive the selector or stay alive during recording.
                pids = {app.processIdentifier() for app in apps}
                options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
                for window in q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or ():
                    if is_capture_overlay(window, pids):
                        return True
            self.external_drag_active()  # expire missing ups before applying exclusions
            # Unknown sources (including events swallowed by another app) take priority.
            with self._lock:
                held = {
                    button for button in range(5)
                    if q.CGEventSourceButtonState(q.kCGEventSourceStateHIDSystemState, button)
                }
                # An unplugged device may never send its up. Never carry that
                # exclusion into the next mouse's hold.
                self._excluded_buttons.intersection_update(held)
                return bool(held - self._excluded_buttons)

    def _resolve_device(self, event: Any) -> HIDDeviceInfo | None:
        resolver = self._device_resolver
        if resolver is None:
            if self._default_resolver is None:
                self._default_resolver = IOKitEventDeviceResolver()
            resolver = self._default_resolver
        try:
            method = getattr(resolver, "device_for_event", None)
            if callable(method):
                return method(event)
            if callable(resolver):
                return resolver(event)
        except Exception:
            log.debug("input guard device resolution failed", exc_info=True)
        return None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            enabled = self._settings.enabled
        if enabled:
            self._install()

    def configure(self, settings: InputGuardSettings) -> None:
        with self._lock:
            self._settings = settings
            self._excluded_at.clear()
            self._external_down_at = None
            self._excluded_buttons.clear()
            started = self._started
            installed = self._installed
        if not settings.enabled:
            self._teardown()
            with self._lock:
                self._excluded_buttons.clear()
                self._last_input_at = None
                self._last_kind = None
                self._warning = None
            return
        if started and not installed:
            self._install()

    def close(self) -> None:
        self._teardown()
        with self._lock:
            self._started = False
            self._excluded_at.clear()
            self._external_down_at = None
            self._excluded_buttons.clear()
            self._last_input_at = None
            self._last_kind = None

    # ------------------------------------------------------------------ events
    def _handle(self, event: Any) -> None:
        try:
            self.handle_event(event)
        except Exception:
            log.debug("input guard event handler failed", exc_info=True)

    def handle_event(self, event: Any) -> bool:
        """Process one NSEvent-like object; returns True when it counts as input."""
        with self._lock:
            if not self._settings.enabled:
                return False
            settings = self._settings
            exclusions = settings.excluded_devices
        if is_self_generated(event):
            return False
        try:
            event_type = int(event.type())
        except Exception:
            return False
        kind = classify_event_type(event_type)
        if kind is None:
            return False
        delta_x = 0.0
        delta_y = 0.0
        if kind in (MOVE, DRAG):
            try:
                delta_x = float(event.deltaX())
                delta_y = float(event.deltaY())
            except Exception:
                delta_x = 0.0
                delta_y = 0.0
        pointer = PointerEvent(kind, delta_x, delta_y)
        if not is_external_input(pointer):
            return False
        device = self._resolve_device(event) if exclusions else None
        excluded = device is not None and is_device_excluded(device, exclusions)
        if kind in (CLICK, DRAG):
            button = int(event.buttonNumber()) if hasattr(event, "buttonNumber") else 0
            with self._lock:
                if settings is not self._settings:
                    return False
                if settings.external_drag and button == 0:
                    # A dragged event alone cannot establish ownership.
                    if event_type == 1 and excluded:
                        self._external_down_at = self._clock()
                        self._excluded_buttons.add(0)
                    elif event_type == 2 or not excluded:
                        self._external_down_at = None
                        self._excluded_buttons.discard(0)
                elif excluded and event_type not in (2, 4, 26):
                    self._excluded_buttons.add(button)
                else:
                    self._excluded_buttons.discard(button)
        if excluded:
            with self._lock:
                if settings is self._settings:
                    self._excluded_at[event_type] = self._clock()
            return False
        self.cancel_external_drag()
        self._record_input(pointer)
        return True

    def _record_input(self, pointer: PointerEvent) -> None:
        now = self._clock()
        with self._lock:
            if not self._settings.enabled:
                return
            self._last_input_at = now
            self._last_kind = pointer.kind
            callback = self._on_input
        if callback is not None:
            try:
                callback()
            except Exception:
                log.debug("input guard callback failed", exc_info=True)

    # ------------------------------------------------------------------ monitor
    def _handle_local(self, event: Any) -> Any:
        self._handle(event)
        return event

    def _install(self) -> None:
        try:
            appkit = _load_appkit()
            mask = _event_mask(appkit)
            monitor = appkit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                mask, self._handle
            )
        except Exception as e:
            self._fail(f"monitor failed: {e}" if str(e) else "monitor failed")
            return
        if monitor is None:
            self._fail("permission missing or monitor unavailable")
            return
        monitors = [monitor]
        # A global monitor never sees events sent to Nodi's own windows.
        try:
            local = appkit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                mask, self._handle_local
            )
            if local is not None:
                monitors.append(local)
        except Exception:
            log.debug("local pointer monitor unavailable", exc_info=True)
        with self._lock:
            self._monitors = monitors
            self._installed = True
            self._warning = None

    def _fail(self, detail: str) -> None:
        with self._lock:
            self._installed = False
            self._monitors = []
            self._warning = detail
            first = not self._warned
            self._warned = True
        if first:
            log.warning(
                "input guard unavailable (%s); continuing with physical input polling",
                detail,
            )

    def _teardown(self) -> None:
        with self._lock:
            monitors = self._monitors
            self._monitors = []
            self._installed = False
        if not monitors:
            return
        try:
            appkit = _load_appkit()
            for monitor in monitors:
                if monitor is not None:
                    appkit.NSEvent.removeMonitor_(monitor)
        except Exception:
            log.debug("could not remove input guard monitor", exc_info=True)
