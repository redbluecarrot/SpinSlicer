"""
video_tab.py
============
The "Print" screen: the projector's whole screen as it will really look.

Frames are shown placed 1:1 on the projector canvas (projector_canvas.py), at
the real frame rate of the print. From here they go to a second screen (the
projector) full screen, to an H.264 video of the projector's native size, or
stay as PNG files. A vial-alignment pattern and a gray ramp help set the
projector up.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from typing import Any, Callable, List, Optional

import numpy as np
from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QGuiApplication,
    QIcon,
    QImage,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QScreen,
)
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from spinslicer import theme
from spinslicer.constants import MAX_GRID_RESOLUTION
from spinslicer.frame_io import FrameRepository, FrameSetInfo
from spinslicer.i18n import tr
from spinslicer.job_controller import JobController
from spinslicer.preferences import last_directory, remember_directory
from spinslicer.printer_link import PrinterAddress
from spinslicer.printer_workers import SpinPackWorker
from spinslicer.projector_canvas import CanvasGeometry, compose
from spinslicer.spin_format import SPIN_EXTENSION, PrintJob, mp4_comment, spin_name
from spinslicer.workers import (
    VideoAssembleWorker,
    VideoExportWorker,
    calibration_ramp,
    decode_frame,
)

BASE_FPS = 24.0


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _remove_empty_dir(path: str) -> None:
    try:
        os.rmdir(path)
    except OSError:
        pass


def _qimage(frame: np.ndarray) -> QImage:
    frame = np.ascontiguousarray(frame, dtype=np.uint8)
    h, w = frame.shape[:2]
    return QImage(frame.tobytes(), w, h, w, QImage.Format.Format_Grayscale8).copy()


def alignment_pattern(geometry: CanvasGeometry, vial_px: int, height_px: int) -> np.ndarray:
    """White marks where the vial must be: its two walls, the axis and the frame height."""
    canvas = np.zeros((geometry.height, geometry.width), dtype=np.uint8)
    x, y = geometry.placement(vial_px, height_px)
    cx = x + vial_px // 2
    for col, value in ((x, 255), (x + vial_px - 1, 255), (cx, 140)):
        if 0 <= col < geometry.width:
            canvas[max(y, 0):min(y + height_px, geometry.height), col] = value
    for row in (y, y + height_px - 1):
        if 0 <= row < geometry.height:
            canvas[row, max(x, 0):min(x + vial_px, geometry.width)] = 255
    return canvas


class ScreenPreview(QWidget):
    """The projector screen in miniature: black canvas, the frame where it really lands."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(240, 140)
        self._image: Optional[QImage] = None
        self._geometry = CanvasGeometry()
        self._true_size: Optional[tuple[int, int]] = None
        self._message = tr("Кадры появятся после расчёта света")

    def set_true_size(self, size: Optional[tuple[int, int]]) -> None:
        """Real frame size in projector pixels (the preview copy may be smaller)."""
        self._true_size = size
        self.update()

    def set_geometry(self, geometry: CanvasGeometry) -> None:
        self._geometry = geometry
        self.update()

    def set_frame(self, frame: Optional[np.ndarray]) -> None:
        self._image = None if frame is None else _qimage(frame)
        self.update()

    def set_message(self, text: str) -> None:
        self._message = text
        self.update()

    def screen_rect(self) -> QRectF:
        g = self._geometry
        avail_w, avail_h = self.width() - 2.0, self.height() - 2.0
        k = min(avail_w / g.width, avail_h / g.height)
        w, h = g.width * k, g.height * k
        return QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)

    def paintEvent(self, _event: object) -> None:  # noqa: N802
        p = theme.current()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.screen_rect()
        painter.setPen(QPen(QColor(p.border), 1.0))
        painter.setBrush(QColor("#000000"))
        painter.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), 6, 6)
        k = rect.width() / self._geometry.width
        if self._image is not None:
            fw, fh = self._true_size or (self._image.width(), self._image.height())
            x, y = self._geometry.placement(fw, fh)
            target = QRectF(rect.x() + x * k, rect.y() + y * k, fw * k, fh * k)
            painter.save()
            painter.setClipRect(rect)
            # Enlarging: keep the pixels crisp; shrinking: smooth (no aliasing).
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, k < 1.0)
            painter.drawImage(target, self._image)
            painter.restore()
        else:
            painter.setPen(QColor(p.dim))
            painter.setFont(theme.mono_font(12))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, tr(self._message))
        # Vial axis: a faint tick above and below the screen.
        cx = rect.center().x() + self._geometry.offset_x * k
        painter.setPen(QPen(QColor(p.accent), 1.4))
        painter.drawLine(QPointF(cx, rect.top() - 7), QPointF(cx, rect.top() - 2))
        painter.drawLine(QPointF(cx, rect.bottom() + 2), QPointF(cx, rect.bottom() + 7))
        painter.end()


class _DoseMap(QWidget):
    """The round map of the middle layer (painted by DoseCard's data)."""

    SIDE = 132

    def __init__(self, card: "DoseCard") -> None:
        super().__init__(card)
        self._card = card
        self.setFixedSize(self.SIDE, self.SIDE)

    def paintEvent(self, _event: object) -> None:  # noqa: N802
        p = theme.current()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        painter.setPen(QPen(QColor(p.border), 1.0))
        painter.setBrush(QColor(p.view))
        painter.drawRoundedRect(rect, 10, 10)
        image = self._card._image
        if image is not None:
            side = min(rect.width(), rect.height()) - 14
            target = QRectF(rect.center().x() - side / 2, rect.center().y() - side / 2, side, side)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            clip = QPainterPath()
            clip.addEllipse(target)
            painter.setClipPath(clip)          # the vial is round
            painter.drawImage(target, image)
            painter.setClipping(False)
            painter.setPen(QPen(QColor(p.sketch), 1.4))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(target)
        else:
            painter.setPen(QColor(p.dim))
            painter.setFont(theme.mono_font(10))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, tr("нет данных"))
        painter.end()


