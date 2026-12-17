import math
import random

import pytest

from nodi.filters import OneEuroFilter

DT = 1 / 30


def run(f, values, dt=DT):
    return [f(v, i * dt) for i, v in enumerate(values)]


def test_first_sample_passes_through():
    assert OneEuroFilter(1.0, 0.5)(0.7, 0.0) == 0.7


def test_constant_signal_stays_constant():
    out = run(OneEuroFilter(1.0, 0.5), [0.4] * 50)
    assert all(v == pytest.approx(0.4) for v in out)


def test_step_converges_without_overshoot():
    out = run(OneEuroFilter(1.0, 0.0), [0.0] * 5 + [1.0] * 120)
    assert out[5] < 1.0  # smoothed, not an instant jump
    assert all(a <= b + 1e-12 for a, b in zip(out[5:], out[6:], strict=False))
    assert out[-1] == pytest.approx(1.0, abs=1e-3)


def test_reduces_jitter_at_rest():
    rng = random.Random(1)
    noisy = [0.5 + rng.uniform(-0.01, 0.01) for _ in range(300)]
    out = run(OneEuroFilter(1.0, 0.0), noisy)

    def spread(xs):
        return max(xs) - min(xs)

    assert spread(out[60:]) < spread(noisy[60:]) / 2


def test_beta_reduces_lag_on_fast_motion():
    ramp = [i / 30 for i in range(60)]  # 1 unit per second
    slow = run(OneEuroFilter(1.0, 0.0), ramp)[-1]
    fast = run(OneEuroFilter(1.0, 20.0), ramp)[-1]
    assert ramp[-1] - fast < ramp[-1] - slow


def test_lower_min_cutoff_is_smoother():
    sig = [0.0] * 3 + [1.0] * 10
    a = run(OneEuroFilter(0.5, 0.0), sig)[-1]
    b = run(OneEuroFilter(5.0, 0.0), sig)[-1]
    assert a < b < 1.0


def test_duplicate_timestamp_keeps_last_output():
    f = OneEuroFilter(1.0, 0.5)
    f(0.0, 0.0)
    y = f(1.0, 0.1)
    assert f(5.0, 0.1) == y


def test_reset_forgets_history():
    f = OneEuroFilter(1.0, 0.0)
    run(f, [0.0] * 10)
    f.reset()
    assert f(9.0, 100.0) == 9.0


def test_reset_to_value_restarts_there():
    f = OneEuroFilter(1.0, 0.0)
    f.reset(0.3, 10.0)
    assert f(0.9, 10.0) == 0.3  # same timestamp: still the restart value


def test_rejects_bad_cutoff():
    with pytest.raises(ValueError):
        OneEuroFilter(0.0, 0.5)
    f = OneEuroFilter()
    with pytest.raises(ValueError):
        f.configure(-1.0, 0.1)
    assert math.isfinite(f(0.1, 0.0))
