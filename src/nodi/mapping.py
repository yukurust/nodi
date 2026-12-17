"""Pure math: head angles (radians) -> screen coordinates.

Angle conventions (see README): yaw > 0 when the user turns to *their* right,
pitch > 0 when the user looks up. Quartz screen coordinates have the origin at the
top-left with y growing downwards, so pitch is inverted when mapped to y.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Smallest accepted distance (rad, ~1.7 deg) between neutral and an edge. Anything smaller
# means the user did not actually turn their head during calibration (or the data is bad).
MIN_HALF_RANGE = 0.03

# Default angular half-ranges when no saved calibration exists:
# yaw ±0.35 rad (~20°), pitch ±0.21 rad (~12°).
DEFAULT_YAW_HALF_RANGE = 0.35
DEFAULT_PITCH_HALF_RANGE = 0.21


@dataclass(frozen=True)
class Calibration:
    """Head angles (radians) for the screen center and the four edges.

    ``yaw_min`` is looking at the left edge, ``yaw_max`` the right edge,
    ``pitch_min`` the bottom edge and ``pitch_max`` the top edge.
    """

    yaw_center: float = 0.0
    pitch_center: float = 0.0
    yaw_min: float = -DEFAULT_YAW_HALF_RANGE
    yaw_max: float = DEFAULT_YAW_HALF_RANGE
    pitch_min: float = -DEFAULT_PITCH_HALF_RANGE
    pitch_max: float = DEFAULT_PITCH_HALF_RANGE

    @classmethod
    def from_center(
        cls,
        yaw_center: float = 0.0,
        pitch_center: float = 0.0,
        *,
        yaw_half_range: float = DEFAULT_YAW_HALF_RANGE,
        pitch_half_range: float = DEFAULT_PITCH_HALF_RANGE,
    ) -> Calibration:
        """Build a symmetric calibration of ``±half_range`` around the given center."""
        return cls(
            yaw_center=yaw_center,
            pitch_center=pitch_center,
            yaw_min=yaw_center - yaw_half_range,
            yaw_max=yaw_center + yaw_half_range,
            pitch_min=pitch_center - pitch_half_range,
            pitch_max=pitch_center + pitch_half_range,
        )

    def with_center(self, yaw_center: float, pitch_center: float) -> Calibration:
        """Shift neutral to ``(yaw_center, pitch_center)``, keeping the angular half-ranges."""
        dyaw = yaw_center - self.yaw_center
        dpitch = pitch_center - self.pitch_center
        return Calibration(
            yaw_center=yaw_center,
            pitch_center=pitch_center,
            yaw_min=self.yaw_min + dyaw,
            yaw_max=self.yaw_max + dyaw,
            pitch_min=self.pitch_min + dpitch,
            pitch_max=self.pitch_max + dpitch,
        )

    def problems(self) -> list[str]:
        """Human-readable reasons why this calibration cannot be used (empty = valid)."""
        out: list[str] = []
        for name, value in self.as_dict().items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                out.append(f"{name} is not a number")
            elif not math.isfinite(value):
                out.append(f"{name} is not finite")
        if out:
            return out
        for axis, lo, c, hi in (
            ("yaw", self.yaw_min, self.yaw_center, self.yaw_max),
            ("pitch", self.pitch_min, self.pitch_center, self.pitch_max),
        ):
            if c - lo < MIN_HALF_RANGE:
                out.append(f"{axis}: min must be at least {MIN_HALF_RANGE} rad below center")
            if hi - c < MIN_HALF_RANGE:
                out.append(f"{axis}: max must be at least {MIN_HALF_RANGE} rad above center")
        return out

    def is_valid(self) -> bool:
        return not self.problems()

    def as_dict(self) -> dict[str, float]:
        return {
            "yaw_center": self.yaw_center,
            "pitch_center": self.pitch_center,
            "yaw_min": self.yaw_min,
            "yaw_max": self.yaw_max,
            "pitch_min": self.pitch_min,
            "pitch_max": self.pitch_max,
        }


def apply_curve(u: float, curve: float) -> float:
    """``sign(u) * |u| ** curve``. curve > 1: fine near the center, fast near the edges."""
    if u == 0.0:
        return 0.0
    return math.copysign(abs(u) ** curve, u)


def _axis_unit(value: float, lo: float, center: float, hi: float, gain: float) -> float:
    """Map an angle to -1..1 around the center (not clamped). Ranges may be asymmetric."""
    d = value - center
    half = (hi - center) if d >= 0 else (center - lo)
    return d * gain / half


@dataclass
class Mapper:
    """Maps (yaw, pitch) to normalized screen coordinates and pixels.

    gain > 1 reaches the edges with less head movement (faster), gain < 1 is slower:
    the effective angular range is ``calibrated range / gain``.
    """

    calibration: Calibration
    gain_x: float = 1.0
    gain_y: float = 1.0
    curve: float = 1.0

    def __post_init__(self) -> None:
        problems = self.calibration.problems()
        if problems:
            raise ValueError("invalid calibration: " + "; ".join(problems))
        if not (self.gain_x > 0 and self.gain_y > 0):
            raise ValueError("gain must be > 0")
        if not self.curve > 0:
            raise ValueError("curve must be > 0")

    def units(self, yaw: float, pitch: float) -> tuple[float, float]:
        """(u, v) in about -1..1 after gain and curve; u: +right, v: +up. Not clamped."""
        c = self.calibration
        u = _axis_unit(yaw, c.yaw_min, c.yaw_center, c.yaw_max, self.gain_x)
        v = _axis_unit(pitch, c.pitch_min, c.pitch_center, c.pitch_max, self.gain_y)
        return apply_curve(u, self.curve), apply_curve(v, self.curve)

    def normalized(self, yaw: float, pitch: float) -> tuple[float, float]:
        """Screen position as fractions (0,0 = top-left, 1,1 = bottom-right). Not clamped."""
        u, v = self.units(yaw, pitch)
        return (u + 1.0) / 2.0, (1.0 - v) / 2.0

    def to_screen(
        self,
        yaw: float,
        pitch: float,
        width: float,
        height: float,
        origin: tuple[float, float] = (0.0, 0.0),
    ) -> tuple[float, float]:
        """Clamped point inside the screen, in points (Quartz global coordinates)."""
        nx, ny = self.normalized(yaw, pitch)
        return normalized_to_point(nx, ny, width, height, origin)


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def normalized_to_point(
    nx: float,
    ny: float,
    width: float,
    height: float,
    origin: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float]:
    """Fractions -> clamped pixel position. The last addressable point is ``size - 1``."""
    ux, uy = normalized_to_unbounded_point(nx, ny, width, height, origin)
    max_x = origin[0] + max(width - 1.0, 0.0)
    max_y = origin[1] + max(height - 1.0, 0.0)
    return clamp(ux, origin[0], max_x), clamp(uy, origin[1], max_y)


def normalized_to_unbounded_point(
    nx: float,
    ny: float,
    width: float,
    height: float,
    origin: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float]:
    """Fractions -> pixel position without clamping.

    Fine mode uses this continuous target so head angles beyond the calibrated screen
    edge still move the cursor instead of saturating at the edge.
    """
    return (
        origin[0] + nx * max(width - 1.0, 0.0),
        origin[1] + ny * max(height - 1.0, 0.0),
    )


def point_to_normalized(
    x: float,
    y: float,
    width: float,
    height: float,
    origin: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float]:
    """Inverse of :func:`normalized_to_point` (for positions inside the screen)."""
    return (
        (x - origin[0]) / max(width - 1.0, 1.0),
        (y - origin[1]) / max(height - 1.0, 1.0),
    )
