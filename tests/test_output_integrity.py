"""A preview and an export must always belong to the same completed calculation."""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import pytest
import trimesh
from PIL import Image
from PyQt6.QtWidgets import QApplication, QMessageBox

from spinslicer.frame_io import FrameRepository, load_manifest
from spinslicer.preferences import app_settings, last_directory, remember_directory
from spinslicer.projector_canvas import CanvasGeometry
from spinslicer.slicing_engine import ResinSettings, SliceParams, SlicingEngine
from spinslicer.spin_format import PrintJob, mp4_comment, read_spin
from spinslicer.ui_panels import ProcessSettingsPanel
from spinslicer.validation import ValidationError
from spinslicer.video_tab import ProjectorTab
from spinslicer.workers import VideoExportWorker


@pytest.fixture
def panel():
    widget = ProcessSettingsPanel()
    widget.show_page("print")
    yield widget
    widget.deleteLater()


@pytest.mark.parametrize("plan", [
    {"frame_exposure_total_s": float("nan")},
    {"frame_exposure_total_s": 0.1, "warnings": [None]},
    {"frame_exposure_total_s": True},
    {"print_time_min_s": 4.0, "print_time_max_s": 1.0},
    {"virtual_print": {"best": 1}},
    {"virtual_print": {"iou": "0.9"}},
])
def test_invalid_saved_plan_hides_the_previous_export(panel, tmp_path, plan):
    panel.set_results({}, str(tmp_path))
    panel.set_results(plan, str(tmp_path))
    assert not panel.is_done() and not panel.output_dir()
    assert panel._calculation_status[1] and not panel.print_button.isEnabled()


def test_fresh_virtual_print_accepts_json_compatible_numeric_scalars(panel, tmp_path):
    plan = {"virtual_print": {"iou": np.float64(0.9), "minus5": {"offset_mm": np.float64(-0.02)}}}
    panel.set_results(plan, str(tmp_path))
    assert panel.is_done()


def test_cancelled_recalculation_cannot_reenable_the_previous_export(panel, tmp_path):
    panel.set_results({"frame_exposure_total_s": 0.1}, str(tmp_path))
    panel.set_running(True)
    panel.set_calculation_cancelled()
    panel.set_running(False)
    assert not panel.is_done()
    assert not panel.stick_button.isEnabled()
    assert panel._dock.isHidden()


def test_excessive_rate_can_be_fixed_before_calculation_without_automatic_changes(panel):
    panel.set_model_info("test.stl", (10, 10, 10), 12, 100)
    panel.set_fit(True, "")
    panel.show_page("light")
    panel.projector_hz.setValue(60)
    panel.speed.setValue(160)
    panel.frames.setValue(720)
    actions = []
    panel.actionRequested.connect(actions.append)
    assert panel.speed.value() == 160
    assert "240" in panel.action_sub.text() and "30" in panel.action_btn.text()
    panel.action_btn.click()
    assert panel.speed.value() == 30 and panel.frame_rate_hz_value() == 60
    assert not actions
    panel.action_btn.click()
    assert actions == ["generate"]


def test_bad_fit_shows_the_actual_reason_and_blocks_direct_navigation(panel):
    panel.set_model_info("test.stl", (10, 10, 10), 12, 100)
    message = "Shift along Z"
    panel.show_page("model")
    panel.set_fit(False, message)
    for page in ("light", "model"):
        panel.show_page(page)
        assert not panel.action_btn.isEnabled() and panel.action_sub.text() == message
    panel.set_fit(True, "")
    panel.diameter.setValue(20)
    panel.glass_thickness.setValue(10)
    panel.show_page("setup")
    assert not panel.action_btn.isEnabled()
    panel.glass_thickness.setValue(1.5)
    assert panel.action_btn.isEnabled()


def test_cone_depends_on_projector_width_but_alignment_does_not_change_rays(panel, tmp_path):
    panel.rays.setValue(1)
    panel.set_results({}, str(tmp_path))
    panel.offset_x.setValue(1)
    assert panel.is_done()
    old_throw = panel.throw_mm()
    panel.resolution.setValue(0)
    assert panel.throw_mm() != old_throw
    assert not panel.is_done()
    assert not panel.stick_button.isEnabled()


