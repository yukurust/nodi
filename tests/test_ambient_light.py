"""Ambient light sensor (ALS) and dark pause: hysteresis, cursor safety, config, CLI."""

import logging
import sys
import time
from dataclasses import replace

import pytest

from conftest import SCREEN
from nodi import ambient_light, cli
from nodi.ambient_light import (
    AmbientLightError,
    AmbientLightMonitor,
    AmbientLightSettings,
    IOKitLuxReader,
    LightSample,
)
from nodi.config import Config, OneEuroConfig, write_config
from nodi.controller import FACE_LOST_TIMEOUT, State
from nodi.cornix import CornixSettings
from nodi.ipc import dispatch_command
from nodi.magnet import TargetElement
from nodi.mapping import Calibration
from nodi.pose import Pose

W, H = SCREEN.width, SCREEN.height
CENTER = ((W - 1) / 2, (H - 1) / 2)
YAW_0_3_X = 0.5 * (W - 1) + (0.3 / 0.35) / 2 * (W - 1)


def _fast_config(**kwargs):
    base = dict(
        gain_x=1.0,
        gain_y=1.0,
        one_euro=OneEuroConfig(min_cutoff=100.0, beta=0.0),
        calibration=Calibration(),
        cornix=CornixSettings(enabled=True),
    )
    base.update(kwargs)
    return Config(**base)


class FakeAmbientLight:
    """Injectable in-memory light source for Controller tests (no thread, no IOKit)."""

    def __init__(self, lux=None, *, available=None, warning=None):
        self._lux = lux
        self._available = (lux is not None) if available is None else available
        self._warning = warning
        self.running = False
        self.closed = False
        self.configured = []

    def set_lux(self, lux):
        self._lux = lux
        self._available = True
        self._warning = None

    def set_unavailable(self, warning="sensor not found"):
        self._available = False
        self._warning = warning

    def snapshot(self):
        return LightSample(self._lux, self._available)

    @property
    def warning(self):
        return self._warning

    def start(self):
        self.running = True

    def configure(self, settings):
        self.configured.append(settings)
        if not settings.enabled:
            self._lux = None
            self._available = False
            self._warning = None

    def close(self):
        self.closed = True
        self.running = False


class FixedProvider:
    def __init__(self, elements):
        self.elements = list(elements)
        self.calls = 0

    def query(self, x, y, radius_px, screen, *, extra_point=None):
        self.calls += 1
        return list(self.elements)


class ScriptedReader:
    def __init__(self, value=100.0):
        self.value = value
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


# --- dark pause / hysteresis / cursor safety ---------------------------------