def _read_layer(path: str) -> np.ndarray:
    """Validate a saved layer before using it as a 2D image or a boolean mask."""
    layer = np.lib.format.open_memmap(path, mode="r")
    if (layer.ndim != 2 or not (0 < layer.shape[0] == layer.shape[1] <= MAX_GRID_RESOLUTION)
            or layer.dtype.kind not in "fiu" or not np.isfinite(layer).all()):
        raise ValueError("Invalid dose layer")
    return np.array(layer, dtype=np.float32, copy=True)


class DoseCard(QWidget):
    """Light dose in the middle layer: what cures, what stays liquid — and the exposure.

    The slider is the print's exposure (100 % = the plan): the map shows what cures at
    that exposure, and the print time follows it (exposureChanged).
    """

    exposureChanged = pyqtSignal(float)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._dose: Optional[np.ndarray] = None
        self._target: Optional[np.ndarray] = None
        self._black: Optional[np.ndarray] = None
        self._brightness = 1.0
        self._threshold = 1.0
        self._exposure = 1.0
        self._rmse: Optional[float] = None
        self._image: Optional[QImage] = None
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 4, 0, 4)
        row.setSpacing(14)
        self.map = _DoseMap(self)
        row.addWidget(self.map, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(5)
        self.title = QLabel(tr("Доза в смоле"))
        self.title.setObjectName("rowLabel")
        self.sub = QLabel(tr("средний слой детали"))
        self.sub.setObjectName("rowEffect")
        self.exposure_label = QLabel()
        self.exposure_label.setObjectName("rowLabel")
        self.exposure_label.setWordWrap(True)
        self.exposure_label.setProperty("_spinslicer_skip_text_translation", True)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName(tr("Экспозиция"))
        self.slider.setRange(70, 130)
        self.slider.setValue(100)
        self.slider.setPageStep(5)
        self.slider.valueChanged.connect(self._on_exposure)
        self.stats = QLabel()
        self.stats.setObjectName("rowEffect")
        self.stats.setWordWrap(True)
        self.stats.setProperty("_spinslicer_skip_text_translation", True)
        self.legend = QLabel(tr("розовое — затвердеет · пунктир — модель"))
        self.legend.setObjectName("rowEffect")
        self.legend.setWordWrap(True)
        for widget in (self.title, self.sub):
            widget.setWordWrap(True)
            col.addWidget(widget)
        col.addSpacing(4)
        col.addWidget(self.exposure_label)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        controls.addWidget(self.slider, 1)
        self.reset_exposure = QPushButton("100 %")
        self.reset_exposure.setObjectName("linkButton")
        self.reset_exposure.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_exposure.clicked.connect(lambda: self.set_exposure(1.0))
        controls.addWidget(self.reset_exposure)
        col.addLayout(controls)
        col.addWidget(self.stats)
        col.addWidget(self.legend)
        col.addStretch(1)
        row.addLayout(col, 1)
        self._refresh_text()

    # ------------------------------------------------------------------ exposure
    def exposure(self) -> float:
        return self._exposure

    def set_exposure(self, value: float) -> None:
        self.slider.setValue(int(round(max(0.7, min(1.3, float(value))) * 100)))

    def set_brightness(self, value: float) -> None:
        brightness = max(0.05, min(1.0, float(value)))
        if self._brightness != brightness:
            self._brightness = brightness
            self._render()

    def _display_dose(self) -> np.ndarray:
        """Approximation before the final dimmed 8-bit rounding, with fixed projector black."""
        assert self._dose is not None
        dose = self._dose
        if self._black is not None and self._brightness < 1:
            dose = dose + self._black * (1 / self._brightness - 1)
        return dose * self._exposure

    def load(self, out_dir: Optional[str]) -> None:
        self._dose = self._target = self._black = None
        self._threshold = 1.0
        self._rmse = None
        if out_dir:
            try:
                self._dose = _read_layer(os.path.join(out_dir, "reconstruction_dose.npy"))
                self._target = _read_layer(os.path.join(out_dir, "reconstruction_target.npy"))
                black_path = os.path.join(out_dir, "reconstruction_black.npy")
                if os.path.isfile(black_path):
                    self._black = _read_layer(black_path)
                if self._dose.shape != self._target.shape or (
                        self._black is not None and self._black.shape != self._dose.shape):
                    raise ValueError("Inconsistent dose layers")
                plan_path = os.path.join(out_dir, "print_plan.json")
                if os.path.isfile(plan_path):
                    with open(plan_path, encoding="utf-8") as handle:
                        self._threshold = float(json.load(handle).get("relative_threshold_dose", 0)) or 0.0
                    if not math.isfinite(self._threshold):
                        raise ValueError("Invalid dose threshold")
                if self._threshold <= 0 and self._target is not None and (self._target > 0.5).any():
                    inside = self._dose[self._target > 0.5]
                    self._threshold = float(np.percentile(inside, 5))
                with open(os.path.join(out_dir, "dose_stats.txt"), encoding="utf-8") as handle:
                    stats = dict(line.split("=", 1) for line in handle.read().splitlines() if "=" in line)
                self._rmse = float(stats["rmse"]) if "rmse" in stats else None
            except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError, OverflowError, RecursionError):
                self._dose = self._target = self._black = None
        self._render()

    def _on_exposure(self, value: int) -> None:
        self._exposure = value / 100.0
        self._render()
        self.exposureChanged.emit(self._exposure)

    def _refresh_text(self) -> None:
        pct = round((self._exposure - 1.0) * 100)
        self.reset_exposure.setVisible(pct != 0)
        reset = tr("Вернуть экспозицию 100 %")
        self.reset_exposure.setToolTip(reset)
        self.reset_exposure.setAccessibleName(reset)
        self.slider.setAccessibleName(tr("Экспозиция"))
        self.exposure_label.setText(tr(f"экспозиция {'+' if pct > 0 else ''}{pct} %") if pct else tr("экспозиция по плану"))
        if self._dose is None or self._target is None:
            self.stats.setText(tr("появится после расчёта света"))
            return
        part = self._target > 0.5
        cured = self._display_dose() >= self._threshold
        missing = float((part & ~cured).sum()) / max(int(part.sum()), 1)
        extra = float((~part & cured).sum()) / max(int(part.sum()), 1)
        line = tr(f"не досвечено {missing * 100:.1f} % · лишнее {extra * 100:.1f} %".replace(".", ","))
        if self._rmse is not None and (self._brightness == 1 or self._black is None):
            line += "\n" + tr(f"ошибка формы дозы {self._rmse:.3f}".replace(".", ","))
        self.stats.setText(line)

    def _render(self) -> None:
        self._image = None
        if self._dose is not None and self._target is not None:
            p = theme.current()
            bg, acc, hi = (np.array(QColor(c).getRgb()[:3], dtype=np.float32) for c in (p.view, p.accent, p.text))
            ratio = np.clip(self._display_dose() / max(self._threshold, 1e-9), 0.0, 1.6)
            low = np.clip(ratio, 0, 1)[..., None]
            rgb = bg * (1 - low * 0.55) + acc * (low * 0.55)
            over = (ratio >= 1.0)[..., None]
            glow = np.clip((ratio - 1.0) / 0.6, 0, 1)[..., None]
            rgb = np.where(over, acc * (1 - glow * 0.5) + hi * (glow * 0.5), rgb)
            part = self._target > 0.5
            edge = part & ~(np.roll(part, 1, 0) & np.roll(part, -1, 0) & np.roll(part, 1, 1) & np.roll(part, -1, 1))
            yy, xx = np.nonzero(edge)
            dashed = ((yy + xx) // 2) % 2 == 0
            rgb[yy[dashed], xx[dashed]] = np.array(QColor(p.sketch).getRgb()[:3], dtype=np.float32)
            # The arrays are indexed [x, y]. Match the saved preview and virtual sections.
            img8 = np.ascontiguousarray(np.flipud(rgb.transpose(1, 0, 2)).clip(0, 255), dtype=np.uint8)
            h, w = img8.shape[:2]
            self._image = QImage(img8.tobytes(), w, h, 3 * w, QImage.Format.Format_RGB888).copy()
        self._refresh_text()
        self.map.update()

    def refresh_theme(self) -> None:
        self._render()

    def refresh_language(self) -> None:
        self._refresh_text()


def brightness_lut(brightness: float, gamma: float) -> np.ndarray:
    """Gray → gray that shows `brightness` × the light on a projector with this gamma.

    Light ∝ (g/255)^γ, so scaling the light by b scales the gray code by b^(1/γ).
    """
    b = max(0.0, min(1.0, float(brightness)))
    g = np.arange(256, dtype=np.float64) * b ** (1.0 / max(float(gamma), 0.1))
    return np.clip(np.rint(g), 0, 255).astype(np.uint8)


class _FrameCache:
    """The print frames in memory, decoded in the background before they are needed.

    Reading a PNG from disk in the middle of a print can be late by a frame when the
    disk is busy; a late frame is a wrong angle. Frames are decoded once (with the
    brightness table applied) on a background thread; if they would not fit in
    memory they are read from disk as they come.
    """

    MAX_BYTES = 1_500_000_000

    def __init__(self, frames: list, lut: Optional[np.ndarray], png_sha256: tuple[str, ...] = ()) -> None:
        import threading
        self._frames = frames
        self._lut = lut
        self._hashes = png_sha256
        self.failed_frame: int | None = None
        self._images: list[Optional[QImage]] = [None] * len(frames)
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        first = self._decode(0) if frames else None
        if first is not None:
            self._images[0] = first
            if first.sizeInBytes() * len(frames) <= self.MAX_BYTES:
                self._thread = threading.Thread(target=self._fill, daemon=True)
                self._thread.start()

    def _decode(self, index: int) -> Optional[QImage]:
        item = self._frames[index]
        if isinstance(item, str):
            try:
                item = decode_frame(item, self._hashes[index] if self._hashes else None)
            except Exception:  # noqa: BLE001 - decoder failure must stop projection
                self.failed_frame = index
                return None
        array = np.asarray(item, dtype=np.uint8)
        if self._lut is not None:
            array = self._lut[array]
        return _qimage(array)

    def _fill(self) -> None:
        for i in range(1, len(self._frames)):
            if self._stop or self.failed_frame is not None:
                return
            if self._images[i] is None:
                self._images[i] = self._decode(i)

    def get(self, index: int) -> Optional[QImage]:
        image = self._images[index]
        if image is None:
            image = self._decode(index)
            if self._thread is not None:
                self._images[index] = image
        return image

    def ready(self) -> bool:
        return self._thread is None or not self._thread.is_alive()

    def close(self) -> None:
        self._stop = True


class ProjectorOutputWindow(QWidget):
    """Full-screen window on the projector: frames 1:1 at the print frame rate. Esc stops.

    The frame shown is computed from the elapsed time (frame = ⌊t · fps⌋), never by
    counting timer ticks: a 24 Hz timer ticks every 42 ms instead of 41.67, which would
    let the picture fall behind the turning vial by 0.8 % — over a print of 200 turns
    more than a whole turn. With `duration_s` the window stops by itself when the
    planned time has elapsed. The software cannot measure light at the vial.
    """

    tick = pyqtSignal(float, float)          # elapsed s, total s (0 = no limit)
    finished = pyqtSignal(bool)              # True = the planned time elapsed
    failed = pyqtSignal(str)

    def __init__(self, frames: list, geometry: CanvasGeometry, fps: float, screen: QScreen,
                 static: Optional[np.ndarray] = None, duration_s: float = 0.0,
                 lut: Optional[np.ndarray] = None, png_sha256: tuple[str, ...] = ()) -> None:
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        from PyQt6.QtCore import QElapsedTimer
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setCursor(Qt.CursorShape.BlankCursor)
        self._geometry = geometry
        self._fps = max(0.1, float(fps))
        self._duration = max(0.0, float(duration_s))
        self._static = None if static is None else _qimage(static if lut is None else lut[static])
        self._cache = _FrameCache(frames, lut, png_sha256) if static is None and frames else None
        self._count = len(frames)
        self._shown = -1
        self._image: Optional[QImage] = None
        self._completed = False
        self._closed = False
        self._previous_frame = -1
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._next)
        self._last_tick = -1.0
        self._screen = screen
        self.setScreen(screen)
        self.setGeometry(screen.geometry())
        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            app.screenRemoved.connect(self._screen_removed)
        screen.geometryChanged.connect(self._screen_changed)
        self.showFullScreen()
        if self._cache is not None:
            # Poll faster than the frame rate; only a new frame index repaints.
            self._timer.start(max(2, min(10, int(500.0 / self._fps))))

    def elapsed_s(self) -> float:
        return self._clock.nsecsElapsed() / 1e9 if self._clock.isValid() else 0.0

    def _screen_removed(self, screen: QScreen) -> None:
        if screen is self._screen:
            self._screen_changed()

    def _screen_changed(self) -> None:
        self._abort(tr("Экран отключён или изменилось разрешение. Вывод остановлен."))

    def _abort(self, message: str) -> None:
        if self._closed:
            return
        self._timer.stop()
        self._image = self._static = None
        self.repaint()
        self.close()
        self.failed.emit(message)

    def _next(self) -> None:
        if self._closed or self._cache is None:
            return
        if self._cache.failed_frame is not None:
            self._abort(tr("Не удалось прочитать кадр {index}. Вывод остановлен.").format(
                index=self._cache.failed_frame + 1))
            return
        # Stay black until the background preload finishes. The wait must not
        # be counted as part of the planned exposure.
        if not self._clock.isValid():
            if not self._cache.ready():
                return
            self._clock.start()
        t = self.elapsed_s()
        finished = self._duration > 0 and t >= self._duration
        # Count complete frame intervals, including the last one. A delayed
        # timeout must not report success if that entire frame was skipped.
        frame = int(self._duration * self._fps + 1e-9) if finished else int(t * self._fps)
        if frame > self._previous_frame + 1:
            self._abort(tr("Компьютер пропустил кадр. Вывод остановлен. Уменьши скорость."))
            return
        if finished:
            self._completed = True
            self.tick.emit(self._duration, self._duration)
            self.close()
            return
        self._previous_frame = frame
        index = frame % self._count
        if index != self._shown:
            image = self._cache.get(index)
            if image is None:
                self._abort(tr("Не удалось прочитать кадр {index}. Вывод остановлен.").format(index=index + 1))
                return
            self._image = image
            self._shown = index
            self.repaint()  # Do not let Qt merge consecutive projection frames.
        if t - self._last_tick >= 0.5:
            self._last_tick = t
            self.tick.emit(t, self._duration)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802
        if event is not None and event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Space):
            self.close()

    def closeEvent(self, event: object) -> None:  # noqa: N802
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        if self._cache is not None:
            self._cache.close()
        self.finished.emit(self._completed)
        super().closeEvent(event)  # type: ignore[arg-type]

    def paintEvent(self, _event: object) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#000000"))
        dpr = self.devicePixelRatioF() or 1.0
        image = self._static or self._image
        if image is not None:
            if self._static is not None:
                painter.drawImage(QRectF(0, 0, image.width() / dpr, image.height() / dpr), image)
            else:
                x, y = self._geometry.placement(image.width(), image.height())
                painter.drawImage(QRectF(x / dpr, y / dpr, image.width() / dpr, image.height() / dpr), image)
        painter.end()


