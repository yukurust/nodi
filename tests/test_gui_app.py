"""GUI wiring: lazy main window, snapshots, window actions, permissions, IPC activation."""

import subprocess
from dataclasses import replace
from pathlib import Path

from conftest import SCREEN
from nodi import permissions
from nodi.app import NodiApp
from nodi.config import Config
from nodi.controller import Controller, State
from nodi.cursor import VirtualCursor
from nodi.input_guard import InputGuardSettings
from nodi.ipc import (
    ControlServer,
    activate_running_instance,
    dispatch_command,
    send_trigger,
)
from nodi.permissions import PermissionSnapshot
from nodi.pose import Pose


class Loop:
    stopped = False


class FakeWindow:
    def __init__(self, actions):
        self.actions = actions
        self.snapshots = []
        self.shown = 0
        self.hidden = 0

    def apply(self, snapshot):
        self.snapshots.append(snapshot)

    def show(self):
        self.shown += 1

    def hide(self):
        self.hidden += 1


class FakeGuard:
    def __init__(self):
        self.settings = InputGuardSettings()
        self.running = False
        self.warning = None
        self.last_input_at = None
        self.configured = []
        self.started = 0
        self.closed = False

    def set_on_input(self, callback):
        self._callback = callback

    def start(self):
        self.started += 1
        self.running = True

    def configure(self, settings):
        self.settings = settings
        self.configured.append(settings)

    def close(self):
        self.closed = True
        self.running = False


def _make_app(tmp_path, controller, loop, **kwargs):
    return NodiApp(
        controller,
        loop,
        tmp_path / "config.json",
        lambda: (Config(), True),
        **kwargs,
    )


def test_app_creates_window_lazily_and_updates_snapshots(tmp_path, make):
    ctrl, _cursor, sim = make(has_saved=True)
    created = []
    provider_calls = []

    def provider():
        provider_calls.append(1)
        return PermissionSnapshot(
            camera="authorized", accessibility=True, input_monitoring=False
        )

    def factory(actions):
        window = FakeWindow(actions)
        created.append(window)
        return window

    app = _make_app(
        tmp_path, ctrl, Loop(), window_factory=factory, permission_provider=provider
    )
    # Constructing the app must not touch AppKit windows (headless/test friendly).
    assert created == []
    assert app._window is None
    assert app._open_item.title == "Open Nodi"
    assert app._guard_item.title == "Input guard"
    assert app._guard_item.state == 1
    assert app._magnet_item.state == 1
    menu_titles = [item.title for item in app.menu.values() if hasattr(item, "title")]
    assert "Open Nodi" in menu_titles
    assert "Input guard" in menu_titles
    assert "Simple calibration (center only)" in " ".join(menu_titles)
    assert "Full calibration" in menu_titles

    assert app.show_main_window() is True
    assert len(created) == 1
    window = created[0]
    assert app._window is window
    assert window.shown == 1
    assert len(window.snapshots) == 1
    snapshot = window.snapshots[-1]
    assert snapshot.header.title == "動いています"
    assert snapshot.header.state_key == "running"
    assert [row.key for row in snapshot.rows] == [
        "calibration",
        "light",
        "cornix",
        "fine",
        "guard",
        "magnet",
        "camera",
    ]
    assert snapshot.permissions[0].value == "許可済み"
    assert snapshot.permissions[1].value == "許可済み"
    # Cornix/Vial defaults off, so the optional Input Monitoring instruction is not shown.
    assert [row.key for row in snapshot.permissions] == ["camera", "accessibility"]
    assert len(provider_calls) == 1

    app.request_show_window()
    assert app._pending_show_window is True
    app._first_tick = False
    app._tick(None)
    assert app._pending_show_window is False
    assert window.shown == 2
    assert app.state_key == "running"
    assert app.menu_bar_symbol == "cursorarrow.rays"

    # Permissions are re-queried periodically (every 8 ticks).
    before = len(provider_calls)
    for _ in range(7):
        app._tick(None)
    assert len(provider_calls) == before + 1
    assert len(window.snapshots) > 5

    # Fatal tracking errors are visible in the window and menu bar state.
    app.on_loop_event("fatal", message="kaboom\ntrace")
    app._tick(None)
    assert app.state_key == "stopped"
    assert app.menu_bar_symbol == "exclamationmark.triangle"
    assert app._status_item.title == "Stopped: kaboom"
    assert window.snapshots[-1].header.title == "停止しました"
    assert window.snapshots[-1].can_control is False


