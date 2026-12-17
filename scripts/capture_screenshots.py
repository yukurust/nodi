#!/usr/bin/env python3
"""Render every Nodi settings page in light and dark appearances offscreen (PNG).

Usage: .venv/bin/python scripts/capture_screenshots.py [output-directory]
"""

from __future__ import annotations

import sys
from pathlib import Path

import AppKit

from nodi.config import Config
from nodi.controller import Controller
from nodi.cursor import ScreenRect, VirtualCursor
from nodi.main_window import ShortcutRecorderSheet, create_main_window
from nodi.permissions import PermissionSnapshot
from nodi.ui_model import WindowActions, build_window_snapshot, default_shortcut_specs

PAGES = ("home", "motion", "alignment", "shortcuts", "preparation", "about")


def _noop(*_args, **_kwargs):
    return None


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("docs/screenshots")
    out.mkdir(parents=True, exist_ok=True)
    app = AppKit.NSApplication.sharedApplication()
    assert app is not None
    ctrl = Controller(
        Config(),
        VirtualCursor(ScreenRect(0.0, 0.0, 1440.0, 900.0)),
        has_saved_calibration=True,
    )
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
        save_guard_exclusions=lambda _devices: None,
        list_hid_devices=lambda: [],
        set_cornix=_noop,
        set_click_triggers=_noop,
        set_click_output=_noop,
    )
    window = create_main_window(actions)
    snapshot = build_window_snapshot(
        ctrl,
        permissions=PermissionSnapshot(
            camera="authorized", accessibility=True, input_monitoring=None
        ),
    )
    window.apply(snapshot)
    ns_window = window._window
    assert ns_window is not None
    for appearance_name, suffix in (
        (AppKit.NSAppearanceNameAqua, "light"),
        (AppKit.NSAppearanceNameDarkAqua, "dark"),
    ):
        appearance = AppKit.NSAppearance.appearanceNamed_(appearance_name)
        ns_window.setAppearance_(appearance)
        for page_key in PAGES:
            window.select_page(page_key)
            window._layout_scroll_content()
            view = ns_window.contentView()
            view.layoutSubtreeIfNeeded()
            bounds = view.bounds()
            rep = view.bitmapImageRepForCachingDisplayInRect_(bounds)
            view.cacheDisplayInRect_toBitmapImageRep_(bounds, rep)
            data = rep.representationUsingType_properties_(
                AppKit.NSBitmapImageFileTypePNG, {}
            )
            path = out / f"{page_key}-{suffix}.png"
            path.write_bytes(bytes(data))
            print(path)

    # Also capture the Listen recorder sheet (with mouse triggers enabled).
    sheet = ShortcutRecorderSheet.alloc().init()
    sheet._setup(
        "recenter",
        default_shortcut_specs(),
        lambda _specs: None,
        lambda _specs: None,
        mouse_triggers_enabled=True,
    )
    sheet_window = sheet._window
    assert sheet_window is not None
    for appearance_name, suffix in (
        (AppKit.NSAppearanceNameAqua, "light"),
        (AppKit.NSAppearanceNameDarkAqua, "dark"),
    ):
        appearance = AppKit.NSAppearance.appearanceNamed_(appearance_name)
        sheet_window.setAppearance_(appearance)
        view = sheet_window.contentView()
        view.layoutSubtreeIfNeeded()
        bounds = view.bounds()
        rep = view.bitmapImageRepForCachingDisplayInRect_(bounds)
        view.cacheDisplayInRect_toBitmapImageRep_(bounds, rep)
        data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
        path = out / f"listen-{suffix}.png"
        path.write_bytes(bytes(data))
        print(path)
    sheet.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
