import math

import numpy as np
import pytest

from nodi.pose import matrix_to_pose, pose_to_matrix

D = math.radians


def test_identity_is_facing_the_camera():
    p = matrix_to_pose(np.eye(4))
    assert (p.yaw, p.pitch, p.roll) == pytest.approx((0, 0, 0))


@pytest.mark.parametrize("yaw", [-40, -15, 0, 10, 35])
@pytest.mark.parametrize("pitch", [-30, -5, 0, 12, 25])
def test_roundtrip(yaw, pitch):
    p = matrix_to_pose(pose_to_matrix(D(yaw), D(pitch)))
    assert p.yaw == pytest.approx(D(yaw))
    assert p.pitch == pytest.approx(D(pitch))


def test_turning_right_gives_positive_yaw():
    # The nose points towards camera -x when the user turns to *their* right
    # (the camera faces the user, so left/right are swapped). Verified against landmarks on
    # real photos; see README.
    m = np.eye(4)
    m[:3, 2] = [-math.sin(D(20)), 0, math.cos(D(20))]
    assert matrix_to_pose(m).yaw == pytest.approx(D(20))


def test_looking_up_gives_positive_pitch():
    m = np.eye(4)
    m[:3, 2] = [0, math.sin(D(10)), math.cos(D(10))]  # nose towards +y (up)
    assert matrix_to_pose(m).pitch == pytest.approx(D(10))


def test_roll_does_not_leak_into_yaw_pitch():
    p = matrix_to_pose(pose_to_matrix(D(10), D(-5), D(25)))
    assert p.yaw == pytest.approx(D(10))
    assert p.pitch == pytest.approx(D(-5))
    only_roll = matrix_to_pose(pose_to_matrix(0, 0, D(25)))
    assert only_roll.roll == pytest.approx(D(25))


def test_uniform_scale_in_matrix_is_ignored():
    m = pose_to_matrix(D(12), D(7))
    m[:3, :3] *= 8.5
    p = matrix_to_pose(m)
    assert (p.yaw, p.pitch) == pytest.approx((D(12), D(7)))


def test_accepts_3x3_and_rejects_garbage():
    assert matrix_to_pose(np.eye(3)).yaw == pytest.approx(0)
    with pytest.raises(ValueError):
        matrix_to_pose(np.zeros((4, 4)))
    with pytest.raises(ValueError):
        matrix_to_pose(np.eye(2))