def test_missing_original_is_not_replaced_by_a_downscaled_preview(tmp_path, monkeypatch):
    tab = ProjectorTab()
    tab.set_output_dir(str(tmp_path))
    tab._frames = [np.ones((4, 4), dtype=np.uint8)] * 8
    tab._true_size = (1200, 1200)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[2]))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    monkeypatch.setattr(tab, "_start_export", lambda *a, **k: pytest.fail("encoded the preview"))
    monkeypatch.setattr("spinslicer.video_tab.QFileDialog.getSaveFileName",
                        lambda *a: (str(tmp_path / "bad.mp4"), ""))
    tab._on_save_clicked()
    assert errors
    assert not tab.export_spin(path=str(tmp_path / "bad.spin"))
    tab.deleteLater()


@pytest.mark.parametrize("damage", ["shift", "size"])
def test_export_never_crops_or_resamples_a_print(tmp_path, damage):
    frames = [np.ones((16, 16), dtype=np.uint8)] * 2
    if damage == "size":
        frames[1] = np.ones((14, 14), dtype=np.uint8)
    canvas = CanvasGeometry(32, 32, offset_x=9 if damage == "shift" else 0)
    output = tmp_path / "previous.mp4"
    output.write_bytes(b"old")
    worker = VideoExportWorker(frames, 24.0, str(output), canvas=canvas)
    errors = []
    worker.failed.connect(errors.append)
    worker.run()
    assert errors
    assert output.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [output]


def test_generated_frames_record_height_and_detect_a_replaced_png(tmp_path, panel):
    mesh = trimesh.creation.box(extents=(8, 8, 10))
    mesh.apply_translation([0, 0, 7.5])
    params = SliceParams(60, 16, 32, 8, True, ResinSettings(), str(tmp_path), optimizer_iterations=3)
    _, folder = SlicingEngine.run(mesh, params)
    manifest = load_manifest(folder)
    assert manifest.slice_parameters["frame_center_z_mm"] == pytest.approx(7.5)
    assert manifest.slice_parameters["optics"]["output_pixel_pitch_mm"] == 60 / 32
    panel.offset_y.setValue(2)
    panel.set_results(manifest.slice_parameters["print_plan"], folder)
    # +7.5 mm is four projector rows up; display calibration is two rows down.
    assert panel.canvas_geometry().offset_y == -2
    from spinslicer.printer_controller import build_job
    (Path(folder) / "print_plan.json").write_text('{"frame_exposure_total_s": 1000}', encoding="utf-8")
    job = build_job(panel, folder, "box", 8, *panel.screen_size(), 24.0)
    assert job.plan == manifest.slice_parameters["print_plan"]
    assert job.mp4_tag()["vial_width_px"] == 32
    with pytest.raises(ValueError):
        build_job(panel, folder, "box", 9, *panel.screen_size(), 24.0)
    assert job.video_section()["offset_px"] == [0, -2]
    assert job.printer["projector"]["offset_px"] == job.mp4_tag()["offset_px"]
    panel.offset_y.setValue(2000)
    assert not panel.stick_button.isEnabled() and panel.is_done()
    panel.offset_y.setValue(2)
    assert panel.stick_button.isEnabled()
    path = Path(folder) / "frame_0003.png"
    Image.new("L", manifest.frame_size, color=213).save(path)
    with pytest.raises(ValidationError, match="frame_0003.png"):
        FrameRepository.validate(folder)


@pytest.fixture
def ready_tab(tmp_path, monkeypatch):
    source = tmp_path / "свет"
    source.mkdir()
    for i in range(4):
        Image.new("L", (32, 24), i * 60).save(source / f"frame_{i:04d}.png")
    tab = ProjectorTab()
    tab.set_output_dir(str(source))
    tab.set_canvas(CanvasGeometry(64, 48))
    tab.job_provider = lambda n, w, h, fps: PrintJob("деталь", n, fps, w, h)
    errors = []
    tab.spinFailed.connect(errors.append)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    yield tab, source, errors
    tab._job_controller.shutdown()
    QApplication.processEvents()
    tab.deleteLater()


