"""HID input device matching, macOS event resolution and device enumeration.

The input guard can ignore pointer input from selected HID devices (for example the
Cornix LP keyboard's mouse-click keys). This module keeps the pure matching/config
logic separate from the best-effort macOS event -> device lookup:

* :class:`ExcludedDevice` describes one exclusion rule (name / vendor_id / product_id).
* :class:`IOKitEventDeviceResolver` reads the underlying HID event of an ``NSEvent``
  through the private ``CGEventCopyIOHIDEvent`` / ``IOHIDEventGetSenderID`` APIs and
  looks the sender up in the IORegistry (``IORegistryEntryIDMatching``), caching the
  result per sender ID. It never raises: unavailable private APIs, synthetic events
  without a HID backing or unknown senders simply resolve to ``None`` (no exclusion).
* :func:`list_hid_devices` enumerates currently connected HID devices through
  ``hid.enumerate()`` for the GUI's "機器を追加…" picker.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

_CORE_GRAPHICS_PATH = (
    "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
)
_IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
_CORE_FOUNDATION_PATH = (
    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
)
_CF_STRING_ENCODING_UTF8 = 0x08000100
_CF_NUMBER_SINT64_TYPE = 4
_IO_SERVICE_PLANE = b"IOService"
_MAX_PARENT_DEPTH = 8


class DeviceExclusionError(ValueError):
    """An ``excluded_devices`` entry or manual device input is invalid."""


@dataclass(frozen=True)
class HIDDeviceInfo:
    """Name and USB IDs of a HID device as reported by macOS / hidapi."""

    name: str = ""
    vendor_id: int | None = None
    product_id: int | None = None

    @property
    def display_name(self) -> str:
        if self.name.strip():
            return self.name.strip()
        ids = format_vendor_product_ids(self.vendor_id, self.product_id)
        return ids if ids != "ID 指定なし" else "名前のない機器"


@dataclass(frozen=True)
class ExcludedDevice:
    """One ``input_guard.excluded_devices`` rule.

    All specified fields must match: ``name`` is a case-insensitive substring match
    (partial match); ``vendor_id`` / ``product_id`` are exact numeric matches.
    """

    name: str = ""
    vendor_id: int | None = None
    product_id: int | None = None

    @property
    def is_empty(self) -> bool:
        return not self.name.strip() and self.vendor_id is None and self.product_id is None

    def matches(self, device: HIDDeviceInfo | None) -> bool:
        if device is None:
            return False
        needle = self.name.strip().casefold()
        if needle and needle not in (device.name or "").casefold():
            return False
        if self.vendor_id is not None and device.vendor_id != self.vendor_id:
            return False
        if self.product_id is not None and device.product_id != self.product_id:
            return False
        return True

    def to_config_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        if self.name.strip():
            entry["name"] = self.name.strip()
        if self.vendor_id is not None:
            entry["vendor_id"] = int(self.vendor_id)
        if self.product_id is not None:
            entry["product_id"] = int(self.product_id)
        return entry


def exclusion_key(device: ExcludedDevice) -> tuple[int | None, int | None, str]:
    """Identity used to de-duplicate entries (vendor/product/name, case-insensitive)."""
    return (
        device.vendor_id,
        device.product_id,
        device.name.strip().casefold(),
    )


def normalize_excluded_devices(
    devices: Iterable[ExcludedDevice],
) -> tuple[ExcludedDevice, ...]:
    """Strip names and drop duplicate entries while preserving order."""
    seen: set[tuple[int | None, int | None, str]] = set()
    normalized: list[ExcludedDevice] = []
    for device in devices:
        clean = ExcludedDevice(
            name=device.name.strip(),
            vendor_id=device.vendor_id,
            product_id=device.product_id,
        )
        if clean.is_empty:
            continue
        key = exclusion_key(clean)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(clean)
    return tuple(normalized)


def add_excluded_device(
    devices: Iterable[ExcludedDevice], new_device: ExcludedDevice
) -> tuple[ExcludedDevice, ...]:
    """Return *devices* plus *new_device* (no-op when the same condition exists)."""
    current = normalize_excluded_devices(devices)
    if new_device.is_empty:
        return current
    if any(exclusion_key(device) == exclusion_key(new_device) for device in current):
        return current
    return normalize_excluded_devices((*current, new_device))


def remove_excluded_device(
    devices: Iterable[ExcludedDevice], index: int
) -> tuple[ExcludedDevice, ...]:
    items = list(devices)
    if 0 <= index < len(items):
        del items[index]
    return tuple(items)


def is_device_excluded(
    device: HIDDeviceInfo | None, exclusions: Iterable[ExcludedDevice]
) -> bool:
    if device is None:
        return False
    return any(exclusion.matches(device) for exclusion in exclusions)


def parse_device_id(value: Any, *, label: str) -> int | None:
    """Parse a 16-bit USB ID from an int, decimal string or ``0x`` hex string."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise DeviceExclusionError(
            f"{label} は整数または 0xE118 のような16進数で入力してください（真偽値は使えません）。"
        )
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = int(text, 16) if text.lower().startswith("0x") else int(text, 10)
        except ValueError as e:
            raise DeviceExclusionError(
                f"{label} は整数または 0xE118 のような16進数で入力してください（{value!r}）。"
            ) from e
    else:
        raise DeviceExclusionError(
            f"{label} は整数または 0xE118 のような16進数で入力してください"
            f"（{type(value).__name__}）。"
        )
    if not 0 <= number <= 0xFFFF:
        raise DeviceExclusionError(
            f"{label} は 0〜65535 の範囲で入力してください（{value!r}）。"
        )
    return number


