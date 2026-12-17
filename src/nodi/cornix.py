"""Cornix LP (Vial) raw HID switch-matrix polling for hold-to-fine mode.

The Cornix LP exposes a Vial raw HID interface (vendor 0xE118, product 0x0001,
usage page 0xFF60, usage 0x61). Sending the 32-byte VIA GET_KEYBOARD_VALUE /
SWITCH_MATRIX_STATE request returns one bitmask byte per matrix row (bit = column).
Vial firmware can lock the VIA command set; when locked, the monitor first asks
the Vial unlock status, starts the unlock flow, and polls for the A+S combo while
leaving the matrix unpressed.
The interface is opened through IOKit with kIOHIDOptionsTypeNone (non-exclusive),
so KeyOverlay, CornixShow and nodi can share the same Raw HID interface.
Polling runs on a background daemon thread so the 30 fps tracking loop never blocks
on BLE latency. Missing BLE connection, denied permissions, timeouts and malformed
replies only disable Cornix monitoring (with a one-time warning); the rest of
nodi keeps working.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger(__name__)

CORNIX_VENDOR_ID = 0xE118
CORNIX_PRODUCT_ID = 0x0001
CORNIX_USAGE_PAGE = 0xFF60
CORNIX_USAGE = 0x61

REPORT_SIZE = 32
MATRIX_REQUEST_HEADER = b"\x02\x03"
MATRIX_RESPONSE_HEADER = b"\x02\x03"
MAX_MATRIX_ROWS = REPORT_SIZE - len(MATRIX_REQUEST_HEADER)  # 30 matrix bytes
MAX_MATRIX_COLS = 8
MATRIX_REQUEST = MATRIX_REQUEST_HEADER + bytes(REPORT_SIZE - len(MATRIX_REQUEST_HEADER))
VIAL_COMMAND_PREFIX = 0xFE
VIAL_CMD_GET_UNLOCK_STATUS = 0x05
VIAL_CMD_UNLOCK_START = 0x06
VIAL_CMD_UNLOCK_POLL = 0x07
VIAL_UNLOCK_POLL_INTERVAL_SECONDS = 0.1
VIAL_LOCK_CHECK_INTERVAL_SECONDS = 1.0

DEFAULT_CORNIX_POLL_MS = 25.0
DEFAULT_CORNIX_HOLD_MS = 40.0
DEFAULT_CORNIX_ROW = 7
DEFAULT_CORNIX_COL = 5
HID_READ_TIMEOUT_MS = 120
# Drain reads must use a small positive timeout (never an infinite/blocking wait).
DRAIN_READ_TIMEOUT_MS = 1
INITIAL_RECONNECT_DELAY_SECONDS = 0.1
MAX_RECONNECT_DELAY_SECONDS = 1.0
RECONNECT_DELAY_SECONDS = INITIAL_RECONNECT_DELAY_SECONDS
MAX_CONSECUTIVE_NO_RESPONSES = 3
MAX_QUEUED_REPORTS = 256

# IOKit / CoreFoundation constants (see IOKit/hid/IOHIDKeys.h and IOReturn.h).
_IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
_CORE_FOUNDATION_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_CF_STRING_ENCODING_UTF8 = 0x08000100
_CF_NUMBER_SINT32_TYPE = 3
_IOHID_REPORT_TYPE_OUTPUT = 1
# kIOHIDOptionsTypeNone (0) opens the interface non-exclusively so other apps
# (KeyOverlay, CornixShow, ...) can keep using the same Raw HID interface.
# kIOHIDOptionsTypeSeizeDevice (1), which hidapi used by default, locks them out.
IOKIT_HID_OPEN_OPTIONS_NONE = 0x00
IOKIT_HID_MANAGER_MATCHING: tuple[tuple[str, int], ...] = (
    ("DeviceUsagePage", CORNIX_USAGE_PAGE),
    ("DeviceUsage", CORNIX_USAGE),
    ("VendorID", CORNIX_VENDOR_ID),
    ("ProductID", CORNIX_PRODUCT_ID),
)


class CornixError(RuntimeError):
    """Raw HID access to the Cornix LP failed."""


def cornix_hid_matching_criteria() -> dict[str, int]:
    """IOKit HIDManager matching keys/values for the Cornix LP Vial Raw HID."""
    return dict(IOKIT_HID_MANAGER_MATCHING)


@dataclass(frozen=True)
class CornixCell:
    row: int
    col: int

    def label(self) -> str:
        return f"row {self.row} col {self.col}"


DEFAULT_FINE_KEY = CornixCell(DEFAULT_CORNIX_ROW, DEFAULT_CORNIX_COL)
DEFAULT_FINE_KEYS: tuple[CornixCell, ...] = (DEFAULT_FINE_KEY,)


@dataclass(frozen=True)
class CornixSettings:
    # Optional Vial/Cornix Raw HID integration: off by default for general users.
    enabled: bool = False
    poll_ms: float = DEFAULT_CORNIX_POLL_MS
    hold_ms: float = DEFAULT_CORNIX_HOLD_MS
    fine_keys: tuple[CornixCell, ...] = DEFAULT_FINE_KEYS


def build_matrix_request() -> bytes:
    """The 32-byte VIA GET_KEYBOARD_VALUE / SWITCH_MATRIX_STATE request."""
    return MATRIX_REQUEST


def build_vial_request(command: int) -> bytes:
    """A 32-byte Vial raw HID request payload (``fe <command>`` padded with zeros)."""
    payload = bytes([VIAL_COMMAND_PREFIX, command])
    return payload + bytes(REPORT_SIZE - len(payload))


def parse_matrix_response(data: Any) -> bytes | None:
    """Extract the matrix state bytes from a raw HID input report.

    Returns ``None`` unless the report begins with the ``0x02, 0x03`` header.
    Several clients (for example CornixShow) may poll the same device; the reply
    carries the same state, so accepting any ``0x02, 0x03`` prefixed report is safe.
    """
    try:
        raw = bytes(data)
    except (TypeError, ValueError):
        return None
    if len(raw) < len(MATRIX_RESPONSE_HEADER) + 1:
        return None
    if not raw.startswith(MATRIX_RESPONSE_HEADER):
        return None
    return raw[len(MATRIX_RESPONSE_HEADER) :]


def _to_bytes(data: Any) -> bytes | None:
    try:
        return bytes(data)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class VialUnlockStatus:
    """Decoded reply to Vial's get-unlock-status command (``fe 05``)."""

    unlocked: bool
    in_progress: bool = False
    combo: tuple[CornixCell, ...] = ()


