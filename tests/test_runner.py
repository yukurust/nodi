import tempfile
import threading
import time

import numpy as np
import pytest

from conftest import SCREEN, TARGETS, fast_session
from nodi import cli, runner
from nodi.cli import build_parser, overrides_from_args
from nodi.config import Config, config_from_dict, has_saved_calibration, save_calibration
from nodi.controller import Controller, State
from nodi.cursor import VirtualCursor
from nodi.input_guard import InputGuardSettings
from nodi.ipc import ControlError, ControlServer, send_trigger
from nodi.mapping import Calibration
from nodi.pose import Pose
from nodi.runner import TrackingLoop, format_result


class FakeCamera:
    instances = []

    def __init__(self, index, fps=30):
        self.index = index
        self.released = False
        self.opened = True
        FakeCamera.instances.append(self)

    def read(self):
        time.sleep(0.001)
        return np.zeros((4, 4, 3), np.uint8)

    def release(self):
        self.released = True


class ScriptedEstimator:
    """Returns the 'pose the head has' for the current calibration step / afterwards."""

    def __init__(self, controller, after):
        self.controller = controller
        self.after = after
        self.closed = False

    def estimate(self, frame):
        s = self.controller._session
        if s is not None:
            return Pose(*TARGETS[s.step.key])
        return Pose(*self.after)

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    FakeCamera.instances = []
    monkeypatch.setattr(runner, "Camera", FakeCamera)
    monkeypatch.setattr(runner, "TARGET_FPS", 2000)


def test_loop_end_to_end_with_synthetic_frames_and_clean_shutdown():
    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(
        Config(), cursor, calibrate=True, calibration_factory=lambda cb: fast_session(cb)
    )
    est = ScriptedEstimator(ctrl, after=TARGETS["right"])
    loop = TrackingLoop(ctrl, 3, estimator_factory=lambda: est)
    loop.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (ctrl.state == State.RUNNING and cursor.moves):
        time.sleep(0.02)
    time.sleep(0.5)  # let the smoothing settle at the mapped position
    assert ctrl.state == State.RUNNING
    expected_x = (SCREEN.width - 1) * (0.5 + 0.5 * Config().gain_x)
    assert cursor.position()[0] == pytest.approx(expected_x, abs=3)
    loop.stop()
    assert not loop.alive
    assert FakeCamera.instances[0].index == 3
    assert all(c.released for c in FakeCamera.instances)  # camera released
    assert est.closed
    assert not ctrl.cursor_enabled  # control is switched off at shutdown


def test_paused_loop_skips_detection_and_cursor():
    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(
        Config(), cursor, use_saved_calibration=True, calibration_factory=fast_session
    )
    calls = []

    class Est(ScriptedEstimator):
        def estimate(self, frame):
            calls.append(1)
            return Pose(0.0, 0.0)

    loop = TrackingLoop(ctrl, 0, estimator_factory=lambda: Est(ctrl, (0, 0)))
    loop.start()
    time.sleep(0.3)
    ctrl.request_pause()
    time.sleep(0.2)
    n_calls, n_moves = len(calls), len(cursor.moves)
    time.sleep(0.3)
    loop.stop()
    assert ctrl.state == State.PAUSED
    assert len(calls) == n_calls and len(cursor.moves) == n_moves


def test_dark_paused_loop_skips_detection_and_cursor():
    from nodi.ambient_light import AmbientLightSettings, LightSample

    class Light:
        def __init__(self):
            self.running = False

        def snapshot(self):
            return LightSample(10.0, True)

        @property
        def warning(self):
            return None

        def start(self):
            self.running = True

        def configure(self, settings):
            pass

        def close(self):
            self.running = False

    cursor = VirtualCursor(SCREEN)
    light = Light()
    ctrl = Controller(
        Config(ambient_light=AmbientLightSettings()),
        cursor,
        use_saved_calibration=True,
        calibration_factory=fast_session,
        ambient_light_monitor=light,
    )
    calls = []

    class Est(ScriptedEstimator):
        def estimate(self, frame):
            calls.append(1)
            return Pose(0.1, 0.0)

    loop = TrackingLoop(ctrl, 0, estimator_factory=lambda: Est(ctrl, (0, 0)))
    loop.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and ctrl.state != State.DARK_PAUSED:
        time.sleep(0.01)
    assert ctrl.state == State.DARK_PAUSED
    time.sleep(0.1)
    n_calls, n_moves = len(calls), len(cursor.moves)
    time.sleep(0.2)
    loop.stop()
    assert ctrl.state == State.DARK_PAUSED
    assert len(calls) == n_calls and len(cursor.moves) == n_moves


