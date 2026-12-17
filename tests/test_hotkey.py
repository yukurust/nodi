import pytest

from nodi import hotkey
from nodi.hotkey import (
    FINE_MODE_HOTKEY_KEYCODE,
    FLAG_COMMAND,
    FLAG_CONTROL,
    FLAG_OPTION,
    FLAG_SHIFT,
    HOTKEY_ACTION_IDS,
    HOTKEY_ACTIONS,
    HOTKEY_KEYCODE,
    RECENTER_HOTKEY_KEYCODE,
    SIMPLE_CALIBRATE_HOTKEY_KEYCODE,
    GlobalHotkey,
    HotkeyBinding,
    HotkeyBindings,
    HotkeyError,
    format_key_event_label,
    is_fine_mode_hotkey,
    is_hotkey,
    is_magnet_toggle_hotkey,
    is_recenter_hotkey,
    is_simple_calibrate_hotkey,
    key_name_for_event,
    modifier_glyphs,
    parse_hotkey,
    parse_key_event,
    relevant_modifiers,
)
from nodi.ipc import TRIGGER_ACTIONS

ALL3 = FLAG_CONTROL | FLAG_OPTION | FLAG_COMMAND
CAPS = 1 << 16
FN = 1 << 23


def test_matches_ctrl_opt_cmd_h():
    assert is_hotkey(HOTKEY_KEYCODE, ALL3)


def test_ignores_caps_lock_and_fn_bits():
    assert is_hotkey(HOTKEY_KEYCODE, ALL3 | CAPS | FN | 0x100)


def test_rejects_missing_or_extra_modifiers_wrong_key_and_repeats():
    assert not is_hotkey(HOTKEY_KEYCODE, FLAG_CONTROL | FLAG_OPTION)
    assert not is_hotkey(HOTKEY_KEYCODE, ALL3 | FLAG_SHIFT)
    assert not is_hotkey(HOTKEY_KEYCODE + 1, ALL3)
    assert not is_hotkey(HOTKEY_KEYCODE, 0)
    assert not is_hotkey(HOTKEY_KEYCODE, ALL3, is_repeat=True)


def test_label_documents_the_binding():
    assert hotkey.HOTKEY_LABEL == "⌃⌥⌘H"
    assert hotkey.RECENTER_HOTKEY_LABEL == "⌃⌥⌘R"
    assert hotkey.SIMPLE_CALIBRATE_HOTKEY_LABEL == "⌃⌥⌘C"
    assert hotkey.MAGNET_TOGGLE_HOTKEY_LABEL == "⌃⌥⌘M"
    assert hotkey.FINE_MODE_HOTKEY_LABEL == "⌃⌥⌘F"


def test_matches_ctrl_opt_cmd_r_for_recenter():
    assert is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE, ALL3)
    assert is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE, ALL3 | CAPS | FN | 0x100)
    assert not is_hotkey(RECENTER_HOTKEY_KEYCODE, ALL3)
    assert not is_recenter_hotkey(HOTKEY_KEYCODE, ALL3)


def test_matches_ctrl_opt_cmd_c_for_simple_calibrate():
    assert is_simple_calibrate_hotkey(SIMPLE_CALIBRATE_HOTKEY_KEYCODE, ALL3)
    assert is_simple_calibrate_hotkey(SIMPLE_CALIBRATE_HOTKEY_KEYCODE, ALL3 | CAPS | FN)
    assert not is_simple_calibrate_hotkey(SIMPLE_CALIBRATE_HOTKEY_KEYCODE, ALL3, is_repeat=True)
    assert not is_hotkey(SIMPLE_CALIBRATE_HOTKEY_KEYCODE, ALL3)
    assert not is_recenter_hotkey(SIMPLE_CALIBRATE_HOTKEY_KEYCODE, ALL3)


def test_recenter_hotkey_rejects_missing_or_extra_modifiers_and_repeats():
    assert not is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE, FLAG_CONTROL | FLAG_OPTION)
    assert not is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE, ALL3 | FLAG_SHIFT)
    assert not is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE + 1, ALL3)
    assert not is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE, 0)
    assert not is_recenter_hotkey(RECENTER_HOTKEY_KEYCODE, ALL3, is_repeat=True)