def _wait_for_export(tab):
    end = time.monotonic() + 15
    while tab.busy() and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)
    QApplication.processEvents()
    assert not tab.busy()


def test_window_remembers_size_on_normal_close(desktop_app):
    from spinslicer.app import CALSlicerMainWindow

    window = CALSlicerMainWindow()
    window.resize(900, 600)
    window.show()
    desktop_app.processEvents()
    try:
        geometry = window.saveGeometry()
        assert window.close()
        assert app_settings().value("ui/window_geometry") == geometry
        window.resize(1200, 760)
        window.restore_window()
        assert window.width() < 1200 and window.height() < 760
    finally:
        window.close()
        window.deleteLater()
        desktop_app.processEvents()


@pytest.mark.parametrize("kind", ["spin", "mp4", "ramp"])
def test_implicit_suffix_needs_overwrite_confirmation(ready_tab, tmp_path, monkeypatch, kind):
    tab, _, errors = ready_tab
    chosen = tmp_path / "корпус"
    existing = chosen.with_suffix(".spin" if kind == "spin" else ".mp4")
    existing.write_bytes(b"keep")
    monkeypatch.setattr("spinslicer.video_tab.QFileDialog.getSaveFileName", lambda *a: (str(chosen), ""))
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: questions.append(a) or QMessageBox.StandardButton.No)
    if kind == "spin":
        assert not tab.export_spin()
    elif kind == "mp4":
        tab._on_save_clicked()
    else:
        tab._on_ramp_clicked()
    assert len(questions) == 1 and existing.name in questions[0][2]
    assert questions[0][-1] == QMessageBox.StandardButton.No
    assert existing.read_bytes() == b"keep"
    assert not tab.busy() and not errors and not last_directory("export")


def test_successful_export_remembers_its_own_directory(ready_tab, tmp_path, monkeypatch):
    tab, source, errors = ready_tab
    remember_directory("stl", str(source / "гайка.stl"))
    chosen = tmp_path / "корпус"
    existing = chosen.with_suffix(".spin")
    existing.write_bytes(b"replace")
    monkeypatch.setattr("spinslicer.video_tab.QFileDialog.getSaveFileName", lambda *a: (str(chosen), ""))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: None)
    assert tab.export_spin()
    _wait_for_export(tab)
    assert not errors and read_spin(existing).manifest["name"] == "деталь"
    assert last_directory("export") == str(tmp_path)
    assert last_directory("stl") == str(source)
    for bad in [None, 42, ".", str(tmp_path / "missing")]:
        app_settings().setValue("directories/stl", bad)
        assert not last_directory("stl")


def test_missing_destination_reports_one_error_without_starting(ready_tab, tmp_path):
    tab, _, errors = ready_tab
    assert not tab.export_spin(path=str(tmp_path / "removed drive" / "part.spin"))
    assert len(errors) == 1 and not tab.busy()


def test_pack_keeps_the_original_preview_and_settings(ready_tab, tmp_path):
    from spinslicer.workers import _ffmpeg_executable
    if not _ffmpeg_executable():
        pytest.skip("No H.264 encoder")
    tab, _, errors = ready_tab
    out = tmp_path / "деталь.spin"
    state = {"source": "first"}
    tab.spin_extras = lambda: (state["source"].encode(), dict(state))
    transitions, saved = [], []
    tab.exportingChanged.connect(transitions.append)
    assert tab.export_spin(path=str(out), on_saved=saved.append)
    assert tab.busy()
    state["source"] = "second"
    tab.set_output_dir("")
    _wait_for_export(tab)
    assert not errors and saved == [str(out)]
    package = read_spin(out)
    assert package.read("preview.png") == b"first"
    assert json.loads(package.read("slicer.json")) == {"source": "first"}
    assert package.manifest["video"]["frames"] == 4
    assert transitions == [True, False]
    assert not list(tmp_path.glob(".spinslicer-*"))


