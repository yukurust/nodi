"""Magnetic cursor snap to nearby actionable macOS UI elements via Accessibility (AX) hit-testing.

Design notes:
* Purely adjusts the target cursor coordinates; never synthesizes clicks, drags or scrolls.
* AX hit-testing runs at most every ``poll_ms`` (default 100 ms) on a background daemon thread
  so the 30 fps tracking loop never blocks on slow apps.
* If Accessibility permission is missing (``AXIsProcessTrusted() is False``), snapping disables
  itself cleanly and reports a warning for the log and menu bar.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .cursor import ScreenRect, accessibility_trusted
from .mapping import clamp

log = logging.getLogger(__name__)

DEFAULT_MAGNET_RADIUS_PX = 10.0
DEFAULT_MAGNET_RELEASE_FACTOR = 1.15
DEFAULT_MAGNET_POLL_MS = 100.0
DEFAULT_MAGNET_MAX_SPEED_PX_PER_S = 40.0
DEFAULT_MAGNET_STRENGTH = 0.5

MIN_ELEMENT_WIDTH = 8.0
MIN_ELEMENT_HEIGHT = 8.0
MAX_ELEMENT_WIDTH = 600.0
MAX_ELEMENT_HEIGHT = 300.0
MAX_PARENT_DEPTH = 4
AX_MESSAGING_TIMEOUT_SECONDS = 0.08

# Actionable UI control roles eligible for magnetic snap.
ACTIONABLE_ROLES: frozenset[str] = frozenset(
    {
        "AXButton",
        "AXLink",
        "AXCheckBox",
        "AXRadioButton",
        "AXPopUpButton",
        "AXComboBox",
        "AXMenuButton",
        "AXMenuItem",
        "AXMenuBarItem",
        "AXTab",
        "AXDisclosureTriangle",
        "AXIncrementor",
        "AXColorWell",
        "AXSegmentedControl",
        "AXCell",
    }
)

# Container / text / structural roles that must never be snapped to.
EXCLUDED_ROLES: frozenset[str] = frozenset(
    {
        "AXApplication",
        "AXWindow",
        "AXSheet",
        "AXDrawer",
        "AXGroup",
        "AXSplitGroup",
        "AXTabGroup",
        "AXLayoutArea",
        "AXScrollArea",
        "AXWebArea",
        "AXStaticText",
        "AXImage",
        "AXList",
        "AXOutline",
        "AXTable",
        "AXRow",
        "AXColumn",
        "AXToolbar",
        "AXMenuBar",
        "AXMenu",
        "AXGrowArea",
        "AXMatte",
        "AXUnknown",
    }
)

# Stop walking AXParent once we hit a document/window/scroll boundary.
_STOP_CLIMB_ROLES: frozenset[str] = frozenset(
    {
        "AXApplication",
        "AXWindow",
        "AXSheet",
        "AXDrawer",
        "AXScrollArea",
        "AXWebArea",
        "AXSplitGroup",
        "AXMenuBar",
        "AXToolbar",
    }
)

# Actions indicating an element can be activated by a click.
PRESS_ACTIONS: frozenset[str] = frozenset(
    {
        "AXPress",
        "AXPick",
        "AXConfirm",
        "AXShowMenu",
    }
)


@dataclass(frozen=True)
class MagnetSettings:
    enabled: bool = True
    radius_px: float = DEFAULT_MAGNET_RADIUS_PX
    release_factor: float = DEFAULT_MAGNET_RELEASE_FACTOR
    poll_ms: float = DEFAULT_MAGNET_POLL_MS
    require_slow: bool = True
    max_speed_px_per_s: float = DEFAULT_MAGNET_MAX_SPEED_PX_PER_S
    strength: float = DEFAULT_MAGNET_STRENGTH


@dataclass(frozen=True)
class TargetElement:
    """One validated, on-screen actionable UI element in Quartz global points."""

    x: float
    y: float
    width: float
    height: float
    role: str = "AXButton"
    key: object = None

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.width / 2.0, self.y + self.height / 2.0

    def snap_point(self, screen: ScreenRect) -> tuple[float, float]:
        """Element center clamped inside both the element's bounds and ``screen``."""
        cx, cy = self.center
        ex_hi = max(self.x, self.x + self.width - 1.0)
        ey_hi = max(self.y, self.y + self.height - 1.0)
        px = clamp(cx, self.x, ex_hi)
        py = clamp(cy, self.y, ey_hi)
        sx_hi = max(screen.x, screen.x + screen.width - 1.0)
        sy_hi = max(screen.y, screen.y + screen.height - 1.0)
        return clamp(px, screen.x, sx_hi), clamp(py, screen.y, sy_hi)

    def distance_to_rect(self, px: float, py: float) -> float:
        """Euclidean distance from ``(px, py)`` to this rectangle (0 when inside)."""
        dx = max(self.x - px, 0.0, px - (self.x + self.width))
        dy = max(self.y - py, 0.0, py - (self.y + self.height))
        return math.hypot(dx, dy)

    def distance_to_center(self, px: float, py: float) -> float:
        cx, cy = self.center
        return math.hypot(px - cx, py - cy)

    def same_target(self, other: TargetElement) -> bool:
        """Whether ``other`` represents the same UI element across consecutive polls."""
        # Equal keys are the same element. Unequal keys still fall through to
        # geometry: each AX query can hand back a new wrapper for one control.
        if self.key is not None and other.key is not None and self.key == other.key:
            return True
        if self.role != other.role:
            return False
        tol = max(8.0, min(self.width, self.height) * 0.25)
        cx1, cy1 = self.center
        cx2, cy2 = other.center
        return (
            math.hypot(cx1 - cx2, cy1 - cy2) <= tol
            and abs(self.width - other.width) <= 20.0
            and abs(self.height - other.height) <= 20.0
        )


