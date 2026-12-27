import numpy as np
import trimesh

from spinslicer.model_node import ModelNode


def test_world_bounds_track_rotations_and_nonuniform_scale_without_changing_local_controls():
    node = ModelNode(trimesh.creation.box(extents=(8.0, 10.0, 30.0)))
    node.transform.scale = np.array([1.5, 2.0, 0.5])
    node.set_rotation_deg(x=90)
    node.set_translation_mm(z=4)
    bounds = node.world_bounds()
    assert np.allclose(node.current_size_mm(), [12, 20, 15])
    assert np.allclose(bounds.size, [12, 15, 20])
    assert np.allclose((bounds.bottom, bounds.top), [-6, 14])
    assert np.isclose(bounds.radius, np.hypot(6, 7.5))
    assert bounds is node.world_bounds()
    node.transform.translation[0] = 2
    assert np.isclose(node.world_bounds().radius, np.hypot(8, 7.5))


def test_alignment_preserves_scale_and_yaw_and_only_suggests_a_pose_that_fits():
    node = ModelNode(trimesh.creation.box(extents=(65, 27, 8)))
    node.transform.scale = np.array([0.75, 0.8, 0.9])
    node.set_rotation_deg(z=15)
    node.set_translation_mm(z=4)
    original = node.transform.copy()
    assert 20 < node.world_bounds().radius < 28
    assert node.light_alignment(20, 45) is None
    candidate = node.light_alignment(20, 52)
    assert np.array_equal(node.matrix(), original.matrix())
    assert candidate is not None
    assert np.array_equal(candidate.scale, original.scale)
    assert candidate.rotation_deg[2] == 15
    node.transform = candidate
    assert node.world_bounds().radius < 20
    assert np.isclose(node.world_bounds().size[2], 48.75)
    assert node.light_alignment(20, 52) is None


def test_alignment_favours_centering_and_can_be_undone_from_the_real_panel(desktop_app):
    from spinslicer.app import CALSlicerMainWindow
    window = CALSlicerMainWindow()
    tab, p = window.slicer_tab, window.settings_tab
    try:
        tab._on_model_loaded("bar.stl", trimesh.creation.box(extents=(47, 10, 4)))
        node = tab._model_node
        assert tab.model_fit()[0] and not p.r_alignment.isHidden()
        p.align_button.click()
        assert p.r_alignment.isHidden() and node.world_bounds().size[2] == 47
        assert np.allclose(node.transform.scale, 1)
        p.undo_button.click()
        assert np.allclose(node.matrix(), np.eye(4)) and not p.r_alignment.isHidden()
        tab._on_model_loaded("offset.stl", trimesh.creation.box(extents=(5, 6, 9)))
        tab.rotate_by(2, 15)
        tab._on_position_changed(0, 20)
        assert not p.r_alignment.isHidden()
        p.align_button.click()
        assert np.allclose(tab._model_node.transform.rotation_deg, [0, 0, 15])
        assert np.allclose(tab._model_node.transform.translation, 0)
        assert p.r_alignment.isHidden()
        p.frames.setValue(720)
        p.speed.setValue(160)
        assert tab.model_fit()[0]  # playback limits do not invalidate geometry
        p.show_page("light")
        assert p.action_btn.isEnabled() and "30" in p.action_btn.text()
    finally:
        window.close()
        window.deleteLater()
        desktop_app.processEvents()


def test_world_bounds_include_a_spike_between_sampled_vertices():
    # Older viewport checks sampled every third vertex of this mesh.
    points = np.zeros((60000, 3))
    points[1] = (10.0, 10.0, -25.0)
    points[2] = (0.0, 0.0, 9.0)
    node = ModelNode(trimesh.Trimesh(vertices=points, faces=np.arange(60000).reshape(-1, 3), process=False))
    bounds = node.world_bounds()
    assert np.isclose(bounds.radius, np.sqrt(200))
    assert np.isclose(bounds.size[2], 34.0)


def test_transform_history_ignores_noop_keeps_axis_scale_and_drops_redo_on_edit():
    node = ModelNode(trimesh.creation.box(extents=(8, 4, 12)))
    assert not node.can_undo and not node.can_redo
    node.record_transform()
    assert not node.can_undo
    node.set_rotation_deg(x=90)
    node.transform.scale[:] = [1.25, 2.5, 0.125]
    original = node.matrix()
    node.record_transform()
    node.set_translation_mm(x=3)
    node.record_transform()
    assert node.undo() and node.can_redo
    assert np.allclose(original, node.matrix())
    assert node.undo() and not node.undo()
    assert np.allclose(np.eye(4), node.matrix())
    assert node.redo()
    assert np.allclose(original, node.matrix())
    node.set_translation_mm(z=12)
    node.record_transform()
    assert not node.can_redo and not node.redo()


