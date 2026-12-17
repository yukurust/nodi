"""Hold-to-slow fine mode: anchored scaling, clamping, release, state clearing, magnet, config."""

from dataclasses import replace

import pytest

from conftest import SCREEN
from nodi.config import DEFAULT_FINE_MODE_GAIN, Config, FineModeConfig, OneEuroConfig
from nodi.controller import FACE_LOST_TIMEOUT, State
from nodi.ipc import TRIGGER_ACTIONS, dispatch_command
from nodi.magnet import TargetElement
from nodi.mapping import Calibration
from nodi.pose import Pose

W, H = SCREEN.width, SCREEN.height
CENTER = ((W - 1) / 2, (H - 1) / 2)
# head pose yaw=0.1 with gain 1.0 over the default +/-0.35 rad yaw range
YAW_0_1_X = 0.5 * (W - 1) + (0.1 / 0.35) / 2 * (W - 1)


def _fast_config(**kwargs):
    base = dict(
        gain_x=1.0,
        gain_y=1.0,
        one_euro=OneEuroConfig(min_cutoff=100.0, beta=0.0),
        calibration=Calibration(),
    )
    base.update(kwargs)
    return Config(**base)


class FixedProvider:
    def __init__(self, elements):
        self.elements = list(elements)
        self.calls = 0

    def query(self, x, y, radius_px, screen, *, extra_point=None):
        self.calls += 1
        return list(self.elements)


def _begin_fine(ctrl, sim):
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active


# --- anchored scaling and release -------------------------------------------


