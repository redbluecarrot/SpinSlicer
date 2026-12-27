from pathlib import Path

import numpy as np
import trimesh

from spinslicer.frame_io import FrameRepository, load_manifest, sha256_file
from spinslicer.slicing_engine import ResinSettings, SliceParams, SlicingEngine
from spinslicer.workers import LoadMeshWorker


def test_manifest_identifies_the_imported_stl_after_the_file_changes(tmp_path):
    source = tmp_path / "Деталь с отверстием.stl"
    trimesh.creation.annulus(r_min=2, r_max=5, height=4).export(source)
    original = sha256_file(str(source))
    meshes, errors = [], []
    worker = LoadMeshWorker(str(source))
    worker.loaded.connect(lambda _, mesh: meshes.append(mesh))
    worker.failed.connect(errors.append)
    worker.run()
    assert not errors and len(meshes) == 1
    mesh = meshes[0]
    context = {"source_path": str(source), "source_sha256": mesh.metadata["spinslicer_source_sha256"]}
    trimesh.creation.box(extents=(3, 3, 3)).export(source)
    params = SliceParams(60, 16, 32, 8, True, ResinSettings(), str(tmp_path / "кадры"))
    _, folder = SlicingEngine.run(mesh, params, manifest_context=context)
    manifest = load_manifest(folder)
    assert manifest.source_name == source.name
    assert manifest.source_sha256 == original != sha256_file(str(source))


def test_import_interrupted_by_an_editor_does_not_publish_a_mesh(tmp_path, monkeypatch):
    source = tmp_path / "editing.stl"
    trimesh.creation.box().export(source)
    read = trimesh.load

    def replace_after_read(*args, **kwargs):
        mesh = read(*args, **kwargs)
        source.write_bytes(b"partial replacement")
        return mesh

    monkeypatch.setattr(trimesh, "load", replace_after_read)
    worker = LoadMeshWorker(str(source))
    meshes, errors = [], []
    worker.loaded.connect(lambda _, mesh: meshes.append(mesh))
    worker.failed.connect(errors.append)
    worker.run()
    assert not meshes and errors and "STL" in errors[0]


def test_repeated_generation_keeps_completed_runs_and_manifest(tmp_path, monkeypatch) -> None:
    from spinslicer import __version__
    from spinslicer.optics.fastcal import BATCH_LAYERS

    mesh = trimesh.creation.box(extents=(10.0, 10.0, 10.0))
    source = tmp_path / "source.stl"
    mesh.export(source)
    output_root = tmp_path / "output_frames"
    params = SliceParams(
        diameter_mm=60.0,
        grid_res=16,
        output_res=32,
        num_frames=8,
        fill_holes=True,
        resin=ResinSettings(),
        output_dir=str(output_root),
    )
    context = {
        "source_path": str(source),
        "transform_matrix": np.eye(4, dtype=np.float64).tolist(),
        "units": "mm",
    }

    monkeypatch.setenv("SPINSLICER_ENGINE_MB", "160")
    monkeypatch.setenv("SPINSLICER_THREADS", "1")
    _, first_run = SlicingEngine.run(mesh, params, manifest_context=context)
    monkeypatch.setenv("SPINSLICER_ENGINE_MB", "512")
    _, second_run = SlicingEngine.run(mesh, params, manifest_context=context)

    runs = sorted(path for path in output_root.iterdir() if path.is_dir())
    assert len(runs) == 2
    assert first_run != second_run
    assert all((path / "manifest.json").exists() for path in runs)

    info = FrameRepository.validate(str(output_root))
    manifest = load_manifest(info.resolved_dir)
    assert info.frame_count == 8
    assert manifest is not None and manifest.complete
    assert manifest.source_name == Path(source).name
    assert manifest.source_sha256 == sha256_file(str(source))
    assert manifest.transform_matrix[0][0] == 1.0
    assert manifest.machine_profile["name"] == "offline-unbound"
    assert manifest.resin_profile["base_exposure_s"] == 1.0
    assert manifest.frame_schedule["angles_deg"] == [90.0, 135.0, 180.0, 225.0, 270.0, 315.0, 0.0, 45.0]
    first = load_manifest(first_run).slice_parameters["optimizer_run"]
    second = load_manifest(second_run).slice_parameters["optimizer_run"]
    assert first["memory_budget_mb"] == 160
    assert second["memory_budget_mb"] == 512
    assert first["layers_per_batch"] == BATCH_LAYERS
    assert first["threads"] == first["max_parallel_batches"] == 1
    assert first["multigrid"] is False
    assert first["spinslicer"] == __version__
    assert first["numpy"] == np.__version__
    assert first["scipy"]
