"""AX magnet snap: candidate filtering, hysteresis, speed gate, poll cache, and controller gates."""

import threading
import time
from dataclasses import replace

import pytest

from conftest import SCREEN as CTRL_SCREEN
from nodi.config import Config
from nodi.controller import FACE_LOST_TIMEOUT, State
from nodi.cursor import ScreenRect
from nodi.ipc import dispatch_command
from nodi.magnet import (
    MagnetSettings,
    MagnetSnapper,
    TargetElement,
    build_probe_points,
    is_valid_candidate_geometry,
    resolve_actionable_element,
    scan_with_adapter,
)
from nodi.pose import Pose

SCREEN = ScreenRect(0.0, 0.0, 1000.0, 800.0)
# Neutral head pose maps to this point on the controller test screen (1000x600).
CTRL_CENTER = ((CTRL_SCREEN.width - 1) / 2, (CTRL_SCREEN.height - 1) / 2)

# Button whose rectangle sits just to the right of CTRL_CENTER (distance about 8.5px,
# inside the default 10px acquire radius).
NEAR_BUTTON = TargetElement(508.0, 280.0, 40.0, 24.0, role="AXButton", key="near")


def _blend(raw, target, strength=0.5):
    return (
        raw[0] + (target[0] - raw[0]) * strength,
        raw[1] + (target[1] - raw[1]) * strength,
    )


def _settings(**overrides) -> MagnetSettings:
    base = {
        "enabled": True,
        "strength": 0.5,
        "radius_px": 10.0,
        "release_factor": 1.15,
        "poll_ms": 100.0,
        "require_slow": True,
        "max_speed_px_per_s": 40.0,
    }
    base.update(overrides)
    return MagnetSettings(**base)


class Node:
    def __init__(self, role, rect, actions=("AXPress",), enabled=True, parent=None):
        self.role = role
        self.rect = rect
        self.actions = frozenset(actions)
        self.enabled = enabled
        self.parent = parent


class ListAdapter:
    """Hit-test a list of nodes, front-most first, and expose the AXTreeAdapter surface."""

    def __init__(self, nodes):
        self.nodes = list(nodes)

    def element_at(self, x, y):
        for node in self.nodes:
            if node.rect is None:
                continue
            rx, ry, rw, rh = node.rect
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return node
        return None

    def role(self, element):
        return element.role

    def actions(self, element):
        return element.actions

    def enabled(self, element):
        return element.enabled

    def rect(self, element):
        return element.rect

    def parent(self, element):
        return element.parent


class FixedProvider:
    def __init__(self, elements):
        self.elements = list(elements)
        self.calls = 0

    def query(self, x, y, radius_px, screen, *, extra_point=None):
        self.calls += 1
        return list(self.elements)


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def query(self, x, y, radius_px, screen, *, extra_point=None):
        self.calls += 1
        if not self.responses:
            return []
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return list(item)


def _snapper(provider, **setting_overrides):
    return MagnetSnapper(
        _settings(**setting_overrides),
        provider,
        trusted_checker=lambda: True,
        async_poll=False,
    )


def _resolve(node):
    return resolve_actionable_element(node, ListAdapter([node]), SCREEN)


# --- geometry and probe grid -------------------------------------------------


def test_probe_grid_is_centered_inside_the_screen_and_the_radius():
    points = build_probe_points(100, 100, 60, SCREEN)
    assert points[0] == (100.0, 100.0)
    assert len(points) > 1
    for x, y in points:
        assert 0.0 <= x <= SCREEN.width - 1
        assert 0.0 <= y <= SCREEN.height - 1
        assert (x - 100.0) ** 2 + (y - 100.0) ** 2 <= 60.0**2 + 1e-6

    with_extra = build_probe_points(100, 100, 60, SCREEN, extra_point=(10, 12))
    assert (10.0, 12.0) in with_extra

    only_center = build_probe_points(100, 100, 0, SCREEN, extra_point=(100, 100))
    assert only_center == [(100.0, 100.0)]

    clamped = build_probe_points(-40, -40, 30, SCREEN)
    assert all(x >= 0 and y >= 0 for x, y in clamped)