def test_parse_hotkey_formats_and_standalone_function_keys():
    b1 = parse_hotkey("ctrl+opt+cmd+c")
    b2 = parse_hotkey("⌃⌥⌘C")
    b3 = parse_hotkey("Control-Alt-Gui-C")
    assert b1 == b2 == b3
    assert b1.keycode == SIMPLE_CALIBRATE_HOTKEY_KEYCODE
    assert b1.modifiers == ALL3
    assert b1.label == "⌃⌥⌘C"

    f19 = parse_hotkey("f19")
    assert f19.modifiers == 0 and f19.label == "F19"
    assert f19.matches(80, 0)

    minus = parse_hotkey("ctrl+opt+cmd+-")
    assert minus.label == "⌃⌥⌘-"

    for disabled in (None, "", "none", "OFF", "disabled"):
        assert parse_hotkey(disabled) is None


@pytest.mark.parametrize(
    "bad",
    [
        123,
        "c",  # plain letter without modifier would hijack normal typing
        "space",
        "ctrl+",
        "⌃⌥⌘",
        "hyper+c",
        "ctrl+banana",
    ],
)
def test_parse_hotkey_rejects_invalid_specs(bad):
    with pytest.raises(HotkeyError):
        parse_hotkey(bad)


def test_global_hotkey_dispatch_and_live_rebind():
    fired = []
    gh = GlobalHotkey(
        lambda: fired.append("pause"),
        lambda: fired.append("recenter"),
        lambda: fired.append("simple"),
    )
    assert gh.dispatch(HOTKEY_KEYCODE, ALL3) == "pause"
    assert gh.dispatch(RECENTER_HOTKEY_KEYCODE, ALL3) == "recenter"
    assert gh.dispatch(SIMPLE_CALIBRATE_HOTKEY_KEYCODE, ALL3) == "simple_calibrate"
    assert fired == ["pause", "recenter", "simple"]

    # Rebind simple_calibrate to standalone F19 and disable recenter.
    gh.set_bindings(
        HotkeyBindings(
            pause=parse_hotkey("⌃⇧P"),
            recenter=None,
            simple_calibrate=parse_hotkey("F19"),
        )
    )
    fired.clear()
    assert gh.dispatch(RECENTER_HOTKEY_KEYCODE, ALL3) is None
    assert gh.dispatch(80, 0) == "simple_calibrate"  # kVK_F19 = 80
    assert gh.dispatch(35, FLAG_CONTROL | FLAG_SHIFT) == "pause"  # kVK_ANSI_P = 35
    assert fired == ["simple", "pause"]


def test_magnet_toggle_hotkey_defaults_to_ctrl_opt_cmd_m_and_can_rebind():
    assert is_magnet_toggle_hotkey(46, ALL3)  # kVK_ANSI_M
    assert not is_magnet_toggle_hotkey(46, ALL3, is_repeat=True)
    assert parse_hotkey("⌃⌥⌘M").label == "⌃⌥⌘M"

    fired = []
    gh = GlobalHotkey(
        lambda: fired.append("pause"),
        lambda: fired.append("recenter"),
        lambda: fired.append("simple"),
        lambda: fired.append("magnet"),
    )
    assert gh.dispatch(46, ALL3) == "magnet_toggle"
    assert fired == ["magnet"]

    gh.set_bindings(HotkeyBindings(magnet_toggle=parse_hotkey("F18")))
    fired.clear()
    assert gh.dispatch(46, ALL3) is None
    assert gh.dispatch(79, 0) == "magnet_toggle"  # kVK_F18 = 79
    assert fired == ["magnet"]


