"""Input guard: pointer event filtering, timer, state transitions, menu/IPC, config/CLI."""

import logging
import time
from dataclasses import replace

import pytest

from conftest import SCREEN
from nodi import input_guard
from nodi.ambient_light import LightSample
from nodi.config import Config, OneEuroConfig, Overrides
from nodi.controller import FACE_LOST_TIMEOUT, State
from nodi.cursor import VirtualCursor
from nodi.input_device import ExcludedDevice, HIDDeviceInfo
from nodi.input_guard import (
    CLICK,
    DRAG,
    GESTURE,
    MOVE,
    SCROLL,
    InputGuardMonitor,
    InputGuardSettings,
    PointerEvent,
    classify_event_type,
    format_guard_status,
    is_external_input,
)
from nodi.ipc import dispatch_command
from nodi.magnet import TargetElement
from nodi.mapping import Calibration
from nodi.pose import Pose

W, H = SCREEN.width, SCREEN.height
CENTER = ((W - 1) / 2, (H - 1) / 2)
NEAR_BUTTON = TargetElement(508.0, 280.0, 40.0, 24.0, role="AXButton", key="near")


def _fast_config(**kwargs):
    base = dict(
        gain_x=1.0,
        gain_y=1.0,
        one_euro=OneEuroConfig(min_cutoff=100.0, beta=0.0),
        calibration=Calibration(),
    )
    base.update(kwargs)
    return Config(**base)


class FakeInputGuard:
    """In-memory input guard monitor for Controller tests (no AppKit/run loop)."""

    def __init__(self, settings=None, *, clock=None):
        self._settings = settings or InputGuardSettings()
        self._clock = clock or time.monotonic
        self.last_input_at = None
        self.warning = None
        self.running = False
        self.installed = False
        self.closed = False
        self.configured = []
        self.starts = 0
        self._callback = None

    @property
    def settings(self):
        return self._settings

    def set_on_input(self, callback):
        self._callback = callback

    def start(self):
        self.starts += 1
        self.running = True
        self.installed = True

    def trigger(self, now=None, kind="move"):
        self.last_input_at = self._clock() if now is None else now
        if self._callback is not None:
            self._callback()

    def configure(self, settings):
        self._settings = settings
        self.configured.append(settings)
        if not settings.enabled:
            self.last_input_at = None

    def close(self):
        self.closed = True
        self.running = False
        self.installed = False


class FakeAmbientLight:
    def __init__(self, lux=100.0):
        self._lux = lux
        self.running = False
        self.closed = False

    def set_lux(self, lux):
        self._lux = lux

    def snapshot(self):
        return LightSample(self._lux, self._lux is not None)

    @property
    def warning(self):
        return None

    def start(self):
        self.running = True

    def configure(self, settings):
        pass

    def close(self):
        self.closed = True
        self.running = False


class FixedProvider:
    def __init__(self, elements):
        self.elements = list(elements)

    def query(self, x, y, radius_px, screen, *, extra_point=None):
        return list(self.elements)


class FakeEvent:
    def __init__(self, event_type, dx=0.0, dy=0.0):
        self._type = event_type
        self._dx = dx
        self._dy = dy

    def type(self):
        return self._type

    def deltaX(self):
        return self._dx

    def deltaY(self):
        return self._dy


class GestureEvent:
    """Gesture NSEvents have no mouse delta methods; they must still count."""

    def type(self):
        return 30


def _guard_setup(make, *, timeout_ms=2000.0, **kwargs):
    cfg = _fast_config(input_guard=InputGuardSettings(enabled=True, timeout_ms=timeout_ms))
    guard = FakeInputGuard(cfg.input_guard)
    ctrl, cursor, sim = make(cfg, has_saved=True, input_guard_monitor=guard, **kwargs)
    return ctrl, cursor, sim, guard


# --- pure event filter -----------------------------------------------------
@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (PointerEvent(MOVE), False),
        (PointerEvent(MOVE, 0.0, 0.0), False),
        (PointerEvent(MOVE, 0.5, 0.0), True),
        (PointerEvent(MOVE, 0.0, -0.25), True),
        (PointerEvent(DRAG), False),
        (PointerEvent(DRAG, 1.0, 0.0), True),
        (PointerEvent(CLICK), True),
        (PointerEvent(SCROLL), True),
        (PointerEvent(GESTURE), True),
        (PointerEvent("unknown"), False),
    ],
)
def test_external_input_filter(event, expected):
    assert is_external_input(event) is expected


def test_classify_nsevent_types_ignores_keyboard():
    assert classify_event_type(5) == MOVE  # mouseMoved
    assert classify_event_type(1) == CLICK  # leftMouseDown
    assert classify_event_type(6) == DRAG  # leftMouseDragged
    assert classify_event_type(3) == CLICK  # rightMouseDown
    assert classify_event_type(25) == CLICK  # otherMouseDown
    assert classify_event_type(22) == SCROLL  # scrollWheel
    assert classify_event_type(30) == GESTURE  # magnify (pinch)
    assert classify_event_type(18) == GESTURE  # rotate
    assert classify_event_type(31) == GESTURE  # swipe
    assert classify_event_type(10) is None  # keyDown
    assert classify_event_type(11) is None  # keyUp
    assert classify_event_type(8) is None  # mouseEntered (not input)


def test_monitor_detects_real_pointer_events_and_drops_zero_delta_self_warps():
    now = [100.0]
    triggered = []
    monitor = InputGuardMonitor(
        InputGuardSettings(timeout_ms=500),
        on_input=lambda: triggered.append(now[0]),
        clock=lambda: now[0],
    )
    # Zero-delta mouseMoved/dragged are what a self-warp could look like: ignored.
    assert monitor.handle_event(FakeEvent(5, 0.0, 0.0)) is False
    assert monitor.handle_event(FakeEvent(6, 0.0, 0.0)) is False
    assert monitor.last_input_at is None
    assert triggered == []

    assert monitor.handle_event(FakeEvent(5, 1.5, 0.0)) is True
    assert monitor.last_input_at == 100.0
    assert monitor.last_input_kind == MOVE
    assert triggered == [100.0]

    now[0] = 101.5
    assert monitor.handle_event(FakeEvent(1)) is True  # click
    assert monitor.last_input_at == 101.5
    assert monitor.last_input_kind == CLICK

    now[0] = 102.0
    assert monitor.handle_event(FakeEvent(22, 0.0, -3.0)) is True  # scroll wheel
    assert monitor.last_input_kind == SCROLL

    now[0] = 103.0
    assert monitor.handle_event(GestureEvent()) is True  # pinch/rotate/swipe
    assert monitor.last_input_kind == GESTURE

    # Keyboard and non-pointer events never update the timer.
    for event in (FakeEvent(10), FakeEvent(11), FakeEvent(8)):
        assert monitor.handle_event(event) is False
    assert monitor.last_input_at == 103.0
    assert triggered == [100.0, 101.5, 102.0, 103.0]