def test_candidate_geometry_bounds_and_on_screen_visibility():
    assert is_valid_candidate_geometry(10, 10, 8, 8, SCREEN)
    assert is_valid_candidate_geometry(10, 10, 600, 300, SCREEN)
    assert not is_valid_candidate_geometry(10, 10, 7.9, 8, SCREEN)
    assert not is_valid_candidate_geometry(10, 10, 8, 7.9, SCREEN)
    assert not is_valid_candidate_geometry(10, 10, 600.1, 20, SCREEN)
    assert not is_valid_candidate_geometry(10, 10, 20, 300.1, SCREEN)
    assert not is_valid_candidate_geometry(10, 10, float("nan"), 20, SCREEN)
    # 3px of horizontal overlap is below the 4px on-screen minimum.
    assert not is_valid_candidate_geometry(997, 10, 8, 20, SCREEN)
    assert is_valid_candidate_geometry(980, 10, 40, 20, SCREEN)
    assert not is_valid_candidate_geometry(2000, 2000, 30, 30, SCREEN)


@pytest.mark.parametrize(
    "role",
    [
        "AXButton",
        "AXLink",
        "AXCheckBox",
        "AXRadioButton",
        "AXPopUpButton",
        "AXMenuItem",
        "AXTab",
    ],
)
def test_actionable_roles_with_a_press_action_are_candidates(role):
    found = _resolve(Node(role, (80, 80, 40, 20)))
    assert found is not None
    assert found.role == role
    assert found.center == (100.0, 90.0)


@pytest.mark.parametrize("action", ["AXPress", "AXPick", "AXConfirm", "AXShowMenu"])
def test_press_equivalent_actions_qualify(action):
    found = _resolve(Node("AXButton", (80, 80, 40, 20), actions=(action,)))
    assert found is not None


@pytest.mark.parametrize(
    "role",
    ["AXWindow", "AXGroup", "AXStaticText", "AXScrollArea", "AXImage", "AXMenu", "AXWebArea"],
)
def test_containers_and_static_text_are_not_candidates(role):
    assert _resolve(Node(role, (80, 80, 40, 20))) is None


def test_filter_rejects_missing_press_disabled_too_small_too_large_and_offscreen():
    assert _resolve(Node("AXButton", (80, 80, 40, 20), actions=())) is None
    assert _resolve(Node("AXButton", (80, 80, 40, 20), enabled=False)) is None
    assert _resolve(Node("AXButton", (80, 80, 4, 4))) is None
    assert _resolve(Node("AXButton", (0, 0, 700, 200))) is None
    assert _resolve(Node("AXButton", (2000, 10, 30, 30))) is None


def test_parent_climb_reaches_a_button_under_a_label_and_stops_at_bad_geometry():
    button = Node("AXButton", (80, 80, 80, 40))
    label = Node("AXStaticText", (90, 90, 40, 14), actions=(), parent=button)
    found = scan_with_adapter(ListAdapter([label, button]), 100, 100, 40, SCREEN)
    assert len(found) == 1
    assert found[0].role == "AXButton"
    assert found[0].width == 80

    window = Node("AXWindow", (0, 0, 900, 700))
    group = Node("AXGroup", (70, 70, 200, 200), actions=(), parent=window)
    assert resolve_actionable_element(group, ListAdapter([group]), SCREEN) is None

    small = Node("AXButton", (100, 100, 40, 20))
    huge = Node("AXButton", (0, 0, 800, 400), parent=small)
    assert resolve_actionable_element(huge, ListAdapter([huge]), SCREEN) is None

    disabled = Node("AXButton", (80, 80, 40, 20), enabled=False, parent=button)
    assert resolve_actionable_element(disabled, ListAdapter([disabled]), SCREEN) is None


def test_scan_deduplicates_one_control_hit_by_several_probes():
    button = Node("AXButton", (80, 80, 80, 40))
    found = scan_with_adapter(ListAdapter([button]), 100, 100, 60, SCREEN)
    assert len(found) == 1
    assert found[0].center == (120.0, 100.0)


