"""Guided 5-point calibration, pose stability detection, and single-point recentering."""

from __future__ import annotations

import statistics
from collections.abc import Callable
from dataclasses import dataclass

from .mapping import Calibration
from .pose import Pose

PREP_SECONDS = 3.0  # time to move the head to the target before sampling starts
HOLD_SECONDS = 1.5  # sampling window (median taken)
MIN_SAMPLES = 10  # fewer valid frames than this in a hold => repeat that step

# Initial face stability detection (default uncalibrated startup & --auto-recenter trigger).
STABLE_WINDOW_SECONDS = 0.5
STABLE_MIN_SAMPLES = 10
STABLE_MAX_SPREAD = 0.06  # radians (~3.4 deg) peak-to-peak within the window
STABLE_MAX_GAP = 0.2  # seconds without a face resets the stability window

# Recentering (updates neutral only, preserves angular ranges) and simple 1-point calibration.
RECENTER_HOLD_SECONDS = 1.0  # manual recenter (⌃⌥⌘R / menu bar)
SIMPLE_CALIBRATE_HOLD_SECONDS = 1.2  # simple 1-point calibration (⌃⌥⌘C / menu bar / CLI trigger)
AUTO_RECENTER_HOLD_SECONDS = 1.5  # --auto-recenter ("center" cue + 1.5 s sampling)
RECENTER_MIN_SAMPLES = 10


@dataclass(frozen=True)
class Step:
    key: str  # "center", "left", "right", "up", "down"
    prompt: str  # shown on screen
    voice: str  # spoken (macOS `say`)


STEPS: tuple[Step, ...] = (
    Step("center", "Look at the CENTER of the screen", "center"),
    Step("left", "Turn your head to look at the LEFT edge", "left"),
    Step("right", "Turn your head to look at the RIGHT edge", "right"),
    Step("up", "Tilt your head to look at the TOP edge", "up"),
    Step("down", "Tilt your head to look at the BOTTOM edge", "down"),
)

# on_event(kind, **info); kinds: "step", "hold", "retry", "done", "failed"
EventCallback = Callable[..., None]


def build_calibration(medians: dict[str, tuple[float, float]]) -> Calibration:
    """medians: step key -> (yaw, pitch). Only the axis that the step is about is used."""
    return Calibration(
        yaw_center=medians["center"][0],
        pitch_center=medians["center"][1],
        yaw_min=medians["left"][0],
        yaw_max=medians["right"][0],
        pitch_min=medians["down"][1],
        pitch_max=medians["up"][1],
    )


class CalibrationSession:
    """Time-driven state machine. Feed it every frame via :meth:`update`.

    Per step: ``PREP_SECONDS`` of getting into position, then ``HOLD_SECONDS`` of sampling.
    Frames without a face are skipped; a hold with too few samples is repeated.
    """

    def __init__(
        self,
        on_event: EventCallback | None = None,
        prep_seconds: float = PREP_SECONDS,
        hold_seconds: float = HOLD_SECONDS,
        min_samples: int = MIN_SAMPLES,
    ):
        self._emit = on_event or (lambda *a, **k: None)
        self.prep_seconds = prep_seconds
        self.hold_seconds = hold_seconds
        self.min_samples = min_samples
        self._index = 0
        self._phase = "start"  # start -> prep -> hold -> (next step | retry)
        self._phase_started = 0.0
        self._samples: list[tuple[float, float]] = []
        self._medians: dict[str, tuple[float, float]] = {}
        self.result: Calibration | None = None
        self.error: str | None = None

    @property
    def done(self) -> bool:
        return self.result is not None

    @property
    def step(self) -> Step:
        return STEPS[min(self._index, len(STEPS) - 1)]

    @property
    def progress(self) -> tuple[int, int]:
        return self._index + 1, len(STEPS)

    def update(self, pose: Pose | None, now: float) -> None:
        if self.done:
            return
        if self._phase == "start":
            self._begin_prep(now)
            return
        if self._phase == "prep":
            if now - self._phase_started >= self.prep_seconds:
                self._phase = "hold"
                self._phase_started = now
                self._samples = []
                self._emit("hold", step=self.step)
            return
        # hold
        if pose is not None:
            self._samples.append((pose.yaw, pose.pitch))
        if now - self._phase_started >= self.hold_seconds:
            self._finish_hold(now)

    def _begin_prep(self, now: float) -> None:
        self._phase = "prep"
        self._phase_started = now
        self._emit("step", step=self.step, index=self._index, total=len(STEPS))

    def _finish_hold(self, now: float) -> None:
        if len(self._samples) < self.min_samples:
            self._emit("retry", step=self.step, reason="face not visible long enough")
            self._begin_prep(now)
            return
        self._medians[self.step.key] = (
            statistics.median(s[0] for s in self._samples),
            statistics.median(s[1] for s in self._samples),
        )
        self._index += 1
        if self._index < len(STEPS):
            self._begin_prep(now)
            return
        cal = build_calibration(self._medians)
        problems = cal.problems()
        if problems:
            # e.g. the head barely moved, or an edge was looked at in the wrong direction
            self.error = "; ".join(problems)
            self._emit("failed", reason=self.error)
            self._index = 0
            self._medians = {}
            self._begin_prep(now)
            return
        self.result = cal
        self._emit("done", calibration=cal)


