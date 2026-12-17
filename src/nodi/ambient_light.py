"""Ambient light sensor (ALS) polling for automatic dark pause.

Reads the ``CurrentLux`` property of the IORegistry service ``AppleSPUVD6286``
through IOKit / CoreFoundation with ``ctypes``. The camera is never used and no
external command (such as ``ioreg``) is spawned.

Polling runs on a background daemon thread so the 30 fps tracking loop never
blocks on a sensor read. Missing sensors, denied access and transient read
failures never crash nodi: after a couple of consecutive failures the
sensor is treated as unavailable, a warning is logged once, and the light guard
is disabled while everything else keeps working.
"""

from __future__ import annotations

import ctypes
import logging
import math
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger(__name__)

DEFAULT_MIN_LUX = 30.0
DEFAULT_RESUME_LUX = 45.0
DEFAULT_POLL_MS = 2000.0

SENSOR_SERVICE_CLASS = "AppleSPUVD6286"
LUX_PROPERTY = "CurrentLux"
# A single failed sample is ignored; this many consecutive failures mark the
# sensor unavailable and disable the light guard.
MAX_CONSECUTIVE_FAILURES = 2

_IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
_CORE_FOUNDATION_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_CF_STRING_ENCODING_UTF8 = 0x08000100
_CF_NUMBER_DOUBLE_TYPE = 13


class AmbientLightError(RuntimeError):
    """The ambient light sensor could not be read."""


@dataclass(frozen=True)
class AmbientLightSettings:
    enabled: bool = True
    min_lux: float = DEFAULT_MIN_LUX
    resume_lux: float = DEFAULT_RESUME_LUX
    poll_ms: float = DEFAULT_POLL_MS


@dataclass(frozen=True)
class LightSample:
    """Thread-safe snapshot of the latest sensor state."""

    lux: float | None = None
    available: bool = False


def format_lux(value: float) -> str:
    """Format a lux value compactly (103 instead of 103.0, 12.5 stays 12.5)."""
    if abs(value - round(value)) < 0.05:
        return str(int(round(value)))
    return f"{value:.1f}"


def format_light_status(
    sample: LightSample,
    settings: AmbientLightSettings,
    warning: str | None = None,
    *,
    dark_waiting: bool = False,
) -> str:
    """Human-readable menu label for the ambient light state row."""
    if not settings.enabled:
        return "Light: off"
    if warning:
        return f"⚠️ Light: unavailable ({warning})"
    if sample.available and sample.lux is not None:
        lux = format_lux(sample.lux)
        if sample.lux < settings.min_lux:
            return f"Light: {lux} lux (too dark)"
        if dark_waiting:
            return f"Light: {lux} lux (resumes at {format_lux(settings.resume_lux)})"
        return f"Light: {lux} lux"
    return "Light: starting…"


class LuxReader(Protocol):
    def read(self) -> float: ...


def _load_frameworks() -> tuple[Any, Any]:
    """Load and configure IOKit / CoreFoundation with ctypes."""
    if sys.platform != "darwin":
        raise AmbientLightError("not available on this platform")
    try:
        iokit = ctypes.CDLL(_IOKIT_PATH)
        cf = ctypes.CDLL(_CORE_FOUNDATION_PATH)
    except OSError as e:
        raise AmbientLightError(f"IOKit/CoreFoundation unavailable: {e}") from e

    from ctypes import POINTER, c_bool, c_char_p, c_int, c_uint32, c_ulong, c_void_p

    iokit.IOServiceMatching.argtypes = [c_char_p]
    iokit.IOServiceMatching.restype = c_void_p
    iokit.IOServiceGetMatchingServices.argtypes = [c_uint32, c_void_p, POINTER(c_uint32)]
    iokit.IOServiceGetMatchingServices.restype = c_int
    iokit.IOIteratorNext.argtypes = [c_uint32]
    iokit.IOIteratorNext.restype = c_uint32
    iokit.IOObjectRelease.argtypes = [c_uint32]
    iokit.IOObjectRelease.restype = c_int
    iokit.IORegistryEntryCreateCFProperty.argtypes = [c_uint32, c_void_p, c_void_p, c_uint32]
    iokit.IORegistryEntryCreateCFProperty.restype = c_void_p

    cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
    cf.CFStringCreateWithCString.restype = c_void_p
    cf.CFNumberGetValue.argtypes = [c_void_p, c_int, c_void_p]
    cf.CFNumberGetValue.restype = c_bool
    cf.CFGetTypeID.argtypes = [c_void_p]
    cf.CFGetTypeID.restype = c_ulong
    cf.CFNumberGetTypeID.argtypes = []
    cf.CFNumberGetTypeID.restype = c_ulong
    cf.CFRelease.argtypes = [c_void_p]
    cf.CFRelease.restype = None
    return iokit, cf