def test_fine_mode_hotkey_defaults_to_ctrl_opt_cmd_f_and_can_rebind():
    assert is_fine_mode_hotkey(FINE_MODE_HOTKEY_KEYCODE, ALL3)
    assert is_fine_mode_hotkey(FINE_MODE_HOTKEY_KEYCODE, ALL3 | CAPS | FN)
    assert not is_fine_mode_hotkey(FINE_MODE_HOTKEY_KEYCODE, ALL3, is_repeat=True)
    assert not is_fine_mode_hotkey(3, FLAG_CONTROL | FLAG_OPTION)
    assert parse_hotkey("f20").label == "F20"

    events = []
    gh = GlobalHotkey(
        lambda: None,
        on_fine_mode=lambda active: events.append(active),
    )
    assert gh.dispatch(FINE_MODE_HOTKEY_KEYCODE, ALL3) == "fine_mode"
    assert events == [True]
    # Key repeat while held is ignored and does not re-trigger or re-anchor.
    assert gh.dispatch(FINE_MODE_HOTKEY_KEYCODE, ALL3, is_repeat=True) is None
    assert events == [True]
    assert gh.dispatch_key_up(FINE_MODE_HOTKEY_KEYCODE, ALL3) == "fine_mode_off"
    assert events == [True, False]
    assert gh.dispatch_key_up(FINE_MODE_HOTKEY_KEYCODE, ALL3) is None
    assert events == [True, False]

    # Rebind to standalone F20 (kVK_F20 = 90) and check press/release.
    gh.set_bindings(HotkeyBindings(fine_mode=parse_hotkey("F20")))
    assert gh.dispatch(90, 0) == "fine_mode"
    assert gh.dispatch_key_up(90, 0) == "fine_mode_off"
    assert events == [True, False, True, False]


def test_rebinding_fine_mode_while_held_releases_it():
    events = []
    gh = GlobalHotkey(
        lambda: None,
        on_fine_mode=lambda active: events.append(active),
    )
    assert gh.dispatch(FINE_MODE_HOTKEY_KEYCODE, ALL3) == "fine_mode"
    gh.set_bindings(HotkeyBindings(fine_mode=parse_hotkey("F20")))
    assert events == [True, False]
    assert gh.dispatch_key_up(FINE_MODE_HOTKEY_KEYCODE, ALL3) is None


def test_action_registry_covers_trigger_commands_and_keeps_defaults():
    ids = list(HOTKEY_ACTION_IDS)
    assert len(ids) == len(set(ids))
    # Every trigger command is assignable except status (not an action) and fine-mode is added.
    assert set(ids) >= set(TRIGGER_ACTIONS) - {"status"}
    assert "fine-mode" in ids
    assert "status" not in ids
    by_id = {action.action_id: action for action in HOTKEY_ACTIONS}
    assert by_id["toggle-pause"].default.label == "⌃⌥⌘H"
    assert by_id["simple-calibrate"].default.label == "⌃⌥⌘C"
    assert by_id["recenter"].default.label == "⌃⌥⌘R"
    assert by_id["toggle-magnet"].default.label == "⌃⌥⌘M"
    assert by_id["fine-mode"].default.label == "⌃⌥⌘F"
    assert by_id["fine-mode"].hold is True
    for action_id in ("calibrate", "toggle-guard", "guard-on", "toggle-fine", "pause", "resume"):
        assert by_id[action_id].default is None


def test_parse_key_event_matches_parse_hotkey_rules():
    binding = parse_key_event(8, ALL3)
    assert binding == parse_hotkey("⌃⌥⌘C")
    assert parse_key_event(105, 0).label == "F13"  # kVK_F13
    assert parse_key_event(0, FLAG_CONTROL | FLAG_SHIFT).label == "⌃⇧A"
    assert parse_key_event(24, FLAG_SHIFT).label == "⇧="
    assert parse_key_event(51, FLAG_CONTROL).label == "⌃⌫"
    assert key_name_for_event(8) == "c"
    assert key_name_for_event(9999) is None
    assert format_key_event_label(8, ALL3 | CAPS | FN) == "⌃⌥⌘C"
    assert format_key_event_label(8, 0) == "C"
    assert format_key_event_label(59, FLAG_CONTROL) == "⌃"  # modifier-only key
    assert modifier_glyphs(FLAG_CONTROL | FLAG_SHIFT | FLAG_COMMAND | CAPS) == "⌃⇧⌘"
    assert relevant_modifiers(ALL3 | CAPS | FN) == ALL3

    with pytest.raises(HotkeyError):
        parse_key_event(0, 0)  # plain "a" without modifiers
    with pytest.raises(HotkeyError):
        parse_key_event(49, 0)  # plain space
    with pytest.raises(HotkeyError):
        parse_key_event(9999, ALL3)


