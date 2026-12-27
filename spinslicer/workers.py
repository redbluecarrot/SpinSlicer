"""
workers.py
==========
UI-поток никогда не должен блокироваться загрузкой STL или расчётом
проекций. Вся тяжёлая работа выполняется в QThread, наружу летят только
Qt-сигналы — без ручных queue.Queue и after()-поллинга, как в прототипе
на tkinter.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import traceback
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union

import numpy as np
import trimesh
from PyQt6.QtCore import QThread, pyqtSignal

from spinslicer.constants import (
    MAX_FRAME_DIMENSION,
    MAX_FRAME_TOTAL_PIXELS,
    MAX_METADATA_FILE_BYTES,
    MAX_NUM_FRAMES,
    MAX_VIDEO_PREVIEW_BYTES,
)
from spinslicer.frame_io import (
    FrameRepository,
    FrameSetInfo,
    VerifiedFrame,
    preview_size,
    read_frame_bytes,
    sha256_file,
)
from spinslicer.slicing_engine import SliceCancelled, SliceParams, SlicingEngine
from spinslicer.validation import ValidationError, validate_mesh_geometry, validate_stl_path


class LoadMeshWorker(QThread):
    """Загружает STL с диска и центрирует его по bounding box."""

    loaded = pyqtSignal(str, object)   # (путь, trimesh.Trimesh)
    failed = pyqtSignal(str)

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.path = path
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            validate_stl_path(self.path)
            if self._cancel_event.is_set():
                return
            # Bind the manifest to the file at import time. A user can edit or
            # remove the source after loading it without changing our mesh.
            before = os.stat(self.path)
            digest = sha256_file(self.path)
            loaded = trimesh.load(self.path, force="mesh")
            after = os.stat(self.path)
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValidationError("Файл STL изменился при загрузке. Открой его ещё раз.")
            mesh = loaded.dump(concatenate=True) if isinstance(loaded, trimesh.Scene) else loaded
            if not isinstance(mesh, trimesh.Trimesh):
                raise ValueError("Не удалось загрузить корректную триангуляцию.")
            validate_mesh_geometry(mesh)
            if self._cancel_event.is_set():
                return

            # Строгое геометрическое центрирование по bounding box —
            # ModelNode дальше работает только со сдвигом/масштабом поверх этого.
            mesh.apply_translation(-mesh.bounding_box.centroid)
            mesh.metadata["spinslicer_source_sha256"] = digest
            try:
                # Build the viewport copy here, off the UI thread.
                from spinslicer.viewport import prepare_display_mesh
                mesh.metadata["spinslicer_display"] = prepare_display_mesh(mesh)
            except Exception:
                pass

            self.loaded.emit(self.path, mesh)
        except Exception as exc:
            self.failed.emit(f"{exc}\n{traceback.format_exc(limit=3)}")


class GenerationWorker(QThread):
    """Запускает SlicingEngine в отдельном потоке и транслирует прогресс в UI."""

    progress = pyqtSignal(float, str)
    finished_ok = pyqtSignal(int, str)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(
        self,
        mesh: trimesh.Trimesh,
        params: SliceParams,
        parent=None,
        manifest_context: Optional[dict[str, Any]] = None,
        calibration: Any = None,
    ):
        super().__init__(parent)
        self.mesh = mesh
        self.params = params
        self.manifest_context = manifest_context or {}
        self.calibration = calibration
        self._cancel_event = threading.Event()
        self._stop_lock = threading.Lock()
        self._child: subprocess.Popen[str] | None = None
        self._stop_timer: threading.Timer | None = None

    def request_cancel(self) -> None:
        self._cancel_event.set()
        flag = getattr(self, "_cancel_flag", None)
        if flag:
            try:
                open(flag, "w").close()
            except OSError:
                pass
        self._schedule_stop()

    def _schedule_stop(self) -> None:
        # A blocked import or native library cannot poll the cancellation flag.
        # Allow cooperative cleanup before stopping just this job's subprocess.
        # The GUI thread may itself be waiting in JobController.shutdown().
        with self._stop_lock:
            if self._child is not None and self._stop_timer is None:
                self._stop_timer = threading.Timer(2.0, self._stop_child, args=(self._child,))
                self._stop_timer.daemon = True
                self._stop_timer.start()

    @staticmethod
    def _stop_child(process: subprocess.Popen[str]) -> None:
        try:
            if process.poll() is None:
                process.kill()
        except OSError:
            pass

    def run(self) -> None:
        if self._cancel_event.is_set():
            self.cancelled.emit()
        elif os.environ.get("SPINSLICER_INPROCESS") == "1":
            self._run_in_process()
        else:
            try:
                with tempfile.TemporaryDirectory(prefix="spinslicer-job-", ignore_cleanup_errors=True) as workdir:
                    self._run_child(workdir)
            except Exception as exc:
                self.failed.emit(f"{exc}\n{traceback.format_exc(limit=6)}")

    def _run_in_process(self) -> None:
        try:
            num_frames, out_dir = SlicingEngine.run(
                self.mesh,
                self.params,
                progress_cb=lambda frac, msg: self.progress.emit(frac, msg),
                is_cancelled=self._cancel_event.is_set,
                manifest_context=self.manifest_context,
                calibration=self.calibration,
            )
            if self._cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.finished_ok.emit(num_frames, out_dir)
        except SliceCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(f"{exc}\n{traceback.format_exc(limit=6)}")

    @staticmethod
    def _child_command(job: str, flag: str) -> list[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable, "--engine-worker", job, flag]
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine_process.py")
        return [sys.executable, script, job, flag]

    def _run_child(self, workdir: str) -> None:
        """The engine in its own process: the UI keeps the GIL to itself and stays fluid."""
        import pickle

        job = os.path.join(workdir, "job.pkl")
        self._cancel_flag = os.path.join(workdir, "cancel")
        process = None
        try:
            with open(job, "wb") as handle:
                pickle.dump((self.mesh, self.params, self.manifest_context, self.calibration), handle,
                            protocol=pickle.HIGHEST_PROTOCOL)
            if self._cancel_event.is_set():
                self.cancelled.emit()
                return
            flags = 0
            if sys.platform == "win32":
                flags = 0x08000000 | 0x00004000   # no console window, below-normal priority
            process = subprocess.Popen(self._child_command(job, self._cancel_flag), stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                       errors="replace",  # native libraries may print to fd 1
                                       creationflags=flags, bufsize=1)
            with self._stop_lock:
                self._child = process
            if self._cancel_event.is_set():
                self._schedule_stop()
            assert process.stdout is not None
            outcome: dict[str, Any] = {}
            for line in process.stdout:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if "p" in event:
                    self.progress.emit(float(event["p"]), str(event.get("m", "")))
                else:
                    outcome = event
            process.wait()
            if "cancelled" in outcome or self._cancel_event.is_set():
                self.cancelled.emit()
            elif "done" in outcome:
                n, out_dir = outcome["done"]
                self.finished_ok.emit(int(n), str(out_dir))
            else:
                self.failed.emit(str(outcome.get("error") or f"Процесс расчёта завершился с кодом {process.returncode}."))
        finally:
            with self._stop_lock:
                self._child = None
                if self._stop_timer is not None:
                    self._stop_timer.cancel()
                    self._stop_timer = None
            if process is not None:
                self._stop_child(process)
                process.wait()
                if process.stdout is not None:
                    process.stdout.close()


def decode_frame(path: str, expected_hash: str | None = None) -> np.ndarray:
    """Decode the exact bytes that passed validation, including on non-ASCII Windows paths."""
    file = Path(path)
    try:
        data = read_frame_bytes(file)
    except (OSError, ValidationError) as exc:
        raise ValidationError(f"Файл кадра недоступен: {file.name}.") from exc
    if expected_hash and hashlib.sha256(data).hexdigest() != expected_hash:
        raise ValidationError(f"Кадр изменился: {file.name}. Пересчитай свет.")
    return _decode_png(data, file)


def _decode_png(data: bytes, file: Path) -> np.ndarray:
    import cv2

    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValidationError(f"Не удалось декодировать кадр {file.name}.")
    return image


class VideoAssembleWorker(QThread):
    """Читает кадры из output_frames через OpenCV и держит их в памяти
    (список numpy-массивов) — без промежуточного видеофайла на диске."""

    progress = pyqtSignal(float, str)
    finished_ok = pyqtSignal(list)   # List[np.ndarray], grayscale
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, frames_dir: str, parent=None):
        super().__init__(parent)
        self.frames_dir = frames_dir
        self.frame_set: Optional[FrameSetInfo] = None
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            import cv2
        except ImportError:
            self.failed.emit(
                "Не установлен OpenCV. Выполни: pip install opencv-python-headless"
            )
            return

        try:
            frames: List[np.ndarray] = []
            preview_bytes = 0

            def preview(frame: VerifiedFrame) -> None:
                nonlocal preview_bytes
                if self._cancel_event.is_set():
                    raise CancelledError()
                img = _decode_png(frame.data, frame.path)
                if img.ndim != 2 or img.shape[::-1] != frame.size:
                    raise ValidationError(
                        f"Размер кадра изменился во время чтения: {frame.path.name}."
                    )
                target_size = preview_size(*frame.size)
                if target_size != frame.size:
                    img = cv2.resize(img, target_size, interpolation=cv2.INTER_AREA)

                contiguous_img = np.ascontiguousarray(img)
                preview_bytes += contiguous_img.nbytes
                if preview_bytes > MAX_VIDEO_PREVIEW_BYTES:
                    raise ValidationError(
                        "Память для предпросмотра видео превышает установленный лимит."
                    )

                frames.append(contiguous_img)

                if frame.index % max(1, frame.count // 30) == 0:
                    self.progress.emit(len(frames) / frame.count, f"Загрузка кадра {len(frames)}/{frame.count}...")
                if self._cancel_event.is_set():
                    raise CancelledError()

            if self._cancel_event.is_set():
                raise CancelledError()
            frame_set = FrameRepository.validate(self.frames_dir, on_frame=preview)
            if self._cancel_event.is_set():
                raise CancelledError()
            self.frame_set = frame_set
            self.finished_ok.emit(frames)
        except CancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(f"{exc}\n{traceback.format_exc(limit=4)}")


# Standalone MP4 stays compatible with ordinary players. The .spin decoder uses
# FFmpeg, so we can use x264 lossless mode to preserve the actual exposure values.
H264_CRF = 10

# Gray bars that cover both ends of the range (0-16 and 235-255 are where a player that
# ignores the range flag clips), to check the whole playback chain with a camera or a
# light meter and to measure the projector gamma.
CALIBRATION_LEVELS = (
    0, 2, 4, 8, 12, 16, 24, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224,
    232, 236, 240, 244, 248, 250, 252, 254, 255,
)


def calibration_ramp(width: int, height: int) -> np.ndarray:
    """One frame of vertical gray bars, one per CALIBRATION_LEVELS entry."""
    edges = np.linspace(0, width, len(CALIBRATION_LEVELS) + 1).astype(int)
    image = np.zeros((height, width), dtype=np.uint8)
    for level, left, right in zip(CALIBRATION_LEVELS, edges[:-1], edges[1:]):
        image[:, left:right] = level
    return image


def _ffmpeg_executable() -> Optional[str]:
    """ffmpeg with libx264: the one bundled by imageio-ffmpeg, else the system one.

    The pip builds of OpenCV cannot encode H.264, and their mp4v fallback is lossy
    enough to wreck gray levels, so MP4 export goes through ffmpeg when it can.
    """
    try:
        import imageio_ffmpeg

        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:  # package or its bundled binary missing
        import shutil

        return shutil.which("ffmpeg")


def _publish_video(temporary: str, target: Path, comment: str | None, *, needs_sidecar: bool) -> None:
    """SpinPi prefers an adjacent .spin.json to the tag, even after re-encoding with H.264."""
    from spinslicer.spin_format import MP4_TAG_FORMAT

    sidecar = target.with_suffix(".spin.json")
    previous = None
    if sidecar.exists() or sidecar.is_symlink():
        try:
            if (not comment or sidecar.is_symlink() or not sidecar.is_file()
                    or sidecar.stat().st_size > MAX_METADATA_FILE_BYTES):
                raise ValueError()
            previous = sidecar.read_bytes()
            old = json.loads(previous)
            if not isinstance(old, dict) or old.get("format") != MP4_TAG_FORMAT:
                raise ValueError()
        except (ValueError, RecursionError, OSError) as exc:
            raise ValidationError(f"Рядом уже есть {sidecar.name}. Выбери другое имя видео.") from exc
    if not comment or (not needs_sidecar and previous is None):
        os.replace(temporary, target)
        return

    def save_plan(data: bytes) -> None:
        fd, path = tempfile.mkstemp(prefix=".spinslicer-", suffix=".json", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.replace(path, sidecar)
        finally:
            Path(path).unlink(missing_ok=True)

    save_plan(comment.encode("utf-8"))
    try:
        os.replace(temporary, target)
    except OSError:
        if previous is None:
            sidecar.unlink(missing_ok=True)
        else:
            save_plan(previous)
        raise


class VideoExportWorker(QThread):
    """Encodes frames into an MP4 for the projector: H.264 via ffmpeg, full gray range.

    ``frames`` are grayscale arrays or paths of PNG files. Paths are read one at a time
    at full resolution (the file for the printer); arrays are used as given.
    """

    progress = pyqtSignal(float, str)
    finished_ok = pyqtSignal(str)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, frames: Sequence[Union[np.ndarray, str]], fps: float, out_path: str,
                 parent=None, video_range: str = "full", canvas: Optional[Any] = None,
                 lut: Optional[np.ndarray] = None, comment: Optional[str] = None,
                 png_sha256: tuple[str, ...] = (), for_spin: bool = False):
        super().__init__(parent)
        self.frames = frames
        # JSON print plan for the MP4 ``comment`` tag (spin_format.mp4_comment), read by SpinPi.
        self.comment = comment
        self.png_sha256 = png_sha256
        self.for_spin = for_spin
        # Gray → gray table (projector brightness, video_tab.brightness_lut) or None.
        self.lut = lut
        # projector_canvas.CanvasGeometry: place every frame 1:1 on the projector's
        # full screen, so a player shows it pixel for pixel instead of stretching a strip.
        self.canvas = canvas
        self.fps = fps
        self.out_path = out_path
        self.video_range = video_range
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def _load(self, item: Union[np.ndarray, str], index: int = 0) -> np.ndarray:
        if isinstance(item, np.ndarray):
            return item
        return decode_frame(str(item), self.png_sha256[index] if self.png_sha256 else None)

    def _feed(self, write: Any, size: Tuple[int, int]) -> bool:
        """Send pixels one-to-one. A different frame size invalidates the plan."""
        total = len(self.frames)
        report_step = max(1, total // 30)
        for i, item in enumerate(self.frames):
            if self._cancel_event.is_set():
                return False
            frame = self._load(item, i)
            if frame.ndim != 2:
                raise ValueError("Кадры для экспорта должны быть grayscale-массивами.")
            if frame.shape != self._source_shape:
                raise ValidationError(f"Размер кадра {i + 1} изменился. Пересчитай свет.")
            if self.lut is not None:
                frame = self.lut[np.asarray(frame, dtype=np.uint8)]
            if self.canvas is not None:
                from spinslicer.projector_canvas import compose
                frame = compose(frame, self.canvas)
            if (frame.shape[1], frame.shape[0]) != size:
                raise ValidationError("Размер кадра не совпадает с размером видео.")
            write(np.ascontiguousarray(frame, dtype=np.uint8))
            if i % report_step == 0:
                self.progress.emit(i / total, f"Кодирование кадра {i}/{total}...")
        return True

    def _encode_h264(self, ffmpeg: str, path: str, w: int, h: int) -> bool:
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{w}x{h}", "-r", repr(float(self.fps)),
            "-i", "-",
            # yuv420p needs even sides: pad with black (no light) instead of resampling.
            # Full range keeps black at 0 and white at 255; limited range would light the
            # whole vial at 16/255 and lose 36 gray levels. The pc flag tells players.
            "-vf", f"pad=ceil(iw/2)*2:ceil(ih/2)*2,scale=in_range=full:out_range={self.video_range}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "0" if self.for_spin else str(H264_CRF),
            "-pix_fmt", "yuv420p",
            "-color_range", "pc" if self.video_range == "full" else "tv",
        ]
        if self.comment:
            command += ["-metadata", f"comment={self.comment}"]
        command += ["-movflags", "+faststart", "-f", "mp4", path]
        flags = 0x08000000 if sys.platform == "win32" else 0  # no console flash in the GUI
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=errors, creationflags=flags)
            stdin = process.stdin
            assert stdin is not None
            try:
                done = self._feed(lambda frame: stdin.write(frame.tobytes()), (w, h))
                if not done:
                    process.kill()
                stdin.close()
                process.wait()
            except BrokenPipeError:
                process.wait()            # ffmpeg quit early; its exit code carries the error
                done = True
            except BaseException:
                process.kill()
                process.wait()
                raise
            if done and process.returncode != 0:
                errors.seek(0)
                detail = errors.read().decode("utf-8", "replace").strip()
                raise RuntimeError(f"ffmpeg не смог закодировать видео: {detail}")
        return done

    def run(self) -> None:
        try:
            import cv2
        except ImportError:
            self.failed.emit("Не установлен OpenCV. Выполни: pip install opencv-python-headless")
            return

        temporary_path: Optional[str] = None
        published = False
        writer = None
        try:
            if not self.frames:
                raise ValueError("Нет кадров для сохранения.")
            if self.png_sha256 and len(self.png_sha256) != len(self.frames):
                raise ValidationError("Число кадров не совпадает с планом.")
            if not math.isfinite(float(self.fps)) or not 0.1 <= self.fps <= 240.0:
                raise ValidationError("FPS должен быть конечным числом от 0.1 до 240.")
            if len(self.frames) > MAX_NUM_FRAMES:
                raise ValidationError("Слишком много кадров для экспорта.")
            if self.video_range not in ("full", "limited"):
                raise ValidationError("video_range must be 'full' or 'limited'.")
            if self.for_spin and self.video_range != "full":
                raise ValidationError("Для .spin нужен полный диапазон яркости от 0 до 255.")
            first = self._load(self.frames[0])
            if first.ndim != 2:
                raise ValueError("Кадры для экспорта должны быть grayscale-массивами.")
            h, w = first.shape[:2]
            self._source_shape = (h, w)
            if not h or not w or h > MAX_FRAME_DIMENSION or w > MAX_FRAME_DIMENSION:
                raise ValidationError("Размер кадра для экспорта выходит за лимит.")
            if h * w * len(self.frames) > MAX_FRAME_TOTAL_PIXELS:
                raise ValidationError("Суммарный размер кадров превышает лимит экспорта.")
            if self.canvas is not None:
                if not self.canvas.fits(w, h):
                    raise ValidationError("Часть кадра за пределами экрана. Проверь разрешение и сдвиг.")
                # Frames are streamed one by one, so only the screen size is limited here.
                w, h = int(self.canvas.width), int(self.canvas.height)
                if not 16 <= w <= MAX_FRAME_DIMENSION or not 16 <= h <= MAX_FRAME_DIMENSION:
                    raise ValidationError("Разрешение проектора вне допустимого диапазона.")

            output_path = Path(self.out_path)
            if not output_path.parent.is_dir():
                raise ValueError("Папка для сохранения видео не существует.")
            if output_path.parent.is_symlink() or (output_path.exists() and output_path.is_symlink()):
                raise ValueError("Симлинки для выходного видео не поддерживаются.")
            fd, temporary_path = tempfile.mkstemp(prefix=".spinslicer-", suffix=".mp4",
                                                  dir=str(output_path.parent))
            os.close(fd)

            ffmpeg = _ffmpeg_executable()
            if ffmpeg is not None:
                done = self._encode_h264(ffmpeg, temporary_path, w, h)
            elif self.for_spin:
                raise ValidationError("Для файла .spin нужен ffmpeg с кодеком H.264. Установи imageio-ffmpeg.")
            else:
                self.progress.emit(0.0, "ffmpeg недоступен: MP4 пишется кодеком mp4v с потерей качества.")
                fourcc = getattr(cv2, "VideoWriter_fourcc")(*"mp4v")
                writer = cv2.VideoWriter(temporary_path, fourcc, self.fps, (w, h), isColor=True)
                if not writer.isOpened():
                    raise RuntimeError("Не удалось открыть VideoWriter — проверь кодек/путь сохранения.")
                done = self._feed(lambda frame: writer.write(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)), (w, h))
                writer.release()
                writer = None
            if not done or self._cancel_event.is_set():
                self.cancelled.emit()
                return
            if not os.path.getsize(temporary_path):
                raise ValidationError("Кодировщик вернул пустое видео.")
            _publish_video(temporary_path, output_path, self.comment, needs_sidecar=ffmpeg is None)
            published = True
            self.finished_ok.emit(str(output_path))
        except Exception as exc:
            self.failed.emit(f"{exc}\n{traceback.format_exc(limit=4)}")
        finally:
            if writer is not None:
                writer.release()
            if temporary_path is not None and not published:
                try:
                    Path(temporary_path).unlink(missing_ok=True)
                except OSError:
                    pass