def excluded_device_from_config(entry: Any) -> ExcludedDevice:
    """Parse one raw ``excluded_devices`` entry (object or shorthand string)."""
    if isinstance(entry, str):
        name = entry.strip()
        if not name:
            raise DeviceExclusionError("機器名が空です。")
        return ExcludedDevice(name=name)
    if not isinstance(entry, Mapping):
        raise DeviceExclusionError(
            "各項目はオブジェクト（name / vendor_id / product_id）または文字列で指定してください。"
        )
    raw_name = entry.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise DeviceExclusionError("name は文字列で指定してください。")
    name = (raw_name or "").strip()
    vendor_id = parse_device_id(entry.get("vendor_id"), label="vendor_id")
    product_id = parse_device_id(entry.get("product_id"), label="product_id")
    if not name and vendor_id is None and product_id is None:
        raise DeviceExclusionError(
            "name / vendor_id / product_id のうち少なくとも 1 つを指定してください。"
        )
    return ExcludedDevice(name=name, vendor_id=vendor_id, product_id=product_id)


def excluded_devices_from_config(raw: Any) -> tuple[ExcludedDevice, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise DeviceExclusionError(
            f"excluded_devices は配列で指定してください（{type(raw).__name__}）。"
        )
    entries: list[ExcludedDevice] = []
    for index, entry in enumerate(raw):
        try:
            entries.append(excluded_device_from_config(entry))
        except DeviceExclusionError as e:
            raise DeviceExclusionError(f"excluded_devices[{index}]: {e}") from e
    return normalize_excluded_devices(entries)


def parse_manual_device_exclusion(
    name: str, vendor_text: str, product_text: str
) -> ExcludedDevice:
    """Parse the GUI's manual-entry fields into an exclusion rule."""
    clean_name = (name or "").strip()
    vendor_id = parse_device_id(vendor_text, label="VendorID")
    product_id = parse_device_id(product_text, label="ProductID")
    if not clean_name and vendor_id is None and product_id is None:
        raise DeviceExclusionError(
            "名前・VendorID・ProductID のうち少なくとも 1 つを入力してください。"
        )
    return ExcludedDevice(name=clean_name, vendor_id=vendor_id, product_id=product_id)


def excluded_device_from_detected(device: HIDDeviceInfo) -> ExcludedDevice:
    """Build a rule from a detected device.

    Devices whose USB IDs are not exposed by hidapi (reported as 0/None) are added by
    product name only so they still match the IORegistry-resolved device.
    """
    name = device.name.strip()
    vendor_id = device.vendor_id if device.vendor_id not in (None, 0) else None
    product_id = device.product_id if device.product_id not in (None, 0) else None
    if vendor_id is None and product_id is None and not name:
        raise DeviceExclusionError("この機器は名前も ID も取得できないため追加できません。")
    return ExcludedDevice(name=name, vendor_id=vendor_id, product_id=product_id)


def format_vendor_product_ids(
    vendor_id: int | None, product_id: int | None
) -> str:
    parts: list[str] = []
    if vendor_id is not None:
        parts.append(f"VendorID 0x{vendor_id:04X} ({vendor_id})")
    if product_id is not None:
        parts.append(f"ProductID 0x{product_id:04X} ({product_id})")
    return " / ".join(parts) if parts else "ID 指定なし"


def excluded_device_title(device: ExcludedDevice) -> str:
    name = device.name.strip()
    if name:
        return name
    if device.vendor_id is not None and device.product_id is not None:
        return (
            f"VendorID 0x{device.vendor_id:04X} / "
            f"ProductID 0x{device.product_id:04X}"
        )
    if device.vendor_id is not None:
        return f"VendorID 0x{device.vendor_id:04X} の機器"
    if device.product_id is not None:
        return f"ProductID 0x{device.product_id:04X} の機器"
    return "指定なし"


def excluded_device_detail(device: ExcludedDevice) -> str:
    parts: list[str] = []
    if device.name.strip():
        parts.append(f"名前「{device.name.strip()}」（部分一致）")
    if device.vendor_id is not None:
        parts.append(f"VendorID 0x{device.vendor_id:04X} ({device.vendor_id})")
    if device.product_id is not None:
        parts.append(f"ProductID 0x{device.product_id:04X} ({device.product_id})")
    return " / ".join(parts) if parts else "条件なし"


def hid_device_detail(device: HIDDeviceInfo) -> str:
    ids = format_vendor_product_ids(device.vendor_id, device.product_id)
    if ids == "ID 指定なし":
        return "名前で指定（部分一致）"
    if device.vendor_id in (None, 0) and device.product_id in (None, 0):
        return "ID 未取得（名前で指定）"
    return ids


def excluded_devices_summary(
    devices: Iterable[ExcludedDevice], *, max_names: int = 2
) -> str:
    titles = [excluded_device_title(device) for device in devices]
    if not titles:
        return ""
    if len(titles) > max_names:
        return ", ".join(titles[:max_names]) + f" ほか {len(titles) - max_names} 件"
    return ", ".join(titles)


# --------------------------------------------------------------------------- event resolution
@dataclass(frozen=True)
class _HIDFrameworks:
    cg: Any
    iokit: Any
    cf: Any


def _load_event_frameworks() -> _HIDFrameworks:
    """Load the private CoreGraphics/IOKit symbols needed for HID event inspection."""
    if sys.platform != "darwin":
        raise RuntimeError("not available on this platform")
    try:
        cg = ctypes.CDLL(_CORE_GRAPHICS_PATH)
        iokit = ctypes.CDLL(_IOKIT_PATH)
        cf = ctypes.CDLL(_CORE_FOUNDATION_PATH)
    except OSError as e:
        raise RuntimeError(f"CoreGraphics/IOKit unavailable: {e}") from e

    from ctypes import (
        POINTER,
        c_bool,
        c_char_p,
        c_int,
        c_uint32,
        c_uint64,
        c_ulong,
        c_void_p,
    )
    cg.CGEventCopyIOHIDEvent.argtypes = [c_void_p]
    cg.CGEventCopyIOHIDEvent.restype = c_void_p

    iokit.IOHIDEventGetSenderID.argtypes = [c_void_p]
    iokit.IOHIDEventGetSenderID.restype = c_uint64
    iokit.IOServiceGetMatchingService.argtypes = [c_uint32, c_void_p]
    iokit.IOServiceGetMatchingService.restype = c_uint32
    iokit.IORegistryEntryIDMatching.argtypes = [c_uint64]
    iokit.IORegistryEntryIDMatching.restype = c_void_p
    iokit.IORegistryEntryCreateCFProperty.argtypes = [c_uint32, c_void_p, c_void_p, c_uint32]
    iokit.IORegistryEntryCreateCFProperty.restype = c_void_p
    iokit.IORegistryEntryGetParentEntry.argtypes = [c_uint32, c_char_p, POINTER(c_uint32)]
    iokit.IORegistryEntryGetParentEntry.restype = c_int
    iokit.IOObjectRelease.argtypes = [c_uint32]
    iokit.IOObjectRelease.restype = c_int

    cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
    cf.CFStringCreateWithCString.restype = c_void_p
    cf.CFStringGetLength.argtypes = [c_void_p]
    cf.CFStringGetLength.restype = c_ulong
    cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_ulong, c_uint32]
    cf.CFStringGetCString.restype = c_bool
    cf.CFStringGetTypeID.argtypes = []
    cf.CFStringGetTypeID.restype = c_ulong
    cf.CFNumberGetTypeID.argtypes = []
    cf.CFNumberGetTypeID.restype = c_ulong
    cf.CFGetTypeID.argtypes = [c_void_p]
    cf.CFGetTypeID.restype = c_ulong
    cf.CFNumberGetValue.argtypes = [c_void_p, c_int, c_void_p]
    cf.CFNumberGetValue.restype = c_bool
    cf.CFRelease.argtypes = [c_void_p]
    cf.CFRelease.restype = None
    return _HIDFrameworks(cg=cg, iokit=iokit, cf=cf)


