"""Self-test for the standalone app bundle (``NODI_SMOKE_TEST=1``).

It imports every native dependency and builds the AppKit main window offscreen, without
opening the camera, touching the cursor, showing a window or requesting permissions.
"""

from __future__ import annotations

import importlib


def main() -> int:
    for module_name in (
        "AppKit",
        "AVFoundation",
        "Quartz",
        "ApplicationServices",
        "ServiceManagement",
        "rumps",
        "cv2",
        "hid",
        "mediapipe",
    ):
        importlib.import_module(module_name)

    import AppKit
    import Quartz

    from . import app_menus, permissions
    from .config import Config
    from .controller import Controller
    from .cursor import ScreenRect, VirtualCursor
    from .input_device import ExcludedDevice, HIDDeviceInfo
    from .login_item import login_item
    from .main_window import DeviceExclusionSheet, ShortcutRecorderSheet, create_main_window
    from .ui_model import (
        WindowActions,
        build_window_snapshot,
        default_shortcut_specs,
    )

    app = AppKit.NSApplication.sharedApplication()
    snapshot_permissions = permissions.query_permissions()
    controller = Controller(
        Config(),
        VirtualCursor(ScreenRect(0.0, 0.0, 1000.0, 600.0)),
        has_saved_calibration=True,
    )
    snapshot = build_window_snapshot(controller, permissions=snapshot_permissions)

    def noop(*_args: object, **_kwargs: object) -> None:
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
        save_shortcuts=lambda _specs: None,
    )
    window_controller = create_main_window(actions)
    window_controller.apply(snapshot)
    window = window_controller._window
    if window is None:
        raise RuntimeError("main window was not created")
    window.contentView().layoutSubtreeIfNeeded()
    window_controller._layout_scroll_content()
    pages = ("home", "motion", "alignment", "shortcuts", "preparation", "about")
    for page_key in pages:
        window_controller.select_page(page_key)
        page_height = window_controller._pages[page_key].frame().size.height
        if page_height <= 10.0:
            raise RuntimeError(f"settings page {page_key} did not lay out")
    window_controller.select_page("home")
    recorder = ShortcutRecorderSheet.alloc().init()
    recorder._setup(
        "recenter",
        default_shortcut_specs(),
        lambda _specs: None,
        lambda _specs: None,
        mouse_triggers_enabled=True,
    )
    if recorder._window is None:
        raise RuntimeError("shortcut recorder sheet was not created")
    # The Listen state accepts a mouse button as a trigger when the option is enabled.
    listened = recorder.handle_mouse(0)
    if listened is None or listened.status != "assigned":
        raise RuntimeError("shortcut recorder did not accept a mouse trigger")
    recorder.close()
    device_sheet = DeviceExclusionSheet.alloc().init()
    device_sheet._setup(
        (HIDDeviceInfo(name="Cornix", vendor_id=0xE118, product_id=1),),
        (ExcludedDevice(name="Cornix", vendor_id=0xE118, product_id=1),),
        lambda _devices: None,
        lambda _devices: None,
    )
    if device_sheet._window is None:
        raise RuntimeError("device exclusion sheet was not created")
    device_sheet.close()

    refs = app_menus.install_standard_main_menu(app, on_open_window=noop, on_quit=noop)
    if not refs or refs.get("main_menu") is None:
        raise RuntimeError("standard app menu was not installed")

    frame = window.frame()
    print(
        "smoke ok: "
        f"login={login_item()} "
        f"camera={snapshot_permissions.camera} "
        f"accessibility={snapshot_permissions.accessibility} "
        f"post_events={Quartz.CGPreflightPostEventAccess()} "
        f"input_monitoring={snapshot_permissions.input_monitoring} "
        f"rows={len(snapshot.rows)} "
        f"pages={len(pages)} "
        f"window={frame.size.width:.0f}x{frame.size.height:.0f}"
    )
    return 0
