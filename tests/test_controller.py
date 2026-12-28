import math
import pathlib

import pytest

from conftest import DT, EXPECTED, SCREEN, TARGETS
from nodi.config import Config, OneEuroConfig
from nodi.controller import FACE_LOST_TIMEOUT, State
from nodi.cursor import VirtualCursor
from nodi.mapping import (
    DEFAULT_PITCH_HALF_RANGE,
    DEFAULT_YAW_HALF_RANGE,
    Calibration,
    Mapper,
)
from nodi.pose import Pose

W, H = SCREEN.width, SCREEN.height
CX, CY = (W - 1) / 2, (H - 1) / 2


def calibrated(make, config=None, **kw):
    ctrl, cursor, sim = make(config, calibrate=True, **kw)
    sim.calibrate()
    assert ctrl.state == State.RUNNING
    return ctrl, cursor, sim


# --- start-up: saved calibration, default range + initial neutral, --calibrate, --auto-recenter
def test_default_startup_with_saved_calibration_skips_5point_and_tracks_immediately(make):
    events = []
    saved = []
    cal = Calibration(0.05, -0.02, -0.30, 0.45, -0.25, 0.18)
    ctrl, cursor, sim = make(Config(calibration=cal), has_saved=True, events=events, saved=saved)
    assert ctrl.state == State.RUNNING
    assert ctrl.calibration_status == "Calibration: saved"
    assert not any(k.startswith(("calibration_", "recenter_")) for k, _ in events)
    assert saved == []  # loading saved calibration does not rewrite the file

    sim.hold(0.05, -0.02, 0.2)
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)
    sim.hold(0.45, -0.02, 2.0)
    assert cursor.position()[0] == pytest.approx(CX + 0.75 * (W - 1) / 2, abs=1.0)


def test_default_startup_without_saved_calibration_uses_default_range_and_first_stable_neutral(
    make,
):
    events = []
    saved = []
    ctrl, cursor, sim = make(has_saved=False, events=events, saved=saved)
    assert ctrl.state == State.RUNNING
    assert ctrl.calibration_status == "Calibration: default"
    assert ctrl.status == "Waiting for stable face…"

    # Missing face and moving head do not adopt neutral or move the cursor.
    sim.no_face(0.3)
    for i in range(10):
        sim.frame(Pose(-0.25 + 0.05 * i, 0.0))
    assert cursor.moves == []

    # First stable pose at (0.18, -0.07) is silently adopted as neutral with default half-ranges.
    neutral_yaw, neutral_pitch = 0.18, -0.07
    sim.hold(neutral_yaw, neutral_pitch, 0.8)
    assert ctrl.state == State.RUNNING
    assert ctrl.status == "Running"
    assert ctrl.calibration_status == "Calibration: default"
    assert not any(k.startswith(("calibration_", "recenter_")) for k, _ in events)
    assert saved == []  # unprompted initial neutral stays in-memory until an explicit recenter
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)

    cal = ctrl.config.calibration
    assert (cal.yaw_center, cal.pitch_center) == pytest.approx((neutral_yaw, neutral_pitch))
    assert cal.yaw_center - cal.yaw_min == pytest.approx(DEFAULT_YAW_HALF_RANGE)
    assert cal.yaw_max - cal.yaw_center == pytest.approx(DEFAULT_YAW_HALF_RANGE)
    assert cal.pitch_center - cal.pitch_min == pytest.approx(DEFAULT_PITCH_HALF_RANGE)
    assert cal.pitch_max - cal.pitch_center == pytest.approx(DEFAULT_PITCH_HALF_RANGE)

    # With the default gain 0.75, turning by the default half-ranges moves 75% of the way to
    # the edges; turning 1 / 0.75 times the half-range reaches the edges.
    sim.hold(neutral_yaw + DEFAULT_YAW_HALF_RANGE, neutral_pitch, 2.0)
    assert cursor.position()[0] == pytest.approx(CX + 0.75 * (W - 1) / 2, abs=1.0)
    sim.hold(neutral_yaw, neutral_pitch + DEFAULT_PITCH_HALF_RANGE, 2.0)
    assert cursor.position()[1] == pytest.approx(CY - 0.75 * (H - 1) / 2, abs=1.0)
    sim.hold(neutral_yaw + DEFAULT_YAW_HALF_RANGE / 0.75, neutral_pitch, 2.0)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=1.0)
    sim.hold(neutral_yaw, neutral_pitch + DEFAULT_PITCH_HALF_RANGE / 0.75, 2.0)
    assert cursor.position()[1] == pytest.approx(0.0, abs=1.0)


