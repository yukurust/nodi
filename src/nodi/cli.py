"""Command line entry point: ``nodi`` / ``python -m nodi``."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from . import __version__
from .ambient_light import (
    AmbientLightMonitor,
    AmbientLightSettings,
    IOKitLuxReader,
    format_lux,
)
from .announcer import Announcer
from .config import (
    CONFIG_PATH,
    Config,
    ConfigError,
    Overrides,
    ensure_config_file,
    load_config_state,
    save_calibration,
    save_cornix_fine_keys,
)
from .controller import Controller
from .cornix import (
    CornixCell,
    CornixMonitor,
    CornixSettings,
    format_unlock_combo,
    pressed_cells_in_matrix,
)
from .cursor import QuartzCursor, ScreenRect, VirtualCursor, primary_display_rect
from .display_power import DisplayPower
from .input_guard import InputGuardMonitor
from .ipc import (
    CONTROL_SOCKET_PATH,
    TRIGGER_ACTIONS,
    ControlError,
    ControlServer,
    activate_running_instance,
    send_trigger,
)
from .magnet import MacOSAXProvider, NoopAXProvider
from .runner import TrackingLoop

log = logging.getLogger("nodi")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodi",
        description="Move the macOS cursor to an absolute position given by your head pose. "
        "General users only need the camera and Accessibility permissions; optional click "
        "output commands and Cornix/Vial Raw HID integration are configured in the app.",
        epilog=(
            "To trigger an action on a running nodi instance from the command line:\n"
            f"  nodi trigger {{{','.join(TRIGGER_ACTIONS)}}}\n"
            "To inspect the Cornix LP key matrix without the camera or cursor control:\n"
            "  nodi cornix-watch\n"
            "  nodi cornix-learn\n"
            "To watch the ambient light sensor without the camera or cursor control:\n"
            "  nodi light-watch"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config", type=Path, default=CONFIG_PATH, help=f"config file ({CONFIG_PATH})")
    p.add_argument(
        "--socket",
        type=Path,
        default=CONTROL_SOCKET_PATH,
        help=f"control socket for 'nodi trigger' ({CONTROL_SOCKET_PATH})",
    )
    p.add_argument(
        "--camera", type=int, dest="camera_index", help="camera index (config: camera_index)"
    )
    p.add_argument("--gain", type=float, help="gain for both axes (overrides gain_x/gain_y)")
    p.add_argument("--gain-x", type=float, help="horizontal gain; >1 faster, <1 slower")
    p.add_argument("--gain-y", type=float, help="vertical gain; >1 faster, <1 slower")
    p.add_argument("--curve", type=float, help="response curve; >1 = finer near the center")
    p.add_argument("--min-cutoff", type=float, help="One Euro min_cutoff (Hz); lower = smoother")
    p.add_argument("--beta", type=float, help="One Euro beta; higher = less lag when moving")
    p.add_argument(
        "--no-magnet",
        action="store_true",
        help="disable AX magnetic snap to actionable UI elements",
    )
    cornix_group = p.add_mutually_exclusive_group()
    cornix_group.add_argument(
        "--cornix",
        action="store_true",
        help="enable the optional Cornix/Vial Raw HID integration (off by default)",
    )
    cornix_group.add_argument(
        "--no-cornix",
        action="store_true",
        help="disable the optional Cornix/Vial Raw HID integration (the default)",
    )
    p.add_argument(
        "--no-ambient-light",
        action="store_true",
        help="disable the ambient light sensor dark pause (light guard)",
    )
    p.add_argument(
        "--no-input-guard",
        action="store_true",
        help="disable pausing nodi cursor control after trackpad/mouse input",
    )
    p.add_argument(
        "--click-triggers",
        action="store_true",
        help="allow mouse button clicks as shortcut triggers (off by default)",
    )
    p.add_argument(
        "--no-click-triggers",
        action="store_true",
        help="disable mouse button clicks as shortcut triggers (the default)",
    )
    p.add_argument(
        "--click-output",
        action="store_true",
        help="enable synthesized left/right/middle click commands (on by default)",
    )
    p.add_argument(
        "--no-click-output",
        action="store_true",
        help="disable synthesized click commands (recommended with Vial click setups)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="log yaw/pitch and the mapped point, never move the cursor (no menu bar, "
        "no Accessibility permission needed)",
    )
    cal_group = p.add_mutually_exclusive_group()
    cal_group.add_argument(
        "--calibrate",
        action="store_true",
        help="run the 5-point calibration flow on startup",
    )
    cal_group.add_argument(
        "--simple-calibrate",
        action="store_true",
        help="run simple 1-point center calibration on startup (sets neutral + default range)",
    )
    cal_group.add_argument(
        "--auto-recenter",
        action="store_true",
        help="on startup, wait for a stable face, prompt 'center' for 1.5s, and capture neutral",
    )
    cal_group.add_argument(
        "--use-saved-calibration",
        action="store_true",
        help="skip startup 5-point calibration (default behavior; kept for compatibility)",
    )
    p.add_argument(
        "--no-menubar",
        action="store_true",
        help="run in the terminal without the menu bar item (stop with Ctrl-C)",
    )
    p.add_argument(
        "--log-interval",
        type=float,
        default=0.2,
        help="seconds between pose log lines in --dry-run / -v (default 0.2)",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="log every pose line while running")
    p.add_argument("--version", action="version", version=f"nodi {__version__}")
    return p


def build_trigger_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodi trigger",
        description="Trigger an action on an already-running nodi process.",
    )
    p.add_argument("action", choices=TRIGGER_ACTIONS, help="action to trigger")
    p.add_argument(
        "--socket",
        type=Path,
        default=CONTROL_SOCKET_PATH,
        help=f"control socket path ({CONTROL_SOCKET_PATH})",
    )
    return p


def build_cornix_watch_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodi cornix-watch",
        description="Watch the Cornix LP raw HID switch matrix and print pressed row/col cells. "
        "Does not use the camera or move the cursor.",
    )
    p.add_argument("--config", type=Path, default=CONFIG_PATH, help=f"config file ({CONFIG_PATH})")
    p.add_argument(
        "--poll-ms",
        type=float,
        default=None,
        help="override the polling interval in milliseconds",
    )
    return p


def build_cornix_learn_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodi cornix-learn",
        description="Wait for the next pressed Cornix LP cell and save it to cornix.fine_keys.",
    )
    p.add_argument("--config", type=Path, default=CONFIG_PATH, help=f"config file ({CONFIG_PATH})")
    p.add_argument(
        "--add",
        action="store_true",
        help="append the detected cell to the existing cornix.fine_keys instead of replacing it",
    )
    return p


def build_light_watch_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nodi light-watch",
        description="Print the ambient light sensor (ALS) reading periodically. "
        "Uses IORegistry CurrentLux; does not use the camera or move the cursor.",
    )
    p.add_argument("--config", type=Path, default=CONFIG_PATH, help=f"config file ({CONFIG_PATH})")
    p.add_argument(
        "--poll-ms",
        type=float,
        default=None,
        help="override the polling interval in milliseconds",
    )
    return p


def overrides_from_args(args: argparse.Namespace) -> Overrides:
    cornix_enabled = None
    if getattr(args, "cornix", False):
        cornix_enabled = True
    elif args.no_cornix:
        cornix_enabled = False
    click_triggers_enabled = None
    if getattr(args, "click_triggers", False):
        click_triggers_enabled = True
    elif getattr(args, "no_click_triggers", False):
        click_triggers_enabled = False
    click_output_enabled = None
    if getattr(args, "click_output", False):
        click_output_enabled = True
    elif getattr(args, "no_click_output", False):
        click_output_enabled = False
    return Overrides(
        camera_index=args.camera_index,
        gain_x=args.gain_x if args.gain_x is not None else args.gain,
        gain_y=args.gain_y if args.gain_y is not None else args.gain,
        curve=args.curve,
        min_cutoff=args.min_cutoff,
        beta=args.beta,
        magnet_enabled=False if args.no_magnet else None,
        cornix_enabled=cornix_enabled,
        ambient_light_enabled=False if args.no_ambient_light else None,
        input_guard_enabled=False if args.no_input_guard else None,
        click_triggers_enabled=click_triggers_enabled,
        click_output_enabled=click_output_enabled,
    )


def _make_loader(path: Path, overrides: Overrides):
    def load() -> tuple[Config, bool]:
        cfg, has_saved = load_config_state(path)
        return overrides.apply(cfg), has_saved

    return load


def _hotkey_summary(config: Config) -> str:
    specs = config.hotkeys.to_action_specs()
    names = {
        "simple-calibrate": "simple calibrate",
        "recenter": "recenter",
        "toggle-pause": "pause",
        "toggle-magnet": "magnet",
        "fine-mode": "fine",
        "calibrate": "full calibrate",
        "toggle-guard": "guard",
        "pause": "pause (command)",
        "resume": "resume (command)",
        "magnet-on": "magnet on",
        "magnet-off": "magnet off",
        "guard-on": "guard on",
        "guard-off": "guard off",
        "fine-on": "fine on",
        "fine-off": "fine off",
        "toggle-fine": "toggle fine",
    }
    order = (
        "simple-calibrate",
        "recenter",
        "toggle-pause",
        "toggle-magnet",
        "fine-mode",
    )
    parts = []
    for action_id in order + tuple(aid for aid in specs if aid not in order):
        label = specs.get(action_id, "")
        if label:
            parts.append(f"{label} {names.get(action_id, action_id)}")
    return ", ".join(parts) if parts else "hotkeys disabled"


def _startup_message(args: argparse.Namespace, config: Config, has_saved: bool) -> str:
    keys = _hotkey_summary(config)
    if args.calibrate:
        return (
            "nodi is running (menu bar icon + Nodi window). 5-point calibration "
            "starts now: follow the spoken prompts (center, left, right, up, down)."
        )
    if args.simple_calibrate:
        return (
            "nodi is running (menu bar icon + Nodi window). Simple calibration "
            f"(center only) starts now: look at the center of the screen. ({keys})"
        )
    if args.auto_recenter:
        return (
            "nodi is running (menu bar icon + Nodi window). Auto-recenter will prompt "
            f"'center' (1.5s) once your face is stable. ({keys})"
        )
    if has_saved:
        return f"nodi is running using saved calibration. ({keys})"
    return (
        "nodi is running with default range (neutral set from first stable face). "
        f"({keys})"
    )


def _run_trigger(argv: list[str]) -> int:
    args = build_trigger_parser().parse_args(argv)
    try:
        reply = send_trigger(args.action, args.socket)
    except ControlError as e:
        print(f"nodi: {e}", file=sys.stderr)
        return 1
    print(reply)
    return 0


def _format_cells(cells: tuple[CornixCell, ...] | list[CornixCell]) -> str:
    return ", ".join(cell.label() for cell in cells) if cells else "none"


def _load_cornix_settings(path: Path, *, poll_ms: float | None = None) -> CornixSettings:
    config, _ = load_config_state(path)
    settings = replace(config.cornix, enabled=True)
    if poll_ms is not None:
        if not poll_ms > 0:
            raise ConfigError(f"--poll-ms must be > 0, got {poll_ms!r}")
        settings = replace(settings, poll_ms=float(poll_ms))
    return settings


def _run_cornix_watch(argv: list[str]) -> int:
    args = build_cornix_watch_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        settings = _load_cornix_settings(args.config, poll_ms=args.poll_ms)
    except ConfigError as e:
        print(f"nodi: config error: {e}", file=sys.stderr)
        return 2
    monitor = CornixMonitor(settings)
    monitor.start()
    print(
        f"Watching Cornix LP raw HID (poll {settings.poll_ms:g} ms). "
        "Does not use the camera or move the cursor."
    )
    print(f"fine_keys: {_format_cells(settings.fine_keys)}")
    print("Press keys to see their row / col; Ctrl-C to quit.")
    last_cells: tuple[CornixCell, ...] | None = None
    last_warning: str | None = None
    last_locked: bool | None = None
    last_combo: tuple[CornixCell, ...] | None = None
    try:
        while True:
            warning = monitor.warning
            if warning != last_warning:
                if warning:
                    print(f"⚠️  Cornix unavailable: {warning} (retrying)", flush=True)
                elif last_warning is not None:
                    print("Cornix connected.", flush=True)
                last_warning = warning
            locked = monitor.locked
            if locked:
                combo = monitor.unlock_combo
                if last_locked is not True:
                    print(
                        f"Cornix is locked (hold {format_unlock_combo(combo)} to unlock)",
                        flush=True,
                    )
                    last_combo = combo
                elif combo != last_combo:
                    print(
                        f"Cornix unlock combo: {format_unlock_combo(combo)}",
                        flush=True,
                    )
                    last_combo = combo
                last_locked = True
                last_cells = None
                time.sleep(0.02)
                continue
            if last_locked is True:
                print("Cornix unlocked. Watching switch matrix.", flush=True)
            last_locked = False
            last_combo = None
            matrix = monitor.matrix
            cells = pressed_cells_in_matrix(matrix) if matrix is not None else ()
            if cells != last_cells:
                if last_cells is None:
                    if cells:
                        print(f"pressed: {_format_cells(cells)}", flush=True)
                else:
                    added = tuple(c for c in cells if c not in last_cells)
                    removed = tuple(c for c in last_cells if c not in cells)
                    if added:
                        line = f"down: {_format_cells(added)}"
                        if any(c in settings.fine_keys for c in added):
                            line += "  (in cornix.fine_keys)"
                        print(line, flush=True)
                    if removed:
                        print(f"up:   {_format_cells(removed)}", flush=True)
                    print(f"pressed: {_format_cells(cells)}", flush=True)
                last_cells = cells
            time.sleep(0.02)
    except KeyboardInterrupt:
        print()
        return 0
    finally:
        monitor.close()


def _run_cornix_learn(argv: list[str]) -> int:
    args = build_cornix_learn_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        settings = _load_cornix_settings(args.config)
    except ConfigError as e:
        print(f"nodi: config error: {e}", file=sys.stderr)
        return 2
    monitor = CornixMonitor(settings)
    monitor.start()
    print(
        "Waiting for the next Cornix LP key press to learn its fine_keys cell "
        "(Ctrl-C to cancel)…"
    )
    try:
        # Wait until the device has answered at least once.
        while monitor.matrix is None:
            time.sleep(0.02)
        cell: CornixCell | None = None
        while cell is None:
            cells = pressed_cells_in_matrix(monitor.matrix or b"")
            if cells:
                cell = cells[0]
                break
            time.sleep(0.02)
        print(f"Detected: {cell.label()}")
        try:
            save_cornix_fine_keys((cell,), args.config, append=args.add)
        except ConfigError as e:
            print(f"nodi: could not save config: {e}", file=sys.stderr)
            return 2
        print(f"Saved cornix.fine_keys in {args.config}")
        return 0
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 0
    finally:
        monitor.close()


def _load_light_settings(path: Path, *, poll_ms: float | None = None) -> AmbientLightSettings:
    config, _ = load_config_state(path)
    settings = replace(config.ambient_light, enabled=True)
    if poll_ms is not None:
        if not poll_ms > 0:
            raise ConfigError(f"--poll-ms must be > 0, got {poll_ms!r}")
        settings = replace(settings, poll_ms=float(poll_ms))
    return settings


def _run_light_watch(argv: list[str]) -> int:
    args = build_light_watch_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        settings = _load_light_settings(args.config, poll_ms=args.poll_ms)
    except ConfigError as e:
        print(f"nodi: config error: {e}", file=sys.stderr)
        return 2
    print(
        f"Watching ambient light sensor (IORegistry AppleSPUVD6286 CurrentLux, "
        f"poll {settings.poll_ms:g} ms; dark below {format_lux(settings.min_lux)} lux, "
        f"resume at {format_lux(settings.resume_lux)} lux)."
    )
    print("Does not use the camera or move the cursor. Ctrl-C to quit.", flush=True)
    reader = IOKitLuxReader()
    try:
        while True:
            stamp = time.strftime("%H:%M:%S")
            try:
                lux = reader.read()
            except Exception as e:
                print(f"{stamp}  ⚠️  unavailable: {e}", flush=True)
            else:
                note = ""
                if lux < settings.min_lux:
                    note = "  (too dark: would dark-pause)"
                elif lux < settings.resume_lux:
                    note = "  (between min_lux and resume_lux: stays paused if dark)"
                print(f"{stamp}  {format_lux(lux)} lux{note}", flush=True)
            time.sleep(settings.poll_ms / 1000.0)
    except KeyboardInterrupt:
        print()
        return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "trigger":
        return _run_trigger(raw_argv[1:])
    if raw_argv and raw_argv[0] == "cornix-watch":
        return _run_cornix_watch(raw_argv[1:])
    if raw_argv and raw_argv[0] == "cornix-learn":
        return _run_cornix_learn(raw_argv[1:])
    if raw_argv and raw_argv[0] == "light-watch":
        return _run_light_watch(raw_argv[1:])

    args = build_parser().parse_args(raw_argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    overrides = overrides_from_args(args)
    load = _make_loader(args.config, overrides)
    try:
        config, has_saved = load()
        if not args.dry_run:
            ensure_config_file(args.config)
    except ConfigError as e:
        print(f"nodi: config error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"nodi: cannot prepare the config file: {e}", file=sys.stderr)
        return 2

    if args.dry_run:
        try:
            rect = primary_display_rect()
        except Exception:
            rect = ScreenRect(0.0, 0.0, 1512.0, 982.0)
        cursor = VirtualCursor(rect)
        ax_provider = NoopAXProvider()
    else:
        # Launching the GUI while another instance already owns the control socket
        # should bring that instance's main window to the front instead of running twice.
        if not args.no_menubar and activate_running_instance(args.socket):
            print(
                "nodi is already running; focused the existing instance "
                "(an older instance without a main window may still be running)."
            )
            return 0
        cursor = QuartzCursor()
        ax_provider = MacOSAXProvider()

    announcer = Announcer(config.voice_prompts)

    def on_event(kind: str, **info: object) -> None:
        announcer.handle(kind, **info)

    controller = Controller(
        config,
        cursor,
        on_event=on_event,
        save_calibration=lambda cal: save_calibration(cal, args.config),
        has_saved_calibration=has_saved,
        calibrate=args.calibrate,
        simple_calibrate=args.simple_calibrate,
        auto_recenter=args.auto_recenter,
        ax_provider=ax_provider,
        cornix_monitor=CornixMonitor(config.cornix),
        ambient_light_monitor=AmbientLightMonitor(config.ambient_light),
        input_guard_monitor=None if args.dry_run else InputGuardMonitor(config.input_guard),
    )
    log_interval = args.log_interval if (args.dry_run or args.verbose) else None
    power = DisplayPower(controller)
    loop = TrackingLoop(controller, config.camera_index, log_interval=log_interval, power=power)
    try:
        power.start()
        return _run_tracking(loop, controller, args, config, has_saved, load)
    finally:
        power.close()


def _run_tracking(
    loop: TrackingLoop,
    controller: Controller,
    args: argparse.Namespace,
    config: Config,
    has_saved: bool,
    load: Callable[[], tuple[Config, bool]],
) -> int:
    if args.dry_run or args.no_menubar:
        return _run_console(loop, controller, args)

    from .app import NodiApp

    app = NodiApp(controller, loop, args.config, load)
    ipc_server = ControlServer(
        controller, args.socket, on_activate=app.request_show_window
    )
    loop.on_event = app.on_loop_event
    print(_startup_message(args, config, has_saved))
    ipc_server.start()
    controller.start_input_guard()
    loop.start()
    try:
        app.run()
    finally:
        controller.stop()
        ipc_server.stop()
        loop.stop()
    return 1 if loop.error else 0


def _run_console(loop: TrackingLoop, controller: Controller, args: argparse.Namespace) -> int:
    def on_loop_event(kind: str, **info: object) -> None:
        if kind in ("camera_error", "fatal"):
            log.error("%s", info.get("message"))

    loop.on_event = on_loop_event

    def quit_handler(*_: object) -> None:
        controller.stop()
        loop.stop(timeout=0)

    signal.signal(signal.SIGINT, quit_handler)
    signal.signal(signal.SIGTERM, quit_handler)
    mode = "DRY RUN (cursor is never moved)" if args.dry_run else "live"
    log.info("nodi %s, %s. Ctrl-C to quit.", __version__, mode)
    ipc_server = None if args.dry_run else ControlServer(controller, args.socket)
    if ipc_server is not None:
        ipc_server.start()
    if not args.dry_run:
        controller.start_input_guard()
    loop.start()
    try:
        while not loop.stopped and loop.alive:
            if args.dry_run:
                time.sleep(0.2)
            else:
                _pump_main_runloop(0.1)
    finally:
        if ipc_server is not None:
            ipc_server.stop()
        loop.stop()
    return 1 if loop.error else 0


def _pump_main_runloop(seconds: float) -> None:
    """Let main-thread NSEvent monitors (hotkeys/input guard) run in console mode."""
    try:
        import AppKit

        app = AppKit.NSApplication.sharedApplication()
        end = time.monotonic() + max(0.0, seconds)
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                AppKit.NSEventMaskAny,
                AppKit.NSDate.dateWithTimeIntervalSinceNow_(min(remaining, 0.05)),
                AppKit.NSDefaultRunLoopMode,
                True,
            )
            if event is not None:
                app.sendEvent_(event)
    except Exception:
        time.sleep(seconds)


if __name__ == "__main__":
    raise SystemExit(main())
