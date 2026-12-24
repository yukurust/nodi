"""Global hotkeys via an NSEvent global monitor, configurable in config.json.

Matching is by physical macOS virtual key code (kVK_*), not by character: with Option held,
keys like "h", "r", "c" produce "˙", "®", "ç" on macOS, which breaks character-based matching.
Needs Input Monitoring / Accessibility permission; without it nothing fires, which is why the
menu bar items and ``nodi trigger`` CLI commands always work too.

Bindings may also use a mouse button (left/right/middle/...) as a trigger. Mouse triggers are
optional and disabled by default so they never interfere with Vial/Cornix click setups.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# NSEventModifierFlag bits
FLAG_SHIFT = 1 << 17
FLAG_CONTROL = 1 << 18
FLAG_OPTION = 1 << 19
FLAG_COMMAND = 1 << 20
_RELEVANT = FLAG_SHIFT | FLAG_CONTROL | FLAG_OPTION | FLAG_COMMAND  # ignores caps lock, fn, ...
HOTKEY_FLAGS = FLAG_CONTROL | FLAG_OPTION | FLAG_COMMAND

HOTKEY_LABEL = "⌃⌥⌘H"
PAUSE_HOTKEY_LABEL = HOTKEY_LABEL
HOTKEY_KEYCODE = 4  # kVK_ANSI_H

RECENTER_HOTKEY_LABEL = "⌃⌥⌘R"
RECENTER_HOTKEY_KEYCODE = 15  # kVK_ANSI_R

SIMPLE_CALIBRATE_HOTKEY_LABEL = "⌃⌥⌘C"
SIMPLE_CALIBRATE_HOTKEY_KEYCODE = 8  # kVK_ANSI_C

MAGNET_TOGGLE_HOTKEY_LABEL = "⌃⌥⌘M"
MAGNET_TOGGLE_HOTKEY_KEYCODE = 46  # kVK_ANSI_M

FINE_MODE_HOTKEY_LABEL = "⌃⌥⌘F"
FINE_MODE_HOTKEY_KEYCODE = 3  # kVK_ANSI_F

# macOS HIToolbox/Events.h virtual key codes -> (keycode, canonical display name)
_KEY_TABLE: dict[str, tuple[int, str]] = {
    "a": (0, "A"),
    "s": (1, "S"),
    "d": (2, "D"),
    "f": (3, "F"),
    "h": (4, "H"),
    "g": (5, "G"),
    "z": (6, "Z"),
    "x": (7, "X"),
    "c": (8, "C"),
    "v": (9, "V"),
    "b": (11, "B"),
    "q": (12, "Q"),
    "w": (13, "W"),
    "e": (14, "E"),
    "r": (15, "R"),
    "y": (16, "Y"),
    "t": (17, "T"),
    "1": (18, "1"),
    "2": (19, "2"),
    "3": (20, "3"),
    "4": (21, "4"),
    "6": (22, "6"),
    "5": (23, "5"),
    "=": (24, "="),
    "equal": (24, "="),
    "equals": (24, "="),
    "9": (25, "9"),
    "7": (26, "7"),
    "-": (27, "-"),
    "minus": (27, "-"),
    "8": (28, "8"),
    "0": (29, "0"),
    "]": (30, "]"),
    "rightbracket": (30, "]"),
    "o": (31, "O"),
    "u": (32, "U"),
    "[": (33, "["),
    "leftbracket": (33, "["),
    "i": (34, "I"),
    "p": (35, "P"),
    "return": (36, "↩"),
    "enter": (36, "↩"),
    "l": (37, "L"),
    "j": (38, "J"),
    "'": (39, "'"),
    "quote": (39, "'"),
    "k": (40, "K"),
    ";": (41, ";"),
    "semicolon": (41, ";"),
    "\\": (42, "\\"),
    "backslash": (42, "\\"),
    ",": (43, ","),
    "comma": (43, ","),
    "/": (44, "/"),
    "slash": (44, "/"),
    "n": (45, "N"),
    "m": (46, "M"),
    ".": (47, "."),
    "period": (47, "."),
    "tab": (48, "⇥"),
    "space": (49, "Space"),
    "`": (50, "`"),
    "grave": (50, "`"),
    "backtick": (50, "`"),
    "delete": (51, "⌫"),
    "backspace": (51, "⌫"),
    "escape": (53, "⎋"),
    "esc": (53, "⎋"),
    "f17": (64, "F17"),
    "f18": (79, "F18"),
    "f19": (80, "F19"),
    "f20": (90, "F20"),
    "f5": (96, "F5"),
    "f6": (97, "F6"),
    "f7": (98, "F7"),
    "f3": (99, "F3"),
    "f8": (100, "F8"),
    "f9": (101, "F9"),
    "eisu": (102, "英数"),
    "f11": (103, "F11"),
    "kana": (104, "かな"),
    "f13": (105, "F13"),
    "f16": (106, "F16"),
    "f14": (107, "F14"),
    "f10": (109, "F10"),
    "f12": (111, "F12"),
    "f15": (113, "F15"),
    "home": (115, "Home"),
    "pageup": (116, "PgUp"),
    "forwarddelete": (117, "⌦"),
    "f4": (118, "F4"),
    "end": (119, "End"),
    "f2": (120, "F2"),
    "pagedown": (121, "PgDn"),
    "f1": (122, "F1"),
    "left": (123, "←"),
    "right": (124, "→"),
    "down": (125, "↓"),
    "up": (126, "↑"),
}

# Function keys and dedicated IME keys may be bound standalone without modifiers.
_STANDALONE_KEYS: frozenset[int] = frozenset(
    code
    for name, (code, _) in _KEY_TABLE.items()
    if (name.startswith("f") and name[1:].isdigit()) or name in ("eisu", "kana")
)

_MODIFIER_ALIASES: dict[str, int] = {
    "ctrl": FLAG_CONTROL,
    "control": FLAG_CONTROL,
    "ctl": FLAG_CONTROL,
    "^": FLAG_CONTROL,
    "⌃": FLAG_CONTROL,
    "opt": FLAG_OPTION,
    "option": FLAG_OPTION,
    "alt": FLAG_OPTION,
    "⌥": FLAG_OPTION,
    "shift": FLAG_SHIFT,
    "⇧": FLAG_SHIFT,
    "cmd": FLAG_COMMAND,
    "command": FLAG_COMMAND,
    "gui": FLAG_COMMAND,
    "super": FLAG_COMMAND,
    "meta": FLAG_COMMAND,
    "⌘": FLAG_COMMAND,
}

_DISABLED_VALUES = frozenset({"", "none", "off", "disabled", "false"})

# Mouse button numbers follow NSEvent.buttonNumber(): 0 left, 1 right, 2 other (middle), ...
MOUSE_LEFT = 0
MOUSE_RIGHT = 1
MOUSE_MIDDLE = 2
MOUSE_BUTTON_LABELS: dict[int, str] = {
    MOUSE_LEFT: "左クリック",
    MOUSE_RIGHT: "右クリック",
    MOUSE_MIDDLE: "中クリック",
    3: "マウス4",
    4: "マウス5",
}
MOUSE_LABEL_TO_BUTTON: dict[str, int] = {
    "mouse-left": MOUSE_LEFT,
    "mouse_left": MOUSE_LEFT,
    "left-click": MOUSE_LEFT,
    "left_click": MOUSE_LEFT,
    "mouse1": MOUSE_LEFT,
    "mouse-1": MOUSE_LEFT,
    "左クリック": MOUSE_LEFT,
    "mouse-right": MOUSE_RIGHT,
    "mouse_right": MOUSE_RIGHT,
    "right-click": MOUSE_RIGHT,
    "right_click": MOUSE_RIGHT,
    "mouse2": MOUSE_RIGHT,
    "mouse-2": MOUSE_RIGHT,
    "右クリック": MOUSE_RIGHT,
    "mouse-middle": MOUSE_MIDDLE,
    "mouse_middle": MOUSE_MIDDLE,
    "middle-click": MOUSE_MIDDLE,
    "middle_click": MOUSE_MIDDLE,
    "mouse3": MOUSE_MIDDLE,
    "mouse-3": MOUSE_MIDDLE,
    "中クリック": MOUSE_MIDDLE,
    "mouse-4": 3,
    "mouse4": 3,
    "マウス4": 3,
    "mouse-5": 4,
    "mouse5": 4,
    "マウス5": 4,
}


class HotkeyError(ValueError):
    """A hotkey specification could not be parsed."""


@dataclass(frozen=True)
class HotkeyBinding:
    keycode: int
    modifiers: int
    label: str
    # None for keyboard shortcuts; 0/1/2/... for mouse triggers (NSEvent buttonNumber).
    mouse_button: int | None = None

    @property
    def is_mouse(self) -> bool:
        return self.mouse_button is not None

    @property
    def signature(self) -> tuple[int, int, int]:
        """Collision key: keyboard keys and mouse buttons never collide with each other."""
        if self.mouse_button is not None:
            return (1, int(self.mouse_button), 0)
        return (0, int(self.keycode), int(self.modifiers))

    def matches(self, keycode: int, modifier_flags: int, is_repeat: bool = False) -> bool:
        return (
            not is_repeat
            and self.mouse_button is None
            and keycode == self.keycode
            and (modifier_flags & _RELEVANT) == self.modifiers
        )

    def matches_mouse(self, button: int) -> bool:
        return self.mouse_button is not None and int(self.mouse_button) == int(button)


def format_hotkey_label(modifiers: int, key_label: str) -> str:
    prefix = ""
    if modifiers & FLAG_CONTROL:
        prefix += "⌃"
    if modifiers & FLAG_OPTION:
        prefix += "⌥"
    if modifiers & FLAG_SHIFT:
        prefix += "⇧"
    if modifiers & FLAG_COMMAND:
        prefix += "⌘"
    return f"{prefix}{key_label}"


def parse_hotkey(spec: str | None) -> HotkeyBinding | None:
    """Parse a hotkey string like ``'⌃⌥⌘C'``, ``'ctrl+opt+cmd+c'``, ``'F19'``, or ``'none'``.

    Returns ``None`` when the binding is explicitly disabled; raises :class:`HotkeyError` on
    unrecognized modifiers/keys or on unmodified regular character keys.
    """
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise HotkeyError(f"must be a string or null, got {spec!r}")
    text = spec.strip()
    if text.lower() in _DISABLED_VALUES:
        return None
    mouse_button = MOUSE_LABEL_TO_BUTTON.get(text.lower())
    if mouse_button is not None:
        return HotkeyBinding(
            keycode=0,
            modifiers=0,
            label=MOUSE_BUTTON_LABELS[mouse_button],
            mouse_button=mouse_button,
        )

    modifiers = 0
    # Pull leading macOS modifier glyphs (e.g. "⌃⌥⌘C" or "⌃⌥⌘+C").
    i = 0
    while i < len(text) and text[i] in "⌃⌥⇧⌘":
        modifiers |= _MODIFIER_ALIASES[text[i]]
        i += 1
    rest = text[i:].strip()

    # Split remaining "ctrl+opt+cmd+c" / "ctrl-alt-c" tokens, preserving "-" as the minus key
    # when it sits at the end (e.g. "ctrl+opt+cmd+-").
    if rest in ("-", "="):
        tokens = [rest]
    else:
        trailing_minus = rest.endswith(("+-", "--", " -"))
        if trailing_minus:
            rest = rest[:-1]
        tokens = [tok for tok in re.split(r"[+\-\s]+", rest) if tok]
        if trailing_minus:
            tokens.append("-")

    if not tokens:
        raise HotkeyError(f"missing key in {spec!r}")

    for mod_tok in tokens[:-1]:
        low = mod_tok.lower()
        # Allow grouped symbol prefixes like "^" inside tokens too.
        if all(ch in _MODIFIER_ALIASES for ch in low):
            for ch in low:
                modifiers |= _MODIFIER_ALIASES[ch]
            continue
        flag = _MODIFIER_ALIASES.get(low)
        if flag is None:
            raise HotkeyError(f"unknown modifier {mod_tok!r} in {spec!r}")
        modifiers |= flag

    key_tok = tokens[-1].lower()
    if key_tok in _MODIFIER_ALIASES:
        raise HotkeyError(f"missing non-modifier key in {spec!r}")
    entry = _KEY_TABLE.get(key_tok)
    if entry is None:
        raise HotkeyError(f"unknown key {tokens[-1]!r} in {spec!r}")
    keycode, key_label = entry

    if modifiers == 0 and keycode not in _STANDALONE_KEYS:
        raise HotkeyError(
            f"{spec!r} has no modifier (add Ctrl/Option/Shift/Cmd, or use F1..F20)"
        )

    return HotkeyBinding(
        keycode=keycode,
        modifiers=modifiers,
        label=format_hotkey_label(modifiers, key_label),
    )


def parse_mouse_trigger(button: int) -> HotkeyBinding:
    """Turn an NSEvent mouse button number into a binding."""
    number = int(button)
    label = MOUSE_BUTTON_LABELS.get(number)
    if label is None:
        raise HotkeyError(f"mouse button {button} cannot be used as a shortcut")
    return HotkeyBinding(keycode=0, modifiers=0, label=label, mouse_button=number)


def mouse_spec_for_button(button: int) -> str:
    """Canonical config spec for a mouse trigger button."""
    return parse_mouse_trigger(button).label


# Canonical key names for recording physical key events (first alias in the table wins).
_KEYCODE_TO_NAME: dict[int, str] = {}
_KEYCODE_TO_LABEL: dict[int, str] = {}
for _name, (_code, _label) in _KEY_TABLE.items():
    _KEYCODE_TO_NAME.setdefault(_code, _name)
    _KEYCODE_TO_LABEL.setdefault(_code, _label)


def relevant_modifiers(modifier_flags: int) -> int:
    """Only the Ctrl/Option/Shift/Cmd bits (ignores Caps Lock, Fn and device bits)."""
    return int(modifier_flags) & _RELEVANT


def modifier_glyphs(modifier_flags: int) -> str:
    """The macOS order glyphs for the held modifiers, e.g. ``"⌃⌥⌘"``."""
    return format_hotkey_label(relevant_modifiers(modifier_flags), "")


def key_label_for_event(keycode: int) -> str | None:
    """Display name of a physical key code, or ``None`` when it is not bindable."""
    return _KEYCODE_TO_LABEL.get(int(keycode))


def key_name_for_event(keycode: int) -> str | None:
    """Parser key token for a physical key code, or ``None`` when it is not bindable."""
    return _KEYCODE_TO_NAME.get(int(keycode))


def format_key_event_label(keycode: int, modifier_flags: int) -> str:
    """Live preview label for a key event (even when the combination is invalid)."""
    label = key_label_for_event(keycode)
    if label is None:
        return modifier_glyphs(modifier_flags)
    return format_hotkey_label(relevant_modifiers(modifier_flags), label)


def parse_key_event(keycode: int, modifier_flags: int) -> HotkeyBinding:
    """Turn a physical NSEvent key press into a binding using the same rules as config."""
    name = key_name_for_event(keycode)
    if name is None:
        raise HotkeyError(f"keycode {keycode} cannot be used as a shortcut")
    prefix = modifier_glyphs(modifier_flags)
    spec = f"{prefix}{name}"
    binding = parse_hotkey(spec)
    if binding is None:  # pragma: no cover - parse_key_event never passes a disabled value
        raise HotkeyError(f"keycode {keycode} cannot be disabled")
    return binding


DEFAULT_PAUSE_BINDING = HotkeyBinding(HOTKEY_KEYCODE, HOTKEY_FLAGS, PAUSE_HOTKEY_LABEL)
DEFAULT_RECENTER_BINDING = HotkeyBinding(
    RECENTER_HOTKEY_KEYCODE, HOTKEY_FLAGS, RECENTER_HOTKEY_LABEL
)
DEFAULT_SIMPLE_CALIBRATE_BINDING = HotkeyBinding(
    SIMPLE_CALIBRATE_HOTKEY_KEYCODE, HOTKEY_FLAGS, SIMPLE_CALIBRATE_HOTKEY_LABEL
)
DEFAULT_MAGNET_TOGGLE_BINDING = HotkeyBinding(
    MAGNET_TOGGLE_HOTKEY_KEYCODE, HOTKEY_FLAGS, MAGNET_TOGGLE_HOTKEY_LABEL
)
DEFAULT_FINE_MODE_BINDING = HotkeyBinding(
    FINE_MODE_HOTKEY_KEYCODE, HOTKEY_FLAGS, FINE_MODE_HOTKEY_LABEL
)


@dataclass(frozen=True)
class HotkeyAction:
    """One assignable command. ``action_id`` matches the ``nodi trigger`` name."""

    action_id: str
    default: HotkeyBinding | None = None
    hold: bool = False
    # Legacy names returned by GlobalHotkey.dispatch for backwards compatibility.
    result_alias: str | None = None
    release_alias: str | None = None


# Every action that can be bound to a key from the GUI / config. Derived from the
# ``nodi trigger`` actions (except status/activate which are not commands) plus the
# hold-to-slow ``fine-mode`` action.
HOTKEY_ACTIONS: tuple[HotkeyAction, ...] = (
    HotkeyAction("toggle-pause", DEFAULT_PAUSE_BINDING, result_alias="pause"),
    HotkeyAction(
        "simple-calibrate",
        DEFAULT_SIMPLE_CALIBRATE_BINDING,
        result_alias="simple_calibrate",
    ),
    HotkeyAction("recenter", DEFAULT_RECENTER_BINDING, result_alias="recenter"),
    HotkeyAction("calibrate"),
    HotkeyAction("toggle-magnet", DEFAULT_MAGNET_TOGGLE_BINDING, result_alias="magnet_toggle"),
    HotkeyAction("toggle-guard"),
    HotkeyAction(
        "fine-mode",
        DEFAULT_FINE_MODE_BINDING,
        hold=True,
        result_alias="fine_mode",
        release_alias="fine_mode_off",
    ),
    HotkeyAction("pause"),
    HotkeyAction("resume"),
    HotkeyAction("magnet-on"),
    HotkeyAction("magnet-off"),
    HotkeyAction("guard-on"),
    HotkeyAction("guard-off"),
    HotkeyAction("fine-on"),
    HotkeyAction("fine-off"),
    HotkeyAction("toggle-fine"),
    HotkeyAction("left-click", result_alias="left_click"),
    HotkeyAction("right-click", result_alias="right_click"),
    HotkeyAction("middle-click", result_alias="middle_click"),
    HotkeyAction("toggle-drag"),
)

HOTKEY_ACTION_IDS: tuple[str, ...] = tuple(action.action_id for action in HOTKEY_ACTIONS)
HOTKEY_ACTION_BY_ID: dict[str, HotkeyAction] = {
    action.action_id: action for action in HOTKEY_ACTIONS
}
DEFAULT_HOTKEY_SPECS: dict[str, str] = {
    action.action_id: (action.default.label if action.default is not None else "")
    for action in HOTKEY_ACTIONS
}

# Old config keys (underscore names) mapped to their canonical action IDs.
LEGACY_HOTKEY_KEYS: dict[str, str] = {
    "pause": "toggle-pause",
    "recenter": "recenter",
    "simple_calibrate": "simple-calibrate",
    "magnet_toggle": "toggle-magnet",
    "fine_mode": "fine-mode",
}


_UNSET = object()


class HotkeyBindings:
    """All action bindings. Keeps the old ``pause``/``recenter``/... keywords for callers."""

    __slots__ = ("_values",)

    def __init__(
        self,
        pause: HotkeyBinding | None | object = _UNSET,
        recenter: HotkeyBinding | None | object = _UNSET,
        simple_calibrate: HotkeyBinding | None | object = _UNSET,
        magnet_toggle: HotkeyBinding | None | object = _UNSET,
        fine_mode: HotkeyBinding | None | object = _UNSET,
        *,
        bindings: Mapping[str, HotkeyBinding | None] | None = None,
    ):
        values: dict[str, HotkeyBinding | None] = {
            action.action_id: action.default for action in HOTKEY_ACTIONS
        }
        if bindings is not None:
            for action_id, binding in bindings.items():
                if action_id not in HOTKEY_ACTION_BY_ID:
                    raise ValueError(f"unknown hotkey action {action_id!r}")
                values[action_id] = binding
        for legacy_name, value in (
            ("pause", pause),
            ("recenter", recenter),
            ("simple_calibrate", simple_calibrate),
            ("magnet_toggle", magnet_toggle),
            ("fine_mode", fine_mode),
        ):
            if value is not _UNSET:
                values[LEGACY_HOTKEY_KEYS[legacy_name]] = value  # type: ignore[assignment]
        self._values = values

    def get(self, action_id: str) -> HotkeyBinding | None:
        return self._values.get(action_id)

    def __getitem__(self, action_id: str) -> HotkeyBinding | None:
        return self.get(action_id)

    def items(self) -> tuple[tuple[str, HotkeyBinding | None], ...]:
        return tuple(
            (action.action_id, self._values[action.action_id]) for action in HOTKEY_ACTIONS
        )

    def labels(self) -> dict[str, str]:
        return {
            action_id: (binding.label if binding is not None else "")
            for action_id, binding in self.items()
        }

    def with_binding(self, action_id: str, binding: HotkeyBinding | None) -> HotkeyBindings:
        if action_id not in HOTKEY_ACTION_BY_ID:
            raise ValueError(f"unknown hotkey action {action_id!r}")
        values = dict(self._values)
        values[action_id] = binding
        return HotkeyBindings(bindings=values)

    @property
    def pause(self) -> HotkeyBinding | None:
        """Legacy name for the pause/resume toggle action."""
        return self.get("toggle-pause")

    @property
    def recenter(self) -> HotkeyBinding | None:
        return self.get("recenter")

    @property
    def simple_calibrate(self) -> HotkeyBinding | None:
        return self.get("simple-calibrate")

    @property
    def magnet_toggle(self) -> HotkeyBinding | None:
        return self.get("toggle-magnet")

    @property
    def fine_mode(self) -> HotkeyBinding | None:
        return self.get("fine-mode")

    @property
    def toggle_pause(self) -> HotkeyBinding | None:
        return self.get("toggle-pause")

    @property
    def toggle_magnet(self) -> HotkeyBinding | None:
        return self.get("toggle-magnet")

    @property
    def toggle_guard(self) -> HotkeyBinding | None:
        return self.get("toggle-guard")

    @property
    def toggle_fine(self) -> HotkeyBinding | None:
        return self.get("toggle-fine")

    @property
    def calibrate(self) -> HotkeyBinding | None:
        return self.get("calibrate")

    @property
    def resume(self) -> HotkeyBinding | None:
        return self.get("resume")

    @property
    def magnet_on(self) -> HotkeyBinding | None:
        return self.get("magnet-on")

    @property
    def magnet_off(self) -> HotkeyBinding | None:
        return self.get("magnet-off")

    @property
    def guard_on(self) -> HotkeyBinding | None:
        return self.get("guard-on")

    @property
    def guard_off(self) -> HotkeyBinding | None:
        return self.get("guard-off")

    @property
    def fine_on(self) -> HotkeyBinding | None:
        return self.get("fine-on")

    @property
    def fine_off(self) -> HotkeyBinding | None:
        return self.get("fine-off")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, HotkeyBindings):
            return NotImplemented
        return self._values == other._values

    def __hash__(self) -> int:
        return hash(tuple((action_id, binding) for action_id, binding in self.items()))

    def __repr__(self) -> str:
        assigned = {
            action_id: binding.label
            for action_id, binding in self.items()
            if binding is not None
        }
        return f"HotkeyBindings({assigned!r})"


def is_hotkey(keycode: int, modifier_flags: int, is_repeat: bool = False) -> bool:
    return DEFAULT_PAUSE_BINDING.matches(keycode, modifier_flags, is_repeat)


def is_recenter_hotkey(keycode: int, modifier_flags: int, is_repeat: bool = False) -> bool:
    return DEFAULT_RECENTER_BINDING.matches(keycode, modifier_flags, is_repeat)


def is_simple_calibrate_hotkey(
    keycode: int, modifier_flags: int, is_repeat: bool = False
) -> bool:
    return DEFAULT_SIMPLE_CALIBRATE_BINDING.matches(keycode, modifier_flags, is_repeat)


def is_magnet_toggle_hotkey(
    keycode: int, modifier_flags: int, is_repeat: bool = False
) -> bool:
    return DEFAULT_MAGNET_TOGGLE_BINDING.matches(keycode, modifier_flags, is_repeat)


def is_fine_mode_hotkey(keycode: int, modifier_flags: int, is_repeat: bool = False) -> bool:
    return DEFAULT_FINE_MODE_BINDING.matches(keycode, modifier_flags, is_repeat)


class GlobalHotkey:
    """Calls the configured action callbacks on the main thread's run loop when pressed."""

    def __init__(
        self,
        on_pause: Callable[[], None] | None = None,
        on_recenter: Callable[[], None] | None = None,
        on_simple_calibrate: Callable[[], None] | None = None,
        on_magnet_toggle: Callable[[], None] | None = None,
        on_fine_mode: Callable[[bool], None] | None = None,
        *,
        bindings: HotkeyBindings | None = None,
        on_action: Callable[[str], None] | None = None,
        hold_handlers: dict[str, Callable[[bool], None]] | None = None,
        mouse_triggers_enabled: bool = False,
    ):
        self._on_action = on_action
        self.reserve_mouse_down: Callable[[object], bool] | None = None
        self.on_escape: Callable[[], bool] | None = None
        self._callbacks: dict[str, Callable[[], None]] = {}
        for action_id, callback in (
            ("toggle-pause", on_pause),
            ("recenter", on_recenter),
            ("simple-calibrate", on_simple_calibrate),
            ("toggle-magnet", on_magnet_toggle),
        ):
            if callback is not None:
                self._callbacks[action_id] = callback
        self._hold_handlers: dict[str, Callable[[bool], None]] = dict(hold_handlers or {})
        if on_fine_mode is not None:
            self._hold_handlers.setdefault("fine-mode", on_fine_mode)
        self._lock = threading.Lock()
        self._bindings = bindings or HotkeyBindings()
        self._mouse_triggers_enabled = bool(mouse_triggers_enabled)
        self._monitor = None
        self._key_up_monitor = None
        self._local_escape_monitor = None
        self._mouse_monitors: list[Any] = []
        self._held_action: str | None = None
        self._held_keycode: int | None = None
        self._held_mouse_button: int | None = None
        self._held_binding: HotkeyBinding | None = None

    @property
    def bindings(self) -> HotkeyBindings:
        with self._lock:
            return self._bindings

    def set_bindings(self, bindings: HotkeyBindings) -> None:
        with self._lock:
            self._bindings = bindings
            held_action = self._held_action
            held_binding = self._held_binding
        if held_action is not None:
            new_binding = bindings.get(held_action)
            if new_binding != held_binding:
                self._release_hold()

    @property
    def mouse_triggers_enabled(self) -> bool:
        with self._lock:
            return self._mouse_triggers_enabled

    def set_mouse_triggers_enabled(self, enabled: bool) -> None:
        """Install or remove the global mouse-button monitors (disabled by default)."""
        with self._lock:
            changed = self._mouse_triggers_enabled != bool(enabled)
            self._mouse_triggers_enabled = bool(enabled)
            installed = self._monitor is not None
        if not changed:
            return
        if installed:
            if enabled:
                self._install_mouse_monitors()
            else:
                self._remove_mouse_monitors()
        if not enabled:
            self._release_mouse_hold()

    def dispatch(self, keycode: int, modifier_flags: int, is_repeat: bool = False) -> str | None:
        """Match a key event against current bindings and invoke its callback; returns action."""
        with self._lock:
            bindings = self._bindings
        if keycode == 53 and self.on_escape and self.on_escape():
            return "cancel-drag"
        for action in HOTKEY_ACTIONS:
            binding = bindings.get(action.action_id)
            if binding is None or not binding.matches(keycode, modifier_flags, is_repeat):
                continue
            if action.hold:
                handler = self._hold_handlers.get(action.action_id)
                if handler is None:
                    return None
                with self._lock:
                    already_held = (
                        self._held_action == action.action_id
                        and self._held_keycode == keycode
                    )
                    if not already_held:
                        self._held_action = action.action_id
                        self._held_keycode = keycode
                        self._held_binding = binding
                if not already_held:
                    handler(True)
                return action.result_alias or action.action_id
            callback = self._callbacks.get(action.action_id)
            if self._on_action is not None:
                self._on_action(action.action_id)
            elif callback is not None:
                callback()
            else:
                return None
            return action.result_alias or action.action_id
        return None

    def dispatch_mouse(self, button: int, modifier_flags: int = 0) -> str | None:
        """Match a mouse button press against current bindings when mouse triggers are enabled."""
        with self._lock:
            if not self._mouse_triggers_enabled:
                return None
            bindings = self._bindings
        for action in HOTKEY_ACTIONS:
            binding = bindings.get(action.action_id)
            if binding is None or not binding.matches_mouse(button):
                continue
            if action.hold:
                handler = self._hold_handlers.get(action.action_id)
                if handler is None:
                    return None
                with self._lock:
                    already_held = (
                        self._held_action == action.action_id
                        and self._held_mouse_button == button
                    )
                    if not already_held:
                        self._held_action = action.action_id
                        self._held_mouse_button = int(button)
                        self._held_keycode = None
                        self._held_binding = binding
                if not already_held:
                    handler(True)
                return action.result_alias or action.action_id
            callback = self._callbacks.get(action.action_id)
            if self._on_action is not None:
                self._on_action(action.action_id)
            elif callback is not None:
                callback()
            else:
                return None
            return action.result_alias or action.action_id
        return None

    def dispatch_mouse_up(self, button: int) -> str | None:
        with self._lock:
            held_button = self._held_mouse_button
            held_action = self._held_action
        if held_button is None or int(button) != held_button or held_action is None:
            return None
        self._release_hold()
        action = HOTKEY_ACTION_BY_ID[held_action]
        return action.release_alias or f"{held_action}_off"

    def dispatch_key_up(self, keycode: int, modifier_flags: int = 0) -> str | None:
        """Release a hold action (fine mode) when its bound key goes up."""
        with self._lock:
            held_keycode = self._held_keycode
            held_action = self._held_action
        if held_keycode is None or keycode != held_keycode or held_action is None:
            return None
        self._release_hold()
        action = HOTKEY_ACTION_BY_ID[held_action]
        return action.release_alias or f"{held_action}_off"

    def _release_hold(self) -> None:
        with self._lock:
            held_action = self._held_action
            if held_action is None:
                return
            self._held_action = None
            self._held_keycode = None
            self._held_mouse_button = None
            self._held_binding = None
            callback = self._hold_handlers.get(held_action)
        if callback is not None:
            callback(False)

    def _release_mouse_hold(self) -> None:
        with self._lock:
            held_mouse = self._held_mouse_button
        if held_mouse is not None:
            self._release_hold()

    def install(self) -> bool:
        """Returns False if the monitor could not be installed (menu bar still works)."""
        try:
            import AppKit

            def _dispatch_down(event):
                try:
                    self.dispatch(
                        event.keyCode(), int(event.modifierFlags()), event.isARepeat()
                    )
                except Exception:
                    log.exception("hotkey handler failed")

            def _dispatch_up(event):
                try:
                    self.dispatch_key_up(event.keyCode(), int(event.modifierFlags()))
                except Exception:
                    log.exception("hotkey handler failed")

            def _local_escape(event):
                if event.keyCode() == 53 and self.on_escape:
                    self.on_escape()
                return event

            if self.on_escape:
                add_local = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_
                self._local_escape_monitor = add_local(
                    AppKit.NSEventMaskKeyDown, _local_escape
                )
            self._monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                AppKit.NSEventMaskKeyDown, _dispatch_down
            )
            self._key_up_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                AppKit.NSEventMaskKeyUp, _dispatch_up
            )
            if self._mouse_triggers_enabled:
                self._install_mouse_monitors()
        except Exception:
            log.exception("could not install the global hotkey")
            return False
        return self._monitor is not None and self._key_up_monitor is not None

    def _install_mouse_monitors(self) -> None:
        if self._mouse_monitors:
            return
        try:
            import AppKit

            from .input_guard import is_self_generated

            def _dispatch_mouse_down(event):
                if not self._mouse_triggers_enabled or is_self_generated(event):
                    return
                try:
                    if self.reserve_mouse_down and self.reserve_mouse_down(event):
                        return
                    self.dispatch_mouse(int(event.buttonNumber()), int(event.modifierFlags()))
                except Exception:
                    log.exception("mouse trigger handler failed")

            def _dispatch_mouse_up(event):
                if not self._mouse_triggers_enabled or is_self_generated(event):
                    return
                try:
                    self.dispatch_mouse_up(int(event.buttonNumber()))
                except Exception:
                    log.exception("mouse trigger handler failed")

            down_mask = (
                AppKit.NSEventMaskLeftMouseDown
                | AppKit.NSEventMaskRightMouseDown
                | AppKit.NSEventMaskOtherMouseDown
            )
            up_mask = (
                AppKit.NSEventMaskLeftMouseUp
                | AppKit.NSEventMaskRightMouseUp
                | AppKit.NSEventMaskOtherMouseUp
            )
            down_monitor = (
                AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                    down_mask, _dispatch_mouse_down
                )
            )
            up_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                up_mask, _dispatch_mouse_up
            )
            self._mouse_monitors = [m for m in (down_monitor, up_monitor) if m is not None]
        except Exception:
            log.debug("could not install mouse trigger monitors", exc_info=True)
            self._mouse_monitors = []

    def _remove_mouse_monitors(self) -> None:
        monitors, self._mouse_monitors = self._mouse_monitors, []
        if not monitors:
            return
        try:
            import AppKit

            for monitor in monitors:
                AppKit.NSEvent.removeMonitor_(monitor)
        except Exception:
            log.debug("could not remove mouse trigger monitors", exc_info=True)

    def uninstall(self) -> None:
        self._remove_mouse_monitors()
        monitors = (self._monitor, self._key_up_monitor, self._local_escape_monitor)
        if any(m is not None for m in monitors):
            try:
                import AppKit

                for monitor in monitors:
                    if monitor is not None:
                        AppKit.NSEvent.removeMonitor_(monitor)
            except Exception:
                log.debug("could not remove hotkey monitor", exc_info=True)
            self._monitor = None
            self._key_up_monitor = None
            self._local_escape_monitor = None