class AXTreeAdapter(Protocol):
    """Low-level element operations so AX filtering & parent climbing can be unit-tested."""

    def element_at(self, x: float, y: float) -> Any | None: ...

    def role(self, element: Any) -> str | None: ...

    def actions(self, element: Any) -> frozenset[str]: ...

    def enabled(self, element: Any) -> bool | None: ...

    def rect(self, element: Any) -> tuple[float, float, float, float] | None: ...

    def parent(self, element: Any) -> Any | None: ...


class AXProvider(Protocol):
    """Finds actionable UI elements near ``(x, y)`` within ``radius_px`` on ``screen``."""

    def query(
        self,
        x: float,
        y: float,
        radius_px: float,
        screen: ScreenRect,
        *,
        extra_point: tuple[float, float] | None = None,
    ) -> list[TargetElement]: ...


class NoopAXProvider:
    """Default no-op provider for synthetic tests and dry-run mode (makes no OS AX calls)."""

    def query(
        self,
        x: float,
        y: float,
        radius_px: float,
        screen: ScreenRect,
        *,
        extra_point: tuple[float, float] | None = None,
    ) -> list[TargetElement]:
        return []


def build_probe_points(
    cx: float,
    cy: float,
    radius_px: float,
    screen: ScreenRect,
    *,
    extra_point: tuple[float, float] | None = None,
) -> list[tuple[float, float]]:
    """Grid of hit-test points inside the disk of ``radius_px`` around ``(cx, cy)``.

    The center point is first.
    """
    sx_lo, sy_lo = screen.x, screen.y
    sx_hi = max(sx_lo, screen.x + screen.width - 1.0)
    sy_hi = max(sy_lo, screen.y + screen.height - 1.0)

    r = max(0.0, float(radius_px))
    raw_offsets: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
    if r > 0.0:
        step = max(16.0, r / 4.0)
        n = max(1, int(math.ceil(r / step)))
        r_sq = r * r + 1e-6
        for ix in range(-n, n + 1):
            for iy in range(-n, n + 1):
                if ix == 0 and iy == 0:
                    continue
                dx = clamp(ix * step, -r, r)
                dy = clamp(iy * step, -r, r)
                d2 = dx * dx + dy * dy
                if d2 <= r_sq:
                    raw_offsets.append((d2, dx, dy))
        raw_offsets.sort(key=lambda item: item[0])

    seen_cells: set[tuple[int, int]] = set()
    points: list[tuple[float, float]] = []

    def _add(px: float, py: float) -> None:
        qx = clamp(px, sx_lo, sx_hi)
        qy = clamp(py, sy_lo, sy_hi)
        cell = (round(qx), round(qy))
        if cell not in seen_cells:
            seen_cells.add(cell)
            points.append((qx, qy))

    for _, dx, dy in raw_offsets:
        _add(cx + dx, cy + dy)
    if extra_point is not None:
        _add(extra_point[0], extra_point[1])
    return points


