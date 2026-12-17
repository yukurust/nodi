"""Offscreen AppKit checks for the input-guard device exclusion UI."""

import pytest

AppKit = pytest.importorskip("AppKit")

from nodi.config import Config  # noqa: E402
from nodi.controller import Controller  # noqa: E402
from nodi.cursor import ScreenRect, VirtualCursor  # noqa: E402
from nodi.input_device import ExcludedDevice, HIDDeviceInfo  # noqa: E402
from nodi.input_guard import InputGuardSettings  # noqa: E402
from nodi.main_window import (  # noqa: E402
    DeviceExclusionSheet,
    create_main_window,
)
from nodi.ui_model import WindowActions, build_window_snapshot  # noqa: E402

CORNIX = ExcludedDevice(name="Cornix", vendor_id=0xE118, product_id=1)
TRACKPAD = ExcludedDevice(name="Trackpad", vendor_id=1452)
CORNIX_INFO = HIDDeviceInfo(name="Cornix", vendor_id=57624, product_id=1)
BUILTIN_INFO = HIDDeviceInfo(
    name="Apple Internal Keyboard / Trackpad", vendor_id=0, product_id=0
)


@pytest.fixture(scope="module", autouse=True)
def _nsapp():
    app = AppKit.NSApplication.sharedApplication()
    yield app


def _noop(*_args, **_kwargs):
    return None


def _labels_in(view):
    labels = []
    try:
        subviews = list(view.subviews())
    except Exception:
        return labels
    for sub in subviews:
        if isinstance(sub, AppKit.NSTextField):
            value = str(sub.stringValue() or "")
            if value:
                labels.append(value)
        labels.extend(_labels_in(sub))
    return labels


def _make_window(config=None, *, save_callback=None, devices=None):
    if config is None:
        config = Config()
    ctrl = Controller(
        config,
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    saved = []

    def save(excluded):
        saved.append(tuple(excluded))
        if save_callback is not None:
            return save_callback(excluded)
        return None

    def list_devices():
        if isinstance(devices, Exception):
            raise devices
        return list(devices or ())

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
        save_shortcuts=lambda _specs: None,
        save_guard_exclusions=save,
        list_hid_devices=list_devices,
    )
    window = create_main_window(actions)
    window.apply(build_window_snapshot(ctrl))
    return ctrl, window, saved


class _Sender:
    def __init__(self, tag):
        self._tag = tag

    def tag(self):
        return self._tag


def test_offscreen_motion_page_lists_excluded_devices_and_removes_them():
    cfg = Config(
        input_guard=InputGuardSettings(excluded_devices=(CORNIX,))
    )
    ctrl, window, saved = _make_window(cfg)
    window.select_page("motion")
    assert window._excluded_devices == (CORNIX,)
    assert len(window._excluded_delete_buttons) == 1
    assert window._excluded_add_button is not None
    labels = _labels_in(window._excluded_card_inner)
    assert "Cornix" in labels
    assert any("0xE118" in label and "57624" in label for label in labels)
    assert any("0x0001" in label and "1" in label for label in labels)
    assert any("部分一致" in label for label in labels)
    assert window._switch_captions["guard"][0].stringValue().endswith(
        "（除外中: Cornix）"
    )
    assert "Cornix" in build_window_snapshot(ctrl).guard_caption

    # The delete button invokes the save callback and updates the list immediately.
    window.onRemoveExcludedDevice_(_Sender(0))
    assert saved[-1] == ()
    assert window._excluded_devices == ()
    assert window._excluded_delete_buttons == []
    labels = _labels_in(window._excluded_card_inner)
    assert "除外している機器はありません" in labels
    assert "機器を追加…" in labels

    # Snapshot changes rebuild the rows.
    window.apply(build_window_snapshot(ctrl))
    assert window._excluded_devices == (CORNIX,)
    assert len(window._excluded_delete_buttons) == 1


def test_offscreen_removal_error_is_shown_and_persists():
    cfg = Config(
        input_guard=InputGuardSettings(excluded_devices=(CORNIX, TRACKPAD))
    )
    errors = {"message": "除外機器を保存できませんでした: read-only"}
    _ctrl, window, saved = _make_window(cfg, save_callback=lambda _d: errors["message"])
    window.select_page("motion")
    assert window._remove_excluded_device_at(0) is False
    assert window._excluded_devices == (CORNIX, TRACKPAD)
    assert len(saved) == 1
    labels = _labels_in(window._excluded_card_inner)
    assert "保存できませんでした" in labels
    assert any("read-only" in label for label in labels)
    # Re-applying the same snapshot must not hide the save error.
    window.apply(build_window_snapshot(_ctrl))
    assert any("read-only" in label for label in _labels_in(window._excluded_card_inner))
    # Out-of-range index is ignored.
    assert window._remove_excluded_device_at(99) is False


