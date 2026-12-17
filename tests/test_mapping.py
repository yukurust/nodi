import math

import pytest

from nodi.mapping import (
    DEFAULT_PITCH_HALF_RANGE,
    DEFAULT_YAW_HALF_RANGE,
    Calibration,
    Mapper,
    apply_curve,
    normalized_to_point,
    normalized_to_unbounded_point,
    point_to_normalized,
)

W, H = 1000.0, 600.0
CAL = Calibration(
    yaw_center=0.0, pitch_center=0.0, yaw_min=-0.4, yaw_max=0.2, pitch_min=-0.1, pitch_max=0.3
)  # asymmetric on purpose


def screen(m: Mapper, yaw: float, pitch: float):
    return m.to_screen(yaw, pitch, W, H)


def test_center_maps_to_screen_center():
    x, y = screen(Mapper(CAL), 0.0, 0.0)
    assert x == pytest.approx((W - 1) / 2)
    assert y == pytest.approx((H - 1) / 2)


def test_edges_map_to_screen_edges():
    m = Mapper(CAL)
    assert screen(m, -0.4, 0.0)[0] == pytest.approx(0.0)  # left
    assert screen(m, 0.2, 0.0)[0] == pytest.approx(W - 1)  # right
    assert screen(m, 0.0, 0.3)[1] == pytest.approx(0.0)  # up = top (y grows downwards)
    assert screen(m, 0.0, -0.1)[1] == pytest.approx(H - 1)  # down = bottom


def test_asymmetric_range_each_side_has_its_own_scale():
    m = Mapper(CAL)
    # halfway to the left edge (-0.2 of -0.4) and halfway to the right edge (0.1 of 0.2)
    left = screen(m, -0.2, 0)[0]
    right = screen(m, 0.1, 0)[0]
    assert left == pytest.approx((W - 1) / 4)
    assert right == pytest.approx((W - 1) * 3 / 4)


def test_clamped_outside_the_calibrated_range():
    m = Mapper(CAL)
    assert screen(m, -5.0, 5.0) == pytest.approx((0.0, 0.0))
    assert screen(m, 5.0, -5.0) == pytest.approx((W - 1, H - 1))


def test_normalized_keeps_growing_beyond_the_calibrated_range():
    m = Mapper(CAL)  # yaw_max = 0.2
    edge = m.normalized(0.2, 0.0)[0]
    beyond_1 = m.normalized(0.4, 0.0)[0]
    beyond_2 = m.normalized(0.6, 0.0)[0]
    assert edge == pytest.approx(1.0)
    assert beyond_1 == pytest.approx(1.5)
    assert beyond_2 == pytest.approx(2.0)
    assert beyond_2 > beyond_1 > edge


def test_offset_center_not_at_zero():
    cal = Calibration(
        yaw_center=0.1,
        pitch_center=-0.05,
        yaw_min=-0.2,
        yaw_max=0.4,
        pitch_min=-0.25,
        pitch_max=0.15,
    )
    x, y = Mapper(cal).to_screen(0.1, -0.05, W, H)
    assert (x, y) == pytest.approx(((W - 1) / 2, (H - 1) / 2))


def test_monotonic_and_right_is_positive_x():
    m = Mapper(CAL)
    xs = [screen(m, yaw / 100, 0)[0] for yaw in range(-40, 21)]
    assert xs == sorted(xs)
    assert xs[-1] > xs[0]


def test_origin_offset_for_displays_not_at_zero():
    x, y = Mapper(CAL).to_screen(0.0, 0.0, W, H, origin=(100.0, 50.0))
    assert x == pytest.approx(100 + (W - 1) / 2)
    assert y == pytest.approx(50 + (H - 1) / 2)


@pytest.mark.parametrize("gain", [0.5, 1.0, 2.0, 4.0])
def test_gain_scales_effective_range(gain):
    m = Mapper(CAL, gain_x=gain, gain_y=gain)
    # with gain g the edge is reached at (range / g)
    assert screen(m, 0.2 / gain, 0)[0] == pytest.approx(W - 1)
    assert screen(m, -0.4 / gain, 0)[0] == pytest.approx(0.0)
    assert screen(m, 0, 0.3 / gain)[1] == pytest.approx(0.0)


def test_gain_above_one_is_faster_below_one_is_slower():
    base = screen(Mapper(CAL), 0.05, 0)[0] - (W - 1) / 2
    fast = screen(Mapper(CAL, gain_x=2.0), 0.05, 0)[0] - (W - 1) / 2
    slow = screen(Mapper(CAL, gain_x=0.5), 0.05, 0)[0] - (W - 1) / 2
    assert slow < base < fast


def test_gain_axes_are_independent():
    m = Mapper(CAL, gain_x=2.0, gain_y=1.0)
    assert screen(m, 0.1, 0)[0] == pytest.approx(W - 1)
    assert screen(m, 0, 0.15)[1] == pytest.approx((H - 1) * 0.25)  # halfway up from the center


def test_curve_one_is_linear():
    assert apply_curve(0.3, 1.0) == pytest.approx(0.3)
    assert apply_curve(-0.3, 1.0) == pytest.approx(-0.3)


