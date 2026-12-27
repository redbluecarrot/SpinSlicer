"""Headless smoke check of the source app and the actual release executable."""
from __future__ import annotations

import faulthandler
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np
import trimesh
from PyQt6.QtCore import QTimer

from spinslicer.frame_io import FrameRepository, load_manifest
from spinslicer.printer_controller import build_job
from spinslicer.printer_link import zeroconf_available
from spinslicer.projector_canvas import CanvasGeometry, compose
from spinslicer.qt_runtime import resource_path
from spinslicer.slicing_engine import ResinSettings, SliceParams
from spinslicer.spin_format import mp4_comment, read_spin, write_spin
from spinslicer.workers import GenerationWorker, VideoExportWorker, decode_frame


def check_release(app, window, output: Path) -> int:
    output.mkdir(parents=True, exist_ok=True)
    report = {"ok": False, "tabs": [type(window.tabs.widget(i)).__name__ for i in range(window.tabs.count())],
              "simulation_loaded": any(name in sys.modules for name in
                                       ("simulator_tab", "simulation_workbench_tab", "guided_simulation_tab", "printer_search"))}
    workers = []  # Keep all QThreads alive until the controller has joined them.
    canvas = CanvasGeometry(128, 96)
    report["assets_loaded"] = (Path(resource_path("assets/spinslicer.svg")).is_file()
                               and len(list(Path(resource_path("assets/fonts")).glob("*.ttf"))) >= 2)
    report["isolated"] = window._settings.fileName().endswith("settings.ini") and window.printer._profile is None
    report["mdns_available"] = zeroconf_available()
    report["qt_platform"] = app.platformName()
    check_viewport = app.platformName() == "xcb"
    if check_viewport:
        window.resize(1100, 680)
        window.show()

    def finish(error=None):
        if "shutdown_ok" in report:
            return
        if error:
            report["error"] = str(error)
        report["shutdown_ok"] = window.close()
        report["ok"] = (not error and report["shutdown_ok"] and not report["simulation_loaded"]
                        and report["tabs"] == ["SlicerTab", "ProjectorTab", "ProcessSettingsPanel"]
                        and report.get("frame_count") == report.get("video_frame_count") == 8
                        and report.get("manifest_complete") is True and report.get("output_forwarded") is True)
        report["ok"] = report["ok"] and all(report.get(key) is True for key in
                                            ("dose_verified", "spin_verified", "assets_loaded", "isolated"))
        if getattr(sys, "frozen", False):
            report["ok"] = report["ok"] and report["mdns_available"]
        if check_viewport:
            report["ok"] = report["ok"] and report.get("viewport_verified") is True
        (output / "self-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if not report["ok"] and sys.stderr is not None:
            print(json.dumps(report), file=sys.stderr, flush=True)
        if not report["shutdown_ok"]:
            # A running QThread must not be destroyed with the window. Wait for
            # cancellation and retain the independent process timeout.
            QTimer.singleShot(250, retry_close)
            return
        faulthandler.cancel_dump_traceback_later()
        app.exit(0 if report["ok"] else 1)

    def retry_close():
        if not window.close():
            QTimer.singleShot(250, retry_close)
            return
        faulthandler.cancel_dump_traceback_later()
        app.exit(1)

    def exported(path, info, job):
        if "shutdown_ok" in report:
            return
        try:
            capture = cv2.VideoCapture(path)
            errors = []
            try:
                while True:
                    ok, image = capture.read()
                    if not ok:
                        break
                    i = len(errors)
                    original = decode_frame(info.paths[i], info.png_sha256[i])
                    error = cv2.absdiff(image[:, :, 0], compose(original, canvas))
                    errors.append(float(np.mean(error)))
            finally:
                capture.release()
            report["video_frame_count"] = len(errors)
            report["video_max_frame_mae"] = max(errors, default=None)
            report["video_bytes"] = Path(path).stat().st_size
            package = output / "test-model.spin"
            preview, settings = window.printer._extras()
            write_spin(package, job, path, preview_png=preview, slicer_settings=settings)
            spin = read_spin(package)
            report["spin_verified"] = (
                spin.manifest["video"]["frames"] == info.frame_count
                and spin.manifest["video"]["width"] == canvas.width
                and spin.manifest["video"]["height"] == canvas.height
                and spin.read("video.mp4") == Path(path).read_bytes()
                and spin.read("preview.png").startswith(b"\x89PNG")
                and json.loads(spin.read("slicer.json"))["frame_schedule"]["png_sha256"] == list(info.png_sha256)
                and bool(errors) and max(errors) == 0.0
            )
        except Exception as exc:
            finish(exc)
            return
        finish()

    def assembled(_frames):
        if "shutdown_ok" in report:
            return
        try:
            info = window.projector_tab._source
            job = build_job(window.settings_tab, info.resolved_dir, "test-model", info.frame_count,
                            canvas.width, canvas.height, 2.0)
            worker = VideoExportWorker(info.paths, job.fps, str(output / "preview.mp4"), window,
                                       canvas=canvas, png_sha256=info.png_sha256, for_spin=True,
                                       comment=mp4_comment(job))
            workers.append(worker)
            window._job_controller.register(worker)
            worker.finished_ok.connect(lambda path: exported(path, info, job))
            worker.failed.connect(finish)
            worker.start()
        except Exception as exc:
            finish(exc)

    def generated(count, path):
        if "shutdown_ok" in report:
            return
        try:
            info = FrameRepository.validate(path)
            manifest = load_manifest(info.resolved_dir)
            report["frame_count"] = info.frame_count
            report["manifest_complete"] = bool(manifest and manifest.complete)
            statistics = dict(line.split("=", 1) for line in (Path(path) / "dose_stats.txt").read_text().splitlines())
            report["dose_rmse"] = float(statistics["rmse"])
            report["dose_verified"] = (math.isfinite(report["dose_rmse"])
                                       and statistics.get("source") == "exported_png"
                                       and (Path(path) / "reconstruction_dose.npy").is_file())
            window.slicer_tab.outputGenerated.emit(path)
            window.settings_tab.set_results(manifest.slice_parameters["print_plan"], path)
            report["output_forwarded"] = window.projector_tab._output_dir == path
            window.projector_tab._on_assemble_clicked()
            worker = window.projector_tab._assemble_worker
            worker.finished_ok.connect(assembled)
            worker.failed.connect(finish)
        except Exception as exc:
            finish(exc)

    def start():
        try:
            source = output / "test-model.stl"
            trimesh.creation.box(extents=(10, 10, 10)).export(source)
            window.slicer_tab._on_model_loaded(str(source), trimesh.load(source, force="mesh"))
            if check_viewport:
                plotter = window.slicer_tab.viewport.plotter
                plotter.render()
                pixels = plotter.screenshot(return_img=True)
                report["viewport_verified"] = bool(pixels is not None and pixels.size and np.ptp(pixels[:, :, :3]) > 10)
            node = window.slicer_tab._model_node
            node.set_rotation_deg(z=15)
            params = SliceParams(diameter_mm=window.settings_tab.vat_diameter_mm(), grid_res=24,
                                 output_res=32, num_frames=8, fill_holes=True,
                                 resin=ResinSettings(), output_dir=str(output / "frames"),
                                 optimizer_iterations=3, frame_rate_hz=2.0,
                                 cuvette_outer_mm=window.settings_tab.vat_diameter_mm(),
                                 cuvette_inner_mm=window.settings_tab.vat_diameter_mm()-4.0)
            context = {"source_path": str(source), "transform_matrix": node.matrix().tolist(), "units": "mm"}
            worker = GenerationWorker(node.get_transformed_mesh(), params, window, context)
            workers.append(worker)
            window._job_controller.register(worker)
            worker.finished_ok.connect(generated)
            worker.failed.connect(finish)
            worker.start()
        except Exception as exc:
            finish(exc)

    QTimer.singleShot(0, start)
    # A cold launch of the low-priority child can take tens of seconds under
    # load. Leave time to cancel and report before the 120 s process deadline.
    QTimer.singleShot(90000, lambda: finish("Release smoke check timed out"))
    return app.exec()
