import numpy as np
import pytest

from spinslicer.optics.detector_smoothing import (
    DetectorSmoothing,
    _resolved_layers,
    preserves_print,
    solid_cylinder,
)
from spinslicer.virtual_print import VirtualPrint


@pytest.mark.parametrize("dtype,full", [(np.uint8, 255), (np.float32, 1)])
def test_solid_cylinder_requires_a_solid_disk_in_every_layer(dtype, full):
    x, y = np.ogrid[:64, :64]
    radius = np.hypot(x - 27, y - 34)  # cylinder shifted off the rotation axis
    disk = np.clip(16.5 - radius, 0, 1)
    target = np.repeat((disk * full).astype(dtype)[:, :, None], 3, axis=2)
    assert solid_cylinder(target)

    pocket = target.copy()
    pocket[27, 34, -1] = 0
    assert not solid_cylinder(pocket)
    tube = target.copy()
    tube[radius < 14] = 0
    assert not solid_cylinder(tube)
    square = np.zeros_like(target)
    square[16:48, 16:48] = full
    assert not solid_cylinder(square)


def test_smoothing_matches_export_and_preserves_light_in_each_row():
    # Ten adjacent pairs exercise both the byte boundary and the trailing padding.
    values = np.array([0, 1, .2, .8, 0, 0, .4, .8, .5, .2, .6], np.float32)
    light = np.stack([values, values[::-1]])[:, :, None] * np.array([1, .5], np.float32)
    pairs = np.ones((2, 10, 2), bool)
    pairs[0, 2, 0] = False
    pairs[1, :, 1] = False
    smoothing = DetectorSmoothing(np.packbits(pairs, axis=1), 1.0)
    simulated = light[[1, 0]]
    smoothing.apply(simulated, layers=[1, 0])
    exported = light.copy()
    for angle in range(2):
        smoothing.apply(exported[:, :, angle], angle=angle)
    np.testing.assert_array_equal(simulated, exported[[1, 0]])
    np.testing.assert_array_equal(exported > 0, light > 0)
    np.testing.assert_array_equal(exported[1, :, 1], light[1, :, 1])
    np.testing.assert_allclose(exported.sum(axis=1), light.sum(axis=1), rtol=1e-6)
    np.testing.assert_allclose(exported[0, 1:4, 0], [.8, .4, .8])
    assert exported[0, -1, 0] == pytest.approx(.5)


@pytest.mark.parametrize("dtype,full", [(np.uint8, 255), (np.float32, 1)])
def test_thin_sections_are_excluded_independently_per_layer(dtype, full):
    target = np.zeros((9, 9, 4), dtype)
    target[1:8, 1:8, :3] = full
    target[3:6, 3:6, 0] = 0  # two-cell wall
    target[4, 4, 1] = 0      # three-cell wall
    np.testing.assert_array_equal(_resolved_layers(target), [False, True, True, False])


def test_cylinder_dose_correction_conserves_light_with_dark_and_saturated_bins():
    rng = np.random.default_rng(42)
    light = rng.random((3, 23, 5), dtype=np.float32)
    light[:, [0, 1, 21, 22]] = 0
    light[:, [2, 20]] = 1
    flux = rng.uniform(-.03, .03, (22, 5)).astype(np.float32)
    candidate = DetectorSmoothing(None, 1.0, flux)
    simulated = light.copy()
    candidate.apply(simulated, layers=[0, 1, 2])
    assert simulated.min() == 0 and simulated.max() <= 1
    assert np.all(simulated[light == 0] == 0)
    np.testing.assert_allclose(simulated.sum(axis=1), light.sum(axis=1), rtol=1e-6)
    for angle in range(light.shape[2]):
        candidate.apply(light[:, :, angle], angle=angle)
    np.testing.assert_array_equal(simulated, light)


def test_rejects_lost_pin_filled_bore_or_lower_exposure_margin():
    target = np.array([255, 0, 150, 100], np.uint8).reshape(2, 2, 1)

    def result(dose, **changes):
        metrics = dict(iou=.99, minus5={"iou": .97}, plus5={"iou": .98},
                       verdict="ok", best_exposure=1.)
        metrics.update(changes)
        return VirtualPrint(np.array(dose, np.uint8).reshape(target.shape),
                            (0., 0., 0.), (1., 1., 1.), metrics)

    original = result([140, 80, 120, 132], iou=.98)
    corrected = [132, 100, 129, 127]
    assert preserves_print(original, result(corrected), target)
    assert not preserves_print(original, result([127, 100, 129, 127]), target)
    assert not preserves_print(original, result([132, 128, 129, 127]), target)
    assert not preserves_print(original, result(corrected, iou=.97), target)
    assert not preserves_print(original, result(corrected, minus5={"iou": .95}), target)
    assert not preserves_print(original, result(corrected, plus5={"iou": .975}), target)
    assert not preserves_print(original, result(corrected, verdict="tight"), target)