def is_valid_candidate_geometry(
    x: float,
    y: float,
    width: float,
    height: float,
    screen: ScreenRect,
) -> bool:
    if not all(math.isfinite(v) for v in (x, y, width, height)):
        return False
    if not (MIN_ELEMENT_WIDTH <= width <= MAX_ELEMENT_WIDTH):
        return False
    if not (MIN_ELEMENT_HEIGHT <= height <= MAX_ELEMENT_HEIGHT):
        return False
    # Require meaningful on-screen visibility.
    ix0 = max(x, screen.x)
    iy0 = max(y, screen.y)
    ix1 = min(x + width, screen.x + screen.width)
    iy1 = min(y + height, screen.y + screen.height)
    min_vis_w = min(4.0, width)
    min_vis_h = min(4.0, height)
    return (ix1 - ix0) >= min_vis_w and (iy1 - iy0) >= min_vis_h


def resolve_actionable_element(
    element: Any,
    adapter: AXTreeAdapter,
    screen: ScreenRect,
    *,
    max_depth: int = MAX_PARENT_DEPTH,
) -> TargetElement | None:
    """Inspect ``element`` (climbing ``AXParent`` past leaf labels/icons) for a valid target."""
    cur = element
    for _ in range(max_depth):
        if cur is None:
            return None
        role = adapter.role(cur)
        if not role or role in _STOP_CLIMB_ROLES:
            return None
        if role in ACTIONABLE_ROLES and role not in EXCLUDED_ROLES:
            if adapter.enabled(cur) is False:
                return None
            actions = adapter.actions(cur)
            bounds = adapter.rect(cur)
            if actions & PRESS_ACTIONS and bounds is not None:
                x, y, w, h = bounds
                if is_valid_candidate_geometry(x, y, w, h, screen):
                    return TargetElement(x=x, y=y, width=w, height=h, role=role, key=cur)
                # A pressable control with an unusable size is not a target, and its
                # parent is usually a window or another container. Do not climb.
                return None
        cur = adapter.parent(cur)
    return None


def scan_with_adapter(
    adapter: AXTreeAdapter,
    x: float,
    y: float,
    radius_px: float,
    screen: ScreenRect,
    *,
    extra_point: tuple[float, float] | None = None,
) -> list[TargetElement]:
    """Grid hit-test around ``(x, y)`` using ``adapter`` and return deduplicated candidates."""
    probes = build_probe_points(x, y, radius_px, screen, extra_point=extra_point)
    resolved_cache: dict[Any, TargetElement | None] = {}
    seen_targets: dict[tuple[str, int, int, int, int], TargetElement] = {}

    for px, py in probes:
        hit = adapter.element_at(px, py)
        if hit is None:
            continue
        try:
            in_cache = hit in resolved_cache
        except TypeError:
            in_cache = False
        if in_cache:
            cand = resolved_cache[hit]
        else:
            cand = resolve_actionable_element(hit, adapter, screen)
            try:
                resolved_cache[hit] = cand
            except TypeError:
                pass
        if cand is None:
            continue
        sig = (
            cand.role,
            round(cand.x),
            round(cand.y),
            round(cand.width),
            round(cand.height),
        )
        if sig not in seen_targets:
            seen_targets[sig] = cand

    return list(seen_targets.values())


class _PyObjCAXAdapter:
    """Thin wrapper over macOS ApplicationServices ``AXUIElement*`` APIs."""

    def __init__(self) -> None:
        import ApplicationServices as AS

        self._as = AS
        self._system_wide = AS.AXUIElementCreateSystemWide()
        try:
            AS.AXUIElementSetMessagingTimeout(self._system_wide, AX_MESSAGING_TIMEOUT_SECONDS)
        except Exception:  # pragma: no cover
            log.debug("could not set AX messaging timeout", exc_info=True)

    def element_at(self, x: float, y: float) -> Any | None:
        err, elem = self._as.AXUIElementCopyElementAtPosition(
            self._system_wide, float(x), float(y), None
        )
        return elem if err == 0 and elem is not None else None

    def _attr(self, element: Any, name: str) -> Any | None:
        err, val = self._as.AXUIElementCopyAttributeValue(element, name, None)
        return val if err == 0 else None

    def role(self, element: Any) -> str | None:
        val = self._attr(element, "AXRole")
        return str(val) if isinstance(val, str) else None

    def actions(self, element: Any) -> frozenset[str]:
        err, names = self._as.AXUIElementCopyActionNames(element, None)
        if err != 0 or not names:
            return frozenset()
        return frozenset(str(n) for n in names)

    def enabled(self, element: Any) -> bool | None:
        val = self._attr(element, "AXEnabled")
        return bool(val) if isinstance(val, (bool, int)) else None

    def rect(self, element: Any) -> tuple[float, float, float, float] | None:
        pos_val = self._attr(element, "AXPosition")
        size_val = self._attr(element, "AXSize")
        if pos_val is None or size_val is None:
            return None
        ok_p, pt = self._as.AXValueGetValue(pos_val, self._as.kAXValueCGPointType, None)
        ok_s, sz = self._as.AXValueGetValue(size_val, self._as.kAXValueCGSizeType, None)
        if not (ok_p and ok_s and pt is not None and sz is not None):
            return None
        return float(pt.x), float(pt.y), float(sz.width), float(sz.height)

    def parent(self, element: Any) -> Any | None:
        return self._attr(element, "AXParent")


