"""Menu bar app (rumps) + native main window (AppKit). Runs on the main thread.

Tracking runs in a worker thread. The menu bar status item uses a native template SF Symbol
(no text) and the main window is a standard macOS window with native controls.
"""

from __future__ import annotations

import logging
import signal
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import rumps

from . import permissions, resources
from .config import (
    Config,
    ConfigError,
    HotkeyConfig,
    save_click_output_enabled,
    save_click_triggers_enabled,
    save_cornix_enabled,
    save_external_drag,
    save_hotkeys,
    save_input_guard_exclusions,
)
from .controller import Controller, State
from .cornix import format_unlock_combo
from .cursor import accessibility_trusted
from .hotkey import GlobalHotkey
from .input_device import ExcludedDevice
from .input_device import list_hid_devices as discover_hid_devices
from .ipc import dispatch_command
from .login_item import login_item
from .permissions import PermissionSnapshot
from .runner import TrackingLoop
from .ui_model import WindowActions, build_window_snapshot, menu_bar_symbol

log = logging.getLogger(__name__)


def _with_hotkey(title: str, hotkey_label: str) -> str:
    return f"{title} ({hotkey_label})" if hotkey_label else title


class _CornixLockPrompt:
    """Floating, non-activating HUD panel asking the user to unlock the Cornix LP."""

    FADE_SECONDS = 0.3
    WIDTH = 440.0
    HEIGHT = 150.0
    TITLE = "Cornix のロックを解除してください"

    def __init__(self) -> None:
        self._panel: Any | None = None
        self._title_label: Any | None = None
        self._hint_label: Any | None = None
        self._visible = False
        self._hint_text: str | None = None
        self._generation = 0

    def _ensure_panel(self) -> None:
        if self._panel is not None:
            return
        import AppKit

        screen = AppKit.NSScreen.mainScreen()
        if screen is None:
            return
        frame = screen.frame()
        width, height = self.WIDTH, self.HEIGHT
        x = frame.origin.x + (frame.size.width - width) / 2.0
        y = frame.origin.y + (frame.size.height - height) / 2.0 + 40.0
        style = (
            getattr(AppKit, "NSWindowStyleMaskBorderless", 1 << 0)
            | getattr(AppKit, "NSWindowStyleMaskNonactivatingPanel", 1 << 7)
        )
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            AppKit.NSMakeRect(x, y, width, height),
            style,
            getattr(AppKit, "NSBackingStoreBuffered", 2),
            False,
        )
        panel.setLevel_(getattr(AppKit, "NSFloatingWindowLevel", 3))
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setReleasedWhenClosed_(False)
        behavior = (
            getattr(AppKit, "NSWindowCollectionBehaviorCanJoinAllSpaces", 1 << 0)
            | getattr(AppKit, "NSWindowCollectionBehaviorStationary", 1 << 4)
            | getattr(AppKit, "NSWindowCollectionBehaviorFullScreenAuxiliary", 1 << 8)
        )
        panel.setCollectionBehavior_(behavior)
        panel.setAlphaValue_(0.0)

        effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(
            AppKit.NSMakeRect(0.0, 0.0, width, height)
        )
        material = getattr(
            AppKit,
            "NSVisualEffectMaterialHUDWindow",
            getattr(AppKit, "NSVisualEffectMaterialPopover", 6),
        )
        effect.setMaterial_(material)
        effect.setBlendingMode_(
            getattr(AppKit, "NSVisualEffectBlendingModeBehindWindow", 0)
        )
        effect.setState_(getattr(AppKit, "NSVisualEffectStateActive", 1))
        try:
            effect.setWantsLayer_(True)
            layer = effect.layer()
            if layer is not None:
                layer.setCornerRadius_(16.0)
                layer.setMasksToBounds_(True)
        except Exception:
            log.debug("could not configure HUD panel rounding", exc_info=True)

        icon_size = 22.0
        icon = AppKit.NSImageView.alloc().initWithFrame_(
            AppKit.NSMakeRect((width - icon_size) / 2.0, height - 48.0, icon_size, icon_size)
        )
        image = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
            "lock.fill", None
        )
        if image is not None:
            try:
                config = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
                    19.0, getattr(AppKit, "NSFontWeightMedium", 0.23)
                )
                if config is not None:
                    configured = image.imageWithSymbolConfiguration_(config)
                    if configured is not None:
                        image = configured
            except Exception:
                log.debug("could not configure HUD symbol", exc_info=True)
            icon.setImage_(image)
            icon.setImageScaling_(getattr(AppKit, "NSImageScaleProportionallyUpOrDown", 3))
            try:
                icon.setContentTintColor_(AppKit.NSColor.labelColor())
            except Exception:
                pass
        effect.addSubview_(icon)

        title = AppKit.NSTextField.alloc().initWithFrame_(
            AppKit.NSMakeRect(20.0, 66.0, width - 40.0, 28.0)
        )
        title.setStringValue_(self.TITLE)
        title.setBezeled_(False)
        title.setDrawsBackground_(False)
        title.setEditable_(False)
        title.setSelectable_(False)
        title.setAlignment_(getattr(AppKit, "NSTextAlignmentCenter", 1))
        title.setFont_(
            AppKit.NSFont.systemFontOfSize_weight_(
                17.0, getattr(AppKit, "NSFontWeightSemibold", 0.30)
            )
        )
        title.setTextColor_(AppKit.NSColor.labelColor())
        title.setLineBreakMode_(getattr(AppKit, "NSLineBreakByTruncatingTail", 4))

        hint = AppKit.NSTextField.alloc().initWithFrame_(
            AppKit.NSMakeRect(20.0, 36.0, width - 40.0, 22.0)
        )
        hint.setStringValue_("A と S を同時に押し続けてください")
        hint.setBezeled_(False)
        hint.setDrawsBackground_(False)
        hint.setEditable_(False)
        hint.setSelectable_(False)
        hint.setAlignment_(getattr(AppKit, "NSTextAlignmentCenter", 1))
        hint.setFont_(AppKit.NSFont.systemFontOfSize_(13.0))
        hint.setTextColor_(AppKit.NSColor.secondaryLabelColor())
        hint.setLineBreakMode_(getattr(AppKit, "NSLineBreakByTruncatingTail", 4))

        effect.addSubview_(title)
        effect.addSubview_(hint)
        panel.setContentView_(effect)
        self._panel = panel
        self._title_label = title
        self._hint_label = hint

    def _animate_alpha(self, alpha: float) -> None:
        if self._panel is None:
            return
        import AppKit

        AppKit.NSAnimationContext.beginGrouping()
        context = AppKit.NSAnimationContext.currentContext()
        context.setDuration_(self.FADE_SECONDS)
        self._panel.animator().setAlphaValue_(alpha)
        AppKit.NSAnimationContext.endGrouping()

    def show(self, combo: tuple[Any, ...]) -> None:
        self._ensure_panel()
        if self._panel is None:
            return
        hint = f"{format_unlock_combo(combo, joiner=' と ')} を同時に押し続けてください"
        if self._title_label is not None:
            self._title_label.setStringValue_(self.TITLE)
        if self._hint_label is not None and hint != self._hint_text:
            self._hint_label.setStringValue_(hint)
            self._hint_text = hint
        if self._visible:
            return
        self._visible = True
        self._generation += 1
        self._panel.setAlphaValue_(0.0)
        self._panel.orderFrontRegardless()
        self._animate_alpha(1.0)

    def hide(self, *, immediate: bool = False) -> None:
        if self._panel is None:
            return
        if immediate:
            self._visible = False
            self._generation += 1
            self._panel.setAlphaValue_(0.0)
            self._panel.orderOut_(None)
            return
        if not self._visible:
            return
        self._visible = False
        self._generation += 1
        generation = self._generation
        self._animate_alpha(0.0)
        try:
            from PyObjCTools import AppHelper

            AppHelper.callLater(self.FADE_SECONDS + 0.05, self._finish_hide, generation)
        except Exception:
            log.debug("could not schedule lock prompt fade-out", exc_info=True)
            self._finish_hide(generation)

    def _finish_hide(self, generation: int) -> None:
        if generation != self._generation or self._visible or self._panel is None:
            return
        self._panel.setAlphaValue_(0.0)
        self._panel.orderOut_(None)

    def close(self) -> None:
        self.hide(immediate=True)


