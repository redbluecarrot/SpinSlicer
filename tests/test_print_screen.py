"""Frames land 1:1 on the projector screen; the cone of rays is easy to set; the game works."""
from __future__ import annotations

import os

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from spinslicer.projector_canvas import (  # noqa: E402
    CanvasGeometry,
    compose,
    cone_smear_mm,
    throw_distance_mm,
)


def test_frame_is_pasted_one_to_one_in_the_middle() -> None:
    frame = np.full((100, 720), 200, np.uint8)
    canvas = compose(frame, CanvasGeometry(1920, 1080))
    assert canvas.shape == (1080, 1920)
    rows, cols = np.nonzero(canvas)
    assert (cols.min(), cols.max() + 1) == (600, 1320)
    assert (rows.min(), rows.max() + 1) == (490, 590)
    assert canvas.sum() == frame.sum()          # no resampling, no stretching


def test_offset_moves_and_crops() -> None:
    frame = np.full((10, 20), 255, np.uint8)
    g = CanvasGeometry(40, 20, offset_x=25)
    assert not g.fits(20, 10)
    canvas = compose(frame, g)
    assert canvas[5:15, 35:].all() and not canvas[:, :35].any()
    assert canvas.sum() < frame.sum()


def test_throw_ratio_to_distance() -> None:
    # Vial 50 mm over 1000 px of a 1920 px screen → picture 96 mm wide; ratio 1.5 → 144 mm.
    assert np.isclose(throw_distance_mm(1.5, 50, 1000, 1920), 144.0)
    assert cone_smear_mm(0, 10, 20) == 0.0
    assert cone_smear_mm(200, 10, 20) > cone_smear_mm(400, 10, 20)


def test_export_writes_the_projector_size(tmp_path) -> None:
    from PyQt6.QtCore import QCoreApplication

    _app = QCoreApplication.instance() or QCoreApplication([])
    from spinslicer.workers import VideoExportWorker, _ffmpeg_executable

    if _ffmpeg_executable() is None:
        return
    frames = [np.full((40, 64), 120, np.uint8) for _ in range(4)]
    out = tmp_path / "v.mp4"
    worker = VideoExportWorker(frames, 24.0, str(out), canvas=CanvasGeometry(320, 180))
    errors: list[str] = []
    worker.failed.connect(errors.append)
    worker.run()
    assert not errors
    import cv2
    cap = cv2.VideoCapture(str(out))
    ok, image = cap.read()
    assert ok and image.shape[:2] == (180, 320)


def test_game_cures_the_part_silhouette() -> None:
    from PyQt6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])
    import trimesh

    from spinslicer.pixel_game import PixelGame, silhouette_from_mesh

    box = trimesh.creation.box(extents=(20, 10, 10))
    grid = silhouette_from_mesh(box)
    assert grid.sum() > 20
    game = PixelGame()
    game.set_shape(grid)
    rows, cols = np.nonzero(grid)
    game.simulate_hit(int(rows.max()), int(cols[rows.argmax()]))
    assert 0 < game.cured_fraction() < 1


def test_brightness_scales_light_not_gray_code() -> None:
    from spinslicer.video_tab import brightness_lut
    lut = brightness_lut(0.5, 2.2)
    light = (lut.astype(float) / 255) ** 2.2
    full = (np.arange(256) / 255) ** 2.2
    assert lut[0] == 0 and lut[255] == round(255 * 0.5 ** (1 / 2.2))
    np.testing.assert_allclose(light[64:], 0.5 * full[64:], rtol=0.03)   # half the light
    assert (brightness_lut(1.0, 2.2) == np.arange(256)).all()


def test_narrow_print_panel_keeps_output_actions_in_view(tmp_path) -> None:
    from PyQt6.QtWidgets import QApplication

    from spinslicer.theme import apply_theme
    from spinslicer.ui_panels import ProcessSettingsPanel
    from spinslicer.video_tab import DoseCard

    app = QApplication.instance() or QApplication([])
    apply_theme(app, True)
    panel = ProcessSettingsPanel()
    panel.attach_dose_card(DoseCard())
    panel.resize(360, 560)
    panel.show_page("print")
    panel.show()
    try:
        app.processEvents()
        assert panel.print_results.isHidden() and panel._dock.isHidden()
        panel.set_model_info("test.stl", (10.0, 10.0, 10.0), 12, 100.0)
        panel.set_results({"frame_exposure_total_s": 0.1}, str(tmp_path))
        app.processEvents()

        scroll = panel._pages["print"]
        assert scroll.horizontalScrollBar().maximum() == 0
        assert scroll.verticalScrollBar().maximum() > 0
        assert panel.print_button.isVisible() and panel.stick_button.isVisible()
        assert panel._dock.parentWidget() is panel
        top = panel._dock.y()
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        assert panel._dock.y() == top
    finally:
        panel.close()