def test_monitor_ignores_events_when_disabled():
    triggered = []
    monitor = InputGuardMonitor(
        InputGuardSettings(enabled=False), on_input=lambda: triggered.append(1)
    )
    assert monitor.handle_event(FakeEvent(1)) is False
    assert monitor.last_input_at is None
    assert triggered == []


def test_monitor_survives_bad_event_objects():
    monitor = InputGuardMonitor()
    assert monitor.handle_event(object()) is False
    assert monitor.last_input_at is None


def test_format_guard_status_variants():
    on = InputGuardSettings(timeout_ms=2000)
    assert format_guard_status(on) == "Guard: on (2s)"
    assert format_guard_status(on, active=True) == "Guard: active (2s)"
    assert format_guard_status(InputGuardSettings(timeout_ms=750)) == "Guard: on (0.75s)"
    assert format_guard_status(on, "permission missing") == (
        "⚠️ Guard: unavailable (permission missing)"
    )
    assert format_guard_status(InputGuardSettings(enabled=False)) == "Guard: off"


# --- monitor installation / failure fallback -------------------------------
class FakeNSEvent:
    def __init__(self, result=..., error=None):
        self.result = object() if result is ... else result
        self.error = error
        self.masks = []
        self.handler = None
        self.removed = []
        self.add_calls = 0

    def addGlobalMonitorForEventsMatchingMask_handler_(self, mask, handler):
        self.add_calls += 1
        if self.error is not None:
            raise self.error
        self.masks.append(mask)
        self.handler = handler
        return self.result

    def addLocalMonitorForEventsMatchingMask_handler_(self, mask, handler):
        self.local_handler = handler
        return handler

    def removeMonitor_(self, monitor):
        self.removed.append(monitor)


class FakeAppKit:
    NSEventMaskMouseMoved = 0x20
    NSEventMaskLeftMouseDown = 0x2
    NSEventMaskLeftMouseUp = 0x4
    NSEventMaskLeftMouseDragged = 0x40
    NSEventMaskRightMouseDown = 0x8
    NSEventMaskRightMouseUp = 0x10
    NSEventMaskRightMouseDragged = 0x80
    NSEventMaskOtherMouseDown = 0x2000000
    NSEventMaskOtherMouseUp = 0x4000000
    NSEventMaskOtherMouseDragged = 0x8000000
    NSEventMaskScrollWheel = 0x400000
    NSEventMaskMagnify = 0x40000000
    NSEventMaskRotate = 0x40000
    NSEventMaskSwipe = 0x80000000

    def __init__(self, nsevent):
        self.NSEvent = nsevent


def test_monitor_install_registers_pointer_mask_and_removes_on_close(monkeypatch):
    nsevent = FakeNSEvent()
    monkeypatch.setattr(input_guard, "_load_appkit", lambda: FakeAppKit(nsevent))
    triggered = []
    monitor = InputGuardMonitor(InputGuardSettings(), on_input=lambda: triggered.append(1))
    monitor.start()
    assert monitor.running and monitor.installed
    assert monitor.warning is None
    assert nsevent.add_calls == 1
    assert nsevent.masks[0] != 0
    # Pointer mask is requested; keyboard mask bits are not.
    assert nsevent.masks[0] & 0x2  # left mouse down
    assert not (nsevent.masks[0] & 0x400)  # keyDown
    nsevent.handler(FakeEvent(1))
    assert triggered == [1]
    local = FakeEvent(5, dx=0.01)
    assert nsevent.local_handler(local) is local
    assert triggered == [1, 1]
    # Starting again is idempotent; closing removes the installed monitor.
    monitor.start()
    assert nsevent.add_calls == 1
    monitor.close()
    assert not monitor.installed and not monitor.running
    assert len(nsevent.removed) == 2


def test_monitor_install_failure_warns_once_and_disables_the_guard(monkeypatch, caplog):
    nsevent = FakeNSEvent(result=None)
    monkeypatch.setattr(input_guard, "_load_appkit", lambda: FakeAppKit(nsevent))
    monitor = InputGuardMonitor(InputGuardSettings())
    with caplog.at_level(logging.WARNING, logger="nodi.input_guard"):
        monitor.start()
        monitor.start()
        monitor.configure(InputGuardSettings(timeout_ms=1000))
    assert monitor.running and not monitor.installed
    assert monitor.warning and "permission" in monitor.warning
    warnings = [r for r in caplog.records if "input guard unavailable" in r.message]
    assert len(warnings) == 1


def test_monitor_loader_exception_never_crashes(monkeypatch):
    def boom():
        raise RuntimeError("no AppKit today")

    monkeypatch.setattr(input_guard, "_load_appkit", boom)
    monitor = InputGuardMonitor(InputGuardSettings())
    monitor.start()
    assert not monitor.installed
    assert "no AppKit today" in (monitor.warning or "")
    monitor.close()


def test_monitor_configure_disable_and_reenable(monkeypatch):
    nsevent = FakeNSEvent()
    monkeypatch.setattr(input_guard, "_load_appkit", lambda: FakeAppKit(nsevent))
    monitor = InputGuardMonitor(InputGuardSettings())
    monitor.start()
    assert monitor.installed
    monitor.configure(InputGuardSettings(enabled=False, timeout_ms=500))
    assert not monitor.installed
    assert monitor.warning is None
    assert len(nsevent.removed) == 2
    monitor.configure(InputGuardSettings(enabled=True, timeout_ms=500))
    assert monitor.installed
    assert nsevent.add_calls == 2
    monitor.close()


