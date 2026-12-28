"""Cursor backends for ordinary pointer movement. Clicks and drags live in clicker.py."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from .mapping import clamp

log = logging.getLogger(__name__)


SELF_GENERATED_EVENT_USER_DATA = 0x48435243  # "HCRC"


@dataclass(frozen=True)
class ScreenRect:
    """Main display in Quartz global coordinates (points, origin top-left)."""

    x: float
    y: float
    width: float
    height: float


class Cursor(Protocol):
    def screen(self) -> ScreenRect: ...

    def position(self) -> tuple[float, float]: ...

    def move_to(self, x: float, y: float) -> None: ...


def primary_display_rect() -> ScreenRect:
    """The primary display (the one with the menu bar), in points.

    NSScreen.main follows the focused window and can be a secondary display, which would
    put the mapped area on the wrong screen, so we ask for the display Quartz calls "main".
    On a single-display Mac the two are the same.
    """
    import Quartz

    bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    return ScreenRect(
        float(bounds.origin.x),
        float(bounds.origin.y),
        float(bounds.size.width),
        float(bounds.size.height),
    )


def current_mouse_location() -> tuple[float, float]:
    import Quartz

    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return float(loc.x), float(loc.y)


class QuartzCursor:
    """Moves the real pointer."""

    def __init__(self) -> None:
        import Quartz

        self._q = Quartz
        # Preflight once at startup without prompting. A denied post is silently dropped.
        self._source = None
        if Quartz.CGPreflightPostEventAccess():
            self._source = Quartz.CGEventSourceCreate(
                Quartz.kCGEventSourceStateCombinedSessionState
            )
            if self._source is not None:
                Quartz.CGEventSourceSetLocalEventsSuppressionInterval(self._source, 0.0)
        # Without this macOS ignores the physical mouse for 0.25 s after every warp.
        try:
            Quartz.CGSetLocalEventsSuppressionInterval(0.0)
        except Exception:  # pragma: no cover - deprecated API, best effort
            log.debug("could not disable local event suppression", exc_info=True)

    def screen(self) -> ScreenRect:
        return primary_display_rect()

    def position(self) -> tuple[float, float]:
        return current_mouse_location()

    def move_to(self, x: float, y: float) -> None:
        rect = self.screen()
        # Never leave the main display, whatever the caller passes.
        x = clamp(x, rect.x, rect.x + rect.width - 1)
        y = clamp(y, rect.y, rect.y + rect.height - 1)
        q = self._q
        # A warp alone skips mouseMoved, leaving the target app's hover and cursor stale.
        if self._source is not None:
            event = q.CGEventCreateMouseEvent(
                self._source, q.kCGEventMouseMoved, (x, y), q.kCGMouseButtonLeft
            )
            if event is not None:
                q.CGEventSetIntegerValueField(
                    event, q.kCGEventSourceUserData, SELF_GENERATED_EVENT_USER_DATA
                )
                q.CGEventPost(q.kCGSessionEventTap, event)
                return
        err = q.CGWarpMouseCursorPosition((x, y))
        if err != 0:
            log.warning("CGWarpMouseCursorPosition failed with error %s", err)


class VirtualCursor:
    """Dry-run / test backend: remembers a position, moves nothing on screen."""

    def __init__(self, rect: ScreenRect | None = None, start: tuple[float, float] | None = None):
        self._rect = rect or ScreenRect(0.0, 0.0, 1512.0, 982.0)
        self._pos = start or (
            self._rect.x + self._rect.width / 2,
            self._rect.y + self._rect.height / 2,
        )
        self.moves: list[tuple[float, float]] = []

    def screen(self) -> ScreenRect:
        return self._rect

    def position(self) -> tuple[float, float]:
        return self._pos

    def move_to(self, x: float, y: float) -> None:
        r = self._rect
        self._pos = (clamp(x, r.x, r.x + r.width - 1), clamp(y, r.y, r.y + r.height - 1))
        self.moves.append(self._pos)

    def set_position(self, x: float, y: float) -> None:
        """Simulate the user moving the physical mouse."""
        self._pos = (x, y)


def accessibility_trusted() -> bool | None:
    """True/False if macOS says whether this process has Accessibility access, None if unknown."""
    try:
        import ApplicationServices

        return bool(ApplicationServices.AXIsProcessTrusted())
    except Exception:  # pragma: no cover
        return None
