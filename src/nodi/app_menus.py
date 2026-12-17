"""Standard macOS application menu, Dock menu and app-delegate bridge for Nodi."""

from __future__ import annotations

import logging
from typing import Any

import AppKit
import Foundation
import objc

from . import __version__, resources

log = logging.getLogger(__name__)


class _MenuTarget(Foundation.NSObject):
    @objc.python_method
    def configure(self, handlers: dict[str, Any]) -> None:
        self._handlers = handlers

    @objc.python_method
    def _call(self, name: str) -> None:
        callback = getattr(self, "_handlers", {}).get(name)
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception("menu action %s failed", name)

    def openWindow_(self, _sender: Any) -> None:
        self._call("open_window")

    def showAbout_(self, _sender: Any) -> None:
        show_about_panel()

    def quitApp_(self, _sender: Any) -> None:
        self._call("quit")


class _AppDelegateBridge(Foundation.NSObject):
    """Forwards rumps' NSApplicationDelegate callbacks and adds standard reopen behaviour."""

    @objc.python_method
    def configure(self, rumps_delegate: Any, on_reopen: Any) -> None:
        self._rumps_delegate = rumps_delegate
        self._on_reopen = on_reopen

    @objc.python_method
    def _forward(self, selector: str, *args: Any) -> Any:
        delegate = getattr(self, "_rumps_delegate", None)
        if delegate is None:
            return None
        method = getattr(delegate, selector, None)
        if method is None:
            return None
        try:
            return method(*args)
        except Exception:
            log.debug("could not forward %s to rumps delegate", selector, exc_info=True)
            return None

    def applicationShouldTerminateAfterLastWindowClosed_(self, _sender: Any) -> bool:
        return False

    def applicationShouldHandleReopen_hasVisibleWindows_(self, _sender: Any, _flag: bool) -> bool:
        callback = getattr(self, "_on_reopen", None)
        if callback is not None:
            try:
                callback()
            except Exception:
                log.exception("could not reopen main window")
        return True

    def applicationDidFinishLaunching_(self, notification: Any) -> None:
        self._forward("applicationDidFinishLaunching_", notification)

    def applicationWillTerminate_(self, notification: Any) -> None:
        self._forward("applicationWillTerminate_", notification)

    def userNotificationCenter_didActivateNotification_(
        self, center: Any, notification: Any
    ) -> None:
        self._forward("userNotificationCenter_didActivateNotification_", center, notification)


def show_about_panel() -> None:
    """Show the standard macOS About panel with the app name, version and icon."""
    nsapp = AppKit.NSApplication.sharedApplication()
    try:
        credits = Foundation.NSAttributedString.alloc().initWithString_(
            "頭の向きで macOS のカーソルを動かすアプリ"
        )
        options = {
            AppKit.NSAboutPanelOptionApplicationName: "Nodi",
            AppKit.NSAboutPanelOptionApplicationVersion: __version__,
            AppKit.NSAboutPanelOptionVersion: __version__,
            AppKit.NSAboutPanelOptionCredits: credits,
        }
        nsapp.orderFrontStandardAboutPanelWithOptions_(options)
    except Exception:
        log.debug("falling back to the standard About panel", exc_info=True)
        try:
            nsapp.orderFrontStandardAboutPanel_(None)
        except Exception:
            log.debug("could not show About panel", exc_info=True)


def set_dev_app_icon() -> None:
    """Use the bundled app icon for Dock/About even when running from a Python checkout."""
    try:
        path = resources.find_resource("assets", "AppIcon.icns") or resources.find_resource(
            "assets", "icon-1024.png"
        )
        if path is None:
            return
        image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(path))
        if image is not None:
            AppKit.NSApplication.sharedApplication().setApplicationIconImage_(image)
    except Exception:
        log.debug("could not set the application icon image", exc_info=True)