def test_snap_point_clamps_into_the_element_and_the_screen():
    inside = TargetElement(100, 100, 40, 20, role="AXButton")
    assert inside.snap_point(SCREEN) == (120.0, 110.0)

    hanging = TargetElement(980, 10, 40, 20, role="AXButton", key="edge")
    assert hanging.snap_point(SCREEN) == (999.0, 20.0)
    assert is_valid_candidate_geometry(hanging.x, hanging.y, hanging.width, hanging.height, SCREEN)


# --- snap, hysteresis, speed, polling ----------------------------------------


def test_snaps_to_center_when_the_raw_point_is_within_radius():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    snap = _snapper(FixedProvider([button]))
    # Bottom of the rect is y=220. A point 9px below is inside the default 10px radius;
    # 11px below is not.
    snap.apply((220, 228), SCREEN, 0.0)
    caught = snap.apply((220, 229), SCREEN, 0.2)
    assert caught == pytest.approx(_blend((220, 229), button.snap_point(SCREEN)))
    assert snap.locked_target is not None
    assert "snapped" in snap.status_label()

    outside = _snapper(FixedProvider([button]))
    outside.apply((220, 231), SCREEN, 0.0)
    missed = outside.apply((220, 231), SCREEN, 0.2)
    assert missed == pytest.approx((220, 231))
    assert outside.locked_target is None


def test_magnet_strength_interpolates_between_raw_and_snap_point():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    snap_point = button.snap_point(SCREEN)  # (220, 210)
    raw = (220.0, 228.0)

    full = _snapper(FixedProvider([button]), require_slow=False, strength=1.0)
    assert full.apply(raw, SCREEN, 0.0) == pytest.approx(snap_point)

    half = _snapper(FixedProvider([button]), require_slow=False, strength=0.5)
    assert half.apply(raw, SCREEN, 0.0) == pytest.approx(_blend(raw, snap_point, 0.5))

    light = _snapper(FixedProvider([button]), require_slow=False, strength=0.25)
    assert light.apply(raw, SCREEN, 0.0) == pytest.approx(_blend(raw, snap_point, 0.25))

    provider = FixedProvider([button])
    none = _snapper(provider, require_slow=False, strength=0.0)
    assert none.apply(raw, SCREEN, 0.0) == pytest.approx(raw)
    assert none.locked_target is None
    assert provider.calls == 0


def test_strength_is_preserved_when_toggling_magnet_enabled():
    snap = _snapper(FixedProvider([]), strength=0.3)
    snap.set_enabled(False)
    assert snap.settings.enabled is False
    assert snap.settings.strength == 0.3
    snap.set_enabled(True)
    assert snap.settings.enabled is True
    assert snap.settings.strength == 0.3


def test_hysteresis_holds_past_the_acquire_radius_until_release_or_disappearance():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    provider = FixedProvider([button])
    snap = _snapper(provider)
    snap.apply(button.center, SCREEN, 0.0)
    assert snap.apply((button.center[0] + 1, button.center[1]), SCREEN, 0.2) == pytest.approx(
        _blend((button.center[0] + 1, button.center[1]), button.snap_point(SCREEN))
    )

    # 11px outside the rect: past acquire radius 10, still inside release 11.5. A fast jump
    # stays locked.
    held = snap.apply((220, 231), SCREEN, 0.21)
    assert held == pytest.approx(_blend((220, 231), button.snap_point(SCREEN)))
    assert snap.locked_target is not None

    released = snap.apply((220, 232), SCREEN, 0.5)  # 12px outside the rect
    assert released == pytest.approx((220.0, 232.0))
    assert snap.locked_target is None

    # Once locked, a cached poll keeps the lock; the next poll that misses the element drops it.
    again = FixedProvider([button])
    snap = _snapper(again)
    snap.apply(button.center, SCREEN, 0.0)
    snap.apply(button.center, SCREEN, 0.2)
    assert snap.locked_target is not None
    again.elements = []
    still = snap.apply(button.center, SCREEN, 0.25)
    assert still == button.snap_point(SCREEN)
    assert snap.locked_target is not None
    assert again.calls == 2
    dropped = snap.apply(button.center, SCREEN, 0.40)
    assert dropped == button.center
    assert snap.locked_target is None
    assert again.calls == 3


