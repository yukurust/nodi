"""Per-frame control logic: calibration, pause/resume, face-loss handling, smoothing, warping.

Everything here is camera- and screen-agnostic (a ``Cursor`` backend is injected) so it can be
unit-tested with synthetic yaw/pitch sequences. :meth:`Controller.process` is meant to be called
from a single worker thread once per camera frame; the ``request_*`` methods are thread-safe and
can be called from the menu bar / hotkey threads.
"""

from __future__ import annotations

import enum
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from .ambient_light import (
    AmbientLightMonitor,
    LightSample,
    format_light_status,
    format_lux,
)
from .calibration import (
    AUTO_RECENTER_HOLD_SECONDS,
    RECENTER_HOLD_SECONDS,
    RECENTER_MIN_SAMPLES,
    SIMPLE_CALIBRATE_HOLD_SECONDS,
    STABLE_MAX_SPREAD,
    STABLE_MIN_SAMPLES,
    STABLE_WINDOW_SECONDS,
    CalibrationSession,
    PoseStabilizer,
    RecenterSession,
)
from .clicker import CLICK_BUTTON_NAMES, ClickEmitter
from .config import Config, HotkeyConfig
from .cornix import CornixCell, CornixMonitor, format_unlock_combo
from .cursor import Cursor, accessibility_trusted
from .filters import OneEuroFilter
from .input_device import ExcludedDevice
from .input_guard import InputGuardMonitor, format_guard_status
from .magnet import AXProvider, MagnetSnapper
from .mapping import (
    Calibration,
    Mapper,
    clamp,
    normalized_to_point,
    normalized_to_unbounded_point,
    point_to_normalized,
)
from .pose import Pose

log = logging.getLogger(__name__)

FACE_LOST_TIMEOUT = 0.5  # seconds without a face before we go into the internal pause
# After a resume the cursor continues from where it was (offset). The offset melts away as the
# head moves, so the absolute mapping (and the screen edges) become reachable again:
# every unit of normalized movement removes REBASE_DECAY of the remaining offset (in the
# exponent), i.e. one full-screen sweep leaves about e**-2 = 13 %.
REBASE_DECAY = 2.0
MIN_WARP_STEP = 0.5  # points; smaller changes are not worth a warp (and let the mouse coexist)


class State(enum.StrEnum):
    CALIBRATING = "calibrating"
    SIMPLE_CALIBRATING = "simple_calibrating"
    RECENTERING = "recentering"
    RUNNING = "running"
    PAUSED = "paused"  # by the user (menu / hotkey)
    DARK_PAUSED = "dark_paused"  # automatic pause: ambient light below min_lux
    INPUT_GUARDED = "input_guarded"  # automatic pause: external pointer input
    FACE_LOST = "face_lost"  # internal pause: no face for >= FACE_LOST_TIMEOUT


_SAMPLING_STATES = (State.CALIBRATING, State.SIMPLE_CALIBRATING, State.RECENTERING)


@dataclass(frozen=True)
class FrameResult:
    state: State
    pose: Pose | None
    norm: tuple[float, float] | None = None  # mapped position as screen fractions (unclamped)
    target: tuple[float, float] | None = None  # point the cursor was asked to go to
    moved: bool = False
    raw_target: tuple[float, float] | None = None  # pre-magnet target in points
    snapped: bool = False  # True when magnetic snap captured the target
    fine: bool = False  # True while hold-to-slow fine mode is steering the cursor


EventCallback = Callable[..., None]