def parse_unlock_status(data: Any) -> VialUnlockStatus | None:
    """Parse a Vial get-unlock-status reply.

    Bytes are ``[unlocked, in_progress, row, col, row, col, ..., 0xff, 0xff, ...]``.
    The cell pairs from byte 2 describe the unlock combo in Vial layout coordinates.
    """
    raw = _to_bytes(data)
    if raw is None or len(raw) < 2:
        return None
    cells: list[CornixCell] = []
    for i in range(2, len(raw) - 1, 2):
        row, col = raw[i], raw[i + 1]
        if row == 0xFF or col == 0xFF:
            break
        if row >= MAX_MATRIX_ROWS or col >= MAX_MATRIX_COLS:
            break
        cells.append(CornixCell(row, col))
    return VialUnlockStatus(
        unlocked=bool(raw[0]),
        in_progress=bool(raw[1]),
        combo=tuple(cells),
    )


def parse_unlock_poll(data: Any) -> bool | None:
    """Decoded unlocked flag from a Vial unlock-poll reply (``fe 07``)."""
    raw = _to_bytes(data)
    if raw is None or len(raw) < 1:
        return None
    return bool(raw[0])


KNOWN_VIAL_KEY_NAMES: dict[CornixCell, str] = {
    CornixCell(1, 1): "A",
    CornixCell(1, 2): "S",
}
DEFAULT_UNLOCK_COMBO_NAMES = ("A", "S")


def unlock_combo_names(combo: tuple[CornixCell, ...]) -> tuple[str, ...]:
    if not combo:
        return DEFAULT_UNLOCK_COMBO_NAMES
    return tuple(KNOWN_VIAL_KEY_NAMES.get(cell, cell.label()) for cell in combo)


def format_unlock_combo(combo: tuple[CornixCell, ...], *, joiner: str = " + ") -> str:
    """Human-readable unlock combo; falls back to A + S when cells are unknown."""
    return joiner.join(unlock_combo_names(combo))


def is_cell_pressed(matrix: bytes, cell: CornixCell) -> bool:
    """Whether ``cell`` is pressed in a row-bitmask matrix state."""
    if cell.row < 0 or cell.col < 0 or cell.col >= MAX_MATRIX_COLS:
        return False
    if cell.row >= len(matrix):
        return False
    return bool(matrix[cell.row] & (1 << cell.col))


def is_fine_key_pressed(matrix: bytes, fine_keys: tuple[CornixCell, ...]) -> bool:
    return any(is_cell_pressed(matrix, cell) for cell in fine_keys)


def pressed_cells_in_matrix(
    matrix: bytes, *, max_rows: int = MAX_MATRIX_ROWS, max_cols: int = MAX_MATRIX_COLS
) -> tuple[CornixCell, ...]:
    """All pressed cells in a matrix state, in row-major order."""
    cells: list[CornixCell] = []
    for row, value in enumerate(matrix[:max_rows]):
        if not value:
            continue
        for col in range(max_cols):
            if value & (1 << col):
                cells.append(CornixCell(row, col))
    return tuple(cells)


class CornixTransport(Protocol):
    """Low-level raw HID transport (injectable for unit tests)."""

    def open(self) -> None: ...

    def read_matrix(self) -> bytes | None: ...

    def vial_command(self, command: int, *, wait_for_response: bool = True) -> bytes | None: ...

    def close(self) -> None: ...


_IOHID_DEVICE_CALLBACK = ctypes.CFUNCTYPE(
    None, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p
)
_IOHID_REPORT_CALLBACK = ctypes.CFUNCTYPE(
    None,
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_long,
)


@dataclass(frozen=True)
class IOKitHIDAPI:
    """Loaded IOKit / CoreFoundation functions and constants."""

    iokit: Any
    cf: Any
    common_modes: Any
    key_callbacks: Any
    value_callbacks: Any