def _cg_event_pointer(cg_event: Any) -> int:
    if isinstance(cg_event, int):
        return cg_event
    try:
        import objc

        return int(objc.pyobjc_id(cg_event))
    except Exception:
        pass
    try:
        return int(cg_event)
    except Exception:
        return 0


def _registry_property_ref(
    apis: _HIDFrameworks, service: int, key_name: str
) -> int | None:
    key_ref = apis.cf.CFStringCreateWithCString(
        None, key_name.encode("utf-8"), _CF_STRING_ENCODING_UTF8
    )
    if not key_ref:
        return None
    try:
        ref = apis.iokit.IORegistryEntryCreateCFProperty(service, key_ref, None, 0)
    finally:
        apis.cf.CFRelease(key_ref)
    return ref or None


def _property_string(apis: _HIDFrameworks, service: int, key_name: str) -> str:
    ref = _registry_property_ref(apis, service, key_name)
    if not ref:
        return ""
    try:
        if apis.cf.CFGetTypeID(ref) != apis.cf.CFStringGetTypeID():
            return ""
        length = int(apis.cf.CFStringGetLength(ref))
        if length <= 0:
            return ""
        buffer = ctypes.create_string_buffer(length * 4 + 4)
        if not apis.cf.CFStringGetCString(
            ref, buffer, len(buffer), _CF_STRING_ENCODING_UTF8
        ):
            return ""
        return buffer.value.decode("utf-8", "replace")
    finally:
        apis.cf.CFRelease(ref)


