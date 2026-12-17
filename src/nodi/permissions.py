"""macOS privacy permission status and System Settings helpers for the GUI.

All framework imports happen lazily so importing this module (and the UI model built on
top of it) never requires AppKit or AVFoundation to be usable in headless tests.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

PRIVACY_SETTINGS_URLS: dict[str, str] = {
    "camera": "x-apple.systempreferences:com.apple.preference.security?Privacy_Camera",
    "accessibility": (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    ),
    "input_monitoring": (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
    ),
}

_CAMERA_STATUS_NAMES = {
    0: "not_determined",  # AVAuthorizationStatusNotDetermined
    1: "restricted",  # AVAuthorizationStatusRestricted
    2: "denied",  # AVAuthorizationStatusDenied
    3: "authorized",  # AVAuthorizationStatusAuthorized
}


@dataclass(frozen=True)
class PermissionSnapshot:
    """Raw permission state; ``None`` means the status could not be determined."""

    camera: str = "unknown"
    accessibility: bool | None = None
    input_monitoring: bool | None = None


def _camera_status() -> str:
    try:
        import AVFoundation

        status = AVFoundation.AVCaptureDevice.authorizationStatusForMediaType_(
            AVFoundation.AVMediaTypeVideo
        )
        return _CAMERA_STATUS_NAMES.get(int(status), "unknown")
    except Exception:
        log.debug("could not query camera authorization status", exc_info=True)
        return "unknown"


def _accessibility_status() -> bool | None:
    try:
        import ApplicationServices

        checker = getattr(ApplicationServices, "AXIsProcessTrusted", None)
        if checker is None:
            import Quartz

            checker = getattr(Quartz, "AXIsProcessTrusted", None)
        if checker is None:
            return None
        return bool(checker())
    except Exception:
        log.debug("could not query Accessibility permission", exc_info=True)
        return None


def _input_monitoring_status() -> bool | None:
    try:
        import Quartz

        checker = getattr(Quartz, "CGPreflightListenEventAccess", None)
        if checker is None:
            import ApplicationServices

            checker = getattr(ApplicationServices, "CGPreflightListenEventAccess", None)
        if checker is None:
            return None
        return bool(checker())
    except Exception:
        log.debug("could not query Input Monitoring permission", exc_info=True)
        return None


def query_permissions() -> PermissionSnapshot:
    """Query camera, Accessibility and Input Monitoring permission state defensively."""
    return PermissionSnapshot(
        camera=_camera_status(),
        accessibility=_accessibility_status(),
        input_monitoring=_input_monitoring_status(),
    )


def privacy_settings_url(key: str) -> str | None:
    """System Settings deep link for a permission key, or None when unknown."""
    return PRIVACY_SETTINGS_URLS.get(key)


def open_privacy_settings(
    key: str,
    *,
    opener: Callable[[list[str]], object] | None = None,
) -> bool:
    """Open the matching System Settings > Privacy & Security pane."""
    url = privacy_settings_url(key)
    if url is None:
        return False
    try:
        (opener or subprocess.Popen)(["open", url])
        return True
    except Exception:
        log.debug("could not open System Settings pane %s", key, exc_info=True)
        return False
