"""Camera capture + MediaPipe FaceLandmarker. The only module that touches the camera."""

from __future__ import annotations

import logging
import os
import time
import urllib.request
from pathlib import Path

import numpy as np

from .pose import Pose, matrix_to_pose
from .resources import bundled_model_path

log = logging.getLogger(__name__)

MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/face_landmarker/"
    "face_landmarker/float16/1/face_landmarker.task"
)
CACHE_DIR = Path.home() / ".cache" / "nodi"
MODEL_PATH = CACHE_DIR / "face_landmarker.task"
_MIN_MODEL_BYTES = 1_000_000  # the real file is ~3.7 MB; guards against HTML error pages


class ModelDownloadError(RuntimeError):
    pass


def ensure_model(path: Path = MODEL_PATH, url: str = MODEL_URL) -> Path:
    """Return the local model file, downloading it on first use.

    A model bundled inside Nodi.app (Contents/Resources/face_landmarker.task) is
    preferred so a distributed app works offline on its first launch.
    """
    path = Path(path)
    bundled = bundled_model_path(min_bytes=_MIN_MODEL_BYTES)
    if bundled is not None:
        log.info("using bundled face model %s", bundled)
        return bundled
    if path.is_file() and path.stat().st_size >= _MIN_MODEL_BYTES:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    log.info("downloading face_landmarker.task to %s ...", path)
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        with urllib.request.urlopen(url, timeout=60) as resp, open(tmp, "wb") as out:
            while chunk := resp.read(1 << 16):
                out.write(chunk)
        if tmp.stat().st_size < _MIN_MODEL_BYTES:
            raise ModelDownloadError(f"downloaded file is too small ({tmp.stat().st_size} bytes)")
        os.replace(tmp, path)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise ModelDownloadError(
            f"could not download the face model from {url}: {e}\n"
            f"Download it manually and save it as {path}"
        ) from e
    return path


class Camera:
    """cv2.VideoCapture wrapper that always releases the device."""

    def __init__(self, index: int = 0, fps: int = 30):
        import cv2

        self._cv2 = cv2
        self.index = index
        self._cap = cv2.VideoCapture(index)
        if self._cap.isOpened():
            self._cap.set(cv2.CAP_PROP_FPS, fps)

    @property
    def opened(self) -> bool:
        return self._cap is not None and self._cap.isOpened()

    def read(self) -> np.ndarray | None:
        """Next BGR frame, or None if the camera gave nothing."""
        if self._cap is None:
            return None
        ok, frame = self._cap.read()
        return frame if ok and frame is not None else None

    def release(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None

    def __enter__(self) -> Camera:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class HeadPoseEstimator:
    """Frame (BGR) -> Pose using FaceLandmarker's facial transformation matrix."""

    def __init__(self, model_path: Path | None = None):
        import mediapipe as mp
        from mediapipe.tasks import python as mp_python
        from mediapipe.tasks.python import vision

        self._mp = mp
        path = ensure_model() if model_path is None else Path(model_path)
        options = vision.FaceLandmarkerOptions(
            base_options=mp_python.BaseOptions(model_asset_path=str(path)),
            running_mode=vision.RunningMode.VIDEO,
            num_faces=1,
            output_face_blendshapes=False,
            output_facial_transformation_matrixes=True,
        )
        self._landmarker = vision.FaceLandmarker.create_from_options(options)
        self._last_ts_ms = -1
        self._t0 = time.monotonic()

    def estimate(self, frame_bgr: np.ndarray) -> Pose | None:
        """Pose of the first face, or None if there is no face in the frame."""
        rgb = np.ascontiguousarray(frame_bgr[:, :, ::-1])
        image = self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb)
        ts = int((time.monotonic() - self._t0) * 1000)
        if ts <= self._last_ts_ms:  # detect_for_video needs strictly increasing timestamps
            ts = self._last_ts_ms + 1
        self._last_ts_ms = ts
        result = self._landmarker.detect_for_video(image, ts)
        matrices = result.facial_transformation_matrixes
        if not matrices:
            return None
        try:
            return matrix_to_pose(np.asarray(matrices[0]))
        except ValueError:
            return None

    def close(self) -> None:
        if self._landmarker is not None:
            self._landmarker.close()
            self._landmarker = None

    def __enter__(self) -> HeadPoseEstimator:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