class PoseStabilizer:
    """Detects when a face has been continuously visible and steady over ``window_seconds``."""

    def __init__(
        self,
        window_seconds: float = STABLE_WINDOW_SECONDS,
        min_samples: int = STABLE_MIN_SAMPLES,
        max_spread: float = STABLE_MAX_SPREAD,
        max_gap: float = STABLE_MAX_GAP,
    ):
        self.window_seconds = window_seconds
        self.min_samples = min_samples
        self.max_spread = max_spread
        self.max_gap = max_gap
        self._samples: list[tuple[float, float, float]] = []

    def reset(self) -> None:
        self._samples.clear()

    def update(self, pose: Pose | None, now: float) -> tuple[float, float] | None:
        """Feed a frame; returns ``(median_yaw, median_pitch)`` once the window is stable."""
        if pose is None:
            if self._samples and now - self._samples[-1][0] > self.max_gap:
                self._samples.clear()
            return None

        if self._samples and now - self._samples[-1][0] > self.max_gap:
            self._samples.clear()
        self._samples.append((now, pose.yaw, pose.pitch))

        # Keep the shortest suffix that still spans at least window_seconds.
        while (
            len(self._samples) >= 2
            and (now - self._samples[1][0]) >= self.window_seconds - 1e-9
        ):
            self._samples.pop(0)

        if now - self._samples[0][0] < self.window_seconds - 1e-9:
            return None
        if len(self._samples) < self.min_samples:
            return None

        yaws = [s[1] for s in self._samples]
        pitches = [s[2] for s in self._samples]
        if (max(yaws) - min(yaws) > self.max_spread) or (
            max(pitches) - min(pitches) > self.max_spread
        ):
            return None

        return statistics.median(yaws), statistics.median(pitches)


class RecenterSession:
    """Samples neutral ``(yaw_center, pitch_center)`` over ``hold_seconds``.

    * Manual mode (``wait_for_stable=False``): starts sampling immediately (~1.0 s).
    * Auto-recenter mode (``wait_for_stable=True``): waits for a stable face first, then emits
      a ``cue`` ("center") and samples over ``hold_seconds`` (1.5 s).
    """

    def __init__(
        self,
        on_event: EventCallback | None = None,
        *,
        hold_seconds: float = RECENTER_HOLD_SECONDS,
        min_samples: int = RECENTER_MIN_SAMPLES,
        wait_for_stable: bool = False,
        stabilizer: PoseStabilizer | None = None,
    ):
        self._emit = on_event or (lambda *a, **k: None)
        self.hold_seconds = hold_seconds
        self.min_samples = min_samples
        self.wait_for_stable = wait_for_stable
        self._stabilizer = stabilizer or PoseStabilizer()
        self._phase = "start"  # start -> (wait_stable ->) hold
        self._phase_started = 0.0
        self._samples: list[tuple[float, float]] = []
        self.result: tuple[float, float] | None = None

    @property
    def done(self) -> bool:
        return self.result is not None

    @property
    def phase(self) -> str:
        return self._phase

    def update(self, pose: Pose | None, now: float) -> None:
        if self.done:
            return
        if self._phase == "start":
            if self.wait_for_stable:
                self._phase = "wait_stable"
                self._stabilizer.reset()
                self._emit("waiting")
                # Also inspect this frame right away.
            else:
                self._begin_hold(now, is_cue=False)
                if pose is not None:
                    self._samples.append((pose.yaw, pose.pitch))
                return

        if self._phase == "wait_stable":
            stable = self._stabilizer.update(pose, now)
            if stable is not None:
                self._begin_hold(now, is_cue=True)
            return

        # hold
        if pose is not None:
            self._samples.append((pose.yaw, pose.pitch))
        if now - self._phase_started >= self.hold_seconds - 1e-9:
            self._finish_hold(now)

    def _begin_hold(self, now: float, *, is_cue: bool) -> None:
        self._phase = "hold"
        self._phase_started = now
        self._samples = []
        if is_cue:
            center_step = STEPS[0]
            self._emit(
                "cue",
                prompt=center_step.prompt,
                voice=center_step.voice,
                hold_seconds=self.hold_seconds,
            )
        else:
            self._emit("start", prompt=STEPS[0].prompt, hold_seconds=self.hold_seconds)

    def _finish_hold(self, now: float) -> None:
        if len(self._samples) < self.min_samples:
            self._emit("retry", reason="face not visible long enough")
            if self.wait_for_stable:
                self._phase = "wait_stable"
                self._stabilizer.reset()
                self._emit("waiting")
            else:
                self._begin_hold(now, is_cue=False)
            return
        self.result = (
            statistics.median(s[0] for s in self._samples),
            statistics.median(s[1] for s in self._samples),
        )
        self._emit("done", center=self.result)
