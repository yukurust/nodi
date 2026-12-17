"""Cornix LP raw HID monitoring, hold-to-fine mode, config, menu, and safety tests."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from dataclasses import replace

import pytest

from conftest import DT, SCREEN
from nodi import cornix as cornix_module
from nodi.config import (
    Config,
    ConfigError,
    CornixConfig,
    Overrides,
    config_from_dict,
    load_config,
    save_cornix_fine_keys,
    write_config,
)
from nodi.controller import FACE_LOST_TIMEOUT, State
from nodi.cornix import (
    DRAIN_READ_TIMEOUT_MS,
    HID_READ_TIMEOUT_MS,
    IOKIT_HID_OPEN_OPTIONS_NONE,
    VIAL_CMD_GET_UNLOCK_STATUS,
    VIAL_CMD_UNLOCK_POLL,
    VIAL_CMD_UNLOCK_START,
    CornixCell,
    CornixError,
    CornixMonitor,
    CornixSettings,
    HidCornixTransport,
    IOKitHIDAPI,
    IOKitRawHIDDevice,
    VialUnlockStatus,
    build_matrix_request,
    build_vial_request,
    cornix_hid_matching_criteria,
    format_unlock_combo,
    is_cell_pressed,
    is_fine_key_pressed,
    parse_matrix_response,
    parse_unlock_poll,
    parse_unlock_status,
    pressed_cells_in_matrix,
)
from nodi.mapping import Calibration
from nodi.pose import Pose

# Monitor tests construct CornixSettings directly for an enabled integration; the app/config
# default (enabled=False) is asserted separately with _RealCornixSettings.
_RealCornixSettings = CornixSettings


def CornixSettings(*args, **kwargs):
    if not args and "enabled" not in kwargs:
        kwargs["enabled"] = True
    return _RealCornixSettings(*args, **kwargs)


W, H = SCREEN.width, SCREEN.height
CENTER = ((W - 1) / 2, (H - 1) / 2)
YAW_0_1_X = 0.5 * (W - 1) + (0.1 / 0.35) / 2 * (W - 1)
FINE = CornixCell(7, 5)
ZERO_POSE = Pose(0.0, 0.0)


def matrix_with(*cells: tuple[int, int], rows: int = 30) -> bytes:
    data = [0] * rows
    for row, col in cells:
        data[row] |= 1 << col
    return bytes(data)


def vial_status_bytes(
    unlocked: bool,
    *,
    in_progress: bool = False,
    combo: tuple[tuple[int, int], ...] = ((1, 1), (1, 2)),
) -> bytes:
    data = [int(bool(unlocked)), int(bool(in_progress))]
    for row, col in combo:
        data.extend([row, col])
    data.extend([0xFF] * (32 - len(data)))
    return bytes(data[:32])


def vial_poll_bytes(unlocked: bool, *, in_progress: bool = True, counter: int = 2) -> bytes:
    data = [int(bool(unlocked)), int(bool(in_progress)), counter]
    data.extend([0] * (32 - len(data)))
    return bytes(data[:32])


def _fast_config(**kwargs):
    from nodi.config import OneEuroConfig

    base = dict(
        gain_x=1.0,
        gain_y=1.0,
        one_euro=OneEuroConfig(min_cutoff=100.0, beta=0.0),
        calibration=Calibration(),
        cornix=CornixSettings(enabled=True),
    )
    base.update(kwargs)
    return Config(**base)


class FakeCornixMonitor:
    def __init__(self, *, label: str = "Cornix: on"):
        self._pressed = False
        self._fine_due = False
        self.fine_eligible = True
        self.running = True
        self._label = label
        self.locked = False
        self.unlock_combo: tuple[CornixCell, ...] = ()
        self.configured: list[CornixSettings] = []
        self.closed = False
        self.started = 0

    @property
    def pressed(self) -> bool:
        return self._pressed

    @pressed.setter
    def pressed(self, value: bool) -> None:
        self._pressed = bool(value)
        if not self._pressed:
            self._fine_due = False

    @property
    def fine_due(self) -> bool:
        return self._pressed and self._fine_due and self.fine_eligible

    @fine_due.setter
    def fine_due(self, value: bool) -> None:
        self._fine_due = bool(value)

    def set_fine_eligible(self, eligible: bool) -> None:
        self.fine_eligible = bool(eligible)
        if not self.fine_eligible:
            self._fine_due = False

    def start(self) -> None:
        self.started += 1
        self.running = True

    def configure(self, settings: CornixSettings) -> None:
        self.configured.append(settings)

    def close(self) -> None:
        self.closed = True
        self.running = False

    def status_label(self) -> str:
        return self._label


class ScriptedTransport:
    def __init__(self, results=None, *, open_error=None):
        self.results = list(results) if results is not None else []
        self.open_error = open_error
        self.opened = 0
        self.closed = 0

    def open(self) -> None:
        if self.open_error is not None:
            raise self.open_error
        self.opened += 1

    def read_matrix(self):
        if not self.results:
            return None
        item = self.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed += 1


class FixedTransport:
    def __init__(self, matrix):
        self.matrix = matrix
        self.closed = 0

    def open(self) -> None:
        pass

    def read_matrix(self):
        return self.matrix

    def close(self) -> None:
        self.closed += 1


class StepClock:
    def __init__(self, t: float = 100.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class SwitchableTransport:
    def __init__(self):
        self.matrix = bytes(30)
        self.closed = 0

    def open(self) -> None:
        pass

    def read_matrix(self):
        return self.matrix

    def close(self) -> None:
        self.closed += 1


class VialTransport:
    def __init__(
        self,
        *,
        unlock_statuses=None,
        unlock_polls=None,
        matrices=None,
        open_error=None,
    ):
        self.unlock_statuses = (
            list(unlock_statuses)
            if unlock_statuses is not None
            else [vial_status_bytes(True)]
        )
        self.unlock_polls = list(unlock_polls) if unlock_polls is not None else []
        self.matrices = list(matrices) if matrices is not None else [bytes(30)]
        self.open_error = open_error
        self.commands: list[tuple[int, bool]] = []
        self.opened = 0
        self.closed = 0
        self.matrix_reads = 0

    def open(self) -> None:
        if self.open_error is not None:
            raise self.open_error
        self.opened += 1

    def _next(self, items):
        if not items:
            return None
        item = items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def vial_command(self, command, *, wait_for_response=True):
        self.commands.append((int(command), bool(wait_for_response)))
        if command == VIAL_CMD_GET_UNLOCK_STATUS:
            return self._next(self.unlock_statuses)
        if command == VIAL_CMD_UNLOCK_START:
            return None
        if command == VIAL_CMD_UNLOCK_POLL:
            return self._next(self.unlock_polls)
        return None

    def read_matrix(self):
        self.matrix_reads += 1
        return self._next(self.matrices)

    def close(self) -> None:
        self.closed += 1


def _real_monitor(*, hold_ms: float = 40.0, poll_ms: float = 25.0):
    clock = StepClock()
    transport = SwitchableTransport()
    monitor = CornixMonitor(
        CornixSettings(poll_ms=poll_ms, hold_ms=hold_ms),
        transport_factory=lambda: transport,
        clock=clock,
        reconnect_delay=0.01,
    )
    return monitor, transport, clock


def _step(ctrl, clock, monitor, pose=ZERO_POSE, *, dt: float = DT, poll: bool = True):
    clock.t += dt
    if poll:
        monitor._poll_once()
    return ctrl.process(pose, clock.t)


# --- pure protocol / matrix helpers -----------------------------------------


def test_build_matrix_request_matches_via_switch_matrix_state():
    req = build_matrix_request()
    assert req == bytes([0x02, 0x03]) + bytes(30)
    assert len(req) == 32


def test_parse_matrix_response_accepts_only_the_0x02_0x03_header():
    matrix = matrix_with((7, 5))
    raw = b"\x02\x03" + matrix
    assert parse_matrix_response(raw) == matrix
    assert parse_matrix_response(list(raw)) == matrix
    assert parse_matrix_response(b"\x01\x03" + matrix) is None
    assert parse_matrix_response(b"\x02\x03") is None
    assert parse_matrix_response(b"\x02") is None
    assert parse_matrix_response(b"") is None
    assert parse_matrix_response(None) is None


def test_vial_request_and_unlock_status_parsing_and_combo_format():
    assert build_vial_request(VIAL_CMD_GET_UNLOCK_STATUS) == b"\xfe\x05" + bytes(30)
    assert build_vial_request(VIAL_CMD_UNLOCK_START) == b"\xfe\x06" + bytes(30)
    assert len(build_vial_request(VIAL_CMD_UNLOCK_POLL)) == 32

    locked_raw = bytes([0, 0, 1, 1, 1, 2]) + bytes([0xFF] * 26)
    status = parse_unlock_status(locked_raw)
    assert status == VialUnlockStatus(
        unlocked=False,
        in_progress=False,
        combo=(CornixCell(1, 1), CornixCell(1, 2)),
    )
    assert format_unlock_combo(status.combo) == "A + S"
    assert format_unlock_combo(status.combo, joiner=" と ") == "A と S"
    assert format_unlock_combo(()) == "A + S"
    assert format_unlock_combo((CornixCell(2, 3),)) == "row 2 col 3"

    unlocked = parse_unlock_status(bytes([1, 0, 1, 1, 1, 2]) + bytes([0xFF] * 26))
    assert unlocked is not None and unlocked.unlocked is True
    assert parse_unlock_status(bytes([0, 0, 1, 1, 0xFF, 0xFF])).combo == (
        CornixCell(1, 1),
    )
    assert parse_unlock_status(b"\x00") is None
    assert parse_unlock_status(object()) is None
    assert parse_unlock_status(None) is None

    assert parse_unlock_poll(vial_poll_bytes(True)) is True
    assert parse_unlock_poll(vial_poll_bytes(False)) is False
    assert parse_unlock_poll(b"") is None
    assert parse_unlock_poll(None) is None


def test_cell_press_detection_and_multiple_fine_keys():
    matrix = matrix_with((7, 5), (0, 1))
    assert is_cell_pressed(matrix, FINE)
    assert is_cell_pressed(matrix, CornixCell(0, 1))
    assert not is_cell_pressed(matrix, CornixCell(7, 4))
    assert not is_cell_pressed(matrix, CornixCell(29, 0))
    assert not is_cell_pressed(matrix, CornixCell(7, 8))  # out of column range
    assert not is_cell_pressed(matrix, CornixCell(30, 0))  # short matrix
    assert is_fine_key_pressed(matrix, (FINE,))
    assert is_fine_key_pressed(matrix, (CornixCell(0, 1), CornixCell(2, 2)))
    assert not is_fine_key_pressed(bytes(30), (FINE,))
    assert pressed_cells_in_matrix(matrix) == (CornixCell(0, 1), FINE)
    assert pressed_cells_in_matrix(bytes(30)) == ()


# --- raw HID transport -------------------------------------------------------


class FakeRawHIDDevice:
    def __init__(
        self,
        reads=(),
        *,
        stale=None,
        write_error: BaseException | None = None,
        open_error: BaseException | None = None,
    ):
        self.stale = list(stale or [])
        self.reads = list(reads)
        self.write_error = write_error
        self.open_error = open_error
        self.written: list[bytes] = []
        self.read_log: list[tuple[int, int]] = []  # (timeout_ms, writes so far)
        self.opened = 0
        self.closed = False

    def open(self):
        self.opened += 1
        if self.open_error is not None:
            raise self.open_error

    def write(self, payload):
        if self.write_error is not None:
            raise self.write_error
        self.written.append(bytes(payload))

    def read(self, size, *, timeout_ms=0):
        self.read_log.append((timeout_ms, len(self.written)))
        if not self.written:
            if self.stale:
                return self.stale.pop(0)
            return None
        if self.reads:
            return self.reads.pop(0)
        return None

    def close(self):
        self.closed = True


def _raw_transport(device, *, timeout_ms=HID_READ_TIMEOUT_MS):
    return HidCornixTransport(timeout_ms=timeout_ms, device_factory=lambda: device)


def test_hid_transport_writes_32_byte_report_and_parses_reply():
    matrix = matrix_with((7, 5))
    device = FakeRawHIDDevice([list(b"\x02\x03" + matrix)])
    transport = _raw_transport(device)
    transport.open()
    assert transport.read_matrix() == matrix
    assert device.opened == 1
    assert device.written == [build_matrix_request()]
    assert len(device.written[0]) == 32
    transport.close()
    assert device.closed


def test_hid_transport_skips_unrelated_reports_until_matrix_response_or_timeout():
    matrix = matrix_with((0, 0))
    device = FakeRawHIDDevice(
        [[0x01, 0x02, 0x03], [0x02, 0x03] + list(matrix)]
    )
    transport = _raw_transport(device, timeout_ms=500)
    transport.open()
    assert transport.read_matrix() == matrix

    # All replies are unrelated / invalid: return None instead of a wrong matrix.
    bad_device = FakeRawHIDDevice([[0x09, 0x09, 0x09], [0x02, 0x04, 0x00]])
    bad = _raw_transport(bad_device, timeout_ms=1)
    bad.open()
    assert bad.read_matrix() is None


def test_hid_transport_reports_missing_device_write_failure_and_no_response():
    missing = FakeRawHIDDevice(
        [], open_error=CornixError("Cornix LP raw HID interface not found")
    )
    no_device = HidCornixTransport(device_factory=lambda: missing)
    with pytest.raises(CornixError, match="not found"):
        no_device.open()
    assert missing.closed

    denied = FakeRawHIDDevice([], open_error=OSError("permission denied"))
    with pytest.raises(CornixError, match="cannot open"):
        HidCornixTransport(device_factory=lambda: denied).open()
    assert denied.closed

    failing = _raw_transport(
        FakeRawHIDDevice([], write_error=OSError("simulated error"))
    )
    failing.open()
    with pytest.raises(CornixError, match="write failed"):
        failing.read_matrix()

    silent = _raw_transport(FakeRawHIDDevice([]))
    silent.open()
    assert silent.read_matrix() is None


def test_hid_transport_drains_stale_reports_and_adopts_latest_response():
    stale_1 = list(b"\x02\x03" + matrix_with((0, 0)))
    stale_2 = list(b"\x02\x03" + matrix_with((1, 1)))
    old = matrix_with((7, 5))
    newest = matrix_with((7, 5), (0, 1))
    device = FakeRawHIDDevice(
        [
            list(b"\x02\x03" + old),
            [0x09, 0x09, 0x09],  # unrelated/malformed report: ignore it
            list(b"\x02\x03" + newest),
        ],
        stale=[stale_1, stale_2],
    )
    transport = _raw_transport(device)
    transport.open()

    assert transport.read_matrix() == newest
    assert device.stale == []
    pre_write = [(timeout, writes) for timeout, writes in device.read_log if writes == 0]
    assert pre_write == [
        (DRAIN_READ_TIMEOUT_MS, 0),
        (DRAIN_READ_TIMEOUT_MS, 0),
        (DRAIN_READ_TIMEOUT_MS, 0),
    ]
    post_write = [(timeout, writes) for timeout, writes in device.read_log if writes == 1]
    assert post_write[0][0] > 0  # wait for the first matching response
    assert all(timeout == DRAIN_READ_TIMEOUT_MS for timeout, _ in post_write[1:])
    assert DRAIN_READ_TIMEOUT_MS > 0
    assert all(timeout > 0 for timeout, _ in device.read_log)


def test_hid_transport_drain_reads_positive_timeout_until_queue_is_empty():
    stale = [list(b"\x02\x03" + matrix_with((0, 0))), list(b"\x02\x03" + matrix_with((1, 1)))]
    device = FakeRawHIDDevice([], stale=stale)
    transport = _raw_transport(device)
    transport.open()
    transport._drain_pending()
    assert device.stale == []
    assert device.read_log == [
        (DRAIN_READ_TIMEOUT_MS, 0),
        (DRAIN_READ_TIMEOUT_MS, 0),
        (DRAIN_READ_TIMEOUT_MS, 0),
    ]
    assert all(timeout > 0 for timeout, _ in device.read_log)


def test_hid_transport_default_wait_timeout_is_short():
    assert 50 <= HID_READ_TIMEOUT_MS <= 120


def test_hid_transport_vial_command_skips_matrix_reports_and_drains_positive_timeouts():
    status = vial_status_bytes(False)
    device = FakeRawHIDDevice(
        [
            list(b"\x02\x03" + matrix_with((7, 5))),  # CornixShow matrix broadcast
            list(status),
            [0x09, 0x09],  # unrelated malformed report
            list(b"\x02\x03" + matrix_with((0, 0))),  # another queued matrix broadcast
        ]
    )
    transport = _raw_transport(device)
    transport.open()

    response = transport.vial_command(VIAL_CMD_GET_UNLOCK_STATUS)
    assert response == status
    assert device.written == [build_vial_request(VIAL_CMD_GET_UNLOCK_STATUS)]
    assert len(device.written[0]) == 32
    assert all(timeout > 0 for timeout, _ in device.read_log)
    post_write = [(timeout, writes) for timeout, writes in device.read_log if writes == 1]
    assert post_write[0][0] > 0
    assert post_write[1][0] > 0
    assert all(timeout == DRAIN_READ_TIMEOUT_MS for timeout, _ in post_write[2:])


def test_hid_transport_vial_command_skips_other_clients_via_responses():
    status = vial_status_bytes(False)
    device = FakeRawHIDDevice(
        [
            list(b"\x02\x03" + matrix_with((7, 5))),  # matrix broadcast
            bytes([0x11, 0x03]) + bytes(30),  # VIA_GET_LAYER_COUNT reply
            bytes([0x12, 0x00, 0x00, 0x0A]) + bytes(28),  # VIA_KEYMAP_GET_BUFFER
            bytes([0x01, 0x0C]) + bytes(30),  # VIA_GET_PROTOCOL_VERSION reply
            bytes([0xFE, 0x00]) + bytes(30),  # another Vial command reply
            list(status),  # our Vial unlock status reply
            [0x09, 0x09],  # unrelated malformed report
        ]
    )
    transport = _raw_transport(device)
    transport.open()

    response = transport.vial_command(VIAL_CMD_GET_UNLOCK_STATUS)
    assert response == status
    assert device.written == [build_vial_request(VIAL_CMD_GET_UNLOCK_STATUS)]


def test_hid_transport_vial_command_can_send_without_waiting():
    device = FakeRawHIDDevice([list(b"\x02\x03" + matrix_with((7, 5)))])
    transport = _raw_transport(device)
    transport.open()
    assert (
        transport.vial_command(VIAL_CMD_UNLOCK_START, wait_for_response=False) is None
    )
    assert device.written == [build_vial_request(VIAL_CMD_UNLOCK_START)]
    assert all(writes == 0 for _, writes in device.read_log)
    assert device.reads  # queued reply is left for the next drain


def test_iokit_raw_hid_uses_nonexclusive_open_and_exact_matching_criteria():
    assert IOKIT_HID_OPEN_OPTIONS_NONE == 0
    assert cornix_hid_matching_criteria() == {
        "DeviceUsagePage": 0xFF60,
        "DeviceUsage": 0x61,
        "VendorID": 0xE118,
        "ProductID": 0x0001,
    }
    assert HidCornixTransport()._device_factory is IOKitRawHIDDevice


class FakeCoreFoundation:
    def __init__(self, devices=(0xD0,)):
        self.objects = {}
        self.released = []
        self.devices = list(devices)
        self.next_handle = 0x1000
        self.common_modes = 0xC0
        self.runloop_stop = threading.Event()
        self.runloop_running = threading.Event()

    def _new(self, obj):
        handle = self.next_handle
        self.next_handle += 1
        self.objects[handle] = obj
        return handle

    def CFStringCreateWithCString(self, allocator, value, encoding):
        return self._new(("string", value.decode("utf-8")))

    def CFNumberCreate(self, allocator, number_type, value_ptr):
        value = ctypes.cast(
            value_ptr, ctypes.POINTER(ctypes.c_int)
        ).contents.value
        return self._new(("number", value))

    def CFDictionaryCreate(self, allocator, keys, values, count, key_cb, value_cb):
        result = {}
        for i in range(count):
            key = self.objects[int(keys[i])][1]
            value = self.objects[int(values[i])][1]
            result[key] = value
        return self._new(("dict", result))

    def CFSetGetCount(self, cf_set):
        return len(self.devices)

    def CFSetGetValues(self, cf_set, values):
        for i, device in enumerate(self.devices):
            values[i] = int(device)

    def CFRelease(self, obj):
        self.released.append(obj)

    def CFRunLoopGetCurrent(self):
        return 0x1111

    def CFRunLoopRun(self):
        self.runloop_running.set()
        self.runloop_stop.wait(timeout=2.0)

    def CFRunLoopStop(self, run_loop):
        self.runloop_stop.set()

    def CFRunLoopWakeUp(self, run_loop):
        pass


class FakeIOKitHID:
    def __init__(
        self,
        cf,
        *,
        open_result=0,
        devices=(0xD0,),
        set_report_result=0,
    ):
        self.cf = cf
        self.open_result = open_result
        self.devices = list(devices)
        self.set_report_result = set_report_result
        self.manager_options = None
        self.open_options = None
        self.matching = None
        self.scheduled = None
        self.unscheduled = None
        self.closed = None
        self.reports = []
        self.callbacks = {}
        self.next_handle = 0x2000

    def _new(self):
        handle = self.next_handle
        self.next_handle += 1
        return handle

    def IOHIDManagerCreate(self, allocator, options):
        self.manager_options = options
        return self._new()

    def IOHIDManagerSetDeviceMatching(self, manager, matching):
        self.matching = dict(self.cf.objects[int(matching)][1])

    def IOHIDManagerRegisterDeviceMatchingCallback(self, manager, callback, context):
        self.callbacks["match"] = callback

    def IOHIDManagerRegisterDeviceRemovalCallback(self, manager, callback, context):
        self.callbacks["remove"] = callback

    def IOHIDManagerRegisterInputReportCallback(self, manager, callback, context):
        self.callbacks["report"] = callback

    def IOHIDManagerScheduleWithRunLoop(self, manager, run_loop, mode):
        self.scheduled = (manager, run_loop, mode)

    def IOHIDManagerUnscheduleFromRunLoop(self, manager, run_loop, mode):
        self.unscheduled = (manager, run_loop, mode)

    def IOHIDManagerOpen(self, manager, options):
        self.open_options = options
        return self.open_result

    def IOHIDManagerClose(self, manager, options):
        self.closed = (manager, options)
        return 0

    def IOHIDManagerCopyDevices(self, manager):
        if not self.devices:
            return 0
        return 0x3000

    def IOHIDDeviceSetReport(self, device, report_type, report_id, report, length):
        self.reports.append(
            (device, report_type, report_id, bytes(report[:length]))
        )
        return self.set_report_result


def _fake_iokit_api(monkeypatch, **kwargs):
    cf = FakeCoreFoundation(devices=kwargs.pop("devices", (0xD0,)))
    iokit = FakeIOKitHID(cf, **kwargs)
    api = IOKitHIDAPI(
        iokit=iokit,
        cf=cf,
        common_modes=cf.common_modes,
        key_callbacks=0,
        value_callbacks=0,
    )
    monkeypatch.setattr(cornix_module, "_load_iokit_hid", lambda: api)
    return api, cf, iokit


def test_iokit_raw_hid_device_opens_nonexclusive_receives_reports_and_closes(monkeypatch):
    api, cf, iokit = _fake_iokit_api(monkeypatch)
    device = IOKitRawHIDDevice()
    try:
        device.open()
        assert iokit.manager_options == 0
        assert iokit.open_options == 0
        assert iokit.matching == {
            "DeviceUsagePage": 0xFF60,
            "DeviceUsage": 0x61,
            "VendorID": 0xE118,
            "ProductID": 0x0001,
        }
        assert iokit.scheduled == (0x2000, 0x1111, 0xC0)
        assert set(iokit.callbacks) == {"match", "remove", "report"}

        report = bytes([0x02, 0x03]) + bytes(30)
        report_buf = (ctypes.c_uint8 * 32).from_buffer_copy(report)
        iokit.callbacks["report"](None, 0, None, 0, 0, report_buf, 32)
        assert device.read(32, timeout_ms=50) == report
        assert device.read(32, timeout_ms=1) is None

        # A report buffer that includes the report ID byte 0 is normalized.
        report_buf_33 = (ctypes.c_uint8 * 33)(0, *report)
        iokit.callbacks["report"](None, 0, None, 0, 0, report_buf_33, 33)
        assert device.read(32, timeout_ms=50) == report

        payload = bytes([0xFE, 0x05]) + bytes(30)
        device.write(payload)
        assert iokit.reports == [(0xD0, 1, 0, payload)]
        assert device.read(32, timeout_ms=1) is None
    finally:
        device.close()
    assert iokit.unscheduled == (0x2000, 0x1111, 0xC0)
    assert iokit.closed == (0x2000, 0)
    assert iokit.open_options == 0
    assert cf.released  # matching dictionary/values, device set, manager released


def test_iokit_raw_hid_device_reports_open_failure_and_cleans_up(monkeypatch):
    api, cf, iokit = _fake_iokit_api(monkeypatch, open_result=-536870174)
    device = IOKitRawHIDDevice()
    with pytest.raises(CornixError, match="IOReturn"):
        device.open()
    assert iokit.open_options == 0
    assert iokit.closed == (0x2000, 0)
    assert cf.released


def test_iokit_raw_hid_device_reports_missing_device_and_cleans_up(monkeypatch):
    api, cf, iokit = _fake_iokit_api(monkeypatch, devices=())
    device = IOKitRawHIDDevice()
    with pytest.raises(CornixError, match="not found"):
        device.open()
    assert iokit.open_options == 0
    assert iokit.closed == (0x2000, 0)
    assert cf.released


def test_iokit_raw_hid_device_write_failure_raises_cornix_error(monkeypatch):
    api, cf, iokit = _fake_iokit_api(monkeypatch, set_report_result=-536870195)
    device = IOKitRawHIDDevice()
    try:
        device.open()
        with pytest.raises(CornixError, match="write failed"):
            device.write(build_matrix_request())
    finally:
        device.close()


# --- monitor behavior --------------------------------------------------------


def test_monitor_detects_press_and_release_without_thread():
    pressed_matrix = matrix_with((7, 5))
    transport = ScriptedTransport([pressed_matrix, bytes(30)])
    monitor = CornixMonitor(CornixSettings(enabled=True), transport_factory=lambda: transport)
    assert monitor.status_label() == "Cornix: on"
    monitor._poll_once()
    assert monitor.pressed is True
    assert monitor.matrix == pressed_matrix
    assert monitor.warning is None
    assert "pressed" in monitor.status_label()
    monitor._poll_once()
    assert monitor.pressed is False
    assert monitor.matrix == bytes(30)


def test_monitor_supports_multiple_fine_keys():
    settings = CornixSettings(fine_keys=(CornixCell(0, 1), CornixCell(6, 0)))
    transport = ScriptedTransport([matrix_with((6, 0)), matrix_with((7, 5))])
    monitor = CornixMonitor(settings, transport_factory=lambda: transport)
    monitor._poll_once()
    assert monitor.pressed is True
    monitor._poll_once()
    assert monitor.pressed is False


def test_monitor_warns_once_per_outage_and_recovers(caplog):
    pressed = matrix_with((7, 5))
    attempts = []
    transports = []

    def factory():
        attempts.append(1)
        if len(attempts) <= 2:
            raise CornixError("Cornix LP raw HID interface not found")
        t = ScriptedTransport([pressed])
        transports.append(t)
        return t

    monitor = CornixMonitor(
        CornixSettings(enabled=True), transport_factory=factory, reconnect_delay=1.0
    )
    with caplog.at_level(logging.WARNING, logger="nodi.cornix"):
        monitor._poll_once()
        assert monitor.pressed is False
        assert monitor.warning == "not connected"
        assert monitor.status_label().startswith("⚠️ Cornix: on")
        monitor._poll_once()
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

    # Recovery clears the warning and accepts the matrix.
    monitor._poll_once()
    assert monitor.warning is None
    assert monitor.pressed is True
    assert monitor.status_label() == "Cornix: on (fine key pressed)"

    # A later disconnect warns again (one warning for the new outage).
    transports[-1].results = [RuntimeError("BLE link lost")]
    with caplog.at_level(logging.WARNING, logger="nodi.cornix"):
        monitor._poll_once()
    assert monitor.pressed is False
    assert monitor.warning == "connection lost"
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


@pytest.mark.parametrize(
    "result,expected_warning",
    [
        (b"", "invalid response"),
        (object(), "invalid response"),
        (RuntimeError("disconnected"), "connection lost"),
    ],
)
def test_monitor_handles_invalid_response_and_errors(
    result, expected_warning
):
    transport = ScriptedTransport([result])
    monitor = CornixMonitor(
        CornixSettings(enabled=True), transport_factory=lambda: transport, reconnect_delay=1.0
    )
    monitor._poll_once()  # never raises
    assert monitor.pressed is False
    assert monitor.warning == expected_warning
    assert transport.closed >= 1


def test_monitor_single_no_response_keeps_transport_and_hold_timer():
    clock = StepClock(10.0)
    pressed = matrix_with((7, 5))
    transport = ScriptedTransport([pressed, None, None, pressed])
    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=lambda: transport,
        clock=clock,
        reconnect_delay=0.1,
    )
    monitor._poll_once()
    assert monitor.pressed is True
    assert monitor.warning is None

    clock.t = 10.015
    monitor._poll_once()  # one missed reply: keep the transport and hold timer
    assert monitor.pressed is True
    assert monitor.warning is None
    assert monitor._next_retry_at == 0.0
    assert transport.closed == 0
    assert monitor.fine_due is False

    clock.t = 10.035
    monitor._poll_once()  # second miss is still within the transient tolerance
    assert monitor.pressed is True
    assert monitor.warning is None
    assert monitor._next_retry_at == 0.0
    assert transport.closed == 0

    clock.t = 10.041
    assert monitor.fine_due is True  # timer still runs from the original press at 10.0
    monitor._poll_once()
    assert monitor.pressed is True
    assert monitor.warning is None
    assert transport.closed == 0


def test_monitor_consecutive_no_responses_reset_pressed_warn_and_reconnect(caplog):
    clock = StepClock(20.0)
    pressed = matrix_with((7, 5))
    first = ScriptedTransport([pressed, None, None, None])
    second = FixedTransport(pressed)
    plan = [first, second]

    def factory():
        return plan.pop(0)

    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=factory,
        clock=clock,
        reconnect_delay=0.1,
        max_reconnect_delay=1.0,
    )
    with caplog.at_level(logging.WARNING, logger="nodi.cornix"):
        monitor._poll_once()
        assert monitor.pressed is True
        clock.t = 20.041
        assert monitor.fine_due is True

        for timestamp in (20.050, 20.060):
            clock.t = timestamp
            monitor._poll_once()
            assert monitor.pressed is True
            assert monitor.warning is None
            assert first.closed == 0

        clock.t = 20.070
        monitor._poll_once()  # third consecutive miss: persistent failure
        assert monitor.pressed is False
        assert monitor.fine_due is False
        assert monitor.matrix is None
        assert monitor.warning == "no response"
        assert first.closed >= 1
        assert monitor._next_retry_at == pytest.approx(20.170)
        assert monitor.status_label().startswith("⚠️ Cornix: on (no response)")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

        clock.t = 20.170
        monitor._poll_once()  # backoff elapsed: reconnect succeeds and clears the warning
        assert monitor.pressed is True
        assert monitor.warning is None
        assert second.closed == 0


def test_monitor_reconnect_backoff_exponential_and_resets_after_success(caplog):
    clock = StepClock(30.0)
    attempts = []
    fail = [True]
    transport = ScriptedTransport(
        [matrix_with((7, 5)), RuntimeError("BLE link lost")]
    )

    def factory():
        if fail[0]:
            attempts.append(1)
            raise CornixError("Cornix LP raw HID interface not found")
        return transport

    monitor = CornixMonitor(
        CornixSettings(enabled=True),
        transport_factory=factory,
        clock=clock,
        reconnect_delay=0.1,
        max_reconnect_delay=1.0,
    )
    with caplog.at_level(logging.WARNING, logger="nodi.cornix"):
        delays = []
        for _ in range(6):
            monitor._poll_once()
            delays.append(monitor._next_retry_at - clock.t)
            clock.t = monitor._next_retry_at
        assert delays == pytest.approx([0.1, 0.2, 0.4, 0.8, 1.0, 1.0])
        assert monitor.warning == "not connected"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

        fail[0] = False
        monitor._poll_once()
        assert monitor.pressed is True
        assert monitor.warning is None

        clock.t += 0.010
        monitor._poll_once()  # new outage: backoff starts again from the short delay
        assert monitor.warning == "connection lost"
        assert monitor._next_retry_at - clock.t == pytest.approx(0.1)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2


def test_monitor_open_failure_closes_partial_transport():
    transport = ScriptedTransport([], open_error=OSError("permission denied"))
    monitor = CornixMonitor(CornixSettings(enabled=True), transport_factory=lambda: transport)
    monitor._poll_once()
    assert monitor.warning == "not connected"
    assert monitor.pressed is False


def test_monitor_background_thread_polls_reconnects_and_closes():
    pressed = matrix_with((7, 5))
    first = ScriptedTransport([RuntimeError("BLE link lost")])
    second = FixedTransport(pressed)
    plan = [first, second]

    def factory():
        return plan.pop(0)

    monitor = CornixMonitor(
        CornixSettings(poll_ms=5.0),
        transport_factory=factory,
        reconnect_delay=0.01,
    )
    monitor.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not (
            monitor.pressed and monitor.warning is None
        ):
            time.sleep(0.01)
        assert monitor.pressed is True
        assert monitor.warning is None
        assert monitor.running
        assert first.closed >= 1
    finally:
        monitor.close()
    assert not monitor.running
    assert second.closed >= 1
    assert monitor.pressed is False


def test_monitor_configure_disables_and_reenables_polling():
    pressed = matrix_with((7, 5))
    monitor = CornixMonitor(
        CornixSettings(enabled=True), transport_factory=lambda: FixedTransport(pressed)
    )
    monitor.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not monitor.pressed:
        time.sleep(0.01)
    assert monitor.pressed is True

    monitor.configure(CornixSettings(enabled=False))
    assert monitor.running is False
    assert monitor.pressed is False
    assert monitor.status_label() == "Cornix: off"

    monitor.configure(CornixSettings(enabled=True, poll_ms=5.0))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not monitor.pressed:
        time.sleep(0.01)
    assert monitor.pressed is True
    monitor.close()


def test_monitor_default_reconnect_backoff_is_short():
    clock = StepClock(0.0)

    def factory():
        raise CornixError("Cornix LP raw HID interface not found")

    monitor = CornixMonitor(
        CornixSettings(enabled=True), transport_factory=factory, clock=clock
    )
    monitor._poll_once()
    assert monitor._next_retry_at == pytest.approx(0.1)


def test_monitor_poll_delay_uses_poll_start_and_handles_overrun():
    clock = StepClock(100.0)
    monitor = CornixMonitor(CornixSettings(poll_ms=25.0), clock=clock)
    clock.t = 100.010
    assert monitor._poll_delay(100.0) == pytest.approx(0.015)
    clock.t = 100.025
    assert monitor._poll_delay(100.0) == pytest.approx(0.0)
    clock.t = 100.040
    assert monitor._poll_delay(100.0) == 0.0

    with monitor._lock:
        monitor._next_retry_at = 100.5
    clock.t = 100.4
    assert monitor._poll_delay(100.0) == pytest.approx(0.1)


def test_monitor_run_schedules_next_poll_from_poll_start():
    clock = StepClock(0.0)
    monitor = CornixMonitor(CornixSettings(poll_ms=25.0), clock=clock)
    timeouts = []

    class FakeWake:
        def wait(self, timeout):
            timeouts.append(timeout)
            clock.t += timeout
            if len(timeouts) >= 3:
                monitor._stop.set()
            return True

        def clear(self):
            pass

    monitor._wake = FakeWake()

    def poll_once():
        clock.t += 0.010  # simulate 10 ms of HID read time

    monitor._poll_once = poll_once
    monitor._run()
    assert timeouts == pytest.approx([0.015, 0.015, 0.015])


def test_monitor_run_skips_wait_when_poll_overruns_period():
    clock = StepClock(0.0)
    monitor = CornixMonitor(CornixSettings(poll_ms=20.0), clock=clock)
    polls = []
    waits = []

    class FakeWake:
        def wait(self, timeout):
            waits.append(timeout)
            clock.t += timeout
            return False

        def clear(self):
            pass

    monitor._wake = FakeWake()

    def poll_once():
        polls.append(clock.t)
        clock.t += 0.030  # longer than poll_ms
        if len(polls) >= 3:
            monitor._stop.set()

    monitor._poll_once = poll_once
    monitor._run()
    assert polls == pytest.approx([0.0, 0.030, 0.060])
    assert waits == []


def test_monitor_skips_unlock_flow_when_already_unlocked():
    clock = StepClock(100.0)
    transport = VialTransport(
        unlock_statuses=[vial_status_bytes(True)],
        matrices=[matrix_with((7, 5))],
    )
    monitor = CornixMonitor(
        CornixSettings(enabled=True), transport_factory=lambda: transport, clock=clock
    )
    monitor._poll_once()
    assert transport.commands == [(VIAL_CMD_GET_UNLOCK_STATUS, True)]
    assert transport.matrix_reads == 1
    assert monitor.locked is False
    assert monitor.pressed is True
    assert monitor.unlock_combo == (CornixCell(1, 1), CornixCell(1, 2))
    assert monitor.status_label() == "Cornix: on (fine key pressed)"


def test_monitor_locked_flow_starts_unlock_and_polls_until_unlocked():
    clock = StepClock(100.0)
    transport = VialTransport(
        unlock_statuses=[vial_status_bytes(False)],
        unlock_polls=[
            vial_poll_bytes(False, in_progress=True, counter=2),
            vial_poll_bytes(False, in_progress=True, counter=1),
            vial_poll_bytes(True, in_progress=True, counter=0),
        ],
        matrices=[matrix_with((7, 5))],
    )
    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=lambda: transport,
        clock=clock,
    )
    monitor._poll_once()
    assert monitor.locked is True
    assert monitor.unlock_combo == (CornixCell(1, 1), CornixCell(1, 2))
    assert monitor.unlock_hint == "A + S"
    assert monitor.status_label() == "Cornix: locked"
    assert monitor.pressed is False
    assert monitor.matrix is None
    assert monitor.fine_due is False
    assert transport.commands == [
        (VIAL_CMD_GET_UNLOCK_STATUS, True),
        (VIAL_CMD_UNLOCK_START, False),
    ]
    assert transport.matrix_reads == 0
    assert monitor._next_unlock_poll_at == pytest.approx(100.1)

    clock.t = 100.1
    monitor._poll_once()
    assert monitor.locked is True
    assert monitor.pressed is False
    assert transport.commands[-1] == (VIAL_CMD_UNLOCK_POLL, True)
    assert transport.matrix_reads == 0
    assert monitor._next_unlock_poll_at == pytest.approx(100.2)

    clock.t = 100.2
    monitor._poll_once()
    assert monitor.locked is True
    assert monitor.pressed is False

    clock.t = 100.3
    monitor._poll_once()
    assert monitor.locked is False
    assert monitor.status_label() != "Cornix: locked"
    assert transport.commands[-1] == (VIAL_CMD_UNLOCK_POLL, True)
    assert transport.matrix_reads == 1
    assert monitor.pressed is True
    assert monitor.matrix == matrix_with((7, 5))
    clock.t = 100.34
    assert monitor.fine_due is True


def test_monitor_periodically_checks_lock_status_and_detects_new_lock():
    clock = StepClock(100.0)
    transport = VialTransport(
        unlock_statuses=[vial_status_bytes(True), vial_status_bytes(False)],
        matrices=[matrix_with((7, 5)), matrix_with((7, 5))],
    )
    monitor = CornixMonitor(
        CornixSettings(enabled=True), transport_factory=lambda: transport, clock=clock
    )
    monitor._poll_once()
    assert monitor.locked is False
    assert monitor.pressed is True
    assert transport.commands == [(VIAL_CMD_GET_UNLOCK_STATUS, True)]

    clock.t = 100.5
    monitor._poll_once()
    assert monitor.pressed is True
    assert transport.commands == [(VIAL_CMD_GET_UNLOCK_STATUS, True)]

    clock.t = 101.01
    monitor._poll_once()
    assert monitor.locked is True
    assert monitor.pressed is False
    assert monitor.matrix is None
    assert monitor.status_label() == "Cornix: locked"
    assert transport.commands == [
        (VIAL_CMD_GET_UNLOCK_STATUS, True),
        (VIAL_CMD_GET_UNLOCK_STATUS, True),
        (VIAL_CMD_UNLOCK_START, False),
    ]
    assert transport.matrix_reads == 2


def test_monitor_reconnect_rechecks_vial_lock_and_reenters_unlock_flow():
    clock = StepClock(200.0)
    first = VialTransport(
        unlock_statuses=[vial_status_bytes(True)],
        matrices=[RuntimeError("BLE lost")],
    )
    second = VialTransport(
        unlock_statuses=[vial_status_bytes(False)],
        unlock_polls=[vial_poll_bytes(False), vial_poll_bytes(True)],
        matrices=[matrix_with((7, 5))],
    )
    plan = [first, second]
    monitor = CornixMonitor(
        CornixSettings(enabled=True),
        transport_factory=lambda: plan.pop(0),
        clock=clock,
        reconnect_delay=0.1,
    )
    monitor._poll_once()
    assert monitor.locked is False
    assert monitor.warning == "connection lost"
    assert first.closed >= 1

    clock.t = 200.1
    monitor._poll_once()
    assert second.opened == 1
    assert monitor.locked is True
    assert monitor.warning is None  # connected but locked: not a connection error
    assert monitor.status_label() == "Cornix: locked"
    assert second.commands == [
        (VIAL_CMD_GET_UNLOCK_STATUS, True),
        (VIAL_CMD_UNLOCK_START, False),
    ]
    assert second.matrix_reads == 0

    clock.t = 200.2
    monitor._poll_once()
    assert monitor.locked is True
    clock.t = 200.3
    monitor._poll_once()
    assert monitor.locked is False
    assert monitor.pressed is True
    assert second.matrix_reads == 1


def test_monitor_fine_due_uses_first_poll_timestamp_and_does_not_restart_on_repolls():
    clock = StepClock(10.0)
    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=lambda: FixedTransport(matrix_with((7, 5))),
        clock=clock,
    )
    assert monitor.fine_due is False
    monitor._poll_once()
    assert monitor.pressed is True
    assert monitor.fine_due is False

    clock.t = 10.020
    monitor._poll_once()  # still pressed; the timestamp must stay at 10.000
    clock.t = 10.039
    assert monitor.fine_due is False
    clock.t = 10.041
    assert monitor.fine_due is True


def test_monitor_short_press_never_triggers_and_release_clears_hold_timer():
    clock = StepClock(20.0)
    pressed = matrix_with((7, 5))
    transport = ScriptedTransport([pressed, bytes(30), pressed])
    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=lambda: transport,
        clock=clock,
    )
    monitor._poll_once()
    assert monitor.pressed is True
    clock.t = 20.030
    assert monitor.fine_due is False
    monitor._poll_once()  # released 30 ms after the press was observed
    assert monitor.pressed is False
    assert monitor.fine_due is False
    clock.t = 20.200
    assert monitor.fine_due is False  # no stale timer survives the release

    monitor._poll_once()  # a new press starts a fresh hold timer at 20.200
    assert monitor.pressed is True
    clock.t = 20.239
    assert monitor.fine_due is False
    clock.t = 20.241
    assert monitor.fine_due is True


def test_monitor_fine_eligibility_clears_hold_timer_and_starts_fresh_after_rearm():
    clock = StepClock(30.0)
    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=lambda: FixedTransport(matrix_with((7, 5))),
        clock=clock,
    )
    monitor._poll_once()
    clock.t = 30.041
    assert monitor.fine_due is True

    monitor.set_fine_eligible(False)
    assert monitor.fine_due is False
    clock.t = 30.200
    monitor._poll_once()  # still held, but ineligible: the timer must stay disarmed
    assert monitor.pressed is True
    assert monitor.fine_due is False

    monitor.set_fine_eligible(True)
    clock.t = 30.210
    monitor._poll_once()  # first poll after re-arming starts a fresh hold timer
    assert monitor.fine_due is False
    clock.t = 30.249
    assert monitor.fine_due is False
    clock.t = 30.251
    assert monitor.fine_due is True


def test_monitor_failure_resets_hold_timer_and_recovery_starts_fresh():
    clock = StepClock(40.0)
    pressed = matrix_with((7, 5))
    transport = ScriptedTransport([pressed, RuntimeError("connection lost"), pressed])
    monitor = CornixMonitor(
        CornixSettings(hold_ms=40.0),
        transport_factory=lambda: transport,
        clock=clock,
        reconnect_delay=0.01,
    )
    monitor._poll_once()
    clock.t = 40.041
    assert monitor.fine_due is True

    clock.t = 40.050
    monitor._poll_once()
    assert monitor.warning == "connection lost"
    assert monitor.pressed is False
    assert monitor.fine_due is False

    clock.t = 40.100
    monitor._poll_once()  # recovered with the key still held: timer restarts at 40.100
    assert monitor.warning is None
    assert monitor.pressed is True
    assert monitor.fine_due is False
    clock.t = 40.139
    assert monitor.fine_due is False
    clock.t = 40.141
    assert monitor.fine_due is True


def test_monitor_configure_applies_new_hold_ms_and_restarts_timer():
    clock = StepClock(50.0)
    monitor = CornixMonitor(
        CornixSettings(hold_ms=120.0),
        transport_factory=lambda: FixedTransport(matrix_with((7, 5))),
        clock=clock,
    )
    monitor._poll_once()
    clock.t = 50.050
    assert monitor.fine_due is False

    monitor.configure(CornixSettings(hold_ms=40.0))
    assert monitor.fine_due is False  # settings change resets the hold timer
    clock.t = 50.060
    monitor._poll_once()
    assert monitor.fine_due is False
    clock.t = 50.101
    assert monitor.fine_due is True


# --- controller integration: hold, release, OR ------------------------------


def _hold_cornix(ctrl, sim, monitor, frames=5, pose=None):
    monitor.pressed = True
    monitor.fine_due = True
    last = None
    for _ in range(frames):
        last = sim.frame(pose or Pose(0.0, 0.0))
    return last


def test_cornix_hold_starts_fine_mode_after_hold_ms(make):
    monitor, transport, clock = _real_monitor()
    ctrl, cursor, _ = make(_fast_config(), has_saved=True, cornix_monitor=monitor)
    for _ in range(3):
        _step(ctrl, clock, monitor)
    anchor_cursor = cursor.position()

    transport.matrix = matrix_with((7, 5))
    monitor._poll_once()  # first poll observes the press at clock.t
    press_t = clock.t
    assert monitor.pressed is True

    first = _step(ctrl, clock, monitor, dt=0.010)
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert first.fine is False
    assert clock.t - press_t == pytest.approx(0.010)
    _step(ctrl, clock, monitor, dt=0.029)  # 39 ms after the monitor poll
    assert not ctrl.fine_active

    # 41 ms after the monitor poll: fine mode starts on this frame. A controller that
    # restarted the timer on its first frame (10 ms late) would still be waiting here.
    last = _step(ctrl, clock, monitor, dt=0.002)
    assert monitor.fine_due is True
    assert ctrl.fine_active
    assert ctrl.fine_requested
    assert ctrl.fine_status == "Fine: on"
    assert last.fine is True
    assert cursor.position() == pytest.approx(anchor_cursor, abs=0.5)

    # While held, head motion is scaled by fine_mode.gain (default 0.4).
    for _ in range(45):
        _step(ctrl, clock, monitor, Pose(0.1, 0.0), dt=DT)
    expected_x = anchor_cursor[0] + (YAW_0_1_X - CENTER[0]) * 0.4
    assert cursor.position()[0] == pytest.approx(expected_x, abs=1.0)
    assert cursor.position()[0] < YAW_0_1_X - 50


def test_cornix_short_tap_does_not_trigger_fine_mode(make):
    monitor, transport, clock = _real_monitor()
    ctrl, cursor, _ = make(_fast_config(), has_saved=True, cornix_monitor=monitor)
    for _ in range(3):
        _step(ctrl, clock, monitor)

    transport.matrix = matrix_with((7, 5))
    monitor._poll_once()
    press_t = clock.t
    for _ in range(3):  # 30 ms < 40 ms
        last = _step(ctrl, clock, monitor, dt=0.010)
        assert not ctrl.fine_active
    assert clock.t - press_t == pytest.approx(0.030)
    transport.matrix = bytes(30)
    last = _step(ctrl, clock, monitor, dt=0.010)
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"
    assert last.fine is False
    assert cursor.position() == pytest.approx(CENTER, abs=1.0)

    # A second press that stays held does trigger it.
    transport.matrix = matrix_with((7, 5))
    monitor._poll_once()
    _step(ctrl, clock, monitor, dt=0.039)
    assert not ctrl.fine_active
    last = _step(ctrl, clock, monitor, dt=0.002)
    assert ctrl.fine_active
    assert last.fine is True


def test_cornix_release_returns_to_absolute_mapping_immediately(make):
    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.5)
    _hold_cornix(ctrl, sim, monitor, frames=5)
    assert ctrl.fine_active
    sim.hold(0.1, 0.0, 1.5)
    assert cursor.position()[0] < YAW_0_1_X - 50

    monitor.pressed = False
    released = sim.frame(Pose(0.1, 0.0))
    assert released.fine is False
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"
    assert released.target == pytest.approx((YAW_0_1_X, CENTER[1]), abs=1.0)
    assert cursor.position() == pytest.approx((YAW_0_1_X, CENTER[1]), abs=1.0)


def test_hotkey_and_cornix_fine_mode_are_ored(make):
    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.5)

    # Cornix starts fine mode; pressing the hotkey adds a second source.
    _hold_cornix(ctrl, sim, monitor, frames=5)
    assert ctrl.fine_active
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active

    # Releasing Cornix while the hotkey is held keeps fine mode on.
    monitor.pressed = False
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active
    assert ctrl.fine_requested

    # Releasing the hotkey now leaves no source -> immediate absolute return.
    ctrl.request_fine_mode_off()
    released = sim.frame(Pose(0.0, 0.0))
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert released.fine is False
    assert released.target == pytest.approx(CENTER, abs=1.0)

    # Reverse order: hotkey first, then Cornix, hotkey off keeps fine mode.
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active
    _hold_cornix(ctrl, sim, monitor, frames=5)
    ctrl.request_fine_mode_off()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active
    assert ctrl.fine_requested
    monitor.pressed = False
    released = sim.frame(Pose(0.0, 0.0))
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert released.target == pytest.approx(CENTER, abs=1.0)


def test_cornix_fine_mode_clears_on_pause_and_resumes_without_a_jump(make):
    monitor, transport, clock = _real_monitor()
    ctrl, cursor, _ = make(_fast_config(), has_saved=True, cornix_monitor=monitor)
    for _ in range(3):
        _step(ctrl, clock, monitor)
    transport.matrix = matrix_with((7, 5))
    monitor._poll_once()
    _step(ctrl, clock, monitor, dt=0.041)
    assert ctrl.fine_active
    for _ in range(10):
        _step(ctrl, clock, monitor, Pose(0.1, 0.0), dt=DT)
    assert ctrl.fine_active

    ctrl.request_pause()
    paused = _step(ctrl, clock, monitor, Pose(0.1, 0.0))
    assert ctrl.state == State.PAUSED
    assert paused.fine is False
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert monitor.fine_due is False

    # Still holding the key while paused must not keep any fine state or arm the timer.
    for _ in range(6):
        _step(ctrl, clock, monitor, Pose(0.1, 0.0))
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert monitor.fine_due is False

    # Resume with the key still physically held: the monitor starts a fresh hold timer
    # when fine mode is eligible again, and the anchor is fresh so the cursor does not jump.
    ctrl.request_resume()
    first = _step(ctrl, clock, monitor, Pose(0.1, 0.0), dt=0.010)
    assert ctrl.state == State.RUNNING
    assert first.fine is False
    assert not ctrl.fine_active
    settled = cursor.position()
    _step(ctrl, clock, monitor, Pose(0.1, 0.0), dt=DT)  # first poll arms the hold timer
    assert not ctrl.fine_active
    _step(ctrl, clock, monitor, Pose(0.1, 0.0), dt=0.041)
    assert ctrl.fine_active
    assert cursor.position() == pytest.approx(settled, abs=1.0)


@pytest.mark.parametrize(
    "request_name,expected_state",
    [
        ("request_simple_calibrate", State.SIMPLE_CALIBRATING),
        ("request_recenter", State.RECENTERING),
        ("request_recalibrate", State.CALIBRATING),
    ],
)
def test_cornix_fine_mode_clears_during_calibration(make, request_name, expected_state):
    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.5)
    _hold_cornix(ctrl, sim, monitor, frames=5)
    assert ctrl.fine_active

    getattr(ctrl, request_name)()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == expected_state
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    for _ in range(5):
        sim.frame(Pose(0.0, 0.0))
        if ctrl.state != expected_state:
            break
        assert not ctrl.fine_active
        assert not ctrl.fine_requested


def test_cornix_fine_mode_clears_on_face_loss_and_returns_without_jump(make):
    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.5)
    _hold_cornix(ctrl, sim, monitor, frames=5)
    sim.hold(0.1, 0.0, 1.0)
    assert ctrl.fine_active
    held_pos = cursor.position()

    # Short dropout clears fine state and leaves no request behind.
    sim.frame(None)
    assert ctrl.state == State.RUNNING
    assert not ctrl.fine_active
    assert not ctrl.fine_requested

    # Re-enter fine mode, then lose the face long enough for FACE_LOST. Keep holding
    # the Cornix key the whole time.
    sim.hold(0.1, 0.0, 1.5)
    if not ctrl.fine_active:
        _hold_cornix(ctrl, sim, monitor, frames=5)
    assert ctrl.fine_active
    sim.no_face(FACE_LOST_TIMEOUT + 0.2)
    assert ctrl.state == State.FACE_LOST
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    held_pos = cursor.position()

    # Face returns pointing somewhere else while the key is still held. The first frame
    # must not jump, and after hold_ms fine mode re-anchors at the current position.
    first = sim.frame(Pose(0.25, 0.0))
    assert ctrl.state == State.RUNNING
    assert first.fine is False
    assert first.target == pytest.approx(held_pos, abs=1.0)
    assert not ctrl.fine_active
    for _ in range(3):  # the monitor has not reported fine_due yet
        sim.frame(Pose(0.25, 0.0))
        assert not ctrl.fine_active
    monitor.fine_due = True
    sim.frame(Pose(0.25, 0.0))
    assert ctrl.fine_active
    assert cursor.position() == pytest.approx(held_pos, abs=1.0)


def test_reload_configures_cornix_and_clears_fine_when_disabled(make):
    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.5)
    _hold_cornix(ctrl, sim, monitor, frames=5)
    assert ctrl.fine_active

    disabled = replace(
        ctrl.config,
        cornix=replace(ctrl.config.cornix, enabled=False),
    )
    ctrl.request_reload(disabled, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert monitor.configured[-1].enabled is False
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.cornix_status == "Cornix: off"

    # Reloading with new cells/hold_ms updates the monitor and re-enables it.
    enabled = replace(
        ctrl.config,
        cornix=CornixConfig(
            enabled=True,
            poll_ms=20,
            hold_ms=60,
            fine_keys=(CornixCell(6, 0), CornixCell(7, 5)),
        ),
    )
    ctrl.request_reload(enabled, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert monitor.configured[-1].poll_ms == 20
    assert monitor.configured[-1].hold_ms == 60
    assert monitor.configured[-1].fine_keys == (CornixCell(6, 0), CornixCell(7, 5))
    assert monitor.fine_eligible is True
    assert not ctrl.fine_active
    for _ in range(3):  # hold timer restarts after reload
        sim.frame(Pose(0.0, 0.0))
        assert not ctrl.fine_active
    monitor.fine_due = True
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active


def test_menu_shows_cornix_fine_status_and_warning(tmp_path, make):
    from nodi.app import NodiApp

    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.3)

    class Loop:
        stopped = False

    app = NodiApp(ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True))
    app._first_tick = False
    app._tick(None)
    assert app._fine_status_item.title == "Fine: off"
    assert app._cornix_status_item.title == "Cornix: on"

    _hold_cornix(ctrl, sim, monitor, frames=5)
    app._tick(None)
    assert ctrl.fine_active
    assert app._fine_status_item.title == "Fine: on"
    assert "Fine: on" in app._status_item.title

    monitor.pressed = False
    sim.frame(Pose(0.0, 0.0))
    app._tick(None)
    assert app._fine_status_item.title == "Fine: off"

    monitor._label = "⚠️ Cornix: on (not connected)"
    app._tick(None)
    assert app._cornix_status_item.title == "⚠️ Cornix: on (not connected)"


def test_controller_and_app_expose_cornix_lock_prompt_state(tmp_path, make):
    from nodi.app import NodiApp

    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.3)
    assert ctrl.cornix_locked is False
    assert ctrl.cornix_unlock_combo == ()

    class Loop:
        stopped = False

    class FakePrompt:
        def __init__(self):
            self.shown: list[tuple[CornixCell, ...]] = []
            self.hidden = 0
            self.closed = 0

        def show(self, combo):
            self.shown.append(tuple(combo))

        def hide(self, immediate=False):
            self.hidden += 1

        def close(self):
            self.closed += 1

    app = NodiApp(
        ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True)
    )
    prompt = FakePrompt()
    app._lock_prompt = prompt
    app._first_tick = False
    app._tick(None)
    assert prompt.shown == []
    assert app._cornix_status_item.title == "Cornix: on"

    monitor.locked = True
    monitor.unlock_combo = (CornixCell(1, 1), CornixCell(1, 2))
    monitor._label = "Cornix: locked"
    assert ctrl.cornix_locked is True
    assert ctrl.cornix_unlock_combo == (CornixCell(1, 1), CornixCell(1, 2))
    assert ctrl.cornix_unlock_hint == "A + S"
    assert ctrl.cornix_status == "Cornix: locked"
    app._tick(None)
    assert prompt.shown == [(CornixCell(1, 1), CornixCell(1, 2))]
    assert app._cornix_status_item.title == "Cornix: locked"

    monitor.locked = False
    monitor._label = "Cornix: on"
    app._tick(None)
    assert prompt.hidden >= 1
    assert app._cornix_status_item.title == "Cornix: on"

    monitor.locked = True
    app._tick(None)
    assert len(prompt.shown) == 2
    app._close_cornix_lock_prompt()
    assert prompt.closed == 1

    # Disabling Cornix monitoring hides the lock state exposed to the UI.
    disabled = replace(ctrl.config, cornix=replace(ctrl.config.cornix, enabled=False))
    ctrl.request_reload(disabled, has_saved_calibration=True)
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.cornix_locked is False
    assert ctrl.cornix_unlock_combo == ()


def test_controller_stop_closes_cornix_monitor(make):
    monitor = FakeCornixMonitor()
    ctrl, cursor, sim = make(
        _fast_config(), has_saved=True, cornix_monitor=monitor
    )
    sim.hold(0.0, 0.0, 0.3)
    ctrl.stop()
    assert monitor.closed
    assert not monitor.running
    ctrl.process(Pose(0.0, 0.0), sim.t + 0.1)
    assert not monitor.running


# --- config, overrides, save helper -----------------------------------------


def test_cornix_config_defaults_and_round_trip(tmp_path):
    cfg = config_from_dict({})
    assert cfg.cornix.enabled is False
    assert cfg.cornix.poll_ms == 25
    assert cfg.cornix.hold_ms == 40
    assert cfg.cornix.fine_keys == (CornixCell(7, 5),)
    assert _RealCornixSettings().enabled is False
    assert _RealCornixSettings(enabled=True).poll_ms == 25
    assert _RealCornixSettings(enabled=True).hold_ms == 40

    custom = config_from_dict(
        {
            "cornix": {
                "enabled": True,
                "poll_ms": 15,
                "hold_ms": 80,
                "fine_keys": [{"row": 7, "col": 5}, {"row": 2, "col": 1}],
            }
        }
    )
    assert custom.cornix.enabled is True
    assert custom.cornix.poll_ms == 15
    assert custom.cornix.hold_ms == 80
    assert custom.cornix.fine_keys == (CornixCell(7, 5), CornixCell(2, 1))

    path = tmp_path / "config.json"
    write_config(custom, path)
    assert load_config(path).cornix == custom.cornix


@pytest.mark.parametrize(
    "bad",
    [
        {"cornix": []},
        {"cornix": "on"},
        {"cornix": {"enabled": "yes"}},
        {"cornix": {"enabled": 1}},
        {"cornix": {"poll_ms": 0}},
        {"cornix": {"poll_ms": -10}},
        {"cornix": {"poll_ms": "fast"}},
        {"cornix": {"poll_ms": True}},
        {"cornix": {"hold_ms": 0}},
        {"cornix": {"hold_ms": -120}},
        {"cornix": {"hold_ms": "long"}},
        {"cornix": {"hold_ms": True}},
        {"cornix": {"fine_keys": {"row": 7, "col": 5}}},
        {"cornix": {"fine_keys": []}},
        {"cornix": {"fine_keys": ["row 7 col 5"]}},
        {"cornix": {"fine_keys": [{"row": -1, "col": 5}]}},
        {"cornix": {"fine_keys": [{"row": 7, "col": -1}]}},
        {"cornix": {"fine_keys": [{"row": 30, "col": 5}]}},
        {"cornix": {"fine_keys": [{"row": 7, "col": 8}]}},
        {"cornix": {"fine_keys": [{"row": 1.5, "col": 5}]}},
        {"cornix": {"fine_keys": [{"row": True, "col": 5}]}},
        {"cornix": {"fine_keys": [{"row": 7}]}},
        {"cornix": {"fine_keys": [{"row": 7, "col": "5"}]}},
    ],
)
def test_cornix_config_rejects_bad_values(bad):
    with pytest.raises(ConfigError):
        config_from_dict(bad)


def test_no_cornix_override_and_cli_flag():
    from nodi.cli import build_parser, overrides_from_args

    assert build_parser().parse_args([]).no_cornix is False
    args = build_parser().parse_args(["--no-cornix"])
    assert args.no_cornix is True
    overrides = overrides_from_args(args)
    assert overrides.cornix_enabled is False
    base = Config(cornix=CornixConfig(poll_ms=25, fine_keys=(CornixCell(1, 2),)))
    out = overrides.apply(base)
    assert out.cornix.enabled is False
    assert out.cornix.poll_ms == 25
    assert out.cornix.fine_keys == (CornixCell(1, 2),)
    assert Overrides().apply(base) == base


def test_save_cornix_fine_keys_preserves_other_config_and_unknown_keys(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        '{"gain_x": 2.0, "note": "mine", "cornix": {"poll_ms": 30, "hold_ms": 90}}'
    )
    save_cornix_fine_keys((CornixCell(7, 5),), path)
    data = __import__("json").loads(path.read_text())
    assert data["gain_x"] == 2.0 and data["note"] == "mine"
    assert data["cornix"]["poll_ms"] == 30 and data["cornix"]["hold_ms"] == 90
    assert data["cornix"]["fine_keys"] == [{"row": 7, "col": 5}]
    assert load_config(path).cornix.fine_keys == (CornixCell(7, 5),)

    save_cornix_fine_keys((CornixCell(1, 0),), path, append=True)
    assert load_config(path).cornix.fine_keys == (CornixCell(7, 5), CornixCell(1, 0))


def test_save_cornix_fine_keys_creates_new_file_without_calibration(tmp_path):
    path = tmp_path / "new" / "config.json"
    save_cornix_fine_keys((CornixCell(7, 5),), path)
    from nodi.config import has_saved_calibration

    assert not has_saved_calibration(path)
    assert load_config(path).cornix.fine_keys == (CornixCell(7, 5),)
    with pytest.raises(ConfigError):
        save_cornix_fine_keys((), tmp_path / "empty.json")