class IOKitLuxReader:
    """Read ``CurrentLux`` from the ``AppleSPUVD6286`` IORegistry service."""

    def __init__(
        self,
        service_class: str = SENSOR_SERVICE_CLASS,
        property_name: str = LUX_PROPERTY,
    ):
        self._service_class = service_class
        self._property_name = property_name
        self._iokit: Any | None = None
        self._cf: Any | None = None

    def _frameworks(self) -> tuple[Any, Any]:
        if self._iokit is None or self._cf is None:
            self._iokit, self._cf = _load_frameworks()
        return self._iokit, self._cf

    def read(self) -> float:
        iokit, cf = self._frameworks()
        matching = iokit.IOServiceMatching(self._service_class.encode("utf-8"))
        if not matching:
            raise AmbientLightError("cannot query IORegistry")
        iterator = ctypes.c_uint32(0)
        kr = iokit.IOServiceGetMatchingServices(0, matching, ctypes.byref(iterator))
        if kr != 0:
            raise AmbientLightError(f"cannot query IORegistry (kr={kr})")
        key = cf.CFStringCreateWithCString(
            None, self._property_name.encode("utf-8"), _CF_STRING_ENCODING_UTF8
        )
        if not key:
            iokit.IOObjectRelease(iterator.value)
            raise AmbientLightError("cannot create property name")
        try:
            number_type = cf.CFNumberGetTypeID()
            found_service = False
            while True:
                service = iokit.IOIteratorNext(iterator.value)
                if not service:
                    break
                found_service = True
                try:
                    prop = iokit.IORegistryEntryCreateCFProperty(service, key, None, 0)
                    if not prop:
                        continue
                    try:
                        if cf.CFGetTypeID(prop) != number_type:
                            continue
                        value = ctypes.c_double(0.0)
                        if not cf.CFNumberGetValue(
                            prop, _CF_NUMBER_DOUBLE_TYPE, ctypes.byref(value)
                        ):
                            continue
                        lux = float(value.value)
                        if math.isfinite(lux) and lux >= 0.0:
                            return lux
                    finally:
                        cf.CFRelease(prop)
                finally:
                    iokit.IOObjectRelease(service)
            if not found_service:
                raise AmbientLightError(f"sensor not found ({self._service_class})")
            raise AmbientLightError(f"{self._property_name} not available")
        finally:
            cf.CFRelease(key)
            iokit.IOObjectRelease(iterator.value)


_default_reader: IOKitLuxReader | None = None
_default_reader_lock = threading.Lock()


def read_ambient_lux() -> float:
    """Read the current ambient illuminance in lux (camera is never used)."""
    global _default_reader
    with _default_reader_lock:
        if _default_reader is None:
            _default_reader = IOKitLuxReader()
        reader = _default_reader
    return reader.read()


class AmbientLightMonitor:
    """Polls the ALS on a background daemon thread and holds the latest reading."""

    def __init__(
        self,
        settings: AmbientLightSettings | None = None,
        *,
        reader: Callable[[], float] | None = None,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
    ):
        self._settings = settings or AmbientLightSettings()
        self._reader = reader or read_ambient_lux
        self._max_failures = max(1, max_consecutive_failures)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

        self._lux: float | None = None
        self._available = False
        self._warning: str | None = None
        self._failure_count = 0
        self._failing = False

    # ------------------------------------------------------------------ state
    @property
    def settings(self) -> AmbientLightSettings:
        return self._settings

    def snapshot(self) -> LightSample:
        with self._lock:
            return LightSample(self._lux, self._available)

    @property
    def lux(self) -> float | None:
        with self._lock:
            return self._lux

    @property
    def warning(self) -> str | None:
        with self._lock:
            return self._warning

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def status_label(self) -> str:
        with self._lock:
            sample = LightSample(self._lux, self._available)
            warning = self._warning
        return format_light_status(sample, self._settings, warning)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self._lock:
            self._started = True
            enabled = self._settings.enabled
        if enabled:
            self._start_thread()

    def configure(self, settings: AmbientLightSettings) -> None:
        old_enabled = self._settings.enabled
        self._settings = settings
        if not settings.enabled:
            self._stop_thread()
            with self._lock:
                self._lux = None
                self._available = False
                self._warning = None
                self._failure_count = 0
                self._failing = False
            return
        if not old_enabled and self._started and not self.running:
            self._start_thread()
        self._wake.set()

    def close(self) -> None:
        with self._lock:
            self._started = False
        self._stop_thread()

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
        self._thread = threading.Thread(target=self._run, name="nodi-als", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            settings = self._settings
            if not settings.enabled:
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue
            self._poll_once()
            delay = max(0.001, settings.poll_ms / 1000.0)
            self._wake.wait(timeout=delay)
            self._wake.clear()

    # ------------------------------------------------------------------ polling
    def _poll_once(self) -> None:
        """Read the sensor once. Safe to call directly from tests."""
        settings = self._settings
        if not settings.enabled:
            with self._lock:
                self._lux = None
                self._available = False
                self._warning = None
                self._failure_count = 0
                self._failing = False
            return
        try:
            lux = float(self._reader())
        except Exception as e:
            self._record_failure(str(e) or type(e).__name__)
            return
        if not math.isfinite(lux) or lux < 0.0:
            self._record_failure(f"invalid reading {lux!r}")
            return
        with self._lock:
            self._lux = lux
            self._available = True
            self._warning = None
            self._failure_count = 0
            was_failing = self._failing
            self._failing = False
        if was_failing:
            log.info("ambient light sensor recovered")

    def _record_failure(self, detail: str) -> None:
        with self._lock:
            self._failure_count += 1
            if self._failure_count < self._max_failures:
                # Ignore a single missed sample: keep the last good reading.
                return
            first = not self._failing
            self._failing = True
            self._available = False
            self._warning = detail
        if first:
            log.warning(
                "ambient light sensor unavailable (%s); dark pause is disabled and "
                "nodi keeps running normally",
                detail,
            )
