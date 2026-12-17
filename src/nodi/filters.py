"""One Euro filter (Casiez et al., CHI 2012) for jitter-free yet responsive smoothing."""

from __future__ import annotations

import math


def _alpha(cutoff: float, dt: float) -> float:
    tau = 1.0 / (2.0 * math.pi * cutoff)
    return 1.0 / (1.0 + tau / dt)


class OneEuroFilter:
    """Adaptive low-pass filter.

    ``min_cutoff`` (Hz): smoothing at rest. Lower = smoother but laggier.
    ``beta``: how fast the cutoff grows with speed. Higher = less lag when moving fast.
    ``d_cutoff`` (Hz): cutoff for the speed estimate itself.

    The unit of the signal is arbitrary, but ``beta`` is relative to it: nodi feeds it
    normalized screen coordinates (0..1 = one screen width/height).
    """

    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.0, d_cutoff: float = 1.0):
        if min_cutoff <= 0 or d_cutoff <= 0:
            raise ValueError("cutoff frequencies must be > 0")
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self.reset()

    def reset(self, value: float | None = None, t: float | None = None) -> None:
        """Forget history. With ``value``/``t`` the filter restarts exactly at that value."""
        self._x_prev: float | None = value
        self._dx_prev = 0.0
        self._t_prev: float | None = t if value is not None else None

    def configure(self, min_cutoff: float, beta: float) -> None:
        if min_cutoff <= 0:
            raise ValueError("min_cutoff must be > 0")
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)

    def __call__(self, x: float, t: float) -> float:
        if self._x_prev is None or self._t_prev is None:
            self._x_prev, self._t_prev, self._dx_prev = x, t, 0.0
            return x
        dt = t - self._t_prev
        if dt <= 0:  # duplicate / out-of-order timestamp: keep the last output
            return self._x_prev
        dx = (x - self._x_prev) / dt
        a_d = _alpha(self.d_cutoff, dt)
        dx_hat = a_d * dx + (1.0 - a_d) * self._dx_prev
        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = _alpha(cutoff, dt)
        x_hat = a * x + (1.0 - a) * self._x_prev
        self._x_prev, self._dx_prev, self._t_prev = x_hat, dx_hat, t
        return x_hat
