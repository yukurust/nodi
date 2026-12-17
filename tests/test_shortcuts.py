"""Shortcut model, recording logic, config persistence and live dispatch."""

import json

import pytest

from nodi.app import NodiApp
from nodi.config import Config, HotkeyConfig, config_from_dict, load_config_state
from nodi.controller import State
from nodi.hotkey import (
    DEFAULT_HOTKEY_SPECS,
    FLAG_CONTROL,
    FLAG_OPTION,
    FLAG_SHIFT,
    HOTKEY_ACTION_IDS,
    GlobalHotkey,
    HotkeyBinding,
    HotkeyBindings,
    parse_hotkey,
)
from nodi.input_guard import InputGuardSettings
from nodi.magnet import MagnetSettings
from nodi.pose import Pose
from nodi.ui_model import (
    RECORDER_ASSIGNED,
    RECORDER_CANCELLED,
    RECORDER_CLEARED,
    RECORDER_CONFLICT,
    RECORDER_ERROR,
    RECORDER_IGNORED,
    RECORDER_PREVIEW,
    SHORTCUT_ACTION_BY_ID,
    SHORTCUT_ACTION_INFOS,
    ShortcutRecorder,
    build_window_snapshot,
    canonical_shortcut_spec,
    default_shortcut_specs,
    filter_sidebar_categories,
    normalize_shortcut_specs,
    resolve_shortcut_conflict,
    shortcut_conflict,
    shortcut_rows,
)

ALL3 = FLAG_CONTROL | FLAG_OPTION | (1 << 20)  # ⌃⌥⌘


class Loop:
    stopped = False


def _default_specs():
    return default_shortcut_specs()


def test_action_infos_cover_every_action_once_with_friendly_labels():
    ids = [info.action_id for info in SHORTCUT_ACTION_INFOS]
    assert len(ids) == len(set(ids))
    assert set(ids) == set(HOTKEY_ACTION_IDS)
    for action_id in HOTKEY_ACTION_IDS:
        info = SHORTCUT_ACTION_BY_ID[action_id]
        assert info.title and info.description and info.symbol
    rows = shortcut_rows(Config().hotkeys)
    by_id = {row.action_id: row for row in rows}
    assert by_id["toggle-pause"].title == "一時停止 / 再開"
    assert by_id["simple-calibrate"].title == "簡易位置合わせ"
    assert by_id["recenter"].title == "リセンター"
    assert by_id["calibrate"].title == "5点位置合わせ"
    assert by_id["toggle-magnet"].title == "マグネット吸着の切替"
    assert by_id["toggle-guard"].title == "入力ガードの切替"
    assert by_id["fine-mode"].title == "微調整モード（押している間）"
    assert by_id["toggle-pause"].display == "⌃⌥⌘H"
    assert by_id["fine-mode"].display == "⌃⌥⌘F"
    assert by_id["calibrate"].display == "未設定"
    assert by_id["calibrate"].shortcut == ""
    assert by_id["toggle-guard"].advanced is False
    assert by_id["guard-on"].advanced is True
    assert by_id["fine-mode"].is_default is True
    mapped = shortcut_rows(
        HotkeyConfig.from_action_specs({"recenter": "f19", "calibrate": "F16"})
    )
    mapped_by_id = {row.action_id: row for row in mapped}
    assert mapped_by_id["recenter"].display == "F19"
    assert mapped_by_id["recenter"].is_default is False
    assert mapped_by_id["calibrate"].display == "F16"


def test_sidebar_search_finds_the_shortcuts_page():
    assert "shortcuts" in filter_sidebar_categories("")
    assert filter_sidebar_categories("ショートカット") == ("shortcuts",)
    assert filter_sidebar_categories("キーボード") == ("shortcuts",)
    assert filter_sidebar_categories("keyboard") == ("shortcuts",)
    assert filter_sidebar_categories("ホットキー") == ("shortcuts",)
    assert filter_sidebar_categories("割り当て") == ("shortcuts",)


