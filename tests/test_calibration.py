import pytest

from conftest import DT, EXPECTED, TARGETS, fast_session
from nodi.calibration import (
    AUTO_RECENTER_HOLD_SECONDS,
    RECENTER_HOLD_SECONDS,
    STEPS,
    CalibrationSession,
    PoseStabilizer,
    RecenterSession,
    build_calibration,
)
from nodi.mapping import Calibration
from nodi.pose import Pose


def drive(session, pose_for_step, max_frames=5000, t0=0.0):
    t = t0
    for _ in range(max_frames):
        if session.done:
            return t
        t += DT
        session.update(pose_for_step(session.step.key), t)
    raise AssertionError("did not finish")


def test_steps_are_center_left_right_up_down():
    assert [s.key for s in STEPS] == ["center", "left", "right", "up", "down"]


def test_default_timing_is_3s_prep_1_5s_hold():
    s = CalibrationSession()
    assert s.prep_seconds == 3.0 and s.hold_seconds == 1.5


def test_full_run_yields_expected_calibration():
    s = fast_session(None)
    drive(s, lambda k: Pose(*TARGETS[k]))
    for name, value in EXPECTED.as_dict().items():
        assert getattr(s.result, name) == pytest.approx(value)


def test_median_ignores_outliers():
    s = fast_session(None)
    n = {"i": 0}

    def pose(key):
        yaw, pitch = TARGETS[key]
        n["i"] += 1
        if n["i"] % 7 == 0:  # occasional wild frame
            yaw += 3.0
        return Pose(yaw, pitch)

    drive(s, pose)
    assert s.result.yaw_max == pytest.approx(TARGETS["right"][0], abs=0.01)
    assert s.result.yaw_min == pytest.approx(TARGETS["left"][0], abs=0.01)


def test_prep_time_is_not_sampled():
    """What the head does while getting into position must not leak into the result."""
    s = CalibrationSession(None, prep_seconds=1.0, hold_seconds=0.5, min_samples=3)
    t = 0.0
    seen_hold = False
    events = []
    s._emit = lambda kind, **i: events.append(kind)
    while not s.done:
        t += DT
        in_prep = not events or events[-1] in ("step", "retry", "failed")
        key = s.step.key
        yaw, pitch = TARGETS[key]
        # garbage during prep, real value during hold
        s.update(Pose(9.9, 9.9) if in_prep else Pose(yaw, pitch), t)
        seen_hold |= not in_prep
        assert t < 100
    assert seen_hold
    assert s.result.yaw_max == pytest.approx(TARGETS["right"][0])


def test_step_repeats_when_face_missing_during_hold():
    events = []
    s = CalibrationSession(lambda k, **i: events.append(k), 0.3, 0.3, 3)
    t = 0.0
    # center step: no face at all for a while
    while "retry" not in events:
        t += DT
        s.update(None, t)
        assert t < 20
    assert s.step.key == "center" and not s.done
    drive(s, lambda k: Pose(*TARGETS[k]), t0=t)
    assert s.done


def test_unusable_result_restarts_instead_of_finishing():
    events = []
    s = CalibrationSession(lambda k, **i: events.append(k), 0.3, 0.3, 3)
    # the head never moves => no range => failed, restart from the first step
    t = 0.0
    while "failed" not in events:
        t += DT
        s.update(Pose(0.0, 0.0), t)
        assert t < 60
    assert not s.done and s.step.key == "center" and s.error
    drive(s, lambda k: Pose(*TARGETS[k]), t0=t)
    assert s.done


def test_events_order():
    events = []
    s = CalibrationSession(lambda k, **i: events.append(k), 0.3, 0.3, 3)
    drive(s, lambda k: Pose(*TARGETS[k]))
    assert events[0] == "step"
    assert events.count("step") == 5 and events.count("hold") == 5
    assert events[-1] == "done"


