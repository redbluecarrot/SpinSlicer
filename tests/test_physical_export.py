from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import trimesh
from PIL import Image

from spinslicer.frame_io import load_manifest
from spinslicer.optics.system_matrix import build_system_matrix
from spinslicer.slicing_engine import (
    ResinSettings,
    SliceCancelled,
    SliceParams,
    SlicingEngine,
    _exported_detector_row,
    _projection_gray,
    _relative_dose_fit,
)


def parameters(tmp_path):
    return SliceParams(
        diameter_mm=50., grid_res=24, output_res=48, num_frames=16,
        fill_holes=True, resin=ResinSettings(), output_dir=str(tmp_path),
        optimizer_iterations=3,
        cuvette_outer_mm=50., cuvette_inner_mm=46.,
        n_air=1., n_glass=1., n_liquid=1., n_resin=1.,
    )


def test_export_gain_is_global_linear_below_saturation():
    frame = np.array([0, 0.25, 0.5, 1], dtype=np.float32)
    np.testing.assert_allclose(_projection_gray(frame, 1., ResinSettings(intensity=50)), frame * 0.5)
    np.testing.assert_allclose(_projection_gray(frame, 1., ResinSettings(intensity=1)), frame * 0.01)
    assert not _projection_gray(frame, 1., ResinSettings(threshold=100)).any()


def test_exported_middle_row_combines_light_after_gamma_and_includes_row_blur():
    pixels = np.array([[255, 0], [0, 0], [0, 128]], dtype=np.uint8)
    weights = np.array([0.25, 0.5, 0.25], np.float32)
    row = _exported_detector_row(pixels, 1, 2, gamma=2.2, weights=weights)
    np.testing.assert_allclose(row, [0.25, 0.25 * (128/255) ** 2.2], rtol=1e-6)
    np.testing.assert_allclose(_exported_detector_row(pixels, 0, 2, weights=weights), [0.75, 0])


def test_finite_contrast_middle_layer_retains_the_projectors_black_floor(tmp_path):
    params = replace(parameters(tmp_path), projector_contrast=100, resin=ResinSettings(threshold=100))
    _, directory = SlicingEngine.run(trimesh.creation.box(extents=(6, 6, 4)), params)
    directory = Path(directory)
    assert not np.asarray(Image.open(directory / "frame_0000.png")).any()
    dose = np.load(directory / "reconstruction_dose.npy")
    assert np.max(dose) > 0
    np.testing.assert_allclose(dose, np.load(directory / "reconstruction_black.npy"), atol=1e-6)


def test_relative_rmse_has_no_hidden_sigmoid_and_does_not_depend_on_resolution():
    target = np.array([[0, 0.5], [1, 0]], dtype=np.float32)
    dose, error, scale = _relative_dose_fit(target * 20, target)
    np.testing.assert_allclose(dose, target)
    assert error == pytest.approx(0) and scale == pytest.approx(0.05)
    _, dark_error, _ = _relative_dose_fit(np.zeros_like(target), target)
    assert dark_error == pytest.approx(np.sqrt(np.mean(target**2)))
    _, enlarged_error, _ = _relative_dose_fit(np.zeros((4, 4)), np.tile(target, (2, 2)))
    assert enlarged_error == pytest.approx(dark_error)


