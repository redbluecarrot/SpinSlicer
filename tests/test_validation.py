from types import SimpleNamespace

import numpy as np
import pytest

from spinslicer.slicing_engine import ResinSettings, SliceParams
from spinslicer.validation import (
    ValidationError,
    estimate_layer_count,
    estimate_slicing_memory,
    preflight_mesh,
    validate_stl_path,
)


def test_physical_preflight_does_not_allow_model_in_glass_wall() -> None:
    params = valid_params()
    params.cuvette_outer_mm, params.cuvette_inner_mm = 60., 56.
    vertices = np.array([[29., 0., -1.], [29., 0.5, 1.], [28., -0.5, 0.]])
    report = preflight_mesh(make_mesh(vertices), params, vat_height_mm=96.)
    assert not report.ok
    assert any("resin" in error for error in report.errors)


def test_fastcal_memory_budget_allows_fine_grids() -> None:
    from spinslicer.constants import MAX_ESTIMATED_MEMORY_BYTES
    coarse = estimate_slicing_memory(256, 256, 360, output_res=720)
    fine = estimate_slicing_memory(384, 432, 360, output_res=720)
    assert fine > coarse
    # A 512 grid on a round vial stays inside the preflight limit.
    assert estimate_slicing_memory(512, 576, 360, output_res=1080) < MAX_ESTIMATED_MEMORY_BYTES


def test_physical_params_reject_invalid_absorption_before_slicing() -> None:
    params = valid_params()
    params.cuvette_outer_mm, params.cuvette_inner_mm = 60., 56.
    params.alpha = -0.01
    with pytest.raises(ValidationError, match="Absorption"):
        params.validate()


def make_mesh(vertices: np.ndarray, faces: np.ndarray | None = None) -> SimpleNamespace:
    if faces is None:
        faces = np.array([[0, 1, 2]], dtype=np.int64)
    return SimpleNamespace(
        vertices=vertices,
        faces=faces,
        bounds=np.vstack([vertices.min(axis=0), vertices.max(axis=0)]),
    )


def valid_params() -> SliceParams:
    return SliceParams(
        diameter_mm=60.0,
        grid_res=64,
        output_res=128,
        num_frames=30,
        fill_holes=True,
        resin=ResinSettings(),
        output_dir="output_frames",
    )


def test_slice_params_reject_zero_frames() -> None:
    params = valid_params()
    params.num_frames = 0

    with pytest.raises(ValidationError, match="num_frames"):
        params.validate()


@pytest.mark.parametrize("bad", [float("inf"), True, float("nan")])
def test_bad_numbers_are_preflight_errors_not_uncaught_exceptions(bad):
    p = valid_params()
    p.num_frames = bad
    mesh = make_mesh(np.array([[0, 0, 0], [1, 1, 1], [1, -1, 0]]))
    assert not preflight_mesh(mesh, p).ok
    assert not preflight_mesh(mesh, valid_params(), vat_height_mm=bad).ok


def test_preflight_validates_the_same_optics_as_the_engine():
    params = valid_params()
    params.cuvette_inner_mm = 61
    mesh = make_mesh(np.array([[0, 0, 0], [1, 1, 1], [1, -1, 0]]))
    assert not preflight_mesh(mesh, params, vat_height_mm=30).ok
    assert not preflight_mesh(SimpleNamespace(vertices=[1, 2], faces=None), valid_params()).ok


def test_preflight_catches_thin_model_before_worker_and_localizes_the_advice():
    from spinslicer.i18n import language, set_language
    from spinslicer.validation import format_preflight_report
    thin = make_mesh(np.array([[0, 0, 0], [1, 1, 0], [1, -1, 0.01]]))
    original = language()
    try:
        report = preflight_mesh(thin, valid_params())
        assert not report.ok and not report.estimated_layers
        set_language("ru")
        localized = format_preflight_report(report)
        assert "тонкая" in localized and "мм" in localized and "Model size" not in localized
        set_language("en")
        assert "too thin" in format_preflight_report(report)
    finally:
        set_language(original)


def test_preflight_rejects_non_finite_vertices() -> None:
    vertices = np.array([[0, 0, 0], [1, 0, 0], [0, np.inf, 1]], dtype=np.float64)
    report = preflight_mesh(make_mesh(vertices), valid_params())

    assert not report.ok
    assert any("NaN" in error or "infinite" in error for error in report.errors)


def test_preflight_rejects_model_outside_vat() -> None:
    vertices = np.array(
        [[-40, -1, -1], [40, -1, -1], [0, 40, 1]],
        dtype=np.float64,
    )
    report = preflight_mesh(make_mesh(vertices), valid_params(), vat_height_mm=96.0)

    assert not report.ok
    assert any("radius" in error for error in report.errors)


def test_preflight_accepts_finite_mesh_inside_vat() -> None:
    vertices = np.array(
        [[-10, -10, -10], [10, -10, -10], [0, 10, 10]],
        dtype=np.float64,
    )
    report = preflight_mesh(make_mesh(vertices), valid_params(), vat_height_mm=96.0)

    assert report.ok
    assert report.triangle_count == 1
    assert report.estimated_layers == estimate_layer_count(-10, 10, 60 / 128)


def test_preflight_rejects_unreasonable_render_dimensions() -> None:
    params = valid_params()
    params.grid_res = 16
    params.output_res = 4096
    vertices = np.array(
        [[-1, -1, -250], [1, -1, 250], [0, 1, 0]],
        dtype=np.float64,
    )

    report = preflight_mesh(make_mesh(vertices), params)

    assert not report.ok
    assert any("dimensions" in error for error in report.errors)


def test_stl_file_size_budget_is_checked_before_parsing(monkeypatch, tmp_path) -> None:
    from spinslicer import validation
    path = tmp_path / "too-large.stl"
    path.write_bytes(b"123")
    monkeypatch.setattr(validation, "MAX_STL_FILE_BYTES", 2)

    with pytest.raises(ValidationError, match="too large"):
        validate_stl_path(str(path))


def test_binary_stl_triangle_budget_is_checked_from_header(monkeypatch, tmp_path) -> None:
    from spinslicer import validation
    path = tmp_path / "too-many.stl"
    triangle_count = 2
    payload = bytearray(84 + 50 * triangle_count)
    payload[80:84] = triangle_count.to_bytes(4, "little")
    path.write_bytes(payload)
    monkeypatch.setattr(validation, "MAX_MESH_TRIANGLES", 1)

    with pytest.raises(ValidationError, match="triangles"):
        validate_stl_path(str(path))