def test_no_low_quality_fallback_or_temp_files_for_spin(ready_tab, tmp_path, monkeypatch):
    tab, _, errors = ready_tab
    monkeypatch.setattr("spinslicer.workers._ffmpeg_executable", lambda: None)
    out = tmp_path / "keep.spin"
    out.write_bytes(b"old")
    assert tab.export_spin(path=str(out), on_saved=lambda *_: None)
    _wait_for_export(tab)
    assert len(errors) == 1 and "ffmpeg" in errors[0].lower()
    assert out.read_bytes() == b"old"
    assert not list(tmp_path.glob(".spinslicer-*"))


def test_replacing_same_size_png_during_encoding_is_detected(ready_tab, tmp_path):
    _, folder, _ = ready_tab
    info = FrameRepository.validate(str(folder))
    Image.new("L", (32, 24), 233).save(info.paths[-1])
    out = tmp_path / "never.mp4"
    worker = VideoExportWorker(info.paths, 24.0, str(out), png_sha256=info.png_sha256)
    errors = []
    worker.failed.connect(errors.append)
    worker.run()
    assert errors and "frame_0003.png" in errors[0] and not out.exists()


def test_previous_mp4_sidecar_cannot_override_new_tag(tmp_path):
    path = tmp_path / "part.mp4"
    sidecar = path.with_suffix(".spin.json")
    sidecar.write_text(mp4_comment(PrintJob("old", 4, 4.0, 32, 32)))
    tag = mp4_comment(PrintJob("new", 4, 12.0, 32, 32))
    worker = VideoExportWorker([np.ones((32, 32), np.uint8)] * 4, 12.0, str(path), comment=tag)
    worker.run()
    assert path.is_file()
    assert not sidecar.exists() or json.loads(sidecar.read_text()) == json.loads(tag)


def test_foreign_sidecar_and_video_are_not_overwritten(tmp_path):
    path = tmp_path / "part.mp4"
    path.write_bytes(b"previous")
    sidecar = path.with_suffix(".spin.json")
    sidecar.write_text('{"owner": "another tool"}')
    worker = VideoExportWorker([np.ones((32, 32), np.uint8)] * 4, 12.0, str(path),
                               comment=mp4_comment(PrintJob("new", 4, 12.0, 32, 32)))
    errors = []
    worker.failed.connect(errors.append)
    worker.run()
    assert errors and path.read_bytes() == b"previous"
    assert json.loads(sidecar.read_text()) == {"owner": "another tool"}


def test_output_stops_on_a_missing_frame_instead_of_holding_the_last_one(ready_tab):
    from spinslicer.video_tab import ProjectorOutputWindow

    _, source, _ = ready_tab
    info = FrameRepository.validate(str(source))
    Path(info.paths[1]).unlink()
    window = ProjectorOutputWindow(info.paths, CanvasGeometry(64, 48), 20.0, QApplication.primaryScreen(),
                                   duration_s=0.25, png_sha256=info.png_sha256)
    done, failures = [], []
    window.finished.connect(done.append)
    window.failed.connect(failures.append)
    end = time.monotonic() + 3
    while not done and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.005)
    assert done == [False] and failures and "2" in failures[0]
    assert window._image is None


@pytest.mark.parametrize(("ticks", "success"), [
    ([0, 0.05, 0.10, 0.15, 0.20], True),
    ([0, 0.05, 0.15], False),
    ([0, 0.05, 0.10, 0.20], False),
])
def test_direct_projection_detects_a_skipped_frame_even_at_the_end(ticks, success, monkeypatch):
    from spinslicer.video_tab import ProjectorOutputWindow

    frames = [np.full((8, 8), i, dtype=np.uint8) for i in range(4)]
    window = ProjectorOutputWindow(frames, CanvasGeometry(64, 48), 20.0, QApplication.primaryScreen(),
                                   duration_s=0.2)
    window._timer.stop()
    if window._cache._thread is not None:
        window._cache._thread.join(2)
    done, failures = [], []
    window.finished.connect(done.append)
    window.failed.connect(failures.append)
    times = iter(ticks)
    monkeypatch.setattr(window, "elapsed_s", lambda: next(times))
    for _ in ticks:
        window._next()
    assert done == [success] and bool(failures) != success