class NodiApp(rumps.App):
    def __init__(
        self,
        controller: Controller,
        loop: TrackingLoop,
        config_path: Path,
        reload_config: Callable[[], Config | tuple[Config, bool]],
        *,
        window_factory: Callable[[WindowActions], Any] | None = None,
        permission_provider: Callable[[], PermissionSnapshot] | None = None,
    ):
        menubar_icon = resources.find_resource("assets", "menubar-icon.png")
        super().__init__(
            "Nodi",
            title=None,
            icon=str(menubar_icon) if menubar_icon is not None else None,
            template=True if menubar_icon is not None else None,
            quit_button=None,
        )
        self._controller = controller
        self._loop = loop
        self._config_path = config_path
        self._reload_config = reload_config
        self._fatal: str | None = None
        self._notice: str | None = None  # transient problem to show in the status line
        self._lock_prompt: _CornixLockPrompt | None = None
        self._hotkey = GlobalHotkey(
            on_action=self._on_hotkey_action,
            hold_handlers={"fine-mode": self._on_fine_mode_hotkey},
            bindings=controller.config.hotkeys.bindings(),
            mouse_triggers_enabled=controller.config.click_triggers.enabled,
        )
        self._hotkey.on_escape = controller.request_end_drag
        self._hotkey.reserve_mouse_down = controller.reserves_left_down
        self._window_factory = window_factory
        self._permission_provider = permission_provider or permissions.query_permissions
        self._window: Any | None = None
        self._permissions: PermissionSnapshot | None = None
        self._tick_count = 0
        self._pending_show_window = False
        self._state_key = controller.state.value
        self._menu_bar_symbol_name = "cursorarrow.rays"
        self._main_menu_refs: dict[str, Any] | None = None
        self._delegate_bridge: Any | None = None

        hk = controller.config.hotkeys
        self._open_item = rumps.MenuItem(
            "Open Nodi", callback=self._on_open_window, key="o"
        )
        self._status_item = rumps.MenuItem("Starting…")
        self._cal_status_item = rumps.MenuItem(self._controller.calibration_status)
        self._magnet_status_item = rumps.MenuItem(self._controller.magnet_status)
        self._cornix_status_item = rumps.MenuItem(self._controller.cornix_status)
        self._fine_status_item = rumps.MenuItem(self._controller.fine_status)
        self._light_status_item = rumps.MenuItem(self._controller.light_status)
        self._guard_status_item = rumps.MenuItem(self._controller.input_guard_status)
        self._hotkey_warn_item = rumps.MenuItem("")
        self._pause_item = rumps.MenuItem(
            _with_hotkey("Pause", hk.pause), callback=self._on_pause
        )
        self._magnet_item = rumps.MenuItem(
            _with_hotkey("Magnet snap", hk.magnet_toggle), callback=self._on_toggle_magnet
        )
        self._guard_item = rumps.MenuItem("Input guard", callback=self._on_toggle_guard)
        self._simple_cal_item = rumps.MenuItem(
            _with_hotkey("Simple calibration (center only)", hk.simple_calibrate),
            callback=self._on_simple_calibrate,
        )
        self._recenter_item = rumps.MenuItem(
            _with_hotkey("Recenter — look at center", hk.recenter),
            callback=self._on_recenter,
        )
        self.menu = [
            self._open_item,
            None,
            self._status_item,
            self._cal_status_item,
            self._magnet_status_item,
            self._cornix_status_item,
            self._fine_status_item,
            self._light_status_item,
            self._guard_status_item,
            self._hotkey_warn_item,
            None,
            self._pause_item,
            self._magnet_item,
            self._guard_item,
            self._simple_cal_item,
            self._recenter_item,
            rumps.MenuItem("Full calibration", callback=self._on_recalibrate),
            rumps.MenuItem("Reload config", callback=self._on_reload),
            rumps.MenuItem("Open config", callback=self._on_open_config),
            None,
            rumps.MenuItem("Quit", callback=self._on_quit),
        ]
        self._sync_hotkey_labels()
        self._timer = rumps.Timer(self._tick, 0.25)
        self._first_tick = True

    # ------------------------------------------------------------------ read-only state
    @property
    def state_key(self) -> str:
        """Current normalized state key (also used to pick the menu bar symbol)."""
        return self._state_key

    @property
    def menu_bar_symbol(self) -> str:
        return menu_bar_symbol(
            self._state_key, fatal=bool(self._fatal), notice=bool(self._notice)
        )

    # ------------------------------------------------------------------ menu labels
    def _sync_hotkey_labels(self) -> None:
        hk = self._controller.config.hotkeys
        verb = "Resume" if self._controller.state == State.PAUSED else "Pause"
        self._pause_item.title = _with_hotkey(verb, hk.pause)
        self._magnet_item.title = _with_hotkey("Magnet snap", hk.magnet_toggle)
        self._magnet_item.state = 1 if self._controller.magnet_enabled else 0
        self._guard_item.state = 1 if self._controller.config.input_guard.enabled else 0
        self._simple_cal_item.title = _with_hotkey(
            "Simple calibration (center only)", hk.simple_calibrate
        )
        self._recenter_item.title = _with_hotkey("Recenter — look at center", hk.recenter)
        if hk.warnings:
            self._hotkey_warn_item.title = f"⚠️ {hk.warnings[0]}"
            if hasattr(self._hotkey_warn_item, "_menuitem"):
                self._hotkey_warn_item._menuitem.setHidden_(False)
        else:
            self._hotkey_warn_item.title = ""
            if hasattr(self._hotkey_warn_item, "_menuitem"):
                self._hotkey_warn_item._menuitem.setHidden_(True)

    # ------------------------------------------------------------------ events from worker
    def on_loop_event(self, kind: str, **info: object) -> None:
        """Called from the worker thread: only stash data, the timer renders it."""
        if kind == "fatal":
            self._fatal = str(info.get("message"))
        elif kind == "camera_error":
            self._notice = str(info.get("message"))
        elif kind == "camera_ok":
            self._notice = None

    # ------------------------------------------------------------------ main thread
    def run(self, **options) -> None:  # type: ignore[override]
        try:
            import AppKit

            nsapp = AppKit.NSApplication.sharedApplication()
            # A regular app: Dock icon, application menu, and a standard main window.
            nsapp.setActivationPolicy_(getattr(AppKit, "NSApplicationActivationPolicyRegular", 0))
        except Exception:
            log.debug("could not set regular activation policy", exc_info=True)
        # Install the global pointer monitor on the main thread before the event loop runs.
        self._controller.start_input_guard()
        signal.signal(signal.SIGTERM, lambda *_: self._quit())
        try:
            from rumps.rumps import events as rumps_events

            rumps_events.before_start.register(self._on_before_start)
        except Exception:
            log.debug("could not register rumps before_start handler", exc_info=True)
        self._timer.start()
        super().run(**options)

    def _on_before_start(self) -> None:
        try:
            self._install_menu_and_icon()
        except Exception:
            log.exception("could not install the application menu or menu bar icon")
        try:
            self.show_main_window()
        except Exception:
            log.exception("could not show the main window")

    def _install_menu_and_icon(self) -> None:
        import AppKit

        from .app_menus import (
            install_app_delegate_bridge,
            install_standard_main_menu,
            set_dev_app_icon,
        )

        nsapp = AppKit.NSApplication.sharedApplication()
        set_dev_app_icon()
        self._main_menu_refs = install_standard_main_menu(
            nsapp, on_open_window=self._on_open_window, on_quit=self._quit
        )
        self._delegate_bridge = install_app_delegate_bridge(
            nsapp, nsapp.delegate(), self._on_open_window
        )
        self._apply_menu_bar_icon(force=True)

    def _apply_menu_bar_icon(self, *, force: bool = False) -> None:
        symbol = self.menu_bar_symbol
        if not force and symbol == self._menu_bar_symbol_name:
            self._update_menu_bar_tooltip()
            return
        self._menu_bar_symbol_name = symbol
        try:
            import AppKit

            nsapp = getattr(self, "_nsapp", None)
            status_item = getattr(nsapp, "nsstatusitem", None) if nsapp is not None else None
            if status_item is None:
                return
            button = status_item.button()
            if button is None:
                return
            image = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
                symbol, "Nodi"
            )
            if image is not None:
                try:
                    config = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
                        16.0, getattr(AppKit, "NSFontWeightMedium", 0.23)
                    )
                    if config is not None:
                        configured = image.imageWithSymbolConfiguration_(config)
                        if configured is not None:
                            image = configured
                except Exception:
                    log.debug("could not configure menu bar symbol", exc_info=True)
                try:
                    image.setTemplate_(True)
                except Exception:
                    pass
                button.setImage_(image)
            button.setTitle_("")
            try:
                button.setAccessibilityLabel_("Nodi")
            except Exception:
                pass
            self._update_menu_bar_tooltip()
        except Exception:
            log.debug("could not update menu bar icon", exc_info=True)

    def _update_menu_bar_tooltip(self) -> None:
        try:
            nsapp = getattr(self, "_nsapp", None)
            status_item = getattr(nsapp, "nsstatusitem", None) if nsapp is not None else None
            if status_item is None:
                return
            button = status_item.button()
            if button is None:
                return
            snapshot = self._current_snapshot()
            button.setToolTip_(f"Nodi — {snapshot.header.title}")
        except Exception:
            log.debug("could not update menu bar tooltip", exc_info=True)

    # ------------------------------------------------------------------ main window
    def _current_snapshot(self):
        if self._permissions is None:
            self._refresh_permissions(force=True)
        return build_window_snapshot(
            self._controller,
            fatal=self._fatal,
            notice=self._notice,
            permissions=self._permissions,
        )

    def _refresh_permissions(self, *, force: bool = False) -> None:
        if not force and self._permissions is not None:
            return
        try:
            self._permissions = self._permission_provider()
        except Exception:
            log.debug("could not query permissions", exc_info=True)
            self._permissions = PermissionSnapshot()

    def _window_actions(self) -> WindowActions:
        return WindowActions(
            toggle_pause=self._on_pause,
            set_magnet=self._set_magnet,
            set_guard=self._set_guard,
            set_fine_mode=self._set_fine_mode,
            simple_calibrate=self._on_simple_calibrate,
            recenter=self._on_recenter,
            full_calibrate=self._on_recalibrate,
            reload_config=self._on_reload,
            open_config=self._on_open_config,
            quit=self._on_quit,
            open_privacy_settings=self._open_privacy_settings,
            open_project=self._open_project,
            save_shortcuts=self._save_shortcuts,
            save_guard_exclusions=self._save_guard_exclusions,
            list_hid_devices=self._list_hid_devices,
            set_cornix=self._set_cornix,
            set_click_triggers=self._set_click_triggers,
            login_item=login_item,
            set_external_drag=self._set_external_drag,
            set_click_output=self._set_click_output,
        )

    def _default_window_factory(self, actions: WindowActions) -> Any:
        from .main_window import create_main_window

        return create_main_window(actions)

    def show_main_window(self) -> bool:
        """Create (if needed) and bring the main window to the front. Never raises."""
        try:
            if self._window is None:
                factory = self._window_factory or self._default_window_factory
                self._window = factory(self._window_actions())
            self._refresh_permissions(force=self._permissions is None)
            self._window.apply(self._current_snapshot())
            self._window.show()
            return True
        except Exception:
            log.exception("could not show the main window; continuing with the menu bar")
            self._window = None
            return False

    def request_show_window(self) -> None:
        """Thread-safe request (IPC thread) handled on the main thread by the timer."""
        self._pending_show_window = True

    def _refresh_window(self, *, refresh_permissions: bool = False) -> None:
        if self._window is None:
            return
        try:
            if refresh_permissions:
                self._refresh_permissions(force=True)
            self._window.apply(self._current_snapshot())
        except Exception:
            log.exception("could not update the main window")

    def _on_open_window(self, _item: Any = None) -> None:
        self.show_main_window()

    def _tick(self, _timer: rumps.Timer) -> None:
        if self._first_tick:
            self._first_tick = False
            # rumps installs its own SIGINT handler (a Mach port) right before the event loop
            # starts, which would end the process without our teardown. Take it over here.
            try:
                from PyObjCTools import MachSignals

                MachSignals.signal(signal.SIGINT, lambda _signum: self._quit())
                MachSignals.signal(signal.SIGTERM, lambda _signum: self._quit())
            except Exception:
                log.debug("could not install the SIGINT/SIGTERM handlers", exc_info=True)
            if not self._hotkey.install():
                log.warning("global hotkey unavailable; use the menu bar or 'nodi trigger'")
            if accessibility_trusted() is False:
                hk = self._controller.config.hotkeys
                active = " / ".join(label for label in hk.to_action_specs().values() if label)
                log.warning(
                    "Accessibility permission is missing for this app/terminal. Cursor movement, "
                    "AX magnet snap, and global hotkeys (%s) may not work; see the README.",
                    active or "none",
                )
        if self._loop.stopped:
            self._close_cornix_lock_prompt()
            return
        state = self._controller.state
        self._cal_status_item.title = self._controller.calibration_status
        self._magnet_status_item.title = self._controller.magnet_status
        self._cornix_status_item.title = self._controller.cornix_status
        self._fine_status_item.title = self._controller.fine_status
        self._light_status_item.title = self._controller.light_status
        self._guard_status_item.title = self._controller.input_guard_status
        self._sync_hotkey_labels()
        if self._fatal:
            self._close_cornix_lock_prompt()
            self._state_key = "stopped"
            self._status_item.title = f"Stopped: {self._fatal.splitlines()[0]}"
            self._apply_menu_bar_icon()
            self._refresh_window()
            if self._pending_show_window:
                self._pending_show_window = False
                self.show_main_window()
            return
        self._sync_cornix_lock_prompt()
        self._state_key = state.value
        status_text = self._notice or self._controller.status
        if self._controller.fine_active:
            status_text = f"{status_text} ({self._controller.fine_status})"
        self._status_item.title = status_text
        self._apply_menu_bar_icon()
        self._tick_count += 1
        if self._window is not None:
            refresh = self._permissions is None or (self._tick_count % 8 == 0)
            self._refresh_window(refresh_permissions=refresh)
        else:
            self._update_menu_bar_tooltip()
        if self._pending_show_window:
            self._pending_show_window = False
            self.show_main_window()

    def _sync_cornix_lock_prompt(self) -> None:
        if self._controller.cornix_locked:
            if self._lock_prompt is None:
                self._lock_prompt = _CornixLockPrompt()
            try:
                self._lock_prompt.show(self._controller.cornix_unlock_combo)
            except Exception:
                log.debug("could not show Cornix lock prompt", exc_info=True)
        elif self._lock_prompt is not None:
            try:
                self._lock_prompt.hide()
            except Exception:
                log.debug("could not hide Cornix lock prompt", exc_info=True)

    def _close_cornix_lock_prompt(self) -> None:
        prompt = self._lock_prompt
        if prompt is None:
            return
        try:
            prompt.close()
        except Exception:
            log.debug("could not close Cornix lock prompt", exc_info=True)

    # ------------------------------------------------------------------ callbacks
    def _on_hotkey_action(self, action_id: str) -> None:
        """Run a bound shortcut action through the same dispatcher as `nodi trigger`."""
        reply = dispatch_command(self._controller, action_id)
        if reply.startswith("error:"):
            log.warning("hotkey action %r failed: %s", action_id, reply)

    def _on_fine_mode_hotkey(self, active: bool) -> None:
        # Hold-to-slow: active while the key is down, released on key up.
        self._controller.request_set_fine_mode(active)

    def _save_shortcuts(self, specs: Mapping[str, str]) -> str | None:
        """Persist shortcut bindings from the GUI, then apply them to the live app.

        Returns ``None`` on success or a user-facing Japanese error message.
        """
        try:
            hotkeys = HotkeyConfig.from_action_specs(specs)
            save_hotkeys(hotkeys, self._config_path)
        except ConfigError as e:
            log.warning("could not save shortcuts: %s", e)
            return f"ショートカットを保存できませんでした: {e}"
        except OSError as e:
            log.warning("could not write %s: %s", self._config_path, e)
            return f"設定ファイルに書き込めませんでした: {e}"
        self._controller.request_set_hotkeys(hotkeys)
        self._hotkey.set_bindings(hotkeys.bindings())
        self._sync_hotkey_labels()
        return None

    def _save_guard_exclusions(
        self, excluded_devices: tuple[ExcludedDevice, ...]
    ) -> str | None:
        """Persist input-guard device exclusions and apply them to the live guard."""
        try:
            normalized = save_input_guard_exclusions(
                tuple(excluded_devices), self._config_path
            )
        except ConfigError as e:
            log.warning("could not save input guard exclusions: %s", e)
            return f"除外機器を保存できませんでした: {e}"
        except OSError as e:
            log.warning("could not write %s: %s", self._config_path, e)
            return f"設定ファイルに書き込めませんでした: {e}"
        self._controller.request_set_guard_exclusions(normalized)
        return None

    def _list_hid_devices(self) -> list[Any]:
        try:
            return list(discover_hid_devices())
        except Exception:
            log.debug("could not enumerate HID devices", exc_info=True)
            return []

    def _on_pause(self, _item: Any = None) -> None:
        self._controller.request_toggle_pause()

    def _on_toggle_magnet(self, _item: Any = None) -> None:
        self._controller.request_toggle_magnet()

    def _set_magnet(self, enabled: bool) -> None:
        self._controller.request_set_magnet(bool(enabled))

    def _on_toggle_guard(self, _item: Any = None) -> None:
        self._controller.request_toggle_input_guard()

    def _set_guard(self, enabled: bool) -> None:
        self._controller.request_set_input_guard(bool(enabled))

    def _set_fine_mode(self, enabled: bool) -> None:
        self._controller.request_set_fine_mode(bool(enabled))

    def _set_cornix(self, enabled: bool) -> None:
        value = bool(enabled)
        try:
            save_cornix_enabled(value, self._config_path)
        except (ConfigError, OSError) as e:
            log.warning("could not save Cornix setting: %s", e)
        self._controller.request_set_cornix(value)

    def _set_click_triggers(self, enabled: bool) -> None:
        value = bool(enabled)
        try:
            save_click_triggers_enabled(value, self._config_path)
        except (ConfigError, OSError) as e:
            log.warning("could not save click trigger setting: %s", e)
        self._controller.request_set_click_triggers(value)
        self._hotkey.set_mouse_triggers_enabled(value)

    def _set_external_drag(self, enabled: bool) -> None:
        save_external_drag(enabled, self._config_path)
        self._controller.request_set_external_drag(enabled)

    def _set_click_output(self, enabled: bool) -> None:
        value = bool(enabled)
        try:
            save_click_output_enabled(value, self._config_path)
        except (ConfigError, OSError) as e:
            log.warning("could not save click output setting: %s", e)
        self._controller.request_set_click_output(value)

    def _on_simple_calibrate(self, _item: Any = None) -> None:
        self._controller.request_simple_calibrate()

    def _on_recenter(self, _item: Any = None) -> None:
        self._controller.request_recenter()

    def _on_recalibrate(self, _item: Any = None) -> None:
        self._controller.request_recalibrate()

    def _on_reload(self, _item: Any = None) -> None:
        try:
            loaded = self._reload_config()
        except ConfigError as e:
            log.error("reload failed: %s", e)
            rumps.alert("nodi: config not reloaded", str(e))
            return
        if isinstance(loaded, tuple):
            config, has_saved = loaded
            self._controller.request_reload(config, has_saved_calibration=has_saved)
        else:
            config = loaded
            self._controller.request_reload(config)
        self._hotkey.set_bindings(config.hotkeys.bindings())
        self._hotkey.set_mouse_triggers_enabled(config.click_triggers.enabled)

    def _on_open_config(self, _item: Any = None) -> None:
        subprocess.Popen(["open", "-t", str(self._config_path)])

    def _open_privacy_settings(self, key: str) -> bool:
        return permissions.open_privacy_settings(key)

    def _open_project(self) -> None:
        try:
            subprocess.Popen(["/usr/bin/open", "https://github.com/yukurust/keybind2me"])
        except OSError:
            log.debug("could not open the project URL", exc_info=True)

    def _on_quit(self, _item: Any = None) -> None:
        self._quit()

    def _quit(self) -> None:
        # Stop touching the cursor first, then tear down.
        self._close_cornix_lock_prompt()
        if self._window is not None:
            try:
                self._window.hide()
            except Exception:
                log.debug("could not hide the main window on quit", exc_info=True)
        self._controller.stop()
        self._hotkey.uninstall()
        self._loop.stop()
        rumps.quit_application()
