"""Optional click output commands: synthesize left/right/middle clicks at the cursor.

General users can assign left/right/middle click to any shortcut in the Listen UI without
Vial or Cornix. The feature can be turned off in config (``click_output.enabled = false``)
for owners who already configure clicks in Vial/Cornix.

Synthesized events carry a private ``kCGEventSourceUserData`` marker so Nodi's own
input guard never mistakes them for external pointer input. Without Accessibility
permission the click command reports a warning, does nothing, and leaves every other
Nodi feature running.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from .cursor import accessibility_trusted

log = logging.getLogger(__name__)

# Private marker written to kCGEventSourceUserData on every synthesized event.
SELF_GENERATED_EVENT_USER_DATA = 0x48435243  # "HCRC"

CLICK_BUTTON_LEFT = 0
CLICK_BUTTON_RIGHT = 1
CLICK_BUTTON_MIDDLE = 2
CLICK_BUTTON_NAMES: dict[int, str] = {
    CLICK_BUTTON_LEFT: "left",
    CLICK_BUTTON_RIGHT: "right",
    CLICK_BUTTON_MIDDLE: "middle",
}
CLICK_BUTTON_BY_ACTION: dict[str, int] = {
    "left-click": CLICK_BUTTON_LEFT,
    "right-click": CLICK_BUTTON_RIGHT,
    "middle-click": CLICK_BUTTON_MIDDLE,
}


class ClickError(RuntimeError):
    """Click synthesis is unavailable (permission missing or Quartz failed)."""


class ClickEmitter:
    """Creates and posts a click pair at the current cursor position."""

    def __init__(
        self,
        *,
        trusted_checker: Callable[[], bool | None] = accessibility_trusted,
        quartz: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._trusted_checker = trusted_checker
        self._quartz = quartz
        self._sleep = sleep
        self._warned_permission = False

    def _load_quartz(self) -> Any:
        if self._quartz is None:
            import Quartz

            self._quartz = Quartz
        return self._quartz

    def _trusted(self) -> bool | None:
        try:
            return self._trusted_checker()
        except Exception:
            log.debug("could not query Accessibility for click output", exc_info=True)
            return None

    def drag(self, phase: str, point: tuple[float, float] | None = None) -> str | None:
        """Post one left drag event. Always attempt release, even after AX changes."""
        if phase == "down" and self._trusted() is False:
            return "no Accessibility permission"
        try:
            q = self._load_quartz()
            kind = {
                "down": q.kCGEventLeftMouseDown,
                "move": q.kCGEventLeftMouseDragged,
                "up": q.kCGEventLeftMouseUp,
            }[phase]
            if point is None:
                location = q.CGEventGetLocation(q.CGEventCreate(None))
                point = (float(location.x), float(location.y))
            event = q.CGEventCreateMouseEvent(None, kind, point, q.kCGMouseButtonLeft)
            if event is None:
                return "could not create drag event"
            q.CGEventSetIntegerValueField(
                event, q.kCGEventSourceUserData, SELF_GENERATED_EVENT_USER_DATA
            )
            # Post downstream of HID so physical button polling ignores our hold.
            q.CGEventPost(q.kCGSessionEventTap, event)
        except Exception as e:
            return str(e) or type(e).__name__
        return None

    def emit(self, button: int) -> str | None:
        """Post one click; returns ``None`` on success or a human-readable error string."""
        number = int(button)
        if number not in CLICK_BUTTON_NAMES:
            return f"unsupported mouse button {button!r}"
        trusted = self._trusted()
        if trusted is False:
            if not self._warned_permission:
                self._warned_permission = True
                log.warning(
                    "click output is disabled because Accessibility permission is missing; "
                    "other Nodi features keep working"
                )
            return "no Accessibility permission"
        try:
            q = self._load_quartz()
            event = q.CGEventCreate(None)
            location = q.CGEventGetLocation(event)
            point = (float(location.x), float(location.y))
            if number == CLICK_BUTTON_LEFT:
                down_type = q.kCGEventLeftMouseDown
                up_type = q.kCGEventLeftMouseUp
                cg_button = getattr(q, "kCGMouseButtonLeft", 0)
            elif number == CLICK_BUTTON_RIGHT:
                down_type = q.kCGEventRightMouseDown
                up_type = q.kCGEventRightMouseUp
                cg_button = getattr(q, "kCGMouseButtonRight", 1)
            else:
                down_type = q.kCGEventOtherMouseDown
                up_type = q.kCGEventOtherMouseUp
                cg_button = getattr(q, "kCGMouseButtonCenter", 2)
            marker_field = getattr(q, "kCGEventSourceUserData", None)
            for event_type in (down_type, up_type):
                click_event = q.CGEventCreateMouseEvent(
                    None, event_type, point, cg_button
                )
                if click_event is None:
                    return "could not create mouse event"
                if marker_field is not None:
                    try:
                        q.CGEventSetIntegerValueField(
                            click_event, marker_field, SELF_GENERATED_EVENT_USER_DATA
                        )
                    except Exception:
                        log.debug("could not tag synthesized click event", exc_info=True)
                q.CGEventPost(q.kCGSessionEventTap, click_event)
                if event_type == down_type:
                    self._sleep(0.01)
        except Exception as e:
            log.debug("could not synthesize click", exc_info=True)
            return str(e) or type(e).__name__
        return None