def test_new_snap_requires_a_slow_sample_and_ignores_a_fast_pass():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    snap = _snapper(FixedProvider([button]))
    # No previous sample: do not acquire yet, even though the point is on the button.
    first = snap.apply(button.center, SCREEN, 0.0)
    assert first == button.center
    assert snap.locked_target is None

    # 40px/s is the default limit and still acquires. 41px/s does not.
    slow = _snapper(FixedProvider([button]))
    slow.apply((220, 189), SCREEN, 0.0)
    caught = slow.apply((220, 229), SCREEN, 1.0)  # 40 px/s, 9px from the rect
    assert slow.locked_target is not None
    assert caught == pytest.approx(_blend((220, 229), button.snap_point(SCREEN)))

    fast_edge = _snapper(FixedProvider([button]))
    fast_edge.apply((220, 188), SCREEN, 0.0)
    missed = fast_edge.apply((220, 229), SCREEN, 1.0)  # 41 px/s
    assert fast_edge.locked_target is None
    assert missed == pytest.approx((220, 229))

    # A fast sweep onto the control does not stick.
    sweeping = _snapper(FixedProvider([button]))
    sweeping.apply((0, 0), SCREEN, 0.0)
    flew = sweeping.apply(button.center, SCREEN, 0.05)
    assert sweeping.locked_target is None
    assert flew == button.center
    settled = sweeping.apply(button.center, SCREEN, 0.5)
    assert settled == button.snap_point(SCREEN)

    # An existing lock survives a fast move that stays inside the release radius.
    held = sweeping.apply((220, 231), SCREEN, 0.52)
    assert held == pytest.approx(_blend((220, 231), button.snap_point(SCREEN)))


def test_require_slow_false_snaps_on_the_first_sample():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    snap = _snapper(FixedProvider([button]), require_slow=False)
    assert snap.apply(button.center, SCREEN, 0.0) == button.snap_point(SCREEN)


def test_poll_interval_reuses_cached_candidates():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    provider = FixedProvider([button])
    snap = _snapper(provider, poll_ms=100)
    snap.apply(button.center, SCREEN, 0.0)
    snap.apply((221, 210), SCREEN, 0.05)
    snap.apply((222, 210), SCREEN, 0.099)
    assert provider.calls == 1
    assert snap.locked_target is not None
    snap.apply((223, 210), SCREEN, 0.100)
    assert provider.calls == 2


def test_failed_query_keeps_the_last_candidates_and_does_not_raise():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    provider = ScriptedProvider([[button], RuntimeError("ax stalled"), RuntimeError("still down")])
    snap = _snapper(provider, poll_ms=100)
    snap.apply(button.center, SCREEN, 0.0)
    caught = snap.apply(button.center, SCREEN, 0.2)
    assert caught == button.snap_point(SCREEN)
    still = snap.apply((220, 231), SCREEN, 0.4)
    assert still == pytest.approx(_blend((220, 231), button.snap_point(SCREEN)))
    assert snap.locked_target is not None


def test_disabled_and_untrusted_skip_queries_until_they_recover():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    provider = FixedProvider([button])
    off = _snapper(provider, enabled=False)
    assert off.apply(button.center, SCREEN, 0.0) == button.center
    assert provider.calls == 0
    assert off.status_label() == "Magnet: off"

    trusted = {"ok": False}
    snap = MagnetSnapper(
        _settings(),
        provider,
        trusted_checker=lambda: trusted["ok"],
        async_poll=False,
    )
    assert snap.apply(button.center, SCREEN, 0.0) == button.center
    assert snap.apply(button.center, SCREEN, 0.2) == button.center
    assert provider.calls == 0
    assert snap.permission_missing
    assert "Accessibility" in snap.status_label()

    trusted["ok"] = True
    snap.apply(button.center, SCREEN, 0.4)
    assert provider.calls == 1
    assert snap.apply(button.center, SCREEN, 0.6) == button.snap_point(SCREEN)
    assert not snap.permission_missing

    snap.set_enabled(False)
    assert snap.locked_target is None
    assert snap.apply(button.center, SCREEN, 0.8) == button.center