def test_input_guarded_loop_keeps_face_tracking_and_cursor_still():
    class Guard:
        def __init__(self):
            self.running = False
            self.installed = False
            self.warning = None
            self.last_input_at = None
            self._callback = None

        def set_on_input(self, callback):
            self._callback = callback

        def start(self):
            self.running = True

        def trigger(self, now):
            self.last_input_at = now
            if self._callback is not None:
                self._callback()

        def configure(self, settings):
            pass

        def close(self):
            self.running = False

    guard = Guard()
    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(
        Config(input_guard=InputGuardSettings(timeout_ms=5000)),
        cursor,
        use_saved_calibration=True,
        calibration_factory=fast_session,
        input_guard_monitor=guard,
    )
    calls = []

    class Est(ScriptedEstimator):
        def estimate(self, frame):
            calls.append(1)
            return Pose(0.1, 0.0)

    loop = TrackingLoop(ctrl, 0, estimator_factory=lambda: Est(ctrl, (0, 0)))
    loop.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not cursor.moves:
        time.sleep(0.01)
    assert cursor.moves
    guard.trigger(time.monotonic())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and ctrl.state != State.INPUT_GUARDED:
        time.sleep(0.01)
    assert ctrl.state == State.INPUT_GUARDED
    time.sleep(0.05)
    n_calls, n_moves = len(calls), len(cursor.moves)
    time.sleep(0.2)
    loop.stop()
    assert len(calls) > n_calls  # camera/face tracking continues during the guard
    assert len(cursor.moves) == n_moves  # but the cursor is not touched


def test_camera_that_cannot_open_is_reported_and_cursor_untouched(monkeypatch):
    class Closed(FakeCamera):
        def __init__(self, index, fps=30):
            super().__init__(index, fps)
            self.opened = False

    monkeypatch.setattr(runner, "Camera", Closed)
    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(Config(), cursor, calibration_factory=fast_session)
    events = []
    loop = TrackingLoop(
        ctrl,
        0,
        on_event=lambda k, **i: events.append(k),
        estimator_factory=lambda: ScriptedEstimator(ctrl, (0, 0)),
    )
    loop.start()
    time.sleep(0.4)
    loop.stop()
    assert "camera_error" in events and loop.error
    assert cursor.moves == []
    assert all(c.released for c in FakeCamera.instances)


def test_crash_in_estimator_stops_cursor_control_and_reports():
    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(Config(), cursor, use_saved_calibration=True)

    class Bad:
        def estimate(self, frame):
            raise RuntimeError("boom")

        def close(self):
            pass

    events = []
    loop = TrackingLoop(ctrl, 0, on_event=lambda k, **i: events.append(k), estimator_factory=Bad)
    t = threading.Thread(target=loop.run)
    t.start()
    t.join(5)
    assert not t.is_alive()
    assert "fatal" in events and "boom" in loop.error
    assert not ctrl.cursor_enabled


def test_format_result_is_readable():
    from nodi.controller import FrameResult

    line = format_result(FrameResult(State.RUNNING, Pose(0.1, -0.05), (0.5, 0.25), (500.0, 150.0)))
    assert "yaw=" in line and "pitch=" in line and "point=(500, 150)" in line
    assert "no face" in format_result(FrameResult(State.FACE_LOST, None))


def test_cli_overrides():
    args = build_parser().parse_args(
        ["--gain", "2", "--gain-y", "0.5", "--curve", "1.5", "--camera", "1"]
    )
    o = overrides_from_args(args)
    assert (o.gain_x, o.gain_y, o.curve, o.camera_index) == (2, 0.5, 1.5, 1)
    assert overrides_from_args(build_parser().parse_args([])).gain_x is None