def test_build_calibration_uses_the_right_axis_of_each_step():
    cal = build_calibration(
        {
            "center": (0.1, 0.2),
            "left": (-0.5, 9.0),
            "right": (0.6, 9.0),
            "up": (9.0, 0.7),
            "down": (9.0, -0.4),
        }
    )
    assert cal == Calibration(0.1, 0.2, -0.5, 0.6, -0.4, 0.7)


def test_pose_stabilizer_rejects_motion_and_locks_once_steady():
    stab = PoseStabilizer(window_seconds=0.5, min_samples=10, max_spread=0.05)
    t = 0.0
    # Sweeping head across 0.4 rad over 0.8 s -> never stable
    for i in range(round(0.8 / DT)):
        t += DT
        assert stab.update(Pose(-0.2 + 0.02 * i, 0.0), t) is None
    # Now hold steady at (0.12, -0.04) for ~0.6 s -> locks in
    got = None
    for _ in range(round(0.6 / DT)):
        t += DT
        got = stab.update(Pose(0.12, -0.04), t)
        if got is not None:
            break
    assert got == pytest.approx((0.12, -0.04))


def test_pose_stabilizer_resets_after_face_dropout():
    stab = PoseStabilizer(window_seconds=0.5, min_samples=10, max_spread=0.05, max_gap=0.2)
    t = 0.0
    for _ in range(8):  # < 0.5 s
        t += DT
        assert stab.update(Pose(0.1, 0.0), t) is None
    for _ in range(10):  # > 0.2 s without face
        t += DT
        assert stab.update(None, t) is None
    # One more frame is not enough; needs a fresh 0.5 s window
    t += DT
    assert stab.update(Pose(0.1, 0.0), t) is None


def test_manual_recenter_session_default_1s_and_median_ignores_outliers():
    events = []
    s = RecenterSession(lambda k, **i: events.append(k))
    assert s.hold_seconds == RECENTER_HOLD_SECONDS == 1.0
    t = 0.0
    i = 0
    while not s.done:
        t += DT
        i += 1
        yaw = 0.08 + (2.0 if i == 5 else 0.0)
        s.update(Pose(yaw, -0.03), t)
        assert t < 5.0
    assert t == pytest.approx(1.0 + DT, abs=2 * DT)
    assert s.result == pytest.approx((0.08, -0.03))
    assert events == ["start", "done"]


def test_manual_recenter_session_retries_when_face_missing():
    events = []
    s = RecenterSession(lambda k, **i: events.append(k), hold_seconds=0.3, min_samples=5)
    t = 0.0
    while "retry" not in events:
        t += DT
        s.update(None, t)
        assert t < 5.0
    assert not s.done
    while not s.done:
        t += DT
        s.update(Pose(0.04, 0.01), t)
        assert t < 10.0
    assert s.result == pytest.approx((0.04, 0.01))


def test_auto_recenter_session_waits_for_stability_then_cues_1_5s():
    events = []
    s = RecenterSession(
        lambda k, **i: events.append((k, i)),
        hold_seconds=AUTO_RECENTER_HOLD_SECONDS,
        wait_for_stable=True,
    )
    assert s.hold_seconds == 1.5
    t = 0.0
    # No face for 0.8 s -> still waiting, no cue yet
    for _ in range(round(0.8 / DT)):
        t += DT
        s.update(None, t)
    assert [k for k, _ in events] == ["waiting"]

    # Face stabilizes at (0.2, 0.0)
    while not any(k == "cue" for k, _ in events):
        t += DT
        s.update(Pose(0.2, 0.0), t)
        assert t < 5.0
    cue_t = t
    cue_info = dict(events[-1][1])
    assert cue_info["voice"] == "center"

    # User looks at center (-0.05, 0.02) during the 1.5 s cue window
    while not s.done:
        t += DT
        s.update(Pose(-0.05, 0.02), t)
        assert t < 10.0
    assert (t - cue_t) == pytest.approx(1.5, abs=2 * DT)
    assert s.result == pytest.approx((-0.05, 0.02))