def test_offscreen_device_sheet_adds_detected_manual_and_reports_errors(monkeypatch):
    monkeypatch.setattr(DeviceExclusionSheet, "show", lambda self, parent=None: None)
    devices = [CORNIX_INFO, BUILTIN_INFO]
    _ctrl, window, saved = _make_window(devices=devices)
    window.select_page("motion")

    window.onAddExcludedDevice_(None)
    sheet = window._device_sheet
    assert sheet is not None
    assert sheet.is_open() is True
    assert sheet.detected_devices() == tuple(devices)
    buttons = sheet.detected_buttons()
    assert len(buttons) == 2
    assert buttons[0].title() == "追加" and buttons[0].isEnabled() is True
    assert buttons[1].title() == "追加" and buttons[1].isEnabled() is True

    # Adding a detected device saves it and updates the main list immediately.
    assert sheet.add_detected(0) is True
    assert sheet.is_open() is False
    assert window._device_sheet is None
    assert saved[-1] == (CORNIX,)
    assert window._excluded_devices == (CORNIX,)
    assert "Cornix" in _labels_in(window._excluded_card_inner)

    # Reopening marks already excluded devices and allows manual/name entries.
    window.onAddExcludedDevice_(None)
    sheet2 = window._device_sheet
    assert sheet2 is not None
    buttons2 = sheet2.detected_buttons()
    assert buttons2[0].title() == "追加済み" and buttons2[0].isEnabled() is False
    assert buttons2[1].title() == "追加" and buttons2[1].isEnabled() is True

    # Invalid manual input keeps the sheet open with a friendly error.
    count_before = len(saved)
    assert sheet2.add_manual("", "0xZZ", "") is False
    assert sheet2.is_open() is True
    assert "VendorID" in sheet2.message_text()
    assert len(saved) == count_before
    assert sheet2.add_manual("", "", "") is False
    assert "少なくとも 1 つ" in sheet2.message_text()

    # Hex manual entry works.
    assert sheet2.add_manual("", "0x05AC", "0x0251") is True
    assert sheet2.is_open() is False
    assert saved[-1] == (
        CORNIX,
        ExcludedDevice(vendor_id=1452, product_id=0x0251),
    )
    assert len(window._excluded_devices) == 2

    # Exact duplicate condition is rejected without saving.
    window.onAddExcludedDevice_(None)
    sheet3 = window._device_sheet
    count_before = len(saved)
    assert sheet3.add_manual("", "1452", "0x0251") is False
    assert sheet3.is_open() is True
    assert "すでに" in sheet3.message_text()
    assert len(saved) == count_before
    sheet3.onClose_(None)
    assert sheet3.is_open() is False
    assert window._device_sheet is None


def test_offscreen_device_sheet_save_error_and_empty_or_failing_enumeration(monkeypatch):
    monkeypatch.setattr(DeviceExclusionSheet, "show", lambda self, parent=None: None)
    _ctrl, window, saved = _make_window(
        save_callback=lambda _d: "除外機器を保存できませんでした: disk full"
    )
    window.onAddExcludedDevice_(None)
    sheet = window._device_sheet
    assert sheet is not None
    assert sheet.detected_devices() == ()
    assert sheet.add_manual("Cornix", "", "") is False
    assert sheet.is_open() is True
    assert "disk full" in sheet.message_text()
    assert len(saved) == 1
    assert window._excluded_devices == ()
    sheet.onClose_(None)
    assert window._device_sheet is None

    # A failing HID enumeration still opens the manual-entry sheet.
    _ctrl2, window2, _saved2 = _make_window(devices=RuntimeError("hid boom"))
    window2.onAddExcludedDevice_(None)
    sheet2 = window2._device_sheet
    assert sheet2 is not None
    assert sheet2.detected_devices() == ()
    labels = _labels_in(sheet2._window.contentView())
    assert any("見つかりませんでした" in label for label in labels)
    sheet2.onClose_(None)