def test_projector_refuses_wrong_size_and_confirm_is_required_for_manual_exposure(ready_tab, monkeypatch):
    tab, _, _ = ready_tab
    monkeypatch.setattr(tab, "projector_screens", lambda: [QApplication.primaryScreen()])
    warnings, questions = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: questions.append(a) or QMessageBox.StandardButton.No)
    assert not tab.show_on_projector(duration_s=12)
    assert warnings and "64" in warnings[0]
    screen = QApplication.primaryScreen()
    dpr = screen.devicePixelRatio()
    tab.set_canvas(CanvasGeometry(round(screen.size().width() * dpr), round(screen.size().height() * dpr)))
    assert not tab.show_on_projector(duration_s=0)
    assert questions and questions[0][-1] == QMessageBox.StandardButton.No
    assert not tab.is_projecting()


def test_projector_locks_other_outputs_but_stop_is_available(panel, tmp_path):
    panel.set_results({}, str(tmp_path))
    panel.set_printer_connected(True, "Test")
    panel.set_projecting(0.1, 10.0)
    assert not panel.print_button.isEnabled() and not panel.stick_button.isEnabled()
    assert not panel.action_btn.isHidden() and panel.action_btn.isEnabled()
    panel.set_projecting(None)
    assert panel.print_button.isEnabled() and panel.stick_button.isEnabled()


def test_preview_tracks_export_brightness_without_changing_originals(ready_tab):
    tab, _, _ = ready_tab
    frame = np.full((16, 16), 200, np.uint8)
    tab._frames = [frame]
    tab._show(0)
    tab.set_output_light(0.5, 1)
    assert tab.preview._image.pixelColor(0, 0).red() == 100
    assert np.all(frame == 200)


def test_middle_dose_accounts_for_black_at_lower_brightness_and_can_reset(tmp_path, panel):
    from spinslicer.video_tab import DoseCard

    card = DoseCard()
    panel.attach_dose_card(card)
    dose = np.zeros((8, 8), np.float32)
    dose[5, 4] = 0.95
    np.save(tmp_path / "reconstruction_dose.npy", dose)
    np.save(tmp_path / "reconstruction_black.npy", np.minimum(dose, 0.1))
    np.save(tmp_path / "reconstruction_target.npy", np.zeros_like(dose))
    (tmp_path / "print_plan.json").write_text('{"relative_threshold_dose": 1.0}')
    (tmp_path / "dose_stats.txt").write_text("rmse=0.1")
    card.load(str(tmp_path))
    assert card._image.pixelColor(5, 3) != card._image.pixelColor(0, 0)  # +x right, +y up
    assert card._image.pixelColor(4, 5) == card._image.pixelColor(0, 0)
    assert card._display_dose()[5, 4] == pytest.approx(0.95)
    card.set_brightness(0.5)
    assert card._display_dose()[5, 4] == pytest.approx(1.05)
    assert card._dose[5, 4] == pytest.approx(0.95)
    card.set_exposure(0.8)
    assert card._display_dose()[5, 4] == pytest.approx(0.84)
    assert not card.reset_exposure.isHidden() and panel.exposure_factor() == 0.8
    card.reset_exposure.click()
    assert panel.exposure_factor() == 1 and card.reset_exposure.isHidden()
    card.load(None)
    assert card._black is None and card._image is None


def test_invalid_dose_array_cannot_crash_preview(tmp_path, panel):
    from spinslicer.video_tab import DoseCard

    card = DoseCard()
    np.save(tmp_path / "reconstruction_dose.npy", np.eye(4))
    np.save(tmp_path / "reconstruction_target.npy", np.ones((5, 2)))
    (tmp_path / "dose_stats.txt").write_text("rmse=0.2")
    card.load(str(tmp_path))
    assert card._image is None