def _load_iokit_hid() -> IOKitHIDAPI:
    """Load IOKit HID and CoreFoundation and configure ctypes signatures."""
    if sys.platform != "darwin":
        raise CornixError("IOKit raw HID is only available on macOS")
    try:
        iokit = ctypes.CDLL(_IOKIT_PATH)
        cf = ctypes.CDLL(_CORE_FOUNDATION_PATH)
    except OSError as e:
        raise CornixError(f"IOKit/CoreFoundation unavailable: {e}") from e

    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFNumberCreate.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    cf.CFNumberCreate.restype = ctypes.c_void_p
    cf.CFDictionaryCreate.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    cf.CFDictionaryCreate.restype = ctypes.c_void_p
    cf.CFSetGetCount.argtypes = [ctypes.c_void_p]
    cf.CFSetGetCount.restype = ctypes.c_ulong
    cf.CFSetGetValues.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    cf.CFSetGetValues.restype = None
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    cf.CFRunLoopGetCurrent.argtypes = []
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopRun.argtypes = []
    cf.CFRunLoopRun.restype = None
    cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
    cf.CFRunLoopStop.restype = None
    cf.CFRunLoopWakeUp.argtypes = [ctypes.c_void_p]
    cf.CFRunLoopWakeUp.restype = None

    iokit.IOHIDManagerCreate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDManagerCreate.restype = ctypes.c_void_p
    iokit.IOHIDManagerSetDeviceMatching.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    iokit.IOHIDManagerSetDeviceMatching.restype = None
    iokit.IOHIDManagerRegisterDeviceMatchingCallback.argtypes = [
        ctypes.c_void_p,
        _IOHID_DEVICE_CALLBACK,
        ctypes.c_void_p,
    ]
    iokit.IOHIDManagerRegisterDeviceMatchingCallback.restype = None
    iokit.IOHIDManagerRegisterDeviceRemovalCallback.argtypes = [
        ctypes.c_void_p,
        _IOHID_DEVICE_CALLBACK,
        ctypes.c_void_p,
    ]
    iokit.IOHIDManagerRegisterDeviceRemovalCallback.restype = None
    iokit.IOHIDManagerRegisterInputReportCallback.argtypes = [
        ctypes.c_void_p,
        _IOHID_REPORT_CALLBACK,
        ctypes.c_void_p,
    ]
    iokit.IOHIDManagerRegisterInputReportCallback.restype = None
    iokit.IOHIDManagerScheduleWithRunLoop.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    iokit.IOHIDManagerScheduleWithRunLoop.restype = None
    iokit.IOHIDManagerUnscheduleFromRunLoop.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    iokit.IOHIDManagerUnscheduleFromRunLoop.restype = None
    iokit.IOHIDManagerOpen.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDManagerOpen.restype = ctypes.c_int
    iokit.IOHIDManagerClose.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDManagerClose.restype = ctypes.c_int
    iokit.IOHIDManagerCopyDevices.argtypes = [ctypes.c_void_p]
    iokit.IOHIDManagerCopyDevices.restype = ctypes.c_void_p
    iokit.IOHIDDeviceSetReport.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_long,
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_long,
    ]
    iokit.IOHIDDeviceSetReport.restype = ctypes.c_int

    key_callbacks = ctypes.addressof(
        ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")
    )
    value_callbacks = ctypes.addressof(
        ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks")
    )
    common_modes = ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes").value
    if not common_modes:
        raise CornixError("cannot resolve CFRunLoop common modes")
    return IOKitHIDAPI(
        iokit=iokit,
        cf=cf,
        common_modes=common_modes,
        key_callbacks=key_callbacks,
        value_callbacks=value_callbacks,
    )


class RawHIDDevice(Protocol):
    """Non-exclusive raw HID device (injectable for unit tests)."""

    def open(self) -> None: ...

    def write(self, payload: bytes) -> None: ...

    def read(self, size: int, *, timeout_ms: int) -> bytes | None: ...

    def close(self) -> None: ...