def test_hotkey_bindings_generic_mapping_and_legacy_keywords():
    legacy = HotkeyBindings(
        pause=parse_hotkey("⌃⇧P"),
        recenter=None,
        simple_calibrate=parse_hotkey("F19"),
    )
    assert legacy.get("toggle-pause") == parse_hotkey("⌃⇧P")
    assert legacy.pause == parse_hotkey("⌃⇧P")
    assert legacy.recenter is None
    assert legacy.simple_calibrate == parse_hotkey("F19")
    assert legacy.magnet_toggle == hotkey.DEFAULT_MAGNET_TOGGLE_BINDING
    assert legacy.fine_mode == hotkey.DEFAULT_FINE_MODE_BINDING

    custom = HotkeyBindings(
        bindings={
            "calibrate": parse_hotkey("F17"),
            "guard-on": parse_hotkey("ctrl+shift+g"),
            "fine-mode": None,
        }
    )
    assert custom.calibrate.label == "F17"
    assert custom.guard_on.label == "⌃⇧G"
    assert custom.fine_mode is None
    assert custom.toggle_pause.label == "⌃⌥⌘H"
    labels = custom.labels()
    assert labels["calibrate"] == "F17"
    assert labels["fine-mode"] == ""
    assert set(labels) == set(HOTKEY_ACTION_IDS)
    rebound = custom.with_binding("fine-mode", parse_hotkey("F20"))
    assert rebound.fine_mode.label == "F20"
    assert custom.fine_mode is None
    assert custom != rebound
    assert hash(custom) == hash(HotkeyBindings(bindings=dict(custom.items())))
    with pytest.raises(ValueError):
        HotkeyBindings(bindings={"not-an-action": parse_hotkey("F20")})


def test_global_hotkey_dispatches_every_action_and_ignores_repeats():
    fired = []
    hold_events = []
    bindings = {}
    keys = {}
    keycode = 100
    for action in HOTKEY_ACTIONS:
        binding = HotkeyBinding(keycode, FLAG_CONTROL | FLAG_SHIFT, f"ctrl+shift+{keycode}")
        bindings[action.action_id] = binding
        keys[action.action_id] = (keycode, FLAG_CONTROL | FLAG_SHIFT)
        keycode += 1
    gh = GlobalHotkey(
        on_action=lambda action_id: fired.append(action_id),
        hold_handlers={"fine-mode": lambda active: hold_events.append(active)},
        bindings=HotkeyBindings(bindings=bindings),
    )
    seen_one_shot = []
    for action in HOTKEY_ACTIONS:
        code, flags = keys[action.action_id]
        result = gh.dispatch(code, flags | CAPS | FN)
        if action.hold:
            assert result == "fine_mode"
            assert hold_events == [True]
            assert fired == seen_one_shot
            # Already held / repeat / key repeat do not fire again.
            assert gh.dispatch(code, flags, is_repeat=True) is None
            assert gh.dispatch(code, flags) == "fine_mode"
            assert hold_events == [True]
            assert gh.dispatch_key_up(code, flags) == "fine_mode_off"
            assert hold_events == [True, False]
            assert gh.dispatch_key_up(code, flags) is None
        else:
            expected = action.result_alias or action.action_id
            assert result == expected
            assert fired[-1] == action.action_id
            seen_one_shot.append(action.action_id)
            # Key repeat is ignored for one-shot actions too.
            assert gh.dispatch(code, flags, is_repeat=True) is None
            assert fired == seen_one_shot


def test_global_hotkey_unassigned_and_unhandled_actions_do_not_fire():
    fired = []
    gh = GlobalHotkey(on_action=fired.append)
    # Defaults: calibrate / toggle-guard are unassigned.
    assert gh.dispatch(99, ALL3) is None
    assert fired == []
    # Fine mode without a hold handler is ignored instead of raising.
    gh2 = GlobalHotkey(on_action=fired.append)
    assert gh2.dispatch(FINE_MODE_HOTKEY_KEYCODE, ALL3) is None
    assert fired == []


def test_global_hotkey_hold_action_supports_legacy_fine_callback():
    events = []
    gh = GlobalHotkey(lambda: None, on_fine_mode=events.append)
    assert gh.dispatch(3, ALL3) == "fine_mode"
    assert events == [True]
    assert gh.dispatch_key_up(3, ALL3) == "fine_mode_off"
    assert events == [True, False]
