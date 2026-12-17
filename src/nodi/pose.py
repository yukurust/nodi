"""Head pose from the FaceLandmarker facial transformation matrix (pure numpy).

MediaPipe returns a 4x4 matrix that maps the canonical face model into camera space
(OpenGL-style: x to the image right, y up, z towards the viewer, so the camera looks along -z
and a face looking straight into the camera has its nose along +z; metric units).

We read the direction the nose points to (the face model's +z axis, third column of the
rotation) and the face's up axis (second column). Seen from the user's seat:

* yaw   > 0: the user turns to *their* right  (the camera sees the nose move to image-left)
* pitch > 0: the user looks up
* roll  > 0: the user tilts the head towards *their* right shoulder

All angles are radians. Yaw/pitch come from the nose direction alone, so roll does not leak
into them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Pose:
    yaw: float
    pitch: float
    roll: float = 0.0


def matrix_to_pose(matrix: np.ndarray) -> Pose:
    """Extract yaw/pitch/roll from a 4x4 (or 3x3) facial transformation matrix."""
    m = np.asarray(matrix, dtype=float)
    if m.shape not in ((4, 4), (3, 3)):
        raise ValueError(f"expected a 3x3 or 4x4 matrix, got shape {m.shape}")
    rot = m[:3, :3]
    norms = np.linalg.norm(rot, axis=0)  # the matrix can contain a uniform scale
    if not np.all(norms > 1e-9) or not np.all(np.isfinite(norms)):
        raise ValueError("degenerate rotation matrix")
    rot = rot / norms
    nose = rot[:, 2]  # where the nose points, in camera space
    up = rot[:, 1]  # where the top of the head points
    yaw = math.atan2(-nose[0], nose[2])
    pitch = math.atan2(nose[1], math.hypot(nose[0], nose[2]))
    roll = math.atan2(-up[0], up[1])
    return Pose(yaw=yaw, pitch=pitch, roll=roll)


def pose_to_matrix(yaw: float, pitch: float, roll: float = 0.0) -> np.ndarray:
    """Inverse of :func:`matrix_to_pose` for the angle convention above (used in tests).

    Builds a 4x4 camera-space matrix with a translation 40 cm in front of the camera.
    """
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cr, sr = math.cos(roll), math.sin(roll)
    # yaw: user's right = camera -x, so a positive yaw rotates +z towards -x
    r_yaw = np.array([[cy, 0, -sy], [0, 1, 0], [sy, 0, cy]])
    # pitch: positive = nose goes up (+y)
    r_pitch = np.array([[1, 0, 0], [0, cp, sp], [0, -sp, cp]])
    # roll about the nose axis: positive = top of the head towards camera -x
    r_roll = np.array([[cr, -sr, 0], [sr, cr, 0], [0, 0, 1]])
    rot = r_yaw @ r_pitch @ r_roll
    out = np.eye(4)
    out[:3, :3] = rot
    out[:3, 3] = [0.0, 0.0, -40.0]
    return out
