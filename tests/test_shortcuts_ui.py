"""Offscreen AppKit checks for the ショートカット page and the recorder sheet."""

import pytest

AppKit = pytest.importorskip("AppKit")

from nodi.config import Config, HotkeyConfig, config_from_dict  # noqa: E402
from nodi.controller import Controller  # noqa: E402
from nodi.cursor import ScreenRect, VirtualCursor  # noqa: E402
from nodi.main_window import ShortcutRecorderSheet, create_main_window  # noqa: E402
from nodi.ui_model import (  # noqa: E402
    SHORTCUT_ACTION_INFOS,
    WindowActions,
    build_window_snapshot,
    default_shortcut_specs,
)

ALL3 = (1 << 18) | (1 << 19) | (1 << 20)


@pytest.fixture(scope="module", autouse=True)
def _nsapp():
    app = AppKit.NSApplication.sharedApplication()
    yield app


def _noop(*_args, **_kwargs):
    return None


def _make_window(save_callback=None, config=None):
    ctrl = Controller(
        config or Config(),
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    saved = []

    def save(specs):
        saved.append(dict(specs))
        if save_callback is not None:
            return save_callback(specs)
        return None

    actions = WindowActions(
        toggle_pause=_noop,
        set_magnet=_noop,
        set_guard=_noop,
        set_fine_mode=_noop,
        simple_calibrate=_noop,
        recenter=_noop,
        full_calibrate=_noop,
        reload_config=_noop,
        open_config=_noop,
        quit=_noop,
        open_privacy_settings=lambda _key: True,
        open_project=_noop,
        save_shortcuts=save,
    )
    window = create_main_window(actions)
    window.apply(build_window_snapshot(ctrl))
    return ctrl, window, saved


def test_resizing_preserves_the_inset_panel_and_overlay_scrollbar():
    _, window, _ = _make_window()
    scroll = window._scroll
    panel = scroll.superview()
    # AppKit can request the legacy style when the window is first shown.
    scroll.setScrollerStyle_(AppKit.NSScrollerStyleLegacy)
    for width, height in ((780, 560), (1040, 720)):
        window._window.setContentSize_(AppKit.NSMakeSize(width, height))
        window.select_page("shortcuts")
        window._layout_scroll_content()
        frame = panel.frame()
        assert frame.origin.y == 8
        assert frame.size.height == height - 16
        assert AppKit.NSMaxX(frame) == width - 8
        assert scroll.scrollerStyle() == AppKit.NSScrollerStyleOverlay
        assert scroll.contentSize().width == frame.size.width
        assert scroll.documentView().frame().size.width == frame.size.width


def test_offscreen_shortcuts_page_rows_search_and_advanced_toggle():
    ctrl, window, _saved = _make_window()
    assert "shortcuts" in window._pages
    window.select_page("shortcuts")
    page = window._pages["shortcuts"]
    assert page.frame().size.height > 100.0
    assert "shortcuts" in window._sidebar_rows
    assert window._sidebar_rows["shortcuts"].isHidden() is False

    # Search filters to the shortcuts page and typing a matching query keeps it visible.
    window._sidebar_filter("キーボード")
    assert window._sidebar_rows["shortcuts"].isHidden() is False
    assert window._sidebar_rows["home"].isHidden() is True
    window._sidebar_filter("")
    assert window._sidebar_rows["home"].isHidden() is False

    keycaps = {aid: view.text() for aid, view in window._shortcut_keycaps.items()}
    assert keycaps["toggle-pause"] == "⌃⌥⌘H"
    assert keycaps["simple-calibrate"] == "⌃⌥⌘C"
    assert keycaps["recenter"] == "⌃⌥⌘R"
    assert keycaps["toggle-magnet"] == "⌃⌥⌘M"
    assert keycaps["fine-mode"] == "⌃⌥⌘F"
    assert keycaps["calibrate"] == "未設定"
    assert keycaps["guard-on"] == "未設定"
    assert set(window._shortcut_keycaps) == {
        info.action_id for info in SHORTCUT_ACTION_INFOS
    }

    assert window._shortcut_advanced_card.isHidden() is True
    collapsed_height = page.frame().size.height
    window._toggle_advanced_shortcuts()
    assert window._shortcut_advanced_card.isHidden() is False
    assert window._shortcut_advanced_button.title() == "隠す"
    assert page.frame().size.height > collapsed_height
    window._toggle_advanced_shortcuts()
    assert window._shortcut_advanced_card.isHidden() is True
    assert window._shortcut_advanced_button.title() == "表示"

    # Applying a snapshot that changes bindings updates the keycaps immediately.
    changed = HotkeyConfig.from_action_specs(
        {"recenter": "f19", "calibrate": "F16", "toggle-pause": "none"}
    )
    changed_ctrl = Controller(
        Config(hotkeys=changed),
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    window.apply(build_window_snapshot(changed_ctrl))
    assert window._shortcut_keycaps["recenter"].text() == "F19"
    assert window._shortcut_keycaps["calibrate"].text() == "F16"
    assert window._shortcut_keycaps["toggle-pause"].text() == "未設定"
    assert window._shortcut_warning_card.isHidden() is True

    # Config warnings show up in a warning card and disappear for a clean snapshot.
    bad_cfg = config_from_dict({"hotkeys": {"pause": "c", "extra": "F13"}})
    bad_ctrl = Controller(
        bad_cfg,
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    window.apply(build_window_snapshot(bad_ctrl))
    assert window._shortcut_warning_card.isHidden() is False
    assert "hotkeys.toggle-pause" in str(window._shortcut_warning_label.stringValue())
    window.apply(build_window_snapshot(ctrl))
    assert window._shortcut_warning_card.isHidden() is True


def test_offscreen_recorder_conflict_replace_updates_list_immediately(monkeypatch):
    monkeypatch.setattr(ShortcutRecorderSheet, "show", lambda self, parent=None: None)
    _ctrl, window, saved = _make_window()
    window.select_page("shortcuts")
    sheet = window._open_recorder("recenter")
    assert sheet is not None
    assert sheet.action_id() == "recenter"
    assert sheet.is_open() is True
    assert "Listen" in sheet.instruction_text()
    assert window._recorder_sheet is sheet

    # Modifier-only press shows a live preview but never commits.
    preview = sheet.handle_modifiers(ALL3)
    assert preview is not None and preview.preview == "⌃⌥⌘"
    assert sheet.preview_text() == "⌃⌥⌘"
    assert sheet.mode() == "recording"
    assert saved == []

    # ⌃⌥⌘C is already used by simple-calibrate -> warning + conflict mode.
    result = sheet.handle_key(8, ALL3)  # kVK_ANSI_C
    assert result is not None and result.status == "conflict"
    assert sheet.mode() == "conflict"
    assert sheet.preview_text() == "⌃⌥⌘C"
    assert "簡易位置合わせ" in sheet.message_text()
    assert "未割り当て" in sheet.message_text()
    assert sheet._replace_button.isHidden() is False
    assert sheet.is_open() is True
    assert saved == []

    sheet.onReplace_(None)
    assert sheet.is_open() is False
    assert window._recorder_sheet is None
    assert len(saved) == 1
    assert saved[0]["recenter"] == "⌃⌥⌘C"
    assert saved[0]["simple-calibrate"] == ""
    assert saved[0]["toggle-pause"] == "⌃⌥⌘H"
    # List is updated immediately without waiting for the next timer tick.
    assert window._shortcut_keycaps["recenter"].text() == "⌃⌥⌘C"
    assert window._shortcut_keycaps["simple-calibrate"].text() == "未設定"
    assert window._shortcut_specs["recenter"] == "⌃⌥⌘C"


def test_offscreen_recorder_invalid_key_escape_cancel_and_delete_clear(monkeypatch):
    monkeypatch.setattr(ShortcutRecorderSheet, "show", lambda self, parent=None: None)
    _ctrl, window, saved = _make_window()
    window.select_page("shortcuts")

    # Plain letter -> friendly error, sheet stays open.
    sheet = window._open_recorder("calibrate")
    result = sheet.handle_key(0, 0)  # plain "A"
    assert result is not None and result.status == "error"
    assert "単独" in sheet.message_text()
    assert sheet.preview_text() == "A"
    assert sheet.is_open() is True
    assert saved == []

    # Escape cancels without saving.
    cancelled = sheet.handle_key(53, 0)
    assert cancelled is not None and cancelled.status == "cancelled"
    assert sheet.is_open() is False
    assert saved == []
    assert window._recorder_sheet is None

    # Delete clears the binding and saves immediately.
    sheet2 = window._open_recorder("toggle-pause")
    cleared = sheet2.handle_key(51, 0)
    assert cleared is not None and cleared.status == "cleared"
    assert sheet2.is_open() is False
    assert len(saved) == 1
    assert saved[0]["toggle-pause"] == ""
    assert window._shortcut_keycaps["toggle-pause"].text() == "未設定"
    assert window._shortcut_keycaps["simple-calibrate"].text() == "⌃⌥⌘C"

    # Valid non-conflicting key commits immediately.
    sheet3 = window._open_recorder("recenter")
    assigned = sheet3.handle_key(15, (1 << 18) | (1 << 17))  # ⌃⇧R
    assert assigned is not None and assigned.status == "assigned"
    assert sheet3.is_open() is False
    assert saved[-1]["recenter"] == "⌃⇧R"
    assert window._shortcut_keycaps["recenter"].text() == "⌃⇧R"


def test_offscreen_conflict_can_be_confirmed_with_return(monkeypatch):
    monkeypatch.setattr(ShortcutRecorderSheet, "show", lambda self, parent=None: None)
    _ctrl, window, saved = _make_window()
    window.select_page("shortcuts")
    sheet = window._open_recorder("recenter")
    conflict = sheet.handle_key(8, ALL3)  # ⌃⌥⌘C conflicts with simple-calibrate
    assert conflict is not None and conflict.status == "conflict"
    confirmed = sheet.handle_key(36, 0)  # Return confirms 置き換える
    assert confirmed is not None and confirmed.status == "assigned"
    assert sheet.is_open() is False
    assert saved[-1]["recenter"] == "⌃⌥⌘C"
    assert saved[-1]["simple-calibrate"] == ""
    assert window._shortcut_keycaps["recenter"].text() == "⌃⌥⌘C"


def test_offscreen_recorder_save_error_keeps_sheet_open(monkeypatch):
    errors = []

    def failing_save(specs):
        errors.append(dict(specs))
        return "ショートカットを保存できませんでした: disk full"

    monkeypatch.setattr(ShortcutRecorderSheet, "show", lambda self, parent=None: None)
    _ctrl, window, _saved = _make_window(save_callback=failing_save)
    window.select_page("shortcuts")
    sheet = window._open_recorder("calibrate")
    result = sheet.handle_key(105, 0)  # F13
    assert result is not None and result.status == "assigned"
    assert sheet.is_open() is True
    assert sheet.mode() == "recording"
    assert "disk full" in sheet.message_text()
    assert len(errors) == 1
    assert window._shortcut_keycaps["calibrate"].text() == "未設定"
    sheet.onCancel_(None)
    assert sheet.is_open() is False


def test_offscreen_reset_error_is_visible_until_a_save_succeeds():
    _ctrl, window, _saved = _make_window(
        save_callback=lambda _specs: "ショートカットを保存できませんでした: read-only"
    )
    window.select_page("shortcuts")
    assert window._reset_all_shortcuts() is False
    assert window._shortcut_warning_card.isHidden() is False
    assert "read-only" in str(window._shortcut_warning_label.stringValue())
    # A later snapshot refresh keeps the save error visible instead of hiding it.
    window.apply(build_window_snapshot(_ctrl))
    assert window._shortcut_warning_card.isHidden() is False
    assert "read-only" in str(window._shortcut_warning_label.stringValue())
    window._on_shortcuts_saved(default_shortcut_specs())
    assert window._shortcut_warning_card.isHidden() is True


def test_offscreen_edit_button_opens_recorder_and_reset_all_shortcuts(monkeypatch):
    monkeypatch.setattr(ShortcutRecorderSheet, "show", lambda self, parent=None: None)
    _ctrl, window, saved = _make_window()
    window.select_page("shortcuts")

    class Sender:
        def __init__(self, tag):
            self._tag = tag

        def tag(self):
            return self._tag

    index = [info.action_id for info in SHORTCUT_ACTION_INFOS].index("fine-mode")
    window.onEditShortcut_(Sender(index))
    assert window._recorder_sheet is not None
    assert window._recorder_sheet.action_id() == "fine-mode"
    window._recorder_sheet.onCancel_(None)
    assert window._recorder_sheet is None

    # Reset-all restores the defaults and updates the keycaps immediately.
    window._on_shortcuts_saved(
        {**default_shortcut_specs(), "recenter": "F19", "toggle-pause": ""}
    )
    assert window._shortcut_keycaps["recenter"].text() == "F19"
    assert window._shortcut_keycaps["toggle-pause"].text() == "未設定"
    assert window._reset_all_shortcuts() is True
    assert saved[-1] == default_shortcut_specs()
    assert window._shortcut_keycaps["recenter"].text() == "⌃⌥⌘R"
    assert window._shortcut_keycaps["toggle-pause"].text() == "⌃⌥⌘H"
    assert window._shortcut_keycaps["calibrate"].text() == "未設定"