def test_pause_and_resume_before_initial_neutral_is_captured(make):
    ctrl, cursor, sim = make(has_saved=False)
    sim.no_face(0.2)
    ctrl.request_toggle_pause()
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.PAUSED and cursor.moves == []
    ctrl.request_toggle_pause()
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.RUNNING and cursor.moves == []  # still waiting for stability
    sim.hold(0.1, 0.0, 0.7)
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)


def test_cursor_does_not_move_until_calibration_is_finished(make):
    saved = []
    ctrl, cursor, sim = make(saved=saved, calibrate=True)
    assert ctrl.state == State.CALIBRATING
    while ctrl.state == State.CALIBRATING:
        assert cursor.moves == []
        key = ctrl._session.step.key
        sim.frame(Pose(*TARGETS[key]))
    assert ctrl.state == State.RUNNING
    assert cursor.moves == []  # finishing calibration itself does not move it either
    assert saved == [ctrl.config.calibration]
    assert ctrl.config.calibration.yaw_max == pytest.approx(EXPECTED.yaw_max)
    assert ctrl.calibration_status == "Calibration: saved"


def test_explicit_calibrate_runs_5point_even_when_saved_calibration_exists(make):
    saved = []
    old = Calibration(0.0, 0.0, -0.2, 0.2, -0.1, 0.1)
    ctrl, cursor, sim = make(Config(calibration=old), has_saved=True, calibrate=True, saved=saved)
    assert ctrl.state == State.CALIBRATING
    sim.calibrate()
    assert ctrl.state == State.RUNNING
    assert len(saved) == 1
    assert ctrl.config.calibration.yaw_max == pytest.approx(EXPECTED.yaw_max)


def test_nothing_moves_during_calibration_even_with_face_and_pause_ignored(make):
    ctrl, cursor, sim = make(calibrate=True)
    sim.hold(0.0, 0.0, 0.5)
    ctrl.request_pause()
    ctrl.request_toggle_pause()
    sim.hold(0.1, 0.1, 0.2)
    assert ctrl.state == State.CALIBRATING and cursor.moves == []


def test_use_saved_calibration_compat_alias_starts_running(make):
    cal = Calibration(0.0, 0.0, -0.3, 0.3, -0.2, 0.2)
    ctrl, cursor, sim = make(Config(calibration=cal), use_saved=True)
    assert ctrl.state == State.RUNNING
    sim.hold(0.0, 0.0, 0.2)
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)


# --- manual recenter & --auto-recenter
def test_manual_recenter_updates_only_neutral_preserves_range_and_saves(make):
    saved = []
    events = []
    # Asymmetric saved calibration: left=0.35, right=0.40, down=0.23, up=0.20 around (0.05, -0.02)
    initial = Calibration(
        yaw_center=0.05,
        pitch_center=-0.02,
        yaw_min=-0.30,
        yaw_max=0.45,
        pitch_min=-0.25,
        pitch_max=0.18,
    )
    cfg = Config(
        gain_x=1.4,
        gain_y=0.9,
        curve=1.3,
        one_euro=OneEuroConfig(min_cutoff=1.2, beta=5.0),
        calibration=initial,
    )
    ctrl, cursor, sim = make(
        cfg,
        has_saved=True,
        saved=saved,
        events=events,
        time_formatter=lambda: "19:55:00",
    )
    sim.hold(0.05, -0.02, 0.5)

    # Also introduce a resume offset first to confirm recenter clears it cleanly.
    ctrl.request_pause()
    sim.frame(Pose(0.05, -0.02))
    cursor.set_position(100.0, 100.0)
    ctrl.request_resume()
    sim.frame(Pose(0.05, -0.02))

    # User shifts chair/camera so screen center is now at (0.50, 0.15) -- past old yaw_max!
    ctrl.request_recenter()
    n_moves = len(cursor.moves)
    sim.hold(0.50, 0.15, 0.4)
    assert ctrl.state == State.RECENTERING
    assert len(cursor.moves) == n_moves  # cursor halted while sampling
    ctrl.request_pause()  # pause ignored while recentering
    ctrl.request_toggle_pause()

    sim.hold(0.50, 0.15, 0.8)  # total 1.2 s > 1.0 s recenter hold
    assert ctrl.state == State.RUNNING
    assert ctrl.calibration_status == "Calibration: last recenter 19:55:00"
    assert any(k == "recenter_start" for k, _ in events)
    assert any(k == "recenter_done" for k, _ in events)

    cal = ctrl.config.calibration
    assert (cal.yaw_center, cal.pitch_center) == pytest.approx((0.50, 0.15))
    assert cal.yaw_center - cal.yaw_min == pytest.approx(0.35)
    assert cal.yaw_max - cal.yaw_center == pytest.approx(0.40)
    assert cal.pitch_center - cal.pitch_min == pytest.approx(0.23)
    assert cal.pitch_max - cal.pitch_center == pytest.approx(0.20)
    assert saved == [cal]

    # gain, curve and One Euro parameters are untouched.
    assert (ctrl.mapper.gain_x, ctrl.mapper.gain_y, ctrl.mapper.curve) == (1.4, 0.9, 1.3)
    assert (ctrl._fx.min_cutoff, ctrl._fx.beta) == (1.2, 5.0)

    # Looking at the new neutral puts the cursor at the screen center; asymmetric edges still map.
    sim.hold(0.50, 0.15, 1.0)
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)
    sim.hold(0.50 + 0.40 / 1.4, 0.15, 2.0)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=1.0)