def test_monitor_configure_when_started_disabled_installs_when_enabled(monkeypatch):
    nsevent = FakeNSEvent()
    monkeypatch.setattr(input_guard, "_load_appkit", lambda: FakeAppKit(nsevent))
    monitor = InputGuardMonitor(InputGuardSettings(enabled=False))
    monitor.start()
    assert monitor.running and not monitor.installed
    assert nsevent.add_calls == 0
    monitor.configure(InputGuardSettings(enabled=True))
    assert monitor.installed and nsevent.add_calls == 1
    monitor.close()


# --- controller state machine ----------------------------------------------
def test_external_input_stops_cursor_immediately_and_enters_guarded_state(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=500)
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.state == State.RUNNING
    assert guard.starts == 1
    pos = cursor.position()
    moves = len(cursor.moves)

    guard.trigger(sim.t)
    # The halt flag flips from the monitor callback before the next frame.
    ctrl._track(Pose(0.3, 0.0), sim.t + 0.01)
    assert cursor.position() == pos and len(cursor.moves) == moves

    result = sim.frame(Pose(0.3, 0.0))
    assert result.state == State.INPUT_GUARDED
    assert ctrl.state == State.INPUT_GUARDED
    assert ctrl.input_guarded is True
    assert ctrl.status == "Paused: other input"
    assert cursor.position() == pos and len(cursor.moves) == moves


def test_guard_timeout_resets_on_further_input_and_expires_after_last_input(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=500)
    sim.hold(0.0, 0.0, 0.3)
    guard.trigger(sim.t)
    sim.hold(0.1, 0.0, 0.4)  # 0.4 s after first input: still guarded
    assert ctrl.state == State.INPUT_GUARDED

    guard.trigger(sim.t)  # reset the timer at t0 + ~0.4 s
    sim.hold(0.1, 0.0, 0.4)  # 0.8 s after the first input, 0.4 s after reset
    assert ctrl.state == State.INPUT_GUARDED

    # Crossing the timeout from the last input releases the guard.
    sim.hold(0.1, 0.0, 0.2)
    assert ctrl.state == State.RUNNING


def test_guard_release_rebases_without_jump_and_continues_relative(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=300)
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()
    moves = len(cursor.moves)

    guard.trigger(sim.t)
    # Head turns far away while guarded: the cursor must not move.
    sim.hold(0.3, 0.05, 0.15)
    assert ctrl.state == State.INPUT_GUARDED
    assert cursor.position() == pos and len(cursor.moves) == moves

    released = None
    guard_limit = 0
    while ctrl.state == State.INPUT_GUARDED:
        released = sim.frame(Pose(0.3, 0.05))
        guard_limit += 1
        assert guard_limit < 100
    assert released is not None and released.state == State.RUNNING
    assert ctrl.state == State.RUNNING
    assert ctrl.status == "Running"
    # Rebased to the current cursor position, not the absolute yaw=0.3 target.
    assert released.target == pytest.approx(pos, abs=1.0)
    assert cursor.position() == pytest.approx(pos, abs=0.5)

    # Further head motion continues relative from there, not jumping to the mapping.
    sim.hold(0.35, 0.05, 1.0)
    moved = cursor.position()
    assert moved[0] > pos[0] + 20
    assert moved[0] < W - 1 - 50  # not the absolute right-edge target


def test_guard_clears_fine_mode_and_magnet_snap(make):
    ctrl, cursor, sim, guard = _guard_setup(
        make, timeout_ms=500, ax_provider=FixedProvider([NEAR_BUTTON])
    )
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.magnet.locked_target is not None

    guard.trigger(sim.t)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.INPUT_GUARDED
    assert ctrl.magnet.locked_target is None

    # Release and let it snap again, then enter fine mode and guard it.
    sim.hold(0.0, 0.0, 0.7)
    assert ctrl.state == State.RUNNING
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active
    guard.trigger(sim.t)
    result = sim.frame(Pose(0.1, 0.0))
    assert result.state == State.INPUT_GUARDED
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"
    assert ctrl.magnet.locked_target is None


def test_manual_pause_wins_and_is_not_cleared_by_other_input(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=300)
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.INPUT_GUARDED

    ctrl.request_pause()
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.PAUSED
    assert ctrl.status == "Paused"

    # Input while manually paused must not change the state or clear the pause.
    guard.trigger(sim.t)
    sim.hold(0.2, 0.0, 0.6)
    assert ctrl.state == State.PAUSED
    assert ctrl.status == "Paused"
    assert cursor.position() == pos

    ctrl.request_resume()
    result = sim.frame(Pose(0.2, 0.0))
    assert result.state == State.RUNNING
    assert result.target == pytest.approx(pos, abs=1.0)
    assert cursor.position() == pytest.approx(pos, abs=0.5)


def test_resume_while_guard_timer_is_active_waits_without_jump(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=400)
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    ctrl.request_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    guard.trigger(sim.t)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED

    ctrl.request_resume()  # guard timer is still running from the input above
    sim.frame(Pose(0.2, 0.0))
    assert ctrl.state == State.INPUT_GUARDED
    assert cursor.position() == pos

    while ctrl.state == State.INPUT_GUARDED:
        result = sim.frame(Pose(0.2, 0.0))
    assert result.state == State.RUNNING
    assert result.target == pytest.approx(pos, abs=1.0)
    assert cursor.position() == pytest.approx(pos, abs=0.5)