def test_cli_calibration_mode_flags():
    p = build_parser()
    default = p.parse_args([])
    assert not default.calibrate and not default.auto_recenter and not default.use_saved_calibration

    assert p.parse_args(["--calibrate"]).calibrate
    assert p.parse_args(["--auto-recenter"]).auto_recenter
    assert p.parse_args(["--use-saved-calibration"]).use_saved_calibration

    with pytest.raises(SystemExit):
        p.parse_args(["--calibrate", "--auto-recenter"])


def test_cli_main_startup_modes(tmp_path, monkeypatch):
    created = []

    def fake_run_console(loop, controller, args):
        created.append(controller)
        return 0

    monkeypatch.setattr(cli, "_run_console", fake_run_console)
    monkeypatch.setattr(cli, "QuartzCursor", lambda: VirtualCursor(SCREEN))

    cfg_path = tmp_path / "config.json"

    # 1. Default run without saved calibration: creates config without calibration, awaits neutral.
    assert cli.main(["--no-menubar", "--config", str(cfg_path)]) == 0
    assert cfg_path.exists() and not has_saved_calibration(cfg_path)
    assert created[-1].state == State.RUNNING
    assert created[-1].calibration_status == "Calibration: default"
    assert not created[-1].cursor_enabled  # waiting for first stable face

    # 2. Save a calibration, then default run loads it immediately with cursor enabled.
    cal = Calibration(0.04, -0.01, -0.32, 0.38, -0.20, 0.22)
    save_calibration(cal, cfg_path)
    assert cli.main(["--no-menubar", "--config", str(cfg_path)]) == 0
    assert created[-1].state == State.RUNNING
    assert created[-1].calibration_status == "Calibration: saved"
    assert created[-1].cursor_enabled
    assert created[-1].config.calibration == cal

    # 3. --use-saved-calibration works as a compatibility alias.
    assert cli.main(["--no-menubar", "--use-saved-calibration", "--config", str(cfg_path)]) == 0
    assert created[-1].state == State.RUNNING
    assert created[-1].calibration_status == "Calibration: saved"

    # 4. --calibrate works in normal (non-dry-run) mode and starts 5-point calibration.
    assert cli.main(["--no-menubar", "--calibrate", "--config", str(cfg_path)]) == 0
    assert created[-1].state == State.CALIBRATING

    # 5. --auto-recenter starts in recentering mode waiting for a stable face.
    assert cli.main(["--no-menubar", "--auto-recenter", "--config", str(cfg_path)]) == 0
    assert created[-1].state == State.RECENTERING
    assert created[-1].status == "Auto-recenter: waiting for stable face…"

    # 6. --simple-calibrate starts in simple 1-point center calibration.
    assert cli.main(["--no-menubar", "--simple-calibrate", "--config", str(cfg_path)]) == 0
    assert created[-1].state == State.SIMPLE_CALIBRATING


def test_menubar_items_and_calibration_status_display(tmp_path):
    from nodi.app import NodiApp

    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(
        Config(),
        cursor,
        has_saved_calibration=False,
        time_formatter=lambda: "12:34:56",
    )
    loop = TrackingLoop(ctrl, 0, estimator_factory=lambda: ScriptedEstimator(ctrl, (0, 0)))
    app = NodiApp(ctrl, loop, tmp_path / "config.json", lambda: (Config(), False))
    titles = [item.title for item in app.menu.values() if hasattr(item, "title")]
    assert "Calibration: default" in titles
    assert any("Simple calibration (center only)" in t and "⌃⌥⌘C" in t for t in titles)
    assert any("Recenter" in t and "⌃⌥⌘R" in t for t in titles)
    assert "Full calibration" in titles

    # Triggering menu Simple calibration switches to SIMPLE_CALIBRATING and updates status display.
    app._first_tick = False
    app._on_simple_calibrate(None)
    ctrl.process(Pose(0.1, -0.02), 100.0)
    app._tick(None)
    assert app.state_key == "simple_calibrating"

    for i in range(1, 45):
        ctrl.process(Pose(0.1, -0.02), 100.0 + i / 30)
    app._tick(None)
    assert app.state_key == "running"
    assert app._cal_status_item.title == "Calibration: last simple 12:34:56"

    # Triggering menu Recenter switches to RECENTERING and then shows "last recenter <time>".
    app._on_recenter(None)
    ctrl.process(Pose(0.1, -0.02), 200.0)
    app._tick(None)
    assert app.state_key == "recentering"

    for i in range(1, 40):
        ctrl.process(Pose(0.1, -0.02), 200.0 + i / 30)
    app._tick(None)
    assert app.state_key == "running"
    assert app._cal_status_item.title == "Calibration: last recenter 12:34:56"