def test_simple_calibration_sets_neutral_and_default_range_around_center_and_saves(make):
    saved = []
    events = []
    # Start from a narrow, asymmetric 5-point calibration so we can prove simple calibration
    # resets the angular range to ±DEFAULT_YAW_HALF_RANGE / ±DEFAULT_PITCH_HALF_RANGE
    # (unlike recenter, which preserves the old asymmetric spans).
    asymmetric = Calibration(
        yaw_center=-0.10,
        pitch_center=0.05,
        yaw_min=-0.25,  # left span 0.15
        yaw_max=0.35,  # right span 0.45
        pitch_min=-0.05,  # down span 0.10
        pitch_max=0.35,  # up span 0.30
    )
    ctrl, cursor, sim = make(
        Config(gain_x=1.0, gain_y=1.0, calibration=asymmetric),
        has_saved=True,
        saved=saved,
        events=events,
        time_formatter=lambda: "20:25:00",
    )
    sim.hold(-0.10, 0.05, 0.3)

    # Trigger Simple calibration while looking at screen center (0.22, -0.06).
    ctrl.request_simple_calibrate()
    n_moves = len(cursor.moves)
    sim.hold(0.22, -0.06, 0.5)
    assert ctrl.state == State.SIMPLE_CALIBRATING
    assert ctrl.status.startswith("Simple calibrating:")
    assert len(cursor.moves) == n_moves  # cursor halted while measuring
    ctrl.request_pause()  # pause ignored while measuring
    ctrl.request_toggle_pause()

    sim.hold(0.22, -0.06, 0.9)  # total 1.4 s >= 1.2 s simple calibration hold
    assert ctrl.state == State.RUNNING
    assert ctrl.calibration_status == "Calibration: last simple 20:25:00"
    assert any(k == "simple_calibration_start" for k, _ in events)
    assert any(k == "simple_calibration_done" for k, _ in events)

    cal = ctrl.config.calibration
    assert (cal.yaw_center, cal.pitch_center) == pytest.approx((0.22, -0.06))
    assert cal.yaw_min == pytest.approx(0.22 - DEFAULT_YAW_HALF_RANGE)
    assert cal.yaw_max == pytest.approx(0.22 + DEFAULT_YAW_HALF_RANGE)
    assert cal.pitch_min == pytest.approx(-0.06 - DEFAULT_PITCH_HALF_RANGE)
    assert cal.pitch_max == pytest.approx(-0.06 + DEFAULT_PITCH_HALF_RANGE)
    assert saved == [cal]

    # Screen center and edges now follow the new symmetric range around (0.22, -0.06).
    sim.hold(0.22, -0.06, 0.5)
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)
    sim.hold(0.22 - DEFAULT_YAW_HALF_RANGE, -0.06, 2.0)
    assert cursor.position()[0] == pytest.approx(0.0, abs=1.0)
    sim.hold(0.22 + DEFAULT_YAW_HALF_RANGE, -0.06, 2.0)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=1.0)