def test_close_with_pending_scene_refresh_does_not_render_after_vtk_shutdown(desktop_app, monkeypatch):
    from spinslicer.app import CALSlicerMainWindow

    window = CALSlicerMainWindow()
    tab = window.slicer_tab
    view = tab.viewport
    preview = window.projector_tab
    timers = (window._scene_timer, tab._vat_timer, view._overflow_timer, preview._timer)
    calls = []
    try:
        window.settings_tab.diameter.setValue(70)
        for timer in timers:
            timer.start(50)
        assert window.close()
        assert not any(timer.isActive() for timer in timers)
        monkeypatch.setattr(view, "set_scene_frames", lambda *args: calls.append("scene"))
        monkeypatch.setattr(view, "update_scene", lambda *args: calls.append("scene"))
        monkeypatch.setattr(view, "update_vat", lambda *args: calls.append("vat"))
        tab.outputGenerated.connect(calls.append)
        window._apply_scene()
        tab._apply_vat_diameter()
        tab._on_generation_done(2, "stale")
        desktop_app.processEvents()
        assert not calls
    finally:
        for timer in timers:
            timer.stop()
        window.deleteLater()
        desktop_app.processEvents()


def test_undo_shortcuts_control_real_panel_and_reset_on_import(desktop_app, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    from spinslicer.app import CALSlicerMainWindow
    from spinslicer.i18n import language, set_language

    previous_language = language()
    window = CALSlicerMainWindow()
    tab, p = window.slicer_tab, window.settings_tab
    try:
        window.show()
        tab._on_model_loaded("part.stl", trimesh.creation.box(extents=(10, 4, 20)))
        desktop_app.processEvents()
        tab.rotate_by(0, 90)
        assert np.allclose(p._model_info_args[1], (10, 20, 4))
        assert p.undo_button.isEnabled() and not p.redo_button.isEnabled()
        tab.place_z("high")
        previous = tab._model_node.matrix()
        QTest.keyClick(window, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert p.redo_button.isEnabled() and np.allclose(tab._model_node.transform.translation, 0)
        QTest.keyClick(window, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        assert np.allclose(tab._model_node.matrix(), previous)
        p.undo_button.click()
        assert np.allclose(tab._model_node.transform.translation, 0)
        QTest.keyClick(window, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        assert np.allclose(tab._model_node.matrix(), previous)
        p.transform_panel.size_x.setFocus()
        p.transform_panel.size_x.selectAll()
        QTest.keyClicks(p.transform_panel.size_x, "15")
        assert tab._model_node.current_size_mm()[0] == 10  # typing isn't a series of edits
        QTest.keyClick(p.transform_panel.size_x, Qt.Key.Key_Return)
        assert tab._model_node.current_size_mm()[0] == 15
        p.undo_button.click()
        assert np.allclose(tab._model_node.matrix(), previous)
        tab._on_model_loaded("next.stl", trimesh.creation.box(extents=(2, 4, 6)))
        assert not p.undo_button.isEnabled() and not p.redo_button.isEnabled()
        opened = []
        monkeypatch.setattr(tab, "_on_load_clicked", lambda: opened.append(True))
        QTest.keyClick(window, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
        assert opened == [True]
    finally:
        window.close()
        window.deleteLater()
        desktop_app.processEvents()
        set_language(previous_language)


def test_matrix_from_viewport_round_trips_to_model_transform() -> None:
    node = ModelNode(trimesh.creation.box(extents=(10.0, 20.0, 30.0)))
    node.set_size_mm(x=12.0, uniform=False)
    node.set_rotation_deg(x=20.0, y=-15.0, z=35.0)
    node.set_translation_mm(x=4.0, y=-3.0, z=2.0)
    matrix = node.matrix().copy()

    restored = ModelNode(node.original_mesh)
    restored.set_matrix(matrix)

    assert np.allclose(restored.matrix(), matrix, atol=1e-8)


def test_viewport_matrix_can_keep_scale_uniform() -> None:
    node = ModelNode(trimesh.creation.box(extents=(10.0, 20.0, 30.0)))
    matrix = np.diag([2.0, 3.0, 4.0, 1.0])

    node.set_matrix(matrix, uniform=True)

    assert np.allclose(node.transform.scale, [4.0, 4.0, 4.0])


def test_uniform_matrix_resize_preserves_existing_axis_ratios() -> None:
    node = ModelNode(trimesh.creation.box(extents=(10.0, 20.0, 30.0)))
    node.transform.scale = np.array([2.0, 3.0, 4.0])
    candidate = np.diag([2.5, 3.0, 4.0, 1.0])

    node.set_matrix(candidate, uniform=True)

    assert np.allclose(node.transform.scale, [2.5, 3.75, 5.0])
