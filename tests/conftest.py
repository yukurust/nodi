import pytest

from nodi.calibration import CalibrationSession
from nodi.config import Config
from nodi.controller import Controller, State
from nodi.cursor import ScreenRect, VirtualCursor
from nodi.mapping import Calibration
from nodi.pose import Pose

DT = 1 / 30
SCREEN = ScreenRect(0.0, 0.0, 1000.0, 600.0)


@pytest.fixture(autouse=True)
def _rumps_support_dir(tmp_path_factory, monkeypatch):
    """Keep rumps from creating ~/Library/Application Support during tests."""
    try:
        import rumps
        import rumps.rumps as rumps_impl
    except Exception:  # pragma: no cover - rumps optional in some environments
        return
    support = tmp_path_factory.mktemp("app-support")

    def _application_support(_name):
        return str(support)

    monkeypatch.setattr(rumps_impl, "application_support", _application_support)
    monkeypatch.setattr(rumps, "application_support", _application_support, raising=False)

# What the "head" does in each calibration step (yaw, pitch) -- asymmetric on purpose.
TARGETS = {
    "center": (0.05, -0.02),
    "left": (-0.30, -0.02),
    "right": (0.45, -0.02),
    "up": (0.05, 0.18),
    "down": (0.05, -0.25),
}
EXPECTED = Calibration(
    yaw_center=0.05,
    pitch_center=-0.02,
    yaw_min=-0.30,
    yaw_max=0.45,
    pitch_min=-0.25,
    pitch_max=0.18,
)


class Sim:
    """Drives a Controller with synthetic frames at 30 fps on a fake clock."""

    def __init__(self, controller: Controller, cursor: VirtualCursor):
        self.c = controller
        self.cursor = cursor
        self.t = 100.0
        self.last = None

    def frame(self, pose):
        self.t += DT
        self.last = self.c.process(pose, self.t)
        return self.last

    def hold(self, yaw, pitch, seconds):
        for _ in range(max(1, round(seconds / DT))):
            self.frame(Pose(yaw, pitch))
        return self.last

    def no_face(self, seconds):
        for _ in range(max(1, round(seconds / DT))):
            self.frame(None)

    def calibrate(self, targets=TARGETS):
        guard = 0
        while self.c.state == State.CALIBRATING:
            key = self.c._session.step.key
            self.frame(Pose(*targets[key]))
            guard += 1
            assert guard < 5000, "calibration never finished"


def fast_session(cb):
    return CalibrationSession(cb, prep_seconds=0.3, hold_seconds=0.3, min_samples=3)


@pytest.fixture
def make():
    def _make(
        config=None,
        *,
        saved=None,
        events=None,
        has_saved=False,
        calibrate=False,
        auto_recenter=False,
        use_saved=None,
        cursor=None,
        **kwargs,
    ):
        cursor = cursor or VirtualCursor(SCREEN)
        kwargs.setdefault("magnet_async_poll", False)
        kwargs.setdefault("trusted_checker", lambda: True)
        ctrl = Controller(
            config or Config(),
            cursor,
            on_event=(lambda kind, **info: events.append((kind, info)))
            if events is not None
            else None,
            save_calibration=saved.append if saved is not None else None,
            has_saved_calibration=has_saved,
            calibrate=calibrate,
            auto_recenter=auto_recenter,
            use_saved_calibration=use_saved,
            calibration_factory=fast_session,
            **kwargs,
        )
        return ctrl, cursor, Sim(ctrl, cursor)

    return _make