def test_simple_calibration_respects_custom_half_ranges_in_config(make):
    saved = []
    cfg = Config(yaw_half_range=0.45, pitch_half_range=0.28)
    ctrl, cursor, sim = make(cfg, simple_calibrate=True, saved=saved)
    assert ctrl.state == State.SIMPLE_CALIBRATING
    sim.hold(0.10, 0.04, 1.4)
    assert ctrl.state == State.RUNNING
    expected = Calibration.from_center(0.10, 0.04, yaw_half_range=0.45, pitch_half_range=0.28)
    assert saved == [expected]


def test_auto_recenter_waits_for_stable_face_cues_1_5s_and_saves(make):
    saved = []
    events = []
    cal = Calibration(0.0, 0.0, -0.30, 0.40, -0.18, 0.22)
    ctrl, cursor, sim = make(
        Config(calibration=cal),
        has_saved=True,
        auto_recenter=True,
        saved=saved,
        events=events,
        time_formatter=lambda: "20:00:00",
    )
    assert ctrl.state == State.RECENTERING

    # 1. No face + moving head: no "center" cue yet, cursor never touched.
    sim.no_face(0.7)
    for i in range(12):
        sim.frame(Pose(-0.3 + 0.05 * i, 0.0))
    assert not any(k == "recenter_cue" for k, _ in events)
    assert cursor.moves == []

    # 2. Face stabilizes at (0.20, -0.05) -> triggers the 1.5 s "center" cue.
    while not any(k == "recenter_cue" for k, _ in events):
        sim.frame(Pose(0.20, -0.05))
        assert sim.t < 110.0
    assert ctrl.status == "Auto-recenter: Look at the CENTER of the screen"
    cue_events = [info for k, info in events if k == "recenter_cue"]
    assert len(cue_events) == 1 and cue_events[0]["voice"] == "center"

    # 3. User looks at center (-0.08, 0.03) during the 1.5 s window.
    # At 1.2 s it must still be sampling (not finished early).
    sim.hold(-0.08, 0.03, 1.2)
    assert ctrl.state == State.RECENTERING and cursor.moves == []
    sim.hold(-0.08, 0.03, 0.4)  # total 1.6 s >= 1.5 s
    assert ctrl.state == State.RUNNING
    assert ctrl.calibration_status == "Calibration: last recenter 20:00:00"
    assert len(saved) == 1
    assert (saved[0].yaw_center, saved[0].pitch_center) == pytest.approx((-0.08, 0.03))
    # Preserved the saved asymmetric ranges (-0.30 / +0.40, -0.18 / +0.22).
    assert saved[0].yaw_center - saved[0].yaw_min == pytest.approx(0.30)
    assert saved[0].yaw_max - saved[0].yaw_center == pytest.approx(0.40)

    sim.hold(-0.08, 0.03, 0.5)
    assert cursor.position() == pytest.approx((CX, CY), abs=1.0)


@pytest.mark.parametrize("auto_recenter", [False, True])
def test_face_return_and_large_pose_jumps_never_auto_recenter(make, auto_recenter):
    saved = []
    events = []
    ctrl, cursor, sim = make(
        has_saved=False,
        auto_recenter=auto_recenter,
        saved=saved,
        events=events,
    )
    # Complete initial startup (either silent first stable neutral or --auto-recenter).
    sim.hold(0.05, -0.02, 2.5)
    assert ctrl.state == State.RUNNING
    cal_after_startup = ctrl.config.calibration
    saved_after_startup = list(saved)
    events.clear()

    # Lose face long enough to enter FACE_LOST, then return pointing far away and hold steady.
    sim.no_face(FACE_LOST_TIMEOUT + 1.0)
    assert ctrl.state == State.FACE_LOST
    sim.hold(-0.28, 0.16, 2.5)
    assert ctrl.state == State.RUNNING
    assert ctrl.config.calibration == cal_after_startup
    assert saved == saved_after_startup
    assert not any(k.startswith("recenter_") for k, _ in events)

    # Abruptly turn head to another extreme and hold steady -> still no auto-recenter.
    sim.hold(0.35, -0.18, 2.5)
    assert ctrl.config.calibration == cal_after_startup
    assert saved == saved_after_startup
    assert not any(k.startswith("recenter_") for k, _ in events)