def test_window_snapshot_contains_shortcut_rows_and_warnings(make):
    ctrl, _cursor, _sim = make(has_saved=True)
    snap = build_window_snapshot(ctrl)
    assert len(snap.shortcuts) == len(HOTKEY_ACTION_IDS)
    assert snap.shortcut_warning == ""
    by_id = {row.action_id: row for row in snap.shortcuts}
    assert by_id["recenter"].shortcut == "⌃⌥⌘R"
    assert by_id["guard-on"].shortcut == ""

    bad_cfg = config_from_dict({"hotkeys": {"pause": "c", "extra_action": "F13"}})
    bad_ctrl, _c2, _s2 = make(bad_cfg, has_saved=True)
    bad_snap = build_window_snapshot(bad_ctrl)
    assert bad_snap.shortcut_warning
    assert len(bad_snap.shortcut_warning.split(" / ")) == 2


def test_canonical_specs_and_defaults_helpers():
    assert canonical_shortcut_spec("f19") == "F19"
    assert canonical_shortcut_spec("none") == ""
    assert canonical_shortcut_spec("c") == ""
    assert default_shortcut_specs()["toggle-pause"] == "⌃⌥⌘H"
    assert default_shortcut_specs()["calibrate"] == ""
    normalized = normalize_shortcut_specs({"recenter": "ctrl+shift+r", "toggle-magnet": "none"})
    assert normalized["recenter"] == "⌃⇧R"
    assert normalized["toggle-magnet"] == ""
    assert set(normalized) == set(HOTKEY_ACTION_IDS)
    assert DEFAULT_HOTKEY_SPECS["fine-mode"] == "⌃⌥⌘F"


def test_recorder_modifier_only_previews_but_does_not_commit():
    recorder = ShortcutRecorder("recenter", _default_specs())
    result = recorder.modifiers_changed(FLAG_CONTROL | FLAG_OPTION)
    assert result.status == RECORDER_PREVIEW
    assert result.preview == "⌃⌥"
    assert result.spec == ""
    assert "修飾キー" in result.message
    assert recorder.current_spec == "⌃⌥⌘R"
    released = recorder.modifiers_changed(0)
    assert released.status == RECORDER_PREVIEW
    assert released.preview == "" and released.message == ""
    assert recorder.current_spec == "⌃⌥⌘R"


def test_recorder_valid_combos_and_standalone_function_keys():
    recorder = ShortcutRecorder("recenter", _default_specs())
    # ⌃⇧R does not conflict with anything.
    result = recorder.key_pressed(15, FLAG_CONTROL | FLAG_SHIFT)  # kVK_ANSI_R
    assert result.status == RECORDER_ASSIGNED
    assert result.spec == "⌃⇧R"
    assert result.preview == "⌃⇧R"
    assert result.message == ""
    assert recorder.resolved_for(result.spec)["recenter"] == "⌃⇧R"
    assert recorder.resolved_for(result.spec)["simple-calibrate"] == "⌃⌥⌘C"

    calibrate = ShortcutRecorder("calibrate", _default_specs())
    f_key = calibrate.key_pressed(105, 0)  # kVK_F13
    assert f_key.status == RECORDER_ASSIGNED
    assert f_key.spec == "F13"
    f20 = calibrate.key_pressed(90, 0)  # kVK_F20
    assert f20.spec == "F20"

    # Reassigning the same key to the same action is not a conflict.
    pause = ShortcutRecorder("toggle-pause", _default_specs())
    same = pause.key_pressed(4, ALL3)  # kVK_ANSI_H
    assert same.status == RECORDER_ASSIGNED
    assert same.spec == "⌃⌥⌘H"


