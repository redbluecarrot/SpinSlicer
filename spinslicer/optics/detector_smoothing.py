"""Reduce detector stripes where moving light helps the predicted cure boundary."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

import numpy as np
from scipy.ndimage import binary_erosion, minimum_filter1d

from spinslicer.virtual_print import SCALE, VirtualPrint, cure_level

from .fastcal import FastVialEngine, polar_to_cartesian_matrix


def solid_cylinder(target: np.ndarray) -> bool:
    """A filled disk repeated through the volume, including off-axis prints."""
    full = 255.0 if target.dtype == np.uint8 else 1.0
    section = target[:, :, 0].astype(np.float64) / full
    area = section.sum()
    radius = math.sqrt(area / math.pi)  # in voxels
    if radius < 5:
        return False

    # Fit the disk at its actual position. Allow one voxel for the partially
    # covered rim and STL facets, but no holes or additional solids.
    x, y = np.ogrid[:section.shape[0], :section.shape[1]]
    cx, cy = (section * x).sum() / area, (section * y).sum() / area
    rho = np.hypot(x - cx, y - cy)
    if np.any(section[rho < radius - 1] < 1 - 1e-6) or np.any(section[rho > radius + 1] > 1e-6):
        return False
    return bool(np.allclose(target.min(axis=2), target.max(axis=2), rtol=0, atol=full / 255))


def _resolved_layers(target: np.ndarray) -> np.ndarray:
    """Avoid smoothing sections consisting entirely of thin features.

    Two cells across a wall can look accurate at voxel centres while the
    boundary moves between them. Require an interior cell surrounded by
    solid neighbours in the same XY plane.
    """
    full = 255 if target.dtype == np.uint8 else 1
    cores = binary_erosion(target >= 0.95 * full, structure=np.ones((3, 3, 1), bool))
    return cores.any(axis=(0, 1))


def _project_margin(engine: FastVialEngine, H, weight: np.ndarray) -> np.ndarray:
    """Apply the transpose of the virtual print's dose map H S Aᵀ."""
    polar = H.T @ weight.reshape(engine.N**2, -1)
    polar = polar.reshape(engine.op.n_theta, engine.op.grid.Q, -1)
    polar *= engine.planner.S[None, :, None]
    return engine.op.forward(polar).transpose(2, 1, 0)