def test_dark_pause_wins_over_guard_and_resumes_after_guard_expires(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim, guard = _guard_setup(
        make, timeout_ms=300, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()
    assert ctrl.light_status == "Light: 100 lux"

    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.INPUT_GUARDED

    light.set_lux(10.0)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    assert cursor.position() == pos

    # Guard expires while it is still dark: keep dark pause and don't move.
    sim.hold(0.2, 0.0, 0.6)
    assert ctrl.state == State.DARK_PAUSED
    assert cursor.position() == pos

    light.set_lux(50.0)
    result = sim.frame(Pose(0.2, 0.0))
    assert result.state == State.RUNNING
    assert result.target == pytest.approx(pos, abs=1.0)
    assert cursor.position() == pytest.approx(pos, abs=0.5)


def test_guard_remains_active_when_light_recovers(make):
    light = FakeAmbientLight(10.0)
    ctrl, cursor, sim, guard = _guard_setup(
        make, timeout_ms=500, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    pos = cursor.position()

    guard.trigger(sim.t)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    light.set_lux(100.0)
    sim.frame(Pose(0.2, 0.0))
    assert ctrl.state == State.INPUT_GUARDED
    assert cursor.position() == pos

    while ctrl.state == State.INPUT_GUARDED:
        result = sim.frame(Pose(0.2, 0.0))
    assert result.state == State.RUNNING
    assert result.target == pytest.approx(pos, abs=1.0)


def test_face_loss_takes_priority_when_guard_expires(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=600)
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    guard.trigger(sim.t)
    sim.frame(Pose(0.2, 0.0))
    assert ctrl.state == State.INPUT_GUARDED
    sim.no_face(FACE_LOST_TIMEOUT + 0.1)
    assert ctrl.state in (State.INPUT_GUARDED, State.FACE_LOST)
    assert cursor.position() == pos

    # Let the guard timeout fully expire while the face is still gone.
    sim.no_face(0.3)
    assert ctrl.state == State.FACE_LOST
    assert cursor.position() == pos

    # When the face returns, it resumes from the held position without a jump.
    first = sim.frame(Pose(0.3, 0.1))
    assert first.state == State.RUNNING
    assert first.target == pytest.approx(pos, abs=1.0)
    assert cursor.position() == pytest.approx(pos, abs=0.5)


def test_calibration_and_recenter_are_not_interrupted_by_input(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=500)
    sim.hold(0.0, 0.0, 0.4)

    ctrl.request_recenter()
    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.RECENTERING
    assert ctrl.status.startswith("Recentering")

    # The guard timer expires while recentering; recenter finishes normally.
    sim.hold(0.1, 0.0, 1.4)
    assert ctrl.state == State.RUNNING

    # Full calibration also ignores input until it completes.
    ctrl.request_recalibrate()
    guard.trigger(sim.t)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.CALIBRATING
    sim.calibrate()
    assert ctrl.state == State.RUNNING


def test_reload_disables_enables_and_updates_timeout_live(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=500)
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.INPUT_GUARDED

    disabled = replace(
        ctrl.config, input_guard=InputGuardSettings(enabled=False, timeout_ms=500)
    )
    ctrl.request_reload(disabled, has_saved_calibration=True)
    result = sim.frame(Pose(0.1, 0.0))
    assert result.state == State.RUNNING
    assert result.target == pytest.approx(pos, abs=1.0)
    assert guard.configured[-1].enabled is False
    assert ctrl.input_guard_status == "Guard: off"

    # Re-enable with a shorter timeout via Reload config.
    enabled = replace(
        ctrl.config, input_guard=InputGuardSettings(enabled=True, timeout_ms=300)
    )
    ctrl.request_reload(enabled, has_saved_calibration=True)
    sim.frame(Pose(0.1, 0.0))
    assert guard.configured[-1] == InputGuardSettings(enabled=True, timeout_ms=300)

    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.INPUT_GUARDED
    sim.hold(0.1, 0.0, 0.2)
    assert ctrl.state == State.INPUT_GUARDED
    sim.hold(0.1, 0.0, 0.2)
    assert ctrl.state == State.RUNNING


def test_disabled_guard_never_pauses_or_installs(make):
    cfg = _fast_config(input_guard=InputGuardSettings(enabled=False))
    guard = FakeInputGuard(cfg.input_guard)
    ctrl, cursor, sim = make(cfg, has_saved=True, input_guard_monitor=guard)
    sim.hold(0.0, 0.0, 0.4)

    guard.trigger(sim.t)
    result = sim.frame(Pose(0.1, 0.0))
    assert result.state == State.RUNNING
    assert guard.starts == 0
    assert ctrl.input_guard_status == "Guard: off"
    assert cursor.position()[0] > CENTER[0] + 20


def test_guard_warning_disables_guard_and_is_visible(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=500)
    guard.warning = "permission missing"
    sim.hold(0.0, 0.0, 0.4)
    guard.last_input_at = sim.t
    result = sim.frame(Pose(0.1, 0.0))
    assert result.state == State.RUNNING
    assert ctrl.input_guard_status == "⚠️ Guard: unavailable (permission missing)"


def test_stop_closes_the_input_guard_monitor(make):
    ctrl, cursor, sim, guard = _guard_setup(make)
    sim.hold(0.0, 0.0, 0.3)
    ctrl.stop()
    assert guard.closed
    assert not guard.running


def test_ipc_status_and_menu_show_input_guard(make, tmp_path):
    from nodi.app import NodiApp

    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=2000)
    sim.hold(0.0, 0.0, 0.4)
    status = dispatch_command(ctrl, "status")
    assert "Guard: on (2s)" in status
    assert "input_guarded" not in status

    class Loop:
        stopped = False

    app = NodiApp(ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True))
    assert app._guard_status_item.title == "Guard: on (2s)"
    app._first_tick = False
    app._tick(None)
    assert app.state_key == "running"
    assert app._status_item.title == "Running"
    # Existing status rows remain intact.
    assert app._cal_status_item.title == "Calibration: saved"
    assert app._light_status_item.title.startswith("Light:")
    assert app._fine_status_item.title == "Fine: off"

    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    app._tick(None)
    assert app.state_key == "input_guarded"
    assert app._status_item.title == "Paused: other input"
    assert app._guard_status_item.title == "Guard: active (2s)"
    status = dispatch_command(ctrl, "status")
    assert "input_guarded" in status
    assert "Guard: active (2s)" in status


def test_cli_no_input_guard_and_overrides(tmp_path, monkeypatch):
    from nodi import cli
    from nodi.cli import build_parser

    p = build_parser()
    assert p.parse_args([]).no_input_guard is False
    assert p.parse_args(["--no-input-guard"]).no_input_guard is True
    o = cli.overrides_from_args(p.parse_args(["--no-input-guard"]))
    assert o.input_guard_enabled is False
    assert Overrides().apply(Config()).input_guard.enabled is True

    created = []

    def fake_run_console(loop, controller, args):
        created.append(controller)
        return 0

    monkeypatch.setattr(cli, "_run_console", fake_run_console)
    monkeypatch.setattr(cli, "QuartzCursor", lambda: VirtualCursor(SCREEN))
    cfg_path = tmp_path / "config.json"

    assert cli.main(["--no-menubar", "--no-input-guard", "--config", str(cfg_path)]) == 0
    assert created[-1].config.input_guard.enabled is False
    assert created[-1].input_guard_status == "Guard: off"

    assert cli.main(["--no-menubar", "--config", str(cfg_path)]) == 0
    assert created[-1].config.input_guard.enabled is True
    assert created[-1].config.input_guard.timeout_ms == 2000.0
    assert created[-1].input_guard_status == "Guard: on (2s)"


def test_runtime_guard_toggle_and_ipc(make):
    ctrl, cursor, sim, guard = _guard_setup(make)
    sim.hold(0.0, 0.0, 0.3)
    assert ctrl.input_guard_status == "Guard: on (2s)"

    ctrl.request_set_input_guard(False)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is False
    assert guard.settings.enabled is False
    assert guard.configured[-1].enabled is False
    assert ctrl.input_guard_status == "Guard: off"
    # While disabled, pointer input must not pause cursor control.
    guard.trigger(sim.t)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    # The real monitor ignores input while disabled; clear the fake's timestamp.
    guard.last_input_at = None

    ctrl.request_set_input_guard(True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is True
    assert ctrl.input_guard_status == "Guard: on (2s)"

    guard.trigger(sim.t)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.INPUT_GUARDED

    # Disabling the guard while guarded resumes immediately on the next frame.
    ctrl.request_set_input_guard(False)
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.RUNNING
    assert ctrl.cursor_enabled

    assert dispatch_command(ctrl, "toggle-guard") == "ok: toggled input guard"
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.config.input_guard.enabled is True
    assert dispatch_command(ctrl, "guard-off") == "ok: input guard disabled"
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.config.input_guard.enabled is False
    assert "Guard: off" in dispatch_command(ctrl, "status")
    assert dispatch_command(ctrl, "guard-on") == "ok: input guard enabled"
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.config.input_guard.enabled is True
    assert ctrl.input_guard_status == "Guard: on (2s)"


# --- excluded devices -------------------------------------------------------
CORNIX_DEVICE = HIDDeviceInfo(name="Cornix", vendor_id=0xE118, product_id=1)
TRACKPAD_DEVICE = HIDDeviceInfo(
    name="Apple Internal Keyboard / Trackpad", vendor_id=0x05AC, product_id=0x0251
)


class DeviceEvent(FakeEvent):
    def __init__(self, event_type, device=None, dx=0.0, dy=0.0):
        super().__init__(event_type, dx, dy)
        self.device = device


def _device_monitor(devices, *, excluded):
    calls = []
    resolved = []

    def resolver(event):
        resolved.append(event)
        return getattr(event, "device", None)

    monitor = InputGuardMonitor(
        InputGuardSettings(
            timeout_ms=500,
            excluded_devices=tuple(excluded),
        ),
        on_input=lambda: calls.append("input"),
        device_resolver=resolver,
    )
    return monitor, calls, resolved, devices


def test_monitor_ignores_events_from_excluded_devices_and_counts_others():
    monitor, calls, resolved, _ = _device_monitor(
        None,
        excluded=(
            ExcludedDevice(name="Cornix", vendor_id=0xE118, product_id=1),
        ),
    )
    # Click, move and scroll from Cornix are all ignored.
    assert monitor.handle_event(DeviceEvent(1, CORNIX_DEVICE)) is False
    assert monitor.handle_event(DeviceEvent(5, CORNIX_DEVICE, 1.5, 0.0)) is False
    assert monitor.handle_event(DeviceEvent(22, CORNIX_DEVICE, 0.0, -3.0)) is False
    assert monitor.handle_event(DeviceEvent(30, CORNIX_DEVICE)) is False
    assert monitor.last_input_at is None
    assert calls == []
    # Only pointer events are resolved (keyboard events don't even ask the resolver).
    assert len(resolved) == 4
    assert monitor.handle_event(FakeEvent(10)) is False
    assert len(resolved) == 4

    # Trackpad events still trigger the guard.
    assert monitor.handle_event(DeviceEvent(1, TRACKPAD_DEVICE)) is True
    assert monitor.last_input_kind == CLICK
    assert len(calls) == 1
    assert monitor.handle_event(DeviceEvent(5, TRACKPAD_DEVICE, 1.0, 0.0)) is True
    assert monitor.last_input_kind == MOVE
    assert len(calls) == 2

    # Unknown / unresolved devices behave as before (no exclusion).
    assert monitor.handle_event(DeviceEvent(1, None)) is True
    assert monitor.handle_event(FakeEvent(1)) is True
    assert len(calls) == 4

    # Zero-delta move/drag are still ignored regardless of device.
    assert monitor.handle_event(DeviceEvent(5, TRACKPAD_DEVICE, 0.0, 0.0)) is False


def test_monitor_exclusions_update_live_and_resolver_failure_is_safe():
    state = {"raise": False}

    def resolver(event):
        if state["raise"]:
            raise RuntimeError("resolver exploded")
        return getattr(event, "device", None)

    monitor = InputGuardMonitor(
        InputGuardSettings(timeout_ms=500),
        on_input=lambda: None,
        device_resolver=resolver,
    )
    event = DeviceEvent(1, CORNIX_DEVICE)
    assert monitor.handle_event(event) is True
    monitor.configure(
        InputGuardSettings(
            timeout_ms=500,
            excluded_devices=(ExcludedDevice(name="corn"),),
        )
    )
    assert monitor.handle_event(event) is False
    assert monitor.last_input_kind == CLICK  # unchanged from the previous counted event
    # A resolver failure must not crash or suppress input (treated as unknown device).
    state["raise"] = True
    assert monitor.handle_event(event) is True
    state["raise"] = False
    monitor.configure(
        InputGuardSettings(
            timeout_ms=500,
            excluded_devices=(ExcludedDevice(vendor_id=0xE118, product_id=1),),
        )
    )
    assert monitor.handle_event(event) is False
    # Disabled monitor returns False without resolving.
    calls = []
    monitor.configure(
        InputGuardSettings(
            enabled=False,
            excluded_devices=(ExcludedDevice(name="Cornix"),),
        )
    )
    assert monitor.handle_event(event) is False
    assert calls == []


def test_monitor_accepts_callable_resolver_and_default_resolver_lazily(monkeypatch):
    seen = []

    def resolver(event):
        seen.append(event)
        return CORNIX_DEVICE

    monitor = InputGuardMonitor(
        InputGuardSettings(excluded_devices=(ExcludedDevice(name="Cornix"),)),
        device_resolver=resolver,
    )
    assert monitor.handle_event(FakeEvent(1)) is False
    assert len(seen) == 1

    # When no resolver is injected, the IOKit resolver is created lazily only when
    # exclusions exist; an unavailable resolver simply means "not excluded".
    class BrokenResolver:
        def device_for_event(self, _event):
            return None

    created = []

    def factory():
        created.append(1)
        return BrokenResolver()

    monkeypatch.setattr(input_guard, "IOKitEventDeviceResolver", factory)
    no_exclusions = InputGuardMonitor(InputGuardSettings())
    assert no_exclusions.handle_event(FakeEvent(1)) is True
    assert created == []
    with_exclusions = InputGuardMonitor(
        InputGuardSettings(excluded_devices=(ExcludedDevice(name="Cornix"),))
    )
    assert with_exclusions.handle_event(FakeEvent(1)) is True
    assert len(created) == 1
    assert with_exclusions.handle_event(FakeEvent(1)) is True
    assert len(created) == 1


def test_controller_guard_exclusions_update_live_and_reload(make):
    cornix = ExcludedDevice(name="Cornix", vendor_id=0xE118, product_id=1)
    cfg = _fast_config(
        input_guard=InputGuardSettings(enabled=True, timeout_ms=2000)
    )
    guard = FakeInputGuard(cfg.input_guard)
    ctrl, _cursor, sim = make(cfg, has_saved=True, input_guard_monitor=guard)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is True
    # Runtime guard toggle off should be preserved by a live exclusion update.
    ctrl.request_set_input_guard(False)
    sim.frame(Pose(0.0, 0.0))
    ctrl.request_set_guard_exclusions((cornix,))
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.excluded_devices == (cornix,)
    assert ctrl.config.input_guard.enabled is False
    assert guard.settings.excluded_devices == (cornix,)
    assert guard.settings.enabled is False
    assert guard.configured[-1].excluded_devices == (cornix,)

    # Reload config picks up changed exclusions from the file/config.
    reloaded = replace(
        ctrl.config,
        input_guard=InputGuardSettings(
            enabled=True,
            timeout_ms=1200,
            excluded_devices=(ExcludedDevice(name="Cornix"),),
        ),
    )
    ctrl.request_reload(reloaded, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert guard.settings.excluded_devices == (ExcludedDevice(name="Cornix"),)
    assert guard.settings.timeout_ms == 1200
    assert ctrl.config.input_guard.enabled is True


def test_app_save_guard_exclusions_persists_and_applies_live(tmp_path, make):
    import json

    from nodi.app import NodiApp
    from nodi.config import load_config_state

    cornix = ExcludedDevice(name="Cornix", vendor_id=0xE118, product_id=1)
    guard = FakeInputGuard()
    ctrl, _cursor, sim = make(has_saved=True, input_guard_monitor=guard)
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "gain_x": 1.3,
                "note": "mine",
                "input_guard": {
                    "enabled": True,
                    "timeout_ms": 1500,
                    "keep_me": "yes",
                },
            }
        )
    )

    class Loop:
        stopped = False

    app = NodiApp(ctrl, Loop(), path, lambda: load_config_state(path))
    trimmed_cornix = ExcludedDevice(
        name="  Cornix  ", vendor_id=0xE118, product_id=1
    )
    assert app._save_guard_exclusions((trimmed_cornix,)) is None
    data = json.loads(path.read_text())
    assert data["gain_x"] == 1.3 and data["note"] == "mine"
    assert data["input_guard"] == {
        "enabled": True,
        "timeout_ms": 1500,
        "keep_me": "yes",
        "excluded_devices": [{"name": "Cornix", "vendor_id": 57624, "product_id": 1}],
    }
    assert ctrl.config.input_guard.excluded_devices == (cornix,)
    assert guard.settings.excluded_devices == (cornix,)
    assert guard.settings.enabled is True
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.excluded_devices == (cornix,)

    # Reload config reads the saved file.
    app._on_reload(None)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.gain_x == 1.3
    assert ctrl.config.input_guard.excluded_devices == (cornix,)
    assert ctrl.config.input_guard.timeout_ms == 1500.0

    # Broken config is reported without being overwritten or changing live state.
    path.write_text("{ not json")
    error = app._save_guard_exclusions((ExcludedDevice(name="Trackpad"),))
    assert error and "保存できませんでした" in error
    assert path.read_text() == "{ not json"
    assert ctrl.config.input_guard.excluded_devices == (cornix,)
    assert guard.settings.excluded_devices == (cornix,)