@pytest.mark.parametrize(
    "keycode,flags",
    [
        (0, 0),  # plain "A"
        (8, 0),  # plain "C"
        (49, 0),  # plain space
        (123, 0),  # plain arrow key
    ],
)
def test_recorder_rejects_unmodified_regular_keys_with_friendly_tips(keycode, flags):
    recorder = ShortcutRecorder("recenter", _default_specs())
    result = recorder.key_pressed(keycode, flags)
    assert result.status == RECORDER_ERROR
    assert result.spec == ""
    assert "単独" in result.message
    assert "F13" in result.message
    assert result.preview


def test_recorder_reports_unknown_keys_without_crashing():
    recorder = ShortcutRecorder("recenter", _default_specs())
    result = recorder.key_pressed(9999, ALL3)
    assert result.status == RECORDER_ERROR
    assert "使えません" in result.message
    assert result.spec == ""


def test_recorder_escape_cancel_delete_clear_and_repeat_ignore():
    recorder = ShortcutRecorder("toggle-pause", _default_specs())
    assert recorder.key_pressed(53, 0).status == RECORDER_CANCELLED  # Esc
    cleared = recorder.key_pressed(51, 0)  # Delete / Backspace
    assert cleared.status == RECORDER_CLEARED
    assert cleared.spec == ""
    assert cleared.preview == "未設定"
    assert recorder.key_pressed(117, 0).status == RECORDER_CLEARED  # Forward delete
    assert recorder.key_pressed(4, ALL3, is_repeat=True).status == RECORDER_IGNORED
    # Delete with a modifier is a valid binding rather than a clear.
    with_modifier = recorder.key_pressed(51, FLAG_CONTROL)
    assert with_modifier.status == RECORDER_ASSIGNED
    assert with_modifier.spec == "⌃⌫"


def test_recorder_conflict_warns_and_resolves_by_unassigning_the_other_action():
    specs = _default_specs()
    recorder = ShortcutRecorder("recenter", specs)
    result = recorder.key_pressed(8, ALL3)  # ⌃⌥⌘C belongs to simple-calibrate
    assert result.status == RECORDER_CONFLICT
    assert result.spec == "⌃⌥⌘C"
    assert result.conflict_action_id == "simple-calibrate"
    assert result.conflict_title == "簡易位置合わせ"
    assert "簡易位置合わせ" in result.message
    assert "未割り当て" in result.message
    # The recorder does not mutate its specs until the user resolves the conflict.
    assert recorder.current_spec == "⌃⌥⌘R"

    assert shortcut_conflict(specs, "recenter", "⌃⌥⌘C") == (
        "simple-calibrate",
        "簡易位置合わせ",
    )
    assert shortcut_conflict(specs, "simple-calibrate", "⌃⌥⌘C") is None  # same action
    assert shortcut_conflict(specs, "calibrate", "F13") is None
    resolved = resolve_shortcut_conflict(specs, "recenter", "⌃⌥⌘C")
    assert resolved["recenter"] == "⌃⌥⌘C"
    assert resolved["simple-calibrate"] == ""
    assert resolved["toggle-pause"] == "⌃⌥⌘H"
    assert resolved["fine-mode"] == "⌃⌥⌘F"
    assert recorder.resolved_for("⌃⌥⌘C") == resolved


def test_resolve_shortcut_conflict_clears_on_empty_and_normalizes():
    specs = _default_specs()
    cleared = resolve_shortcut_conflict(specs, "recenter", "")
    assert cleared["recenter"] == ""
    assert cleared["simple-calibrate"] == "⌃⌥⌘C"
    normalized = resolve_shortcut_conflict(specs, "calibrate", "f19")
    assert normalized["calibrate"] == "F19"
    # F19 was not assigned by default; nothing else is cleared.
    assert normalized["fine-mode"] == "⌃⌥⌘F"


def _make_app(tmp_path, make, config=None):
    kwargs = {}
    ctrl, _cursor, sim = make(config or Config(), has_saved=True, **kwargs)
    path = tmp_path / "config.json"
    return ctrl, sim, NodiApp(ctrl, Loop(), path, lambda: (ctrl.config, True)), path


