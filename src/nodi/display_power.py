"""Observe display sleep independently of system sleep and ambient light."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from .controller import Controller

log = logging.getLogger(__name__)


def any_display_awake() -> bool | None:
    """Query all online displays, including an external screen in clamshell mode."""
    import Quartz

    error, displays, count = Quartz.CGGetOnlineDisplayList(64, None, None)
    if error:
        return None
    return any(
        Quartz.CGDisplayIsActive(display) and not Quartz.CGDisplayIsAsleep(display)
        for display in displays[:count]
    )


class DisplayPower:
    """Notifications close the output gate. Only the camera worker may reopen it."""

    def __init__(
        self, controller: Controller, probe: Callable[[], bool | None] = any_display_awake
    ):
        self.controller = controller
        self._probe = probe
        self._lock = threading.Lock()
        self._system_sleep = False
        self._awaiting_screen_sleep = False
        self._next_poll = 0.0
        self._observers: list[Any] = []
        self._center = None

    def start(self) -> None:
        import AppKit

        self._center = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()
        for name, handler in (
            (AppKit.NSWorkspaceScreensDidSleepNotification, self.screens_sleep),
            (AppKit.NSWorkspaceScreensDidWakeNotification, self.screens_wake),
            (AppKit.NSWorkspaceWillSleepNotification, self.system_sleep),
            (AppKit.NSWorkspaceDidWakeNotification, self.system_wake),
        ):
            token = self._center.addObserverForName_object_queue_usingBlock_(
                name, None, None, handler
            )
            self._observers.append(token)
        # Before IPC accepts clicks and before the first camera open.
        self.poll(startup=True)

    def close(self) -> None:
        for token in self._observers:
            self._center.removeObserver_(token)
        self._observers.clear()

    def screens_sleep(self, _notification: Any) -> None:
        # NSWorkspace reports sleep of the display system, not individual panels.
        with self._lock:
            self._awaiting_screen_sleep = True
            self._next_poll = 0.0
            self.controller.suspend_display()

    def screens_wake(self, _notification: Any) -> None:
        with self._lock:
            self._awaiting_screen_sleep = False
            self._next_poll = 0.0

    def system_sleep(self, _notification: Any) -> None:
        with self._lock:
            self._system_sleep = True
            self.controller.suspend_display()

    def system_wake(self, _notification: Any) -> None:
        with self._lock:
            self._system_sleep = False
            self._next_poll = 0.0

    def poll(self, *, camera_released: bool = False, startup: bool = False) -> None:
        """Check at startup and periodically, including when notifications are absent."""
        with self._lock:
            now = time.monotonic()
            if self._system_sleep or now < self._next_poll:
                return
            self._next_poll = now + 0.25
            try:
                awake = self._probe()
            except Exception:
                log.debug("display power query failed", exc_info=True)
                awake = None
            if awake is None and startup:
                self.controller.suspend_display()
            elif awake is False:
                # Quartz has caught up with the notification. A later positive
                # reading can recover even when a wake notification is missed.
                self._awaiting_screen_sleep = False
                self.controller.suspend_display()
            elif awake and not self._awaiting_screen_sleep and camera_released:
                if self.controller.display_suspended:
                    self.controller.resume_display()