def test_window_actions_drive_the_controller(tmp_path, make, monkeypatch):
    guard = FakeGuard()
    ctrl, _cursor, sim = make(has_saved=True, input_guard_monitor=guard)
    windows = []

    def factory(actions):
        window = FakeWindow(actions)
        windows.append(window)
        return window

    app = _make_app(tmp_path, ctrl, Loop(), window_factory=factory)
    assert app.show_main_window() is True
    actions = windows[0].actions

    # Pause / resume
    actions.toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    actions.toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING

    # Magnet snap
    actions.set_magnet(False)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is False
    actions.set_magnet(True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is True

    # Input guard runtime toggle
    actions.set_guard(False)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is False
    assert guard.settings.enabled is False
    assert ctrl.input_guard_status == "Guard: off"
    actions.set_guard(True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is True
    assert guard.settings.enabled is True
    assert ctrl.input_guard_status == "Guard: on (2s)"

    # fine mode runtime toggle
    actions.set_fine_mode(True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_requested is True
    actions.set_fine_mode(False)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_requested is False

    # Reload config
    reloaded = replace(Config(), gain_x=1.25)
    app._reload_config = lambda: (reloaded, True)
    actions.reload_config()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.gain_x == 1.25

    # Calibration commands
    actions.simple_calibrate()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.SIMPLE_CALIBRATING
    actions.recenter()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RECENTERING
    actions.full_calibrate()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.CALIBRATING

    # Open config launches the default editor via `open -t`.
    spawned = []
    monkeypatch.setattr(
        subprocess, "Popen", lambda argv, *a, **k: spawned.append(argv) or object()
    )
    actions.open_config()
    assert spawned == [["open", "-t", str(tmp_path / "config.json")]]
    actions.open_project()
    assert spawned[-1] == ["/usr/bin/open", "https://github.com/yukurust/keybind2me"]

    # Opening System Settings panes delegates to the permissions helper.
    opened = []
    monkeypatch.setattr(
        permissions,
        "open_privacy_settings",
        lambda key, **kwargs: opened.append(key) or True,
    )
    assert actions.open_privacy_settings("camera") is True
    assert actions.open_privacy_settings("accessibility") is True
    assert opened == ["camera", "accessibility"]

    # Quit calls the app teardown.
    quit_calls = []
    monkeypatch.setattr(app, "_quit", lambda: quit_calls.append(1))
    actions.quit()
    assert quit_calls == [1]


def test_window_creation_and_update_failures_are_defensive(tmp_path, make):
    ctrl, _cursor, _sim = make(has_saved=True)

    def broken_factory(_actions):
        raise RuntimeError("no window server")

    app = _make_app(tmp_path, ctrl, Loop(), window_factory=broken_factory)
    assert app.show_main_window() is False
    assert app._window is None

    bad_permissions = []

    def broken_provider():
        bad_permissions.append(1)
        raise RuntimeError("permission query failed")

    def good_factory(actions):
        return FakeWindow(actions)

    app2 = _make_app(
        tmp_path,
        ctrl,
        Loop(),
        window_factory=good_factory,
        permission_provider=broken_provider,
    )
    assert app2.show_main_window() is True
    assert app2._window is not None
    assert app2._window.snapshots[-1].permissions[0].value == "確認できません"
    assert bad_permissions == [1]

    class BadWindow:
        def apply(self, _snapshot):
            raise RuntimeError("apply failed")

        def show(self):
            pass

    app3 = _make_app(tmp_path, ctrl, Loop(), window_factory=lambda _a: BadWindow())
    assert app3.show_main_window() is False
    app3._window = BadWindow()
    app3._first_tick = False
    app3._tick(None)  # must not raise while updating a broken window


def test_ipc_activate_requests_the_main_window(tmp_path, make):
    ctrl, _cursor, _sim = make(has_saved=True)
    windows = []

    def factory(actions):
        window = FakeWindow(actions)
        windows.append(window)
        return window

    app = _make_app(tmp_path, ctrl, Loop(), window_factory=factory)
    assert app.show_main_window() is True
    assert windows[0].shown == 1

    sock = Path("/tmp") / f"hm-act-{tmp_path.name[:24]}.sock"
    server = ControlServer(ctrl, sock, on_activate=app.request_show_window)
    assert server.start()
    try:
        reply = send_trigger("activate", sock)
        assert reply == "ok: activated"
        assert app._pending_show_window is True
        app._first_tick = False
        app._tick(None)
        assert windows[0].shown == 2

        assert activate_running_instance(sock) is True
        assert app._pending_show_window is True
        app._tick(None)
        assert windows[0].shown == 3
    finally:
        server.stop()

    assert activate_running_instance(sock) is False

    called = []
    assert dispatch_command(ctrl, "activate") == "ok: no window"
    assert dispatch_command(ctrl, "activate", on_activate=lambda: called.append(1)) == (
        "ok: activated"
    )
    assert called == [1]


def test_headless_cli_paths_do_not_create_the_window(tmp_path, monkeypatch):
    from nodi import cli

    assert cli.build_parser().parse_args(["--no-menubar"]).no_menubar is True
    assert cli.build_parser().parse_args(["--dry-run"]).dry_run is True

    created = []

    def fake_run_console(loop, controller, args):
        created.append(args)
        return 0

    monkeypatch.setattr(cli, "_run_console", fake_run_console)

    def must_not_build_window(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("GUI must not be created in headless mode")

    monkeypatch.setattr(cli, "NodiApp", must_not_build_window, raising=False)
    cfg = tmp_path / "config.json"
    assert cli.main(["--no-menubar", "--config", str(cfg)]) == 0
    assert cli.main(["--dry-run", "--config", str(cfg)]) == 0
    assert len(created) == 2


def test_gui_single_instance_detection_does_not_conflict(tmp_path, monkeypatch):
    from nodi import cli

    # A live socket makes a second GUI launch hand off to the running instance
    # instead of creating a second controller/camera.
    sock = Path("/tmp") / f"hm-si-{tmp_path.name[:24]}.sock"
    ctrl = Controller(Config(), VirtualCursor(SCREEN), has_saved_calibration=True)
    activated = []
    server = ControlServer(ctrl, sock, on_activate=lambda: activated.append(1))
    assert server.start()
    try:
        monkeypatch.setattr(cli, "QuartzCursor", lambda: (_ for _ in ()).throw(
            AssertionError("second instance must not be created")
        ))
        cfg = tmp_path / "config.json"
        assert cli.main(["--config", str(cfg), "--socket", str(sock)]) == 0
        assert activated == [1]
    finally:
        server.stop()


class _FakeButton:
    def __init__(self):
        self.title = "HM"
        self.image = None
        self.tooltip = None
        self.accessibility = None

    def setImage_(self, image):
        self.image = image

    def setTitle_(self, title):
        self.title = title

    def setAccessibilityLabel_(self, label):
        self.accessibility = label

    def setToolTip_(self, tooltip):
        self.tooltip = tooltip


class _FakeStatusItem:
    def __init__(self, button):
        self._button = button

    def button(self):
        return self._button


class _FakeNSApp:
    def __init__(self, button):
        self.nsstatusitem = _FakeStatusItem(button)


def test_menu_bar_icon_is_template_symbol_without_text(tmp_path, make):
    from nodi.pose import Pose

    ctrl, _cursor, sim = make(has_saved=True)
    app = _make_app(tmp_path, ctrl, Loop())
    button = _FakeButton()
    app._nsapp = _FakeNSApp(button)
    app._apply_menu_bar_icon(force=True)
    assert button.title == ""
    assert button.image is not None
    assert button.image.isTemplate() is True
    assert button.accessibility == "Nodi"
    assert app._menu_bar_symbol_name == "cursorarrow.rays"
    assert button.tooltip == "Nodi — 動いています"

    ctrl.request_toggle_pause()
    sim.frame(Pose(0.0, 0.0))
    app._first_tick = False
    app._tick(None)
    assert app._menu_bar_symbol_name == "pause.circle"
    assert button.title == ""
    assert button.image is not None
    assert "一時停止" in button.tooltip