def test_screenshot_and_button_hold_outlast_timer_and_rebase(make):
    ctrl, cursor, sim, guard = _guard_setup(make, timeout_ms=100)
    sim.hold(0, 0, 0.3)
    guard.system_input_active = lambda: True
    guard.trigger(sim.t)
    cursor.set_position(320, 240)
    sim.hold(0.2, 0.05, 3)
    assert ctrl.state == State.INPUT_GUARDED
    assert cursor.position() == (320, 240)
    guard.system_input_active = lambda: False
    sim.frame(Pose(0.2, 0.05))
    assert ctrl.state == State.RUNNING
    assert cursor.position() == pytest.approx((320, 240))


def test_capture_selector_toolbar_and_lingering_background():
    from nodi.input_guard import is_capture_overlay

    def active(pid, name, layer):
        return is_capture_overlay(
            {"kCGWindowOwnerPID": pid, "kCGWindowOwnerName": name, "kCGWindowLayer": layer},
            {42},
        )

    assert active(10, "screencapture", 1498)
    assert active(42, "Screenshot", 1499)
    assert not active(42, "Screenshot", 24)
    assert not active(9, "Other", 1498)


def test_physical_button_poll_respects_device_exclusions(monkeypatch):
    import sys
    from types import SimpleNamespace

    quartz = pytest.importorskip("Quartz")
    no_apps = SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda _: [])
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSRunningApplication=no_apps))
    monkeypatch.setattr(quartz, "CGEventSourceButtonState", lambda state, b: state == 1 and b == 0)
    guard = InputGuardMonitor()
    assert guard.system_input_active()
    guard.configure(InputGuardSettings(excluded_devices=(ExcludedDevice(
        vendor_id=CORNIX_DEVICE.vendor_id, product_id=CORNIX_DEVICE.product_id,
    ),)))
    guard._device_resolver = lambda e: CORNIX_DEVICE
    assert not guard.handle_event(FakeEvent(1))
    assert not guard.system_input_active()
    assert not guard.handle_event(FakeEvent(2))
    assert guard.system_input_active()


