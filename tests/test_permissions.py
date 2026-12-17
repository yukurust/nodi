"""Permission status queries and System Settings deep links (headless)."""

import sys
import types

import pytest

from nodi import permissions
from nodi.permissions import (
    PRIVACY_SETTINGS_URLS,
    PermissionSnapshot,
    open_privacy_settings,
    privacy_settings_url,
    query_permissions,
)


def test_query_permissions_aggregates_helpers(monkeypatch):
    monkeypatch.setattr(permissions, "_camera_status", lambda: "authorized")
    monkeypatch.setattr(permissions, "_accessibility_status", lambda: True)
    monkeypatch.setattr(permissions, "_input_monitoring_status", lambda: False)
    snap = query_permissions()
    assert snap == PermissionSnapshot(
        camera="authorized", accessibility=True, input_monitoring=False
    )


def test_status_helpers_handle_missing_frameworks(monkeypatch):
    monkeypatch.setitem(sys.modules, "AVFoundation", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "ApplicationServices", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "Quartz", types.SimpleNamespace())
    assert permissions._camera_status() == "unknown"
    assert permissions._accessibility_status() is None
    assert permissions._input_monitoring_status() is None


def test_status_helpers_map_framework_values(monkeypatch):
    class FakeDevice:
        @staticmethod
        def authorizationStatusForMediaType_(_media):
            return 3

    fake_av = types.SimpleNamespace(
        AVCaptureDevice=FakeDevice, AVMediaTypeVideo="vide"
    )
    monkeypatch.setitem(sys.modules, "AVFoundation", fake_av)
    assert permissions._camera_status() == "authorized"

    class FakeDeviceDenied:
        @staticmethod
        def authorizationStatusForMediaType_(_media):
            return 2

    fake_av2 = types.SimpleNamespace(
        AVCaptureDevice=FakeDeviceDenied, AVMediaTypeVideo="vide"
    )
    monkeypatch.setitem(sys.modules, "AVFoundation", fake_av2)
    assert permissions._camera_status() == "denied"

    fake_services = types.SimpleNamespace(
        AXIsProcessTrusted=lambda: 1, CGPreflightListenEventAccess=lambda: 0
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_services)
    monkeypatch.setitem(sys.modules, "Quartz", types.SimpleNamespace())
    assert permissions._accessibility_status() is True
    assert permissions._input_monitoring_status() is False


def test_privacy_urls_and_open_settings():
    assert set(PRIVACY_SETTINGS_URLS) == {
        "camera",
        "accessibility",
        "input_monitoring",
    }
    for key, url in PRIVACY_SETTINGS_URLS.items():
        assert privacy_settings_url(key) == url
        assert url.startswith("x-apple.systempreferences:")
    assert privacy_settings_url("nope") is None
    assert open_privacy_settings("nope") is False

    calls = []
    fake_process = object()
    assert open_privacy_settings(
        "camera", opener=lambda argv: calls.append(argv) or fake_process
    )
    assert calls == [["open", PRIVACY_SETTINGS_URLS["camera"]]]


@pytest.mark.parametrize("key", ["camera", "accessibility", "input_monitoring"])
def test_open_privacy_settings_uses_expected_url(key):
    calls = []
    assert open_privacy_settings(key, opener=calls.append)
    assert calls == [["open", PRIVACY_SETTINGS_URLS[key]]]


def test_open_privacy_settings_swallows_launch_errors():
    def boom(_argv):
        raise OSError("no open")

    assert open_privacy_settings("camera", opener=boom) is False
