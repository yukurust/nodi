"""Locate bundled resources, assets and models in dev checkouts and in Nodi.app."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_MODEL_FILENAME = "face_landmarker.task"


def resource_roots() -> list[Path]:
    """Directories that may contain ``assets/`` or a bundled face model, in priority order."""
    roots: list[Path] = []
    env_dir = os.environ.get("NODI_RESOURCE_DIR")
    if env_dir:
        roots.append(Path(env_dir))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        # PyInstaller .app: Contents/MacOS/Nodi -> Contents/Resources
        roots.append(Path(sys.executable).resolve().parent.parent / "Resources")
    # Source checkout: nodi/src/nodi/resources.py -> nodi/
    roots.append(Path(__file__).resolve().parents[2])
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def find_resource(*parts: str) -> Path | None:
    """Return the first existing file matching ``parts`` below the resource roots."""
    for root in resource_roots():
        candidate = root.joinpath(*parts)
        if candidate.is_file():
            return candidate
    return None


def bundled_model_path(min_bytes: int = 1) -> Path | None:
    """Return a model shipped inside the app bundle (or resource dir), if present."""
    for root in resource_roots():
        for parts in (
            (_MODEL_FILENAME,),
            ("models", _MODEL_FILENAME),
            ("assets", "models", _MODEL_FILENAME),
            ("Resources", _MODEL_FILENAME),
        ):
            candidate = root.joinpath(*parts)
            try:
                if candidate.is_file() and candidate.stat().st_size >= min_bytes:
                    return candidate
            except OSError:
                continue
    return None
