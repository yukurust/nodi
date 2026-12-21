"""Nodi release features: Cornix opt-in, Listen mouse triggers, click output, paths/icons."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nodi import __version__, clicker, config, resources
from nodi.app import NodiApp
from nodi.clicker import ClickEmitter
from nodi.config import (
    ClickOutputConfig,
    ClickTriggerConfig,
    Config,
    ConfigError,
    HotkeyConfig,
    config_from_dict,
    load_config,
    load_config_state,
    save_click_output_enabled,
    save_click_triggers_enabled,
    save_cornix_enabled,
    save_hotkeys,
)
from nodi.controller import Controller, State
from nodi.cornix import CornixMonitor, CornixSettings
from nodi.cursor import ScreenRect, VirtualCursor
from nodi.hotkey import (
    HOTKEY_ACTION_IDS,
    GlobalHotkey,
    HotkeyBinding,
    HotkeyBindings,
    HotkeyError,
    parse_hotkey,
    parse_mouse_trigger,
)
from nodi.input_guard import InputGuardMonitor, InputGuardSettings
from nodi.ipc import TRIGGER_ACTIONS, dispatch_command
from nodi.mapping import Calibration
from nodi.pose import Pose
from nodi.ui_model import (
    RECORDER_ASSIGNED,
    RECORDER_CONFLICT,
    RECORDER_ERROR,
    SHORTCUT_ACTION_BY_ID,
    ShortcutRecorder,
    build_window_snapshot,
    default_shortcut_specs,
    shortcut_rows,
)


class _Loop:
    stopped = False


def _fast_config(**kwargs):
    base = dict(
        gain_x=1.0,
        gain_y=1.0,
        calibration=Calibration(),
    )
    base.update(kwargs)
    return Config(**base)


# --- branding and paths -----------------------------------------------------
def test_nodi_paths_and_version():
    assert __version__ == "0.2.0"
    assert config.CONFIG_PATH == Path.home() / ".config" / "nodi" / "config.json"
    from nodi import tracker

    assert tracker.CACHE_DIR == Path.home() / ".cache" / "nodi"
    assert tracker.MODEL_PATH == tracker.CACHE_DIR / "face_landmarker.task"
    assert str(config.CONFIG_PATH).endswith(".config/nodi/config.json")


def test_new_icon_assets_exist_and_include_sources():
    for name in (
        "icon.svg",
        "icon-1024.png",
        "AppIcon.icns",
        "menubar-icon.svg",
        "menubar-icon.png",
    ):
        path = Path(__file__).parents[1] / "assets" / name
        assert path.is_file() and path.stat().st_size > 100, name
    icns = (Path(__file__).parents[1] / "assets" / "AppIcon.icns").read_bytes()
    assert icns.startswith(b"icns")
    assert resources.find_resource("assets", "AppIcon.icns") is not None
    assert resources.find_resource("assets", "menubar-icon.png") is not None
    icon_svg = (Path(__file__).parents[1] / "assets" / "icon.svg").read_text()
    assert "frameless obsidian squircle" in icon_svg and "pastel rainbow" in icon_svg
    assert "pastelAll" in icon_svg and "artMask" in icon_svg
    assert "rainbowRim" not in icon_svg
    assert "N monogram" not in icon_svg
    menubar_svg = (Path(__file__).parents[1] / "assets" / "menubar-icon.svg").read_text()
    assert "eyes-and-mouth smiley" in menubar_svg and "cursor" in menubar_svg
    assert 'fill="#000000"' in menubar_svg
    menubar_png = (Path(__file__).parents[1] / "assets" / "menubar-icon.png").read_bytes()
    assert menubar_png.startswith(b"\x89PNG\r\n\x1a\n")


def test_icon_geometry_connects_smile_dots_and_cursor_smoothly():
    import itertools
    import math
    import re
    import xml.etree.ElementTree as ET

    root = ET.fromstring((Path(__file__).parents[1] / "assets" / "icon.svg").read_text())
    ns = {"svg": "http://www.w3.org/2000/svg"}
    mask = root.find(".//svg:mask[@id='artMask']", ns)
    assert mask is not None

    dots = [
        (float(c.attrib["cx"]), float(c.attrib["cy"]), float(c.attrib["r"]))
        for c in mask.findall("svg:circle", ns)
    ]
    assert len(dots) == 4
    # Dots sweep monotonically up-right and grow smoothly toward the cursor.
    for (x1, y1, r1), (x2, y2, r2) in itertools.pairwise(dots):
        assert x2 > x1 and y2 < y1 and r2 > r1

    # Extract cursor transform translate(cx, cy) rotate(ang) and tail base in world space.
    groups = mask.findall("svg:g", ns)
    assert len(groups) == 2
    cursor_g = groups[1]
    m = re.match(
        r"translate\(\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\)\s*rotate\(\s*([-\d.]+)\s*\)",
        cursor_g.attrib["transform"],
    )
    assert m is not None
    cur_x, cur_y, cur_rot = float(m.group(1)), float(m.group(2)), float(m.group(3))

    # Tail base sits at local (0, +96.8); verify it continues smoothly above-right of Dot 4
    # and that the dot4 -> tail direction matches the cursor's heading within 6 degrees.
    rad = math.radians(cur_rot)
    tail_x = cur_x - 96.8 * math.sin(rad)
    tail_y = cur_y + 96.8 * math.cos(rad)
    dot4_x, dot4_y, _ = dots[-1]
    assert tail_x > dot4_x and tail_y < dot4_y
    approach_ang = math.degrees(math.atan2(tail_x - dot4_x, -(tail_y - dot4_y)))
    assert abs(approach_ang - cur_rot) < 6.0

    # Segment angles along the 4 dots turn monotonically (no S-bend / kink) into the cursor.
    seg_angs = [
        math.degrees(math.atan2(x2 - x1, -(y2 - y1)))
        for (x1, y1, _), (x2, y2, _) in itertools.pairwise(dots)
    ]
    assert seg_angs[0] > seg_angs[1] > seg_angs[2] >= approach_ang >= cur_rot - 2.0


def test_build_script_targets_nodi_bundle():
    script = (Path(__file__).parents[1] / "scripts" / "build_app.sh").read_text()
    assert "--name Nodi" in script
    assert "com.yukurust.nodi" in script
    assert "CFBundleDisplayName\": \"Nodi\"" in script
    assert "NSCameraUsageDescription" in script
    assert "LSUIElement" in script
    assert "Nodi-${VERSION}.zip" in script
    assert "NODI_SMOKE_TEST" in script
    assert "Nodi-${VERSION}.zip" in script


# --- Cornix opt-in ----------------------------------------------------------
def test_cornix_defaults_off_in_config_and_monitor():
    cfg = config_from_dict({})
    assert cfg.cornix.enabled is False
    assert CornixSettings().enabled is False
    assert cfg.to_dict()["cornix"]["enabled"] is False
    # Explicit opt-in still works and round-trips.
    on = config_from_dict({"cornix": {"enabled": True, "poll_ms": 30}})
    assert on.cornix.enabled is True
    assert on.cornix.poll_ms == 30


def test_cornix_off_by_default_never_opens_raw_hid(make):
    opened = []

    def factory():  # pragma: no cover - must never be called while disabled
        opened.append(1)
        raise AssertionError("Raw HID transport must not be opened while Cornix is disabled")

    monitor = CornixMonitor(CornixSettings(), transport_factory=factory)
    monitor.start()
    assert monitor.running is False
    monitor.close()
    assert opened == []

    ctrl, _cursor, sim = make(Config(), cornix_monitor=monitor, has_saved=True)
    sim.hold(0.0, 0.0, 0.3)
    assert ctrl.state == State.RUNNING
    assert monitor.running is False
    assert ctrl.cornix_status == "Cornix: off"
    assert ctrl.cornix_locked is False
    assert opened == []


def test_enabling_cornix_runtime_configures_and_starts_monitor(make):
    class FakeMonitor:
        def __init__(self):
            self.running = False
            self.configured = []
            self.started = 0

        def configure(self, settings):
            self.configured.append(settings)
            if not settings.enabled:
                self.running = False

        def start(self):
            self.started += 1
            self.running = True

        def close(self):
            self.running = False

        def set_fine_eligible(self, _eligible):
            pass

        def status_label(self):
            return "Cornix: on" if self.running else "Cornix: off"

    monitor = FakeMonitor()
    ctrl, _cursor, sim = make(Config(), cornix_monitor=monitor, has_saved=True)
    assert monitor.started == 0
    sim.frame(Pose(0.0, 0.0))
    assert monitor.started == 0
    ctrl.request_set_cornix(True)
    assert ctrl.config.cornix.enabled is True
    assert monitor.configured[-1].enabled is True
    assert monitor.started == 1
    sim.frame(Pose(0.0, 0.0))
    ctrl.request_set_cornix(False)
    assert ctrl.config.cornix.enabled is False
    assert monitor.configured[-1].enabled is False
    assert ctrl.cornix_status == "Cornix: off"


def test_save_cornix_enabled_preserves_other_fields_and_unknown_keys(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "gain_x": 1.4,
                "note": "mine",
                "cornix": {"poll_ms": 33, "hold_ms": 77, "extra": "keep"},
            }
        )
    )
    save_cornix_enabled(True, path)
    data = json.loads(path.read_text())
    assert data["gain_x"] == 1.4 and data["note"] == "mine"
    assert data["cornix"] == {
        "poll_ms": 33,
        "hold_ms": 77,
        "extra": "keep",
        "enabled": True,
    }
    assert load_config(path).cornix.enabled is True
    save_cornix_enabled(False, path)
    assert load_config(path).cornix.enabled is False


# --- click trigger / click output config -----------------------------------
def test_click_settings_defaults_validation_and_save(tmp_path):
    cfg = config_from_dict({})
    assert cfg.click_triggers.enabled is False
    assert cfg.click_output.enabled is True

    custom = config_from_dict(
        {"click_triggers": {"enabled": True}, "click_output": {"enabled": False}}
    )
    assert custom.click_triggers.enabled is True
    assert custom.click_output.enabled is False
    with pytest.raises(ConfigError):
        config_from_dict({"click_triggers": {"enabled": "yes"}})
    with pytest.raises(ConfigError):
        config_from_dict({"click_output": {"enabled": 1}})
    with pytest.raises(ConfigError):
        config_from_dict({"click_output": []})

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "gain_y": 0.9,
                "note": "keep",
                "click_triggers": {"extra": 1},
                "click_output": {"note": "mine"},
            }
        )
    )
    save_click_triggers_enabled(True, path)
    save_click_output_enabled(False, path)
    data = json.loads(path.read_text())
    assert data["gain_y"] == 0.9 and data["note"] == "keep"
    assert data["click_triggers"] == {"extra": 1, "enabled": True}
    assert data["click_output"] == {"note": "mine", "enabled": False}
    assert load_config(path).click_triggers.enabled is True
    assert load_config(path).click_output.enabled is False


def test_cli_cornix_and_click_flags():
    from nodi.cli import build_parser, overrides_from_args

    defaults = build_parser().parse_args([])
    assert overrides_from_args(defaults).cornix_enabled is None
    assert overrides_from_args(defaults).click_triggers_enabled is None
    assert overrides_from_args(defaults).click_output_enabled is None

    on = overrides_from_args(build_parser().parse_args(["--cornix", "--click-triggers"]))
    assert on.cornix_enabled is True
    assert on.click_triggers_enabled is True
    base = Config(cornix=CornixSettings(enabled=False))
    applied = on.apply(base)
    assert applied.cornix.enabled is True
    assert applied.click_triggers.enabled is True

    off = overrides_from_args(
        build_parser().parse_args(["--no-cornix", "--no-click-triggers", "--no-click-output"])
    )
    assert off.cornix_enabled is False
    assert off.click_triggers_enabled is False
    assert off.click_output_enabled is False
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--cornix", "--no-cornix"])


# --- mouse trigger bindings -------------------------------------------------
def test_mouse_binding_parse_signature_and_config_round_trip(tmp_path):
    left = parse_hotkey("mouse-left")
    assert left is not None and left.is_mouse and left.label == "左クリック"
    assert left.mouse_button == 0
    assert parse_hotkey("左クリック") == left
    assert parse_hotkey("right-click").label == "右クリック"
    assert parse_hotkey("mouse-middle").label == "中クリック"
    assert parse_hotkey("mouse-4").label == "マウス4"
    assert parse_mouse_trigger(0).signature == (1, 0, 0)
    assert parse_mouse_trigger(0).signature != parse_hotkey("F13").signature
    assert parse_mouse_trigger(0).matches_mouse(0) is True
    assert parse_mouse_trigger(0).matches(4, 0) is False
    with pytest.raises(HotkeyError):
        parse_mouse_trigger(9)

    specs = default_shortcut_specs()
    specs["recenter"] = "mouse-left"
    hk = HotkeyConfig.from_action_specs(specs)
    assert hk.recenter == "左クリック"
    assert hk.bindings().recenter.mouse_button == 0
    # Mouse and keyboard bindings never collide, but two mouse actions do.
    conflict_specs = {
        **default_shortcut_specs(),
        "recenter": "左クリック",
        "calibrate": "左クリック",
    }
    with pytest.raises(ConfigError, match="conflicts"):
        HotkeyConfig.from_action_specs(conflict_specs)
    mixed = HotkeyConfig.from_action_specs(
        {**default_shortcut_specs(), "recenter": "左クリック", "calibrate": "F16"}
    )
    assert mixed.recenter == "左クリック" and mixed.calibrate == "F16"

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"gain_x": 1.2, "note": "keep"}))
    save_hotkeys(hk, path)
    data = json.loads(path.read_text())
    assert data["gain_x"] == 1.2 and data["note"] == "keep"
    assert data["hotkeys"]["bindings"]["recenter"] == "左クリック"
    assert load_config(path).hotkeys.recenter == "左クリック"


def test_global_hotkey_mouse_triggers_disabled_by_default_and_opt_in():
    binding = HotkeyBinding(keycode=0, modifiers=0, label="左クリック", mouse_button=0)
    bindings = HotkeyBindings(bindings={"recenter": binding, "fine-mode": binding})
    fired = []
    hold = []
    gh = GlobalHotkey(
        on_action=fired.append,
        hold_handlers={"fine-mode": lambda active: hold.append(active)},
        bindings=bindings,
    )
    assert gh.mouse_triggers_enabled is False
    assert gh.dispatch_mouse(0) is None
    assert fired == []

    # Opting in allows mouse triggers; the first matching action wins.
    gh2 = GlobalHotkey(
        on_action=fired.append,
        hold_handlers={"fine-mode": lambda active: hold.append(active)},
        bindings=HotkeyBindings(bindings={"recenter": binding}),
        mouse_triggers_enabled=True,
    )
    assert gh2.dispatch_mouse(0) == "recenter"
    assert fired == ["recenter"]
    assert gh2.dispatch_mouse(1) is None
    gh2.set_mouse_triggers_enabled(False)
    assert gh2.dispatch_mouse(0) is None

    # Hold-to-fine also works from a mouse button and releases on mouse up.
    gh3 = GlobalHotkey(
        on_action=fired.append,
        hold_handlers={"fine-mode": lambda active: hold.append(active)},
        bindings=HotkeyBindings(bindings={"fine-mode": binding}),
        mouse_triggers_enabled=True,
    )
    assert gh3.dispatch_mouse(0) == "fine_mode"
    assert hold == [True]
    assert gh3.dispatch_mouse(0) == "fine_mode"  # already held
    assert gh3.dispatch_mouse_up(0) == "fine_mode_off"
    assert hold == [True, False]


def test_shortcut_recorder_mouse_requires_opt_in_and_detects_conflicts():
    specs = default_shortcut_specs()
    disabled = ShortcutRecorder("recenter", specs)
    result = disabled.mouse_pressed(0)
    assert result.status == RECORDER_ERROR
    assert "オフ" in result.message

    enabled = ShortcutRecorder("recenter", specs, mouse_triggers_enabled=True)
    assigned = enabled.mouse_pressed(0)
    assert assigned.status == RECORDER_ASSIGNED
    assert assigned.spec == "左クリック"
    assert assigned.preview == "左クリック"

    conflict_specs = {**specs, "calibrate": "左クリック"}
    conflicting = ShortcutRecorder(
        "recenter", conflict_specs, mouse_triggers_enabled=True
    ).mouse_pressed(0)
    assert conflicting.status == RECORDER_CONFLICT
    assert conflicting.conflict_action_id == "calibrate"
    assert "5点位置合わせ" in conflicting.message


def test_shortcut_rows_include_general_click_commands():
    ids = [info.action_id for info in SHORTCUT_ACTION_BY_ID.values()]
    for action_id in ("left-click", "right-click", "middle-click"):
        assert action_id in HOTKEY_ACTION_IDS
        assert action_id in TRIGGER_ACTIONS
        assert action_id in ids
        assert SHORTCUT_ACTION_BY_ID[action_id].advanced is False
    rows = {row.action_id: row for row in shortcut_rows(Config().hotkeys)}
    assert rows["left-click"].display == "未設定"
    assert rows["right-click"].display == "未設定"
    assert rows["middle-click"].display == "未設定"


# --- click output emitter and controller ------------------------------------
class _FakeLocation:
    x = 321.0
    y = 222.0


class _FakeQuartz:
    kCGEventLeftMouseDown = 1
    kCGEventLeftMouseUp = 2
    kCGEventRightMouseDown = 3
    kCGEventRightMouseUp = 4
    kCGEventOtherMouseDown = 25
    kCGEventOtherMouseUp = 26
    kCGMouseButtonLeft = 0
    kCGMouseButtonRight = 1
    kCGMouseButtonCenter = 2
    kCGHIDEventTap = 0
    kCGEventSourceUserData = 42

    def __init__(self):
        self.posted = []
        self.made = []
        self.fields = []

    def CGEventCreate(self, _source):
        return object()

    def CGEventGetLocation(self, _event):
        return _FakeLocation()

    def CGEventCreateMouseEvent(self, _source, event_type, point, button):
        event = {"type": event_type, "point": point, "button": button, "fields": []}
        self.made.append(event)
        return event

    def CGEventSetIntegerValueField(self, event, field, value):
        event["fields"].append((field, value))
        self.fields.append((field, value))

    def CGEventPost(self, tap, event):
        self.posted.append((tap, event))


def test_click_emitter_posts_marked_down_up_pairs_at_cursor():
    for button, expected_types in (
        (0, (1, 2)),
        (1, (3, 4)),
        (2, (25, 26)),
    ):
        q = _FakeQuartz()
        emitter = ClickEmitter(trusted_checker=lambda: True, quartz=q, sleep=lambda _s: None)
        assert emitter.emit(button) is None
        assert [event["type"] for _, event in q.posted] == list(expected_types)
        assert all(point == (321.0, 222.0) for _, event in q.posted for point in [event["point"]])
        assert q.fields == [
            (42, clicker.SELF_GENERATED_EVENT_USER_DATA),
            (42, clicker.SELF_GENERATED_EVENT_USER_DATA),
        ]
        assert all(tap == 0 for tap, _ in q.posted)
    emitter = ClickEmitter(
        trusted_checker=lambda: True, quartz=_FakeQuartz(), sleep=lambda _s: None
    )
    assert emitter.emit(9)


def test_click_emitter_without_accessibility_warns_and_invokes_nothing():
    q = _FakeQuartz()
    emitter = ClickEmitter(trusted_checker=lambda: False, quartz=q, sleep=lambda _s: None)
    assert emitter.emit(0) == "no Accessibility permission"
    assert q.posted == []
    assert emitter.emit(0) == "no Accessibility permission"


def test_controller_click_output_toggle_warning_and_dispatch(make):
    q = _FakeQuartz()
    emitter = ClickEmitter(trusted_checker=lambda: True, quartz=q, sleep=lambda _s: None)
    ctrl, _cursor, sim = make(_fast_config(), has_saved=True, click_emitter=emitter)
    assert dispatch_command(ctrl, "left-click") == "ok: left-click"
    assert dispatch_command(ctrl, "right-click") == "ok: right-click"
    assert dispatch_command(ctrl, "middle-click") == "ok: middle-click"
    assert len(q.posted) == 6
    assert ctrl.click_status == "Click: on"

    # Disabling click output makes the click commands no-ops with an error reply.
    ctrl.request_set_click_output(False)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.click_output.enabled is False
    assert dispatch_command(ctrl, "left-click") == "error: left-click is disabled"
    assert len(q.posted) == 6
    assert ctrl.click_status == "Click: off"
    ctrl.request_set_click_output(True)
    sim.frame(Pose(0.0, 0.0))
    assert dispatch_command(ctrl, "left-click") == "ok: left-click"
    assert len(q.posted) == 8

    # Missing Accessibility permission disables only click output and keeps tracking alive.
    denied_emitter = ClickEmitter(
        trusted_checker=lambda: False, quartz=_FakeQuartz(), sleep=lambda _s: None
    )
    denied, cursor, denied_sim = make(
        _fast_config(), has_saved=True, click_emitter=denied_emitter
    )
    assert denied.request_click(0) is False
    assert denied.click_warning == "no Accessibility permission"
    assert denied.click_status.startswith("⚠️ Click: unavailable")
    denied_sim.hold(0.1, 0.0, 0.3)
    assert denied.state == State.RUNNING
    assert len(cursor.moves) > 0


def test_snapshot_click_caption_shows_disabled_and_permission_warnings(make):
    from nodi.permissions import PermissionSnapshot

    ctrl, _cursor, _sim = make(_fast_config(), has_saved=True)
    snap = build_window_snapshot(
        ctrl,
        permissions=PermissionSnapshot(camera="authorized", accessibility=True),
    )
    assert "左・右・中クリック" in snap.click_caption
    assert snap.click_output_enabled is True

    denied = build_window_snapshot(
        ctrl,
        permissions=PermissionSnapshot(camera="authorized", accessibility=False),
    )
    assert "アクセシビリティ権限がない" in denied.click_caption

    off_ctrl, _cursor2, _sim2 = make(
        _fast_config(click_output=ClickOutputConfig(enabled=False)),
        has_saved=True,
    )
    off = build_window_snapshot(off_ctrl)
    assert off.click_output_enabled is False
    assert off.click_caption.startswith("クリック出力はオフ")


def test_self_generated_click_events_do_not_trigger_input_guard():
    class FakeEvent:
        def __init__(self, event_type, dx=0.0, dy=0.0, cg=None):
            self._type = event_type
            self._dx = dx
            self._dy = dy
            self._cg = cg

        def type(self):
            return self._type

        def deltaX(self):
            return self._dx

        def deltaY(self):
            return self._dy

        def CGEvent(self):
            return self._cg

    class FakeQuartz:
        kCGEventSourceUserData = 42

        @staticmethod
        def CGEventGetIntegerValueField(_cg, _field):
            return clicker.SELF_GENERATED_EVENT_USER_DATA

    import sys
    import types

    fake_q = types.ModuleType("Quartz")
    fake_q.CGEventGetIntegerValueField = FakeQuartz.CGEventGetIntegerValueField
    fake_q.kCGEventSourceUserData = 42
    previous = sys.modules.get("Quartz")
    sys.modules["Quartz"] = fake_q
    try:
        clock = [100.0]
        guard = InputGuardMonitor(
            InputGuardSettings(enabled=True, timeout_ms=2000.0),
            clock=lambda: clock[0],
        )
        # A normal external click still counts (NSEventTypeLeftMouseDown = 1).
        assert guard.handle_event(FakeEvent(1)) is True
        # Nodi's tagged synthesized click is ignored.
        assert guard.handle_event(FakeEvent(1, cg=object())) is False
        # The short suppression window also ignores untagged events while posting.
        guard.suppress_briefly(0.2)
        assert guard.handle_event(FakeEvent(1)) is False
        clock[0] += 0.3
        assert guard.handle_event(FakeEvent(1)) is True
    finally:
        if previous is None:
            sys.modules.pop("Quartz", None)
        else:
            sys.modules["Quartz"] = previous


def test_controller_click_suppresses_input_guard(make):
    class FakeGuard:
        def __init__(self):
            self.suppressed = []

        def set_on_input(self, _callback):
            pass

        def suppress_briefly(self, seconds=0.2):
            self.suppressed.append(seconds)

        @property
        def warning(self):
            return None

    guard = FakeGuard()
    q = _FakeQuartz()
    emitter = ClickEmitter(trusted_checker=lambda: True, quartz=q, sleep=lambda _s: None)
    ctrl, _cursor, _sim = make(
        _fast_config(),
        has_saved=True,
        input_guard_monitor=guard,
        click_emitter=emitter,
    )
    assert ctrl.request_click(0) is True
    assert guard.suppressed == [0.25]


# --- UI integration ---------------------------------------------------------
def test_gui_has_cornix_click_toggles_and_hides_optional_permission_when_cornix_off(
    tmp_path, make
):
    AppKit = pytest.importorskip("AppKit")
    from nodi.main_window import create_main_window

    app = AppKit.NSApplication.sharedApplication()
    assert app is not None
    ctrl, _cursor, _sim = make(Config(), has_saved=True)
    created = []

    def factory(actions):
        window = create_main_window(actions)
        created.append(window)
        window.apply(build_window_snapshot(ctrl))
        return window

    app_obj = NodiApp(
        ctrl, _Loop(), tmp_path / "config.json", lambda: (Config(), True), window_factory=factory
    )
    assert app_obj.show_main_window() is True
    window = created[0]
    assert set(window._switches) >= {"cornix", "click_triggers", "click_output"}
    assert window._switches["cornix"][0].is_on() is False
    assert window._switches["click_triggers"][0].is_on() is False
    assert window._switches["click_output"][0].is_on() is True
    assert window._switches["cornix"][0].accessibilityLabel() == (
        "Cornix / Vial Raw HID 連携を有効にする"
    )

    # Default cornix off hides the optional Input Monitoring permission row.
    assert window._permission_row_views["camera"][0].isHidden() is False
    assert window._permission_row_views["accessibility"][0].isHidden() is False
    assert window._permission_row_views["input_monitoring"][0].isHidden() is True
    assert window._optional_permission_note.isHidden() is True

    # Enabling Cornix shows the optional permission row and note immediately.
    ctrl2, _cursor2, _sim2 = make(
        Config(cornix=CornixSettings(enabled=True)), has_saved=True
    )
    window.apply(build_window_snapshot(ctrl2))
    assert window._permission_row_views["input_monitoring"][0].isHidden() is False
    assert window._optional_permission_note.isHidden() is False


def test_app_toggles_persist_click_and_cornix_settings(tmp_path, make):
    ctrl, _cursor, _sim = make(Config(), has_saved=True)
    path = tmp_path / "config.json"
    app = NodiApp(
        ctrl, _Loop(), path, lambda: load_config_state(path), window_factory=lambda _a: None
    )
    app._set_cornix(True)
    app._set_click_triggers(True)
    app._set_click_output(False)
    ctrl.request_set_cornix(True)  # no-op; config already updated in memory
    data = json.loads(path.read_text())
    assert data["cornix"]["enabled"] is True
    assert data["click_triggers"]["enabled"] is True
    assert data["click_output"]["enabled"] is False
    assert ctrl.config.cornix.enabled is True
    assert ctrl.config.click_triggers.enabled is True
    assert ctrl.config.click_output.enabled is False
    assert app._hotkey.mouse_triggers_enabled is True
    app._on_reload(None)
    assert ctrl.config.cornix.enabled is True
    assert ctrl.config.click_triggers.enabled is True
    assert ctrl.config.click_output.enabled is False


def test_gui_listen_recorder_supports_mouse_and_updates_button(monkeypatch):
    AppKit = pytest.importorskip("AppKit")
    from nodi.main_window import ShortcutRecorderSheet, create_main_window
    from nodi.ui_model import WindowActions

    app = AppKit.NSApplication.sharedApplication()
    assert app is not None
    ctrl = Controller(
        Config(click_triggers=ClickTriggerConfig(enabled=True)),
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    saved = []

    def noop(*_args, **_kwargs):
        return None

    actions = WindowActions(
        toggle_pause=noop,
        set_magnet=noop,
        set_guard=noop,
        set_fine_mode=noop,
        simple_calibrate=noop,
        recenter=noop,
        full_calibrate=noop,
        reload_config=noop,
        open_config=noop,
        quit=noop,
        open_privacy_settings=lambda _key: True,
        open_project=noop,
        save_shortcuts=lambda specs: saved.append(dict(specs)),
    )
    window = create_main_window(actions)
    window.apply(build_window_snapshot(ctrl))
    window.select_page("shortcuts")
    assert window._shortcut_buttons["left-click"].title() == "Listen"
    monkeypatch.setattr(ShortcutRecorderSheet, "show", lambda self, parent=None: None)

    sheet = window._open_recorder("recenter")
    assert sheet is not None
    assert "Listen" in sheet.instruction_text()
    assert window._shortcut_buttons["recenter"].title() == "Listen 中…"

    preview = sheet.handle_modifiers(1 << 18)  # ⌃
    assert preview is not None and preview.preview == "⌃"
    assigned = sheet.handle_mouse(0)
    assert assigned is not None and assigned.status == RECORDER_ASSIGNED
    assert sheet.is_open() is False
    assert saved[-1]["recenter"] == "左クリック"
    assert window._shortcut_keycaps["recenter"].text() == "左クリック"
    assert window._shortcut_buttons["recenter"].title() == "Listen"

    # With click triggers off, mouse Listen reports a clear error and stays open.
    ctrl_off = Controller(
        Config(click_triggers=ClickTriggerConfig(enabled=False)),
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    window.apply(build_window_snapshot(ctrl_off))
    sheet2 = window._open_recorder("recenter")
    denied = sheet2.handle_mouse(1)
    assert denied is not None and denied.status == RECORDER_ERROR
    assert "オフ" in sheet2.message_text()
    assert sheet2.is_open() is True
    sheet2.onCancel_(None)


def test_click_bindings_dispatch_through_background_trigger(make, tmp_path):
    class Loop:
        stopped = False

    q = _FakeQuartz()
    emitter = ClickEmitter(trusted_checker=lambda: True, quartz=q, sleep=lambda _s: None)
    ctrl, _cursor, sim = make(_fast_config(), has_saved=True, click_emitter=emitter)
    specs = default_shortcut_specs()
    specs["left-click"] = "F18"
    specs["right-click"] = "F19"
    ctrl.request_set_hotkeys(HotkeyConfig.from_action_specs(specs))
    sim.frame(Pose(0.0, 0.0))
    app = NodiApp(ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True))
    app._hotkey.set_bindings(ctrl.config.hotkeys.bindings())
    assert app._hotkey.dispatch(79, 0) == "left_click"  # F18
    assert app._hotkey.dispatch(80, 0) == "right_click"  # F19
    assert len(q.posted) == 4