class IOKitRawHIDDevice:
    """Non-exclusive IOKit raw HID access on a dedicated run-loop thread.

    Opens the Cornix LP Vial interface with ``kIOHIDOptionsTypeNone`` (not
    ``kIOHIDOptionsTypeSeizeDevice``) so KeyOverlay, CornixShow and nodi
    can share the same Raw HID interface. Input reports arrive on the run-loop
    thread callback and are queued for the polling thread; no main-thread run
    loop or AppKit state is used.
    """

    OPEN_TIMEOUT_SECONDS = 2.0
    STOP_TIMEOUT_SECONDS = 2.0

    def __init__(self) -> None:
        self._io_lock = threading.Lock()
        self._cond = threading.Condition(threading.Lock())
        self._reports: deque[bytes] = deque()
        self._api: IOKitHIDAPI | None = None
        self._manager: Any | None = None
        self._device: Any | None = None
        self._run_loop: Any | None = None
        self._loop_thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._open_error: str | None = None
        self._opened = False
        self._removed = False
        self._closing = False
        self._callbacks: tuple[Any, ...] = ()
        self._cf_objects: list[Any] = []

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        with self._cond:
            if self._opened:
                return
            self._reports.clear()
            self._removed = False
            self._closing = False
            self._open_error = None
            self._opened = False
            self._ready.clear()
        thread = threading.Thread(
            target=self._loop_main, name="nodi-cornix-hid", daemon=True
        )
        self._loop_thread = thread
        thread.start()
        if not self._ready.wait(timeout=self.OPEN_TIMEOUT_SECONDS):
            self.close()
            raise CornixError("timed out opening Cornix LP raw HID")
        with self._cond:
            error = self._open_error
            opened = self._opened
            removed = self._removed
        if error is not None:
            self.close()
            raise CornixError(error)
        if not opened:
            self.close()
            if removed:
                raise CornixError("Cornix LP raw HID disconnected")
            raise CornixError(
                "Cornix LP raw HID interface not found (is the BLE connection up?)"
            )

    def close(self) -> None:
        with self._cond:
            self._closing = True
            self._cond.notify_all()
            api = self._api
            run_loop = self._run_loop
            thread = self._loop_thread
        if run_loop and api is not None:
            try:
                api.cf.CFRunLoopStop(run_loop)
                api.cf.CFRunLoopWakeUp(run_loop)
            except Exception:  # pragma: no cover - defensive
                log.debug("could not stop Cornix HID run loop", exc_info=True)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.STOP_TIMEOUT_SECONDS)
            if thread.is_alive():  # pragma: no cover - defensive
                log.warning(
                    "Cornix HID run loop did not stop within %.1fs",
                    self.STOP_TIMEOUT_SECONDS,
                )
        with self._cond:
            if self._loop_thread is thread:
                self._loop_thread = None
            self._reports.clear()
            self._device = None
            self._manager = None
            self._opened = False
            self._cond.notify_all()
        if thread is None or not thread.is_alive():
            with self._cond:
                self._api = None
                self._run_loop = None

    # ------------------------------------------------------------------ I/O
    def write(self, payload: bytes) -> None:
        data = bytes(payload)
        with self._io_lock:
            with self._cond:
                if self._removed:
                    raise CornixError("Cornix LP raw HID disconnected")
                if not self._opened or self._device is None or self._api is None:
                    raise CornixError("Cornix raw HID device is not open")
                device = self._device
                api = self._api
            if not data:
                raise CornixError("raw HID write failed: empty report")
            buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
            kr = api.iokit.IOHIDDeviceSetReport(
                device,
                _IOHID_REPORT_TYPE_OUTPUT,
                0,
                buf,
                len(data),
            )
            if kr != 0:
                raise CornixError(
                    f"raw HID write failed: IOReturn {kr} (0x{kr & 0xFFFFFFFF:08x})"
                )

    def read(self, size: int, *, timeout_ms: int) -> bytes | None:
        deadline = time.monotonic() + max(0.0, float(timeout_ms) / 1000.0)
        with self._cond:
            while True:
                if self._reports:
                    data = self._reports.popleft()
                    return data[:size] if size > 0 else data
                if self._removed:
                    raise CornixError("Cornix LP raw HID disconnected")
                if self._closing or not self._opened:
                    raise CornixError("Cornix raw HID device is not open")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

    # ------------------------------------------------------------------ run loop thread
    def _loop_main(self) -> None:
        api: IOKitHIDAPI | None = None
        manager: Any | None = None
        run_loop: Any | None = None
        try:
            api = _load_iokit_hid()
            self._api = api
            run_loop = api.cf.CFRunLoopGetCurrent()
            with self._cond:
                self._run_loop = run_loop
            manager = api.iokit.IOHIDManagerCreate(None, IOKIT_HID_OPEN_OPTIONS_NONE)
            if not manager:
                raise CornixError("cannot create IOKit HID manager")
            matching = self._build_matching_dict(api)
            api.iokit.IOHIDManagerSetDeviceMatching(manager, matching)
            callbacks = self._make_callbacks(api)
            self._callbacks = callbacks
            match_cb, remove_cb, report_cb = callbacks
            api.iokit.IOHIDManagerRegisterDeviceMatchingCallback(manager, match_cb, None)
            api.iokit.IOHIDManagerRegisterDeviceRemovalCallback(manager, remove_cb, None)
            api.iokit.IOHIDManagerRegisterInputReportCallback(manager, report_cb, None)
            api.iokit.IOHIDManagerScheduleWithRunLoop(
                manager, run_loop, api.common_modes
            )
            kr = api.iokit.IOHIDManagerOpen(manager, IOKIT_HID_OPEN_OPTIONS_NONE)
            if kr != 0:
                raise CornixError(
                    "cannot open Cornix LP raw HID (Input Monitoring permission?): "
                    f"IOReturn {kr} (0x{kr & 0xFFFFFFFF:08x})"
                )
            device = self._copy_first_device(api, manager)
            if device is None:
                raise CornixError(
                    "Cornix LP raw HID interface not found (is the BLE connection up?)"
                )
            with self._cond:
                self._device = device
                self._manager = manager
                self._opened = True
            self._ready.set()
            api.cf.CFRunLoopRun()
        except Exception as e:
            with self._cond:
                self._open_error = str(e) or type(e).__name__
        finally:
            # Tear down IOKit handles before waking threads that might read/write.
            with self._io_lock:
                with self._cond:
                    self._opened = False
                    self._device = None
                    self._manager = None
                if api is not None and manager is not None:
                    if run_loop is not None and getattr(api, "common_modes", None):
                        try:
                            api.iokit.IOHIDManagerUnscheduleFromRunLoop(
                                manager, run_loop, api.common_modes
                            )
                        except Exception:  # pragma: no cover - defensive
                            log.debug("could not unschedule Cornix HID manager", exc_info=True)
                    try:
                        api.iokit.IOHIDManagerClose(manager, IOKIT_HID_OPEN_OPTIONS_NONE)
                    except Exception:  # pragma: no cover - defensive
                        log.debug("could not close Cornix HID manager", exc_info=True)
                if api is not None:
                    for obj in self._cf_objects:
                        try:
                            api.cf.CFRelease(obj)
                        except Exception:  # pragma: no cover - defensive
                            pass
                    if manager is not None:
                        try:
                            api.cf.CFRelease(manager)
                        except Exception:  # pragma: no cover - defensive
                            pass
            self._cf_objects.clear()
            self._callbacks = ()
            with self._cond:
                self._run_loop = None
                self._api = None
                self._ready.set()
                self._cond.notify_all()

    def _build_matching_dict(self, api: IOKitHIDAPI) -> Any:
        cf = api.cf
        criteria = cornix_hid_matching_criteria()
        keys: list[Any] = []
        values: list[Any] = []
        for key, value in criteria.items():
            cf_key = cf.CFStringCreateWithCString(
                None, key.encode("utf-8"), _CF_STRING_ENCODING_UTF8
            )
            if not cf_key:
                raise CornixError("cannot create HID matching key")
            self._cf_objects.append(cf_key)
            raw_value = ctypes.c_int(int(value))
            cf_value = cf.CFNumberCreate(
                None, _CF_NUMBER_SINT32_TYPE, ctypes.byref(raw_value)
            )
            if not cf_value:
                raise CornixError("cannot create HID matching value")
            self._cf_objects.append(cf_value)
            keys.append(cf_key)
            values.append(cf_value)
        key_arr = (ctypes.c_void_p * len(keys))(*keys)
        value_arr = (ctypes.c_void_p * len(values))(*values)
        matching = cf.CFDictionaryCreate(
            None,
            key_arr,
            value_arr,
            len(keys),
            api.key_callbacks,
            api.value_callbacks,
        )
        if not matching:
            raise CornixError("cannot create HID matching dictionary")
        self._cf_objects.append(matching)
        return matching

    @staticmethod
    def _copy_first_device(api: IOKitHIDAPI, manager: Any) -> Any | None:
        devices = api.iokit.IOHIDManagerCopyDevices(manager)
        if not devices:
            return None
        try:
            count = int(api.cf.CFSetGetCount(devices))
            if count <= 0:
                return None
            arr = (ctypes.c_void_p * count)()
            api.cf.CFSetGetValues(devices, arr)
            return arr[0] or None
        finally:
            api.cf.CFRelease(devices)

    def _make_callbacks(self, api: IOKitHIDAPI) -> tuple[Any, Any, Any]:
        def on_match(context: Any, result: int, sender: Any, device: Any) -> None:
            try:
                if result != 0 or not device:
                    return
                with self._cond:
                    if self._device is None and not self._closing:
                        self._device = device
            except Exception:  # pragma: no cover - callback must never raise
                log.debug("Cornix HID match callback failed", exc_info=True)

        def on_remove(context: Any, result: int, sender: Any, device: Any) -> None:
            try:
                with self._cond:
                    current = self._device
                    if current is not None and device:
                        try:
                            if int(device) != int(current):
                                return
                        except (TypeError, ValueError):
                            pass
                    self._removed = True
                    self._cond.notify_all()
                    run_loop = self._run_loop
                if run_loop:
                    api.cf.CFRunLoopStop(run_loop)
            except Exception:  # pragma: no cover - callback must never raise
                log.debug("Cornix HID removal callback failed", exc_info=True)

        def on_report(
            context: Any,
            result: int,
            sender: Any,
            report_type: int,
            report_id: int,
            report: Any,
            report_length: int,
        ) -> None:
            try:
                if result != 0 or not report or report_length <= 0:
                    return
                length = min(int(report_length), 4096)
                data = bytes(report[:length])
                # Some IOKit paths include the report ID byte for report 0.
                if report_id == 0 and len(data) == REPORT_SIZE + 1 and data[0] == 0:
                    data = data[1:]
                with self._cond:
                    if self._closing:
                        return
                    self._reports.append(data)
                    while len(self._reports) > MAX_QUEUED_REPORTS:
                        self._reports.popleft()
                    self._cond.notify_all()
            except Exception:  # pragma: no cover - callback must never raise
                log.debug("Cornix HID input report callback failed", exc_info=True)

        return (
            _IOHID_DEVICE_CALLBACK(on_match),
            _IOHID_DEVICE_CALLBACK(on_remove),
            _IOHID_REPORT_CALLBACK(on_report),
        )


