"""Exercise power transitions without changing the Mac's power state."""

import time
from unittest.mock import Mock

import pytest

from nodi import runner
from nodi.ambient_light import LightSample
from nodi.controller import State
from nodi.display_power import DisplayPower, any_display_awake
from nodi.ipc import dispatch_command
from nodi.pose import Pose
from nodi.runner import TrackingLoop


def wait_for(condition):
    deadline = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_clamshell_and_all_asleep(monkeypatch):
    q = pytest.importorskip("Quartz")
    monkeypatch.setattr(q, "CGGetOnlineDisplayList", lambda *_: (0, (1, 2), 2))
    monkeypatch.setattr(q, "CGDisplayIsActive", lambda display: display == 2)
    monkeypatch.setattr(q, "CGDisplayIsAsleep", lambda display: display == 1)
    assert any_display_awake()
    monkeypatch.setattr(q, "CGDisplayIsAsleep", lambda display: True)
    assert not any_display_awake()
    monkeypatch.setattr(q, "CGGetOnlineDisplayList", lambda *_: (1, None, 0))
    assert any_display_awake() is None


def test_sleep_blocks_output_releases_once_and_rebases(make):
    emitter = Mock()
    emitter.drag.return_value = None
    ctrl, cursor, sim = make(has_saved=True, click_emitter=emitter)
    power = DisplayPower(ctrl, lambda: True)
    sim.hold(0, 0, 0.3)
    assert ctrl.request_toggle_drag()
    power.screens_sleep(None)
    power.screens_sleep(None)
    assert not ctrl.cursor_enabled
    assert "display_sleep" in dispatch_command(ctrl, "status")
    assert not ctrl.request_toggle_drag()
    assert not any(ctrl.request_click(n) for n in range(3))
    emitter.emit.assert_not_called()
    assert [call.args[0] for call in emitter.drag.call_args_list] == ["down", "up"]
    cursor.set_position(250, 200)
    ctrl.note_pointer_input()
    sim.hold(0.2, 0.1, 1)
    assert cursor.position() == (250, 200)
    power.system_sleep(None)
    power.system_wake(None)
    power.poll(camera_released=True)
    assert ctrl.display_suspended
    power.screens_wake(None)
    power.screens_wake(None)
    power.poll(camera_released=True)
    sim.frame(Pose(0.2, 0.1))
    assert ctrl.cursor_enabled
    assert cursor.position() == pytest.approx((250, 200))
    sim.hold(0.1, 0.1, 0.2)
    assert cursor.position()[0] < 250


@pytest.fixture
def cameras(monkeypatch):
    instances = []

    class Camera:
        opened = True
        releases = 0

        def __init__(self, *args):
            instances.append(self)

        def read(self):
            return object()

        def release(self):
            self.releases += 1
            self.opened = False

    monkeypatch.setattr(runner, "Camera", Camera)
    return instances


def start_loop(ctrl, power):
    estimator = Mock()
    estimator.estimate.return_value = Pose(0, 0)
    loop = TrackingLoop(ctrl, 0, power=power, estimator_factory=lambda: estimator)
    loop.start()
    return loop, estimator


def test_start_asleep_wake_races_and_shutdown(make, cameras):
    ctrl, _, _ = make(has_saved=True)
    awake = False
    power = DisplayPower(ctrl, lambda: awake)
    power.poll()
    loop, estimator = start_loop(ctrl, power)
    try:
        time.sleep(0.35)
        assert not cameras and ctrl.display_suspended
        power.system_sleep(None)
        power.screens_wake(None)
        awake = True
        time.sleep(0.15)
        assert not cameras
        power.system_wake(None)
        wait_for(lambda: estimator.estimate.called)
        power.screens_sleep(None)
        wait_for(lambda: cameras[0].releases)
        count = estimator.estimate.call_count
        power.screens_wake(None)
        power.screens_sleep(None)
        time.sleep(0.35)
        assert len(cameras) == 1 and estimator.estimate.call_count == count
        power.screens_wake(None)
        wait_for(lambda: len(cameras) == 2)
        power.screens_sleep(None)
        wait_for(lambda: cameras[-1].releases)
    finally:
        loop.stop()
    assert not loop.alive
    assert [camera.releases for camera in cameras] == [1, 1]


