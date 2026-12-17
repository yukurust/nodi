"""HID device identity matching, config entry parsing, resolver cache and enumeration."""

import logging
import sys
import types

import pytest

from nodi import input_device
from nodi.input_device import (
    DeviceExclusionError,
    ExcludedDevice,
    HIDDeviceInfo,
    IOKitEventDeviceResolver,
    add_excluded_device,
    excluded_device_detail,
    excluded_device_from_config,
    excluded_device_from_detected,
    excluded_device_title,
    excluded_devices_from_config,
    excluded_devices_summary,
    format_vendor_product_ids,
    hid_device_detail,
    is_device_excluded,
    list_hid_devices,
    normalize_excluded_devices,
    parse_device_id,
    parse_manual_device_exclusion,
    remove_excluded_device,
)

CORNIX_DEVICE = HIDDeviceInfo(name="Cornix", vendor_id=0xE118, product_id=1)
TRACKPAD_DEVICE = HIDDeviceInfo(
    name="Apple Internal Keyboard / Trackpad", vendor_id=1452, product_id=591
)


def test_excluded_device_matching_rules():
    cornix = ExcludedDevice(name="cornix")
    assert cornix.matches(CORNIX_DEVICE) is True  # case-insensitive
    assert cornix.matches(HIDDeviceInfo(name="CORNIX LP")) is True  # partial match
    assert cornix.matches(HIDDeviceInfo(name="Cornix")) is True
    assert cornix.matches(TRACKPAD_DEVICE) is False
    assert cornix.matches(HIDDeviceInfo(name="")) is False
    assert cornix.matches(None) is False

    ids = ExcludedDevice(vendor_id=0xE118, product_id=1)
    assert ids.matches(CORNIX_DEVICE) is True
    assert ids.matches(HIDDeviceInfo(name="Other", vendor_id=0xE118, product_id=2)) is False
    assert ids.matches(HIDDeviceInfo(name="Other", vendor_id=1, product_id=1)) is False
    assert ids.matches(HIDDeviceInfo(name="No IDs")) is False
    assert ExcludedDevice(vendor_id=0xE118).matches(CORNIX_DEVICE) is True
    assert ExcludedDevice(product_id=1).matches(CORNIX_DEVICE) is True

    combined = ExcludedDevice(name="Corn", vendor_id=0xE118, product_id=1)
    assert combined.matches(CORNIX_DEVICE) is True
    assert combined.matches(HIDDeviceInfo(name="Other", vendor_id=0xE118, product_id=1)) is False
    assert combined.matches(HIDDeviceInfo(name="Cornix", vendor_id=1, product_id=1)) is False
    assert combined.matches(HIDDeviceInfo(name="Cornix", vendor_id=0xE118, product_id=2)) is False

    assert is_device_excluded(CORNIX_DEVICE, (ids,)) is True
    assert is_device_excluded(TRACKPAD_DEVICE, (ids,)) is False
    assert is_device_excluded(None, (ExcludedDevice(name="x"),)) is False
    assert is_device_excluded(CORNIX_DEVICE, ()) is False


def test_config_entry_parsing_accepts_objects_strings_and_hex():
    assert excluded_device_from_config("Cornix") == ExcludedDevice(name="Cornix")
    assert excluded_device_from_config({"name": "Cornix"}) == ExcludedDevice(name="Cornix")
    assert excluded_device_from_config(
        {"vendor_id": "0xE118", "product_id": "0x0001"}
    ) == ExcludedDevice(vendor_id=57624, product_id=1)
    assert excluded_device_from_config(
        {"vendor_id": "57624", "product_id": "1"}
    ) == ExcludedDevice(vendor_id=57624, product_id=1)
    assert excluded_device_from_config(
        {"name": " Cornix ", "vendor_id": 57624, "product_id": 1, "extra": "ignored"}
    ) == ExcludedDevice(name="Cornix", vendor_id=57624, product_id=1)
    assert excluded_device_from_config({"vendor_id": 5960}) == ExcludedDevice(vendor_id=5960)

    assert parse_device_id(None, label="vendor_id") is None
    assert parse_device_id("", label="vendor_id") is None
    assert parse_device_id(0xE118, label="vendor_id") == 57624
    assert parse_device_id("0xe118", label="vendor_id") == 57624
    assert parse_device_id("5960", label="vendor_id") == 5960
    assert parse_device_id("0", label="vendor_id") == 0
    assert parse_device_id(0xFFFF, label="vendor_id") == 0xFFFF

    parsed = excluded_devices_from_config(
        ["Cornix", {"name": "Trackpad", "vendor_id": "0x05AC"}, "cornix"]
    )
    assert parsed == (
        ExcludedDevice(name="Cornix"),
        ExcludedDevice(name="Trackpad", vendor_id=1452),
    )
    assert excluded_devices_from_config(None) == ()
    assert excluded_devices_from_config([]) == ()


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        123,
        [],
        {},
        {"name": ""},
        {"name": 5},
        {"vendor_id": "0xZZ"},
        {"vendor_id": 1.5},
        {"vendor_id": True},
        {"product_id": -1},
        {"product_id": 0x10000},
        {"name": "x", "product_id": False},
    ],
)
def test_invalid_exclusion_entries_raise_device_exclusion_error(bad):
    with pytest.raises(DeviceExclusionError):
        excluded_device_from_config(bad)