def test_offline_primary_action_saves_and_switches_when_connected(panel, tmp_path):
    actions = []
    panel.actionRequested.connect(actions.append)
    panel.set_results({"frame_exposure_total_s": 0.1}, str(tmp_path))
    panel.print_button.click()
    assert actions == ["spin_export"]
    panel.set_printer_connected(True, "Test")
    panel.print_button.click()
    assert actions == ["spin_export", "spin_print"]
    panel.set_print_progress("Ждёт подтверждения на экране принтера")
    panel.set_virtual_available(False)
    assert not panel._dock.isHidden() and panel._dock.isAncestorOf(panel.prog_stop)
    panel.prog_stop.click()
    assert actions[-1] == "spin_stop"


@pytest.mark.parametrize(("frames", "speed", "hz", "suggested"), [
    (360, 24, 60, 20), (720, 45, 60, 30), (180, 90, 60, 60), (360, 1, 60, 6),
    (180, 240, 120, 120), (720, 240, 120, 60),
])
def test_speed_fix_only_changes_playback_and_preserves_input_dose(panel, tmp_path, frames, speed, hz, suggested):
    panel.frames.setValue(frames)
    panel.speed.setValue(speed)
    panel.projector_hz.setValue(hz)
    panel.set_results({"frame_exposure_total_s": 0.25}, str(tmp_path))
    duration = panel.print_duration_s()
    assert not panel.timing_box.isHidden() and str(suggested) in panel.speed_fix.text()
    assert panel.speed.value() == speed
    panel.speed_fix.click()
    assert panel.is_done() and panel.speed.value() == suggested
    assert panel.timing_box.isHidden()
    assert panel.print_duration_s() == pytest.approx(duration)
    assert panel.frame_rate_hz_value() <= hz


@pytest.mark.parametrize("speed", [24, 30])
def test_speed_fix_leaves_room_for_whole_turns_at_the_display_limit(panel, tmp_path, speed):
    # M20 at 720 angles. 6 turns in 71.36 s would need 60.54 fps on a 60 Hz projector.
    panel.frames.setValue(720)
    panel.speed.setValue(speed)
    panel.projector_hz.setValue(60)
    panel.set_results({"frame_exposure_total_s": 71.36385856 / 720}, str(tmp_path))
    assert not panel.timing_box.isHidden()
    assert panel.speed.value() == speed
    panel.speed_fix.click()
    assert panel.speed.value() == 15
    assert panel.timing_box.isHidden()
    assert panel.print_duration_s() == pytest.approx(71.36385856)


def test_exact_whole_turns_can_still_use_all_refreshes(panel, tmp_path):
    panel.frames.setValue(720)
    panel.projector_hz.setValue(60)
    panel.speed.setValue(30)
    panel.set_results({"frame_exposure_total_s": 72 / 720}, str(tmp_path))
    assert panel.timing_box.isHidden()


def test_duration_rounds_consistently_at_minute_boundaries(panel):
    assert panel._secs(59.6) == "1:00"
    assert panel._secs(60.62) == "1:01"
    assert panel._secs(119.8) == "2:00"


def test_status_bar_tracks_confirmation_and_failure_instead_of_stale_upload_progress(desktop_app):
    from spinslicer.app import CALSlicerMainWindow
    window = CALSlicerMainWindow()
    try:
        window._select_page("print")
        window._set_progress(0.9, "Отправка на принтер 90%")
        panel = window.settings_tab
        panel.set_print_progress("Ждёт подтверждения на экране принтера")
        assert window._status_label.text() == panel.prog_stage.text()
        assert window._progress_bar.isHidden()
        panel.set_print_progress("")
        panel.set_print_status("Message from printer", warn=True)
        assert window._status_label.text() == "Message from printer"
        window._select_page("light")
        window._set_progress(0.2, "Slicing another file")
        panel.set_print_status("Printer stopped")
        assert window._status_label.text() == "Slicing another file"
    finally:
        window.close()
        window.deleteLater()
        desktop_app.processEvents()