def test_closer_candidate_wins_and_offscreen_center_is_clamped():
    near = TargetElement(100, 100, 30, 20, role="AXButton", key="near")
    far = TargetElement(180, 100, 30, 20, role="AXLink", key="far")
    snap = _snapper(FixedProvider([far, near]), require_slow=False)
    snap.apply((125, 110), SCREEN, 0.0)
    assert snap.locked_target.key == "near"

    hanging = TargetElement(980, 10, 40, 20, role="AXButton", key="edge")
    edge = _snapper(FixedProvider([hanging]), require_slow=False)
    assert edge.apply((990, 20), SCREEN, 0.0) == pytest.approx(_blend((990, 20), (999.0, 20.0)))
    edge_full = _snapper(FixedProvider([hanging]), require_slow=False, strength=1.0)
    assert edge_full.apply((990, 20), SCREEN, 0.0) == pytest.approx((999.0, 20.0))


def test_async_poll_does_not_block_the_caller():
    button = TargetElement(200, 200, 40, 20, role="AXButton", key="btn")
    started = threading.Event()
    release = threading.Event()

    class Blocking:
        def query(self, x, y, radius_px, screen, *, extra_point=None):
            started.set()
            assert release.wait(2.0)
            return [button]

    snap = MagnetSnapper(
        _settings(poll_ms=1000),
        Blocking(),
        trusted_checker=lambda: True,
        async_poll=True,
    )
    try:
        began = time.perf_counter()
        first = snap.apply(button.center, SCREEN, 0.0)
        elapsed = time.perf_counter() - began
        assert first == button.center
        assert elapsed < 0.3
        assert started.wait(1.0)
        release.set()
        deadline = time.time() + 2.0
        while snap.candidate_count == 0 and time.time() < deadline:
            time.sleep(0.01)
        assert snap.candidate_count == 1
        second = snap.apply((button.center[0] + 1, button.center[1]), SCREEN, 0.2)
        assert second == pytest.approx(
            _blend((button.center[0] + 1, button.center[1]), button.snap_point(SCREEN))
        )
    finally:
        release.set()
        snap.close()


def test_same_target_matches_key_or_nearby_geometry():
    origin = TargetElement(100, 100, 40, 20, role="AXButton", key="a")
    moved = TargetElement(400, 400, 40, 20, role="AXLink", key="a")
    lookalike = TargetElement(100, 100, 40, 20, role="AXButton", key="other")
    other_role = TargetElement(100, 100, 40, 20, role="AXLink", key="z")
    far = TargetElement(400, 400, 40, 20, role="AXButton", key="far")
    assert origin.same_target(moved)
    assert origin.same_target(lookalike)
    assert not origin.same_target(other_role)
    assert not origin.same_target(far)


# --- controller, menu, IPC ---------------------------------------------------


def test_controller_snaps_while_running_and_not_while_paused_or_calibrating(make):
    provider = FixedProvider([NEAR_BUTTON])
    ctrl, cursor, sim = make(has_saved=True, ax_provider=provider)
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.state == State.RUNNING
    assert ctrl.magnet.locked_target is not None
    expected = _blend(CTRL_CENTER, NEAR_BUTTON.snap_point(CTRL_SCREEN))
    assert cursor.position() == pytest.approx(expected, abs=1.0)

    frozen = cursor.position()
    ctrl.request_pause()
    sim.hold(0.25, 0.1, 0.3)
    assert ctrl.state == State.PAUSED
    assert cursor.position() == frozen
    assert ctrl.magnet.locked_target is None

    calibrating, cal_cursor, cal = make(calibrate=True, ax_provider=FixedProvider([NEAR_BUTTON]))
    cal.frame(Pose(0.0, 0.0))
    assert calibrating.state == State.CALIBRATING
    assert cal_cursor.moves == []
    assert calibrating.magnet.locked_target is None


def test_controller_clears_snap_when_the_face_is_gone(make):
    ctrl, cursor, sim = make(has_saved=True, ax_provider=FixedProvider([NEAR_BUTTON]))
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.magnet.locked_target is not None
    frozen = cursor.position()
    sim.no_face(FACE_LOST_TIMEOUT + 0.2)
    assert ctrl.state == State.FACE_LOST
    assert cursor.position() == frozen
    assert ctrl.magnet.locked_target is None