# --- mapping
def test_synthetic_sequence_is_mapped_through_calibration(make):
    ctrl, cursor, sim = calibrated(make, Config(gain_x=1.0, gain_y=1.0))
    yc, pc = TARGETS["center"]
    r = sim.hold(yc, pc, 1.5)
    assert r.target == pytest.approx((CX, CY), abs=1.0)
    sim.hold(*TARGETS["left"], 2.0)
    assert cursor.position()[0] == pytest.approx(0.0, abs=1.0)
    sim.hold(*TARGETS["right"], 2.0)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=1.0)
    sim.hold(*TARGETS["up"], 2.0)
    assert cursor.position()[1] == pytest.approx(0.0, abs=1.0)
    sim.hold(*TARGETS["down"], 2.0)
    assert cursor.position()[1] == pytest.approx(H - 1, abs=1.0)


def test_cursor_never_leaves_the_screen_even_with_wild_poses(make):
    ctrl, cursor, sim = calibrated(make)
    for yaw, pitch in [(5, 5), (-5, -5), (math.pi, 0), (0, -math.pi)]:
        sim.hold(yaw, pitch, 0.5)
    assert cursor.moves
    for x, y in cursor.moves:
        assert 0 <= x <= W - 1 and 0 <= y <= H - 1


def test_gain_and_curve_from_config_are_used(make):
    ctrl, cursor, sim = calibrated(make, Config(gain_x=2.0, curve=2.0))
    # reuse the same calibration the session produced
    yaw = EXPECTED.yaw_center + 0.5 * (EXPECTED.yaw_max - EXPECTED.yaw_center)
    sim.hold(yaw, EXPECTED.pitch_center, 3.0)
    expected = Mapper(ctrl.config.calibration, 2.0, 1.0, 2.0).to_screen(
        yaw, EXPECTED.pitch_center, W, H
    )
    assert cursor.position()[0] == pytest.approx(expected[0], abs=1.0)
    assert cursor.position()[0] == pytest.approx(CX + (W - 1) / 2 * 1.0, abs=1.0)  # (0.5*2)^2 = 1


def test_smoothing_lags_then_settles(make):
    ctrl, cursor, sim = calibrated(
        make,
        Config(gain_x=1.0, gain_y=1.0, one_euro=OneEuroConfig(min_cutoff=1.0, beta=0.0)),
    )
    sim.hold(*TARGETS["center"], 1.0)
    first = sim.hold(*TARGETS["right"], DT)  # one frame after a jump
    assert cursor.position()[0] < W - 1 - 50  # not there yet
    sim.hold(*TARGETS["right"], 4.0)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=2.0)
    assert first.state == State.RUNNING


def test_tiny_jitter_does_not_warp(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 2.0)
    n = len(cursor.moves)
    sim.hold(TARGETS["center"][0] + 1e-6, TARGETS["center"][1], 1.0)
    assert len(cursor.moves) == n


# --- face loss
def test_no_face_holds_position_without_jumping(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["left"], 2.0)
    pos = cursor.position()
    n = len(cursor.moves)
    sim.no_face(FACE_LOST_TIMEOUT - 0.2)
    assert ctrl.state == State.RUNNING and cursor.position() == pos
    sim.no_face(1.0)
    assert ctrl.state == State.FACE_LOST
    assert cursor.position() == pos and len(cursor.moves) == n


def test_face_return_resumes_from_where_the_cursor_was(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["left"], 2.0)
    pos = cursor.position()
    sim.no_face(1.0)
    assert ctrl.state == State.FACE_LOST
    # the head comes back pointing somewhere totally different
    first = sim.frame(Pose(*TARGETS["right"]))
    assert ctrl.state == State.RUNNING
    assert first.target == pytest.approx(pos, abs=1.0)  # no jump
    assert cursor.position() == pytest.approx(pos, abs=1.0)


def test_short_face_dropout_does_not_pause(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 1.0)
    sim.no_face(0.2)
    sim.hold(*TARGETS["center"], 0.5)
    assert ctrl.state == State.RUNNING


# --- pause / resume
def test_paused_means_no_movement_at_all(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 1.0)
    ctrl.request_pause()
    n = len(cursor.moves)
    sim.hold(*TARGETS["right"], 2.0)
    assert ctrl.state == State.PAUSED
    assert len(cursor.moves) == n