def _custom_binding():
    return HotkeyBinding(
        keycode=110,
        modifiers=FLAG_CONTROL | FLAG_SHIFT,
        label="⌃⇧F10",
    )


def test_key_press_fires_every_action_through_the_app(tmp_path, make):
    binding = _custom_binding()
    modifiers = FLAG_CONTROL | FLAG_SHIFT
    keycode = 110

    def fresh(config=None):
        ctrl, sim, app, _path = _make_app(tmp_path, make, config)
        app._hotkey.set_bindings(HotkeyBindings(bindings={}))
        return ctrl, sim, app

    # Pause/resume toggle and one-shot pause/resume.
    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"toggle-pause": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "pause"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    app._hotkey.dispatch(keycode, modifiers)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"pause": binding}))
    app._hotkey.dispatch(keycode, modifiers)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"resume": binding}))
    ctrl.request_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    assert app._hotkey.dispatch(keycode, modifiers) == "resume"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RUNNING

    # Alignment commands.
    for action_id, expected_return, expected_state in (
        ("simple-calibrate", "simple_calibrate", State.SIMPLE_CALIBRATING),
        ("recenter", "recenter", State.RECENTERING),
        ("calibrate", "calibrate", State.CALIBRATING),
    ):
        ctrl, sim, app = fresh()
        app._hotkey.set_bindings(HotkeyBindings(bindings={action_id: binding}))
        assert app._hotkey.dispatch(keycode, modifiers) == expected_return
        sim.frame(Pose(0.0, 0.0))
        assert ctrl.state == expected_state

    # Magnet commands.
    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"toggle-magnet": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "magnet_toggle"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is False
    app._hotkey.dispatch(keycode, modifiers)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is True

    ctrl, sim, app = fresh(Config(magnet=MagnetSettings(enabled=False)))
    app._hotkey.set_bindings(HotkeyBindings(bindings={"magnet-on": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "magnet-on"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is True

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"magnet-off": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "magnet-off"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is False

    # Input guard commands.
    ctrl, sim, app = fresh(Config(input_guard=InputGuardSettings(enabled=False)))
    app._hotkey.set_bindings(HotkeyBindings(bindings={"guard-on": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "guard-on"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is True

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"toggle-guard": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "toggle-guard"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is False

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"guard-off": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "guard-off"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.config.input_guard.enabled is False

    # Fine mode one-shot commands and hold action.
    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"fine-on": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "fine-on"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is True

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"fine-off": binding}))
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is True
    assert app._hotkey.dispatch(keycode, modifiers) == "fine-off"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is False

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"toggle-fine": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "toggle-fine"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is True
    app._hotkey.dispatch(keycode, modifiers)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is False

    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"fine-mode": binding}))
    assert app._hotkey.dispatch(keycode, modifiers) == "fine_mode"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is True
    # Repeats while held are ignored; release turns fine mode off again.
    assert app._hotkey.dispatch(keycode, modifiers, is_repeat=True) is None
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is True
    assert app._hotkey.dispatch_key_up(keycode, modifiers) == "fine_mode_off"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is False

    # Hold-to-slow does not stick while paused; releasing is harmless.
    ctrl, sim, app = fresh()
    app._hotkey.set_bindings(HotkeyBindings(bindings={"fine-mode": binding}))
    ctrl.request_pause()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    assert app._hotkey.dispatch(keycode, modifiers) == "fine_mode"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is False
    assert app._hotkey.dispatch_key_up(keycode, modifiers) == "fine_mode_off"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active is False