def _property_number(apis: _HIDFrameworks, service: int, key_name: str) -> int | None:
    ref = _registry_property_ref(apis, service, key_name)
    if not ref:
        return None
    try:
        if apis.cf.CFGetTypeID(ref) != apis.cf.CFNumberGetTypeID():
            return None
        value = ctypes.c_int64(0)
        if not apis.cf.CFNumberGetValue(
            ref, _CF_NUMBER_SINT64_TYPE, ctypes.byref(value)
        ):
            return None
        return int(value.value)
    finally:
        apis.cf.CFRelease(ref)


def _lookup_registry_device(
    apis: _HIDFrameworks, sender_id: int
) -> HIDDeviceInfo | None:
    """Resolve an IORegistry sender ID to Product / VendorID / ProductID."""
    iokit = apis.iokit
    matching = iokit.IORegistryEntryIDMatching(int(sender_id))
    if not matching:
        return None
    service = iokit.IOServiceGetMatchingService(0, matching)
    # IOServiceGetMatchingService consumes the matching dictionary reference.
    if not service:
        return None
    name = ""
    vendor_id: int | None = None
    product_id: int | None = None
    current = int(service)
    for _depth in range(_MAX_PARENT_DEPTH):
        if not name:
            name = _property_string(apis, current, "Product")
        if vendor_id is None:
            vendor_id = _property_number(apis, current, "VendorID")
        if product_id is None:
            product_id = _property_number(apis, current, "ProductID")
        if name and vendor_id is not None and product_id is not None:
            break
        parent = ctypes.c_uint32(0)
        kr = iokit.IORegistryEntryGetParentEntry(
            current, _IO_SERVICE_PLANE, ctypes.byref(parent)
        )
        iokit.IOObjectRelease(current)
        current = int(parent.value) if kr == 0 else 0
        if not current:
            break
    if current:
        iokit.IOObjectRelease(current)
    if not name and vendor_id is None and product_id is None:
        return None
    return HIDDeviceInfo(name=name.strip(), vendor_id=vendor_id, product_id=product_id)