class MacOSAXProvider:
    """Production provider backed by ``AXUIElementCreateSystemWide`` grid hit-testing."""

    def __init__(self) -> None:
        self._adapter: _PyObjCAXAdapter | None = None

    def _ensure_adapter(self) -> _PyObjCAXAdapter:
        if self._adapter is None:
            self._adapter = _PyObjCAXAdapter()
        return self._adapter

    def query(
        self,
        x: float,
        y: float,
        radius_px: float,
        screen: ScreenRect,
        *,
        extra_point: tuple[float, float] | None = None,
    ) -> list[TargetElement]:
        adapter = self._ensure_adapter()
        return scan_with_adapter(adapter, x, y, radius_px, screen, extra_point=extra_point)


@dataclass(frozen=True)
class _PollJob:
    x: float
    y: float
    radius_px: float
    screen: ScreenRect
    extra_point: tuple[float, float] | None


class MagnetSnapper:
    """Stateful magnetic snap filter: throttled AX polling, speed gate, and hysteresis."""

    def __init__(
        self,
        settings: MagnetSettings | None = None,
        provider: AXProvider | None = None,
        *,
        trusted_checker: Callable[[], bool | None] = accessibility_trusted,
        async_poll: bool = True,
    ):
        self._settings = settings or MagnetSettings()
        self._provider: AXProvider = provider or NoopAXProvider()
        self._trusted_checker = trusted_checker
        self._async_poll = async_poll

        self._lock = threading.Lock()
        self._candidates: list[TargetElement] = []
        self._poll_seq = 0
        self._applied_seq = 0

        self._locked: TargetElement | None = None
        self._prev_raw: tuple[float, float] | None = None
        self._prev_t: float | None = None
        self._last_poll_at: float | None = None
        self._permission_missing = False
        self._warned_permission = False
        self._warned_query = False

        self._pending_job: _PollJob | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    @property
    def settings(self) -> MagnetSettings:
        return self._settings

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    @property
    def permission_missing(self) -> bool:
        return self._permission_missing

    @property
    def active(self) -> bool:
        return self._settings.enabled and not self._permission_missing

    @property
    def locked_target(self) -> TargetElement | None:
        return self._locked

    @property
    def candidate_count(self) -> int:
        with self._lock:
            return len(self._candidates)

    def status_label(self) -> str:
        if not self._settings.enabled:
            return "Magnet: off"
        if self._permission_missing:
            return "⚠️ Magnet: on (no Accessibility permission)"
        count = self.candidate_count
        if self._locked is not None:
            return f"Magnet: on, snapped ({count} nearby)"
        return f"Magnet: on ({count} nearby)"

    def configure(self, settings: MagnetSettings) -> None:
        was_enabled = self._settings.enabled
        self._settings = settings
        if not settings.enabled or settings.strength <= 0.0:
            self.reset()
        elif not was_enabled:
            # Re-evaluate permission cleanly when re-enabled.
            self._last_poll_at = None

    def set_enabled(self, enabled: bool) -> None:
        self.configure(
            MagnetSettings(
                enabled=enabled,
                strength=self._settings.strength,
                radius_px=self._settings.radius_px,
                release_factor=self._settings.release_factor,
                poll_ms=self._settings.poll_ms,
                require_slow=self._settings.require_slow,
                max_speed_px_per_s=self._settings.max_speed_px_per_s,
            )
        )

    def reset(self) -> None:
        """Drop any active snap lock and speed history (e.g. on pause, face loss, calibration)."""
        self._locked = None
        self._prev_raw = None
        self._prev_t = None
        self._last_poll_at = None
        with self._lock:
            self._candidates = []
            self._pending_job = None

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        w = self._worker
        if w is not None and w is not threading.current_thread():
            w.join(timeout=1.0)
        self._worker = None

    def _check_permission(self) -> bool:
        try:
            trusted = self._trusted_checker()
        except Exception:
            trusted = None
        if trusted is False:
            self._permission_missing = True
            if not self._warned_permission:
                self._warned_permission = True
                log.warning(
                    "Accessibility permission is missing (AXIsProcessTrusted=False); "
                    "disabling magnet snap"
                )
            self._locked = None
            with self._lock:
                self._candidates = []
            return False
        if self._permission_missing:
            log.info("Accessibility permission granted; magnet snap enabled")
        self._permission_missing = False
        self._warned_permission = False
        return True

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        if self._stop.is_set():
            return
        self._worker = threading.Thread(
            target=self._worker_loop, name="nodi-ax-magnet", daemon=True
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            if self._stop.is_set():
                break
            with self._lock:
                job = self._pending_job
                self._pending_job = None
            if job is None:
                continue
            self._execute_job(job)

    def _execute_job(self, job: _PollJob) -> None:
        try:
            found = self._provider.query(
                job.x,
                job.y,
                job.radius_px,
                job.screen,
                extra_point=job.extra_point,
            )
        except Exception:
            if not self._warned_query:
                self._warned_query = True
                log.warning(
                    "AX magnet query failed; keeping the last candidates", exc_info=True
                )
            else:
                log.debug("AX magnet query failed; keeping the last candidates", exc_info=True)
            return
        with self._lock:
            self._candidates = list(found)
            self._poll_seq += 1

    def _maybe_poll(
        self, rx: float, ry: float, screen: ScreenRect, now: float
    ) -> None:
        poll_interval = max(0.0, self._settings.poll_ms / 1000.0)
        if (
            self._last_poll_at is not None
            and (now - self._last_poll_at) < poll_interval - 1e-9
        ):
            return
        self._last_poll_at = now
        if not self._check_permission():
            return

        extra = self._locked.snap_point(screen) if self._locked is not None else None
        job = _PollJob(
            x=rx,
            y=ry,
            radius_px=self._settings.radius_px,
            screen=screen,
            extra_point=extra,
        )
        if self._async_poll:
            with self._lock:
                self._pending_job = job
            self._ensure_worker()
            self._wake.set()
        else:
            self._execute_job(job)

    def apply(
        self, raw_target: tuple[float, float], screen: ScreenRect, now: float
    ) -> tuple[float, float]:
        """Map ``raw_target`` to a snapped point (if captured) or return ``raw_target``."""
        if not self._settings.enabled:
            return raw_target
        strength = self._settings.strength
        if strength <= 0.0:
            self._locked = None
            return raw_target

        rx, ry = raw_target
        def blend(snap_point: tuple[float, float]) -> tuple[float, float]:
            return (
                rx + (snap_point[0] - rx) * strength,
                ry + (snap_point[1] - ry) * strength,
            )

        have_speed = False
        speed = 0.0
        if self._prev_raw is not None and self._prev_t is not None and now > self._prev_t:
            have_speed = True
            dt = now - self._prev_t
            speed = math.hypot(rx - self._prev_raw[0], ry - self._prev_raw[1]) / dt
        self._prev_raw = (rx, ry)
        self._prev_t = now

        self._maybe_poll(rx, ry, screen, now)
        if self._permission_missing:
            return raw_target

        with self._lock:
            candidates = list(self._candidates)
            seq = self._poll_seq

        fresh_poll = seq != self._applied_seq
        self._applied_seq = seq

        # 1. Maintain or release an existing lock (hysteresis + disappearance check).
        if self._locked is not None:
            if fresh_poll:
                refreshed = next(
                    (c for c in candidates if self._locked.same_target(c)), None
                )
                if refreshed is None:
                    # The locked element disappeared or became disabled.
                    self._locked = None
                else:
                    self._locked = refreshed
            if self._locked is not None:
                release_radius = self._settings.radius_px * self._settings.release_factor
                if self._locked.distance_to_rect(rx, ry) <= release_radius:
                    return blend(self._locked.snap_point(screen))
                self._locked = None

        # 2. Acquire a new lock when slow enough and within radius_px.
        # The first sample has no speed yet. Wait for one, so a fast pass
        # cannot stick on the frame it enters the radius.
        if self._settings.require_slow and (
            not have_speed or speed > self._settings.max_speed_px_per_s
        ):
            return raw_target

        radius = self._settings.radius_px
        best: TargetElement | None = None
        best_score: tuple[float, float] | None = None
        for cand in candidates:
            if not is_valid_candidate_geometry(
                cand.x, cand.y, cand.width, cand.height, screen
            ):
                continue
            d_rect = cand.distance_to_rect(rx, ry)
            d_center = cand.distance_to_center(rx, ry)
            if min(d_rect, d_center) <= radius:
                score = (d_rect, d_center)
                if best_score is None or score < best_score:
                    best_score = score
                    best = cand

        if best is not None:
            self._locked = best
            return blend(best.snap_point(screen))

        return raw_target