@pytest.mark.parametrize("manual", [True, False])
def test_wake_keeps_manual_or_dark_pause(make, cameras, manual):
    light = Mock()
    light.snapshot.return_value = LightSample(80, True)
    ctrl, _, _ = make(has_saved=True, ambient_light_monitor=light)
    power = DisplayPower(ctrl, lambda: True)
    loop, estimator = start_loop(ctrl, power)
    try:
        wait_for(lambda: estimator.estimate.called)
        if manual:
            ctrl.request_pause()
        else:
            light.snapshot.return_value = LightSample(5, True)
        expected = State.PAUSED if manual else State.DARK_PAUSED
        wait_for(lambda: ctrl.state == expected)
        power.screens_sleep(None)
        wait_for(lambda: cameras[0].releases)
        power.screens_wake(None)
        wait_for(lambda: not ctrl.display_suspended)
        time.sleep(0.2)
        assert len(cameras) == 1 and ctrl.state == expected
        light.snapshot.return_value = LightSample(80, True)
        if manual:
            ctrl.request_resume()
        wait_for(lambda: len(cameras) == 2)
    finally:
        loop.stop()


def test_camera_retry_cannot_reopen_while_asleep(make, cameras, monkeypatch):
    monkeypatch.setattr(runner.Camera, "opened", False)
    monkeypatch.setattr(runner, "CAMERA_RETRY_SECONDS", 0.15)
    ctrl, _, _ = make(has_saved=True)
    power = DisplayPower(ctrl, lambda: True)
    loop, estimator = start_loop(ctrl, power)
    try:
        wait_for(lambda: loop.error)
        power.screens_sleep(None)
        wait_for(lambda: cameras[0].releases)
        time.sleep(0.35)
        assert len(cameras) == 1 and not estimator.estimate.called
    finally:
        loop.stop()


@pytest.mark.parametrize("during", ["open", "read", "estimate"])
def test_sleep_mid_frame_discards_work_before_wake(make, cameras, monkeypatch, during):
    ctrl, cursor, _ = make(has_saved=True)
    power = DisplayPower(ctrl, lambda: True)
    estimator = Mock()
    original = runner.Camera.__init__

    def opening(camera, *args):
        original(camera, *args)
        if during == "open":
            power.screens_sleep(None)

    def read(camera):
        if during == "read":
            power.screens_sleep(None)
        return object()

    def estimate(frame):
        power.screens_sleep(None)
        return Pose(0.2, 0.2)

    monkeypatch.setattr(runner.Camera, "__init__", opening)
    monkeypatch.setattr(runner.Camera, "read", read)
    estimator.estimate.side_effect = estimate
    loop = TrackingLoop(ctrl, 0, power=power, estimator_factory=lambda: estimator)
    loop.start()
    try:
        wait_for(lambda: cameras and cameras[0].releases)
        assert not cursor.moves
        assert len(cameras) == 1
        assert estimator.estimate.call_count == int(during == "estimate")
    finally:
        loop.stop()


def test_polling_startup_failure_and_missed_wake(make, monkeypatch):
    ctrl, _, _ = make(has_saved=True)
    now = 100.0
    monkeypatch.setattr("nodi.display_power.time.monotonic", lambda: now)
    power = DisplayPower(ctrl, Mock(side_effect=[None, True, False, True]))
    power.poll(startup=True)
    assert ctrl.display_suspended
    power.screens_sleep(None)
    power.poll(camera_released=True)  # stale positive reading
    assert ctrl.display_suspended
    now += 1
    power.poll(camera_released=True)
    assert ctrl.display_suspended
    now += 1
    power.poll(camera_released=True)
    assert not ctrl.display_suspended


def test_workspace_observers_with_private_notification_center(make, monkeypatch):
    appkit = pytest.importorskip("AppKit")
    center = appkit.NSNotificationCenter.alloc().init()
    workspace = Mock()
    workspace.sharedWorkspace.return_value.notificationCenter.return_value = center
    monkeypatch.setattr(appkit, "NSWorkspace", workspace)
    ctrl, _, _ = make(has_saved=True)
    power = DisplayPower(ctrl, lambda: True)
    power.start()
    try:
        center.postNotificationName_object_(appkit.NSWorkspaceScreensDidSleepNotification, None)
        assert ctrl.display_suspended
        center.postNotificationName_object_(appkit.NSWorkspaceWillSleepNotification, None)
        center.postNotificationName_object_(appkit.NSWorkspaceScreensDidWakeNotification, None)
        power.poll(camera_released=True)
        assert ctrl.display_suspended
        center.postNotificationName_object_(appkit.NSWorkspaceDidWakeNotification, None)
        power.poll(camera_released=True)
        assert not ctrl.display_suspended
    finally:
        power.close()
    center.postNotificationName_object_(appkit.NSWorkspaceScreensDidSleepNotification, None)
    assert not ctrl.display_suspended