def test_app_save_shortcuts_persists_preserves_fields_and_applies_live(tmp_path, make):
    ctrl, sim, app, path = _make_app(tmp_path, make)
    path.write_text(
        json.dumps(
            {
                "gain_x": 1.3,
                "note": "mine",
                "magnet": {"enabled": True, "radius_px": 25},
                "hotkeys": {"pause": "F13", "simple_calibrate": "F14"},
            }
        )
    )
    app._reload_config = lambda: load_config_state(path)
    # Runtime-only toggles made in the GUI must survive a shortcut save.
    ctrl.request_set_magnet(False)
    ctrl.request_set_input_guard(False)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is False
    assert ctrl.config.input_guard.enabled is False
    specs = default_shortcut_specs()
    specs["recenter"] = "f19"
    specs["guard-on"] = "ctrl+shift+g"
    assert app._save_shortcuts(specs) is None
    assert ctrl.magnet_enabled is False
    assert ctrl.config.input_guard.enabled is False
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is False
    assert ctrl.config.input_guard.enabled is False

    data = json.loads(path.read_text())
    assert data["gain_x"] == 1.3
    assert data["note"] == "mine"
    assert data["magnet"] == {"enabled": True, "radius_px": 25}
    assert data["hotkeys"]["bindings"]["recenter"] == "F19"
    assert data["hotkeys"]["bindings"]["guard-on"] == "⌃⇧G"
    assert data["hotkeys"]["bindings"]["toggle-pause"] == "⌃⌥⌘H"
    assert "pause" not in data["hotkeys"]

    # Applied immediately: both the controller's presentation config and the live hotkey layer.
    assert ctrl.config.hotkeys.recenter == "F19"
    assert app._hotkey.bindings.recenter.label == "F19"
    assert app._hotkey.dispatch(80, 0) == "recenter"  # kVK_F19
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.RECENTERING

    # Reload config reads the new format too.
    ctrl2, sim2, app2, path2 = _make_app(tmp_path / "r", make)
    path2.parent.mkdir(exist_ok=True)
    path2.write_text(path.read_text())
    app2._reload_config = lambda: load_config_state(path2)
    app2._on_reload(None)
    sim2.frame(Pose(0.0, 0.0))
    assert ctrl2.config.gain_x == 1.3
    assert ctrl2.config.hotkeys.recenter == "F19"
    assert app2._hotkey.bindings.recenter.label == "F19"


def test_app_save_shortcuts_reports_errors_without_touching_broken_file(tmp_path, make):
    ctrl, _sim, app, path = _make_app(tmp_path, make)
    path.write_text("{ not json")
    before = ctrl.config.hotkeys
    error = app._save_shortcuts(default_shortcut_specs())
    assert error is not None
    assert "保存できませんでした" in error
    assert path.read_text() == "{ not json"
    assert ctrl.config.hotkeys == before
    assert app._hotkey.bindings == before.bindings()


def test_global_hotkey_all_actions_with_mock_callback():
    fired = []
    bindings = {}
    keycodes = {}
    for index, action_id in enumerate(HOTKEY_ACTION_IDS):
        binding = parse_hotkey(f"ctrl+opt+shift+{chr(ord('a') + index)}")
        bindings[action_id] = binding
        keycodes[action_id] = (
            binding.keycode,
            FLAG_CONTROL | FLAG_OPTION | FLAG_SHIFT,
        )
    hold = []
    gh = GlobalHotkey(
        on_action=fired.append,
        hold_handlers={"fine-mode": lambda active: hold.append(active)},
        bindings=HotkeyBindings(bindings=bindings),
    )
    seen = []
    for action_id in HOTKEY_ACTION_IDS:
        keycode, flags = keycodes[action_id]
        result = gh.dispatch(keycode, flags)
        if action_id == "fine-mode":
            assert result == "fine_mode"
            assert hold == [True]
            assert fired == seen
        else:
            assert result is not None
            assert fired[-1] == action_id
            seen.append(action_id)
    assert fired == [action_id for action_id in HOTKEY_ACTION_IDS if action_id != "fine-mode"]
    # The hold action releases on key up and clears its state.
    keycode, flags = keycodes["fine-mode"]
    assert gh.dispatch_key_up(keycode, flags) == "fine_mode_off"
    assert hold == [True, False]