class HidCornixTransport:
    """Cornix LP Vial Raw HID transport (non-exclusive IOKit by default)."""

    def __init__(
        self,
        *,
        timeout_ms: int = HID_READ_TIMEOUT_MS,
        device_factory: Callable[[], RawHIDDevice] | None = None,
    ):
        self._timeout_ms = timeout_ms
        self._device_factory = device_factory or IOKitRawHIDDevice
        self._device: RawHIDDevice | None = None

    def open(self) -> None:
        device = self._device_factory()
        try:
            device.open()
        except Exception as e:
            try:
                device.close()
            except Exception:  # pragma: no cover - defensive
                pass
            if isinstance(e, CornixError):
                raise
            raise CornixError(
                f"cannot open Cornix LP raw HID (Input Monitoring permission?): {e}"
            ) from e
        self._device = device

    def _send_report(self, payload: bytes) -> None:
        device = self._device
        if device is None:
            raise CornixError("Cornix raw HID device is not open")
        try:
            device.write(payload)
        except CornixError:
            raise
        except Exception as e:
            raise CornixError(f"raw HID write failed: {e}") from e

    def _read_report(self, timeout_ms: int) -> bytes | None:
        device = self._device
        if device is None:
            raise CornixError("Cornix raw HID device is not open")
        try:
            return device.read(REPORT_SIZE, timeout_ms=timeout_ms)
        except CornixError:
            raise
        except Exception as e:
            raise CornixError(f"raw HID read failed: {e}") from e

    @staticmethod
    def _is_other_via_response(raw: bytes, command: int) -> bool:
        """Whether a report looks like another client's VIA/Vial command reply."""
        if raw.startswith(MATRIX_RESPONSE_HEADER):
            return True
        if not raw:
            return False
        first = raw[0]
        # VIA GET_LAYER_COUNT (0x11) / KEYMAP_GET_BUFFER (0x12) replies.
        if first in (0x11, 0x12):
            return True
        # VIAL_CMD_* replies other than unlock-status/poll start with the prefix.
        if first == VIAL_COMMAND_PREFIX:
            return True
        # VIA GET_PROTOCOL_VERSION (0x01) replies have version >= 0x08 in byte 1;
        # Vial unlock replies start with a 0/1 unlocked flag, so only skip the
        # protocol-version shape to avoid confusing unlocked=1 with version 1.
        if first == 0x01 and len(raw) >= 2 and raw[1] >= 0x08:
            return True
        # Other GET_KEYBOARD_VALUE sub-commands (0x02 followed by non-0x03).
        if first == 0x02 and not raw.startswith(MATRIX_RESPONSE_HEADER):
            return True
        return False

    def read_matrix(self) -> bytes | None:
        if self._device is None:
            raise CornixError("Cornix raw HID device is not open")
        # Reports from another client (for example CornixShow or KeyOverlay) may
        # still be queued. Discard anything waiting before sending a new request.
        self._drain_pending()
        self._send_report(MATRIX_REQUEST)
        deadline = time.monotonic() + max(0.001, self._timeout_ms / 1000.0)
        latest: bytes | None = None
        while latest is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            wait_ms = max(1, int(max(0.0, remaining) * 1000))
            data = self._read_report(wait_ms)
            if not data:
                return None
            matrix = parse_matrix_response(data)
            if matrix is not None:
                latest = matrix
            # A reply for another VIA/Vial command (or a malformed report):
            # ignore it and keep waiting briefly for our SWITCH_MATRIX_STATE reply.
        # Multiple matrix replies may be queued (for example our request and one
        # from CornixShow). Consume the queue and keep the newest matrix state.
        while True:
            data = self._read_report(DRAIN_READ_TIMEOUT_MS)
            if not data:
                return latest
            matrix = parse_matrix_response(data)
            if matrix is not None:
                latest = matrix

    def vial_command(self, command: int, *, wait_for_response: bool = True) -> bytes | None:
        """Send a Vial raw HID command and optionally wait for its reply."""
        if self._device is None:
            raise CornixError("Cornix raw HID device is not open")
        self._drain_pending()
        self._send_report(build_vial_request(command))
        if not wait_for_response:
            return None
        deadline = time.monotonic() + max(0.001, self._timeout_ms / 1000.0)
        response: bytes | None = None
        while response is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            wait_ms = max(1, int(max(0.0, remaining) * 1000))
            data = self._read_report(wait_ms)
            if not data:
                return None
            raw = bytes(data)
            if self._is_other_via_response(raw, command):
                continue
            response = raw
        # Clear any extra replies so they do not leak into the next request.
        while True:
            data = self._read_report(DRAIN_READ_TIMEOUT_MS)
            if not data:
                return response

    def _drain_pending(self) -> None:
        while True:
            data = self._read_report(DRAIN_READ_TIMEOUT_MS)
            if not data:
                return

    def close(self) -> None:
        device, self._device = self._device, None
        if device is not None:
            try:
                device.close()
            except Exception:  # pragma: no cover - defensive
                pass