class Controller:
    def __init__(
        self,
        config: Config,
        cursor: Cursor,
        *,
        on_event: EventCallback | None = None,
        save_calibration: Callable[[Calibration], None] | None = None,
        has_saved_calibration: bool = False,
        calibrate: bool = False,
        simple_calibrate: bool = False,
        auto_recenter: bool = False,
        use_saved_calibration: bool | None = None,
        calibration_factory: Callable[[EventCallback], CalibrationSession] | None = None,
        stable_seconds: float = STABLE_WINDOW_SECONDS,
        stable_min_samples: int = STABLE_MIN_SAMPLES,
        stable_max_spread: float = STABLE_MAX_SPREAD,
        recenter_seconds: float = RECENTER_HOLD_SECONDS,
        simple_calibrate_seconds: float = SIMPLE_CALIBRATE_HOLD_SECONDS,
        auto_recenter_seconds: float = AUTO_RECENTER_HOLD_SECONDS,
        recenter_min_samples: int = RECENTER_MIN_SAMPLES,
        time_formatter: Callable[[], str] | None = None,
        ax_provider: AXProvider | None = None,
        trusted_checker: Callable[[], bool | None] = accessibility_trusted,
        magnet_async_poll: bool = True,
        cornix_monitor: CornixMonitor | None = None,
        ambient_light_monitor: AmbientLightMonitor | None = None,
        input_guard_monitor: InputGuardMonitor | None = None,
        click_emitter: ClickEmitter | None = None,
    ):
        if use_saved_calibration:
            has_saved_calibration = True
        self._cursor = cursor
        self._on_event = on_event or (lambda *a, **k: None)
        self._save_calibration = save_calibration
        self._calibration_factory = calibration_factory or (lambda cb: CalibrationSession(cb))
        self._stable_seconds = stable_seconds
        self._stable_min_samples = stable_min_samples
        self._stable_max_spread = stable_max_spread
        self._recenter_seconds = recenter_seconds
        self._simple_calibrate_seconds = simple_calibrate_seconds
        self._auto_recenter_seconds = auto_recenter_seconds
        self._recenter_min_samples = recenter_min_samples
        self._time_formatter = time_formatter or (lambda: datetime.now().strftime("%H:%M:%S"))
        self._lock = threading.Lock()
        self._commands: list[tuple[str, object]] = []
        self._halt = True  # True: never touch the cursor. Guarded by _lock.
        self._user_paused = False  # Guarded by _lock.
        self._magnet_requested = config.magnet.enabled  # Guarded by _lock.
        self._guard_requested = config.input_guard.enabled  # Guarded by _lock.
        self._fine_requested = False  # Guarded by _lock.
        self._stopped = False
        self._display_suspended = False
        self._rebase_without_output = False

        self.config = config
        self.mapper = Mapper(config.calibration, config.gain_x, config.gain_y, config.curve)
        self._fx = OneEuroFilter(config.one_euro.min_cutoff, config.one_euro.beta)
        self._fy = OneEuroFilter(config.one_euro.min_cutoff, config.one_euro.beta)
        self._magnet = MagnetSnapper(
            config.magnet,
            ax_provider,
            trusted_checker=trusted_checker,
            async_poll=magnet_async_poll,
        )
        self._cornix = cornix_monitor
        self._cornix_fine_active = False
        self._ambient = ambient_light_monitor
        self._dark_active = False
        self._input_guard = input_guard_monitor
        self._guard_active = False
        self._dragging = False
        self._release_pending = False
        self._click_emitter = click_emitter or ClickEmitter()
        self._click_warning: str | None = None
        if self._input_guard is not None:
            setter = getattr(self._input_guard, "set_on_input", None)
            if setter is not None:
                try:
                    setter(self.note_pointer_input)
                except Exception:
                    log.debug("could not attach input guard callback", exc_info=True)

        self._lost_since: float | None = None
        self._pending: str | None = None  # "fresh" | "rebase": what to do on the next pose
        self._offset = (0.0, 0.0)
        self._last_filtered: tuple[float, float] | None = None
        self._last_target: tuple[float, float] | None = None
        self._fine_active = False
        self._fine_anchor_cursor: tuple[float, float] | None = None
        self._fine_anchor_target: tuple[float, float] | None = None
        self._session: CalibrationSession | None = None
        self._simple_session: RecenterSession | None = None
        self._recenter_session: RecenterSession | None = None
        self._initial_stabilizer = self._make_stabilizer()
        self._awaiting_initial_neutral = False
        self.calibration_source: str = "saved" if has_saved_calibration else "default"
        self.last_recenter_time: str | None = None
        self.last_simple_calibration_time: str | None = None
        self.status = ""
        self.state = State.RUNNING

        if calibrate:
            self._start_calibration()
        elif simple_calibrate:
            self._start_simple_calibration()
        elif auto_recenter:
            self._start_recenter(auto=True)
        elif has_saved_calibration:
            self._pending = "fresh"
            self._set_halt(False)
            self._update_status()
        else:
            self._awaiting_initial_neutral = True
            self._set_halt(True)
            self._update_status()

    @property
    def calibration_status(self) -> str:
        """Human-readable calibration source for the menu bar."""
        if self.calibration_source == "simple" and self.last_simple_calibration_time:
            return f"Calibration: last simple {self.last_simple_calibration_time}"
        if self.calibration_source == "recenter" and self.last_recenter_time:
            return f"Calibration: last recenter {self.last_recenter_time}"
        if self.calibration_source == "saved":
            return "Calibration: saved"
        return "Calibration: default"

    @property
    def magnet(self) -> MagnetSnapper:
        return self._magnet

    @property
    def magnet_enabled(self) -> bool:
        return self._magnet.enabled

    @property
    def magnet_active(self) -> bool:
        return self._magnet.active

    @property
    def magnet_status(self) -> str:
        return self._magnet.status_label()

    @property
    def fine_active(self) -> bool:
        return self._fine_active

    @property
    def fine_requested(self) -> bool:
        with self._lock:
            manual = self._fine_requested
        return manual or self._cornix_fine_active

    @property
    def fine_status(self) -> str:
        return "Fine: on" if self._fine_active else "Fine: off"

    @property
    def dark_paused(self) -> bool:
        return self.state == State.DARK_PAUSED

    @property
    def input_guarded(self) -> bool:
        return self.state == State.INPUT_GUARDED

    @property
    def input_guard_warning(self) -> str | None:
        monitor = self._input_guard
        if monitor is None:
            return None
        try:
            return monitor.warning
        except Exception:
            log.debug("could not read input guard warning", exc_info=True)
            return None

    @property
    def input_guard_status(self) -> str:
        """Human-readable input guard state for the menu bar / trigger status."""
        monitor = self._input_guard
        if monitor is None:
            return "Guard: off"
        return format_guard_status(
            self.config.input_guard,
            self.input_guard_warning,
            active=self._guard_active,
        )

    @property
    def click_output_enabled(self) -> bool:
        return bool(self.config.click_output.enabled)

    @property
    def click_warning(self) -> str | None:
        with self._lock:
            return self._click_warning

    @property
    def click_status(self) -> str:
        """Human-readable click output state for status lines."""
        if not self.config.click_output.enabled:
            return "Click: off"
        warning = self.click_warning
        if warning:
            return f"⚠️ Click: unavailable ({warning})"
        return "Click: on"

    def _light_snapshot(self) -> LightSample:
        monitor = self._ambient
        if monitor is None:
            return LightSample()
        try:
            return monitor.snapshot()
        except Exception:
            log.debug("could not read ambient light snapshot", exc_info=True)
            return LightSample()

    def _light_warning(self) -> str | None:
        monitor = self._ambient
        if monitor is None:
            return None
        try:
            return monitor.warning
        except Exception:
            log.debug("could not read ambient light warning", exc_info=True)
            return None

    @property
    def light_status(self) -> str:
        """Human-readable ambient light state for the menu bar / trigger status."""
        if self._ambient is None or not self.config.ambient_light.enabled:
            return "Light: off"
        return format_light_status(
            self._light_snapshot(),
            self.config.ambient_light,
            self._light_warning(),
            dark_waiting=self._dark_active,
        )

    @property
    def cornix_status(self) -> str:
        if self._cornix is None or not self.config.cornix.enabled:
            return "Cornix: off"
        try:
            return self._cornix.status_label()
        except Exception:
            log.debug("could not read Cornix status", exc_info=True)
            return "⚠️ Cornix: on (unavailable)"

    @property
    def cornix_locked(self) -> bool:
        """True while the Cornix LP is connected but locked by Vial."""
        if self._cornix is None or not self.config.cornix.enabled:
            return False
        try:
            return bool(getattr(self._cornix, "locked", False))
        except Exception:
            log.debug("could not read Cornix lock state", exc_info=True)
            return False

    @property
    def cornix_unlock_combo(self) -> tuple[CornixCell, ...]:
        """Vial-layout cells of the current unlock combo (empty when unknown)."""
        if self._cornix is None or not self.config.cornix.enabled:
            return ()
        try:
            return tuple(getattr(self._cornix, "unlock_combo", ()))
        except Exception:
            log.debug("could not read Cornix unlock combo", exc_info=True)
            return ()

    @property
    def cornix_unlock_hint(self) -> str:
        """Key names for the unlock combo, with an A + S fallback."""
        return format_unlock_combo(self.cornix_unlock_combo)

    # ------------------------------------------------------------------ thread-safe requests
    def request_pause(self) -> None:
        """Stop moving the cursor *now*; the state change follows with the next frame."""
        with self._lock:
            if self.state in _SAMPLING_STATES:
                log.info("pause ignored while %s", self.state.value)
                return
            self._fine_requested = False
            self._user_paused = True
            self._halt = True
            self._end_drag_locked()
            self._commands.append(("pause", None))

    def request_resume(self) -> None:
        with self._lock:
            self._user_paused = False
            self._commands.append(("resume", None))

    def request_toggle_pause(self) -> None:
        with self._lock:
            if self.state in _SAMPLING_STATES:
                log.info("pause toggle ignored while %s", self.state.value)
                return
            if self._user_paused:
                self._fine_requested = False
                self._user_paused = False
                self._commands.append(("resume", None))
            else:
                self._fine_requested = False
                self._user_paused = True
                self._halt = True
                self._end_drag_locked()
                self._commands.append(("pause", None))

    def request_recenter(self) -> None:
        """Sample neutral for ~1 s while keeping the current angular half-ranges."""
        with self._lock:
            self._fine_requested = False
            self._user_paused = False
            self._halt = True
            self._end_drag_locked()
            self._commands.append(("recenter", None))

    def request_simple_calibrate(self) -> None:
        """Sample center for ~1.2 s and set both neutral and ±half_range around it."""
        with self._lock:
            self._fine_requested = False
            self._user_paused = False
            self._halt = True
            self._end_drag_locked()
            self._commands.append(("simple_calibrate", None))

    def request_recalibrate(self) -> None:
        with self._lock:
            self._fine_requested = False
            self._user_paused = False
            self._halt = True
            self._end_drag_locked()
            self._commands.append(("recalibrate", None))

    def request_set_magnet(self, enabled: bool) -> None:
        with self._lock:
            val = bool(enabled)
            self._magnet_requested = val
            self._commands.append(("set_magnet", val))

    def request_toggle_magnet(self) -> None:
        with self._lock:
            val = not self._magnet_requested
            self._magnet_requested = val
            self._commands.append(("set_magnet", val))

    def request_set_input_guard(self, enabled: bool) -> None:
        """Runtime toggle for other-input pause (in-memory; Reload config restores the file)."""
        with self._lock:
            val = bool(enabled)
            self._guard_requested = val
            self._commands.append(("set_input_guard", val))

    def request_toggle_input_guard(self) -> None:
        with self._lock:
            val = not self._guard_requested
            self._guard_requested = val
            self._commands.append(("set_input_guard", val))

    def request_set_click_output(self, enabled: bool) -> None:
        """Runtime toggle for synthesized click commands (also persisted by the GUI)."""
        val = bool(enabled)
        with self._lock:
            self.config = replace(
                self.config,
                click_output=replace(self.config.click_output, enabled=val),
            )
            if val:
                self._click_warning = None
            else:
                self._end_drag_locked()
            self._commands.append(("set_click_output", val))

    def request_set_click_triggers(self, enabled: bool) -> None:
        """Runtime toggle for using mouse clicks as shortcut triggers."""
        val = bool(enabled)
        with self._lock:
            self.config = replace(
                self.config,
                click_triggers=replace(self.config.click_triggers, enabled=val),
            )
            self._commands.append(("set_click_triggers", val))

    def request_set_cornix(self, enabled: bool) -> None:
        """Enable/disable the optional Cornix/Vial Raw HID integration at runtime."""
        val = bool(enabled)
        with self._lock:
            settings = replace(self.config.cornix, enabled=val)
            self.config = replace(self.config, cornix=settings)
            self._commands.append(("set_cornix", val))
        if not val:
            self._clear_cornix_fine()
        monitor = self._cornix
        if monitor is not None:
            try:
                monitor.configure(settings)
            except Exception:
                log.debug("could not configure Cornix monitor", exc_info=True)
            if val:
                try:
                    if not monitor.running:
                        monitor.start()
                except Exception:
                    log.debug("could not start Cornix monitor", exc_info=True)

    def reserves_left_down(self, event: object) -> bool:
        return bool(self._input_guard and self._input_guard.reserves_left_down(event))

    def _external_drag_active(self) -> bool:
        settings = self.config.input_guard
        return bool(
            settings.enabled and settings.external_drag and self._input_guard
            and self._input_guard.external_drag_active()
        )

    def _end_drag_locked(self) -> bool:
        if self.config.input_guard.external_drag and self._input_guard:
            self._input_guard.cancel_external_drag()
        if not self._dragging:
            return False
        error = self._click_emitter.drag("up")
        self._release_pending = self._dragging = bool(error)
        if error:
            self._click_warning = error
        return not error

    def request_end_drag(self) -> bool:
        with self._lock:
            return self._end_drag_locked()

    def request_toggle_drag(self) -> bool:
        with self._lock:
            if self._dragging:
                return self._end_drag_locked()
            if (
                self._display_suspended or self._halt or self._stopped
                or self.state != State.RUNNING
                or self._lost_since is not None or self._awaiting_initial_neutral
                or not self.config.click_output.enabled or self._external_drag_active()
            ):
                return False
            self._click_warning = self._click_emitter.drag("down")
            self._dragging = self._click_warning is None
            return self._dragging

    def request_click(self, button: int) -> bool:
        """Synthesize a click at the current cursor position when click output is enabled."""
        number = int(button)
        if number not in CLICK_BUTTON_NAMES:
            log.warning("unsupported click button %r", button)
            return False
        with self._lock:
            if (
                self._display_suspended or self._stopped
                or self._external_drag_active()
                or not self.config.click_output.enabled or self._dragging
            ):
                return False
            error = self._click_emitter.emit(number)
            self._click_warning = error
        if error:
            log.warning(
                "could not synthesize click (%s); other Nodi features keep working",
                error,
            )
            return False
        return True

    def request_left_click(self) -> bool:
        return self.request_click(0)

    def request_right_click(self) -> bool:
        return self.request_click(1)

    def request_middle_click(self) -> bool:
        return self.request_click(2)

    def request_set_external_drag(self, enabled: bool) -> None:
        with self._lock:
            self._commands.append(("set_external_drag", bool(enabled)))

    def request_set_guard_exclusions(
        self, excluded_devices: tuple[ExcludedDevice, ...]
    ) -> None:
        """Apply saved input-guard device exclusions immediately (no reload needed)."""
        with self._lock:
            settings = replace(
                self.config.input_guard,
                excluded_devices=tuple(excluded_devices),
            )
            self.config = replace(self.config, input_guard=settings)
            monitor = self._input_guard
            self._commands.append(("set_guard_exclusions", tuple(excluded_devices)))
        if monitor is not None:
            try:
                monitor.configure(settings)
            except Exception:
                log.debug("could not apply guard exclusions to monitor", exc_info=True)

    def request_set_fine_mode(self, active: bool) -> None:
        """Hold-to-slow fine mode on/off (pressed/released hotkey or IPC)."""
        with self._lock:
            requested = bool(active)
            if requested and (
                not self.config.fine_mode.enabled
                or self.state != State.RUNNING
                or self._awaiting_initial_neutral
            ):
                requested = False
            self._fine_requested = requested
            self._commands.append(("set_fine", requested))

    def request_fine_mode_on(self) -> None:
        self.request_set_fine_mode(True)

    def request_fine_mode_off(self) -> None:
        self.request_set_fine_mode(False)

    def request_toggle_fine_mode(self) -> None:
        with self._lock:
            desired = not self._fine_requested
        self.request_set_fine_mode(desired)

    def note_pointer_input(self) -> None:
        """Called from the input monitor thread when external pointer input arrives."""
        monitor = self._input_guard
        if monitor is not None:
            try:
                if monitor.warning:
                    return
            except Exception:
                log.debug("could not read input guard warning", exc_info=True)
        with self._lock:
            if not self._stopped and self.config.input_guard.enabled:
                self._halt = True
                self._end_drag_locked()

    def request_reload(self, config: Config, *, has_saved_calibration: bool = True) -> None:
        with self._lock:
            self._end_drag_locked()
            self._magnet_requested = config.magnet.enabled
            self._commands.append(("reload", (config, has_saved_calibration)))

    def request_set_hotkeys(self, hotkeys: HotkeyConfig) -> None:
        """Apply saved shortcut bindings immediately (no restart or full config reload)."""
        with self._lock:
            self.config = replace(self.config, hotkeys=hotkeys)
            self._commands.append(("set_hotkeys", hotkeys))

    def stop(self) -> None:
        """Permanently stop moving the cursor (quit)."""
        with self._lock:
            self._halt = True
            self._end_drag_locked()
            self._stopped = True
            self._fine_requested = False
        self._clear_fine_worker_state()
        self._clear_cornix_fine()
        if self._cornix is not None:
            try:
                self._cornix.close()
            except Exception:
                log.debug("could not close Cornix monitor", exc_info=True)
        self._magnet.reset()
        self._magnet.close()
        if self._ambient is not None:
            try:
                self._ambient.close()
            except Exception:
                log.debug("could not close ambient light monitor", exc_info=True)
        if self._input_guard is not None:
            try:
                self._input_guard.close()
            except Exception:
                log.debug("could not close input guard monitor", exc_info=True)

    @property
    def cursor_enabled(self) -> bool:
        return not self._halt and not self._display_suspended

    @property
    def display_suspended(self) -> bool:
        return self._display_suspended

    def suspend_display(self) -> None:
        """Immediately block all output without changing the user's pause setting."""
        with self._lock:
            self._display_suspended = True
            self._end_drag_locked()

    def resume_display(self) -> None:
        """Worker only, after releasing any pre-sleep camera and discarding its frame."""
        self._clear_fine()
        self._initial_stabilizer.reset()
        self._magnet.reset()
        self._rebase_without_output = True
        with self._lock:
            # A pointer callback can have halted output just before sleep without
            # a frame to enter INPUT_GUARDED. Re-evaluate the guard before tracking.
            if self.state in (State.RUNNING, State.FACE_LOST):
                self._halt = self._user_paused or self._awaiting_initial_neutral or self._stopped
            self._display_suspended = False

    # ------------------------------------------------------------------ main entry
    def process(self, pose: Pose | None, now: float) -> FrameResult:
        if self._release_pending:
            self.request_end_drag()
        if self._display_suspended:
            return FrameResult(self.state, None)
        self._drain_commands(now)
        self._ensure_cornix_started()
        self._ensure_ambient_light_started()
        self._ensure_input_guard_started()
        self._update_light_state()
        self._update_input_guard(now)
        self._update_cornix_fine(pose)
        state = self.state

        if state == State.CALIBRATING:
            assert self._session is not None
            self._session.update(pose, now)
            if self._session.result is not None:
                self._finish_calibration(self._session.result)
            return FrameResult(self.state, pose)

        if state == State.SIMPLE_CALIBRATING:
            assert self._simple_session is not None
            self._simple_session.update(pose, now)
            if self._simple_session.result is not None:
                self._finish_simple_calibration(self._simple_session.result)
            return FrameResult(self.state, pose)

        if state == State.RECENTERING:
            assert self._recenter_session is not None
            self._recenter_session.update(pose, now)
            if self._recenter_session.result is not None:
                self._finish_recenter(self._recenter_session.result)
            return FrameResult(self.state, pose)

        if state in (State.PAUSED, State.DARK_PAUSED):
            return FrameResult(state, pose)

        if state == State.INPUT_GUARDED:
            if pose is None:
                if self._lost_since is None:
                    self._lost_since = now
            else:
                self._lost_since = None
            return FrameResult(state, pose)

        if pose is None:
            self.request_end_drag()
            self._clear_fine()
            if self._awaiting_initial_neutral:
                self._initial_stabilizer.update(None, now)
            if self._lost_since is None:
                self._lost_since = now
            if state == State.RUNNING and now - self._lost_since >= FACE_LOST_TIMEOUT:
                self._set_state(State.FACE_LOST)
            return FrameResult(self.state, None)  # hold: leave the cursor where it is

        self._lost_since = None

        if self._awaiting_initial_neutral:
            self._clear_fine()
            if state == State.FACE_LOST:
                self._set_state(State.RUNNING)
            center = self._initial_stabilizer.update(pose, now)
            if center is None:
                return FrameResult(self.state, pose)
            self._adopt_initial_neutral(center)
            return self._track(pose, now)

        if state == State.FACE_LOST:
            self._pending = "rebase"
            self._set_state(State.RUNNING)
        return self._track(pose, now)

    # ------------------------------------------------------------------ internals
    def _make_stabilizer(self) -> PoseStabilizer:
        return PoseStabilizer(
            window_seconds=self._stable_seconds,
            min_samples=self._stable_min_samples,
            max_spread=self._stable_max_spread,
        )

    def _set_halt(self, value: bool) -> None:
        with self._lock:
            self._halt = value or self._stopped
            if self._halt:
                self._end_drag_locked()

    def _set_state(self, state: State) -> None:
        if state != self.state:
            log.info("state: %s -> %s", self.state.value, state.value)
        if state != State.RUNNING:
            self._clear_fine()
            self._magnet.reset()
        self.state = state
        self._update_status()
        self._on_event("state", state=state)

    def _clear_fine_worker_state(self) -> None:
        self._fine_active = False
        self._fine_anchor_cursor = None
        self._fine_anchor_target = None

    def _clear_fine(self) -> None:
        """Disable fine mode completely so no anchor or held state survives."""
        with self._lock:
            self._fine_requested = False
        self._clear_cornix_fine()
        self._clear_fine_worker_state()

    def _clear_cornix_fine(self) -> None:
        self._cornix_fine_active = False
        self._set_cornix_fine_eligible(False)

    def _set_cornix_fine_eligible(self, eligible: bool) -> None:
        monitor = self._cornix
        if monitor is None:
            return
        setter = getattr(monitor, "set_fine_eligible", None)
        if setter is None:
            return
        try:
            setter(eligible)
        except Exception:
            log.debug("could not update Cornix fine eligibility", exc_info=True)

    def _ensure_cornix_started(self) -> None:
        if (
            not self._stopped
            and self._cornix is not None
            and self.config.cornix.enabled
            and not self._cornix.running
        ):
            try:
                self._cornix.start()
            except Exception:
                log.debug("could not start Cornix monitor", exc_info=True)

    def _ensure_ambient_light_started(self) -> None:
        monitor = self._ambient
        if (
            not self._stopped
            and monitor is not None
            and self.config.ambient_light.enabled
            and not monitor.running
        ):
            try:
                monitor.start()
            except Exception:
                log.debug("could not start ambient light monitor", exc_info=True)

    def _ensure_input_guard_started(self) -> None:
        monitor = self._input_guard
        if (
            not self._stopped
            and monitor is not None
            and self.config.input_guard.enabled
            and not monitor.running
        ):
            try:
                monitor.start()
            except Exception:
                log.warning("could not start input guard monitor", exc_info=True)

    def start_input_guard(self) -> None:
        """Install the input guard monitor (safe to call on the main thread before the run loop)."""
        self._ensure_input_guard_started()

    def _recent_physical_input(self) -> bool:
        check = getattr(self._input_guard, "recent_physical_input", None)
        return bool(self.config.input_guard.enabled and check and check())

    def _input_guard_timer_active(self, now: float) -> bool:
        monitor = self._input_guard
        settings = self.config.input_guard
        if monitor is None or not settings.enabled:
            return False
        if self._recent_physical_input():
            return True
        try:
            system_active = getattr(monitor, "system_input_active", None)
            if system_active and system_active():
                return True
        except Exception:
            log.debug("system input check failed", exc_info=True)
        try:
            if monitor.warning:
                return False
            last = monitor.last_input_at
        except Exception:
            log.debug("could not read input guard state", exc_info=True)
            return False
        if last is None:
            return False
        return (now - last) < settings.timeout_ms / 1000.0

    def _update_input_guard(self, now: float) -> None:
        active = self._input_guard_timer_active(now)
        self._guard_active = active
        state = self.state
        if state in _SAMPLING_STATES:
            return
        if state == State.INPUT_GUARDED:
            if active:
                self._set_halt(True)
                return
            if self._awaiting_initial_neutral:
                self._initial_stabilizer.reset()
                self._set_halt(True)
                self._set_state(State.RUNNING)
                return
            self._rebase_without_output = True
            self._set_halt(False)
            if self._lost_since is not None and now - self._lost_since >= FACE_LOST_TIMEOUT:
                self._set_state(State.FACE_LOST)
            else:
                self._set_state(State.RUNNING)
            return
        if active and state in (State.RUNNING, State.FACE_LOST):
            self._set_halt(True)
            self._set_state(State.INPUT_GUARDED)

    def _update_light_state(self) -> None:
        """Apply the ambient light hysteresis and enter/leave the dark pause."""
        settings = self.config.ambient_light
        snapshot = self._light_snapshot()
        guard_available = (
            self._ambient is not None
            and settings.enabled
            and snapshot.available
            and snapshot.lux is not None
        )
        if not guard_available:
            # No sample yet, sensor disabled, or sensor unavailable: run normally.
            self._dark_active = False
        elif not self._dark_active and snapshot.lux < settings.min_lux:
            self._dark_active = True
            log.info(
                "dark pause: %.1f lux < min_lux %.1f",
                snapshot.lux,
                settings.min_lux,
            )
        elif self._dark_active and snapshot.lux >= settings.resume_lux:
            self._dark_active = False
            log.info(
                "light recovered: %.1f lux >= resume_lux %.1f",
                snapshot.lux,
                settings.resume_lux,
            )

        if self.state in _SAMPLING_STATES:
            # Do not interrupt calibration / recenter; applied once it finishes.
            return
        with self._lock:
            user_paused = self._user_paused
        if user_paused:
            # Manual pause always wins; dark state is evaluated again on resume.
            return
        if self._dark_active:
            if self.state in (State.RUNNING, State.FACE_LOST, State.INPUT_GUARDED):
                self._set_halt(True)
                self._set_state(State.DARK_PAUSED)
        elif self.state == State.DARK_PAUSED:
            self._lost_since = None
            if self._awaiting_initial_neutral:
                self._initial_stabilizer.reset()
                self._set_halt(True)
            else:
                # Continue from the current cursor position, without a jump.
                self._pending = "rebase"
                self._set_halt(False)
            self._set_state(State.RUNNING)
        if self.state == State.DARK_PAUSED:
            # Keep the status line in sync with the current lux while waiting.
            self._update_status()

    def _update_cornix_fine(self, pose: Pose | None) -> None:
        """Read the hold-to-fine result computed by the Cornix monitor thread."""
        enabled = (
            not self._stopped
            and self._cornix is not None
            and self.config.cornix.enabled
            and self.config.fine_mode.enabled
            and self.state == State.RUNNING
            and pose is not None
            and not self._awaiting_initial_neutral
        )
        if not enabled:
            self._clear_cornix_fine()
            return
        assert self._cornix is not None
        self._set_cornix_fine_eligible(True)
        try:
            fine_due = bool(self._cornix.fine_due)
        except Exception:
            log.debug("could not read Cornix monitor state", exc_info=True)
            fine_due = False
        self._cornix_fine_active = fine_due

    def _update_status(self) -> None:
        if self.state == State.CALIBRATING and self._session is not None:
            i, n = self._session.progress
            self.status = f"Calibrating {i}/{n}: {self._session.step.prompt}"
        elif self.state == State.SIMPLE_CALIBRATING:
            self.status = "Simple calibrating: Look at the CENTER of the screen"
        elif self.state == State.RECENTERING and self._recenter_session is not None:
            if (
                self._recenter_session.wait_for_stable
                and self._recenter_session.phase != "hold"
            ):
                self.status = "Auto-recenter: waiting for stable face…"
            elif self._recenter_session.wait_for_stable:
                self.status = "Auto-recenter: Look at the CENTER of the screen"
            else:
                self.status = "Recentering: Look at the CENTER of the screen"
        elif self.state == State.RUNNING and self._awaiting_initial_neutral:
            self.status = "Waiting for stable face…"
        elif self.state == State.DARK_PAUSED:
            snapshot = self._light_snapshot()
            if snapshot.lux is not None:
                if snapshot.lux < self.config.ambient_light.min_lux:
                    self.status = f"Paused: too dark ({format_lux(snapshot.lux)} lux)"
                else:
                    self.status = (
                        f"Paused: too dark ({format_lux(snapshot.lux)} lux, "
                        f"resumes at {format_lux(self.config.ambient_light.resume_lux)} lux)"
                    )
            else:
                self.status = "Paused: too dark"
        else:
            self.status = {
                State.RUNNING: "Running",
                State.PAUSED: "Paused",
                State.DARK_PAUSED: "Paused: too dark",
                State.INPUT_GUARDED: "Paused: other input",
                State.FACE_LOST: "No face (waiting)",
                State.CALIBRATING: "Calibrating",
                State.SIMPLE_CALIBRATING: "Simple calibrating",
                State.RECENTERING: "Recentering",
            }[self.state]

    def _adopt_initial_neutral(self, center: tuple[float, float]) -> None:
        cal = Calibration.from_center(
            *center,
            yaw_half_range=self.config.yaw_half_range,
            pitch_half_range=self.config.pitch_half_range,
        )
        self.config = replace(self.config, calibration=cal)
        self._rebuild()
        self._awaiting_initial_neutral = False
        self._pending = "fresh"
        self._set_halt(False)
        self._update_status()
        log.info(
            "adopted initial neutral (default range): yaw=%.3f pitch=%.3f",
            center[0],
            center[1],
        )

    def _start_calibration(self) -> None:
        def relay(kind: str, **info: object) -> None:
            self._update_status()
            self._on_event("calibration_" + kind, **info)

        self._simple_session = None
        self._recenter_session = None
        self._awaiting_initial_neutral = False
        self._session = self._calibration_factory(relay)
        self._pending = None
        self._lost_since = None
        self._set_halt(True)
        self._set_state(State.CALIBRATING)

    def _start_simple_calibration(self) -> None:
        def relay(kind: str, **info: object) -> None:
            self._update_status()
            self._on_event("simple_calibration_" + kind, **info)

        self._session = None
        self._recenter_session = None
        self._awaiting_initial_neutral = False
        self._simple_session = RecenterSession(
            relay,
            hold_seconds=self._simple_calibrate_seconds,
            min_samples=self._recenter_min_samples,
            wait_for_stable=False,
            stabilizer=self._make_stabilizer(),
        )
        self._pending = None
        self._lost_since = None
        self._set_halt(True)
        self._set_state(State.SIMPLE_CALIBRATING)

    def _start_recenter(self, *, auto: bool) -> None:
        def relay(kind: str, **info: object) -> None:
            self._update_status()
            self._on_event("recenter_" + kind, **info)

        self._session = None
        self._simple_session = None
        self._awaiting_initial_neutral = False
        self._recenter_session = RecenterSession(
            relay,
            hold_seconds=self._auto_recenter_seconds if auto else self._recenter_seconds,
            min_samples=self._recenter_min_samples,
            wait_for_stable=auto,
            stabilizer=self._make_stabilizer(),
        )
        self._pending = None
        self._lost_since = None
        self._set_halt(True)
        self._set_state(State.RECENTERING)

    def _persist_calibration(self, cal: Calibration) -> None:
        if self._save_calibration is not None:
            try:
                self._save_calibration(cal)
            except Exception as e:  # saving must never take the app down
                log.error("could not save calibration: %s", e)
                self._on_event("error", message=f"Could not save calibration: {e}")

    def _finish_calibration(self, cal: Calibration) -> None:
        self.config = replace(self.config, calibration=cal)
        self._rebuild()
        self._session = None
        self.calibration_source = "saved"
        self.last_recenter_time = None
        self.last_simple_calibration_time = None
        self._persist_calibration(cal)
        self._pending = "fresh"
        self._set_halt(False)
        self._set_state(State.RUNNING)

    def _finish_simple_calibration(self, center: tuple[float, float]) -> None:
        cal = Calibration.from_center(
            *center,
            yaw_half_range=self.config.yaw_half_range,
            pitch_half_range=self.config.pitch_half_range,
        )
        self.config = replace(self.config, calibration=cal)
        self._rebuild()
        self._simple_session = None
        self.calibration_source = "simple"
        self.last_simple_calibration_time = self._time_formatter()
        self._persist_calibration(cal)
        self._pending = "fresh"
        self._set_halt(False)
        self._set_state(State.RUNNING)

    def _finish_recenter(self, center: tuple[float, float]) -> None:
        cal = self.config.calibration.with_center(*center)
        self.config = replace(self.config, calibration=cal)
        self._rebuild()
        self._recenter_session = None
        self.calibration_source = "recenter"
        self.last_recenter_time = self._time_formatter()
        self._persist_calibration(cal)
        self._pending = "fresh"
        self._set_halt(False)
        self._set_state(State.RUNNING)

    def _rebuild(self) -> None:
        c = self.config
        self.mapper = Mapper(c.calibration, c.gain_x, c.gain_y, c.curve)
        self._fx.configure(c.one_euro.min_cutoff, c.one_euro.beta)
        self._fy.configure(c.one_euro.min_cutoff, c.one_euro.beta)
        self._magnet.configure(c.magnet)

    def _drain_commands(self, now: float) -> None:
        with self._lock:
            commands, self._commands = self._commands, []
        for name, arg in commands:
            if name == "pause":
                if self.state in (
                    State.RUNNING,
                    State.FACE_LOST,
                    State.DARK_PAUSED,
                    State.INPUT_GUARDED,
                ):
                    self._set_state(State.PAUSED)
            elif name == "resume":
                if self.state in (State.PAUSED, State.FACE_LOST):
                    self._lost_since = None
                    if self._awaiting_initial_neutral:
                        self._initial_stabilizer.reset()
                        self._set_halt(True)
                    else:
                        # continue from the current head direction, without a jump
                        self._pending = "rebase"
                        self._set_halt(False)
                    self._set_state(State.RUNNING)
                elif self.state == State.RUNNING and not self._awaiting_initial_neutral:
                    self._set_halt(False)
            elif name == "recenter":
                self._start_recenter(auto=False)
            elif name == "simple_calibrate":
                self._start_simple_calibration()
            elif name == "recalibrate":
                self._start_calibration()
            elif name == "set_magnet":
                enabled = bool(arg)
                self._magnet.set_enabled(enabled)
                self.config = replace(self.config, magnet=self._magnet.settings)
                log.info("magnet snap: %s", "on" if enabled else "off")
            elif name == "set_input_guard":
                enabled = bool(arg)
                with self._lock:
                    self._guard_requested = enabled
                settings = replace(self.config.input_guard, enabled=enabled)
                self.config = replace(self.config, input_guard=settings)
                if self._input_guard is not None:
                    try:
                        self._input_guard.configure(settings)
                    except Exception:
                        log.debug(
                            "could not configure input guard monitor", exc_info=True
                        )
                if not enabled:
                    self._guard_active = False
                self._update_status()
                log.info("input guard: %s", "on" if enabled else "off")
            elif name == "set_external_drag":
                settings = replace(self.config.input_guard, external_drag=bool(arg))
                self.config = replace(self.config, input_guard=settings)
                if self._input_guard:
                    self._input_guard.configure(settings)
            elif name == "set_guard_exclusions":
                assert isinstance(arg, tuple)
                settings = replace(
                    self.config.input_guard, excluded_devices=tuple(arg)
                )
                self.config = replace(self.config, input_guard=settings)
                if self._input_guard is not None:
                    try:
                        self._input_guard.configure(settings)
                    except Exception:
                        log.debug(
                            "could not configure input guard exclusions", exc_info=True
                        )
                self._update_status()
            elif name == "set_click_output":
                enabled = bool(arg)
                with self._lock:
                    self.config = replace(
                        self.config,
                        click_output=replace(self.config.click_output, enabled=enabled),
                    )
                    if enabled:
                        self._click_warning = None
                log.info("click output: %s", "on" if enabled else "off")
            elif name == "set_click_triggers":
                enabled = bool(arg)
                with self._lock:
                    self.config = replace(
                        self.config,
                        click_triggers=replace(
                            self.config.click_triggers, enabled=enabled
                        ),
                    )
                log.info("click triggers: %s", "on" if enabled else "off")
            elif name == "set_cornix":
                enabled = bool(arg)
                with self._lock:
                    self.config = replace(
                        self.config,
                        cornix=replace(self.config.cornix, enabled=enabled),
                    )
                if not enabled:
                    self._clear_cornix_fine()
                self._ensure_cornix_started()
                log.info("Cornix integration: %s", "on" if enabled else "off")
            elif name == "set_fine":
                requested = bool(arg)
                if requested and (
                    self.config.fine_mode.enabled
                    and self.state == State.RUNNING
                    and not self._awaiting_initial_neutral
                ):
                    with self._lock:
                        self._fine_requested = True
                elif requested:
                    self._clear_fine()
                else:
                    with self._lock:
                        self._fine_requested = False
                    if not self._fine_active and not self._cornix_fine_active:
                        self._clear_fine_worker_state()
            elif name == "reload":
                assert isinstance(arg, tuple)
                new_cfg, has_saved = arg
                assert isinstance(new_cfg, Config)
                previous_cornix = self.config.cornix
                with self._lock:
                    self._guard_requested = new_cfg.input_guard.enabled
                in_session = self.state in _SAMPLING_STATES
                if in_session or not has_saved:
                    self.config = replace(new_cfg, calibration=self.config.calibration)
                else:
                    self.config = new_cfg
                    if self._awaiting_initial_neutral:
                        self._awaiting_initial_neutral = False
                        self._pending = "fresh"
                        if self.state == State.RUNNING:
                            self._set_halt(False)
                    if self.calibration_source == "default":
                        self.calibration_source = "saved"
                self._rebuild()
                if self._cornix is not None:
                    try:
                        self._cornix.configure(self.config.cornix)
                    except Exception:
                        log.debug("could not configure Cornix monitor", exc_info=True)
                    if self.config.cornix.enabled:
                        self._ensure_cornix_started()
                if (
                    not self.config.cornix.enabled
                    or self.config.cornix != previous_cornix
                ):
                    self._clear_cornix_fine()
                if not self.config.fine_mode.enabled:
                    self._clear_fine()
                if self._ambient is not None:
                    try:
                        self._ambient.configure(self.config.ambient_light)
                    except Exception:
                        log.debug(
                            "could not configure ambient light monitor", exc_info=True
                        )
                if self._input_guard is not None:
                    try:
                        self._input_guard.configure(self.config.input_guard)
                    except Exception:
                        log.debug(
                            "could not configure input guard monitor", exc_info=True
                        )
                self._update_status()
                log.info("config reloaded")
            elif name == "set_hotkeys":
                assert isinstance(arg, HotkeyConfig)
                self.config = replace(self.config, hotkeys=arg)

    def _track(self, pose: Pose, now: float) -> FrameResult:
        raw = self.mapper.normalized(pose.yaw, pose.pitch)
        rect = self._cursor.screen()
        origin = (rect.x, rect.y)

        anchor_only = self._rebase_without_output
        if anchor_only:
            self._pending = "rebase"
            self._rebase_without_output = False
        if self._pending is not None:
            self._last_target = None
            self._magnet.reset()
        if self._pending == "rebase":
            cx, cy = self._cursor.position()
            cn = point_to_normalized(cx, cy, rect.width, rect.height, origin)
            self._offset = (cn[0] - raw[0], cn[1] - raw[1])
            self._fx.reset()
            self._fy.reset()
            self._last_filtered = None
            self._pending = None
        elif self._pending == "fresh":
            self._offset = (0.0, 0.0)
            self._fx.reset()
            self._fy.reset()
            self._last_filtered = None
            self._pending = None

        fx = self._fx(raw[0], now)
        fy = self._fy(raw[1], now)

        if self._last_filtered is not None and self._offset != (0.0, 0.0):
            keep_x = max(0.0, 1.0 - REBASE_DECAY * abs(fx - self._last_filtered[0]))
            keep_y = max(0.0, 1.0 - REBASE_DECAY * abs(fy - self._last_filtered[1]))
            self._offset = (self._offset[0] * keep_x, self._offset[1] * keep_y)
        self._last_filtered = (fx, fy)

        nx, ny = fx + self._offset[0], fy + self._offset[1]
        unbounded_target = normalized_to_unbounded_point(
            nx, ny, rect.width, rect.height, origin
        )
        raw_target = normalized_to_point(nx, ny, rect.width, rect.height, origin)

        if (self._fine_requested or self._cornix_fine_active) and self.config.fine_mode.enabled:
            if not self._fine_active or self._fine_anchor_cursor is None:
                self._fine_active = True
                self._fine_anchor_cursor = self._cursor.position()
                # Anchor against the unclamped target so fine mode can keep moving even
                # when the head angle is beyond the calibrated screen edge.
                self._fine_anchor_target = unbounded_target
                self._magnet.reset()
            assert self._fine_anchor_target is not None
            ax, ay = self._fine_anchor_cursor
            tx, ty = self._fine_anchor_target
            gain = self.config.fine_mode.gain
            fx_point = ax + (unbounded_target[0] - tx) * gain
            fy_point = ay + (unbounded_target[1] - ty) * gain
            target = (
                clamp(fx_point, rect.x, rect.x + max(rect.width - 1.0, 0.0)),
                clamp(fy_point, rect.y, rect.y + max(rect.height - 1.0, 0.0)),
            )
            moved = not anchor_only and self._warp(target)
            return FrameResult(
                self.state,
                pose,
                (nx, ny),
                target,
                moved,
                raw_target=raw_target,
                snapped=False,
                fine=True,
            )

        if self._fine_active:
            # Released: jump straight back to the smoothed absolute mapping coordinate.
            self._clear_fine()
            self._magnet.reset()
            moved = self._warp(raw_target)
            return FrameResult(
                self.state, pose, (nx, ny), raw_target, moved, raw_target=raw_target
            )

        if anchor_only:
            # Do not let magnet snap or screen clamping move the pointer on wake or handoff.
            return FrameResult(self.state, pose, (nx, ny), raw_target, False, raw_target=raw_target)
        target = self._magnet.apply(raw_target, rect, now)
        snapped = self._magnet.locked_target is not None
        moved = self._warp(target)
        return FrameResult(
            self.state, pose, (nx, ny), target, moved, raw_target=raw_target, snapped=snapped
        )

    def _warp(self, target: tuple[float, float]) -> bool:
        last = self._last_target
        if (
            last is not None
            and abs(target[0] - last[0]) < MIN_WARP_STEP
            and abs(target[1] - last[1]) < MIN_WARP_STEP
        ):
            return False
        with self._lock:
            if self._display_suspended or self._halt or self._stopped:
                return False
            # Input may have arrived while mapping the pose or querying AX targets.
            if self._recent_physical_input():
                self._end_drag_locked()
                self._rebase_without_output = True
                return False
            external = self._external_drag_active()
            if self._dragging or external:
                if self._release_pending:
                    return False
                error = self._click_emitter.drag("move", target)
                if error:
                    self._click_warning = error
                    self._end_drag_locked()
                    return False
            else:
                self._cursor.move_to(*target)
        self._last_target = target
        return True
