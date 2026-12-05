"""The printer sketch follows the real settings, and every panel setting reaches the engine."""
from __future__ import annotations

import os

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from spinslicer.sketch_scene import (  # noqa: E402
    SceneParams,
    _beam_profile,
    bath_lines,
    beam_mesh,
    fresnel_x,
    projector_x,
    silhouette_lines,
    static_lines,
)


def test_vial_outline_scales_with_diameter() -> None:
    small = np.vstack(static_lines(SceneParams(diameter_mm=40)))
    large = np.vstack(static_lines(SceneParams(diameter_mm=80)))
    assert np.ptp(large[:, 1]) > np.ptp(small[:, 1]) * 1.6


def test_bath_is_drawn_only_with_a_bath() -> None:
    assert bath_lines(SceneParams(bath=False)) == []
    assert len(bath_lines(SceneParams(bath=True))) == 12


def test_beam_height_is_the_projector_field() -> None:
    p = SceneParams(field_mm=24, bath=True, n_resin=1.45, n_liquid=1.45)
    # a cone from the projector opens to the full field at the Fresnel lens, then stays parallel
    lens = fresnel_x(p)
    between = (lens - p.radius) / 2          # after the lens, before the vial: still parallel
    _w, h = _beam_profile(p, np.array([projector_x(p) + 1.5, lens, between]))
    assert h[0] < 0.2 * h[1]                 # the cone is narrow at the projector
    assert np.isclose(2 * h[1], 24)          # and as high as the field at the lens
    assert np.isclose(h[2], h[1])            # parallel afterwards


def test_parallel_sheet_keeps_its_width_through_the_vial() -> None:
    p = SceneParams(bath=False, n_resin=1.5)
    x = np.array([-p.radius, 0.0, p.radius])
    w, h = _beam_profile(p, x)
    assert np.allclose(w, w[0]) and np.allclose(h, h[0])


def test_absorption_fades_the_beam_inside_the_vial() -> None:
    clear = beam_mesh(SceneParams(alpha_per_mm=0.0), "#FF0000", 0.2)
    murky = beam_mesh(SceneParams(alpha_per_mm=0.04), "#FF0000", 0.2)
    assert murky.point_data["rgba"][:, 3].mean() < clear.point_data["rgba"][:, 3].mean()


def test_silhouette_follows_the_camera() -> None:
    p = SceneParams()
    a = np.vstack(silhouette_lines(p, np.array([200.0, 0.0])))
    b = np.vstack(silhouette_lines(p, np.array([0.0, 200.0])))
    assert not np.allclose(a, b)


def test_panel_settings_reach_the_engine(tmp_path, monkeypatch) -> None:
    from PyQt6.QtCore import QSettings
    from PyQt6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])
    from spinslicer import ui_panels

    settings = QSettings(str(tmp_path / "panel.ini"), QSettings.Format.IniFormat)
    settings.setValue("ui/placement", 1.0)
    settings.setValue("ui/rays", 0.0)
    monkeypatch.setattr(ui_panels, "QSettings", lambda *_args: settings)

    panel = ui_panels.ProcessSettingsPanel()
    assert panel.container_mode_value() == 2
    assert panel.projector_throw.value() == 0.0
    panel.throw_ratio.setValue(1.2)
    for bath in (False, True):
        panel.placement.setCurrentIndex(0 if bath else 1)
        for lens in (True, False):
            panel.rays.setCurrentIndex(0 if lens else 1)
            assert panel.container_mode_value() == (2 if bath else 0)
            throw = panel.projector_throw.value()
            assert throw == 0.0 if lens else throw > panel.vat_diameter_mm()
            assert panel.r_nliquid.isHidden() == (not bath)
            assert panel.r_throw.isHidden() == lens
            scene = panel.scene_params()
            assert scene.bath == bath
            assert (fresnel_x(scene) is not None) == lens

    restored = ui_panels.ProcessSettingsPanel()
    assert restored.has_bath()
    assert restored.projector_throw.value() == panel.projector_throw.value()

    panel.projector_blur.setValue(0.1)
    panel.blur_compensation.setChecked(False)
    assert panel.effective_blur_mm() == 0.0
    panel.blur_compensation.setChecked(True)
    assert np.isclose(panel.effective_blur_mm(), 0.1)
    panel.frames.setValue(720)
    panel.speed.setValue(10)
    assert np.isclose(panel.frame_rate_hz_value(), 20.0)
    panel.field_height.setValue(15)
    assert panel.printable_height_mm() == 15
    panel.diameter.setValue(70)
    assert panel.scene_params().diameter_mm == 70
    # The removed knobs are fixed at their neutral values.
    assert (panel.exposure.value(), panel.intensity.value(), panel.threshold.value()) == (1.0, 100.0, 0.0)
