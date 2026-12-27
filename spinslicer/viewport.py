"""
viewport.py
===========
Аппаратно ускоренный 3D-вьюпорт на PyVista (VTK) внутри Qt-виджета.

Ключевые решения, отличающие его от прототипа на matplotlib:

  • Оси и деления полностью отключены. Внутри колбы отображается условно
    бесконечная квадратная CAD-сетка дна, а фон остаётся градиентным.
  • Колба — статичная полупрозрачная геометрия ФИКСИРОВАННОГО размера
    (задаётся только диаметром из настроек). Она никогда не пересчитывается
    из-за трансформаций модели.
  • Модель добавляется во вьюпорт РОВНО ОДИН РАЗ как pv.PolyData. Любое
    масштабирование/поворот/сдвиг применяется через actor.user_matrix —
    это GPU-трансформация без пересчёта вершин на CPU, поэтому вращение
    камеры и правка ползунков остаются плавными на 60 FPS даже на тяжёлых
    STL.
  • Для очень тяжёлых мешей (сотни тысяч+ треугольников) во вьюпорте
    показывается децимированная копия — но это влияет ТОЛЬКО на отображение.
    Генерация проекций всегда использует полный original_mesh из ModelNode.
"""
from __future__ import annotations

import math
import os
import time
from typing import Any, Optional, cast

import numpy as np
import pyvista as pv
import trimesh
import trimesh.transformations as tf
import vtk
from PyQt6.QtCore import QEasingCurve, QEvent, QRect, Qt, QTimer, QVariantAnimation, pyqtSignal
from PyQt6.QtWidgets import QLabel, QVBoxLayout, QWidget
from pyvistaqt import QtInteractor

from spinslicer import theme
from spinslicer.constants import (
    MAX_VIEWPORT_TRIANGLES,
    VAT_HEIGHT_RATIO,
    VIEWPORT_ORIENTATION_AXIS_CONE_RADIUS,
    VIEWPORT_ORIENTATION_AXIS_CONE_RESOLUTION,
    VIEWPORT_ORIENTATION_AXIS_LENGTH,
    VIEWPORT_ORIENTATION_AXIS_LINE_WIDTH,
    VIEWPORT_ORIENTATION_AXIS_ORIGINS,
    VIEWPORT_ORIENTATION_AXIS_TIP_LENGTH,
    VIEWPORT_ORIENTATION_CUBE_SCALE,
    VIEWPORT_ORIENTATION_DRAG_SENSITIVITY,
    VIEWPORT_ORIENTATION_VIEWPORT,
    VIEWPORT_ORIENTATION_WIDGET_SIZE,
)
from spinslicer.i18n import tr
from spinslicer.sketch_scene import (
    SceneParams,
    SketchScene,
    _hex,
    apply_dither,
    scene_bounds,
)
from spinslicer.ui_kit import straight_lines

# How long the drawing keeps "boiling" after the last change before it holds still.
BOIL_SETTLE_S = 4.0
_WAKE_EVENTS = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.Wheel,
                QEvent.Type.KeyPress, QEvent.Type.Resize)

CameraPose = tuple[np.ndarray, np.ndarray, np.ndarray, float]
VIRTUAL_PRINT_COLOR = "#F2A541"


def _trimesh_to_pyvista(mesh: trimesh.Trimesh) -> pv.PolyData:
    faces = mesh.faces
    padded = np.hstack([np.full((len(faces), 1), 3, dtype=np.int64), faces.astype(np.int64)])
    return pv.PolyData(mesh.vertices.astype(np.float64), padded.ravel())


def overflow_mesh(display: pv.PolyData, matrix: np.ndarray, radius: float,
                  half_height: float) -> pv.PolyData | None:
    """The part of ``display`` (model coordinates) that lies outside the print zone once ``matrix``
    places it: farther than ``radius`` from the axis or more than ``half_height`` from the middle.
    Still in model coordinates, cut exactly along the zone's edge. None when all of it is inside."""
    points = np.asarray(display.points, dtype=np.float64)
    if not len(points) or radius <= 0 or half_height <= 0:
        return None
    m = np.asarray(matrix, dtype=np.float64)
    world = points @ m[:3, :3].T + m[:3, 3]
    excess = np.maximum(np.hypot(world[:, 0], world[:, 1]) - radius, np.abs(world[:, 2]) - half_height)
    if not np.any(excess > 1e-6):
        return None
    probe = pv.PolyData(points.copy(), display.faces.copy())
    # The cut runs where a value interpolated along the edges crosses zero, so a face much larger
    # than the zone (a box of twelve triangles) would be marked whole: split such faces first.
    scale = float(abs(np.linalg.det(m[:3, :3])) ** (1.0 / 3.0)) or 1.0
    try:
        fine = probe.triangulate().subdivide_adaptive(max_edge_len=min(radius, half_height) / 6.0 / scale,
                                                      max_n_passes=6)
        if 0 < fine.n_points <= 400_000:
            probe = fine
            world = np.asarray(probe.points, dtype=np.float64) @ m[:3, :3].T + m[:3, 3]
            excess = np.maximum(np.hypot(world[:, 0], world[:, 1]) - radius, np.abs(world[:, 2]) - half_height)
    except Exception:
        pass
    probe["excess"] = excess
    try:
        outside = probe.clip_scalar(scalars="excess", value=0.0, invert=False)
    except Exception:
        return None
    return outside if outside.n_points else None


def prepare_display_mesh(mesh: trimesh.Trimesh) -> pv.PolyData:
    """Viewport copy of a mesh: decimated when huge, with crease-aware normals.

    Pure VTK data work, safe in a worker thread (the loader does it so the UI
    never freezes on a 200k-triangle STL). Normals are split at sharp edges
    (feature angle 30°) so engraving and threads keep their contrast.
    """
    display = _trimesh_to_pyvista(mesh)
    if display.n_faces > MAX_VIEWPORT_TRIANGLES:
        try:
            display = display.decimate_pro(1.0 - MAX_VIEWPORT_TRIANGLES / display.n_faces, preserve_topology=True)
        except Exception:
            pass
    return display.compute_normals(
        cell_normals=False, point_normals=True, split_vertices=True, feature_angle=30.0,
        consistent_normals=True, auto_orient_normals=True,
    )


def _numpy_to_vtk_transform(matrix: np.ndarray) -> vtk.vtkTransform:
    vtk_matrix = vtk.vtkMatrix4x4()
    for row in range(4):
        for column in range(4):
            vtk_matrix.SetElement(row, column, float(matrix[row, column]))
    transform = vtk.vtkTransform()
    transform.SetMatrix(vtk_matrix)
    return transform


def _vtk_transform_to_numpy(transform: vtk.vtkTransform) -> np.ndarray:
    vtk_matrix = transform.GetMatrix()
    return np.array(
        [[vtk_matrix.GetElement(row, column) for column in range(4)] for row in range(4)],
        dtype=np.float64,
    )