def test_controller_keeps_moving_when_magnet_is_disabled_or_untrusted(make):
    denied = FixedProvider([NEAR_BUTTON])
    ctrl, cursor, sim = make(
        has_saved=True,
        ax_provider=denied,
        trusted_checker=lambda: False,
    )
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.magnet.permission_missing
    assert ctrl.magnet.locked_target is None
    assert "Accessibility" in ctrl.magnet_status
    assert cursor.position() == pytest.approx(CTRL_CENTER, abs=1.0)
    assert denied.calls == 0

    cfg = Config(magnet=MagnetSettings(enabled=False))
    quiet = FixedProvider([NEAR_BUTTON])
    off, off_cursor, off_sim = make(cfg, has_saved=True, ax_provider=quiet)
    off_sim.hold(0.0, 0.0, 0.4)
    assert off_cursor.position() == pytest.approx(CTRL_CENTER, abs=1.0)
    assert quiet.calls == 0
    assert off.magnet_status == "Magnet: off"


def test_reload_and_ipc_apply_magnet_settings(make):
    ctrl, cursor, sim = make(has_saved=True, ax_provider=FixedProvider([NEAR_BUTTON]))
    sim.hold(0.0, 0.0, 0.4)
    assert ctrl.magnet.locked_target is not None

    narrowed = replace(ctrl.config, magnet=replace(ctrl.config.magnet, radius_px=5.0))
    ctrl.request_reload(narrowed, has_saved_calibration=True)
    sim.hold(0.0, 0.0, 0.3)
    assert ctrl.magnet.settings.radius_px == 5.0
    assert ctrl.magnet.locked_target is None
    assert cursor.position() == pytest.approx(CTRL_CENTER, abs=1.0)

    assert dispatch_command(ctrl, "magnet-off") == "ok: magnet snap disabled"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is False
    assert "Magnet: off" in dispatch_command(ctrl, "status")
    assert "Fine: off" in dispatch_command(ctrl, "status")
    assert dispatch_command(ctrl, "toggle-magnet") == "ok: toggled magnet snap"
    sim.frame(Pose(0.0, 0.0))
    assert ctrl.magnet_enabled is True
    assert dispatch_command(ctrl, "magnet-on") == "ok: magnet snap enabled"


def test_menu_toggles_magnet_and_reload_updates_the_hotkey(tmp_path, make):
    from nodi.app import NodiApp
    from nodi.config import config_from_dict

    ctrl, _cursor, sim = make(has_saved=True)

    class Loop:
        stopped = False

    app = NodiApp(ctrl, Loop(), tmp_path / "config.json", lambda: (Config(), True))
    assert "Magnet snap" in app._magnet_item.title
    assert "⌃⌥⌘M" in app._magnet_item.title
    assert app._magnet_item.state == 1
    assert app._magnet_status_item.title.startswith("Magnet: on")

    app._on_toggle_magnet(None)
    sim.frame(Pose(0.0, 0.0))
    app._first_tick = False
    app._tick(None)
    assert ctrl.magnet_enabled is False
    assert app._magnet_item.state == 0
    assert app._magnet_status_item.title == "Magnet: off"

    reloaded = config_from_dict(
        {
            "magnet": {"enabled": True, "radius_px": 40},
            "hotkeys": {"magnet_toggle": "F18"},
        }
    )
    app._reload_config = lambda: (reloaded, True)
    app._on_reload(None)
    sim.frame(Pose(0.0, 0.0))
    app._tick(None)
    assert ctrl.magnet.settings.radius_px == 40
    assert ctrl.magnet_enabled is True
    assert app._magnet_item.state == 1
    assert "F18" in app._magnet_item.title
    assert app._hotkey.bindings.magnet_toggle.label == "F18"


def test_cli_no_magnet_override():
    from nodi.cli import build_parser, overrides_from_args

    args = build_parser().parse_args(["--no-magnet"])
    cfg = overrides_from_args(args).apply(Config())
    assert cfg.magnet.enabled is False
    assert overrides_from_args(build_parser().parse_args([])).magnet_enabled is None