def test_menubar_reflects_custom_and_invalid_hotkey_config(tmp_path):
    from nodi.app import NodiApp

    bad_cfg = config_from_dict(
        {"hotkeys": {"simple_calibrate": "f19", "recenter": "ctrl+banana"}}
    )
    cursor = VirtualCursor(SCREEN)
    ctrl = Controller(bad_cfg, cursor, has_saved_calibration=True)
    loop = TrackingLoop(ctrl, 0, estimator_factory=lambda: ScriptedEstimator(ctrl, (0, 0)))
    app = NodiApp(ctrl, loop, tmp_path / "config.json", lambda: (Config(), True))
    assert "F19" in app._simple_cal_item.title
    assert app._hotkey_warn_item.title.startswith("⚠️ ")

    # Reloading a clean config clears the warning and updates the live hotkey bindings.
    clean_cfg = config_from_dict({"hotkeys": {"simple_calibrate": "f20"}})
    app._reload_config = lambda: (clean_cfg, True)
    app._on_reload(None)
    ctrl.process(Pose(0.0, 0.0), 10.0)
    app._first_tick = False
    app._tick(None)
    assert "F20" in app._simple_cal_item.title
    assert app._hotkey_warn_item.title == ""
    assert app._hotkey.bindings.simple_calibrate.label == "F20"


def test_announcer_speaks_center_cue_for_auto_recenter_and_simple_calibration(monkeypatch):
    from nodi.announcer import Announcer

    spawned = []
    ann = Announcer(voice=True)
    ann._say = "/usr/bin/say"
    ann._afplay = "/usr/bin/afplay"
    monkeypatch.setattr(ann, "_spawn", lambda cmd: spawned.append(cmd) or None)

    ann.handle("recenter_cue", prompt="Look at the CENTER of the screen", voice="center")
    assert ["/usr/bin/say", "center"] in spawned
    assert any("Tink.aiff" in cmd[-1] for cmd in spawned)

    spawned.clear()
    ann.handle("simple_calibration_start", prompt="Look at the CENTER of the screen")
    assert ["/usr/bin/say", "center"] in spawned
    assert any("Tink.aiff" in cmd[-1] for cmd in spawned)

    spawned.clear()
    ann.handle("simple_calibration_done", center=(0.0, 0.0))
    assert any("Glass.aiff" in cmd[-1] for cmd in spawned)


def test_cli_trigger_subcommand_drives_running_controller():
    # Short /tmp path keeps AF_UNIX well within macOS's 104-byte sun_path limit.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="hm-") as d:
        sock_path = f"{d}/ctl.sock"
        cursor = VirtualCursor(SCREEN)
        ctrl = Controller(Config(), cursor, has_saved_calibration=True)
        srv = ControlServer(ctrl, cli.Path(sock_path))
        assert srv.start()
        try:
            assert cli.main(["trigger", "simple-calibrate", "--socket", sock_path]) == 0
            ctrl.process(Pose(0.05, 0.01), 100.0)
            assert ctrl.state == State.SIMPLE_CALIBRATING

            reply = send_trigger("status", cli.Path(sock_path))
            assert "simple_calibrating" in reply
        finally:
            srv.stop()

        # Once stopped, socket is removed and trigger exits cleanly with code 1.
        assert cli.main(["trigger", "simple-calibrate", "--socket", sock_path]) == 1
        with pytest.raises(ControlError):
            send_trigger("status", cli.Path(sock_path))