def _add_item(
    menu: Any,
    title: str,
    action: str | None,
    key: str = "",
    target: Any | None = None,
    modifiers: int | None = None,
) -> Any:
    item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
    if target is not None:
        item.setTarget_(target)
    if modifiers is not None:
        item.setKeyEquivalentModifierMask_(modifiers)
    menu.addItem_(item)
    return item


def _add_separator(menu: Any) -> None:
    menu.addItem_(AppKit.NSMenuItem.separatorItem())


def install_standard_main_menu(
    nsapp: Any,
    *,
    on_open_window: Any,
    on_quit: Any,
) -> dict[str, Any]:
    """Build the standard macOS application menu bar and Dock menu."""
    target = _MenuTarget.alloc().init()
    target.configure({"open_window": on_open_window, "quit": on_quit})
    command = AppKit.NSEventModifierFlagCommand
    command_option = AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagOption

    main_menu = AppKit.NSMenu.alloc().init()

    app_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Nodi", None, ""
    )
    main_menu.addItem_(app_item)
    app_menu = AppKit.NSMenu.alloc().initWithTitle_("Nodi")
    app_item.setSubmenu_(app_menu)
    _add_item(app_menu, "Nodi について", "showAbout:", target=target)
    _add_separator(app_menu)
    _add_item(app_menu, "設定…", "openWindow:", ",", target=target, modifiers=command)
    _add_separator(app_menu)
    services_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "サービス", None, ""
    )
    services_menu = AppKit.NSMenu.alloc().initWithTitle_("サービス")
    services_item.setSubmenu_(services_menu)
    app_menu.addItem_(services_item)
    try:
        nsapp.setServicesMenu_(services_menu)
    except Exception:
        log.debug("could not register the Services menu", exc_info=True)
    _add_separator(app_menu)
    _add_item(app_menu, "Nodi を隠す", "hide:", "h", modifiers=command)
    _add_item(
        app_menu,
        "ほかを隠す",
        "hideOtherApplications:",
        "h",
        modifiers=command_option,
    )
    _add_item(app_menu, "すべてを表示", "unhideAllApplications:")
    _add_separator(app_menu)
    _add_item(
        app_menu, "Nodi を終了", "quitApp:", "q", target=target, modifiers=command
    )

    window_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "ウインドウ", None, ""
    )
    main_menu.addItem_(window_item)
    window_menu = AppKit.NSMenu.alloc().initWithTitle_("ウインドウ")
    window_item.setSubmenu_(window_menu)
    _add_item(window_menu, "しまう", "performMiniaturize:", "m", modifiers=command)
    _add_item(window_menu, "拡大/縮小", "performZoom:", "")
    _add_separator(window_menu)
    _add_item(window_menu, "すべてを前に出す", "arrangeInFront:", "")
    try:
        nsapp.setWindowsMenu_(window_menu)
    except Exception:
        log.debug("could not register the Window menu", exc_info=True)

    nsapp.setMainMenu_(main_menu)

    dock_menu = AppKit.NSMenu.alloc().initWithTitle_("Dock")
    _add_item(dock_menu, "Nodi を開く", "openWindow:", target=target)
    try:
        nsapp.setDockMenu_(dock_menu)
    except Exception:
        log.debug("could not install the Dock menu", exc_info=True)

    return {
        "target": target,
        "main_menu": main_menu,
        "window_menu": window_menu,
        "dock_menu": dock_menu,
    }


def install_app_delegate_bridge(nsapp: Any, rumps_delegate: Any, on_reopen: Any) -> Any:
    """Wrap the rumps delegate so Dock clicks and window closing behave like a normal app."""
    if rumps_delegate is None:
        return None
    try:
        bridge = _AppDelegateBridge.alloc().init()
        bridge.configure(rumps_delegate, on_reopen)
        nsapp.setDelegate_(bridge)
        return bridge
    except Exception:
        log.debug("could not install app delegate bridge", exc_info=True)
        return None