def test_pause_takes_effect_immediately_not_next_frame(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 1.0)
    ctrl.request_pause()  # no frame processed in between
    n = len(cursor.moves)
    # even a frame that would move the cursor must not (state change is processed first, but
    # the halt flag already blocks the warp)
    ctrl._track(Pose(*TARGETS["right"]), sim.t + 1)
    assert len(cursor.moves) == n


def test_resume_continues_from_current_cursor_without_jump(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 1.0)
    ctrl.request_pause()
    sim.hold(*TARGETS["left"], 1.0)
    cursor.set_position(700.0, 100.0)  # user used the physical mouse meanwhile
    ctrl.request_resume()
    first = sim.frame(Pose(*TARGETS["left"]))  # head is somewhere else than at pause time
    assert ctrl.state == State.RUNNING
    assert first.target == pytest.approx((700.0, 100.0), abs=1.0)
    sim.hold(*TARGETS["left"], 1.0)
    assert cursor.position() == pytest.approx((700.0, 100.0), abs=2.0)  # still, no drift


def test_after_resume_head_motion_moves_relative_to_the_resume_point(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 1.0)
    ctrl.request_pause()
    sim.hold(*TARGETS["center"], 0.2)
    cursor.set_position(300.0, 300.0)
    ctrl.request_resume()
    sim.hold(*TARGETS["center"], 1.0)
    x0 = cursor.position()[0]
    # head turns a bit to the right: cursor goes right from 300, not to the absolute spot
    sim.hold(TARGETS["center"][0] + 0.05, TARGETS["center"][1], 3.0)
    assert 300.0 < cursor.position()[0] < x0 + 400


def test_offset_fades_so_the_screen_edges_are_reachable_again(make):
    ctrl, cursor, sim = calibrated(make, Config(gain_x=1.0, gain_y=1.0))
    sim.hold(*TARGETS["center"], 1.0)
    ctrl.request_pause()
    sim.hold(*TARGETS["center"], 0.1)
    cursor.set_position(100.0, 100.0)
    ctrl.request_resume()
    for _ in range(3):  # sweep left and right a few times
        sim.hold(*TARGETS["left"], 1.5)
        sim.hold(*TARGETS["right"], 1.5)
    sim.hold(*TARGETS["right"], 2.0)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=W * 0.03)
    sim.hold(*TARGETS["left"], 2.0)
    assert cursor.position()[0] == pytest.approx(0.0, abs=W * 0.03)


def test_toggle_pause_roundtrip(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 0.5)
    ctrl.request_toggle_pause()
    sim.frame(Pose(*TARGETS["center"]))
    assert ctrl.state == State.PAUSED
    ctrl.request_toggle_pause()
    sim.frame(Pose(*TARGETS["center"]))
    assert ctrl.state == State.RUNNING
    ctrl.request_toggle_pause()
    ctrl.request_toggle_pause()  # two presses between frames: ends up running again
    sim.frame(Pose(*TARGETS["center"]))
    assert ctrl.state == State.RUNNING


def test_pausing_while_face_is_lost_then_resuming(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["left"], 1.5)
    sim.no_face(1.0)
    assert ctrl.state == State.FACE_LOST
    ctrl.request_pause()
    sim.frame(Pose(*TARGETS["right"]))
    assert ctrl.state == State.PAUSED
    ctrl.request_resume()
    sim.frame(Pose(*TARGETS["right"]))
    assert ctrl.state == State.RUNNING


# --- stop / recalibrate / reload
def test_stop_means_cursor_never_moves_again(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 0.5)
    ctrl.stop()
    n = len(cursor.moves)
    sim.hold(*TARGETS["right"], 1.0)
    ctrl.request_resume()
    sim.hold(*TARGETS["left"], 1.0)
    assert len(cursor.moves) == n


def test_recalibrate_stops_cursor_and_calibrates_again(make):
    saved = []
    ctrl, cursor, sim = calibrated(make, saved=saved)
    sim.hold(*TARGETS["center"], 0.5)
    n = len(cursor.moves)
    ctrl.request_recalibrate()
    sim.hold(*TARGETS["right"], 0.2)
    assert ctrl.state == State.CALIBRATING and len(cursor.moves) == n
    new_targets = {k: (y * 0.5, p * 0.5) for k, (y, p) in TARGETS.items()}
    sim.calibrate(new_targets)
    assert ctrl.state == State.RUNNING and len(saved) == 2
    assert saved[1].yaw_max == pytest.approx(TARGETS["right"][0] * 0.5)