def test_external_drag_quartz_receiver(make, monkeypatch):
    """Run the real event builder with an isolated sink, never post to the desktop."""
    q = pytest.importorskip("Quartz")
    from nodi.clicker import SELF_GENERATED_EVENT_USER_DATA, ClickEmitter

    held = set()
    monkeypatch.setattr(q, "CGEventSourceSecondsSinceLastEventType", lambda *_: 100)
    received = []
    monkeypatch.setattr(q, "CGEventSourceButtonState", lambda state, b: state == 1 and b in held)
    monkeypatch.setattr(q, "CGEventPost", lambda tap, event: received.append((tap, event)))
    settings = InputGuardSettings(
        excluded_devices=(ExcludedDevice(name="Cornix"),), external_drag=True,
    )
    guard = InputGuardMonitor(settings, device_resolver=lambda event: event.device)
    monkeypatch.setattr(guard, "start", lambda: None)
    cfg = _fast_config(input_guard=settings)
    ctrl, cursor, sim = make(
        replace(cfg, click_output=replace(cfg.click_output, enabled=False)),
        has_saved=True, input_guard_monitor=guard,
        click_emitter=ClickEmitter(quartz=q, trusted_checker=lambda: True),
    )
    sim.frame(Pose(0, 0))
    cursor.moves.clear()
    held.add(0)
    guard.handle_event(DeviceEvent(1, CORNIX_DEVICE))
    held.clear()
    guard.handle_event(DeviceEvent(2, CORNIX_DEVICE))
    assert received == []  # A tap is already complete, with no synthetic pair.
    held.add(0)
    guard.handle_event(DeviceEvent(1, CORNIX_DEVICE))
    sim.frame(Pose(0.12, 0))
    assert [q.CGEventGetType(event) for _, event in received] == [q.kCGEventLeftMouseDragged]
    assert not cursor.moves
    tap, event = received[0]
    appkit = pytest.importorskip("AppKit")
    motion = appkit.NSEvent.eventWithCGEvent_(event)
    assert motion.type() == appkit.NSEventTypeLeftMouseDragged
    assert input_guard.is_self_generated(motion)
    assert not guard.handle_event(motion)
    assert guard.external_drag_active()
    assert tap == q.kCGSessionEventTap
    assert q.CGEventGetIntegerValueField(event, q.kCGEventSourceUserData) == (
        SELF_GENERATED_EVENT_USER_DATA
    )
    held.clear()
    guard.handle_event(DeviceEvent(2, CORNIX_DEVICE))
    sim.frame(Pose(0.16, 0))
    assert cursor.moves and len(received) == 1
    held.add(0)
    guard.handle_event(DeviceEvent(1, CORNIX_DEVICE))
    ctrl.suspend_display()
    ctrl.resume_display()
    sim.frame(Pose(0.22, 0))
    assert not guard.external_drag_active()
    assert ctrl.state == State.INPUT_GUARDED
    assert len(received) == 1  # Never release a button owned by the device.