def test_light_keeps_results_above_game_and_shows_warnings_in_notifications(tmp_path) -> None:
    from PyQt6.QtWidgets import QApplication

    from spinslicer.i18n import language, set_language
    from spinslicer.print_plan import MISSING_EXPOSURE_WARNING
    from spinslicer.theme import apply_theme
    from spinslicer.ui_panels import ProcessSettingsPanel

    app = QApplication.instance() or QApplication([])
    previous_language = language()
    set_language("ru")
    apply_theme(app, True)
    panel = ProcessSettingsPanel()
    try:
        panel.resize(360, 560)
        panel.show_page("light")
        panel.show()
        panel.set_model_info("test.stl", (10.0, 10.0, 10.0), 12, 100.0)
        panel.set_running(True, 0.3)
        app.processEvents()
        assert panel.game_box.isVisible() and panel.calc_progress.isVisible()
        progress_end = panel.calc_progress.geometry().bottom()
        assert 0 < panel.game_box.y() - progress_end <= 24
        percent_width = panel.calc_progress_value.width()
        for value in (0.09, 0.99, 1.0):
            panel.set_running(True, value)
            app.processEvents()
            assert panel.calc_progress_value.width() == percent_width

        actions: list[str] = []
        panel.actionRequested.connect(actions.append)
        panel.calc_stop.click()
        panel.calc_stop.click()
        assert actions == ["cancel_generation"]
        panel.set_calculation_cancelled()
        panel.set_running(False)
        assert panel.action_btn.text() == "Повторить расчёт"
        panel.action_btn.click()
        assert actions[-1] == "generate"
        panel.set_running(True)
        assert panel.calc_stop.isEnabled()
        assert panel.progress_bar.value() == 0 and panel.calc_progress_value.text() == "0%"

        panel.set_results({
            "print_time_s": 27.1, "print_time_min_s": 25.2, "print_time_max_s": 29.0, "revolutions": 3.2,
            "frame_exposure_total_s": 27.1 / panel.frames.value_int(),
            "virtual_print": {
                "iou": 0.95, "best": {"missing_pct": 1.2, "extra_pct": 3.1},
                "minus5": {"offset_mm": -0.02}, "plus5": {"offset_mm": 0.03},
            },
            "warnings": ["Проверить калибровку"],
        }, str(tmp_path))
        panel.set_running(False)
        app.processEvents()
        assert panel.virtual_result.y() < panel.game_box.y()
        assert panel._pages["light"].horizontalScrollBar().maximum() == 0
        assert panel._result_details["missing"][1].text() == "1,20 %"
        assert panel.virtual_result.isVisible() and panel.virtual.isHidden()
        assert panel.virtual_result.isAncestorOf(panel._result_details["missing"][1])
        preview_states: list[bool] = []
        panel.virtualToggled.connect(preview_states.append)
        panel.set_virtual_available(True)
        assert panel.virtual.isVisible() and panel.virtual.text() == "Показать в 3D"
        panel.virtual.click()
        assert panel.virtual.text() == "Скрыть 3D"
        panel.virtual.click()
        assert preview_states == [True, False]
        assert "Проверить калибровку" in panel.notifications.text.text()
        panel.notifications.toggle.click()
        panel._refresh_notifications()
        assert not panel.notifications.toggle.isChecked()
        panel.set_calculation_status("Проверка модели не пройдена.", warn=True)
        assert panel.notifications.toggle.isChecked()

        panel.show_page("print")
        assert panel.review_calc_btn.isHidden()
        assert panel.ptile_time.isVisible() and panel.ptile_time.value.text() == "27 с"
        panel.show_page("light")
        assert panel.review_calc_btn.isVisible()
        panel.review_calc_btn.click()
        assert panel.calc_block.isVisible()
        assert panel.review_calc_btn.isHidden() and panel.virtual_result.isHidden()

        panel.projector_irradiance.setValue(0)
        panel.set_virtual_available(False)
        panel.set_running(True)
        panel.set_results({
            "calibration": {"reference_pillar": 1}, "exposure_tolerance_pct": 0.0,
            "warnings": [MISSING_EXPOSURE_WARNING, "Проверить калибровку"],
        }, str(tmp_path))
        panel.set_running(False)
        assert panel.virtual_result.isHidden()
        assert panel.ptile_tol.value.text() == "нет"
        assert panel.notifications.title.text() == "Уведомления · 2"
        assert panel.notifications.text.text().split("\n\n") == [
            MISSING_EXPOSURE_WARNING,
            "Проверить калибровку",
        ]
    finally:
        panel.close()
        set_language(previous_language)


def test_projector_frame_follows_the_clock_and_stops_after_the_dose() -> None:
    """The shown frame is ⌊t·fps⌋ (no drift from timer rounding); the window closes itself
    when the planned exposure time is over and reports it as completed."""
    import time

    from PyQt6.QtGui import QGuiApplication
    from PyQt6.QtWidgets import QApplication

    from spinslicer.video_tab import ProjectorOutputWindow
    app = QApplication.instance() or QApplication([])
    frames = [np.full((8, 16), i, np.uint8) for i in range(24)]
    window = ProjectorOutputWindow(frames, CanvasGeometry(64, 32), 24.0,
                                   QGuiApplication.primaryScreen(), duration_s=0.6)
    done: list[bool] = []
    window.finished.connect(done.append)
    start = time.monotonic()
    seen = []
    while not done and time.monotonic() - start < 3:
        app.processEvents()
        if window._shown >= 0:
            seen.append((window.elapsed_s(), window._shown))
        time.sleep(0.005)
    assert done == [True]
    assert 0.55 < time.monotonic() - start < 1.5
    for t, shown in seen[5:]:
        assert abs(shown - int(t * 24) % 24) <= 1


def test_layers_pieces_stay_put_until_an_arrow_is_pressed() -> None:
    """New pieces spawn in the middle and do not slide towards a resting mouse cursor."""
    from PyQt6.QtCore import Qt

    from spinslicer.pixel_game import Layers
    game = Layers()
    game.state = "play"
    start = game.px
    for x in (0.0, 5.0, 159.0):
        game.mouse_x(x)
    assert game.px == start
    for _ in range(5):                     # drop pieces; every new one starts at the same column
        game.key_press(Qt.Key.Key_Space)
        game.flash = 0
        if game.over:
            break
        assert game.px == game.BW // 2 - 2
    game.key_press(Qt.Key.Key_Left)
    assert game.px == game.BW // 2 - 3
