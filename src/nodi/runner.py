"""Worker loop: camera frame -> head pose -> Controller, at about 30 fps."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

from .controller import Controller, FrameResult, State
from .display_power import DisplayPower
from .pose import Pose
from .tracker import Camera, HeadPoseEstimator, ModelDownloadError

log = logging.getLogger(__name__)

TARGET_FPS = 30
NO_FRAME_WARN_SECONDS = 5.0
CAMERA_RETRY_SECONDS = 2.0

EventCallback = Callable[..., None]


def format_result(result: FrameResult) -> str:
    """One log line: state, yaw/pitch in degrees, mapped position."""
    p = result.pose
    if p is None:
        pose = "no face"
    else:
        pose = f"yaw={math.degrees(p.yaw):+6.1f}° pitch={math.degrees(p.pitch):+6.1f}°"
    out = f"{result.state.value:<11} {pose}"
    if result.norm is not None:
        out += f" -> screen=({result.norm[0]:.3f}, {result.norm[1]:.3f})"
    if result.target is not None:
        out += f" point=({result.target[0]:.0f}, {result.target[1]:.0f})"
    return out


class TrackingLoop:
    """Owns the camera and the estimator. Run it in a thread (``start``) or inline (``run``)."""

    def __init__(
        self,
        controller: Controller,
        camera_index: int,
        *,
        on_event: EventCallback | None = None,
        log_interval: float | None = None,
        estimator_factory: Callable[[], HeadPoseEstimator] = HeadPoseEstimator,
        power: DisplayPower | None = None,
    ):
        self.controller = controller
        self.camera_index = camera_index
        self.on_event: EventCallback = on_event or (lambda *a, **k: None)
        self._log_interval = log_interval
        self._estimator_factory = estimator_factory
        self._power = power
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="nodi-tracking", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ the loop
    def run(self) -> None:
        estimator = None
        try:
            self.on_event("loading_model")
            try:
                estimator = self._estimator_factory()
            except ModelDownloadError as e:
                self._fail(str(e))
                return
            self._loop(estimator)
        except Exception as e:  # never let the OS cursor depend on us: stop moving, report
            log.exception("tracking loop crashed")
            self._fail(f"{type(e).__name__}: {e}")
        finally:
            self.controller.stop()
            if estimator is not None:
                estimator.close()

    def _fail(self, message: str) -> None:
        self.error = message
        self.controller.stop()
        self.on_event("fatal", message=message)

    def _loop(self, estimator: HeadPoseEstimator) -> None:
        camera: Camera | None = None
        frame_interval = 1.0 / TARGET_FPS
        last_frame_at = time.monotonic()
        next_open_at = 0.0
        warned_no_frames = False
        last_log = 0.0
        waking = False
        try:
            while not self._stop.is_set():
                started = time.monotonic()

                if self._power is not None and not self.controller.display_suspended:
                    self._power.poll()
                if self.controller.display_suspended:
                    if camera is not None:
                        camera.release()
                        camera = None
                    next_open_at = 0.0
                    frame = None
                    waking = True
                    self.controller.request_end_drag()
                    if self._power is not None:
                        self._power.poll(camera_released=True)
                    self._stop.wait(0.1)
                    continue

                if waking:
                    # Apply queued pause/resume and current light before reopening.
                    self.controller.process(None, started)
                    if self.controller.state in (State.PAUSED, State.DARK_PAUSED):
                        self._stop.wait(0.1)
                        continue
                    waking = False

                if camera is None or not camera.opened:
                    if started < next_open_at:
                        self.controller.process(None, started)
                        time.sleep(0.05)
                        continue
                    if camera is not None:
                        camera.release()
                        camera = None
                    if self._stop.is_set() or self.controller.display_suspended:
                        continue
                    try:
                        camera = Camera(self.camera_index, TARGET_FPS)
                    except Exception:
                        if self.controller.display_suspended:
                            continue
                        raise
                    if self.controller.display_suspended:
                        continue
                    if not camera.opened:
                        next_open_at = started + CAMERA_RETRY_SECONDS
                        self._report_camera_problem(
                            f"cannot open camera {self.camera_index} "
                            "(is camera access allowed for this terminal app?)"
                        )
                        continue
                    last_frame_at = started
                    warned_no_frames = False

                if self.controller.display_suspended:
                    continue
                try:
                    frame = camera.read()
                except Exception:
                    if self.controller.display_suspended:
                        continue
                    raise
                now = time.monotonic()
                if self.controller.display_suspended or self._stop.is_set():
                    continue
                if frame is None:
                    self.controller.process(None, now)
                    if now - last_frame_at > NO_FRAME_WARN_SECONDS and not warned_no_frames:
                        warned_no_frames = True
                        self._report_camera_problem(
                            "camera opened but delivers no frames "
                            "(camera permission denied, or another app is using it?)"
                        )
                    time.sleep(0.02)
                    continue
                last_frame_at = now
                warned_no_frames = False
                if self.error is not None:
                    self.error = None
                    self.on_event("camera_ok")

                pose: Pose | None
                if self.controller.state in (State.PAUSED, State.DARK_PAUSED):
                    pose = None  # no face detection while paused: saves CPU
                else:
                    pose = estimator.estimate(frame)
                if self.controller.display_suspended or self._stop.is_set():
                    continue
                result = self.controller.process(pose, now)

                if self._log_interval is not None and now - last_log >= self._log_interval:
                    last_log = now
                    log.info("%s", format_result(result))

                spare = frame_interval - (time.monotonic() - started)
                if spare > 0:
                    time.sleep(spare)
        finally:
            if camera is not None:
                camera.release()

    def _report_camera_problem(self, message: str) -> None:
        if self.error != message:
            log.error("%s", message)
        self.error = message
        self.on_event("camera_error", message=message)
