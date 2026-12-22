"""Local Unix domain socket IPC so ``nodi trigger <action>`` can drive a running instance."""

from __future__ import annotations

import logging
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path

from .controller import Controller
from .tracker import CACHE_DIR

log = logging.getLogger(__name__)

CONTROL_SOCKET_PATH = CACHE_DIR / "control.sock"
TRIGGER_ACTIONS = (
    "simple-calibrate",
    "recenter",
    "calibrate",
    "pause",
    "resume",
    "toggle-pause",
    "toggle-magnet",
    "magnet-on",
    "magnet-off",
    "fine-on",
    "fine-off",
    "toggle-fine",
    "guard-on",
    "guard-off",
    "toggle-guard",
    "left-click",
    "right-click",
    "middle-click",
    "toggle-drag",
    "status",
)


class ControlError(RuntimeError):
    """Could not reach a running nodi process or it rejected the command."""


def dispatch_command(
    controller: Controller,
    raw_command: str,
    *,
    on_activate: Callable[[], None] | None = None,
) -> str:
    """Execute one control command on ``controller`` and return a single-line status string."""
    cmd = raw_command.strip().lower().replace("_", "-")
    if cmd == "simple-calibrate":
        controller.request_simple_calibrate()
        return "ok: simple calibration started"
    if cmd == "recenter":
        controller.request_recenter()
        return "ok: recenter started"
    if cmd in ("calibrate", "full-calibrate"):
        controller.request_recalibrate()
        return "ok: full calibration started"
    if cmd == "pause":
        controller.request_pause()
        return "ok: paused"
    if cmd == "resume":
        controller.request_resume()
        return "ok: resumed"
    if cmd == "toggle-pause":
        controller.request_toggle_pause()
        return "ok: toggled pause"
    if cmd == "toggle-magnet":
        controller.request_toggle_magnet()
        return "ok: toggled magnet snap"
    if cmd == "magnet-on":
        controller.request_set_magnet(True)
        return "ok: magnet snap enabled"
    if cmd == "magnet-off":
        controller.request_set_magnet(False)
        return "ok: magnet snap disabled"
    if cmd == "fine-on":
        controller.request_set_fine_mode(True)
        return "ok: fine mode enabled"
    if cmd == "fine-off":
        controller.request_set_fine_mode(False)
        return "ok: fine mode disabled"
    if cmd == "toggle-fine":
        controller.request_toggle_fine_mode()
        return "ok: toggled fine mode"
    if cmd == "guard-on":
        controller.request_set_input_guard(True)
        return "ok: input guard enabled"
    if cmd == "guard-off":
        controller.request_set_input_guard(False)
        return "ok: input guard disabled"
    if cmd == "toggle-guard":
        controller.request_toggle_input_guard()
        return "ok: toggled input guard"
    if cmd == "toggle-drag":
        if controller.request_toggle_drag():
            return "ok: toggle-drag"
        return f"error: {controller.click_warning or 'drag unavailable'}"
    if cmd in ("left-click", "right-click", "middle-click"):
        button = {
            "left-click": 0,
            "right-click": 1,
            "middle-click": 2,
        }[cmd]
        if controller.request_click(button):
            return f"ok: {cmd}"
        warning = controller.click_warning
        if warning:
            return f"error: {cmd} unavailable ({warning})"
        return f"error: {cmd} is disabled"
    if cmd in ("activate", "show-window"):
        if on_activate is not None:
            on_activate()
            return "ok: activated"
        return "ok: no window"
    if cmd == "status":
        state = "display_sleep" if controller.display_suspended else controller.state.value
        dark = "on" if controller.dark_paused else "off"
        return (
            f"ok: {state} | {controller.calibration_status} | "
            f"{controller.magnet_status} | {controller.fine_status} | "
            f"{controller.light_status} | {controller.input_guard_status} | "
            f"dark pause: {dark}"
        )
    return f"error: unknown command {raw_command.strip()!r}"


def _probe_live_socket(path: Path, timeout: float = 0.2) -> bool:
    if not path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(path))
            client.sendall(b"status\n")
            reply = client.recv(256)
            return reply.startswith(b"ok:")
    except OSError:
        return False


class ControlServer:
    """Tiny single-user Unix domain socket server bound to ``path`` (mode 0600)."""

    def __init__(
        self,
        controller: Controller,
        path: Path = CONTROL_SOCKET_PATH,
        *,
        on_activate: Callable[[], None] | None = None,
    ):
        self._controller = controller
        self.path = Path(path)
        self._on_activate = on_activate
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._owns_socket = False

    def start(self) -> bool:
        if _probe_live_socket(self.path):
            log.warning(
                "control socket %s is already served by another nodi instance", self.path
            )
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                self.path.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.path))
            os.chmod(self.path, 0o600)
            srv.listen(4)
            srv.settimeout(0.25)
        except OSError as e:
            log.warning("could not open control socket %s: %s", self.path, e)
            return False

        self._sock = srv
        self._owns_socket = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="nodi-ipc", daemon=True)
        self._thread.start()
        return True

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                with conn:
                    conn.settimeout(1.0)
                    data = conn.recv(256).decode("utf-8", errors="replace")
                    line = data.splitlines()[0] if data else ""
                    try:
                        reply = dispatch_command(
                            self._controller, line, on_activate=self._on_activate
                        )
                    except Exception as e:
                        log.debug("control command %r failed", line, exc_info=True)
                        reply = f"error: {e}"
                    conn.sendall((reply + "\n").encode("utf-8"))
            except OSError:
                log.debug("control socket client disconnected early", exc_info=True)

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        if self._owns_socket:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            self._owns_socket = False


def send_trigger(
    command: str, path: Path = CONTROL_SOCKET_PATH, *, timeout: float = 2.0
) -> str:
    """Send ``command`` to a running nodi process and return its response line."""
    path = Path(path)
    if not path.exists():
        raise ControlError(f"nodi does not appear to be running (no socket at {path})")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(path))
            client.sendall((command.strip() + "\n").encode("utf-8"))
            data = client.recv(512).decode("utf-8", errors="replace").strip()
    except OSError as e:
        raise ControlError(f"cannot connect to nodi at {path}: {e}") from e
    if data.startswith("error:"):
        raise ControlError(data)
    return data


def activate_running_instance(
    path: Path = CONTROL_SOCKET_PATH,
    *,
    timeout: float = 1.0,
) -> bool:
    """If another live nodi owns ``path``, ask it to bring its window to the front.

    Returns True when an existing instance answered with an ``ok:`` reply.
    """
    path = Path(path)
    if not path.exists():
        return False
    try:
        reply = send_trigger("activate", path, timeout=timeout)
        return reply.startswith("ok:")
    except ControlError:
        try:
            reply = send_trigger("status", path, timeout=timeout)
        except ControlError:
            return False
        return reply.startswith("ok:")