def test_invalid_excluded_devices_container_raises():
    with pytest.raises(DeviceExclusionError, match="excluded_devices"):
        excluded_devices_from_config("Cornix")
    with pytest.raises(DeviceExclusionError, match=r"excluded_devices\[1\]"):
        excluded_devices_from_config(["Cornix", {"vendor_id": "bad"}])


def test_manual_entry_parsing_and_validation():
    assert parse_manual_device_exclusion("Cornix", "", "") == ExcludedDevice(name="Cornix")
    assert parse_manual_device_exclusion(
        "", "0xE118", "0x0001"
    ) == ExcludedDevice(vendor_id=57624, product_id=1)
    assert parse_manual_device_exclusion(
        " Cornix ", "57624", "1"
    ) == ExcludedDevice(name="Cornix", vendor_id=57624, product_id=1)
    with pytest.raises(DeviceExclusionError, match="少なくとも 1 つ"):
        parse_manual_device_exclusion("", "", "")
    with pytest.raises(DeviceExclusionError, match="VendorID"):
        parse_manual_device_exclusion("Cornix", "0xZZ", "")
    with pytest.raises(DeviceExclusionError, match="ProductID"):
        parse_manual_device_exclusion("Cornix", "", "99999")


def test_dedupe_add_remove_normalization_and_detected_rules():
    assert normalize_excluded_devices(
        (
            ExcludedDevice(name=" Cornix "),
            ExcludedDevice(name="cornix"),
            ExcludedDevice(name=""),
            ExcludedDevice(vendor_id=57624, product_id=1),
            ExcludedDevice(vendor_id=57624, product_id=1),
        )
    ) == (
        ExcludedDevice(name="Cornix"),
        ExcludedDevice(vendor_id=57624, product_id=1),
    )
    added = add_excluded_device((), ExcludedDevice(name="Cornix"))
    assert added == (ExcludedDevice(name="Cornix"),)
    assert add_excluded_device(added, ExcludedDevice(name="CORNIX")) == added
    both = add_excluded_device(added, ExcludedDevice(vendor_id=57624, product_id=1))
    assert len(both) == 2
    assert remove_excluded_device(both, 0) == (ExcludedDevice(vendor_id=57624, product_id=1),)
    assert remove_excluded_device(both, 9) == both

    assert excluded_device_from_detected(CORNIX_DEVICE) == ExcludedDevice(
        name="Cornix", vendor_id=57624, product_id=1
    )
    # hidapi reports 0/0 for some built-in devices: fall back to name-only matching.
    assert excluded_device_from_detected(
        HIDDeviceInfo(name="Apple Internal Keyboard / Trackpad", vendor_id=0, product_id=0)
    ) == ExcludedDevice(name="Apple Internal Keyboard / Trackpad")
    assert excluded_device_from_detected(
        HIDDeviceInfo(name="Backlight", vendor_id=1452, product_id=0)
    ) == ExcludedDevice(name="Backlight", vendor_id=1452)
    with pytest.raises(DeviceExclusionError):
        excluded_device_from_detected(HIDDeviceInfo(name="", vendor_id=0, product_id=0))


def test_display_formatting_helpers():
    ids = format_vendor_product_ids(0xE118, 1)
    assert "0xE118" in ids and "57624" in ids and "0x0001" in ids
    assert format_vendor_product_ids(None, None) == "ID 指定なし"
    assert excluded_device_title(ExcludedDevice(name="Cornix")) == "Cornix"
    assert "0xE118" in excluded_device_title(
        ExcludedDevice(name="", vendor_id=0xE118, product_id=1)
    )
    assert "部分一致" in excluded_device_detail(ExcludedDevice(name="Cornix"))
    assert "0x0001" in excluded_device_detail(
        ExcludedDevice(name="Cornix", vendor_id=0xE118, product_id=1)
    )
    assert "ID 未取得" in hid_device_detail(
        HIDDeviceInfo(name="Built-in", vendor_id=0, product_id=0)
    )
    assert excluded_devices_summary((ExcludedDevice(name="A"),)) == "A"
    summary = excluded_devices_summary(
        (
            ExcludedDevice(name="A"),
            ExcludedDevice(name="B"),
            ExcludedDevice(name="C"),
        )
    )
    assert "ほか 1 件" in summary


