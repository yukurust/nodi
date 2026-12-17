"""Audible / console feedback during calibration (you cannot read the menu bar while
looking at the edge of the screen, so we speak the prompts)."""

from __future__ import annotations

import logging
import shutil
import subprocess

log = logging.getLogger(__name__)

_SOUND_DIR = "/System/Library/Sounds"


class Announcer:
    def __init__(self, voice: bool = True):
        self.voice = voice
        self._say = shutil.which("say")
        self._afplay = shutil.which("afplay")
        self._speech: subprocess.Popen | None = None

    def _sound(self, name: str) -> None:
        if self._afplay:
            self._spawn([self._afplay, f"{_SOUND_DIR}/{name}.aiff"])

    def _speak(self, text: str) -> None:
        if not (self.voice and self._say):
            return
        if self._speech is not None and self._speech.poll() is None:
            self._speech.terminate()
        self._speech = self._spawn([self._say, text])

    @staticmethod
    def _spawn(cmd: list[str]) -> subprocess.Popen | None:
        try:
            return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            log.debug("could not run %s", cmd, exc_info=True)
            return None

    def handle(self, kind: str, **info: object) -> None:
        """Event callback for the controller (calibration_* and recenter_* events)."""
        if kind == "calibration_step":
            step = info["step"]
            log.info("calibration %s/%s: %s", int(info["index"]) + 1, info["total"], step.prompt)
            self._speak(step.voice)
        elif kind == "calibration_hold":
            self._sound("Tink")  # hold still now
        elif kind == "calibration_retry":
            log.warning("calibration step repeated: %s", info.get("reason"))
            self._sound("Basso")
        elif kind == "calibration_failed":
            log.warning("calibration failed, starting over: %s", info.get("reason"))
            self._sound("Basso")
            self._speak("again")
        elif kind == "calibration_done":
            log.info("calibration done")
            self._sound("Glass")
        elif kind == "recenter_waiting":
            log.info("auto-recenter: waiting for stable face")
        elif kind == "recenter_cue":
            log.info("auto-recenter: %s (%.1fs)", info.get("prompt"), info.get("hold_seconds", 1.5))
            self._sound("Tink")
            self._speak(str(info.get("voice", "center")))
        elif kind == "recenter_start":
            log.info("recentering: %s (%.1fs)", info.get("prompt"), info.get("hold_seconds", 1.0))
            self._sound("Tink")
        elif kind == "recenter_retry":
            log.warning("recenter repeated: %s", info.get("reason"))
            self._sound("Basso")
        elif kind == "recenter_done":
            log.info("recenter done")
            self._sound("Glass")
        elif kind == "simple_calibration_start":
            log.info(
                "simple calibration (measuring): %s (%.1fs)",
                info.get("prompt"),
                info.get("hold_seconds", 1.2),
            )
            self._sound("Tink")
            self._speak("center")
        elif kind == "simple_calibration_retry":
            log.warning("simple calibration repeated: %s", info.get("reason"))
            self._sound("Basso")
        elif kind == "simple_calibration_done":
            log.info("simple calibration done")
            self._sound("Glass")