def test_curve_above_one_is_finer_at_center_same_at_edges():
    lin = Mapper(CAL, curve=1.0)
    cur = Mapper(CAL, curve=2.0)
    mid_lin = abs(screen(lin, 0.05, 0)[0] - (W - 1) / 2)
    mid_cur = abs(screen(cur, 0.05, 0)[0] - (W - 1) / 2)
    assert mid_cur < mid_lin
    assert screen(cur, 0.2, 0)[0] == pytest.approx(W - 1)
    assert screen(cur, -0.4, 0)[0] == pytest.approx(0.0)
    assert screen(cur, 0, 0)[0] == pytest.approx((W - 1) / 2)


def test_curve_is_symmetric_odd_function():
    assert apply_curve(-0.5, 2.0) == pytest.approx(-apply_curve(0.5, 2.0))
    assert apply_curve(0.5, 2.0) == pytest.approx(0.25)
    assert apply_curve(0.0, 3.0) == 0.0


def test_curve_below_one_is_coarser_at_center():
    assert apply_curve(0.1, 0.5) > 0.1


def test_normalized_point_roundtrip_and_clamp():
    x, y = normalized_to_point(0.25, 0.75, W, H, (10.0, 20.0))
    assert point_to_normalized(x, y, W, H, (10.0, 20.0)) == pytest.approx((0.25, 0.75))
    assert normalized_to_point(-3, 9, W, H) == (0.0, H - 1)
    assert normalized_to_unbounded_point(
        -0.5, 1.5, W, H, (10.0, 20.0)
    ) == pytest.approx((10.0 - 0.5 * (W - 1), 20.0 + 1.5 * (H - 1)))


def test_invalid_calibration_and_params_rejected():
    with pytest.raises(ValueError):
        Mapper(Calibration(yaw_min=0.0, yaw_max=0.0))
    with pytest.raises(ValueError):
        Mapper(Calibration(yaw_min=0.1))  # min above center
    with pytest.raises(ValueError):
        Mapper(CAL, gain_x=0)
    with pytest.raises(ValueError):
        Mapper(CAL, curve=-1)
    assert not Calibration(yaw_max=math.nan).is_valid()
    assert Calibration().is_valid()


def test_default_half_ranges_are_about_20_and_12_degrees():
    cal = Calibration()
    assert cal.yaw_max == DEFAULT_YAW_HALF_RANGE == -cal.yaw_min
    assert cal.pitch_max == DEFAULT_PITCH_HALF_RANGE == -cal.pitch_min
    assert math.degrees(DEFAULT_YAW_HALF_RANGE) == pytest.approx(20.0, abs=0.5)
    assert math.degrees(DEFAULT_PITCH_HALF_RANGE) == pytest.approx(12.0, abs=0.5)


def test_with_center_updates_neutral_and_preserves_asymmetric_ranges():
    # CAL has left=0.4, right=0.2, down=0.1, up=0.3 around (0, 0).
    # Shift neutral far past the old yaw_max=0.2 (simulating a big chair/camera shift).
    shifted = CAL.with_center(0.5, -0.25)
    assert shifted.is_valid()
    assert (shifted.yaw_center, shifted.pitch_center) == pytest.approx((0.5, -0.25))
    assert shifted.yaw_center - shifted.yaw_min == pytest.approx(0.4)
    assert shifted.yaw_max - shifted.yaw_center == pytest.approx(0.2)
    assert shifted.pitch_center - shifted.pitch_min == pytest.approx(0.1)
    assert shifted.pitch_max - shifted.pitch_center == pytest.approx(0.3)

    m = Mapper(shifted)
    assert screen(m, 0.5, -0.25) == pytest.approx(((W - 1) / 2, (H - 1) / 2))
    assert screen(m, 0.5 - 0.4, -0.25)[0] == pytest.approx(0.0)
    assert screen(m, 0.5 + 0.2, -0.25)[0] == pytest.approx(W - 1)
    assert screen(m, 0.5, -0.25 + 0.3)[1] == pytest.approx(0.0)
    assert screen(m, 0.5, -0.25 - 0.1)[1] == pytest.approx(H - 1)


def test_from_center_builds_symmetric_range_around_center():
    cal = Calibration.from_center(0.15, -0.08)
    assert cal.is_valid()
    assert (cal.yaw_center, cal.pitch_center) == pytest.approx((0.15, -0.08))
    assert cal.yaw_min == pytest.approx(0.15 - DEFAULT_YAW_HALF_RANGE)
    assert cal.yaw_max == pytest.approx(0.15 + DEFAULT_YAW_HALF_RANGE)
    assert cal.pitch_min == pytest.approx(-0.08 - DEFAULT_PITCH_HALF_RANGE)
    assert cal.pitch_max == pytest.approx(-0.08 + DEFAULT_PITCH_HALF_RANGE)

    custom = Calibration.from_center(0.1, 0.2, yaw_half_range=0.45, pitch_half_range=0.25)
    assert (custom.yaw_min, custom.yaw_max) == pytest.approx((-0.35, 0.55))
    assert (custom.pitch_min, custom.pitch_max) == pytest.approx((-0.05, 0.45))