def test_dark_pause_stops_cursor_and_light_recovery_reanchors_without_jump(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    pos = cursor.position()
    moves = len(cursor.moves)

    light.set_lux(10.0)
    result = sim.frame(Pose(0.0, 0.0))
    assert result.state == State.DARK_PAUSED
    assert ctrl.state == State.DARK_PAUSED
    assert ctrl.dark_paused is True
    assert ctrl.status == "Paused: too dark (10 lux)"
    assert ctrl.light_status == "Light: 10 lux (too dark)"

    sim.hold(0.25, 0.05, 1.0)
    assert cursor.position() == pos
    assert len(cursor.moves) == moves

    light.set_lux(45.0)
    result = sim.frame(Pose(0.25, 0.05))
    assert result.state == State.RUNNING
    assert ctrl.state == State.RUNNING
    assert ctrl.dark_paused is False
    assert cursor.position() == pytest.approx(pos, abs=0.5)

    sim.hold(0.3, 0.05, 1.0)
    assert cursor.position()[0] > pos[0] + 20
    # Rebased from the resume position, not the absolute mapping of yaw=0.3.
    assert cursor.position()[0] < YAW_0_3_X - 50


def test_dark_pause_hysteresis_between_min_and_resume_lux(make):
    light = FakeAmbientLight(29.9)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    for lux in (30.0, 35.0, 44.9):
        light.set_lux(lux)
        sim.frame(Pose(0.0, 0.0))
        assert ctrl.state == State.DARK_PAUSED
        assert "resumes at 45" in ctrl.light_status

    light.set_lux(45.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING

    # Exactly min_lux is not dark; just below it triggers dark pause.
    light.set_lux(30.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    light.set_lux(29.5)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED


def test_before_first_sample_runs_normally_then_first_dark_sample_pauses(make):
    light = FakeAmbientLight()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    assert ctrl.light_status == "Light: starting…"
    sim.hold(0.0, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    assert cursor.moves
    pos = cursor.position()

    light.set_lux(12.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    assert cursor.position() == pos


def test_first_bright_sample_keeps_running(make):
    light = FakeAmbientLight()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.3)
    light.set_lux(100.0)
    sim.hold(0.1, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    assert ctrl.light_status == "Light: 100 lux"
    assert cursor.position()[0] > CENTER[0] + 20


def test_dark_pause_clears_fine_mode_and_ignores_new_fine_requests(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active

    light.set_lux(10.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"

    pos = cursor.position()
    moves = len(cursor.moves)
    ctrl.request_fine_mode_on()
    sim.hold(0.1, 0.0, 0.5)
    assert ctrl.state == State.DARK_PAUSED
    assert not ctrl.fine_active
    assert cursor.position() == pos
    assert len(cursor.moves) == moves

    light.set_lux(50.0)
    sim.hold(0.1, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"


def test_dark_pause_clears_cornix_fine_and_resets_hold(make):
    light = FakeAmbientLight(100.0)

    class FakeCornix:
        def __init__(self):
            self.pressed = True
            self.fine_due = True
            self.fine_eligible = True
            self.running = True

        def set_fine_eligible(self, eligible):
            self.fine_eligible = bool(eligible)
            if not self.fine_eligible:
                self.fine_due = False

        def start(self):
            self.running = True

        def configure(self, settings):
            pass

        def close(self):
            self.running = False

        def status_label(self):
            return "Cornix: on"

    cornix = FakeCornix()
    ctrl, cursor, sim = make(
        _fast_config(),
        has_saved=True,
        ambient_light_monitor=light,
        cornix_monitor=cornix,
    )
    sim.hold(0.0, 0.0, 0.3)
    cornix.fine_due = True
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active

    light.set_lux(10.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert cornix.fine_eligible is False
    assert cornix.fine_due is False

    light.set_lux(50.0)
    first = sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    assert first.fine is False
    assert not ctrl.fine_active
    assert cornix.fine_eligible is True
    cornix.fine_due = True
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active


def test_dark_pause_disables_magnet_and_resets_lock(make):
    button = TargetElement(508.0, 280.0, 40.0, 24.0, role="AXButton", key="near")
    provider = FixedProvider([button])
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(),
        has_saved=True,
        ambient_light_monitor=light,
        ax_provider=provider,
    )
    sim.hold(0.0, 0.0, 0.5)
    assert ctrl.magnet.locked_target is not None
    pos = cursor.position()

    light.set_lux(10.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    assert ctrl.magnet.locked_target is None
    assert ctrl.magnet_status.startswith("Magnet: on")
    assert "snapped" not in ctrl.magnet_status

    calls = provider.calls
    moves = len(cursor.moves)
    sim.hold(0.0, 0.0, 0.5)
    assert cursor.position() == pos
    assert len(cursor.moves) == moves
    assert provider.calls == calls

    # After recovery the magnet works again (fine/magnet state was not left behind).
    light.set_lux(100.0)
    sim.hold(0.0, 0.0, 0.6)
    assert ctrl.state == State.RUNNING
    assert ctrl.magnet.locked_target is not None


# --- manual pause interaction ------------------------------------------------


def test_manual_pause_wins_and_dark_pause_applies_after_manual_resume(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)

    ctrl.request_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED

    for lux in (10.0, 100.0, 10.0):
        light.set_lux(lux)
        sim.frame(Pose(0.0, 0.0))
        assert ctrl.state == State.PAUSED

    # Manual resume while still dark hands over to dark pause.
    ctrl.request_resume()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    light.set_lux(100.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING


def test_manual_pause_during_dark_pause_transitions_cleanly(make):
    light = FakeAmbientLight(10.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    # Pressing pause during dark pause switches to a manual pause.
    ctrl.request_toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED

    # Light recovery does not resume a manual pause.
    light.set_lux(100.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED

    # Toggling pause again resumes because the light is now sufficient.
    ctrl.request_toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING

    # Dark again; manual pause + manual resume while still dark returns to dark pause.
    light.set_lux(10.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    ctrl.request_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    ctrl.request_resume()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    # Toggle twice while still dark: manual pause then back to dark pause.
    ctrl.request_toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    ctrl.request_toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED


# --- face loss coexistence ---------------------------------------------------


def test_light_recovery_without_a_face_waits_for_face_without_jump(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    light.set_lux(10.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    sim.no_face(0.8)
    assert ctrl.state == State.DARK_PAUSED

    # Light recovers, but there is still no face: the cursor must not move.
    light.set_lux(100.0)
    sim.frame(None)
    assert ctrl.state in (State.RUNNING, State.FACE_LOST)
    assert cursor.position() == pos
    sim.no_face(FACE_LOST_TIMEOUT + 0.3)
    assert ctrl.state == State.FACE_LOST
    assert cursor.position() == pos

    # When the face returns, normal recovery re-anchors without a jump.
    result = sim.frame(Pose(0.2, 0.0))
    assert result.state == State.RUNNING
    assert cursor.position() == pytest.approx(pos, abs=0.5)
    sim.hold(0.25, 0.0, 1.0)
    assert cursor.position()[0] > pos[0] + 20


def test_dark_pause_when_face_is_already_lost_and_recovery(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    sim.no_face(FACE_LOST_TIMEOUT + 0.2)
    assert ctrl.state == State.FACE_LOST

    light.set_lux(10.0)
    sim.frame(None)
    assert ctrl.state == State.DARK_PAUSED

    light.set_lux(100.0)
    sim.frame(None)
    assert ctrl.state in (State.RUNNING, State.FACE_LOST)
    assert cursor.position() == pos

    sim.no_face(FACE_LOST_TIMEOUT + 0.2)
    assert ctrl.state == State.FACE_LOST
    assert cursor.position() == pos
    sim.frame(Pose(0.2, 0.0))
    assert ctrl.state == State.RUNNING
    assert cursor.position() == pytest.approx(pos, abs=0.5)


# --- sensor failures / unavailable ------------------------------------------


def test_failed_sample_does_not_stop_and_unavailable_disables_guard(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()
    moves = len(cursor.moves)

    # A sample failure that leaves the monitor unavailable must not stop nodi.
    light.set_unavailable("read failed")
    sim.hold(0.1, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    assert ctrl.light_status == "⚠️ Light: unavailable (read failed)"
    assert cursor.position()[0] > pos[0]
    assert len(cursor.moves) > moves


def test_sensor_unavailable_during_dark_pause_resumes_normally(make):
    light = FakeAmbientLight(10.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    light.set_unavailable("sensor not found")
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    assert ctrl.light_status.startswith("⚠️ Light: unavailable")

    sim.hold(0.1, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    assert cursor.moves


def test_monitor_ignores_single_failure_and_warns_once(caplog):
    reader = ScriptedReader(100.0)
    monitor = AmbientLightMonitor(AmbientLightSettings(poll_ms=2000), reader=reader)
    monitor._poll_once()
    assert monitor.snapshot() == LightSample(100.0, True)
    assert monitor.warning is None

    reader.value = RuntimeError("read failed")
    monitor._poll_once()
    # A single failed sample is ignored: last good reading stays usable.
    assert monitor.snapshot() == LightSample(100.0, True)
    assert monitor.warning is None

    with caplog.at_level(logging.WARNING, logger="nodi.ambient_light"):
        monitor._poll_once()
        monitor._poll_once()
        monitor._poll_once()
    assert monitor.snapshot().available is False
    assert monitor.warning == "read failed"
    assert monitor.status_label() == "⚠️ Light: unavailable (read failed)"
    warnings = [r for r in caplog.records if "ambient light sensor unavailable" in r.message]
    assert len(warnings) == 1

    # Recovery clears the warning and resumes normal readings.
    reader.value = 120.0
    monitor._poll_once()
    assert monitor.snapshot() == LightSample(120.0, True)
    assert monitor.warning is None
    assert monitor.status_label() == "Light: 120 lux"


def test_monitor_never_available_stays_safe_and_controller_runs(make, caplog):
    reader = ScriptedReader(AmbientLightError("sensor not found"))
    monitor = AmbientLightMonitor(AmbientLightSettings(poll_ms=2000), reader=reader)
    with caplog.at_level(logging.WARNING, logger="nodi.ambient_light"):
        monitor._poll_once()
        monitor._poll_once()
    assert monitor.snapshot().available is False
    assert monitor.warning == "sensor not found"

    class MonitorBridge:
        """Adapts a real AmbientLightMonitor to what Controller reads."""

        def __init__(self, inner):
            self._inner = inner
            self.running = False

        def snapshot(self):
            return self._inner.snapshot()

        @property
        def warning(self):
            return self._inner.warning

    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=MonitorBridge(monitor)
    )
    sim.hold(0.1, 0.0, 0.5)
    assert ctrl.state == State.RUNNING
    assert ctrl.light_status == "⚠️ Light: unavailable (sensor not found)"
    assert cursor.moves


def test_monitor_ignores_invalid_readings():
    reader = ScriptedReader(float("nan"))
    monitor = AmbientLightMonitor(AmbientLightSettings(poll_ms=2000), reader=reader)
    monitor._poll_once()
    assert monitor.snapshot().available is False
    assert monitor.warning is None
    monitor._poll_once()
    assert monitor.snapshot().available is False
    assert "invalid reading" in (monitor.warning or "")

    reader.value = -5.0
    monitor = AmbientLightMonitor(AmbientLightSettings(poll_ms=2000), reader=reader)
    monitor._poll_once()
    monitor._poll_once()
    assert monitor.snapshot().available is False
    assert "invalid reading" in (monitor.warning or "")


def test_monitor_background_thread_polls_and_configure_disables():
    readings = [42.0]

    def reader():
        return readings[0]

    monitor = AmbientLightMonitor(AmbientLightSettings(poll_ms=10), reader=reader)
    monitor.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not monitor.snapshot().available:
            time.sleep(0.005)
        assert monitor.snapshot() == LightSample(42.0, True)
        readings[0] = 55.0
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and monitor.snapshot().lux != 55.0:
            time.sleep(0.005)
        assert monitor.snapshot().lux == 55.0
    finally:
        monitor.configure(AmbientLightSettings(enabled=False, poll_ms=10))
        assert not monitor.running
        assert monitor.snapshot() == LightSample(None, False)
        monitor.close()


def test_ambient_light_monitor_unavailable_after_working_reading_stops_guard(make):
    light = FakeAmbientLight(100.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.hold(0.0, 0.0, 0.4)
    pos = cursor.position()

    # Dark then two consecutive failures would disable the guard -> resume.
    light.set_lux(10.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    light.set_unavailable("read failed")
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    assert cursor.position() == pos


# --- config / reload / CLI --------------------------------------------------


def test_ambient_light_config_defaults_round_trip_and_validation(tmp_path):
    from nodi.config import ConfigError, config_from_dict, load_config

    cfg = config_from_dict({})
    assert cfg.ambient_light.enabled is True
    assert cfg.ambient_light.min_lux == 30.0
    assert cfg.ambient_light.resume_lux == 45.0
    assert cfg.ambient_light.poll_ms == 2000.0
    assert cfg.to_dict()["ambient_light"] == {
        "enabled": True,
        "min_lux": 30.0,
        "resume_lux": 45.0,
        "poll_ms": 2000.0,
    }

    # Existing configs without the section get the defaults (enabled).
    old = config_from_dict({"gain_x": 1.0})
    assert old.ambient_light == AmbientLightSettings()

    custom = config_from_dict(
        {
            "ambient_light": {
                "enabled": False,
                "min_lux": 0,
                "resume_lux": 0,
                "poll_ms": 500,
            }
        }
    )
    assert custom.ambient_light == AmbientLightSettings(
        enabled=False, min_lux=0.0, resume_lux=0.0, poll_ms=500.0
    )
    path = tmp_path / "config.json"
    write_config(custom, path)
    assert load_config(path).ambient_light == custom.ambient_light

    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"min_lux": -1}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"min_lux": 50, "resume_lux": 40}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"min_lux": 50}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"poll_ms": 0}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"poll_ms": -10}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"enabled": "yes"}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": {"min_lux": "bright"}})
    with pytest.raises(ConfigError):
        config_from_dict({"ambient_light": []})


def test_overrides_and_cli_no_ambient_light_flag(tmp_path, monkeypatch):
    from nodi.config import Overrides

    base = Config()
    forced = Overrides(ambient_light_enabled=False).apply(base)
    assert forced.ambient_light.enabled is False
    assert forced.ambient_light.min_lux == 30.0
    assert Overrides(ambient_light_enabled=True).apply(forced).ambient_light.enabled is True
    assert Overrides().apply(base) == base

    args = cli.build_parser().parse_args(["--no-ambient-light"])
    assert cli.overrides_from_args(args).ambient_light_enabled is False
    assert cli.overrides_from_args(cli.build_parser().parse_args([])).ambient_light_enabled is None

    created = []
    monkeypatch.setattr(
        cli,
        "_run_console",
        lambda loop, controller, args: created.append(controller) or 0,
    )
    cfg_path = tmp_path / "config.json"
    assert cli.main(["--no-menubar", "--no-ambient-light", "--config", str(cfg_path)]) == 0
    assert created[-1].config.ambient_light.enabled is False


def test_reload_updates_thresholds_and_disables_guard(make):
    light = FakeAmbientLight(10.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    # In the hysteresis band; lowering resume_lux to the current reading resumes.
    light.set_lux(35.0)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED
    cfg = replace(
        ctrl.config,
        ambient_light=AmbientLightSettings(min_lux=30.0, resume_lux=35.0, poll_ms=100.0),
    )
    ctrl.request_reload(cfg, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    assert light.configured[-1] == cfg.ambient_light

    # Raising min_lux above the reading enters dark pause.
    cfg2 = replace(
        cfg,
        ambient_light=AmbientLightSettings(min_lux=50.0, resume_lux=60.0, poll_ms=100.0),
    )
    ctrl.request_reload(cfg2, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.DARK_PAUSED

    # Disabling ambient light while dark-paused resumes normal operation.
    cfg3 = replace(
        cfg2,
        ambient_light=AmbientLightSettings(
            enabled=False, min_lux=50.0, resume_lux=60.0, poll_ms=100.0
        ),
    )
    ctrl.request_reload(cfg3, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING
    assert ctrl.light_status == "Light: off"
    assert light.configured[-1] == cfg3.ambient_light


def test_ipc_status_includes_light_and_dark_pause(make):
    light = FakeAmbientLight(103.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))
    status = dispatch_command(ctrl, "status")
    assert "Light: 103 lux" in status
    assert "dark pause: off" in status

    light.set_lux(12.0)
    sim.frame(Pose(0.0, 0.0))
    status = dispatch_command(ctrl, "status")
    assert "dark_paused" in status
    assert "Light: 12 lux (too dark)" in status
    assert "dark pause: on" in status


def test_menu_shows_light_status_and_dark_pause(tmp_path, make):
    from nodi.app import NodiApp

    light = FakeAmbientLight(103.0)
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, ambient_light_monitor=light
    )
    sim.frame(Pose(0.0, 0.0))

    class Loop:
        stopped = False

    app = NodiApp(ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True))
    app._first_tick = False
    app._tick(None)
    assert app._light_status_item.title == "Light: 103 lux"
    assert app.state_key == "running"

    light.set_lux(12.0)
    sim.frame(Pose(0.0, 0.0))
    app._tick(None)
    assert app._light_status_item.title == "Light: 12 lux (too dark)"
    assert app._status_item.title == "Paused: too dark (12 lux)"
    assert app.state_key == "dark_paused"

    light.set_lux(50.0)
    sim.frame(Pose(0.0, 0.0))
    app._tick(None)
    assert app._light_status_item.title == "Light: 50 lux"
    assert app.state_key == "running"


def test_cli_light_watch_prints_readings_and_exits_on_ctrl_c(
    tmp_path, monkeypatch, capsys
):
    cfg_path = tmp_path / "config.json"
    write_config(
        Config(
            ambient_light=AmbientLightSettings(min_lux=30.0, resume_lux=45.0, poll_ms=2000.0)
        ),
        cfg_path,
    )
    assert cli.build_light_watch_parser().parse_args(["--poll-ms", "100"]).poll_ms == 100

    class Reader:
        def __init__(self):
            self.calls = 0

        def read(self):
            self.calls += 1
            return 103.0 if self.calls == 1 else 12.0

    readers = []

    def fake_reader():
        r = Reader()
        readers.append(r)
        return r

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if readers[0].calls >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "IOKitLuxReader", fake_reader)
    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    assert cli.main(["light-watch", "--config", str(cfg_path), "--poll-ms", "10"]) == 0
    out = capsys.readouterr().out
    assert "103 lux" in out
    assert "12 lux" in out
    assert "too dark" in out
    assert "Does not use the camera or move the cursor" in out
    assert sleeps == [0.01, 0.01]

    # Sensor failures are shown clearly and do not crash.
    class BadReader:
        def read(self):
            raise AmbientLightError("sensor not found")

    monkeypatch.setattr(cli, "IOKitLuxReader", lambda: BadReader())
    sleeps.clear()
    monkeypatch.setattr(
        cli.time,
        "sleep",
        lambda seconds: (_ for _ in ()).throw(KeyboardInterrupt),
    )
    assert cli.main(["light-watch", "--config", str(cfg_path)]) == 0
    out = capsys.readouterr().out
    assert "unavailable: sensor not found" in out


def test_cli_light_watch_rejects_bad_poll_override(tmp_path, capsys):
    assert cli.main(["light-watch", "--config", str(tmp_path / "c.json"), "--poll-ms", "0"]) == 2
    assert "config error" in capsys.readouterr().err


def test_iokit_reader_reports_missing_service_as_ambient_light_error():
    if sys.platform != "darwin":
        pytest.skip("IOKit is macOS-only")
    reader = IOKitLuxReader(service_class="NodiNoSuchALS")
    with pytest.raises(AmbientLightError, match="sensor not found"):
        reader.read()


def test_iokit_reader_unavailable_on_other_platforms(monkeypatch):
    monkeypatch.setattr(ambient_light.sys, "platform", "linux")
    reader = IOKitLuxReader()
    with pytest.raises(AmbientLightError, match="not available on this platform"):
        reader.read()