def _transformed_bounds(
    bounds: np.ndarray,
    matrix: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Return the world-space AABB of a local-space bounding box."""

    local_bounds = np.asarray(bounds, dtype=np.float64)
    transform = np.asarray(matrix, dtype=np.float64)
    if local_bounds.shape != (2, 3) or transform.shape != (4, 4):
        raise ValueError("Expected bounds with shape (2, 3) and a 4x4 matrix.")
    if not np.all(np.isfinite(local_bounds)) or not np.all(np.isfinite(transform)):
        raise ValueError("Bounds and transform must contain only finite values.")

    minimum, maximum = local_bounds
    corners = np.array(
        [
            (x, y, z)
            for x in (minimum[0], maximum[0])
            for y in (minimum[1], maximum[1])
            for z in (minimum[2], maximum[2])
        ],
        dtype=np.float64,
    )
    world = (transform[:3, :3] @ corners.T).T + transform[:3, 3]
    return world.min(axis=0), world.max(axis=0)


def _compose_trs(
    scale: np.ndarray,
    angles: np.ndarray,
    translation: np.ndarray,
) -> np.ndarray:
    """Compose the transform format used by ``ModelNode``."""

    angle_values = np.asarray(angles, dtype=np.float64)
    result = tf.euler_matrix(
        float(angle_values[0]),
        float(angle_values[1]),
        float(angle_values[2]),
        axes="sxyz",
    )
    result[:3, :3] = result[:3, :3] @ np.diag(np.asarray(scale, dtype=np.float64))
    result[:3, 3] = np.asarray(translation, dtype=np.float64)
    return result


def _camera_up_vector(direction: np.ndarray) -> np.ndarray:
    """Return a camera up vector projected from the world Z axis.

    Trackball rotation can otherwise roll the camera when the pointer crosses
    the horizon. Keeping world Z as the reference makes the viewport behave
    like a CAD editor: orbiting changes azimuth/elevation without leaning the
    scene to the left or right.
    """

    view_direction = np.asarray(direction, dtype=np.float64)
    if view_direction.shape != (3,) or not np.all(np.isfinite(view_direction)):
        return np.array([0.0, 0.0, 1.0], dtype=np.float64)

    length = float(np.linalg.norm(view_direction))
    if length <= 1e-9:
        return np.array([0.0, 0.0, 1.0], dtype=np.float64)
    view_direction = np.asarray(view_direction / length, dtype=np.float64)

    world_up = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    up = world_up - np.dot(world_up, view_direction) * view_direction
    up_length = float(np.linalg.norm(up))
    if up_length <= 1e-9:
        # Looking almost straight along Z leaves no Z projection. World Y is
        # a stable fallback and still keeps the camera roll-free.
        fallback_up = np.array([0.0, 1.0, 0.0], dtype=np.float64)
        up = fallback_up - np.dot(fallback_up, view_direction) * view_direction
        up_length = float(np.linalg.norm(up))
    if up_length <= 1e-9:
        return np.array([0.0, 0.0, 1.0], dtype=np.float64)
    return up / up_length


def _slerp_unit_vectors(
    start: np.ndarray,
    target: np.ndarray,
    progress: float,
) -> np.ndarray:
    """Interpolate two unit vectors along the shortest spherical path."""

    start_vector = np.asarray(start, dtype=np.float64)
    target_vector = np.asarray(target, dtype=np.float64)
    if (
        start_vector.shape != (3,)
        or target_vector.shape != (3,)
        or not np.all(np.isfinite(start_vector))
        or not np.all(np.isfinite(target_vector))
    ):
        raise ValueError("Expected two finite 3D vectors.")

    start_length = float(np.linalg.norm(start_vector))
    target_length = float(np.linalg.norm(target_vector))
    if start_length <= 1e-9 or target_length <= 1e-9:
        raise ValueError("Cannot interpolate a zero-length vector.")
    start_vector = np.asarray(start_vector / start_length, dtype=np.float64)
    target_vector = np.asarray(target_vector / target_length, dtype=np.float64)

    fraction = float(np.clip(progress, 0.0, 1.0))
    dot = float(np.clip(np.dot(start_vector, target_vector), -1.0, 1.0))
    if dot > 0.9995:
        result = start_vector + (target_vector - start_vector) * fraction
        return result / max(float(np.linalg.norm(result)), 1e-12)

    if dot < -0.9995:
        # The shortest path is ambiguous for opposite vectors. Choose a stable
        # plane using the basis axis least aligned with the start direction.
        basis = np.zeros(3, dtype=np.float64)
        basis[int(np.argmin(np.abs(start_vector)))] = 1.0
        axis = np.cross(start_vector, basis)
        axis /= max(float(np.linalg.norm(axis)), 1e-12)
        angle = math.pi * fraction
        result = start_vector * math.cos(angle) + axis * math.sin(angle)
        return result / max(float(np.linalg.norm(result)), 1e-12)

    angle = math.acos(dot)
    sine = math.sin(angle)
    start_weight = math.sin((1.0 - fraction) * angle) / sine
    target_weight = math.sin(fraction * angle) / sine
    result = start_vector * start_weight + target_vector * target_weight
    return result / max(float(np.linalg.norm(result)), 1e-12)


def _interpolate_camera_pose(
    start: CameraPose,
    target: CameraPose,
    progress: float,
) -> CameraPose:
    """Interpolate camera position while preserving a natural orbit arc."""

    start_position, start_focal, _start_up, start_scale = start
    target_position, target_focal, _target_up, target_scale = target
    start_position = np.asarray(start_position, dtype=np.float64)
    start_focal = np.asarray(start_focal, dtype=np.float64)
    target_position = np.asarray(target_position, dtype=np.float64)
    target_focal = np.asarray(target_focal, dtype=np.float64)
    if any(
        value.shape != (3,) or not np.all(np.isfinite(value))
        for value in (start_position, start_focal, target_position, target_focal)
    ):
        raise ValueError("Camera positions and focal points must be finite 3D vectors.")

    fraction = float(np.clip(progress, 0.0, 1.0))
    start_offset = start_position - start_focal
    target_offset = target_position - target_focal
    start_distance = float(np.linalg.norm(start_offset))
    target_distance = float(np.linalg.norm(target_offset))
    if start_distance <= 1e-9 or target_distance <= 1e-9:
        raise ValueError("Camera position must differ from its focal point.")

    offset_direction = _slerp_unit_vectors(
        start_offset / start_distance,
        target_offset / target_distance,
        fraction,
    )
    focal_point = start_focal + (target_focal - start_focal) * fraction
    distance = start_distance + (target_distance - start_distance) * fraction
    position = focal_point + offset_direction * distance
    up = _camera_up_vector(focal_point - position)

    start_scale = float(start_scale)
    target_scale = float(target_scale)
    if not math.isfinite(start_scale) or start_scale <= 0.0:
        start_scale = 1.0
    if not math.isfinite(target_scale) or target_scale <= 0.0:
        target_scale = start_scale
    parallel_scale = start_scale + (target_scale - start_scale) * fraction
    return position, focal_point, up, parallel_scale


def _scale_matrix_from_box(
    candidate: np.ndarray,
    baseline: np.ndarray,
    uniform: bool,
) -> np.ndarray:
    """Convert a VTK box transform to a stable, shear-free model transform.

    ``vtkBoxRepresentation`` returns a complete transform relative to the
    original box.  Keeping its translation and rotation while extracting the
    scale avoids feeding any transient shear into ``ModelNode``.  In uniform
    mode the changed-axis ratio is applied to the complete existing scale,
    preserving proportions even after a previous non-uniform resize.
    """

    candidate_array = np.asarray(candidate, dtype=np.float64)
    baseline_array = np.asarray(baseline, dtype=np.float64)
    if (
        candidate_array.shape != (4, 4)
        or baseline_array.shape != (4, 4)
        or not np.all(np.isfinite(candidate_array))
        or not np.all(np.isfinite(baseline_array))
    ):
        return baseline_array.copy()

    try:
        candidate_scale, _candidate_shear, candidate_angles, candidate_translation, _ = (
            tf.decompose_matrix(candidate_array)
        )
        baseline_scale, _baseline_shear, _baseline_angles, _baseline_translation, _ = (
            tf.decompose_matrix(baseline_array)
        )
    except (ValueError, np.linalg.LinAlgError):
        return baseline_array.copy()

    candidate_scale = np.asarray(candidate_scale, dtype=np.float64)
    baseline_scale = np.asarray(baseline_scale, dtype=np.float64)
    if (
        candidate_scale.shape != (3,)
        or baseline_scale.shape != (3,)
        or np.any(candidate_scale <= 1e-9)
        or np.any(baseline_scale <= 1e-9)
        or not np.all(np.isfinite(candidate_scale))
        or not np.all(np.isfinite(baseline_scale))
    ):
        return baseline_array.copy()

    if uniform:
        ratios = candidate_scale / baseline_scale
        if np.any(ratios <= 1e-9) or not np.all(np.isfinite(ratios)):
            return baseline_array.copy()
        changed_axis = int(np.argmax(np.abs(np.log(ratios))))
        factor = max(float(ratios[changed_axis]), 1e-4)
        scale = baseline_scale * factor
    else:
        scale = candidate_scale

    return _compose_trs(
        scale,
        np.asarray(candidate_angles, dtype=np.float64),
        np.asarray(candidate_translation, dtype=np.float64),
    )


class _OffscreenPlotter(pv.Plotter):
    """Off-screen plotter exposing the ``interactor`` widget slot QtInteractor has."""

    def __init__(self, interactor: QWidget) -> None:
        super().__init__(off_screen=True)
        self.interactor = interactor


class Viewport3D(QWidget):
    """Qt-виджет со сценой, gizmo трансформации и навигационным ViewCube."""

    transformChanged = pyqtSignal(object)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # auto_update=False: pyvistaqt otherwise redraws the scene 5×/s forever even
        # when nothing changed. Every change here asks for its own frame (request_render).
        self._offscreen = os.environ.get("QT_QPA_PLATFORM") == "offscreen"
        self._closed = False
        if self._offscreen:
            # Headless (CI): QtInteractor builds a QOpenGLWidget, which the offscreen Qt
            # platform lacks and which then segfaults. A plain off-screen plotter plus a
            # placeholder widget keeps every other code path identical.
            self.plotter: Any = _OffscreenPlotter(QWidget(self))
        else:
            self.plotter = QtInteractor(self, auto_update=False)
        layout.addWidget(self.plotter.interactor)

        plotter = cast(Any, self.plotter)
        plotter.set_background(theme.current().view)
        self._boil_until = 0.0
        if self._offscreen:
            setattr(self.plotter, "render", lambda *args, **kwargs: None)
            if hasattr(self.plotter, "_render"):
                setattr(self.plotter, "_render", lambda *args, **kwargs: None)
        else:
            try:
                plotter.enable_anti_aliasing("msaa")
            except Exception:
                pass
        try:
            if hasattr(plotter.renderer, "disable_depth_peeling"):
                plotter.renderer.disable_depth_peeling()
        except Exception:
            pass

        self._vat_actor: Any = None
        self._bottom_plane_actor: Any = None
        self._model_actor: Any = None
        # what sticks out of the print zone is drawn over the model in the warning colour
        self._model_display: Any = None
        self._overflow_actor: Any = None
        self._print_zone: tuple[float, float] | None = None      # radius, half height (mm)
        self._overflow_timer = QTimer(self)
        self._overflow_timer.setSingleShot(True)
        self._overflow_timer.timeout.connect(self._update_overflow)
        self._virtual_actor: Any = None
        self._affine_widget: Any = None
        self._scale_widget: Any = None
        self._scale_representation: Any = None
        self._orientation_cube: Any = None
        self._orientation_axes: Any = None
        self._orientation_assembly: Any = None
        self._orientation_widget: Any = None
        self._orientation_marker_uses_custom_drag = False
        self._orientation_dragging = False
        self._orientation_drag_last: tuple[float, float] | None = None
        self._affine_enabled = False
        self._transform_mode = "move"
        self._uniform_scale = True
        self._current_diameter = 60.0
        self._camera_framed = False
        self._model_bounds: np.ndarray | None = None
        self._matrix_animation: QVariantAnimation | None = None
        self._camera_animation: QVariantAnimation | None = None
        self._affine_capture_pending = False
        self._pending_affine_start: np.ndarray | None = None
        self._scale_interaction_start_matrix: np.ndarray | None = None
        self._navigation_style: Any = None
        self._scale_handle_actors: list[Any] = []

        self._scene_params = SceneParams()
        self._sketch = SketchScene(self.plotter, theme.scene_palette())
        self._sketch_ok = True
        self._last_render_ms = 0.0
        self._render_started = 0.0
        self._render_cpu_started = 0.0
        self._render_started = time.perf_counter()
        try:
            self.plotter.renderer.AddObserver("StartEvent", self._on_render_start)
            self.plotter.renderer.AddObserver("EndEvent", self._on_render_end)
        except Exception:
            pass
        # "Line boil": three jittered copies of the drawing swapped ~7 times a second.
        self._boil_timer = QTimer(self)
        self._boil_timer.setInterval(140)
        self._boil_timer.timeout.connect(self._on_boil_tick)
        self._poke_boil()

        self.plotter.interactor.installEventFilter(self)
        self._install_navigation_style()
        # self._create_orientation_cube(plotter)

        self._reset_camera_view()

    def _create_orientation_cube(self, plotter: Any) -> None:
        """Create the draggable CAD ViewCube and its face-aligned axes."""

        try:
            interactor = self._vtk_interactor(plotter)
            if interactor is None:
                raise RuntimeError("VTK interactor is unavailable")
            cube = self._configure_orientation_cube(vtk.vtkAnnotatedCubeActor())
            axes = self._create_orientation_axes()

            assembly = vtk.vtkPropAssembly()
            assembly.AddPart(cube)
            assembly.AddPart(axes)
            assembly.AddPart(self._create_orientation_bounds_proxy())

            orientation_widget = vtk.vtkOrientationMarkerWidget()
            orientation_widget.SetOrientationMarker(assembly)
            orientation_widget.SetInteractor(plotter.iren.interactor)
            # The marker widget synchronizes its camera with this renderer.
            # Keeping the parent explicit also keeps the cube pivot at the
            # scene origin instead of letting VTK infer it from the overlay.
            orientation_widget.SetDefaultRenderer(plotter.renderer)
            orientation_widget.SetViewport(*VIEWPORT_ORIENTATION_VIEWPORT)
            orientation_widget.SetEnabled(1)
            orientation_widget.SetInteractive(0)
            self._orientation_cube = cube
            self._orientation_axes = axes
            self._orientation_assembly = assembly
            self._orientation_widget = orientation_widget
            self._orientation_marker_uses_custom_drag = True
        except Exception:
            # Keep the scene usable with older VTK builds lacking the marker
            # widget. The native camera widget is the last-resort fallback.
            try:
                camera_widget = plotter.add_camera_orientation_widget(
                    animate=True,
                    n_frames=20,
                )
                representation = camera_widget.GetRepresentation()
                if representation is not None:
                    representation.SetSize(
                        VIEWPORT_ORIENTATION_WIDGET_SIZE,
                        VIEWPORT_ORIENTATION_WIDGET_SIZE,
                    )
                    representation.AnchorToUpperLeft()
                self._orientation_cube = camera_widget.GetRepresentation()
                self._orientation_widget = camera_widget
                self._orientation_marker_uses_custom_drag = False
            except Exception:
                self._orientation_cube = None
                self._orientation_axes = None
                self._orientation_assembly = None
                self._orientation_widget = None
                self._orientation_marker_uses_custom_drag = False

    @staticmethod
    def _configure_orientation_cube(cube: Any) -> Any:
        """Configure the compact face-labeled cube without text shadows."""

        cube.SetXPlusFaceText("RIGHT")
        cube.SetXMinusFaceText("LEFT")
        cube.SetYPlusFaceText("FRONT")
        cube.SetYMinusFaceText("BACK")
        cube.SetZPlusFaceText("TOP")
        cube.SetZMinusFaceText("BOTTOM")
        cube.SetFaceTextScale(0.14)
        cube.SetFaceTextVisibility(True)
        cube.SetTextEdgesVisibility(False)
        cube.SetCubeVisibility(True)
        # vtkAnnotatedCubeActor renders its faces through an internal
        # vtkAssembly.  Scaling the outer vtkProp3D does not scale those
        # sub-actors, so the arrows would start outside the visible cube.
        # Scale the internal assembly that actually owns the cube and labels.
        cube_assembly = cube.GetAssembly()
        if cube_assembly is not None:
            cube_assembly.SetScale(
                VIEWPORT_ORIENTATION_CUBE_SCALE,
                VIEWPORT_ORIENTATION_CUBE_SCALE,
                VIEWPORT_ORIENTATION_CUBE_SCALE,
            )
        else:
            cube.SetScale(
                VIEWPORT_ORIENTATION_CUBE_SCALE,
                VIEWPORT_ORIENTATION_CUBE_SCALE,
                VIEWPORT_ORIENTATION_CUBE_SCALE,
            )
        cube.GetCubeProperty().SetColor(0.82, 0.84, 0.87)
        cube.GetXPlusFaceProperty().SetColor(0.91, 0.92, 0.94)
        cube.GetXMinusFaceProperty().SetColor(0.78, 0.80, 0.84)
        cube.GetYPlusFaceProperty().SetColor(0.86, 0.88, 0.91)
        cube.GetYMinusFaceProperty().SetColor(0.73, 0.76, 0.81)
        cube.GetZPlusFaceProperty().SetColor(0.96, 0.96, 0.97)
        cube.GetZMinusFaceProperty().SetColor(0.76, 0.78, 0.82)
        return cube

    @staticmethod
    def _create_orientation_axes() -> Any:
        """Create one flat RGB arrow per cube vertex."""

        assembly = vtk.vtkPropAssembly()
        axis_colors = (
            (1.0, 0.0, 0.0),
            (0.0, 1.0, 0.0),
            (0.0, 0.0, 1.0),
        )
        axis_directions = (
            (1.0, 0.0, 0.0),
            (0.0, 1.0, 0.0),
            (0.0, 0.0, 1.0),
        )
        axis_labels = ("X", "Y", "Z")
        for axis_index, (origin, direction, color, label) in enumerate(
            zip(
                VIEWPORT_ORIENTATION_AXIS_ORIGINS,
                axis_directions,
                axis_colors,
                axis_labels,
            )
        ):
            axis = Viewport3D._create_orientation_arrow(
                axis_index,
                origin,
                direction,
                color,
                label,
            )
            assembly.AddPart(axis)
        return assembly

    @staticmethod
    def _create_orientation_arrow(
        axis_index: int,
        origin: tuple[float, float, float],
        direction: tuple[float, float, float],
        color: tuple[float, float, float],
        label: str,
    ) -> Any:
        """Build an arrow whose line source starts exactly at ``origin``."""

        del axis_index  # Kept in the signature to make the three-axis mapping explicit.
        arrow = vtk.vtkPropAssembly()
        tip_length = (
            VIEWPORT_ORIENTATION_AXIS_LENGTH * VIEWPORT_ORIENTATION_AXIS_TIP_LENGTH
        )
        shaft_length = VIEWPORT_ORIENTATION_AXIS_LENGTH - tip_length

        shaft_end = tuple(
            origin[index] + direction[index] * shaft_length for index in range(3)
        )
        tip_center = tuple(
            origin[index] + direction[index] * (shaft_length + tip_length / 2.0)
            for index in range(3)
        )
        label_position = tuple(
            origin[index]
            + direction[index] * (VIEWPORT_ORIENTATION_AXIS_LENGTH + 0.04)
            for index in range(3)
        )

        line_source = vtk.vtkLineSource()
        line_source.SetPoint1(*origin)
        line_source.SetPoint2(*shaft_end)
        line_mapper = vtk.vtkPolyDataMapper()
        line_mapper.SetInputConnection(line_source.GetOutputPort())
        line_actor = vtk.vtkActor()
        line_actor.SetMapper(line_mapper)
        line_actor.GetProperty().SetColor(*color)
        line_actor.GetProperty().SetLineWidth(VIEWPORT_ORIENTATION_AXIS_LINE_WIDTH)
        line_actor.GetProperty().SetLighting(False)
        arrow.AddPart(line_actor)

        cone_source = vtk.vtkConeSource()
        cone_source.SetCenter(*tip_center)
        # vtkConeSource points its apex opposite to SetDirection's vector.
        # Negating it makes the apex the outward end of the arrow.
        cone_source.SetDirection(*(-value for value in direction))
        cone_source.SetHeight(tip_length)
        cone_source.SetRadius(VIEWPORT_ORIENTATION_AXIS_CONE_RADIUS)
        cone_source.SetResolution(VIEWPORT_ORIENTATION_AXIS_CONE_RESOLUTION)
        cone_mapper = vtk.vtkPolyDataMapper()
        cone_mapper.SetInputConnection(cone_source.GetOutputPort())
        cone_actor = vtk.vtkActor()
        cone_actor.SetMapper(cone_mapper)
        cone_actor.GetProperty().SetColor(*color)
        cone_actor.GetProperty().SetLighting(False)
        arrow.AddPart(cone_actor)

        caption = vtk.vtkCaptionActor2D()
        caption.SetCaption(label)
        caption.SetAttachmentPoint(*label_position)
        caption.GetCaptionTextProperty().SetColor(*color)
        caption.GetCaptionTextProperty().SetBold(True)
        caption.GetCaptionTextProperty().ShadowOff()
        caption.GetCaptionTextProperty().FrameOff()
        caption.GetCaptionTextProperty().SetBackgroundOpacity(0.0)
        caption.BorderOff()
        caption.LeaderOff()
        caption.ThreeDimensionalLeaderOff()
        caption.SetWidth(0.18)
        caption.SetHeight(0.10)
        arrow.AddPart(caption)
        return arrow

    @staticmethod
    def _configure_orientation_axis(
        axes: Any,
        axis_index: int,
        origin: tuple[float, float, float],
    ) -> Any:
        """Compatibility wrapper for callers that still expect an axes actor."""

        axes.SetOrigin(0.0, 0.0, 0.0)
        axes.SetPosition(*origin)
        lengths = [0.0, 0.0, 0.0]
        lengths[axis_index] = VIEWPORT_ORIENTATION_AXIS_LENGTH
        axes.SetTotalLength(*lengths)
        axes.SetNormalizedShaftLength(0.86, 0.86, 0.86)
        axes.SetNormalizedTipLength(
            VIEWPORT_ORIENTATION_AXIS_TIP_LENGTH,
            VIEWPORT_ORIENTATION_AXIS_TIP_LENGTH,
            VIEWPORT_ORIENTATION_AXIS_TIP_LENGTH,
        )
        axes.SetConeRadius(VIEWPORT_ORIENTATION_AXIS_CONE_RADIUS)
        axes.SetShaftTypeToLine()
        axes.SetTipTypeToCone()
        return axes

    @staticmethod
    def _create_orientation_bounds_proxy() -> Any:
        """Keep marker bounds symmetric around the cube's rotation center.

        The three edge-continuation arrows extend only in the positive axis
        directions.  ``vtkOrientationMarkerWidget`` uses the marker bounds
        for camera synchronization and requires those bounds to be symmetric
        around the origin; a transparent proxy supplies that invariant.
        """

        half_extent = (
            0.5 * VIEWPORT_ORIENTATION_CUBE_SCALE
            + VIEWPORT_ORIENTATION_AXIS_LENGTH
        )
        source = vtk.vtkCubeSource()
        source.SetBounds(
            -half_extent,
            half_extent,
            -half_extent,
            half_extent,
            -half_extent,
            half_extent,
        )
        mapper = vtk.vtkPolyDataMapper()
        mapper.SetInputConnection(source.GetOutputPort())
        proxy = vtk.vtkActor()
        proxy.SetMapper(mapper)
        proxy.GetProperty().SetOpacity(0.0)
        proxy.SetPickable(False)
        proxy.SetDragable(False)
        return proxy

    def _orientation_screen_rect(self) -> QRect | None:
        """Return the screen rectangle occupied by the custom ViewCube."""

        widget = self._orientation_widget
        interactor = getattr(self.plotter, "interactor", None)
        if (
            not self._orientation_marker_uses_custom_drag
            or widget is None
            or interactor is None
            or not widget.GetEnabled()
        ):
            return None

        width = int(interactor.width())
        height = int(interactor.height())
        if width <= 0 or height <= 0:
            return None

        viewport = tuple(float(value) for value in widget.GetViewport())
        if len(viewport) != 4 or not all(np.isfinite(value) for value in viewport):
            return None
        x_min, y_min, x_max, y_max = viewport
        left = int(round(x_min * width))
        right = int(round(x_max * width))
        top = int(round((1.0 - y_max) * height))
        bottom = int(round((1.0 - y_min) * height))
        return QRect(left, top, max(right - left, 1), max(bottom - top, 1))

    def eventFilter(self, watched: Any, event: Any) -> bool:  # noqa: N802 (Qt API name)
        """Use the ViewCube as a dedicated camera-orbit handle.

        The VTK orientation marker is intentionally non-interactive because its
        built-in interaction only moves/resizes the marker.  Capturing the
        marker's Qt rectangle lets a drag orbit the complete scene while
        leaving model transform handles and normal viewport navigation intact.
        """

        if watched is self.plotter.interactor and event.type() in _WAKE_EVENTS:
            self._poke_boil()
        if watched is self.plotter.interactor and self._orientation_marker_uses_custom_drag:
            event_type = event.type()
            if event_type == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.MouseButton.LeftButton:
                    position = event.position()
                    rect = self._orientation_screen_rect()
                    if rect is not None and rect.contains(
                        int(round(position.x())),
                        int(round(position.y())),
                    ):
                        self._stop_camera_animation()
                        self._orientation_dragging = True
                        self._orientation_drag_last = (
                            float(position.x()),
                            float(position.y()),
                        )
                        self._on_camera_interaction_start()
                        self.plotter.interactor.setCursor(Qt.CursorShape.ClosedHandCursor)
                        try:
                            self.plotter.interactor.grabMouse()
                        except RuntimeError:
                            pass
                        return True

            elif event_type == QEvent.Type.MouseMove:
                position = event.position()
                if self._orientation_dragging and self._orientation_drag_last is not None:
                    previous_x, previous_y = self._orientation_drag_last
                    dx = float(position.x()) - previous_x
                    dy = float(position.y()) - previous_y
                    self._orientation_drag_last = (
                        float(position.x()),
                        float(position.y()),
                    )
                    if dx or dy:
                        self._rotate_camera_from_orientation_drag(dx, dy)
                    return True

                rect = self._orientation_screen_rect()
                if rect is not None and rect.contains(
                    int(round(position.x())),
                    int(round(position.y())),
                ):
                    self.plotter.interactor.setCursor(Qt.CursorShape.OpenHandCursor)
                else:
                    self.plotter.interactor.unsetCursor()

            elif event_type == QEvent.Type.MouseButtonRelease:
                if (
                    self._orientation_dragging
                    and event.button() == Qt.MouseButton.LeftButton
                ):
                    self._finish_orientation_drag()
                    return True

        return super().eventFilter(watched, event)

    def _finish_orientation_drag(self) -> None:
        self._orientation_dragging = False
        self._orientation_drag_last = None
        self._on_camera_interaction_end()
        try:
            self.plotter.interactor.releaseMouse()
        except RuntimeError:
            pass
        self.plotter.interactor.setCursor(Qt.CursorShape.OpenHandCursor)

    def _rotate_camera_from_orientation_drag(self, dx: float, dy: float) -> None:
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return
        try:
            camera.Azimuth(-dx * VIEWPORT_ORIENTATION_DRAG_SENSITIVITY)
            camera.Elevation(dy * VIEWPORT_ORIENTATION_DRAG_SENSITIVITY)
            self._on_camera_interaction()
            self._render_camera()
        except (AttributeError, TypeError, ValueError):
            return

    # --- камера --------------------------------------------------------------
    def _install_navigation_style(self) -> None:
        """Use CAD-like mouse bindings and keep the camera horizon level."""

        if self._vtk_interactor(self.plotter) is None:
            return
        try:
            # Tinkercad-style navigation: left drag orbits, right drag pans,
            # and the middle button dollies. Modified buttons keep the same
            # intent instead of unexpectedly rolling or changing interaction.
            # Use terrain style to strictly lock the Z-axis (prevents rolling/crooked camera)
            self.plotter.enable_terrain_style(mouse_wheel_zooms=True)
            style = getattr(getattr(self.plotter, "iren", None), "style", None)
            if style is None:
                return
            if self._navigation_style is not style:
                style.add_observer("StartInteractionEvent", self._on_camera_interaction_start)
                style.add_observer("InteractionEvent", self._on_camera_interaction)
                style.add_observer("EndInteractionEvent", self._on_camera_interaction_end)
                self._navigation_style = style
            self._lock_camera_roll()
        except Exception:
            # Keep the viewport usable with older PyVista/VTK combinations.
            try:
                self.plotter.enable_trackball_style()
            except Exception:
                pass

    def _on_camera_interaction_start(self, *_args: object) -> None:
        """Stop programmed motion as soon as the user takes the camera back."""

        self._stop_camera_animation()

    def _on_camera_interaction(self, *_args: object) -> None:
        self._lock_camera_roll()

    def _on_camera_interaction_end(self, *_args: object) -> None:
        """Finish exactly where the pointer was released, without overshoot.

        Direct trackball updates already keep the drag smooth. A timer-driven
        post-release tail made short gestures continue moving and could cause
        a visible jump when the next gesture started.
        """

        self._lock_camera_roll()

    def _lock_camera_roll(self) -> None:
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return
        try:
            position = np.asarray(camera.position, dtype=np.float64)
            focal_point = np.asarray(camera.focal_point, dtype=np.float64)
            if (
                position.shape != (3,)
                or focal_point.shape != (3,)
                or not np.all(np.isfinite(position))
                or not np.all(np.isfinite(focal_point))
            ):
                return
            direction = focal_point - position
            up = _camera_up_vector(direction)
            camera.SetViewUp(float(up[0]), float(up[1]), float(up[2]))
        except (AttributeError, TypeError, ValueError):
            return

    def _capture_camera_pose(self) -> CameraPose | None:
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return None
        try:
            position = np.asarray(camera.position, dtype=np.float64)
            focal_point = np.asarray(camera.focal_point, dtype=np.float64)
            up = np.asarray(camera.GetViewUp(), dtype=np.float64)
            parallel_scale = float(camera.GetParallelScale())
        except (AttributeError, TypeError, ValueError):
            return None
        if (
            position.shape != (3,)
            or focal_point.shape != (3,)
            or up.shape != (3,)
            or not np.all(np.isfinite(position))
            or not np.all(np.isfinite(focal_point))
            or not np.all(np.isfinite(up))
            or not math.isfinite(parallel_scale)
        ):
            return None
        if parallel_scale <= 1e-9:
            parallel_scale = 1.0
        return position.copy(), focal_point.copy(), up.copy(), parallel_scale

    def _apply_camera_pose(self, pose: CameraPose, *, render: bool) -> None:
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return
        position, focal_point, up, parallel_scale = pose
        try:
            camera.SetPosition(*[float(value) for value in position])
            camera.SetFocalPoint(*[float(value) for value in focal_point])
            camera.SetViewUp(*[float(value) for value in up])
            camera.SetParallelScale(float(parallel_scale))
        except (AttributeError, TypeError, ValueError):
            return
        if render:
            self._render_camera()

    def _render_camera(self) -> None:
        try:
            self.plotter.renderer.ResetCameraClippingRange()
        except (AttributeError, TypeError, ValueError):
            pass
        self.request_render()

    def _stop_camera_animation(self) -> None:
        if self._camera_animation is not None:
            animation = self._camera_animation
            self._camera_animation = None
            animation.stop()
            animation.deleteLater()

    def _animate_camera_to(self, target: CameraPose, *, duration: int = 460) -> None:
        start = self._capture_camera_pose()
        if start is None:
            self._apply_camera_pose(target, render=True)
            return
        self._stop_camera_animation()
        if (
            np.allclose(start[0], target[0], rtol=0.0, atol=1e-8)
            and np.allclose(start[1], target[1], rtol=0.0, atol=1e-8)
        ):
            self._apply_camera_pose(target, render=True)
            return

        start_pose: CameraPose = (
            start[0].copy(),
            start[1].copy(),
            start[2].copy(),
            float(start[3]),
        )
        target_pose: CameraPose = (
            target[0].copy(),
            target[1].copy(),
            target[2].copy(),
            float(target[3]),
        )
        animation = QVariantAnimation(self)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setDuration(max(int(duration), 1))
        animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        animation.valueChanged.connect(
            lambda value: self._apply_camera_pose(
                _interpolate_camera_pose(start_pose, target_pose, float(value)),
                render=True,
            )
        )

        def finish() -> None:
            self._apply_camera_pose(target_pose, render=True)
            self._lock_camera_roll()
            if self._camera_animation is animation:
                self._camera_animation = None
            animation.deleteLater()

        animation.finished.connect(finish)
        self._camera_animation = animation
        self._apply_camera_pose(start_pose, render=False)
        animation.start()

    def _focus_camera_on_vat(self) -> None:
        """Keep the camera target at the fixed vat origin after a reset."""

        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return
        try:
            position = np.asarray(camera.position, dtype=np.float64)
            focal_point = np.asarray(camera.focal_point, dtype=np.float64)
            if (
                position.shape != (3,)
                or focal_point.shape != (3,)
                or not np.all(np.isfinite(position))
                or not np.all(np.isfinite(focal_point))
            ):
                return
            target = np.zeros(3, dtype=np.float64)
            camera.SetPosition(*[float(value) for value in position - focal_point])
            camera.SetFocalPoint(*[float(value) for value in target])
        except (AttributeError, TypeError, ValueError):
            return

    @staticmethod
    def _vtk_interactor(plotter: Any) -> Any | None:
        """Return VTK's event interactor, or ``None`` for off-screen renders."""

        return getattr(getattr(plotter, "iren", None), "interactor", None)

    def _camera_reset_bounds(self) -> tuple[float, float, float, float, float, float]:
        """Return bounds for framing the vat/model, excluding the large grid."""

        diameter = max(float(self._current_diameter), 20.0)
        minimum, maximum = scene_bounds(self._scene_params)
        minimum = minimum.astype(np.float64)
        maximum = maximum.astype(np.float64)

        if self._model_actor is not None and self._model_bounds is not None:
            matrix = self._model_actor.user_matrix
            if matrix is None:
                matrix = np.eye(4, dtype=np.float64)
            try:
                model_min, model_max = _transformed_bounds(self._model_bounds, matrix)
            except ValueError:
                model_min, model_max = minimum, maximum
            minimum = np.minimum(minimum, model_min)
            maximum = np.maximum(maximum, model_max)

        margin = max(diameter * 0.25, 5.0)
        minimum -= margin
        maximum += margin
        return (
            float(minimum[0]), float(maximum[0]),
            float(minimum[1]), float(maximum[1]),
            float(minimum[2]), float(maximum[2]),
        )

    def _reset_camera_view(self, *, animate: bool = False) -> None:
        self._stop_camera_animation()
        current_pose = self._capture_camera_pose()
        bounds = self._camera_reset_bounds()
        target_pose: CameraPose | None = None
        try:
            # Front three-quarter view: projector on the left, beam into the vial.
            self.plotter.view_vector((0.32, -1.0, 0.42), viewup=(0.0, 0.0, 1.0), render=False)
            self.plotter.reset_camera(render=False, bounds=bounds)
            self._lock_camera_roll()
            self.plotter.camera.Zoom(1.6)
            target_pose = self._capture_camera_pose()
        finally:
            if current_pose is not None:
                self._apply_camera_pose(current_pose, render=False)

        if target_pose is None:
            return
        if animate and self._vtk_interactor(self.plotter) is not None:
            self._animate_camera_to(target_pose)
        else:
            self._apply_camera_pose(target_pose, render=True)

    def reset_camera(self) -> None:
        self._reset_camera_view(animate=True)

    # --- колба (фиксированный размер, не зависит от модели) --------------------
    def update_vat(self, diameter_mm: float, container_mode: int = 0) -> None:
        """Back-compat entry: only diameter and the bath flag."""
        params = self._scene_params
        self.update_scene(SceneParams(
            diameter_mm=float(diameter_mm), wall_mm=params.wall_mm, bath=container_mode == 2,
            field_mm=params.field_mm, throw_mm=params.throw_mm, alpha_per_mm=params.alpha_per_mm,
            n_resin=params.n_resin, n_liquid=params.n_liquid, height_ratio=VAT_HEIGHT_RATIO,
        ))

    def update_scene(self, params: SceneParams) -> None:
        """Redraw the printer sketch from real settings (vial, bath, beam, resin)."""
        self._scene_params = params
        self._current_diameter = params.diameter_mm
        try:
            self._sketch.update(params)
        except Exception:
            self._sketch_ok = False
        self.request_render()
        if not self._camera_framed or self._model_actor is None:
            self._camera_framed = True
            self._reset_camera_view(animate=False)

    def set_scene_activity(self, activity: str, progress: float = 0.0) -> None:
        """idle | computing | done | printing — drives light scan, rim ticks and the turn arrow."""
        if self._sketch.set_activity(activity, progress):
            # Progress arrives up to 15×/s; it rides the next sketch frame instead of
            # asking for its own, so a compute never costs more frames than the boil.
            if self._boil_timer.isActive() or self._offscreen:
                self._poke_boil()
            else:
                self.request_render()

    def set_line_style(self, style: str) -> None:
        """straight | sketch | live."""
        self._sketch.set_straight(style == "straight")
        self._sketch.set_boil(style == "live")
        self._restyle_model()
        self.request_render()

    def _restyle_model(self) -> None:
        """The part is printed as ordered-dither dots (the original look); ruled lines get
        finer dots, so it stays calm."""
        pal = theme.scene_palette()
        if self._model_actor is not None:
            self._model_actor.GetProperty().SetColor(_hex(pal.model))
            pixel = self._dither_pixel() * (0.5 if straight_lines() else 1.0)
            apply_dither(self._model_actor, pal.dither_ink, pal.dither_paper, max(1.0, pixel))

    def set_scene_frames(self, frames: int) -> None:
        self._sketch.set_frames(frames)
        self.request_render()

    def set_rotation_visible(self, visible: bool) -> None:
        self._sketch.set_rotation_visible(visible)
        self.request_render()

    def apply_palette(self) -> None:
        """Re-read theme.current() (day/night switch)."""
        pal = theme.scene_palette()
        self.plotter.set_background(pal.background)
        self._sketch.set_palette(pal)
        self._restyle_model()
        self.request_render()

    def _poke_boil(self) -> None:
        """Something changed: let the drawing breathe for a few seconds, then hold still.

        A still sketch costs nothing. The boil only runs while the person is doing
        something (orbiting, editing, a compute in progress), so an idle window
        uses no CPU or GPU at all.
        """
        self._boil_until = time.monotonic() + BOIL_SETTLE_S
        timer = getattr(self, "_boil_timer", None)
        if timer is not None and not self._offscreen and not timer.isActive():
            timer.start()

    def request_render(self, *, wake: bool = True) -> None:
        """Ask Qt to repaint the 3D view once, on the next frame.

        ``plotter.render()`` draws immediately *and* Qt draws again in paintGL, and
        several calls in one event-loop turn each cost a full frame. A widget
        update is coalesced by Qt: one paint, one VTK render.
        """
        if self._offscreen or self._closed:
            return
        if wake:
            self._poke_boil()
        interactor = getattr(self.plotter, "interactor", None)
        if interactor is not None:
            QWidget.update(interactor)

    def _dither_pixel(self) -> float:
        try:
            return 2.0 * float(self.devicePixelRatioF())
        except Exception:
            return 2.0

    def _on_render_end(self, *_args: object) -> None:
        # Cost = the larger of wall time and CPU time of the whole process: a software
        # OpenGL driver renders on several threads, so a 150 ms frame can burn 450 ms CPU.
        wall = time.perf_counter() - self._render_started
        cpu = time.process_time() - self._render_cpu_started
        self._last_render_ms = 0.7 * self._last_render_ms + 0.3 * max(wall, cpu) * 1000.0

    def _on_render_start(self, *_args: object) -> None:
        self._render_started = time.perf_counter()
        self._render_cpu_started = time.process_time()
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return
        try:
            self._sketch.on_camera(np.asarray(camera.position, dtype=np.float64))
        except Exception:
            pass

    def shutdown(self) -> None:
        """Release VTK before Qt destroys the OpenGL contexts (clean exit, no tracebacks)."""
        if self._closed:
            return
        self._closed = True
        self._boil_timer.stop()
        self._overflow_timer.stop()
        self._stop_camera_animation()
        self._stop_matrix_animation()
        try:
            self.plotter.close()
        except Exception:
            pass

    def _on_boil_tick(self) -> None:
        if not self.isVisible() or not self._sketch_ok:
            return
        window = self.window()
        if (window is not None and window.isMinimized()) or time.monotonic() > self._boil_until:
            self._boil_timer.stop()      # hold the last frame; the next change wakes it
            return
        self._sketch.tick()
        self.request_render(wake=False)
        # On a slow GPU never let the sketch animation crowd out the interface:
        # keep the boil at most ~1/4 of the time budget.
        spent_ms = self._last_render_ms
        interval = int(min(2000.0, max(140.0, spent_ms * 4.0)))
        if abs(interval - self._boil_timer.interval()) > 20:
            self._boil_timer.setInterval(interval)

    # --- модель: геометрия добавляется один раз, дальше — только матрица -------
    def set_model(self, mesh: trimesh.Trimesh) -> None:
        """Вызывается один раз на новый загруженный файл (не на каждую правку)."""
        self._remove_transform_widgets()
        self._model_bounds = np.asarray(mesh.bounds, dtype=np.float64).copy()
        # Taken out of the metadata so later copies/pickles of the mesh stay light.
        prepared = mesh.metadata.pop("spinslicer_display", None) if isinstance(getattr(mesh, "metadata", None), dict) else None
        display_mesh = prepared if prepared is not None else prepare_display_mesh(mesh)

        if self._model_actor is not None:
            self.plotter.remove_actor(self._model_actor, render=False)

        self._model_display = display_mesh
        self._model_actor = self.plotter.add_mesh(
            display_mesh, color=theme.scene_palette().model, smooth_shading=True,
            specular=0.2, specular_power=18, name="model", pickable=False, render=False,
        )
        self._restyle_model()
        self._create_transform_widgets(mesh)
        self.set_transform_mode(self._transform_mode)
        self.request_render()

    def set_print_zone(self, radius_mm: float, height_mm: float) -> None:
        """Where the printer can cure: a cylinder about the axis, centred on the scene's middle."""
        zone = (float(radius_mm), float(height_mm) / 2.0)
        if zone != self._print_zone:
            self._print_zone = zone
            self._overflow_timer.start(0)

    def _update_overflow(self) -> None:
        """Redraw the part of the model that is outside the print zone (nothing when it all fits)."""
        if self._overflow_actor is not None:
            self.plotter.remove_actor(self._overflow_actor, render=False)
            self._overflow_actor = None
        actor, zone = self._model_actor, self._print_zone
        if (self._model_display is not None and actor is not None and zone is not None
                and actor.user_matrix is not None and actor.GetVisibility()):
            matrix = np.asarray(actor.user_matrix, dtype=np.float64)
            outside = overflow_mesh(self._model_display, matrix, *zone)
            if outside is not None:
                self._overflow_actor = self.plotter.add_mesh(
                    outside, color=theme.scene_palette().warn, lighting=False, name="model_overflow",
                    pickable=False, render=False, reset_camera=False)
                self._overflow_actor.user_matrix = matrix
                mapper = self._overflow_actor.GetMapper()
                mapper.SetResolveCoincidentTopologyToPolygonOffset()      # drawn over the model, no flicker
                mapper.SetRelativeCoincidentTopologyPolygonOffsetParameters(-2.0, -2.0)
        self.request_render()

    def update_model_transform(self, matrix_4x4: np.ndarray) -> None:
        """GPU-трансформация модели — без пересчёта вершин на CPU."""
        if self._model_actor is None:
            return
        self._stop_matrix_animation()
        matrix = np.asarray(matrix_4x4, dtype=np.float64).copy()
        self._set_actor_matrix(matrix)
        if self._affine_widget is not None:
            # AffineWidget3D caches the matrix between drag gestures.
            self._affine_widget._cached_matrix = matrix.copy()
        if self._scale_representation is not None:
            self._scale_representation.SetTransform(_numpy_to_vtk_transform(matrix))

    # --- виртуальная печать: затвердевшая смола поверх «призрака» модели ---------
    def show_virtual_print(self, view: Any) -> None:
        """The cured resin on its own: no vial, beam or model, just the part with its
        defects lit up (red = extra resin, blue = undersize or not cured at all).

        ``view`` is virtual_print.load_view() or a bare trimesh. Opaque and plainly
        shaded: no dither, no translucency, so colours are what they say.
        """
        self.clear_virtual_print(render=False)
        if isinstance(view, trimesh.Trimesh):
            view = {"mesh": view, "missing": None, "metrics": {}, "colored": False}
        mesh = view["mesh"]
        pv_mesh = _trimesh_to_pyvista(mesh)
        kwargs: dict[str, Any] = {"color": "#E8D9B8"}
        if view.get("colored") and getattr(mesh.visual, "vertex_colors", None) is not None:
            pv_mesh.point_data["rgb"] = np.asarray(mesh.visual.vertex_colors)[:, :3].astype(np.uint8)
            kwargs = {"scalars": "rgb", "rgb": True}
        self._virtual_actor = self.plotter.add_mesh(
            pv_mesh, smooth_shading=True, specular=0.15, specular_power=10, ambient=0.25,
            name="virtual_print", pickable=False, render=False, reset_camera=False, **kwargs)
        self._virtual_missing = None
        missing = view.get("missing")
        if missing is not None and len(missing.faces):
            self._virtual_missing = self.plotter.add_mesh(
                _trimesh_to_pyvista(missing), color="#3E80FF", smooth_shading=True, ambient=0.35,
                name="virtual_print_missing", pickable=False, render=False, reset_camera=False)
        # Only the print stays: the printer sketch and the planned model get out of the way.
        self._sketch.set_visible(False)
        if self._model_actor is not None:
            self._model_actor.SetVisibility(False)
        self._update_overflow()
        # The gizmo would move the hidden model, not the print: hide it while previewing.
        if self._affine_widget is not None and self._affine_enabled:
            self._affine_widget.disable()
            self._affine_enabled = False
        if self._affine_widget is not None:
            for actor in (*self._affine_widget._arrows, *self._affine_widget._circles):
                actor.visibility = False
        if self._scale_widget is not None:
            self._scale_widget.Off()
        self._camera_before_virtual = self.plotter.camera_position
        try:
            self.plotter.reset_camera(render=False, bounds=mesh.bounds.T.ravel().tolist())
        except Exception:
            pass
        self._show_virtual_legend(view.get("metrics") or {}, self._virtual_missing is not None)
        self.request_render()

    def _show_virtual_legend(self, metrics: dict[str, Any], has_missing: bool) -> None:
        label = getattr(self, "_virtual_legend", None)
        if label is None:
            label = QLabel(self)
            label.setObjectName("virtualLegend")
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self._virtual_legend = label
        pal = theme.current()
        extra = float(metrics.get("extra_pct", 0.0))
        short = float(metrics.get("missing_pct", 0.0))

        def row(color: str, text: str) -> str:
            return f"<div><span style='color:{color}'>&#9632;</span>&nbsp;{text}</div>"
        html = (f"<div style='font-size:13px;font-weight:600;color:{pal.text}'>{tr('Виртуальная печать')}</div>"
                + row("#E8D9B8", tr("затвердело как задумано"))
                + row("#FF4048", f"{tr('лишняя смола')} · {extra:.1f} %")
                + row("#3E80FF", f"{tr('не хватает')} · {short:.1f} %"))
        label.setText(html)
        label.setStyleSheet(f"background-color: {pal.surface}; border: 1px solid {pal.border};"
                            f"border-radius: 10px; padding: 10px 14px; color: {pal.muted};")
        label.adjustSize()
        label.move(16, self.height() - label.height() - 16)
        label.raise_()
        label.show()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        label = getattr(self, "_virtual_legend", None)
        if label is not None and label.isVisible():
            label.move(16, self.height() - label.height() - 16)

    def clear_virtual_print(self, render: bool = True) -> None:
        if self._virtual_actor is None:
            return
        self.plotter.remove_actor(self._virtual_actor, render=False)
        self._virtual_actor = None
        if getattr(self, "_virtual_missing", None) is not None:
            self.plotter.remove_actor(self._virtual_missing, render=False)
            self._virtual_missing = None
        label = getattr(self, "_virtual_legend", None)
        if label is not None:
            label.hide()
        self._sketch.set_visible(True)
        camera = getattr(self, "_camera_before_virtual", None)
        if camera is not None:
            try:
                self.plotter.camera_position = camera
            except Exception:
                pass
        if self._model_actor is not None:
            self._model_actor.SetVisibility(True)
            self.set_transform_mode(self._transform_mode)
        self._overflow_timer.start(0)
        if render:
            self.request_render()

    @property
    def virtual_print_shown(self) -> bool:
        return self._virtual_actor is not None

    def clear_model(self) -> None:
        self._remove_transform_widgets()
        self._model_bounds = None
        self._model_display = None
        if self._overflow_actor is not None:
            self.plotter.remove_actor(self._overflow_actor, render=False)
            self._overflow_actor = None
        if self._model_actor is not None:
            self.plotter.remove_actor(self._model_actor, render=False)
            self._model_actor = None
            self.request_render()

    # --- прямое управление трансформацией ------------------------------------
    def _create_transform_widgets(self, mesh: trimesh.Trimesh) -> None:
        if self._model_actor is None:
            return
        if self._vtk_interactor(self.plotter) is None:
            # Headless/off-screen rendering is used by CI and thumbnail
            # generation. It can display the model but cannot receive VTK
            # mouse events, so do not construct interactive widgets there.
            self._affine_widget = None
            self._scale_widget = None
            self._scale_representation = None
            return

        self._affine_widget = self.plotter.add_affine_transform_widget(
            self._model_actor,
            origin=(0.0, 0.0, 0.0),
            start=False,
            scale=0.18,
            line_radius=0.025,
            always_visible=True,
            axes_colors=("#ef6a63", "#62c370", "#5d91ef"),
            interact_callback=self._on_affine_interact,
            release_callback=self._on_affine_release,
        )
        self._replace_rotation_rings()
        self._update_affine_gizmo(np.eye(4, dtype=np.float64))

        # vtkBoxWidget2 + vtkBoxRepresentation дают шесть квадратных ручек
        # масштаба без устаревшего vtkBoxWidget. Поворот и перемещение самого
        # бокса отключены: в режиме «Масштаб» меняется только размер модели.
        interactor = self._vtk_interactor(self.plotter)
        if interactor is None:
            # PyVista's off-screen renderer has no VTK event interactor. The
            # affine widget can still render for smoke tests, but box handles
            # must wait for a real desktop renderer.
            self._scale_widget = None
            self._scale_representation = None
            return

        scale_representation = vtk.vtkBoxRepresentation()
        scale_representation.SetPlaceFactor(1.08)
        # trimesh stores bounds as [[xmin, ymin, zmin], [xmax, ymax, zmax]],
        # while VTK expects (xmin, xmax, ymin, ymax, zmin, zmax).
        mesh_bounds = mesh.bounds
        bounds = (
            float(mesh_bounds[0, 0]), float(mesh_bounds[1, 0]),
            float(mesh_bounds[0, 1]), float(mesh_bounds[1, 1]),
            float(mesh_bounds[0, 2]), float(mesh_bounds[1, 2]),
        )
        scale_representation.PlaceWidget(bounds)
        scale_representation.SetTransform(_numpy_to_vtk_transform(np.eye(4, dtype=np.float64)))
        scale_representation.SetHandleSize(0.030)
        scale_representation.GetHandleProperty().SetColor(0.82, 0.85, 0.90)
        scale_representation.GetHandleProperty().SetOpacity(1.0)
        scale_representation.GetSelectedHandleProperty().SetColor(1.0, 1.0, 1.0)
        scale_representation.GetSelectedHandleProperty().SetOpacity(1.0)
        # No box around the model: only the six handles show. The face being dragged still
        # lights up, so it is clear which side is moving.
        scale_representation.GetFaceProperty().SetOpacity(0.0)
        scale_representation.GetSelectedFaceProperty().SetOpacity(0.14)
        scale_representation.SetOutlineFaceWires(False)
        scale_representation.SetOutlineCursorWires(False)
        scale_representation.GetOutlineProperty().SetOpacity(0.0)
        scale_representation.GetSelectedOutlineProperty().SetOpacity(0.0)
        self._scale_handle_actors = self._style_scale_handles(scale_representation)

        scale_widget = vtk.vtkBoxWidget2()
        scale_widget.SetInteractor(interactor)
        scale_widget.SetCurrentRenderer(self.plotter.renderer)
        scale_widget.SetRepresentation(scale_representation)
        scale_widget.SetRotationEnabled(False)
        scale_widget.SetTranslationEnabled(False)
        scale_widget.SetScalingEnabled(True)
        scale_widget.SetMoveFacesEnabled(True)
        scale_widget.AddObserver(vtk.vtkCommand.StartInteractionEvent, self._on_scale_start)
        scale_widget.AddObserver(vtk.vtkCommand.InteractionEvent, self._on_scale_interaction)
        scale_widget.AddObserver(vtk.vtkCommand.EndInteractionEvent, self._on_scale_release)
        scale_widget.Off()
        self._scale_widget = scale_widget
        self._scale_representation = scale_representation

    @staticmethod
    def _style_scale_handles(representation: Any) -> list[Any]:
        """Color VTK's six square axis handles like a CAD scale gizmo.

        ``vtkBoxRepresentation`` exposes one shared handle property, so
        setting that property alone makes every handle the same color. The
        representation's actor collection contains the six axis handles after
        its three outline actors; give each actor its own property instead.
        """

        actors_collection = vtk.vtkPropCollection()
        representation.GetActors(actors_collection)
        actors_collection.InitTraversal()
        actors: list[Any] = []
        prop = actors_collection.GetNextProp()
        while prop is not None:
            actor = vtk.vtkActor.SafeDownCast(prop)
            if actor is not None:
                actors.append(actor)
            prop = actors_collection.GetNextProp()

        if len(actors) < 9:
            return []

        axis_colors = (
            (0.93, 0.20, 0.17),
            (0.93, 0.20, 0.17),
            (0.25, 0.79, 0.36),
            (0.25, 0.79, 0.36),
            (0.10, 0.78, 0.82),
            (0.10, 0.78, 0.82),
        )
        for actor, color in zip(actors[3:9], axis_colors):
            actor_property = vtk.vtkProperty()
            actor_property.DeepCopy(actor.GetProperty())
            actor_property.SetColor(*color)
            actor_property.SetRepresentationToSurface()
            actor_property.SetAmbient(0.25)
            actor_property.SetDiffuse(0.75)
            actor_property.SetSpecular(0.10)
            actor.SetProperty(actor_property)

        # The seventh handle is the center/translation handle. Translation is
        # disabled for this scale box, so it only adds visual noise.
        if len(actors) >= 10:
            actors[9].SetVisibility(False)
        return actors[3:]

    def _replace_rotation_rings(self) -> None:
        """Use full Tinkercad-style rings instead of PyVista's quarter arcs."""

        widget = self._affine_widget
        actor = self._model_actor
        if widget is None or actor is None:
            return

        old_circles = list(widget._circles)
        created_rings: list[Any] = []
        try:
            for old_circle in old_circles:
                self.plotter.remove_actor(old_circle, render=False)

            model_length = float(actor.GetLength())
            ring_radius = model_length * (0.18 * 1.6)
            tube_radius = max(model_length * 0.18 * 0.025, 1e-4)
            for axis, color in enumerate(("#ef6a63", "#62c370", "#5d91ef")):
                ring = pv.Circle(resolution=96)
                ring.faces = np.empty(0, dtype=np.int64)
                ring.lines = np.hstack(
                    (
                        np.array([ring.n_points + 1], dtype=np.int64),
                        np.arange(ring.n_points, dtype=np.int64),
                        np.array([0], dtype=np.int64),
                    )
                )
                if axis == 0:
                    ring.rotate_y(-90, inplace=True)
                elif axis == 1:
                    ring.rotate_x(90, inplace=True)
                ring.points *= ring_radius
                ring_actor = self.plotter.add_mesh(
                    ring.tube(
                        radius=tube_radius,
                        absolute=True,
                        radius_factor=1.0,
                    ),
                    color=color,
                    lighting=False,
                    render_lines_as_tubes=True,
                    render=False,
                )
                matrix = np.eye(4, dtype=np.float64)
                matrix[:3, 3] = np.asarray(widget.origin, dtype=np.float64)
                ring_actor.user_matrix = matrix
                ring_actor.mapper.SetResolveCoincidentTopologyToPolygonOffset()
                ring_actor.mapper.SetRelativeCoincidentTopologyPolygonOffsetParameters(0, -20000)
                created_rings.append(ring_actor)
            widget._circles = created_rings
        except Exception:
            # The stock PyVista arcs are a safe fallback for older VTK/PyVista
            # combinations where full-ring tube construction is unavailable.
            for ring_actor in created_rings:
                self.plotter.remove_actor(ring_actor, render=False)
            widget._circles = old_circles

    def _remove_transform_widgets(self) -> None:
        self._stop_matrix_animation()
        self._stop_camera_animation()
        self._affine_capture_pending = False
        self._pending_affine_start = None
        if self._affine_widget is not None:
            self._affine_widget.remove()
            self._affine_widget = None
            self._affine_enabled = False
        if self._scale_widget is not None:
            self._scale_widget.Off()
            self._scale_widget.RemoveAllObservers()
            self._scale_widget = None
        self._scale_representation = None
        self._scale_handle_actors = []
        self._scale_interaction_start_matrix = None

    def set_uniform_scale(self, enabled: bool) -> None:
        self._uniform_scale = bool(enabled)

    def set_transform_mode(self, mode: str) -> None:
        """Switch between arrows, rotation rings, and square scale handles."""
        if mode not in {"move", "rotate", "scale"}:
            return
        self._transform_mode = mode

        if self._scale_widget is not None:
            if mode == "scale":
                self._scale_widget.On()
            else:
                self._scale_widget.Off()

        if self._affine_widget is None:
            return
        if not self._affine_enabled:
            self._affine_widget.enable()
            self._affine_enabled = True
        for actor in self._affine_widget._arrows:
            actor.visibility = mode == "move"
        for actor in self._affine_widget._circles:
            actor.visibility = mode == "rotate"
        if mode == "scale" and self._affine_enabled:
            self._affine_widget.disable()
            self._affine_enabled = False
        self.request_render()

    def _on_affine_interact(self, previous_matrix: np.ndarray) -> None:
        """Ease each small affine-widget update instead of snapping."""
        self._pending_affine_start = np.asarray(previous_matrix, dtype=np.float64).copy()
        if not self._affine_capture_pending:
            self._affine_capture_pending = True
            QTimer.singleShot(0, self._animate_pending_affine)

    def _animate_pending_affine(self) -> None:
        self._affine_capture_pending = False
        if self._closed or self._model_actor is None:
            return
        target = np.asarray(self._model_actor.user_matrix, dtype=np.float64).copy()
        start = self._pending_affine_start
        self._pending_affine_start = None
        if start is None or start.shape != (4, 4) or not np.all(np.isfinite(start)):
            start = target.copy()
        # CAD tools keep the rotation handle under the cursor.  Interpolating
        # every mouse event adds visible lag, so drag gestures update directly.
        self._set_actor_matrix(target)

    def _on_affine_release(self, matrix: np.ndarray) -> None:
        self._affine_capture_pending = False
        self._pending_affine_start = None
        final_matrix = np.asarray(matrix, dtype=np.float64).copy()
        self._stop_matrix_animation()
        self._set_actor_matrix(final_matrix)
        if self._affine_widget is not None:
            self._affine_widget._cached_matrix = final_matrix.copy()
        self._emit_transform_changed(final_matrix)
        # PyVista's affine widget temporarily restores its default camera
        # style after a drag. Reapply the CAD bindings so left-drag panning
        # remains consistent after the first move/rotate operation.
        self._install_navigation_style()

    def _scale_widget_matrix(self) -> np.ndarray | None:
        if self._scale_representation is None:
            return None
        transform = vtk.vtkTransform()
        self._scale_representation.GetTransform(transform)
        return _vtk_transform_to_numpy(transform)

    def _on_scale_start(self, _widget: vtk.vtkBoxWidget2, _event: str) -> None:
        if self._model_actor is None or self._model_actor.user_matrix is None:
            return
        self._scale_interaction_start_matrix = np.asarray(
            self._model_actor.user_matrix,
            dtype=np.float64,
        ).copy()

    def _scale_matrix_for_interaction(self, matrix: np.ndarray) -> np.ndarray:
        if self._model_actor is None or self._model_actor.user_matrix is None:
            return np.asarray(matrix, dtype=np.float64).copy()
        baseline = self._scale_interaction_start_matrix
        if baseline is None:
            baseline = np.asarray(self._model_actor.user_matrix, dtype=np.float64).copy()
        return _scale_matrix_from_box(matrix, baseline, self._uniform_scale)

    def _on_scale_interaction(self, _widget: vtk.vtkBoxWidget2, _event: str) -> None:
        raw_matrix = self._scale_widget_matrix()
        if raw_matrix is None or self._model_actor is None:
            return
        if self._scale_interaction_start_matrix is None:
            self._on_scale_start(_widget, _event)
        matrix = self._scale_matrix_for_interaction(raw_matrix)
        self._set_actor_matrix(matrix)

    def _on_scale_release(self, _widget: vtk.vtkBoxWidget2, _event: str) -> None:
        raw_matrix = self._scale_widget_matrix()
        if raw_matrix is not None:
            matrix = self._scale_matrix_for_interaction(raw_matrix)
            self._stop_matrix_animation()
            self._set_actor_matrix(matrix)
            self._scale_interaction_start_matrix = None
            if self._scale_representation is not None:
                self._scale_handle_actors = self._style_scale_handles(
                    self._scale_representation,
                )
            self._emit_transform_changed(matrix)
        else:
            self._scale_interaction_start_matrix = None

    def _set_actor_matrix(self, matrix: np.ndarray) -> None:
        if self._model_actor is None:
            return
        normalized = np.asarray(matrix, dtype=np.float64).copy()
        if normalized.shape != (4, 4) or not np.all(np.isfinite(normalized)):
            return
        self._model_actor.user_matrix = normalized
        if self._overflow_actor is not None:        # rides along until the cut is redone
            self._overflow_actor.user_matrix = normalized
        self._overflow_timer.start(80)
        self._update_affine_gizmo(normalized)
        self.request_render()

    def _update_affine_gizmo(self, matrix: np.ndarray) -> None:
        """Keep move arrows and rotation rings proportional to the model."""

        if self._affine_widget is None or self._model_bounds is None:
            return
        try:
            world_min, world_max = _transformed_bounds(self._model_bounds, matrix)
        except ValueError:
            return

        base_extents = self._model_bounds[1] - self._model_bounds[0]
        base_length = float(np.linalg.norm(base_extents))
        world_length = float(np.linalg.norm(world_max - world_min))
        if base_length <= 1e-9 or world_length <= 1e-9:
            return

        origin = (world_min + world_max) / 2.0
        size_ratio = world_length / base_length
        self._affine_widget._actor_length = world_length
        self._affine_widget.origin = tuple(float(value) for value in origin)

        gizmo_matrix = np.eye(4, dtype=np.float64)
        gizmo_matrix[:3, :3] *= size_ratio
        gizmo_matrix[:3, 3] = origin
        for actor in (*self._affine_widget._arrows, *self._affine_widget._circles):
            actor.user_matrix = gizmo_matrix.copy()

    def _stop_matrix_animation(self) -> None:
        if self._matrix_animation is not None:
            self._matrix_animation.stop()
            self._matrix_animation.deleteLater()
            self._matrix_animation = None

    def _animate_actor_matrix(
        self,
        start: np.ndarray,
        target: np.ndarray,
        *,
        duration: int,
    ) -> None:
        if self._model_actor is None:
            return
        start_matrix = np.asarray(start, dtype=np.float64).copy()
        target_matrix = np.asarray(target, dtype=np.float64).copy()
        if (
            start_matrix.shape != (4, 4)
            or target_matrix.shape != (4, 4)
            or not np.all(np.isfinite(start_matrix))
            or not np.all(np.isfinite(target_matrix))
        ):
            return
        self._stop_matrix_animation()
        if np.allclose(start_matrix, target_matrix, rtol=0.0, atol=1e-8):
            self._set_actor_matrix(target_matrix)
            return

        animation = QVariantAnimation(self)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setDuration(duration)
        animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        animation.valueChanged.connect(
            lambda value: self._set_actor_matrix(
                start_matrix + (target_matrix - start_matrix) * float(value),
            )
        )

        def finish() -> None:
            self._set_actor_matrix(target_matrix)
            if self._matrix_animation is animation:
                self._matrix_animation = None
            animation.deleteLater()

        animation.finished.connect(finish)
        self._matrix_animation = animation
        self._set_actor_matrix(start_matrix)
        animation.start()

    def _emit_transform_changed(self, matrix: np.ndarray) -> None:
        if matrix.shape != (4, 4) or not np.all(np.isfinite(matrix)):
            return
        self.transformChanged.emit(matrix.copy())