class IOKitEventDeviceResolver:
    """Best-effort NSEvent -> HID device resolver with per-sender-ID caching."""

    def __init__(
        self,
        *,
        sender_id_provider: Callable[[Any], int | None] | None = None,
        device_lookup: Callable[[int], HIDDeviceInfo | None] | None = None,
    ):
        self._sender_id_provider = sender_id_provider
        self._device_lookup = device_lookup
        self._lock = threading.Lock()
        self._cache: dict[int, HIDDeviceInfo | None] = {}
        self._frameworks: _HIDFrameworks | None = None
        self._unavailable = False
        self._warned = False
        self.lookup_count = 0

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def cached(self, sender_id: int) -> tuple[bool, HIDDeviceInfo | None]:
        with self._lock:
            if sender_id in self._cache:
                return True, self._cache[sender_id]
        return False, None

    def _frameworks_or_none(self) -> _HIDFrameworks | None:
        with self._lock:
            if self._frameworks is not None:
                return self._frameworks
            if self._unavailable:
                return None
        try:
            apis = _load_event_frameworks()
        except Exception as e:
            with self._lock:
                self._unavailable = True
                first = not self._warned
                self._warned = True
            if first:
                log.warning(
                    "HID device identification unavailable (%s); input guard device "
                    "exclusions will not match devices",
                    e,
                )
            return None
        with self._lock:
            self._frameworks = apis
            self._unavailable = False
        return apis

    def _default_sender_id(self, event: Any) -> int | None:
        apis = self._frameworks_or_none()
        if apis is None:
            return None
        try:
            cg_event = event.CGEvent() if hasattr(event, "CGEvent") else event
        except Exception:
            cg_event = None
        if cg_event is None:
            return None
        pointer = _cg_event_pointer(cg_event)
        if not pointer:
            return None
        hid_event = apis.cg.CGEventCopyIOHIDEvent(pointer)
        if not hid_event:
            return None
        try:
            sender_id = int(apis.iokit.IOHIDEventGetSenderID(hid_event))
        finally:
            try:
                apis.cf.CFRelease(hid_event)
            except Exception:
                log.debug("could not release IOHIDEvent", exc_info=True)
        return sender_id if sender_id else None

    def _lookup(self, sender_id: int) -> HIDDeviceInfo | None:
        with self._lock:
            self.lookup_count += 1
        if self._device_lookup is not None:
            return self._device_lookup(sender_id)
        apis = self._frameworks_or_none()
        if apis is None:
            return None
        return _lookup_registry_device(apis, sender_id)

    def device_for_event(self, event: Any) -> HIDDeviceInfo | None:
        """Return the HID device behind an NSEvent-like object, or ``None``."""
        try:
            if self._sender_id_provider is not None:
                sender_id = self._sender_id_provider(event)
            else:
                sender_id = self._default_sender_id(event)
            if not sender_id:
                return None
            with self._lock:
                if sender_id in self._cache:
                    return self._cache[sender_id]
            device = self._lookup(int(sender_id))
            with self._lock:
                self._cache[int(sender_id)] = device
            return device
        except Exception:
            log.debug("could not resolve HID device for event", exc_info=True)
            return None

    def device_for_sender_id(self, sender_id: int) -> HIDDeviceInfo | None:
        """Resolve a raw IORegistry sender ID (diagnostics / tests)."""
        try:
            with self._lock:
                if sender_id in self._cache:
                    return self._cache[sender_id]
            device = self._lookup(int(sender_id))
            with self._lock:
                self._cache[int(sender_id)] = device
            return device
        except Exception:
            log.debug("could not resolve HID sender %s", sender_id, exc_info=True)
            return None


def list_hid_devices() -> tuple[HIDDeviceInfo, ...]:
    """List currently connected HID input devices via ``hid.enumerate()``.

    Results are unique by (vendor_id, product_id, name). Internal sensor devices
    (non keyboard/mouse/consumer usage pages) are filtered out for a friendlier
    picker. Failures never raise; an empty list is returned instead.
    """
    try:
        import hid

        raw_entries = hid.enumerate()
    except Exception:
        log.debug("could not enumerate HID devices", exc_info=True)
        return ()
    unique: dict[tuple[int | None, int | None, str], HIDDeviceInfo] = {}
    try:
        entries = list(raw_entries or ())
    except Exception:
        return ()
    for entry in entries:
        try:
            if not isinstance(entry, Mapping):
                continue
            usage_page = entry.get("usage_page")
            if isinstance(usage_page, int) and usage_page not in (1, 12):
                continue
            vid_raw = entry.get("vendor_id")
            pid_raw = entry.get("product_id")
            vid = (
                int(vid_raw)
                if isinstance(vid_raw, int) and not isinstance(vid_raw, bool)
                else None
            )
            pid = (
                int(pid_raw)
                if isinstance(pid_raw, int) and not isinstance(pid_raw, bool)
                else None
            )
            name = str(entry.get("product_string") or "").strip()
            if not name and vid in (None, 0) and pid in (None, 0):
                continue
            info = HIDDeviceInfo(name=name, vendor_id=vid, product_id=pid)
            key = (info.vendor_id, info.product_id, info.name.casefold())
            unique.setdefault(key, info)
        except Exception:
            continue
    return tuple(
        sorted(
            unique.values(),
            key=lambda device: (
                device.name.casefold(),
                device.vendor_id if device.vendor_id is not None else -1,
                device.product_id if device.product_id is not None else -1,
            ),
        )
    )