class ProjectorTab(QWidget):
    progress = pyqtSignal(float, str)
    logMessage = pyqtSignal(str)
    spinFailed = pyqtSignal(str)     # a .spin could not be made, saved or sent
    exportingChanged = pyqtSignal(bool)
    framesReady = pyqtSignal(int)
    projectionTick = pyqtSignal(float, float)      # elapsed s, planned s (0 = endless)
    projectionFinished = pyqtSignal(bool)          # True = planned exposure completed

    def __init__(self, parent: Optional[QWidget] = None, job_controller: Optional[JobController] = None):
        super().__init__(parent)
        self._job_controller = job_controller or JobController()
        self._output_dir: Optional[str] = None
        self._frames: List[np.ndarray] = []
        self._frame_index = 0
        self._assemble_worker: Optional[VideoAssembleWorker] = None
        self._export_worker: Optional[VideoExportWorker] = None
        self._pack_worker: Optional[SpinPackWorker] = None
        self._source: FrameSetInfo | None = None
        self._pending_video: tuple[str, bool] | None = None
        self._closing = False
        # Set by the main window: the print job (plan, resin, printer) for the frames shown,
        # and the extras of a .spin file (preview PNG, settings to redo the slice).
        self.job_provider: Optional[Callable[[int, int, int, float], Optional[PrintJob]]] = None
        self.spin_extras: Optional[Callable[[], tuple[Optional[bytes], Optional[dict[str, Any]]]]] = None
        self._output_window: Optional[ProjectorOutputWindow] = None
        self._geometry = CanvasGeometry()
        self._true_size: Optional[tuple[int, int]] = None
        self._fps = BASE_FPS
        self._brightness = 1.0
        self._gamma = 2.2
        self._preview_lut: np.ndarray | None = None
        self._one_turn = False
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._advance_frame)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel(tr("Экран проектора"))
        title.setObjectName("rowLabel")
        self.info_label = QLabel()
        self.info_label.setObjectName("rowEffect")
        self.info_label.setProperty("_spinslicer_skip_text_translation", True)
        top.addWidget(title)
        top.addStretch(1)
        self.info_label.setVisible(False)
        top.addWidget(self.info_label)
        root.addLayout(top)

        self.preview = ScreenPreview()
        # The dose card lives in the print panel (SpinSlicer puts it there); the
        # screen keeps the whole width for the projector picture.
        self.dose = DoseCard()
        root.addWidget(self.preview, 1)

        transport = QHBoxLayout()
        transport.setSpacing(10)
        self.play_pause_btn = QPushButton()
        self.play_pause_btn.setObjectName("stepButton")
        self.play_pause_btn.setEnabled(False)
        self.play_pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_pause_btn.clicked.connect(self._on_play_pause_clicked)
        self._playing_icon = False
        self._set_transport_icon(False)
        self.scrubber = QSlider(Qt.Orientation.Horizontal)
        self.scrubber.setEnabled(False)
        self.scrubber.valueChanged.connect(self._on_scrub)
        self.frame_label = QLabel("— / —")
        self.frame_label.setObjectName("rowEffect")
        self.frame_label.setProperty("_spinslicer_skip_text_translation", True)
        self.frame_label.setMinimumWidth(96)
        transport.addWidget(self.play_pause_btn)
        transport.addWidget(self.scrubber, 1)
        transport.addWidget(self.frame_label)
        root.addLayout(transport)

        # Programmatic surface kept from the old screen (release check, panel actions).
        self.dir_label = QLabel()
        self.dir_label.setVisible(False)
        self.assemble_btn = QPushButton()
        self.assemble_btn.clicked.connect(self._on_assemble_clicked)
        self.save_btn = QPushButton()
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.ramp_btn = QPushButton()
        self.ramp_btn.clicked.connect(self._on_ramp_clicked)
        for hidden in (self.assemble_btn, self.save_btn, self.ramp_btn):
            hidden.setVisible(False)
        self._refresh_info()

    # ------------------------------------------------------------------ setup from the panel
    def set_canvas(self, geometry: CanvasGeometry) -> None:
        self._geometry = geometry
        self.preview.set_geometry(geometry)
        self._refresh_info()

    def set_fps(self, fps: float) -> None:
        self._fps = max(0.1, float(fps))
        if self._timer.isActive():
            self._timer.start(self._interval())
        self._refresh_info()

    def set_output_light(self, brightness: float, gamma: float) -> None:
        """Projector brightness (0.1…1 of full light) used for the projector and the video."""
        self._brightness = max(0.05, min(1.0, float(brightness)))
        self._gamma = float(gamma)
        self.dose.set_brightness(self._brightness)
        self._preview_lut = self._lut()
        self._show(self._frame_index)

    def _lut(self) -> Optional[np.ndarray]:
        return None if self._brightness >= 0.999 else brightness_lut(self._brightness, self._gamma)

    def is_projecting(self) -> bool:
        return self._output_window is not None

    def _interval(self) -> int:
        return max(5, int(round(1000.0 / self._fps)))

    def _refresh_info(self) -> None:
        g = self._geometry
        size = ""
        if self._frames:
            w, h = self._true_size or (self._frames[0].shape[1], self._frames[0].shape[0])
            size = f" · кадр {w}×{h}"
            if not g.fits(w, h):
                size += " — не помещается!"
        self.info_label.setText(tr(f"{g.width}×{g.height}{size} · {self._fps:.1f} Гц".replace(".", ",")))

    def has_frames(self) -> bool:
        return bool(self._frames)

    # ------------------------------------------------------------------ frames
    def set_output_dir(self, path: str) -> None:
        if path != self._output_dir:
            if self._assemble_worker is not None:
                self._assemble_worker.request_cancel()
                self._assemble_worker = None
            self._timer.stop()
            self._frames = []
            self._source = None
            self._true_size = None
            self.preview.set_true_size(None)
            self.preview.set_message("Кадры появятся после расчёта света")
            self._frame_index = 0
            self.play_pause_btn.setEnabled(False)
            self.scrubber.setEnabled(False)
            self.preview.set_frame(None)
        self._output_dir = path
        self.dir_label.setText(f"{tr('Папка кадров: ')}{path}")
        self.dose.load(path)
        self._refresh_info()

    def _on_assemble_clicked(self) -> None:
        if not self._output_dir or not os.path.isdir(self._output_dir):
            QMessageBox.warning(self, tr("Внимание"), tr("Сначала рассчитай свет."))
            return
        if self._assemble_worker is not None:
            return
        self._timer.stop()
        self.preview.set_message(tr("Загружаю кадры…"))
        self.progress.emit(0.0, "Загрузка кадров...")
        self._assemble_worker = VideoAssembleWorker(self._output_dir, self)
        self._job_controller.register(self._assemble_worker)
        worker = self._assemble_worker
        worker.progress.connect(lambda f, m: self.progress.emit(f, m) if worker is self._assemble_worker else None)
        self._assemble_worker.finished_ok.connect(self._on_assembled)
        self._assemble_worker.failed.connect(self._on_assemble_failed)
        worker.finished.connect(lambda: self._assembly_finished(worker))
        self._assemble_worker.start()

    def _assembly_finished(self, worker: VideoAssembleWorker) -> None:
        if self._assemble_worker is worker:
            self._assemble_worker = None
        worker.deleteLater()

    def _on_assembled(self, frames: List[np.ndarray]) -> None:
        worker = self._assemble_worker
        if worker is None or self.sender() is not worker or worker.frame_set is None:
            return
        self._frames = frames
        self._source = worker.frame_set
        self._true_size = (worker.frame_set.width, worker.frame_set.height)
        self.preview.set_true_size(self._true_size)
        self._frame_index = 0
        self.play_pause_btn.setEnabled(True)
        self.scrubber.setEnabled(True)
        self.scrubber.setRange(0, max(0, len(frames) - 1))
        self.progress.emit(1.0, tr("Видео собрано."))
        self.logMessage.emit(f"{tr('Собрано')} {len(frames)} {tr('кадров для воспроизведения.')}")
        self._show(0)
        self._refresh_info()
        self.framesReady.emit(len(frames))
        # Show one full turn, then hold still: an idle print screen costs nothing.
        # ▶ plays in a loop.
        self._start_playback(one_turn=True)

    def _on_assemble_failed(self, msg: str) -> None:
        if self.sender() is not self._assemble_worker:
            return
        self.progress.emit(0.0, tr("Сборка видео не удалась."))
        self.preview.set_message(tr("Не удалось прочитать кадры"))
        QMessageBox.critical(self, tr("Ошибка"), msg)

    def _show(self, index: int) -> None:
        if not self._frames:
            return
        self._frame_index = index % len(self._frames)
        frame = self._frames[self._frame_index]
        self.preview.set_frame(self._preview_lut[frame] if self._preview_lut is not None else frame)
        self.frame_label.setText(f"{self._frame_index + 1} / {len(self._frames)}")
        if self.scrubber.value() != self._frame_index:
            self.scrubber.blockSignals(True)
            self.scrubber.setValue(self._frame_index)
            self.scrubber.blockSignals(False)

    def _start_playback(self, one_turn: bool = False) -> None:
        self._one_turn = one_turn
        if self._frames:
            self._timer.start(self._interval())
            self._set_transport_icon(True)

    def _set_transport_icon(self, playing: bool) -> None:
        """Play / pause drawn as shapes: the UI font has no ▶ or ❚❚ (they showed as empty boxes)."""
        self._playing_icon = playing
        side = 28
        pixmap = QPixmap(side * 2, side * 2)          # drawn at 2x, sharp on HiDPI screens
        pixmap.setDevicePixelRatio(2.0)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.current().text))
        if playing:
            painter.drawRoundedRect(QRectF(8, 7, 4.5, 14), 1.5, 1.5)
            painter.drawRoundedRect(QRectF(15.5, 7, 4.5, 14), 1.5, 1.5)
        else:
            path = QPainterPath()
            path.moveTo(9, 6.5)
            path.lineTo(21.5, 14)
            path.lineTo(9, 21.5)
            path.closeSubpath()
            painter.drawPath(path)
        painter.end()
        self.play_pause_btn.setIcon(QIcon(pixmap))
        self.play_pause_btn.setText("")

    def refresh_theme(self) -> None:
        self._set_transport_icon(self._playing_icon)

    def _on_play_pause_clicked(self) -> None:
        if not self._frames:
            return
        if self._timer.isActive():
            self._timer.stop()
            self._set_transport_icon(False)
        else:
            self._start_playback()

    def _on_scrub(self, value: int) -> None:
        self._show(value)

    def _advance_frame(self) -> None:
        if not self.isVisible():
            return
        if self._one_turn and self._frame_index + 1 >= len(self._frames):
            self._timer.stop()
            self._set_transport_icon(False)
            self._show(0)
            return
        self._show(self._frame_index + 1)

    def hideEvent(self, event: object) -> None:  # noqa: N802
        self._timer.stop()
        self._set_transport_icon(False)
        super().hideEvent(event)  # type: ignore[arg-type]

    # ------------------------------------------------------------------ output
    def _printer_frames(self) -> FrameSetInfo | None:
        """Only validated originals may be used for projection, MP4 or a .spin file."""
        if not self._output_dir:
            QMessageBox.warning(self, tr("Внимание"), tr("Сначала рассчитай свет."))
            return None
        try:
            # The preview worker already checked the complete run. The encoder
            # and projector verify those same hashes when decoding each file.
            info = self._source or FrameRepository.validate(self._output_dir)
        except (ValueError, OSError) as exc:
            self.logMessage.emit(str(exc))
            QMessageBox.warning(self, tr("Не удалось прочитать кадры"),
                                tr("Проверь исходные PNG или пересчитай свет.") + f"\n\n{exc}")
            return None
        if not self._geometry.fits(info.width, info.height):
            QMessageBox.warning(self, tr("Внимание"),
                                tr("Часть кадра за пределами экрана. Проверь разрешение и сдвиг."))
            return None
        return info

    def projector_screens(self) -> list[QScreen]:
        """Exclude the actual slicer window's display, even if it is not the primary one."""
        current = self.screen() or QGuiApplication.primaryScreen()
        return [s for s in QGuiApplication.screens() if s is not current]

    @staticmethod
    def _native_size(screen: QScreen) -> tuple[int, int]:
        scale = screen.devicePixelRatio()
        return round(screen.size().width() * scale), round(screen.size().height() * scale)

    def show_on_projector(self, pattern: bool = False, duration_s: float = 0.0, *,
                          alignment: tuple[CanvasGeometry, int, int] | None = None) -> bool:
        """Show a calibrated pattern or the original frames 1:1 on the chosen display."""
        if self.is_projecting() or self.busy():
            QMessageBox.information(self, tr("Проектор"), tr("Сначала останови вывод или дождись экспорта."))
            return False
        screens = self.projector_screens()
        if not screens:
            QMessageBox.information(self, tr("Проектор"), tr(
                "Второй экран не найден. Подключи проектор как второй монитор "
                "(расширенный рабочий стол) или сохрани видео."))
            return False
        screen = screens[0]
        if len(screens) > 1:
            labels = []
            for i, candidate in enumerate(screens, 1):
                sw, sh = self._native_size(candidate)
                labels.append(f"{i}. {candidate.name()} · {sw}×{sh}")
            choice, ok = QInputDialog.getItem(self, tr("Проектор"), tr("Выбери экран проектора"), labels, 0, False)
            if not ok:
                return False
            screen = screens[labels.index(choice)]
        geometry = alignment[0] if pattern and alignment is not None else self._geometry
        sw, sh = self._native_size(screen)
        if abs(sw - geometry.width) > 1 or abs(sh - geometry.height) > 1:
            QMessageBox.warning(self, tr("Проектор"), tr(
                "Экран {screen}, в настройках {canvas}. Выбери разрешение проектора для вывода 1:1.").format(
                    screen=f"{sw}×{sh}", canvas=f"{geometry.width}×{geometry.height}"))
            return False
        if pattern:
            if alignment is not None:
                _, w, h = alignment
            else:
                w, h = self._true_size or (geometry.height // 2, geometry.height // 3)
            if not geometry.fits(w, h):
                QMessageBox.warning(self, tr("Проектор"),
                                    tr("Часть кадра за пределами экрана. Проверь разрешение и сдвиг."))
                return False
            static = alignment_pattern(geometry, w, h)
            self._output_window = ProjectorOutputWindow([], geometry, self._fps, screen, static)
        else:
            frames = self._printer_frames()
            if not frames:
                return False
            hz = screen.refreshRate()
            if hz > 0 and self._fps > hz + 0.01:
                QMessageBox.warning(self, tr("Проектор"), tr(
                    "Нужно {fps} кадров/с, экран поддерживает {hz} Гц. Уменьши скорость.").format(
                        fps=f"{self._fps:g}", hz=f"{hz:g}"))
                return False
            if duration_s <= 0 and QMessageBox.question(
                self, tr("Проектор"), tr("Время засветки неизвестно. Включить до нажатия Esc?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return False
            self._output_window = ProjectorOutputWindow(frames.paths, geometry, self._fps, screen,
                                                        duration_s=duration_s, lut=self._lut(),
                                                        png_sha256=frames.png_sha256)
        window = self._output_window
        window.tick.connect(self.projectionTick.emit)
        window.finished.connect(lambda done, w=window: self._on_projection_finished(w, done))
        window.failed.connect(self._on_projection_failed)
        self.logMessage.emit(tr("Кадры выводятся на второй экран. Esc — остановить."))
        return True

    def _on_projection_failed(self, message: str) -> None:
        self.logMessage.emit(message)
        QMessageBox.warning(self, tr("Проектор"), message)

    def _on_projection_finished(self, window: object, completed: bool) -> None:
        if self._output_window is window:
            self._output_window = None
        self.projectionFinished.emit(completed)
        if completed:
            self.logMessage.emit(tr("Плановое время засветки истекло."))

    def stop_projector(self) -> None:
        if self._output_window is not None:
            try:
                self._output_window.close()
            except RuntimeError:
                pass
            self._output_window = None

    def _save_path(self, title: str, suggested: str, file_filter: str, extension: str) -> str:
        initial = os.path.join(last_directory("export"), suggested)
        path, _ = QFileDialog.getSaveFileName(self, tr(title), initial, file_filter)
        if not path or path.lower().endswith(extension):
            return path
        # The native dialog only checked the path the user actually typed.
        path += extension
        if os.path.lexists(path):
            choice = QMessageBox.question(
                self, tr("Файл уже есть"), f"{os.path.basename(path)}\n\n{tr('Заменить?')}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if choice != QMessageBox.StandardButton.Yes:
                return ""
        return path

    def _on_save_clicked(self) -> None:
        if self.busy():
            return
        frames = self._printer_frames()
        if not frames:
            return
        g = self._geometry
        path = self._save_path("Сохранить видео", f"print_{g.width}x{g.height}.mp4", "MP4 (*.mp4)", ".mp4")
        if not path:
            return
        try:
            job = self._job(frames.frame_count)
            if self.job_provider and job is None:
                raise ValueError(tr("Параметры кадров изменились. Пересчитай свет."))
            self.progress.emit(0.0, "Экспорт в MP4...")
            self._start_export(frames.paths, self._fps, path, g, self._lut(), png_sha256=frames.png_sha256,
                               comment=mp4_comment(job) if job is not None else None)
        except (OSError, ValueError, TypeError, ArithmeticError, AttributeError) as exc:
            self._on_export_failed(str(exc))

    def _job(self, frame_count: int) -> Optional[PrintJob]:
        if self.job_provider is None:
            return None
        g = self._geometry
        # ffmpeg pads odd sides with black to even ones (yuv420p).
        return self.job_provider(frame_count, g.width + g.width % 2, g.height + g.height % 2, self._fps)

    def busy(self) -> bool:
        return self._export_worker is not None or self._pack_worker is not None

    def export_spin(self, printer: Optional[PrinterAddress] = None, *, path: Optional[str] = None,
                    on_saved: Optional[Callable[[str], None]] = None,
                    on_uploaded: Optional[Callable[[str, object], None]] = None) -> bool:
        """Encode the video and pack a .spin file: sent to `printer`, written to `path` (a USB
        stick), or saved where the user says. `on_saved` / `on_uploaded` replace the "Done" box."""
        if self.busy():
            QMessageBox.information(self, tr("Внимание"), tr("Подожди: идёт экспорт."))
            return False
        frames = self._printer_frames()
        if not frames:
            return False
        work_dir = ""
        try:
            job = self._job(frames.frame_count)
            if job is None:
                raise ValueError(tr("Параметры кадров изменились. Пересчитай свет."))
            geometry, fps, lut = self._geometry, self._fps, self._lut()
            comment = mp4_comment(job)
            # A different STL can be opened while the encoder is running.
            preview, settings = self.spin_extras() if self.spin_extras is not None else (None, None)
            if printer is None:
                if path is None:
                    path = self._save_path("Экспорт для принтера (.spin)", spin_name(job.name),
                                           f"SpinPrinter (*{SPIN_EXTENSION})", SPIN_EXTENSION)
                if not path:
                    return False
                if not path.lower().endswith(SPIN_EXTENSION):
                    path += SPIN_EXTENSION
                parent = os.path.dirname(os.path.abspath(path))
                if not os.path.isdir(parent):
                    raise FileNotFoundError(parent)
            else:
                work_dir = tempfile.mkdtemp(prefix="spinslicer-send-")
                path = os.path.join(work_dir, spin_name(job.name))
            # Keep the temporary MP4 off the USB stick. Only the final archive
            # needs space there and it is replaced atomically by write_spin().
            fd, video = tempfile.mkstemp(prefix=".spinslicer-video-", suffix=".mp4", dir=work_dir or None)
            self._pending_video = video, bool(work_dir)
            os.close(fd)
            destination = path
            self.progress.emit(0.0, "Экспорт в MP4...")
            self._start_export(frames.paths, fps, video, geometry, lut, comment=comment,
                               png_sha256=frames.png_sha256,
                               on_done=lambda _p: self._pack(job, video, destination, printer, preview,
                                                           settings, on_saved, on_uploaded))
        except (OSError, ValueError, TypeError, ArithmeticError, AttributeError) as exc:
            self._discard_video()
            if work_dir:
                _remove_empty_dir(work_dir)
            self._on_spin_failed(str(exc))
            return False
        return True

    def _discard_video(self) -> None:
        if self._pending_video is not None:
            video, remove_dir = self._pending_video
            self._pending_video = None
            _remove(video)
            if remove_dir:
                _remove_empty_dir(os.path.dirname(video))

    def _pack(self, job: PrintJob, video: str, path: str, printer: Optional[PrinterAddress],
              preview: bytes | None, settings: dict | None,
              on_saved: Optional[Callable[[str], None]] = None,
              on_uploaded: Optional[Callable[[str, object], None]] = None) -> None:
        if self._closing:
            self._discard_video()
            return
        worker = SpinPackWorker(job, video, path, preview_png=preview, slicer_settings=settings,
                                printer=printer, remove_spin=printer is not None, parent=self)
        self._pack_worker = worker
        self._job_controller.register(worker)
        worker.progress.connect(self.progress.emit)
        if printer is None:
            saved = on_saved or self._on_spin_saved
            worker.packed.connect(lambda path: None if self._closing else saved(path))
        uploaded = on_uploaded or self._on_spin_uploaded
        worker.uploaded.connect(lambda label, reply: None if self._closing else uploaded(label, reply))
        worker.failed.connect(self._on_spin_failed)
        worker.cancelled.connect(lambda: self.spinFailed.emit(""))
        worker.finished.connect(lambda: self._export_finished(worker))
        self._pending_video = None  # SpinPackWorker now owns the temporary file
        worker.start()

    def _export_finished(self, worker: VideoExportWorker | SpinPackWorker) -> None:
        if worker is self._export_worker:
            self._export_worker = None
            self._discard_video()
        if worker is self._pack_worker:
            self._pack_worker = None
        worker.deleteLater()
        if not self.busy():
            self.exportingChanged.emit(False)

    def finish_shutdown(self) -> None:
        """All workers have stopped. Ignore queued success signals during teardown."""
        self._closing = True
        self._timer.stop()
        self._assemble_worker = None
        self._discard_video()

    def _on_spin_saved(self, path: str) -> None:
        remember_directory("export", path)
        self.progress.emit(1.0, "Файл для принтера сохранён.")
        self.logMessage.emit(f".spin: {path}")
        QMessageBox.information(self, tr("Готово"), f"{tr('Файл для принтера сохранён')}:\n{path}\n\n"
                                + tr("Скопируй его на флешку принтера или отправь по сети."))

    def _on_spin_uploaded(self, printer: str, answer: object) -> None:
        name = answer.get("name", "") if isinstance(answer, dict) else ""
        self.progress.emit(1.0, "Отправлено на принтер.")
        self.logMessage.emit(f"{tr('Отправлено на принтер')} {printer}: {name}")
        QMessageBox.information(self, tr("Готово"), f"{tr('Отправлено на принтер')} {printer}"
                                + (f":\n{name}" if name else ""))

    def _on_spin_failed(self, msg: str) -> None:
        if self._closing:
            return
        self.progress.emit(0.0, "Не удалось подготовить файл для принтера.")
        self.spinFailed.emit(msg)
        self.logMessage.emit(msg)
        QMessageBox.critical(self, tr("Не удалось подготовить файл для принтера."), tr(msg.split("\n")[0]))

    def _on_ramp_clicked(self) -> None:
        if self.busy():
            return
        g = self._geometry
        path = self._save_path("Сохранить видео", "gray_ramp.mp4", "MP4 (*.mp4)", ".mp4")
        if not path:
            return
        ramp = calibration_ramp(g.width, g.height)
        self.progress.emit(0.0, "Экспорт тестовой шкалы...")
        self._start_export([ramp] * int(BASE_FPS * 10), BASE_FPS, path, None)

    def _start_export(self, frames: list, fps: float, path: str, canvas: Optional[CanvasGeometry],
                      lut: Optional[np.ndarray] = None, comment: Optional[str] = None,
                      on_done: Optional[Callable[[str], None]] = None,
                      png_sha256: tuple[str, ...] = ()) -> None:
        spin = on_done is not None
        worker = VideoExportWorker(frames, fps, path, self, canvas=canvas, lut=lut, comment=comment,
                                   png_sha256=png_sha256, for_spin=spin)
        self._export_worker = worker
        self._job_controller.register(worker)
        worker.progress.connect(self.progress.emit)
        worker.finished_ok.connect(on_done or self._on_export_done)
        worker.failed.connect(self._on_spin_failed if spin else self._on_export_failed)
        if spin:
            worker.cancelled.connect(lambda: self.spinFailed.emit(""))
        worker.finished.connect(lambda: self._export_finished(worker))
        self.exportingChanged.emit(True)
        worker.start()

    def _on_export_done(self, path: str) -> None:
        if self._closing:
            return
        remember_directory("export", path)
        self.progress.emit(1.0, "Видео сохранено.")
        self.logMessage.emit(f"MP4: {path}")
        QMessageBox.information(self, tr("Готово"), f"{tr('Видео сохранено')}:\n{path}\n\n"
                                + tr("Показывай его на проекторе во весь экран, без масштабирования."))

    def _on_export_failed(self, msg: str) -> None:
        if self._closing:
            return
        self.progress.emit(0.0, "Экспорт не удался.")
        self.logMessage.emit(msg)
        QMessageBox.critical(self, tr("Экспорт не удался"), tr(msg.split("\n")[0]))

    def composed_frame(self, index: int = 0) -> Optional[np.ndarray]:
        if not self._frames:
            return None
        return compose(self._frames[index % len(self._frames)], self._geometry)

    def update_language(self) -> None:
        self._refresh_info()

    def closeEvent(self, event) -> None:  # noqa: N802 (имя метода задано Qt)
        self.stop_projector()
        if self._job_controller.shutdown():
            self.finish_shutdown()
            event.accept()
        else:
            event.ignore()