def test_preview_and_rmse_are_computed_from_actual_exported_pngs(tmp_path):
    mesh = trimesh.creation.box(extents=(5, 7, 6))
    mesh.apply_translation((7, -3, 0))
    params = parameters(tmp_path)
    _, directory = SlicingEngine.run(mesh, params)
    directory = Path(directory)
    manifest = load_manifest(str(directory))
    assert manifest is not None
    # FastCAL plans with up to 2x finer detector bins than voxels (optics.fastcal.detector_bins).
    bins = int(manifest.slice_parameters["optics"].get("detector_bins", params.grid_res))
    columns = []
    for file in sorted(directory.glob("frame_*.png")):
        gray = np.asarray(Image.open(file))
        # Constant rectangular section in Z: either middle row is the target.
        columns.append(_exported_detector_row(gray, gray.shape[0] // 2, bins))
    sinogram = np.stack(columns, axis=1)
    angles = np.deg2rad((params.angle_offset_deg + np.arange(params.num_frames) * 360 / params.num_frames) % 360)
    _, adjoint = build_system_matrix(
        angles, bins, params.grid_res, params.diameter_mm,
        params.cuvette_outer_mm, params.cuvette_inner_mm,
        n_air=1., n_glass=1., n_liquid=1., n_resin=1.,
    )
    exact = (adjoint @ sinogram.T.ravel()).reshape(params.grid_res, params.grid_res)
    dose = np.load(directory / "reconstruction_dose.npy")
    if manifest.slice_parameters["optics"]["optimizer"] == "fastcal-band":
        # FastCAL previews with its own polar operator; it must agree with the
        # exact pixel-basis operator applied to the same exported PNG values.
        # The two discretisations differ most at very few angles (16 here:
        # ~14 % relative L2; ~7 % at 72 angles), where streaks are sharp.
        assert np.linalg.norm(dose - exact) / np.linalg.norm(exact) < 0.2
    else:
        np.testing.assert_allclose(dose, exact, atol=2e-6)
    target = np.load(directory / "reconstruction_target.npy")
    fitted, expected_rmse, _ = _relative_dose_fit(dose, target)
    stats = dict(line.split("=", 1) for line in (directory / "dose_stats.txt").read_text().splitlines())
    assert stats["source"] == "exported_png"
    assert float(stats["rmse"]) == pytest.approx(expected_rmse, abs=1e-7)
    assert float(stats["loss"]) == pytest.approx(np.linalg.norm(fitted-target), abs=1e-6)

    # The preview must report failure to deliver the target when all PNGs are black.
    _, dark_directory = SlicingEngine.run(mesh, replace(params, resin=ResinSettings(threshold=100)))
    assert not np.load(Path(dark_directory) / "reconstruction_dose.npy").any()
    dark_stats = dict(line.split("=", 1) for line in (Path(dark_directory) / "dose_stats.txt").read_text().splitlines())
    assert float(dark_stats["rmse"]) > 0


def test_ring_rasterization_preserves_area_and_bore_without_half_mm_outline(tmp_path):
    mesh = trimesh.creation.annulus(r_min=2., r_max=6., height=5., sections=128)
    mesh.apply_translation((2., -1., 0))
    params = replace(parameters(tmp_path), diameter_mm=20., grid_res=64, output_res=64,
                     cuvette_outer_mm=20., cuvette_inner_mm=18.)
    _, directory = SlicingEngine.run(mesh, params)
    target = np.load(Path(directory) / "reconstruction_target.npy")
    pitch = params.diameter_mm / params.grid_res
    area = float(target.sum()) * pitch**2
    assert area == pytest.approx(np.pi * (6**2 - 2**2), rel=0.05)
    centres = (np.arange(params.grid_res) + 0.5) * pitch - params.diameter_mm / 2
    assert target[np.argmin(abs(centres-2)), np.argmin(abs(centres+1))] == 0


@pytest.mark.parametrize("mode", [0, 2])
def test_solid_cylinder_has_no_vertical_banding_in_exported_frames(tmp_path, mode):
    radius = 10
    mesh = trimesh.creation.cylinder(radius=radius, height=20, sections=64)
    params = SliceParams(
        diameter_mm=60., grid_res=96, output_res=192, num_frames=72, fill_holes=True,
        resin=ResinSettings(), output_dir=str(tmp_path), container_mode=mode,
        n_resin=1.48, alpha=0.02, projector_gamma=2.2,
    )
    _, directory = SlicingEngine.run(mesh, params)
    # Inspect the inner 75% of the projected diameter. Refraction makes the
    # illuminated strip wider in air. The falloff at its edges is intentional.
    n_out = params.n_liquid if mode == 2 else params.n_air
    mid = params.output_res // 2
    half = int(0.75 * radius * params.n_resin / n_out * params.output_res / params.diameter_mm)
    for i in range(params.num_frames):
        with Image.open(Path(directory) / f"frame_{i:04d}.png") as image:
            core = np.asarray(image, dtype=np.float32)[:, mid - half:mid + half]
        assert core.min() > 0
        assert np.abs(np.diff(core, axis=1)).max() <= 5

    manifest = load_manifest(directory)
    assert manifest is not None
    plan = manifest.slice_parameters["print_plan"]
    result, baseline = plan["virtual_print"], plan["detector_smoothing"]
    assert baseline["strength"] > 0
    assert result["iou"] > 0.99
    assert result["iou"] >= baseline["baseline_iou"]
    for level in ("minus5", "plus5"):
        assert result[level]["iou"] >= baseline[f"baseline_{level}_iou"]


def _tube_params(tmp_path):
    return SliceParams(
        diameter_mm=60., grid_res=96, output_res=192, num_frames=72, fill_holes=True,
        resin=ResinSettings(), output_dir=str(tmp_path), n_resin=1.48, alpha=.02,
        projector_gamma=2.2, projector_contrast=1000.,
    )


def test_smoothing_reduces_banding_in_ring_pngs_without_losing_accuracy(tmp_path, monkeypatch):
    mesh = trimesh.creation.annulus(6, 10, 6, sections=96)
    params = _tube_params(tmp_path)

    def run():
        _, directory = SlicingEngine.run(mesh, params)
        plan = load_manifest(directory).slice_parameters["print_plan"]
        rows = []
        for path in sorted(Path(directory).glob("frame_*.png")):
            with Image.open(path) as frame:
                rows.append(np.array(frame, dtype=np.float32)[frame.height // 2])
        codes = np.stack(rows)
        lit = (codes[:, :-1] > 0) & (codes[:, 1:] > 0)
        return plan, np.linalg.norm(np.diff(codes, axis=1)[lit])

    chosen, roughness = run()
    # Force both candidates to fail. The saved plan and PNGs must then
    # describe the original, untouched projections.
    monkeypatch.setattr("spinslicer.slicing_engine.preserves_print", lambda *_: False)
    original, baseline = run()
    correction = chosen["detector_smoothing"]
    assert original["detector_smoothing"]["strength"] == 0
    assert correction["strength"] > 0
    assert roughness < 0.95 * baseline
    before, after = original["virtual_print"], chosen["virtual_print"]
    assert correction["baseline_iou"] == before["iou"]
    for level in ("best", "minus5", "plus5"):
        assert after[level]["iou"] >= before[level]["iou"]


@pytest.mark.parametrize("inner,output_res", [(9, 192), (6, 64)])
def test_skips_smoothing_for_underresolved_wall_or_downsampling(tmp_path, inner, output_res):
    mesh = trimesh.creation.annulus(inner, 10, 6, sections=96)
    params = replace(_tube_params(tmp_path), output_res=output_res)
    _, directory = SlicingEngine.run(mesh, params)
    plan = load_manifest(directory).slice_parameters["print_plan"]
    assert plan["detector_smoothing"]["strength"] == 0
    assert plan["detector_smoothing"]["baseline_iou"] == plan["virtual_print"]["iou"]


def test_cancel_smoothing_before_publishing_frames(tmp_path):
    mesh = trimesh.creation.annulus(6, 10, 6, sections=96)
    progress = []
    with pytest.raises(SliceCancelled):
        SlicingEngine.run(mesh, _tube_params(tmp_path), lambda f, _: progress.append(f),
                          lambda: bool(progress) and progress[-1] >= 0.83)
    assert progress[-1] < .90
    assert not list(tmp_path.rglob("frame_*.png"))


@pytest.mark.parametrize("height", [6.0, 8.8542, 9.8958])
def test_one_layer_is_exactly_one_projector_row(tmp_path, height):
    """Layers are sliced at the projector row pitch, so frames must have exactly one
    row per layer: rounding the part height instead stretched every frame by a row
    for some heights (10.25 mm here: 49.2 rows of 0.2 mm, 50 layers)."""
    mesh = trimesh.creation.box(extents=(5, 7, height))
    params = parameters(tmp_path)
    pitch = params.diameter_mm / params.output_res
    _, directory = SlicingEngine.run(mesh, params)
    layers = len(np.arange(-height / 2 + pitch / 2, height / 2, pitch))
    frame = np.asarray(Image.open(sorted(Path(directory).glob("frame_*.png"))[0]))
    assert frame.shape == (layers, params.output_res)