def test_fine_mode_scales_motion_around_the_press_time_anchor(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    assert cursor.position() == pytest.approx(CENTER, abs=0.5)
    anchor_cursor = cursor.position()

    _begin_fine(ctrl, sim)
    assert cursor.position() == pytest.approx(anchor_cursor, abs=0.5)
    assert ctrl.fine_status == "Fine: on"

    last = sim.hold(0.1, 0.0, 1.5)
    # Default fine gain 0.4: move only 40% of the normal absolute displacement.
    expected_x = anchor_cursor[0] + (YAW_0_1_X - CENTER[0]) * DEFAULT_FINE_MODE_GAIN
    assert cursor.position()[0] == pytest.approx(expected_x, abs=1.0)
    assert cursor.position()[1] == pytest.approx(anchor_cursor[1], abs=1.0)
    assert last.fine is True
    assert last.target == pytest.approx((expected_x, anchor_cursor[1]), abs=0.5)
    # Definitely not at the normal absolute position.
    assert cursor.position()[0] < YAW_0_1_X - 50


def test_fine_mode_clamps_to_the_screen_bounds(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(-0.35, 0.0, 0.5)  # raw target at the left edge
    cursor.set_position(W - 1, CENTER[1])  # pretend the cursor sits at the right edge

    _begin_fine(ctrl, sim)
    last = sim.hold(0.0, 0.0, 1.0)  # anchor target=left edge -> fine wants > right edge
    assert last.target[0] == pytest.approx(W - 1.0)
    assert cursor.position()[0] == pytest.approx(W - 1.0)
    for x, y in cursor.moves:
        assert 0.0 <= x <= W - 1 and 0.0 <= y <= H - 1

    # Release, then check the left/top clamp with a cursor near the origin.
    ctrl.request_fine_mode_off()
    sim.frame(Pose(0.0, 0.0))
    assert not ctrl.fine_active
    sim.hold(0.0, 0.0, 0.3)
    cursor.set_position(10.0, 10.0)
    _begin_fine(ctrl, sim)
    last = sim.hold(-0.35, 0.0, 1.5)
    assert last.target[0] == pytest.approx(0.0)
    assert cursor.position()[0] == pytest.approx(0.0)
    assert cursor.position()[1] == pytest.approx(10.0, abs=1.0)


def test_fine_mode_reaches_screen_edges_beyond_calibrated_range(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    anchor_cursor = cursor.position()
    _begin_fine(ctrl, sim)

    xs = []
    # 0.5 and 0.8 rad are both past the default 0.35 rad calibration edge; the fine
    # displacement must keep growing instead of saturating with the clamped mapping.
    for yaw in (0.5, 0.8, 1.2):
        last = sim.hold(yaw, 0.0, 0.8)
        assert last.fine is True
        xs.append(cursor.position()[0])
    assert xs[0] < xs[1] < xs[2]
    assert xs[2] == pytest.approx(W - 1, abs=1.0)
    assert cursor.position()[1] == pytest.approx(anchor_cursor[1], abs=1.0)

    # The same continuous target works vertically: look well above the calibrated range.
    sim.hold(0.0, 1.0, 0.8)
    assert cursor.position()[1] == pytest.approx(0.0, abs=1.0)


def test_fine_mode_from_edge_anchor_can_cross_the_whole_screen(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.35, 0.0, 0.5)
    assert cursor.position()[0] == pytest.approx(W - 1, abs=1.0)

    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.35, 0.0))
    assert ctrl.fine_active
    assert cursor.position()[0] == pytest.approx(W - 1, abs=0.5)

    # From the right edge, turning far enough left must reach the left edge; the old
    # clamped mapping stopped partway (the invisible wall).
    last = sim.hold(-2.0, 0.0, 1.5)
    assert last.fine is True
    assert cursor.position()[0] == pytest.approx(0.0, abs=1.0)
    assert last.target[0] == pytest.approx(0.0)
    assert cursor.position()[1] == pytest.approx(CENTER[1], abs=1.0)


def test_fine_mode_release_outside_calibrated_range_returns_to_clamped_absolute(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    _begin_fine(ctrl, sim)
    sim.hold(0.8, 0.0, 0.8)
    assert ctrl.fine_active
    assert cursor.position()[0] < W - 2.0  # fine target has not saturated at the edge

    ctrl.request_fine_mode_off()
    released = sim.frame(Pose(0.8, 0.0))
    assert released.fine is False
    assert not ctrl.fine_active
    # Normal absolute mapping still clamps outside the calibrated range.
    assert released.target == pytest.approx((W - 1, CENTER[1]), abs=1.0)
    assert cursor.position() == pytest.approx((W - 1, CENTER[1]), abs=1.0)


def test_release_returns_to_absolute_mapping_immediately(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    _begin_fine(ctrl, sim)
    sim.hold(0.1, 0.0, 1.5)
    assert cursor.position()[0] < YAW_0_1_X - 50

    ctrl.request_fine_mode_off()
    released = sim.frame(Pose(0.1, 0.0))
    assert released.fine is False
    assert not ctrl.fine_active
    assert ctrl.fine_status == "Fine: off"
    # One frame after release the target is the normal absolute mapped point, with no easing.
    assert released.target == pytest.approx((YAW_0_1_X, CENTER[1]), abs=1.0)
    assert cursor.position() == pytest.approx((YAW_0_1_X, CENTER[1]), abs=1.0)

    follow = sim.frame(Pose(0.1, 0.0))
    assert follow.fine is False
    assert cursor.position() == pytest.approx((YAW_0_1_X, CENTER[1]), abs=1.0)


def test_fine_mode_on_is_idempotent_and_does_not_reanchor(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    anchor_cursor = cursor.position()
    _begin_fine(ctrl, sim)
    sim.hold(0.05, 0.0, 1.0)
    mid = cursor.position()

    # A repeated "on" (e.g. from a key repeat) must keep the original anchor.
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.05, 0.0))
    assert cursor.position() == pytest.approx(mid, abs=0.5)
    sim.hold(0.1, 0.0, 1.5)
    expected_x = anchor_cursor[0] + (YAW_0_1_X - CENTER[0]) * DEFAULT_FINE_MODE_GAIN
    assert cursor.position()[0] == pytest.approx(expected_x, abs=1.0)


# --- state clearing ----------------------------------------------------------


def test_pause_clears_fine_mode_and_it_does_not_come_back_on_resume(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    _begin_fine(ctrl, sim)
    sim.hold(0.1, 0.0, 1.0)
    assert ctrl.fine_active

    ctrl.request_pause()
    sim.frame(Pose(0.1, 0.0))
    assert ctrl.state == State.PAUSED
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"

    ctrl.request_resume()
    sim.hold(0.1, 0.0, 1.0)
    assert ctrl.state == State.RUNNING
    assert not ctrl.fine_active
    assert not ctrl.fine_requested


@pytest.mark.parametrize(
    "request_name,expected_state",
    [
        ("request_simple_calibrate", State.SIMPLE_CALIBRATING),
        ("request_recenter", State.RECENTERING),
        ("request_recalibrate", State.CALIBRATING),
    ],
)
def test_calibration_clears_fine_mode(make, request_name, expected_state):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    _begin_fine(ctrl, sim)
    assert ctrl.fine_active

    getattr(ctrl, request_name)()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == expected_state
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"


def test_no_face_clears_fine_mode_and_face_return_uses_normal_mapping(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    _begin_fine(ctrl, sim)
    sim.hold(0.1, 0.0, 1.0)
    assert ctrl.fine_active

    # A short dropout (still RUNNING) also clears fine mode completely.
    sim.frame(None)
    assert ctrl.state == State.RUNNING
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    assert ctrl.fine_status == "Fine: off"

    sim.hold(0.1, 0.0, 1.5)
    assert not ctrl.fine_active
    assert cursor.position() == pytest.approx((YAW_0_1_X, CENTER[1]), abs=1.0)

    # And a long dropout enters FACE_LOST with no fine state left.
    _begin_fine(ctrl, sim)
    sim.no_face(FACE_LOST_TIMEOUT + 0.2)
    assert ctrl.state == State.FACE_LOST
    assert not ctrl.fine_active
    assert not ctrl.fine_requested


def test_fine_mode_request_while_paused_or_disabled_is_ignored(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    ctrl.request_pause()
    sim.frame(Pose(0.0, 0.0))
    ctrl.request_fine_mode_on()
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.state == State.PAUSED
    assert not ctrl.fine_active
    assert not ctrl.fine_requested
    ctrl.request_resume()
    sim.hold(0.0, 0.0, 0.5)
    assert not ctrl.fine_active

    disabled = _fast_config(fine_mode=FineModeConfig(enabled=False))
    off, off_cursor, off_sim = make(disabled, has_saved=True)
    off_sim.hold(0.0, 0.0, 0.5)
    off.request_fine_mode_on()
    off_sim.hold(0.1, 0.0, 1.0)
    assert not off.fine_active
    assert off_cursor.position()[0] == pytest.approx(YAW_0_1_X, abs=1.0)


# --- magnet interaction ------------------------------------------------------


def test_fine_mode_suppresses_magnet_and_magnet_resumes_after_release(make):
    button = TargetElement(508.0, 280.0, 40.0, 24.0, role="AXButton", key="near")
    assert button.snap_point(SCREEN) == (528.0, 292.0)

    provider = FixedProvider([button])
    ctrl, cursor, sim = make(_fast_config(), has_saved=True, ax_provider=provider)
    # First sample has no speed, so no snap yet.
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet.locked_target is None
    calls_before = provider.calls

    _begin_fine(ctrl, sim)
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.fine_active
    assert ctrl.magnet.locked_target is None
    assert provider.calls == calls_before  # no new AX queries while fine mode is held
    snapped_size = (
        CENTER[0] + (button.snap_point(SCREEN)[0] - CENTER[0]) * 0.5,
        CENTER[1] + (button.snap_point(SCREEN)[1] - CENTER[1]) * 0.5,
    )
    assert cursor.position() == pytest.approx(CENTER, abs=1.0)
    assert cursor.position() != pytest.approx(snapped_size, abs=1.0)

    # Release returns to the raw absolute coordinate first.
    ctrl.request_fine_mode_off()
    released = sim.frame(Pose(0.0, 0.0))
    assert released.target == pytest.approx(CENTER, abs=1.0)
    assert released.snapped is False
    assert not ctrl.fine_active

    # Afterwards the magnet works normally again.
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.magnet.locked_target is not None
    assert cursor.position() == pytest.approx(snapped_size, abs=1.0)


def test_entering_fine_mode_drops_an_existing_magnet_lock(make):
    button = TargetElement(508.0, 280.0, 40.0, 24.0, role="AXButton", key="near")
    ctrl, cursor, sim = make(_fast_config(), has_saved=True, ax_provider=FixedProvider([button]))
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.magnet.locked_target is not None

    _begin_fine(ctrl, sim)
    assert ctrl.fine_active
    assert ctrl.magnet.locked_target is None
    assert ctrl.fine_active and not ctrl.magnet_status.startswith("Magnet: on, snapped")


# --- config reload, IPC, hotkey, menu ---------------------------------------


def test_reload_updates_fine_gain_and_can_disable_it(make):
    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.5)
    anchor_cursor = cursor.position()
    _begin_fine(ctrl, sim)
    sim.hold(0.1, 0.0, 1.5)
    expected_default = anchor_cursor[0] + (YAW_0_1_X - CENTER[0]) * DEFAULT_FINE_MODE_GAIN
    assert cursor.position()[0] == pytest.approx(expected_default, abs=1.0)

    half = replace(ctrl.config, fine_mode=FineModeConfig(enabled=True, gain=0.5))
    ctrl.request_reload(half, has_saved_calibration=True)
    sim.hold(0.1, 0.0, 0.5)
    expected_half = anchor_cursor[0] + (YAW_0_1_X - CENTER[0]) * 0.5
    assert cursor.position()[0] == pytest.approx(expected_half, abs=1.0)

    disabled = replace(ctrl.config, fine_mode=FineModeConfig(enabled=False, gain=0.5))
    ctrl.request_reload(disabled, has_saved_calibration=True)
    sim.hold(0.1, 0.0, 0.5)
    assert not ctrl.fine_active
    assert ctrl.fine_status == "Fine: off"

    ctrl.request_fine_mode_on()
    sim.hold(0.1, 0.0, 0.5)
    assert not ctrl.fine_active


def test_ipc_fine_triggers_and_status(make):
    assert {"fine-on", "fine-off", "toggle-fine"} <= set(TRIGGER_ACTIONS)
    from nodi.cli import build_trigger_parser

    assert build_trigger_parser().parse_args(["fine-on"]).action == "fine-on"

    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.3)
    assert "Fine: off" in dispatch_command(ctrl, "status")

    assert dispatch_command(ctrl, "fine-on") == "ok: fine mode enabled"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active
    assert "Fine: on" in dispatch_command(ctrl, "status")

    assert dispatch_command(ctrl, "fine-off") == "ok: fine mode disabled"
    sim.frame(Pose(0.0, 0.0))
    assert not ctrl.fine_active
    assert "Fine: off" in dispatch_command(ctrl, "status")

    assert dispatch_command(ctrl, "toggle-fine") == "ok: toggled fine mode"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.fine_active
    assert dispatch_command(ctrl, "toggle-fine") == "ok: toggled fine mode"
    sim.frame(Pose(0.0, 0.0))
    assert not ctrl.fine_active


def test_menu_shows_fine_status_and_hotkey_hold_release(tmp_path, make):
    from nodi.app import NodiApp
    from nodi.config import config_from_dict
    from nodi.hotkey import FINE_MODE_HOTKEY_KEYCODE, FLAG_COMMAND, FLAG_CONTROL, FLAG_OPTION

    ctrl, cursor, sim = make(_fast_config(), has_saved=True)
    sim.hold(0.0, 0.0, 0.3)

    class Loop:
        stopped = False

    app = NodiApp(ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True))
    assert app._fine_status_item.title == "Fine: off"
    all3 = FLAG_CONTROL | FLAG_OPTION | FLAG_COMMAND

    assert app._hotkey.dispatch(FINE_MODE_HOTKEY_KEYCODE, all3) == "fine_mode"
    sim.frame(Pose(0.0, 0.0))
    app._first_tick = False
    app._tick(None)
    assert ctrl.fine_active
    assert app._fine_status_item.title == "Fine: on"
    assert "Fine: on" in app._status_item.title

    # Key repeat is ignored by the hotkey layer, release turns fine mode off.
    assert app._hotkey.dispatch(FINE_MODE_HOTKEY_KEYCODE, all3, is_repeat=True) is None
    assert app._hotkey.dispatch_key_up(FINE_MODE_HOTKEY_KEYCODE, all3) == "fine_mode_off"
    sim.frame(Pose(0.0, 0.0))
    app._tick(None)
    assert not ctrl.fine_active
    assert app._fine_status_item.title == "Fine: off"

    reloaded = config_from_dict(
        {"hotkeys": {"fine_mode": "F20"}, "fine_mode": {"gain": 0.5}}
    )
    app._reload_config = lambda: (reloaded, True)
    app._on_reload(None)
    sim.frame(Pose(0.0, 0.0))
    app._tick(None)
    assert app._hotkey.bindings.fine_mode.label == "F20"
    assert ctrl.config.fine_mode.gain == 0.5
