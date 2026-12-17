"""Bundled resource/model discovery for standalone Nodi.app builds."""

import sys
from pathlib import Path

import pytest

from nodi import resources, tracker


def test_bundled_model_is_preferred_over_cache(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    model = bundle / "face_landmarker.task"
    model.write_bytes(b"x" * 16)
    monkeypatch.setenv("NODI_RESOURCE_DIR", str(bundle))
    monkeypatch.setattr(tracker, "_MIN_MODEL_BYTES", 8)

    def no_download(_url, timeout=60):  # pragma: no cover - must not be called
        raise AssertionError("download attempted despite bundled model")

    monkeypatch.setattr(tracker.urllib.request, "urlopen", no_download)
    cache_path = tmp_path / "cache" / "face_landmarker.task"
    found = tracker.ensure_model(path=cache_path, url="https://invalid.example/model")
    assert found == model
    assert not cache_path.exists()


def test_model_lookup_checks_models_subdirectory(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "models").mkdir(parents=True)
    model = root / "models" / "face_landmarker.task"
    model.write_bytes(b"y" * 12)
    monkeypatch.setenv("NODI_RESOURCE_DIR", str(root))
    assert resources.bundled_model_path(min_bytes=8) == model


def test_ensure_model_uses_cache_without_download(tmp_path, monkeypatch):
    monkeypatch.delenv("NODI_RESOURCE_DIR", raising=False)
    monkeypatch.setattr(tracker, "_MIN_MODEL_BYTES", 8)
    cache_path = tmp_path / "face_landmarker.task"
    cache_path.write_bytes(b"z" * 16)

    def no_download(_url, timeout=60):  # pragma: no cover - must not be called
        raise AssertionError("download attempted despite cached model")

    monkeypatch.setattr(tracker.urllib.request, "urlopen", no_download)
    assert tracker.ensure_model(path=cache_path, url="https://invalid.example/model") == (
        cache_path
    )


def test_ensure_model_download_failure_is_reported(tmp_path, monkeypatch):
    monkeypatch.delenv("NODI_RESOURCE_DIR", raising=False)
    monkeypatch.setattr(tracker, "_MIN_MODEL_BYTES", 8)

    def failing_urlopen(_url, timeout=60):
        raise OSError("offline")

    monkeypatch.setattr(tracker.urllib.request, "urlopen", failing_urlopen)
    with pytest.raises(tracker.ModelDownloadError) as excinfo:
        tracker.ensure_model(path=tmp_path / "missing.task", url="https://invalid/model")
    assert "offline" in str(excinfo.value)


def test_frozen_app_finds_model_in_contents_resources(tmp_path, monkeypatch):
    resources_dir = tmp_path / "Contents" / "Resources"
    resources_dir.mkdir(parents=True)
    model = resources_dir / "face_landmarker.task"
    model.write_bytes(b"m" * 16)
    monkeypatch.delenv("NODI_RESOURCE_DIR", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Contents" / "MacOS" / "Nodi"))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert resources.bundled_model_path(min_bytes=8) == model


def test_find_resource_in_meipass(tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    icon = tmp_path / "assets" / "menubar-icon.png"
    icon.write_bytes(b"png")
    monkeypatch.delenv("NODI_RESOURCE_DIR", raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert resources.find_resource("assets", "menubar-icon.png") == icon
    assert resources.find_resource("assets", "missing.png") is None
    # Source checkout assets are still reachable as a fallback.
    assert resources.find_resource("assets", "AppIcon.icns") is not None
    assert Path(resources.find_resource("assets", "AppIcon.icns")).is_file()