class CornixMonitor:
    """Polls the Cornix LP switch matrix on a background daemon thread."""

    def __init__(
        self,
        settings: CornixSettings | None = None,
        *,
        transport_factory: Callable[[], CornixTransport] = HidCornixTransport,
        clock: Callable[[], float] = time.monotonic,
        reconnect_delay: float = RECONNECT_DELAY_SECONDS,
        max_reconnect_delay: float = MAX_RECONNECT_DELAY_SECONDS,
    ):
        self._settings = settings or CornixSettings()
        self._transport_factory = transport_factory
        self._clock = clock
        self._reconnect_delay = max(0.001, reconnect_delay)
        self._max_reconnect_delay = max(self._reconnect_delay, max_reconnect_delay)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._transport: CornixTransport | None = None
        self._pressed = False
        self._pressed_since: float | None = None
        self._fine_eligible = True
        self._matrix: bytes | None = None
        self._warning: str | None = None
        self._failing = False
        self._no_response_count = 0
        self._failure_count = 0
        self._next_retry_at = 0.0
        self._locked = False
        self._unlock_combo: tuple[CornixCell, ...] = ()
        self._vial_checked = False
        self._unlock_started = False
        self._next_lock_check_at = 0.0
        self._next_unlock_poll_at = 0.0

    @property
    def settings(self) -> CornixSettings:
        return self._settings

    @property
    def pressed(self) -> bool:
        with self._lock:
            return self._pressed

    @property
    def locked(self) -> bool:
        with self._lock:
            return self._locked

    @property
    def unlock_combo(self) -> tuple[CornixCell, ...]:
        with self._lock:
            return self._unlock_combo

    @property
    def unlock_hint(self) -> str:
        with self._lock:
            combo = self._unlock_combo
        return format_unlock_combo(combo)

    @property
    def fine_due(self) -> bool:
        """Whether the fine key has been held for ``hold_ms`` since it was first seen.

        The press start timestamp is recorded by the polling thread (monotonic clock) at
        the first poll that observes the key down. The controller only reads this property,
        so it does not add a tracking-frame delay to the hold threshold.
        """
        with self._lock:
            if not self._fine_eligible or not self._pressed or self._pressed_since is None:
                return False
            held_ms = (self._clock() - self._pressed_since) * 1000.0
            return held_ms >= self._settings.hold_ms

    def set_fine_eligible(self, eligible: bool) -> None:
        """Allow or suppress fine mode; suppressing clears the hold timer.

        While fine mode is not allowed (paused, calibrating, no face, dark pause), polls
        never arm the hold timer. When it becomes eligible again, the next poll that still
        sees the key held starts a fresh hold timer.
        """
        with self._lock:
            self._fine_eligible = bool(eligible)
            if not self._fine_eligible:
                self._pressed_since = None

    @property
    def matrix(self) -> bytes | None:
        with self._lock:
            return self._matrix

    @property
    def warning(self) -> str | None:
        with self._lock:
            return self._warning

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def status_label(self) -> str:
        if not self._settings.enabled:
            return "Cornix: off"
        with self._lock:
            warning = self._warning
            pressed = self._pressed
            locked = self._locked
        if warning:
            return f"⚠️ Cornix: on ({warning})"
        if locked:
            return "Cornix: locked"
        if pressed:
            return "Cornix: on (fine key pressed)"
        return "Cornix: on"

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self._lock:
            self._started = True
        if self._settings.enabled:
            self._start_thread()

    def configure(self, settings: CornixSettings) -> None:
        old_settings = self._settings
        old_enabled = old_settings.enabled
        self._settings = settings
        if settings != old_settings:
            with self._lock:
                self._pressed_since = None
                self._no_response_count = 0
        if not settings.enabled:
            self._stop_thread()
            self._close_transport()
            with self._lock:
                self._pressed = False
                self._pressed_since = None
                self._matrix = None
                self._warning = None
                self._failing = False
                self._no_response_count = 0
                self._failure_count = 0
                self._next_retry_at = 0.0
                self._locked = False
                self._unlock_combo = ()
                self._vial_checked = False
                self._unlock_started = False
                self._next_lock_check_at = 0.0
                self._next_unlock_poll_at = 0.0
            return
        if not old_enabled and self._started and not self.running:
            self._start_thread()
        self._wake.set()

    def close(self) -> None:
        with self._lock:
            self._started = False
        self._stop_thread()
        self._close_transport()
        with self._lock:
            self._pressed = False
            self._pressed_since = None
            self._matrix = None
            self._no_response_count = 0
            self._locked = False
            self._unlock_combo = ()
            self._vial_checked = False
            self._unlock_started = False
            self._next_lock_check_at = 0.0
            self._next_unlock_poll_at = 0.0

    def _stop_thread(self) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.5)
        self._thread = None

    def _start_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self._thread = threading.Thread(
            target=self._run, name="nodi-cornix", daemon=True
        )
        self._thread.start()

    def _close_transport(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            try:
                transport.close()
            except Exception:
                log.debug("could not close Cornix transport", exc_info=True)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                settings = self._settings
                if not settings.enabled:
                    self._wake.wait(timeout=0.5)
                    self._wake.clear()
                    continue
                started_at = self._clock()
                with self._lock:
                    should_poll = (
                        started_at >= self._next_retry_at
                        and started_at >= self._next_unlock_poll_at
                    )
                if should_poll:
                    self._poll_once()
                delay = self._poll_delay(started_at)
                if delay <= 0.0:
                    continue
                self._wake.wait(timeout=delay)
                self._wake.clear()
        finally:
            self._close_transport()

    def _poll_delay(self, started_at: float) -> float:
        """Delay until the next poll, measured from the start of the previous poll."""
        now = self._clock()
        with self._lock:
            next_retry_at = self._next_retry_at
            next_unlock_poll_at = self._next_unlock_poll_at
            locked = self._locked
        if locked and next_unlock_poll_at > now:
            return max(0.0, next_unlock_poll_at - now)
        if self._transport is None and next_retry_at > now:
            return max(0.0, next_retry_at - now)
        period = max(0.0, self._settings.poll_ms / 1000.0)
        elapsed = max(0.0, now - started_at)
        return max(0.0, period - elapsed)

    # ------------------------------------------------------------------ polling
    def _poll_once(self) -> None:
        """Poll the matrix once or advance the Vial unlock flow.

        Safe to call directly from tests.
        """
        poll_started = self._clock()
        settings = self._settings
        if not settings.enabled:
            self._set_pressed(False, None)
            self._close_transport()
            with self._lock:
                self._no_response_count = 0
                self._failure_count = 0
                self._failing = False
                self._warning = None
                self._next_retry_at = 0.0
                self._locked = False
                self._unlock_combo = ()
                self._vial_checked = False
                self._unlock_started = False
                self._next_lock_check_at = 0.0
                self._next_unlock_poll_at = 0.0
            return

        transport = self._transport
        if transport is None:
            try:
                transport = self._transport_factory()
                transport.open()
            except Exception as e:
                if transport is not None:
                    try:
                        transport.close()
                    except Exception:
                        pass
                self._record_failure("not connected", str(e) or type(e).__name__)
                return
            self._transport = transport
            with self._lock:
                self._vial_checked = False
                self._locked = False
                self._unlock_started = False
                self._next_lock_check_at = 0.0
                self._next_unlock_poll_at = 0.0
                self._no_response_count = 0
                self._pressed = False
                self._pressed_since = None
                self._matrix = None

        if self._locked:
            if not self._poll_locked(transport, poll_started):
                return

        vial_command = getattr(transport, "vial_command", None)
        if vial_command is None:
            # Minimal injectable transports without Vial support are treated as unlocked.
            with self._lock:
                self._vial_checked = True
                self._next_lock_check_at = 0.0
                self._locked = False
        else:
            now = self._clock()
            with self._lock:
                checked = self._vial_checked
                next_check = self._next_lock_check_at
            if not checked or (next_check > 0.0 and now >= next_check):
                try:
                    raw = vial_command(VIAL_CMD_GET_UNLOCK_STATUS, wait_for_response=True)
                except Exception as e:
                    self._record_failure("connection lost", str(e) or type(e).__name__)
                    return
                if raw is None:
                    self._note_no_response("raw HID returned no unlock status response")
                    return
                status = parse_unlock_status(raw)
                if status is None:
                    self._note_no_response("invalid unlock status response")
                    return
                self._mark_healthy()
                if not status.unlocked:
                    self._enter_locked(transport, status.combo, poll_started)
                    return
                now = self._clock()
                with self._lock:
                    self._vial_checked = True
                    self._locked = False
                    self._unlock_started = False
                    if status.combo:
                        self._unlock_combo = status.combo
                    self._next_lock_check_at = now + VIAL_LOCK_CHECK_INTERVAL_SECONDS
                    self._next_unlock_poll_at = 0.0

        try:
            matrix = transport.read_matrix()
        except Exception as e:
            self._record_failure("connection lost", str(e) or type(e).__name__)
            return

        if matrix is None:
            self._note_no_response()
            return

        try:
            matrix_bytes = bytes(matrix)
        except (TypeError, ValueError):
            self._record_failure("invalid response", f"unexpected matrix payload {matrix!r}")
            return
        if not matrix_bytes:
            self._record_failure("invalid response", "empty matrix payload")
            return

        pressed = is_fine_key_pressed(matrix_bytes, settings.fine_keys)
        now = self._clock()
        with self._lock:
            if pressed and self._fine_eligible:
                if not self._pressed or self._pressed_since is None:
                    self._pressed_since = now
            else:
                self._pressed_since = None
            self._matrix = matrix_bytes
            self._pressed = pressed
            was_failing = self._failing
            self._failing = False
            self._no_response_count = 0
            self._failure_count = 0
            self._warning = None
            self._next_retry_at = 0.0
            self._locked = False
            self._unlock_started = False
            self._next_unlock_poll_at = 0.0
        if was_failing:
            log.info("Cornix LP raw HID monitor recovered")

    def _poll_locked(self, transport: CornixTransport, poll_started: float) -> bool:
        """Advance the Vial unlock flow; return True once unlocked and ready for matrix."""
        if not self._unlock_started and not self._start_unlock(transport, poll_started):
            return False
        vial_command = getattr(transport, "vial_command", None)
        if vial_command is None:
            with self._lock:
                self._locked = False
                self._unlock_started = False
                self._next_unlock_poll_at = 0.0
            return True
        try:
            raw = vial_command(VIAL_CMD_UNLOCK_POLL, wait_for_response=True)
        except Exception as e:
            self._record_failure("connection lost", str(e) or type(e).__name__)
            return False
        if raw is None:
            with self._lock:
                self._next_unlock_poll_at = (
                    poll_started + VIAL_UNLOCK_POLL_INTERVAL_SECONDS
                )
            self._note_no_response("raw HID returned no unlock poll response")
            return False
        unlocked = parse_unlock_poll(raw)
        if unlocked is None:
            with self._lock:
                self._next_unlock_poll_at = (
                    poll_started + VIAL_UNLOCK_POLL_INTERVAL_SECONDS
                )
            self._note_no_response("invalid unlock poll response")
            return False
        if not unlocked:
            with self._lock:
                self._pressed = False
                self._pressed_since = None
                self._matrix = None
                self._next_unlock_poll_at = (
                    poll_started + VIAL_UNLOCK_POLL_INTERVAL_SECONDS
                )
            return False
        now = self._clock()
        with self._lock:
            self._locked = False
            self._unlock_started = False
            self._next_unlock_poll_at = 0.0
            self._vial_checked = True
            self._next_lock_check_at = now + VIAL_LOCK_CHECK_INTERVAL_SECONDS
            self._pressed = False
            self._pressed_since = None
            self._matrix = None
            self._no_response_count = 0
        log.info("Cornix LP Vial unlocked; resuming switch-matrix polling")
        return True

    def _start_unlock(self, transport: CornixTransport, poll_started: float) -> bool:
        vial_command = getattr(transport, "vial_command", None)
        if vial_command is not None:
            try:
                vial_command(VIAL_CMD_UNLOCK_START, wait_for_response=False)
            except Exception as e:
                self._record_failure("connection lost", str(e) or type(e).__name__)
                return False
        with self._lock:
            self._unlock_started = True
            self._next_unlock_poll_at = (
                poll_started + VIAL_UNLOCK_POLL_INTERVAL_SECONDS
            )
            hint = format_unlock_combo(self._unlock_combo)
        log.info("Cornix LP is locked; hold %s to unlock", hint)
        return True

    def _enter_locked(
        self,
        transport: CornixTransport,
        combo: tuple[CornixCell, ...],
        poll_started: float,
    ) -> None:
        with self._lock:
            first = not self._locked
            self._locked = True
            self._unlock_combo = combo
            self._unlock_started = False
            self._pressed = False
            self._pressed_since = None
            self._matrix = None
            self._next_unlock_poll_at = 0.0
        if first:
            self._start_unlock(transport, poll_started)

    def _note_no_response(self, detail: str = "raw HID returned no matrix response") -> None:
        with self._lock:
            self._no_response_count += 1
            misses = self._no_response_count
        if misses < MAX_CONSECUTIVE_NO_RESPONSES:
            # A single missed reply (or two) is usually a BLE/CornixShow hiccup:
            # keep the connection and hold timer alive and retry on the next poll.
            return
        self._record_failure("no response", detail)

    def _mark_healthy(self) -> None:
        with self._lock:
            was_failing = self._failing
            self._failing = False
            self._no_response_count = 0
            self._failure_count = 0
            self._warning = None
            self._next_retry_at = 0.0
        if was_failing:
            log.info("Cornix LP raw HID monitor recovered")

    def _set_pressed(self, pressed: bool, matrix: bytes | None) -> None:
        with self._lock:
            self._pressed = pressed
            self._pressed_since = None
            self._matrix = matrix
            self._no_response_count = 0

    def _record_failure(self, short: str, detail: str) -> None:
        now = self._clock()
        with self._lock:
            self._pressed = False
            self._pressed_since = None
            self._matrix = None
            self._no_response_count = 0
            self._locked = False
            self._unlock_combo = ()
            self._vial_checked = False
            self._unlock_started = False
            self._next_lock_check_at = 0.0
            self._next_unlock_poll_at = 0.0
            self._warning = short
            first = not self._failing
            self._failing = True
            self._failure_count += 1
            exponent = min(self._failure_count - 1, 30)
            delay = min(
                self._reconnect_delay * (2**exponent),
                self._max_reconnect_delay,
            )
            self._next_retry_at = now + delay
        self._close_transport()
        if first:
            log.warning(
                "Cornix LP raw HID monitor unavailable (%s): %s; Cornix fine mode is "
                "disabled until it reconnects (other features keep working)",
                short,
                detail,
            )