def favorable_pairs(engine: FastVialEngine, target: np.ndarray, frames: np.ndarray,
                    reference: VirtualPrint, check: Callable[[], None]) -> np.ndarray:
    """One bit per adjacent detector pair, computed in bounded batches.

    Near the gel point, more light helps inside the part and hurts outside.
    Project that signed sensitivity back to the detector with the transpose
    of the virtual print's dose map H S Aᵀ. A transfer from the brighter bin
    to the dimmer one is favorable if it increases the weighted margin.
    The 8% width includes voxels at risk under the ±5% exposure check.
    """
    nz, bins, angles = frames.shape
    pairs = np.empty((nz, (bins - 1 + 7) // 8, angles), np.uint8)
    H = polar_to_cartesian_matrix(engine.op.grid, engine.N, engine.span)
    scale = np.float32(reference.metrics["best_exposure"] / SCALE)
    step = min(16, engine.batch)
    for z in range(0, nz, step):
        check()
        block = slice(z, z + step)
        resolved = _resolved_layers(target[:, :, block])
        if not resolved.any():
            pairs[block] = 0
            continue
        delta = (reference.cured[:, :, block].astype(np.float32) * scale - 1) / 0.08
        weight = np.exp(-np.square(delta))
        weight[target[:, :, block] < (128 if target.dtype == np.uint8 else 0.5)] *= -1
        score = _project_margin(engine, H, weight)
        change = np.diff(frames[block].astype(np.float32), axis=1)
        favorable = change * np.diff(score, axis=1) <= 0
        favorable[~resolved] = False
        pairs[block] = np.packbits(favorable, axis=1)
    return pairs


def cylinder_flux(engine: FastVialEngine, target: np.ndarray, frames: np.ndarray,
                  trial: VirtualPrint, check: Callable[[], None]) -> np.ndarray:
    """Correct an over-smoothed cylinder near its two exposure limits.

    Focus on solid voxels at risk of underexposure and empty ones at risk
    of overexposure. A cylinder repeats the same section, so average the
    sensitivities over Z and keep a single [detector pair, angle] array.
    """
    sign = np.where(target[:, :, 0] >= (128 if target.dtype == np.uint8 else .5),
                    np.float32(1), np.float32(-1))
    weight = np.zeros_like(sign)
    scale = np.float32(trial.metrics["best_exposure"] / SCALE)
    for z in range(0, target.shape[2], 16):
        check()
        dose = trial.cured[:, :, z:z + 16].astype(np.float32) * scale
        delta = (dose - 1 - sign[:, :, None] * .05) / .02
        weight += np.exp(-np.square(delta)).sum(axis=2)
    H = polar_to_cartesian_matrix(engine.op.grid, engine.N, engine.span)
    score = _project_margin(engine, H, weight * sign)[0]
    lit = frames[0] > 0
    flux = (score[:-1] - score[1:]) * (lit[:-1] & lit[1:])
    # Limit the net correction to 3% of full light at any detector bin.
    peak = np.max(np.abs(np.diff(flux, axis=0, prepend=np.float32(0), append=np.float32(0))))
    if peak > 0:
        flux *= np.float32(.03 / peak)
    return flux


@dataclass(frozen=True)
class DetectorSmoothing:
    favorable: np.ndarray | None
    strength: float
    correction: np.ndarray | None = None

    def apply(self, light: np.ndarray, *, layers: list[int] | None = None,
              angle: int | None = None) -> None:
        """Redistribute linear light in-place, before resizing and gamma.

        Simulate a batch [z, detector, angle] or export one [z, detector] frame.
        Each pair exchanges at most a quarter of its difference. No light
        crosses a dark bin, a row boundary or the ends of the detector.
        """
        left, right = light[:, :-1], light[:, 1:]
        if self.favorable is None:
            # A solid upright cylinder has no interior detail. Smooth only
            # inside the lit strip, keeping four bins at either edge intact.
            inner = minimum_filter1d(light > 0, size=9, axis=1, mode="constant")
            good = inner[:, :-1] & inner[:, 1:]
            passes = int(8 * self.strength)
            rate = 0.25
        else:
            packed = self.favorable[layers] if layers is not None else self.favorable[:, :, angle]
            good = np.unpackbits(packed, count=light.shape[1] - 1, axis=1)
            good &= (left > 0) & (right > 0)
            passes = 1
            rate = 0.25 * self.strength
        for _ in range(passes):
            flux = right - left
            flux *= good
            flux *= np.float32(rate)
            left += flux
            right -= flux
        if self.correction is not None:
            # Each bin can trade with two neighbours. Reserve half its
            # available light and headroom for each, without crossing black.
            shift = self.correction if layers is not None else self.correction[:, angle]
            flux = np.clip(shift, -0.5 * np.minimum(left, 1 - right),
                           0.5 * np.minimum(right, 1 - left))
            flux *= (left > 0) & (right > 0)
            left += flux
            right -= flux


def preserves_print(reference: VirtualPrint, trial: VirtualPrint, target: np.ndarray) -> bool:
    """Keep accuracy at the chosen exposure and on both sides of the ±5% test."""
    before, after = reference.metrics, trial.metrics
    if not (after["iou"] >= before["iou"]
            and after["minus5"]["iou"] >= before["minus5"]["iou"]
            and after["plus5"]["iou"] >= before["plus5"]["iou"]):
        return False
    if before["verdict"] == "ok" and after["verdict"] != "ok":
        return False

    # Better outer edges must not pay for a newly filled hole or missing pin.
    # Only partial-coverage boundary voxels can trade places.
    old_level, new_level = cure_level(reference), cure_level(trial)
    full = 255 if target.dtype == np.uint8 else 1
    for start in range(0, len(target), 16):
        block = slice(start, start + 16)
        old = reference.cured[block] >= old_level
        new = trial.cured[block] >= new_level
        if (np.any(old & ~new & (target[block] >= 0.95 * full))
                or np.any(~old & new & (target[block] <= 0.05 * full))):
            return False
    return True