def test_reload_changes_gain_and_filter_live(make):
    ctrl, cursor, sim = calibrated(make)
    sim.hold(*TARGETS["center"], 1.0)
    new = Config(
        gain_x=3.0,
        gain_y=0.5,
        curve=1.5,
        one_euro=OneEuroConfig(2.0, 1.0),
        calibration=ctrl.config.calibration,
    )
    ctrl.request_reload(new)
    sim.hold(*TARGETS["center"], 0.1)
    assert (ctrl.mapper.gain_x, ctrl.mapper.gain_y, ctrl.mapper.curve) == (3.0, 0.5, 1.5)
    assert ctrl._fx.min_cutoff == 2.0 and ctrl._fx.beta == 1.0


def test_reload_during_calibration_keeps_the_running_calibration_session(make):
    ctrl, cursor, sim = make(calibrate=True)
    sim.hold(0.0, 0.0, 0.1)
    ctrl.request_reload(Config(gain_x=2.0))
    sim.calibrate()
    assert ctrl.state == State.RUNNING and ctrl.mapper.gain_x == 2.0
    assert ctrl.config.calibration.yaw_max == pytest.approx(EXPECTED.yaw_max)


def test_reload_without_saved_calibration_keeps_detected_initial_neutral(make):
    ctrl, cursor, sim = make(has_saved=False)
    sim.hold(0.15, -0.05, 0.8)
    detected = ctrl.config.calibration
    assert detected.yaw_center == pytest.approx(0.15)
    ctrl.request_reload(Config(gain_x=2.5), has_saved_calibration=False)
    sim.frame(Pose(0.15, -0.05))
    assert ctrl.mapper.gain_x == 2.5
    assert ctrl.config.calibration == detected
    assert ctrl.calibration_status == "Calibration: default"


def test_failing_save_does_not_break_the_app(make):
    def boom(cal):
        raise OSError("disk full")

    events = []
    ctrl, cursor, sim = make(events=events, calibrate=True)
    ctrl._save_calibration = boom
    sim.calibrate()
    assert ctrl.state == State.RUNNING
    assert any(kind == "error" for kind, _ in events)


def test_status_text_reflects_state(make):
    ctrl, cursor, sim = make(calibrate=True)
    sim.frame(None)
    assert ctrl.status.startswith("Calibrating")
    sim.calibrate()
    assert ctrl.status == "Running"
    ctrl.request_pause()
    sim.frame(None)
    assert ctrl.status == "Paused"
    ctrl.request_recenter()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.status.startswith("Recentering")


# --- safety
def test_virtual_cursor_clamps():
    c = VirtualCursor(SCREEN)
    c.move_to(-50, 9999)
    assert c.position() == (0.0, H - 1)


def test_source_never_synthesizes_clicks_drags_or_scrolls_except_optional_click_output():
    src_dir = pathlib.Path(__file__).parents[1] / "src/nodi"
    # Only the cursor backend can post ordinary motion. Button events stay in clicker.
    tracking_src = "\n".join(
        p.read_text() for p in src_dir.glob("*.py") if p.name != "clicker.py"
    )
    cursor_src = (src_dir / "cursor.py").read_text()
    for api in ("CGEventPost", "CGEventCreateMouseEvent"):
        assert tracking_src.count(api) == cursor_src.count(api) == 1
    assert "kCGEventMouseMoved" in cursor_src
    for forbidden in (
        "CGEventCreateScrollWheelEvent",
        "kCGEventLeftMouse",
        "kCGEventRightMouse",
        "kCGEventOtherMouse",
        "kCGEventScrollWheel",
        "CGEventPostToPid",
        "pyautogui",
        "AXUIElementPerformAction",
    ):
        assert forbidden not in tracking_src, forbidden
    assert "CGWarpMouseCursorPosition" in tracking_src
    # Click synthesis is isolated in clicker.py and supports left drags but no scrolling.
    clicker_src = (src_dir / "clicker.py").read_text()
    assert "CGEventPost" in clicker_src
    assert "CGEventCreateScrollWheelEvent" not in clicker_src
    assert "kCGEventLeftMouseDragged" in clicker_src
    assert "kCGEventScrollWheel" not in clicker_src