def test_external_drag_requires_matched_down_and_live_hold(monkeypatch):
    q = pytest.importorskip("Quartz")
    held = {0}
    now = [0.0]
    monkeypatch.setattr(q, "CGEventSourceButtonState", lambda state, b: state == 1 and b in held)
    settings = InputGuardSettings(external_drag=True, excluded_devices=(ExcludedDevice(
        vendor_id=CORNIX_DEVICE.vendor_id, product_id=CORNIX_DEVICE.product_id,
    ),))
    guard = InputGuardMonitor(
        settings, clock=lambda: now[0], device_resolver=lambda event: event.device
    )
    down = DeviceEvent(1, CORNIX_DEVICE)
    assert guard.reserves_left_down(down)
    assert not guard.reserves_left_down(DeviceEvent(1, TRACKPAD_DEVICE))
    for device in (None, TRACKPAD_DEVICE, HIDDeviceInfo(name="Karabiner VirtualHIDPointing")):
        assert guard.handle_event(DeviceEvent(1, device))
        assert not guard.external_drag_active()
    assert not guard.handle_event(DeviceEvent(6, CORNIX_DEVICE, dx=1))
    assert not guard.external_drag_active()
    guard.handle_event(down)
    assert guard.external_drag_active()
    held.clear()  # Disconnect or a lost up.
    assert not guard.external_drag_active()
    held.add(0)
    assert guard.system_input_active()
    guard.handle_event(down)
    guard.handle_event(DeviceEvent(5, TRACKPAD_DEVICE, dx=2))
    assert not guard.external_drag_active()
    guard.handle_event(down)
    now[0] += 121
    assert not guard.external_drag_active()
    assert guard.system_input_active()
    guard.handle_event(down)
    guard.configure(replace(settings, external_drag=False))
    guard.handle_event(down)
    assert not guard.external_drag_active()


def test_cursor_posts_tagged_motion_without_suppressing_physical_input(monkeypatch):
    q = pytest.importorskip("Quartz")
    appkit = pytest.importorskip("AppKit")
    from nodi.cursor import QuartzCursor

    posted = []
    monkeypatch.setattr(q, "CGPreflightPostEventAccess", lambda: True)
    monkeypatch.setattr(q, "CGSetLocalEventsSuppressionInterval", lambda interval: None)
    monkeypatch.setattr(q, "CGEventPost", lambda tap, event: posted.append((tap, event)))
    monkeypatch.setattr(q, "CGWarpMouseCursorPosition", lambda pt: pytest.fail("unexpected warp"))
    cursor = QuartzCursor()
    monkeypatch.setattr(cursor, "screen", lambda: SCREEN)
    cursor.move_to(-5, SCREEN.height + 3)
    [(tap, event)] = posted
    assert tap == q.kCGSessionEventTap
    assert q.CGEventGetType(event) == q.kCGEventMouseMoved
    assert tuple(q.CGEventGetLocation(event)) == (0, SCREEN.height - 1)
    assert q.CGEventSourceGetLocalEventsSuppressionInterval(cursor._source) == 0
    guard = InputGuardMonitor()
    q.CGEventSetIntegerValueField(event, q.kCGMouseEventDeltaX, 7)
    motion = appkit.NSEvent.eventWithCGEvent_(event)
    assert input_guard.is_self_generated(motion)
    assert not guard.handle_event(motion)
    assert guard.last_input_at is None
    assert guard.handle_event(FakeEvent(5, dx=7))