def test_resolver_caches_per_sender_and_handles_unknown_or_failures():
    lookup_calls = []

    def lookup(sender_id):
        lookup_calls.append(sender_id)
        return CORNIX_DEVICE if sender_id == 42 else None

    def sender_for(event):
        return getattr(event, "sender", None)

    resolver = IOKitEventDeviceResolver(
        sender_id_provider=sender_for, device_lookup=lookup
    )
    e1 = types.SimpleNamespace(sender=42)
    e2 = types.SimpleNamespace(sender=42)
    assert resolver.device_for_event(e1) == CORNIX_DEVICE
    assert resolver.device_for_event(e2) == CORNIX_DEVICE
    assert lookup_calls == [42]
    assert resolver.lookup_count == 1
    assert resolver.cached(42) == (True, CORNIX_DEVICE)

    unknown = types.SimpleNamespace(sender=99)
    assert resolver.device_for_event(unknown) is None
    assert resolver.device_for_event(unknown) is None
    assert lookup_calls == [42, 99]
    assert resolver.lookup_count == 2
    # No sender (synthetic event without HID backing) is not cached and not looked up.
    assert resolver.device_for_event(types.SimpleNamespace(sender=None)) is None
    assert resolver.lookup_count == 2

    assert resolver.device_for_sender_id(42) == CORNIX_DEVICE
    assert resolver.lookup_count == 2
    resolver.clear_cache()
    assert resolver.device_for_event(e1) == CORNIX_DEVICE
    assert resolver.lookup_count == 3


def test_resolver_swallows_provider_and_lookup_exceptions():
    def boom_provider(_event):
        raise RuntimeError("provider failed")

    resolver = IOKitEventDeviceResolver(
        sender_id_provider=boom_provider, device_lookup=lambda _sid: CORNIX_DEVICE
    )
    assert resolver.device_for_event(object()) is None

    def boom_lookup(_sid):
        raise RuntimeError("lookup failed")

    resolver2 = IOKitEventDeviceResolver(
        sender_id_provider=lambda _event: 7, device_lookup=boom_lookup
    )
    assert resolver2.device_for_event(object()) is None
    resolver2.clear_cache()
    assert resolver2.device_for_sender_id(7) is None


def test_resolver_warns_once_when_private_apis_are_unavailable(monkeypatch, caplog):
    def unavailable():
        raise RuntimeError("symbols missing")

    monkeypatch.setattr(input_device, "_load_event_frameworks", unavailable)
    resolver = IOKitEventDeviceResolver()
    with caplog.at_level(logging.WARNING, logger="nodi.input_device"):
        assert resolver.device_for_event(object()) is None
        assert resolver.device_for_event(object()) is None
    warnings = [
        record
        for record in caplog.records
        if "HID device identification unavailable" in record.message
    ]
    assert len(warnings) == 1


def test_list_hid_devices_filters_dedupes_and_survives_errors(monkeypatch):
    fake = types.ModuleType("hid")
    fake.enumerate = lambda: [
        {
            "vendor_id": 57624,
            "product_id": 1,
            "product_string": "Cornix",
            "usage_page": 1,
        },
        {
            "vendor_id": 57624,
            "product_id": 1,
            "product_string": "Cornix",
            "usage_page": 12,
        },
        {
            "vendor_id": 0,
            "product_id": 0,
            "product_string": "Apple Internal Keyboard / Trackpad",
            "usage_page": 1,
        },
        {
            "vendor_id": 1452,
            "product_id": 33028,
            "product_string": "als",
            "usage_page": 65280,  # sensor, filtered out
        },
        "bad-entry",
        {"vendor_id": "x", "product_id": None, "product_string": "Weird"},
    ]
    monkeypatch.setitem(sys.modules, "hid", fake)
    devices = list_hid_devices()
    assert devices == (
        HIDDeviceInfo(
            name="Apple Internal Keyboard / Trackpad", vendor_id=0, product_id=0
        ),
        HIDDeviceInfo(name="Cornix", vendor_id=57624, product_id=1),
        HIDDeviceInfo(name="Weird", vendor_id=None, product_id=None),
    )
    assert len({(d.vendor_id, d.product_id, d.name.casefold()) for d in devices}) == len(
        devices
    )

    fake.enumerate = lambda: (_ for _ in ()).throw(RuntimeError("hid unavailable"))
    assert list_hid_devices() == ()
    monkeypatch.delitem(sys.modules, "hid", raising=False)
    # Missing/broken hid must not raise either.
    assert isinstance(list_hid_devices(), tuple)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only private CoreGraphics/IOKit")
def test_actual_resolver_never_crashes_on_synthetic_or_unknown_events():
    import Quartz

    resolver = IOKitEventDeviceResolver()
    event = Quartz.CGEventCreateMouseEvent(
        None, Quartz.kCGEventMouseMoved, (10.0, 10.0), 0
    )
    # Synthetic events have no underlying HID event: treated as unknown (no exclusion).
    assert resolver.device_for_event(event) is None
    assert resolver.device_for_sender_id(0) is None
    assert resolver.device_for_sender_id(1) is None

    class BrokenEvent:
        def CGEvent(self):
            raise RuntimeError("no CGEvent")

    assert resolver.device_for_event(BrokenEvent()) is None
    # Loading the frameworks and registry lookup must work or degrade to None safely.
    frameworks = input_device._load_event_frameworks()
    result = input_device._lookup_registry_device(frameworks, 1)
    assert result is None or isinstance(result, HIDDeviceInfo)
