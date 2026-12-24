"""Config file (~/.config/nodi/config.json): load, validate, save."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .ambient_light import (
    DEFAULT_MIN_LUX,
    DEFAULT_POLL_MS,
    DEFAULT_RESUME_LUX,
    AmbientLightSettings,
)
from .cornix import (
    DEFAULT_CORNIX_HOLD_MS,
    DEFAULT_CORNIX_POLL_MS,
    DEFAULT_FINE_KEYS,
    MAX_MATRIX_COLS,
    MAX_MATRIX_ROWS,
    CornixCell,
    CornixSettings,
)
from .hotkey import (
    FINE_MODE_HOTKEY_LABEL,
    HOTKEY_ACTION_IDS,
    HOTKEY_ACTIONS,
    LEGACY_HOTKEY_KEYS,
    MAGNET_TOGGLE_HOTKEY_LABEL,
    PAUSE_HOTKEY_LABEL,
    RECENTER_HOTKEY_LABEL,
    SIMPLE_CALIBRATE_HOTKEY_LABEL,
    HotkeyBinding,
    HotkeyBindings,
    HotkeyError,
    parse_hotkey,
)
from .input_device import (
    DeviceExclusionError,
    ExcludedDevice,
    excluded_device_from_config,
    excluded_devices_from_config,
    exclusion_key,
    normalize_excluded_devices,
)
from .input_guard import DEFAULT_TIMEOUT_MS as DEFAULT_INPUT_GUARD_TIMEOUT_MS
from .input_guard import InputGuardSettings
from .magnet import (
    DEFAULT_MAGNET_MAX_SPEED_PX_PER_S,
    DEFAULT_MAGNET_POLL_MS,
    DEFAULT_MAGNET_RADIUS_PX,
    DEFAULT_MAGNET_RELEASE_FACTOR,
    DEFAULT_MAGNET_STRENGTH,
    MagnetSettings,
)
from .mapping import (
    DEFAULT_PITCH_HALF_RANGE,
    DEFAULT_YAW_HALF_RANGE,
    MIN_HALF_RANGE,
    Calibration,
)

MagnetConfig = MagnetSettings
CornixConfig = CornixSettings
AmbientLightConfig = AmbientLightSettings
InputGuardConfig = InputGuardSettings

log = logging.getLogger(__name__)

CONFIG_PATH = Path.home() / ".config" / "nodi" / "config.json"

# Defaults for the One Euro filter. The filter runs on normalized screen coordinates
# (1.0 = one full screen width/height), so beta is "extra Hz per screen-width/second".
DEFAULT_MIN_CUTOFF = 0.4
DEFAULT_BETA = 3.0
DEFAULT_FINE_MODE_GAIN = 0.4


class ConfigError(ValueError):
    """The config file (or an override) contains something unusable."""


@dataclass(frozen=True)
class OneEuroConfig:
    min_cutoff: float = DEFAULT_MIN_CUTOFF
    beta: float = DEFAULT_BETA


@dataclass(frozen=True)
class FineModeConfig:
    """Hold-to-slow fine adjustment: scale head movement around the press-time anchor."""

    enabled: bool = True
    gain: float = DEFAULT_FINE_MODE_GAIN


@dataclass(frozen=True)
class ClickTriggerConfig:
    """Use mouse button clicks as shortcut triggers (off by default; Vial may bind clicks)."""

    enabled: bool = False


@dataclass(frozen=True)
class ClickOutputConfig:
    """Allow shortcut commands to synthesize left/right/middle clicks at the cursor."""

    enabled: bool = True


@dataclass(frozen=True)
class HotkeyConfig:
    # The five original fields keep their names so existing code and tests keep working.
    # New actions use their own fields; the one-shot ``pause`` command is ``pause_once``
    # because the legacy ``pause`` attribute means the pause/resume toggle action.
    pause: str = PAUSE_HOTKEY_LABEL
    recenter: str = RECENTER_HOTKEY_LABEL
    simple_calibrate: str = SIMPLE_CALIBRATE_HOTKEY_LABEL
    magnet_toggle: str = MAGNET_TOGGLE_HOTKEY_LABEL
    fine_mode: str = FINE_MODE_HOTKEY_LABEL
    calibrate: str = ""
    pause_once: str = ""
    resume: str = ""
    magnet_on: str = ""
    magnet_off: str = ""
    guard_on: str = ""
    guard_off: str = ""
    toggle_guard: str = ""
    fine_on: str = ""
    fine_off: str = ""
    toggle_fine: str = ""
    left_click: str = ""
    right_click: str = ""
    middle_click: str = ""
    toggle_drag: str = ""
    warnings: tuple[str, ...] = field(default=(), compare=False, repr=False)

    def to_action_specs(self) -> dict[str, str]:
        return {
            action_id: getattr(self, _HOTKEY_FIELD_BY_ACTION[action_id])
            for action_id in HOTKEY_ACTION_IDS
        }

    def to_dict(self) -> dict[str, Any]:
        return {"bindings": self.to_action_specs()}

    @classmethod
    def from_action_specs(cls, specs: Mapping[str, str]) -> HotkeyConfig:
        """Validate and normalize all action specs; missing actions take their defaults."""
        unknown = sorted(set(specs) - set(HOTKEY_ACTION_IDS))
        if unknown:
            raise ConfigError(f"unknown hotkey action: {unknown[0]!r}")
        values: dict[str, str] = {}
        seen: dict[tuple[int, int], str] = {}
        for action in HOTKEY_ACTIONS:
            default_spec = action.default.label if action.default is not None else ""
            spec = specs.get(action.action_id, default_spec)
            if spec is None:
                spec = ""
            if not isinstance(spec, str):
                raise ConfigError(
                    f"hotkeys.{action.action_id}: must be a string or null, got {spec!r}"
                )
            try:
                binding = parse_hotkey(spec)
            except HotkeyError as e:
                raise ConfigError(f"hotkeys.{action.action_id}: {e}") from e
            if binding is None:
                values[action.action_id] = ""
                continue
            signature = binding.signature
            if signature in seen:
                raise ConfigError(
                    f"hotkeys.{action.action_id} ({binding.label}) conflicts with "
                    f"{seen[signature]}"
                )
            seen[signature] = action.action_id
            values[action.action_id] = binding.label
        return cls(
            **{
                _HOTKEY_FIELD_BY_ACTION[action_id]: values[action_id]
                for action_id in HOTKEY_ACTION_IDS
            }
        )

    def spec_for(self, action_id: str) -> str:
        if action_id not in _HOTKEY_FIELD_BY_ACTION:
            raise KeyError(action_id)
        return str(getattr(self, _HOTKEY_FIELD_BY_ACTION[action_id]))

    @property
    def toggle_pause(self) -> str:
        return self.pause

    @property
    def toggle_magnet(self) -> str:
        return self.magnet_toggle

    def bindings(self) -> HotkeyBindings:
        values: dict[str, HotkeyBinding | None] = {}
        for action in HOTKEY_ACTIONS:
            spec = getattr(self, _HOTKEY_FIELD_BY_ACTION[action.action_id])
            try:
                binding = parse_hotkey(spec)
            except HotkeyError:
                binding = action.default
            values[action.action_id] = binding
        return HotkeyBindings(bindings=values)


_HOTKEY_FIELD_BY_ACTION: dict[str, str] = {
    "toggle-pause": "pause",
    "simple-calibrate": "simple_calibrate",
    "recenter": "recenter",
    "calibrate": "calibrate",
    "toggle-magnet": "magnet_toggle",
    "toggle-guard": "toggle_guard",
    "fine-mode": "fine_mode",
    "pause": "pause_once",
    "resume": "resume",
    "magnet-on": "magnet_on",
    "magnet-off": "magnet_off",
    "guard-on": "guard_on",
    "guard-off": "guard_off",
    "fine-on": "fine_on",
    "fine-off": "fine_off",
    "toggle-fine": "toggle_fine",
    "left-click": "left_click",
    "right-click": "right_click",
    "middle-click": "middle_click",
    "toggle-drag": "toggle_drag",
}


@dataclass(frozen=True)
class Config:
    camera_index: int = 0
    gain_x: float = 0.75
    gain_y: float = 0.75
    curve: float = 1.0
    one_euro: OneEuroConfig = field(default_factory=OneEuroConfig)
    calibration: Calibration = field(default_factory=Calibration)
    yaw_half_range: float = DEFAULT_YAW_HALF_RANGE
    pitch_half_range: float = DEFAULT_PITCH_HALF_RANGE
    magnet: MagnetConfig = field(default_factory=MagnetConfig)
    cornix: CornixConfig = field(default_factory=CornixConfig)
    ambient_light: AmbientLightConfig = field(default_factory=AmbientLightConfig)
    fine_mode: FineModeConfig = field(default_factory=FineModeConfig)
    input_guard: InputGuardConfig = field(default_factory=InputGuardConfig)
    hotkeys: HotkeyConfig = field(default_factory=HotkeyConfig)
    click_triggers: ClickTriggerConfig = field(default_factory=ClickTriggerConfig)
    click_output: ClickOutputConfig = field(default_factory=ClickOutputConfig)
    # Speak the calibration prompts ("left", "right", ...) with macOS `say`.
    voice_prompts: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_index": self.camera_index,
            "gain_x": self.gain_x,
            "gain_y": self.gain_y,
            "curve": self.curve,
            "one_euro": {
                "min_cutoff": self.one_euro.min_cutoff,
                "beta": self.one_euro.beta,
            },
            "calibration": self.calibration.as_dict(),
            "yaw_half_range": self.yaw_half_range,
            "pitch_half_range": self.pitch_half_range,
            "magnet": {
                "enabled": self.magnet.enabled,
                "strength": self.magnet.strength,
                "radius_px": self.magnet.radius_px,
                "release_factor": self.magnet.release_factor,
                "poll_ms": self.magnet.poll_ms,
                "require_slow": self.magnet.require_slow,
                "max_speed_px_per_s": self.magnet.max_speed_px_per_s,
            },
            "cornix": {
                "enabled": self.cornix.enabled,
                "poll_ms": self.cornix.poll_ms,
                "hold_ms": self.cornix.hold_ms,
                "fine_keys": [
                    {"row": cell.row, "col": cell.col} for cell in self.cornix.fine_keys
                ],
            },
            "ambient_light": {
                "enabled": self.ambient_light.enabled,
                "min_lux": self.ambient_light.min_lux,
                "resume_lux": self.ambient_light.resume_lux,
                "poll_ms": self.ambient_light.poll_ms,
            },
            "fine_mode": {
                "enabled": self.fine_mode.enabled,
                "gain": self.fine_mode.gain,
            },
            "input_guard": {
                "enabled": self.input_guard.enabled,
                "external_drag": self.input_guard.external_drag,
                "timeout_ms": self.input_guard.timeout_ms,
                "excluded_devices": [
                    device.to_config_entry()
                    for device in self.input_guard.excluded_devices
                ],
            },
            "hotkeys": self.hotkeys.to_dict(),
            "click_triggers": {"enabled": self.click_triggers.enabled},
            "click_output": {"enabled": self.click_output.enabled},
            "voice_prompts": self.voice_prompts,
        }


def _number(data: dict[str, Any], key: str, default: float, *, positive: bool = False) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"{key!r} must be a number, got {value!r}")
    if positive and value <= 0:
        raise ConfigError(f"{key!r} must be > 0, got {value!r}")
    return float(value)


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    section = data.get(key, {})
    if not isinstance(section, dict):
        raise ConfigError(f"{key!r} must be an object")
    return section


def _hotkeys_from_dict(data: dict[str, Any]) -> HotkeyConfig:
    """Parse ``hotkeys`` resiliently: invalid values warn and fall back instead of crashing.

    The canonical format is ``{"hotkeys": {"bindings": {action_id: shortcut}}}``. Flat action
    IDs directly under ``hotkeys`` are also accepted, and the original flat keys (``pause``,
    ``recenter``, ``simple_calibrate``, ``magnet_toggle``, ``fine_mode``) are read for
    backwards compatibility. Explicit bindings win over untouched defaults on collisions.
    """
    if "hotkeys" not in data or data["hotkeys"] is None:
        return HotkeyConfig()
    raw = data["hotkeys"]
    if not isinstance(raw, dict):
        msg = f"'hotkeys' must be an object, got {type(raw).__name__}; using defaults"
        log.warning("hotkey config: %s", msg)
        return HotkeyConfig(warnings=(msg,))

    warnings: list[str] = []

    nested = raw.get("bindings")
    nested_entries: dict[str, Any] = {}
    if nested is not None:
        if isinstance(nested, dict):
            nested_entries = dict(nested)
            for unknown in sorted(set(nested_entries) - set(HOTKEY_ACTION_IDS)):
                msg = f"hotkeys.bindings.{unknown}: unknown hotkey action (ignored)"
                log.warning("hotkey config: %s", msg)
                warnings.append(msg)
        else:
            msg = (
                f"'hotkeys.bindings' must be an object, got {type(nested).__name__}; "
                "ignored"
            )
            log.warning("hotkey config: %s", msg)
            warnings.append(msg)

    known_section_keys = set(LEGACY_HOTKEY_KEYS) | set(HOTKEY_ACTION_IDS) | {"bindings"}
    for unknown in sorted(set(raw) - known_section_keys):
        msg = f"hotkeys.{unknown}: unknown hotkey action (ignored)"
        log.warning("hotkey config: %s", msg)
        warnings.append(msg)

    # Flat action IDs are accepted as well, except names that are legacy aliases
    # (notably "pause", which in the old format means the pause/resume toggle).
    flat_entries = {
        key: value
        for key, value in raw.items()
        if key in HOTKEY_ACTION_IDS and key not in LEGACY_HOTKEY_KEYS
    }
    legacy_entries = {
        action_id: raw[legacy_name]
        for legacy_name, action_id in LEGACY_HOTKEY_KEYS.items()
        if legacy_name in raw
    }
    explicit_raw: dict[str, Any] = {}
    explicit_raw.update(legacy_entries)
    explicit_raw.update(flat_entries)
    explicit_raw.update(nested_entries)

    parsed: dict[str, tuple[HotkeyBinding | None, bool]] = {}
    for action in HOTKEY_ACTIONS:
        action_id = action.action_id
        default_binding = action.default
        if action_id not in explicit_raw:
            parsed[action_id] = (default_binding, False)
            continue
        val = explicit_raw[action_id]
        try:
            binding = parse_hotkey(val)
            parsed[action_id] = (binding, True)
        except HotkeyError as e:
            if default_binding is not None:
                msg = f"hotkeys.{action_id}: {e}; using default {default_binding.label}"
            else:
                msg = f"hotkeys.{action_id}: {e}; leaving unassigned"
            log.warning("hotkey config: %s", msg)
            warnings.append(msg)
            parsed[action_id] = (default_binding, False)

    # Check collisions: explicit user bindings take priority over untouched defaults.
    used: dict[tuple[int, int, int], str] = {}
    resolved: dict[str, str] = {}
    order = [action.action_id for action in HOTKEY_ACTIONS if parsed[action.action_id][1]]
    order += [action.action_id for action in HOTKEY_ACTIONS if not parsed[action.action_id][1]]
    for action_id in order:
        binding, _explicit = parsed[action_id]
        if binding is None:
            resolved[action_id] = ""
            continue
        sig = binding.signature
        if sig in used:
            other = used[sig]
            msg = (
                f"hotkeys.{action_id} ({binding.label}) conflicts with {other}; "
                f"disabled {action_id} hotkey"
            )
            log.warning("hotkey config: %s", msg)
            warnings.append(msg)
            resolved[action_id] = ""
        else:
            used[sig] = action_id
            resolved[action_id] = binding.label

    return HotkeyConfig(
        **{
            _HOTKEY_FIELD_BY_ACTION[action_id]: resolved[action_id]
            for action_id in HOTKEY_ACTION_IDS
        },
        warnings=tuple(warnings),
    )


def _magnet_from_dict(data: dict[str, Any]) -> MagnetConfig:
    raw = _section(data, "magnet")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"'magnet.enabled' must be true or false, got {enabled!r}")
    require_slow = raw.get("require_slow", True)
    if not isinstance(require_slow, bool):
        raise ConfigError(f"'magnet.require_slow' must be true or false, got {require_slow!r}")
    strength = _number(raw, "strength", DEFAULT_MAGNET_STRENGTH)
    if not 0.0 <= strength <= 1.0:
        raise ConfigError(f"'magnet.strength' must be between 0.0 and 1.0, got {strength!r}")
    radius_px = _number(raw, "radius_px", DEFAULT_MAGNET_RADIUS_PX, positive=True)
    release_factor = _number(raw, "release_factor", DEFAULT_MAGNET_RELEASE_FACTOR)
    if release_factor < 1.0:
        raise ConfigError(f"'release_factor' must be >= 1.0, got {release_factor!r}")
    poll_ms = _number(raw, "poll_ms", DEFAULT_MAGNET_POLL_MS, positive=True)
    max_speed = _number(raw, "max_speed_px_per_s", DEFAULT_MAGNET_MAX_SPEED_PX_PER_S, positive=True)
    return MagnetConfig(
        enabled=enabled,
        strength=strength,
        radius_px=radius_px,
        release_factor=release_factor,
        poll_ms=poll_ms,
        require_slow=require_slow,
        max_speed_px_per_s=max_speed,
    )


def _ambient_light_from_dict(data: dict[str, Any]) -> AmbientLightConfig:
    raw = _section(data, "ambient_light")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"'ambient_light.enabled' must be true or false, got {enabled!r}")
    min_lux = _number(raw, "min_lux", DEFAULT_MIN_LUX)
    if min_lux < 0.0:
        raise ConfigError(f"'ambient_light.min_lux' must be >= 0, got {min_lux!r}")
    resume_lux = _number(raw, "resume_lux", DEFAULT_RESUME_LUX)
    if resume_lux < min_lux:
        raise ConfigError(
            f"'ambient_light.resume_lux' must be >= min_lux ({min_lux!r}), got {resume_lux!r}"
        )
    poll_ms = _number(raw, "poll_ms", DEFAULT_POLL_MS, positive=True)
    return AmbientLightConfig(
        enabled=enabled,
        min_lux=min_lux,
        resume_lux=resume_lux,
        poll_ms=poll_ms,
    )


def _fine_mode_from_dict(data: dict[str, Any]) -> FineModeConfig:
    raw = _section(data, "fine_mode")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"'fine_mode.enabled' must be true or false, got {enabled!r}")
    gain = _number(raw, "gain", DEFAULT_FINE_MODE_GAIN, positive=True)
    return FineModeConfig(enabled=enabled, gain=gain)


def _bool_section_enabled(data: dict[str, Any], section: str, default: bool) -> bool:
    raw = _section(data, section)
    enabled = raw.get("enabled", default)
    if not isinstance(enabled, bool):
        raise ConfigError(f"'{section}.enabled' must be true or false, got {enabled!r}")
    return enabled


def _click_triggers_from_dict(data: dict[str, Any]) -> ClickTriggerConfig:
    return ClickTriggerConfig(enabled=_bool_section_enabled(data, "click_triggers", False))


def _click_output_from_dict(data: dict[str, Any]) -> ClickOutputConfig:
    return ClickOutputConfig(enabled=_bool_section_enabled(data, "click_output", True))


def _input_guard_from_dict(data: dict[str, Any]) -> InputGuardConfig:
    raw = _section(data, "input_guard")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"'input_guard.enabled' must be true or false, got {enabled!r}")
    external_drag = raw.get("external_drag", False)
    if not isinstance(external_drag, bool):
        raise ConfigError("'input_guard.external_drag' must be true or false")
    timeout_raw = raw.get("timeout_ms", DEFAULT_INPUT_GUARD_TIMEOUT_MS)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, (int, float))
        or not math.isfinite(timeout_raw)
    ):
        raise ConfigError(
            f"'input_guard.timeout_ms' must be a number, got {timeout_raw!r}"
        )
    if timeout_raw <= 0:
        raise ConfigError(
            f"'input_guard.timeout_ms' must be > 0, got {timeout_raw!r}"
        )
    try:
        excluded_devices = excluded_devices_from_config(raw.get("excluded_devices", []))
    except DeviceExclusionError as e:
        raise ConfigError(f"'input_guard.excluded_devices': {e}") from e
    return InputGuardConfig(
        enabled=enabled,
        timeout_ms=float(timeout_raw),
        excluded_devices=excluded_devices,
        external_drag=external_drag,
    )


def _cornix_cell_from_dict(entry: Any, index: int) -> CornixCell:
    if not isinstance(entry, dict):
        raise ConfigError(f"'cornix.fine_keys[{index}]' must be an object, got {entry!r}")
    row = entry.get("row")
    col = entry.get("col")
    if isinstance(row, bool) or not isinstance(row, int):
        raise ConfigError(f"'cornix.fine_keys[{index}].row' must be an integer, got {row!r}")
    if isinstance(col, bool) or not isinstance(col, int):
        raise ConfigError(f"'cornix.fine_keys[{index}].col' must be an integer, got {col!r}")
    if not 0 <= row < MAX_MATRIX_ROWS:
        raise ConfigError(
            f"'cornix.fine_keys[{index}].row' must be between 0 and {MAX_MATRIX_ROWS - 1}, "
            f"got {row!r}"
        )
    if not 0 <= col < MAX_MATRIX_COLS:
        raise ConfigError(
            f"'cornix.fine_keys[{index}].col' must be between 0 and {MAX_MATRIX_COLS - 1}, "
            f"got {col!r}"
        )
    return CornixCell(row=row, col=col)


def _cornix_from_dict(data: dict[str, Any]) -> CornixConfig:
    raw = _section(data, "cornix")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"'cornix.enabled' must be true or false, got {enabled!r}")
    poll_ms = _number(raw, "poll_ms", DEFAULT_CORNIX_POLL_MS, positive=True)
    hold_ms = _number(raw, "hold_ms", DEFAULT_CORNIX_HOLD_MS, positive=True)
    if "fine_keys" not in raw:
        fine_keys = DEFAULT_FINE_KEYS
    else:
        raw_keys = raw["fine_keys"]
        if not isinstance(raw_keys, list):
            raise ConfigError(f"'cornix.fine_keys' must be a list, got {raw_keys!r}")
        if not raw_keys:
            raise ConfigError("'cornix.fine_keys' must contain at least one cell")
        fine_keys = tuple(
            _cornix_cell_from_dict(entry, index) for index, entry in enumerate(raw_keys)
        )
    return CornixConfig(enabled=enabled, poll_ms=poll_ms, hold_ms=hold_ms, fine_keys=fine_keys)


def config_from_dict(data: Any) -> Config:
    """Build a validated Config from parsed JSON. Missing keys take defaults."""
    if not isinstance(data, dict):
        raise ConfigError("top level of the config must be a JSON object")
    defaults = Config()

    camera = data.get("camera_index", defaults.camera_index)
    if isinstance(camera, bool) or not isinstance(camera, int) or camera < 0:
        raise ConfigError(f"'camera_index' must be an integer >= 0, got {camera!r}")

    one_euro_raw = _section(data, "one_euro")
    one_euro = OneEuroConfig(
        min_cutoff=_number(one_euro_raw, "min_cutoff", DEFAULT_MIN_CUTOFF, positive=True),
        beta=_number(one_euro_raw, "beta", DEFAULT_BETA),
    )
    if one_euro.beta < 0:
        raise ConfigError("'beta' must be >= 0")

    yaw_half = _number(data, "yaw_half_range", defaults.yaw_half_range, positive=True)
    pitch_half = _number(data, "pitch_half_range", defaults.pitch_half_range, positive=True)
    if yaw_half < MIN_HALF_RANGE:
        raise ConfigError(f"'yaw_half_range' must be >= {MIN_HALF_RANGE}, got {yaw_half!r}")
    if pitch_half < MIN_HALF_RANGE:
        raise ConfigError(f"'pitch_half_range' must be >= {MIN_HALF_RANGE}, got {pitch_half!r}")

    cal_raw = _section(data, "calibration")
    base = Calibration.from_center(
        0.0, 0.0, yaw_half_range=yaw_half, pitch_half_range=pitch_half
    )
    cal = Calibration(
        yaw_center=_number(cal_raw, "yaw_center", base.yaw_center),
        pitch_center=_number(cal_raw, "pitch_center", base.pitch_center),
        yaw_min=_number(cal_raw, "yaw_min", base.yaw_min),
        yaw_max=_number(cal_raw, "yaw_max", base.yaw_max),
        pitch_min=_number(cal_raw, "pitch_min", base.pitch_min),
        pitch_max=_number(cal_raw, "pitch_max", base.pitch_max),
    )
    problems = cal.problems()
    if problems:
        raise ConfigError("invalid calibration: " + "; ".join(problems))

    voice = data.get("voice_prompts", defaults.voice_prompts)
    if not isinstance(voice, bool):
        raise ConfigError(f"'voice_prompts' must be true or false, got {voice!r}")

    hotkeys = _hotkeys_from_dict(data)
    magnet = _magnet_from_dict(data)
    cornix = _cornix_from_dict(data)
    ambient_light = _ambient_light_from_dict(data)
    fine_mode = _fine_mode_from_dict(data)
    input_guard = _input_guard_from_dict(data)
    click_triggers = _click_triggers_from_dict(data)
    click_output = _click_output_from_dict(data)

    return Config(
        camera_index=camera,
        gain_x=_number(data, "gain_x", defaults.gain_x, positive=True),
        gain_y=_number(data, "gain_y", defaults.gain_y, positive=True),
        curve=_number(data, "curve", defaults.curve, positive=True),
        one_euro=one_euro,
        calibration=cal,
        yaw_half_range=yaw_half,
        pitch_half_range=pitch_half,
        magnet=magnet,
        cornix=cornix,
        ambient_light=ambient_light,
        fine_mode=fine_mode,
        input_guard=input_guard,
        hotkeys=hotkeys,
        click_triggers=click_triggers,
        click_output=click_output,
        voice_prompts=voice,
    )


def has_calibration_in_dict(data: Any) -> bool:
    """True when parsed config JSON explicitly carries a non-empty ``calibration`` section."""
    return isinstance(data, dict) and isinstance(data.get("calibration"), dict) and bool(
        data["calibration"]
    )


def load_config_state(path: Path = CONFIG_PATH) -> tuple[Config, bool]:
    """Load ``(config, has_saved_calibration)``.

    A missing file gives ``(Config(), False)``; a file without a ``calibration`` section gives
    ``has_saved_calibration=False``; a broken file raises :class:`ConfigError`.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return Config(), False
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: {e}") from e
    return config_from_dict(data), has_calibration_in_dict(data)


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Load the config. A missing file gives defaults; a broken file raises ConfigError."""
    return load_config_state(path)[0]


def has_saved_calibration(path: Path = CONFIG_PATH) -> bool:
    """Whether ``path`` exists and contains a saved calibration."""
    return load_config_state(path)[1]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_config(config: Config, path: Path = CONFIG_PATH) -> None:
    """Write the whole config file."""
    _atomic_write(Path(path), json.dumps(config.to_dict(), indent=2) + "\n")


def save_calibration(calibration: Calibration, path: Path = CONFIG_PATH) -> None:
    """Store only the calibration, keeping everything else in the file as the user wrote it."""
    path = Path(path)
    problems = calibration.problems()
    if problems:
        raise ConfigError("refusing to save invalid calibration: " + "; ".join(problems))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: top level is not an object; not overwriting it")
    except FileNotFoundError:
        data = Config().to_dict()
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}); not overwriting it") from e
    data["calibration"] = calibration.as_dict()
    _atomic_write(path, json.dumps(data, indent=2) + "\n")


def save_hotkeys(config: HotkeyConfig, path: Path = CONFIG_PATH) -> None:
    """Atomically store the shortcut bindings under ``hotkeys.bindings``.

    Everything else in the file (including unknown fields) is kept as the user wrote it.
    Legacy hotkey keys are migrated to the new format. The resulting config is validated
    before writing, and a broken/non-object file is never overwritten.
    """
    path = Path(path)
    normalized = HotkeyConfig.from_action_specs(config.to_action_specs())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: top level is not an object; not overwriting it")
    except FileNotFoundError:
        data = Config().to_dict()
        del data["calibration"]
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}); not overwriting it") from e

    raw_section = data.get("hotkeys")
    section: dict[str, Any] = dict(raw_section) if isinstance(raw_section, dict) else {}
    # Migrate away from the old flat keys / flat action IDs so there is one source of truth.
    for legacy_name in LEGACY_HOTKEY_KEYS:
        section.pop(legacy_name, None)
    for action_id in HOTKEY_ACTION_IDS:
        section.pop(action_id, None)
    existing_bindings = section.get("bindings")
    bindings_section = (
        dict(existing_bindings) if isinstance(existing_bindings, dict) else {}
    )
    bindings_section.update(normalized.to_action_specs())
    section["bindings"] = bindings_section
    data["hotkeys"] = section
    try:
        config_from_dict(data)
    except ConfigError as e:
        raise ConfigError(f"refusing to save invalid config: {e}") from e
    _atomic_write(path, json.dumps(data, indent=2) + "\n")


def save_input_guard_exclusions(
    excluded_devices: Iterable[ExcludedDevice],
    path: Path = CONFIG_PATH,
) -> tuple[ExcludedDevice, ...]:
    """Atomically store only ``input_guard.excluded_devices`` in the config file.

    Other ``input_guard`` fields (enabled / timeout_ms), unknown fields and every other
    section are kept exactly as the user wrote them. A missing file is created from the
    defaults (without a calibration); a broken or invalid file is never overwritten.
    """
    path = Path(path)
    normalized = normalize_excluded_devices(excluded_devices)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: top level is not an object; not overwriting it")
    except FileNotFoundError:
        data = Config().to_dict()
        del data["calibration"]
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}); not overwriting it") from e

    raw_section = data.get("input_guard")
    raw_excluded: Any = None
    if raw_section is None:
        section: dict[str, Any] = {}
    elif isinstance(raw_section, dict):
        section = dict(raw_section)
        raw_excluded = section.get("excluded_devices")
    else:
        raise ConfigError(
            f"'input_guard' must be an object, got {raw_section!r}; not overwriting it"
        )
    # Preserve unknown fields attached to existing entries with the same condition.
    extras_by_key: dict[tuple[int | None, int | None, str], dict[str, Any]] = {}
    if isinstance(raw_excluded, list):
        for raw_entry in raw_excluded:
            if not isinstance(raw_entry, dict):
                continue
            try:
                parsed = excluded_device_from_config(raw_entry)
            except DeviceExclusionError:
                continue
            extras = {
                key: value
                for key, value in raw_entry.items()
                if key not in ("name", "vendor_id", "product_id")
            }
            if extras:
                extras_by_key[exclusion_key(parsed)] = extras
    entries: list[dict[str, Any]] = []
    for device in normalized:
        entry = dict(extras_by_key.get(exclusion_key(device), {}))
        entry.update(device.to_config_entry())
        entries.append(entry)
    section["excluded_devices"] = entries
    data["input_guard"] = section
    try:
        config_from_dict(data)
    except ConfigError as e:
        raise ConfigError(f"refusing to save invalid config: {e}") from e
    _atomic_write(path, json.dumps(data, indent=2) + "\n")
    return normalized


def save_cornix_fine_keys(
    fine_keys: tuple[CornixCell, ...],
    path: Path = CONFIG_PATH,
    *,
    append: bool = False,
) -> None:
    """Store ``cornix.fine_keys`` while keeping the rest of the file as the user wrote it."""
    if not fine_keys:
        raise ConfigError("refusing to save an empty cornix.fine_keys list")
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: top level is not an object; not overwriting it")
    except FileNotFoundError:
        data = Config().to_dict()
        del data["calibration"]
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}); not overwriting it") from e
    raw_section = data.get("cornix")
    if raw_section is None:
        section: dict[str, Any] = {
            "enabled": False,
            "poll_ms": DEFAULT_CORNIX_POLL_MS,
            "hold_ms": DEFAULT_CORNIX_HOLD_MS,
        }
    elif isinstance(raw_section, dict):
        section = dict(raw_section)
    else:
        raise ConfigError(f"'cornix' must be an object, got {raw_section!r}")
    existing: list[CornixCell] = []
    if append:
        existing = list(_cornix_from_dict(data).fine_keys)
    merged = existing + [cell for cell in fine_keys if cell not in existing]
    section["fine_keys"] = [{"row": cell.row, "col": cell.col} for cell in merged]
    data["cornix"] = section
    try:
        config_from_dict(data)
    except ConfigError as e:
        raise ConfigError(f"refusing to save invalid config: {e}") from e
    _atomic_write(path, json.dumps(data, indent=2) + "\n")


def _save_section_enabled(
    section_name: str, enabled: bool, path: Path, *, key: str = "enabled"
) -> None:
    """Atomically set a switch while preserving every other field."""
    path = Path(path)
    value = bool(enabled)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: top level is not an object; not overwriting it")
    except FileNotFoundError:
        data = Config().to_dict()
        del data["calibration"]
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}); not overwriting it") from e
    raw_section = data.get(section_name)
    if raw_section is None:
        section: dict[str, Any] = {}
    elif isinstance(raw_section, dict):
        section = dict(raw_section)
    else:
        raise ConfigError(f"'{section_name}' must be an object, got {raw_section!r}")
    section[key] = value
    data[section_name] = section
    try:
        config_from_dict(data)
    except ConfigError as e:
        raise ConfigError(f"refusing to save invalid config: {e}") from e
    _atomic_write(path, json.dumps(data, indent=2) + "\n")


def save_external_drag(enabled: bool, path: Path = CONFIG_PATH) -> None:
    _save_section_enabled("input_guard", enabled, path, key="external_drag")


def save_cornix_enabled(enabled: bool, path: Path = CONFIG_PATH) -> None:
    _save_section_enabled("cornix", enabled, path)


def save_click_triggers_enabled(enabled: bool, path: Path = CONFIG_PATH) -> None:
    _save_section_enabled("click_triggers", enabled, path)


def save_click_output_enabled(enabled: bool, path: Path = CONFIG_PATH) -> None:
    _save_section_enabled("click_output", enabled, path)


def ensure_config_file(path: Path = CONFIG_PATH) -> None:
    """Create a default config file if none exists (so 'Open config' has something to open).

    Omits ``calibration`` so a freshly created file is not mistaken for a saved calibration
    before any neutral/recenter/calibration has actually been recorded.
    """
    path = Path(path)
    if not path.exists():
        data = Config().to_dict()
        del data["calibration"]
        _atomic_write(path, json.dumps(data, indent=2) + "\n")


@dataclass(frozen=True)
class Overrides:
    """Values given on the command line. They win over the file, including after a reload."""

    camera_index: int | None = None
    gain_x: float | None = None
    gain_y: float | None = None
    curve: float | None = None
    min_cutoff: float | None = None
    beta: float | None = None
    magnet_enabled: bool | None = None
    cornix_enabled: bool | None = None
    ambient_light_enabled: bool | None = None
    input_guard_enabled: bool | None = None
    click_triggers_enabled: bool | None = None
    click_output_enabled: bool | None = None

    def apply(self, config: Config) -> Config:
        updates: dict[str, Any] = {}
        for key in ("camera_index", "gain_x", "gain_y", "curve"):
            value = getattr(self, key)
            if value is not None:
                updates[key] = value
        out = replace(config, **updates)
        if self.magnet_enabled is not None:
            out = replace(out, magnet=replace(out.magnet, enabled=self.magnet_enabled))
        if self.cornix_enabled is not None:
            out = replace(out, cornix=replace(out.cornix, enabled=self.cornix_enabled))
        if self.ambient_light_enabled is not None:
            out = replace(
                out,
                ambient_light=replace(
                    out.ambient_light, enabled=self.ambient_light_enabled
                ),
            )
        if self.input_guard_enabled is not None:
            out = replace(
                out,
                input_guard=replace(
                    out.input_guard, enabled=self.input_guard_enabled
                ),
            )
        if self.click_triggers_enabled is not None:
            out = replace(
                out,
                click_triggers=replace(
                    out.click_triggers, enabled=self.click_triggers_enabled
                ),
            )
        if self.click_output_enabled is not None:
            out = replace(
                out,
                click_output=replace(
                    out.click_output, enabled=self.click_output_enabled
                ),
            )
        if self.min_cutoff is not None or self.beta is not None:
            out = replace(
                out,
                one_euro=OneEuroConfig(
                    min_cutoff=self.min_cutoff
                    if self.min_cutoff is not None
                    else config.one_euro.min_cutoff,
                    beta=self.beta if self.beta is not None else config.one_euro.beta,
                ),
            )
        for name, value in (
            ("gain_x", out.gain_x),
            ("gain_y", out.gain_y),
            ("curve", out.curve),
            ("min_cutoff", out.one_euro.min_cutoff),
        ):
            if not value > 0:
                raise ConfigError(f"{name} must be > 0, got {value!r}")
        if out.one_euro.beta < 0:
            raise ConfigError("beta must be >= 0")
        if out.camera_index < 0:
            raise ConfigError("camera index must be >= 0")
        return out