@pytest.mark.parametrize("allowed", [False, True])
def test_cursor_warps_if_posting_denied_or_event_creation_fails(monkeypatch, allowed):
    q = pytest.importorskip("Quartz")
    from nodi.cursor import QuartzCursor

    warps = []
    monkeypatch.setattr(q, "CGPreflightPostEventAccess", lambda: allowed)
    monkeypatch.setattr(q, "CGSetLocalEventsSuppressionInterval", lambda interval: None)
    monkeypatch.setattr(q, "CGEventPost", lambda *args: pytest.fail("unexpected post"))
    monkeypatch.setattr(q, "CGWarpMouseCursorPosition", lambda pt: warps.append(pt) or 0)
    monkeypatch.setattr(q, "CGEventCreateMouseEvent", lambda *args: None)
    cursor = QuartzCursor()
    assert (cursor._source is not None) == allowed
    monkeypatch.setattr(cursor, "screen", lambda: SCREEN)
    cursor.move_to(42, -5)
    assert warps == [(42, 0)]


@pytest.mark.parametrize("kind", [1, 2, 3, 4, 5, 6, 7, 22, 25, 26, 27])
def test_physical_timer_without_appkit(make, monkeypatch, kind):
    q = pytest.importorskip("Quartz")
    times = {10: 100, 11: 100}  # Even recent typing must not stop head control.

    def age(state, event_type):
        assert state == q.kCGEventSourceStateHIDSystemState
        return sim.t - times.get(event_type, 0)

    monkeypatch.setattr(q, "CGEventSourceSecondsSinceLastEventType", age)
    guard = InputGuardMonitor(clock=lambda: sim.t)
    monkeypatch.setattr(guard, "start", lambda: None)
    monkeypatch.setattr(guard, "system_input_active", lambda: False)
    guard._fail("unavailable")
    ctrl, cursor, sim = make(_fast_config(), has_saved=True, input_guard_monitor=guard)
    sim.frame(Pose(0, 0))
    assert ctrl.state == State.RUNNING
    cursor.moves.clear()
    for i in range(5):
        times[kind] = sim.t
        cursor.set_position(200 + i, 250)
        sim.hold(0.2, 0, 1.95)
        assert ctrl.state == State.INPUT_GUARDED
        assert not cursor.moves
    sim.t = times[kind] + 1.999
    assert guard.recent_physical_input()
    sim.t = times[kind] + 2.001
    assert not guard.recent_physical_input()
    sim.frame(Pose(0.2, 0))
    assert ctrl.state == State.RUNNING
    assert not cursor.moves
    assert cursor.position() == (204, 250)
    sim.frame(Pose(0.23, 0))
    assert cursor.moves


def test_input_arriving_between_mapping_and_post_cancels_output(make, monkeypatch):
    ctrl, cursor, sim, guard = _guard_setup(make)
    sim.frame(Pose(0, 0))
    cursor.moves.clear()
    checks = iter([False, True])
    guard.recent_physical_input = lambda: next(checks)
    sim.frame(Pose(0.2, 0))
    assert not cursor.moves
    guard.recent_physical_input = lambda: False
    cursor.set_position(410, 255)
    sim.frame(Pose(0.2, 0))
    assert not cursor.moves
    assert cursor.position() == (410, 255)


def test_hid_exclusion_does_not_mask_new_input_or_other_devices(monkeypatch):
    q = pytest.importorskip("Quartz")
    now = [100.0]
    times = {1: 99.999}
    monkeypatch.setattr(
        q, "CGEventSourceSecondsSinceLastEventType", lambda _, k: now[0] - times.get(k, 0)
    )
    guard = InputGuardMonitor(
        InputGuardSettings(excluded_devices=(ExcludedDevice(name="Cornix"),)),
        clock=lambda: now[0], device_resolver=lambda event: event.device,
    )
    assert not guard.handle_event(DeviceEvent(1, CORNIX_DEVICE))
    assert not guard.recent_physical_input()
    now[0] += 0.01
    times[5] = now[0]
    assert guard.recent_physical_input()
    times.clear()
    times[1] = now[0]
    assert guard.recent_physical_input()
    for device in (TRACKPAD_DEVICE, HIDDeviceInfo(name="USB Mouse"), None,
                   HIDDeviceInfo(name="Bluetooth Mouse"), TRACKPAD_DEVICE):
        assert guard.handle_event(DeviceEvent(5, device, dx=0.001))
        assert guard.recent_physical_input()


def test_disconnected_excluded_button_does_not_hide_a_new_hold(monkeypatch):
    q = pytest.importorskip("Quartz")
    held = {0}
    monkeypatch.setattr(q, "CGEventSourceButtonState", lambda _, b: b in held)
    guard = InputGuardMonitor(
        InputGuardSettings(excluded_devices=(ExcludedDevice(name="Cornix"),)),
        device_resolver=lambda event: event.device,
    )
    assert not guard.handle_event(DeviceEvent(1, CORNIX_DEVICE))
    assert not guard.system_input_active()
    held.clear()  # Unplugged before the up was delivered.
    assert not guard.system_input_active()
    for button in range(5):
        held.add(button)
        assert guard.system_input_active()
        held.clear()
        assert not guard.system_input_active()


def test_hid_poll_survives_monitor_failure_and_recovery(monkeypatch):
    q = pytest.importorskip("Quartz")
    ns = FakeNSEvent(result=None)
    monkeypatch.setattr(input_guard, "_load_appkit", lambda: FakeAppKit(ns))
    ages = {5: 0.01}
    monkeypatch.setattr(q, "CGEventSourceSecondsSinceLastEventType", lambda _, k: ages.get(k, 10))
    guard = InputGuardMonitor()
    guard.start()
    assert guard.warning and guard.recent_physical_input()
    ns.result = object()
    guard.configure(guard.settings)
    assert guard.installed and not guard.warning
    ages.clear()
    assert not guard.recent_physical_input()
    ns.handler(FakeEvent(22))
    assert guard.recent_physical_input()
    guard.close()
