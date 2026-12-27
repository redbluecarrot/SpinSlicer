"""

Главное окно:

  шапка   — путь детали «1 Модель → 2 Свет → 3 Печать», справа «Настройки»
            (принтер и смола, настраиваются один раз) и день/ночь.
  слева   — 3D-сцена в стиле рисунка (slicer_tab.SlicerTab), а на шаге
            «Печать» — кадры проектора (video_tab.ProjectorTab);
            под сценой — строка значений (зона, воксель, кадры, время, запас).
  справа  — одна страница настроек (ui_panels.ProcessSettingsPanel).


"""
from __future__ import annotations

import sys as _sys

if "--self-check" in _sys.argv:
    # Armed before the heavy imports below: a hang in any import is written out too.
    import faulthandler as _faulthandler
    from pathlib import Path as _Path

    if _sys.argv.index("--self-check") + 1 >= len(_sys.argv):
        raise SystemExit("Usage: spinslicer --self-check OUTPUT_DIRECTORY")
    _report_dir = _Path(_sys.argv[_sys.argv.index("--self-check") + 1])
    _report_dir.mkdir(parents=True, exist_ok=True)
    _hang_file = open(_report_dir / "hang-traceback.txt", "w", encoding="utf-8")
    _faulthandler.dump_traceback_later(120, exit=True, file=_hang_file)

import os
import sys

if len(sys.argv) >= 4 and sys.argv[1] == "--engine-worker":
    # The frozen app re-launches itself as the compute process (see engine_process.py).
    from spinslicer.engine_process import run_job
    raise SystemExit(run_job(sys.argv[2], sys.argv[3]))
from datetime import datetime, timezone
from pathlib import Path

if sys.platform == "win32" and "QT_QPA_PLATFORM" not in os.environ:
    os.environ["QT_QPA_PLATFORM"] = "windows:fontengine=freetype"

if sys.platform.startswith("linux"):
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        os.environ.pop("DISPLAY", None)
        os.environ["PYVISTA_OFF_SCREEN"] = "true"
    else:
        try:
            import ctypes
            _x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
            _x11_handler_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
            _x11_err_handler = _x11_handler_type(lambda _disp, _evt: 0)
            _x11.XSetErrorHandler(_x11_err_handler)
        except Exception:
            pass

from spinslicer.qt_runtime import configure_qt_dll_search_path, resource_path

configure_qt_dll_search_path()

from PyQt6.QtCore import QByteArray, Qt, QTimer, QUrl  # noqa: E402
from PyQt6.QtGui import QDesktopServices, QIcon, QKeySequence, QShortcut  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from spinslicer.constants import APP_TITLE  # noqa: E402
from spinslicer.i18n import (  # noqa: E402
    LANGUAGES,
    apply_translations,
    language,
    num,
    set_language,
    tr,
)
from spinslicer.job_controller import JobController  # noqa: E402
from spinslicer.pixel_game import silhouette_from_mesh  # noqa: E402
from spinslicer.preferences import app_settings, integer_setting, isolated_settings  # noqa: E402
from spinslicer.printer_controller import PrinterController  # noqa: E402
from spinslicer.slicer_tab import SlicerTab  # noqa: E402
from spinslicer.theme import apply_theme  # noqa: E402
from spinslicer.theme import current as current_palette  # noqa: E402
from spinslicer.ui_kit import (  # noqa: E402
    Chip,
    NavButton,
    SunMoonToggle,
    set_hints_visible,
    set_line_style,
)
from spinslicer.ui_panels import ProcessSettingsPanel  # noqa: E402
from spinslicer.update_controller import UpdateController  # noqa: E402
from spinslicer.video_tab import ProjectorTab  # noqa: E402

APP_ICON_PATH = resource_path("assets/spinslicer.svg")
# Windows draws the window and taskbar icon from the raster .ico: the SVG needs a Qt
# plugin that a frozen build may not carry, and the icon would silently go blank.
APP_WINDOW_ICON_PATH = resource_path("assets/spinslicer.ico") if sys.platform == "win32" else APP_ICON_PATH
APP_USER_MODEL_ID = "SpinSlicer.OpenCAL.Slicer"


def _set_windows_app_id() -> None:
    """Own taskbar identity: without it Windows groups the window under python.exe and its icon."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass


class _LogoMark(QWidget):
    """The app logo (the letter S in a vial), drawn from the SVG so it stays sharp on any screen."""

    def __init__(self, path: str, side: int) -> None:
        super().__init__()
        from PyQt6.QtSvg import QSvgRenderer
        self._renderer = QSvgRenderer(path, self)
        self.setFixedSize(side, side)
        self.setToolTip("SpinSlicer")

    def paintEvent(self, _event) -> None:  # noqa: N802
        from PyQt6.QtCore import QRectF
        from PyQt6.QtGui import QPainter
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._renderer.render(painter, QRectF(0, 0, self.width(), self.height()))
        painter.end()


class CALSlicerMainWindow(QMainWindow):
    """Header (steps · printer), scene on the left, one page of settings on the right."""

    STEPS = ("model", "light", "print")

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(QIcon(APP_WINDOW_ICON_PATH))
        self.setAcceptDrops(True)
        self._settings = app_settings()
        self._job_controller = JobController()
        self._closing = False
        self._scene_timer = QTimer(self)
        self._scene_timer.setSingleShot(True)
        self._scene_timer.setInterval(60)
        self._scene_timer.timeout.connect(self._apply_scene)
        self._frames_assembled_for = ""
        self._game_shape_for = ""

        self._build_central()
        self._build_status_bar()
        self._wire_signals()
        index = self.language_combo.findData(language())
        if index >= 0:
            self.language_combo.setCurrentIndex(index)
        apply_translations(self)
        self._select_page("model")
        self._apply_scene()
        self._apply_canvas()
        self._refresh_chips()
        self._refresh_nav()
        self._log(tr("Готово к работе. Загрузи STL-модель, чтобы начать."))

    @property
    def tabs(self):
        class _TabAdapter:
            def __init__(self, win):
                self._widgets = [win.slicer_tab, win.projector_tab, win.settings_tab]
            def count(self):
                return len(self._widgets)
            def widget(self, index):
                return self._widgets[index]
            def currentIndex(self):
                return 0
        return _TabAdapter(self)

    # =======================================================================
    # Построение интерфейса
    # =======================================================================
    def _build_header(self) -> QWidget:
        header = QWidget()
        header.setObjectName("appHeader")
        header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        header.setFixedHeight(64)
        row = QHBoxLayout(header)
        row.setContentsMargins(24, 0, 20, 0)
        row.setSpacing(4)

        ident = QVBoxLayout()
        ident.setSpacing(1)
        self.project_name = QLabel("SpinSlicer")
        self.project_name.setObjectName("projectName")
        self.project_name.setProperty("_spinslicer_skip_text_translation", True)
        self.project_sub = QLabel(tr("модель не загружена"))
        self.project_sub.setObjectName("projectSub")
        self.project_sub.setProperty("_spinslicer_skip_text_translation", True)
        self.project_sub.setVisible(False)       # the header carries the name only
        ident.addStretch(1)
        ident.addWidget(self.project_name)
        ident.addWidget(self.project_sub)
        ident.addStretch(1)
        ident_box = QWidget()
        ident_box.setLayout(ident)
        ident_box.setFixedWidth(210)
        row.addWidget(_LogoMark(APP_ICON_PATH, 38))
        row.addSpacing(12)
        row.addWidget(ident_box)
        row.addStretch(1)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self.nav: dict[str, NavButton] = {
            "model": NavButton(tr("Модель"), badge="1"),
            "light": NavButton(tr("Свет"), badge="2"),
            "print": NavButton(tr("Печать"), badge="3"),
            "setup": NavButton(tr("Настройки"), sub="—"),
        }
        self._step_lines: list[QFrame] = []
        for key in self.STEPS:
            button = self.nav[key]
            self._nav_group.addButton(button)
            button.clicked.connect(lambda _c=False, k=key: self._select_page(k))
            row.addWidget(button)
            if key != self.STEPS[-1]:
                line = QFrame()
                line.setFixedSize(34, 1)
                self._step_lines.append(line)
                row.addWidget(line, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        setup = self.nav["setup"]
        self._nav_group.addButton(setup)
        setup.clicked.connect(lambda _c=False: self._select_page("setup"))
        setup.setToolTip(tr("Принтер, проектор и смола — настраиваются один раз"))
        setup_box = QWidget()
        sb = QHBoxLayout(setup_box)
        sb.setContentsMargins(0, 0, 0, 0)
        sb.setSpacing(14)
        sb.addStretch(1)
        sb.addWidget(setup)
        self.theme_toggle = SunMoonToggle()
        self.theme_toggle.set_dark_silent(current_palette().dark)
        sb.addWidget(self.theme_toggle)
        setup_box.setFixedWidth(220)
        row.addWidget(setup_box)
        return header

    def _build_central(self) -> None:
        central = QWidget()
        central.setObjectName("centralRoot")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_header())

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.settings_tab = ProcessSettingsPanel()
        self.settings_tab.setMinimumWidth(360)
        self.settings_tab.setMaximumWidth(760)
        self.slicer_tab = SlicerTab(job_controller=self._job_controller, process_panel=self.settings_tab)
        self.projector_tab = ProjectorTab(job_controller=self._job_controller)
        self.right_panel = self.settings_tab
        self.language_combo = self.settings_tab.language_box
        self.language_label = QLabel("")
        for code, label in LANGUAGES.items():
            self.language_combo.addItem(label, code)

        left = QWidget()
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 0, 0)
        left_l.setSpacing(0)
        self.view_tabs = QStackedWidget()
        self.view_tabs.setMinimumSize(320, 240)
        self.view_tabs.addWidget(self.slicer_tab)
        projector_wrap = QWidget()
        projector_wrap.setObjectName("printStage")
        projector_wrap.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        pw = QVBoxLayout(projector_wrap)
        pw.setContentsMargins(28, 22, 28, 14)
        pw.addWidget(self.projector_tab)
        self._projector_wrap = projector_wrap
        self.view_tabs.addWidget(projector_wrap)

        self._log_panel = QPlainTextEdit()
        self._log_panel.setObjectName("logPanel")
        self._log_panel.setReadOnly(True)
        self._log_panel.setMaximumBlockCount(2000)
        self._log_panel.setMinimumHeight(60)
        # The journal is a drawer inside the left column: opening it takes space
        # from the scene and never makes the window taller than the screen.
        self._left_split = QSplitter(Qt.Orientation.Vertical)
        self._left_split.setChildrenCollapsible(True)
        self._left_split.addWidget(self.view_tabs)
        self._left_split.addWidget(self._log_panel)
        self._left_split.setCollapsible(0, False)
        self._left_split.setSizes([1, 0])
        self._log_panel.setVisible(False)
        left_l.addWidget(self._left_split, 1)

        chip_bar = QWidget()
        chip_bar.setObjectName("chipBar")
        chip_bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        chips = QHBoxLayout(chip_bar)
        chips.setContentsMargins(20, 10, 20, 12)
        chips.setSpacing(8)
        self.chips = {key: Chip(tr(label)) for key, label in (("zone", "зона"), ("voxel", "воксель"))}
        for chip in self.chips.values():
            chip.setProperty("_spinslicer_skip_text_translation", True)
            chips.addWidget(chip)
        chips.addStretch(1)
        self.log_toggle = QPushButton(tr("журнал"))
        self.log_toggle.setObjectName("linkButton")
        self.log_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        chips.addWidget(self.log_toggle)
        left_l.addWidget(chip_bar)

        # The settings panel can be dragged wider (or narrower) by its left edge.
        self._body_split = QSplitter(Qt.Orientation.Horizontal)
        self._body_split.setChildrenCollapsible(False)
        self._body_split.setHandleWidth(5)
        self._body_split.addWidget(left)
        self._body_split.addWidget(self.settings_tab)
        self._body_split.setStretchFactor(0, 1)
        self._body_split.setStretchFactor(1, 0)
        width = integer_setting(self._settings, "ui/panel_width", 410)
        self._body_split.setSizes([1200, max(360, min(width, 760))])
        self._body_split.splitterMoved.connect(
            lambda _pos, _i: self._settings.setValue("ui/panel_width", self.settings_tab.width()))
        body.addWidget(self._body_split, 1)
        root.addLayout(body, 1)
        self.setCentralWidget(central)
        self._style_lines()

    def _style_lines(self) -> None:
        for line in self._step_lines:
            line.setStyleSheet(f"background: {current_palette().border}; border: none;")

    def _build_status_bar(self) -> None:
        bar = QStatusBar()
        bar.setSizeGripEnabled(False)
        self.setStatusBar(bar)
        self._status_label = QLabel(tr("Готово к работе."))
        self._status_label.setTextFormat(Qt.TextFormat.PlainText)
        self._status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bar.addWidget(self._status_label, 1)
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setValue(0)
        self._progress_bar.setFixedWidth(220)
        bar.addPermanentWidget(self._progress_bar)
        self._progress_bar.hide()

    def _wire_signals(self) -> None:
        for tab in (self.slicer_tab, self.projector_tab):
            tab.progress.connect(self._set_progress)
            tab.logMessage.connect(self._log)
        self.slicer_tab.outputGenerated.connect(self.projector_tab.set_output_dir)
        self.slicer_tab.outputGenerated.connect(self._on_output_generated)
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)

        panel = self.settings_tab
        panel.actionRequested.connect(self._on_panel_action)
        panel.resultsInvalidated.connect(self._clear_output)
        panel.printStatusChanged.connect(self._on_print_status)
        self.printer = PrinterController(self, panel, self.projector_tab, panel.output_dir,
                                         lambda: self.slicer_tab._model_node, self._log)
        self.updates = UpdateController(
            self, panel, self._settings,
            busy=lambda: self._job_controller.active() or self.projector_tab.is_projecting(),
            log=self._log, progress=self._set_progress)
        status_bar = self.statusBar()
        if status_bar is not None:
            status_bar.insertPermanentWidget(1, self.updates.status_button)
        panel.sceneChanged.connect(self._scene_timer.start)
        panel.canvasChanged.connect(self._apply_canvas)
        panel.settingsChanged.connect(self._refresh_chips)
        panel.settingsChanged.connect(self._refresh_nav)
        panel.settingsChanged.connect(self._apply_canvas)
        panel.scaleRequested.connect(self.slicer_tab.set_scale_pct)
        panel.toolChanged.connect(self.slicer_tab._on_transform_mode_changed)
        self.slicer_tab._on_transform_mode_changed(panel.tool_mode())
        panel.orientationRequested.connect(self.slicer_tab.set_orientation)
        panel.virtualToggled.connect(self.slicer_tab.virtual_btn.setChecked)
        panel.settingsChanged.connect(self.slicer_tab.refresh_model_state)
        panel.hintsToggled.connect(set_hints_visible)
        set_hints_visible(panel.hints_switch.isChecked())
        panel.lineStyleChanged.connect(self._on_line_style)
        self._on_line_style(str(panel.line_style.currentData()))

        st = self.slicer_tab
        st.modelInfo.connect(self._on_model_info)
        st.fitChanged.connect(panel.set_fit)
        st.fitChanged.connect(lambda ok, _t: self._refresh_nav())
        st.runningChanged.connect(self._on_running)
        st.generationProgress.connect(self._on_generation_progress)
        st.resultsReady.connect(self._on_results)
        st.virtualAvailable.connect(panel.set_virtual_available)
        # The Photon game flies through the light of the real print frames.
        self.projector_tab.framesReady.connect(lambda _n: panel.set_photon_frames(self.projector_tab._frames))
        # The dose card sits on the print page; its slider is the print exposure.
        panel.attach_dose_card(self.projector_tab.dose)
        self.projector_tab.projectionTick.connect(panel.set_projecting)
        self.projector_tab.projectionFinished.connect(self._on_projection_finished)
        self.projector_tab.exportingChanged.connect(panel.set_exporting)
        panel.brightness.valueChanged.connect(self._apply_output_light)
        panel.projector_gamma.valueChanged.connect(self._apply_output_light)
        self._apply_output_light()

        self.theme_toggle.toggled.connect(self._on_theme)
        # Settings → Интерфейс → Тема is the same switch as the sun / moon in the header
        panel.themeChanged.connect(self.theme_toggle.setChecked)
        self.log_toggle.clicked.connect(self._toggle_log)
        for key, command in (("Ctrl+O", "load"), ("Ctrl+S", "spin_export"), ("Ctrl+Z", "undo_transform"),
                             ("Ctrl+Shift+Z", "redo_transform"), ("Ctrl+Y", "redo_transform"),
                             ("Home", "reset_camera"), ("Esc", "stop_projector")):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda action=command: self._shortcut(action))

    def _shortcut(self, action: str) -> None:
        """Window shortcuts leave field editing to Qt's native ShortcutOverride handling."""
        panel = self.settings_tab
        if action == "stop_projector":
            self.projector_tab.stop_projector()
        elif self.projector_tab.is_projecting():
            return
        elif action == "load":
            if self.slicer_tab.load_btn.isEnabled() and self.slicer_tab._on_load_clicked():
                self._select_page("model")
        elif action == "spin_export":
            if panel.output_dir() and panel.print_button.isEnabled() and not self.projector_tab.busy():
                self._on_panel_action("spin_export")
        elif panel.current_page() == "model":
            if action == "reset_camera":
                self.slicer_tab.viewport.reset_camera()
            else:
                self._on_panel_action(action)

    # =======================================================================
    # Navigation and state
    # =======================================================================
    def _select_page(self, key: str) -> None:
        button = self.nav.get(key)
        if button is not None and not button.isChecked():
            button.setChecked(True)
        self.settings_tab.show_page(key)
        self.settings_tab.setVisible(key != "model" or self.slicer_tab._model_node is not None)
        self._show_status_progress()
        on_print = key == "print"
        self.view_tabs.setCurrentWidget(self._projector_wrap if on_print else self.slicer_tab)
        if on_print:
            out_dir = self.settings_tab.output_dir()
            if out_dir and (self._frames_assembled_for != out_dir or not self.projector_tab.has_frames()):
                self._frames_assembled_for = out_dir
                self.projector_tab._on_assemble_clicked()

    def _on_panel_action(self, action: str) -> None:
        if action.startswith("goto:"):
            self._select_page(action.split(":", 1)[1])
        elif action == "load":
            self.slicer_tab._on_load_clicked()
        elif action == "generate":
            self.slicer_tab._on_generate_clicked()
        elif action == "cancel_generation":
            self.slicer_tab.cancel_generation()
        elif action == "calibrate":
            self.slicer_tab._on_calibrate_clicked()
        elif action == "center":
            self.slicer_tab._on_center()
        elif action == "autofit":
            self.slicer_tab._on_autofit()
        elif action == "align_light":
            self.slicer_tab.align_to_light()
        elif action.startswith("rot:"):
            _, axis, degrees = action.split(":")
            self.slicer_tab.rotate_by(int(axis), float(degrees))
        elif action == "lay_flat":
            self.slicer_tab.lay_flat()
        elif action.startswith("place:"):
            self.slicer_tab.place_z(action.split(":", 1)[1])
        elif action == "reset_transform":
            self.slicer_tab._on_reset_transform()
        elif action == "undo_transform":
            self.slicer_tab.undo_transform()
        elif action == "redo_transform":
            self.slicer_tab.redo_transform()
        elif action == "export":
            self._apply_output_light()
            self.projector_tab._on_save_clicked()
        elif action.startswith("update_"):
            self.updates.handle(action)
        elif action.startswith(("spin_", "printer_")):
            self._apply_output_light()
            self.printer.handle(action)
        elif action == "ramp":
            self.projector_tab._on_ramp_clicked()
        elif action == "projector":
            self._apply_output_light()
            if self.projector_tab.show_on_projector(duration_s=self.settings_tab.print_duration_s()):
                self.settings_tab.set_projecting(0.0, self.settings_tab.print_duration_s())
        elif action == "stop_projector":
            self.projector_tab.stop_projector()
        elif action == "pattern":
            self.projector_tab.show_on_projector(pattern=True, alignment=self.settings_tab.alignment_geometry())
        elif action == "open_frames":
            out_dir = self.settings_tab.output_dir()
            if out_dir:
                QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(out_dir)))

    def _apply_output_light(self) -> None:
        panel = self.settings_tab
        self.projector_tab.set_output_light(panel.brightness_factor(), panel.projector_gamma.value())

    def _on_projection_finished(self, _completed: bool) -> None:
        self.settings_tab.set_projecting(None)

    def _apply_scene(self) -> None:
        if self._closing:
            return
        viewport = self.slicer_tab.viewport
        viewport.update_scene(self.settings_tab.scene_params())
        viewport.set_scene_frames(self.settings_tab.frames.value_int())

    def _apply_canvas(self) -> None:
        self.projector_tab.set_canvas(self.settings_tab.canvas_geometry())
        self.projector_tab.set_fps(self.settings_tab.frame_rate_hz_value())

    def _on_model_info(self, name: str, size: object, faces: int, scale_pct: float) -> None:
        self._model_info_args = (name, size, faces, scale_pct)
        self.settings_tab.set_model_info(name, size if isinstance(size, list) else None, faces, scale_pct)
        if self.settings_tab.current_page() == "model":
            self.settings_tab.setVisible(isinstance(size, list))
        if not isinstance(size, list):
            self.project_sub.setText(tr("модель не загружена"))
        else:
            sx, sy, sz = (float(v) for v in size)
            self.project_sub.setText(tr(f"{num(sx)} × {num(sy)} × {num(sz)} мм"))
            node = self.slicer_tab._model_node
            if node is not None and self._game_shape_for != node.source_path:
                self._game_shape_for = node.source_path
                self.settings_tab.set_game_shape(silhouette_from_mesh(node.original_mesh))
        self._refresh_nav()

    def _on_running(self, running: bool) -> None:
        self.settings_tab.set_running(running)
        if not running and self.settings_tab.is_done() and self.settings_tab.current_page() == "print":
            self._select_page("print")
        self._show_status_progress()
        self.slicer_tab.viewport.set_scene_activity("computing" if running else
                                                    ("done" if self.settings_tab.is_done() else "idle"))

    def _on_generation_progress(self, frac: float) -> None:
        self.settings_tab.set_running(True, frac)
        self.slicer_tab.viewport.set_scene_activity("computing", frac)

    def _on_results(self, plan: object, out_dir: str) -> None:
        self.settings_tab.set_results(plan if isinstance(plan, dict) else None, out_dir)
        self.slicer_tab.viewport.set_scene_activity("done")
        self._refresh_chips()
        self._refresh_nav()

    def _refresh_nav(self) -> None:
        panel = self.settings_tab
        w, h = panel.screen_size()
        self.nav["setup"].set_sub(f"Ø {panel.vat_diameter_mm():.0f} мм · {w}×{h}" + (" · ✓" if panel.exposure_confirmed() else ""))
        has_model = self.slicer_tab._model_node is not None
        fits = self.slicer_tab.model_fit()[0] if has_model else False
        self.nav["model"].set_badge("1", has_model and fits)
        self.nav["light"].set_badge("2", panel.is_done())
        self.nav["print"].set_badge("3", False)

    def _refresh_chips(self) -> None:
        panel = self.settings_tab
        v = panel.derived()
        f = num
        self.chips["zone"].set_value(f"Ø {f(v['zone'], 0)} × {f(v['height'], 0)} мм", warn=not panel.has_bath())
        self.chips["voxel"].set_value(f"{f(v['voxel'], 2)} мм")

    def _on_line_style(self, style: str) -> None:
        set_line_style(style)
        self.slicer_tab.viewport.set_line_style(style)
        for button in self.nav.values():
            button.update()
        self.slicer_tab._empty.update()

    def _on_theme(self, dark: bool) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, dark)
        self._settings.setValue("ui/dark", dark)
        self.settings_tab.set_theme_silent(dark)
        self.slicer_tab.viewport.apply_palette()
        for chip in self.chips.values():
            chip.refresh()
        for button in self.nav.values():
            button.update()
        self._style_lines()
        self.settings_tab.refresh_theme()
        self.projector_tab.preview.update()
        self.projector_tab.dose.refresh_theme()
        self.projector_tab.refresh_theme()

    def _toggle_log(self) -> None:
        shown = not self._log_panel.isVisible()
        self._log_panel.setVisible(shown)
        if shown:
            total = max(self._left_split.height(), 300)
            self._left_split.setSizes([total - 170, 170])
        self.log_toggle.setText(tr("скрыть журнал") if shown else tr("журнал"))

    def _on_language_changed(self, index: int) -> None:
        selected = self.language_combo.itemData(index)
        if not isinstance(selected, str) or selected == language():
            return
        set_language(selected)
        self._settings.setValue("language", selected)
        apply_translations(self)
        # Texts composed from live values are rebuilt by their owners.
        self.settings_tab.refresh_language()
        self.slicer_tab.refresh_model_state()
        self.updates.refresh_language()
        args = getattr(self, "_model_info_args", None)
        if args is not None:
            self._on_model_info(*args)
        else:
            self.project_sub.setText(tr("модель не загружена"))
        self._refresh_chips()
        self._refresh_nav()
        for button in self.findChildren(NavButton):      # they paint their own text
            button.updateGeometry()
            button.update()
        self.projector_tab.update_language()
        self.projector_tab.preview.update()
        self.projector_tab.dose.refresh_language()
        self._log(tr("Язык изменён") + ".")

    def _on_output_generated(self, out_dir: str) -> None:
        self._frames_assembled_for = ""

    def _clear_output(self) -> None:
        self._frames_assembled_for = ""
        self.projector_tab.set_output_dir("")
        self._refresh_nav()

    # --- drag & drop an STL anywhere on the window ------------------------------------
    @staticmethod
    def _dropped_stl(event) -> str:
        data = event.mimeData()
        if data is not None and data.hasUrls():
            for url in data.urls():
                if url.toLocalFile().lower().endswith(".stl"):
                    return url.toLocalFile()
        return ""

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._dropped_stl(event):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        path = self._dropped_stl(event)
        if path:
            event.acceptProposedAction()
            self._select_page("model")
            self.slicer_tab.load_path(path)

    # =======================================================================
    # Статус / лог (общие для всех вкладок)
    # =======================================================================
    def _on_print_status(self, message: str) -> None:
        if self.settings_tab.current_page() == "print":
            self._progress_bar.setValue(1000)
            self._progress_bar.hide()
            self._status_label.setText(message)

    def _set_progress(self, frac: float, message: str) -> None:
        self._progress_bar.setValue(int(max(0.0, min(1.0, frac)) * 1000))
        self._show_status_progress()
        self._status_label.setText(tr(message))
        self._log(message)

    def _show_status_progress(self) -> None:
        in_light = self.settings_tab.current_page() == "light" and self.settings_tab._running
        self._progress_bar.setVisible(0 < self._progress_bar.value() < 1000 and not in_light)

    def _log(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
        text = tr(message)
        if text == message and "\n" in message:      # multi-line reports: line by line
            text = "\n".join(tr(line) for line in message.splitlines())
        self._log_panel.appendPlainText(f"[{stamp}] {text}")

    def restore_window(self) -> None:
        # Qt also moves a saved window back on screen if its monitor is gone.
        geometry = self._settings.value("ui/window_geometry")
        if isinstance(geometry, QByteArray) and self.restoreGeometry(geometry):
            return
        screen = self.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self.resize(min(1680, round(available.width() * 0.96)),
                    min(980, round(available.height() * 0.92)))

    def closeEvent(self, event) -> None:  # noqa: N802 (имя метода задано Qt)
        self.projector_tab.stop_projector()
        if self._job_controller.shutdown() and self.printer.shutdown():
            self._closing = True
            self._scene_timer.stop()
            self.projector_tab.finish_shutdown()
            self.slicer_tab.finish_shutdown()
            if self.isVisible():
                self._settings.setValue("ui/window_geometry", self.saveGeometry())
            event.accept()
        else:
            self._log("Невозможно безопасно закрыть приложение: фоновая задача ещё выполняется.")
            event.ignore()


def main() -> None:
    if "--self-check" in sys.argv:
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(prefix="spinslicer-check-") as directory:
            with isolated_settings(Path(directory) / "settings.ini"):
                _run_gui()
        return
    _run_gui()


def _run_gui() -> None:
    _set_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    # Matches spinslicer.desktop, so the taskbar (Wayland) shows the app icon.
    app.setDesktopFileName("spinslicer")
    app.setWindowIcon(QIcon(APP_WINDOW_ICON_PATH))

    settings = app_settings()
    saved_language = settings.value("language", "ru")
    if isinstance(saved_language, str) and saved_language in LANGUAGES:
        set_language(saved_language)

    dark = str(settings.value("ui/dark", True)).lower() in {"1", "true", "yes"}
    apply_theme(app, dark)

    window = CALSlicerMainWindow()
    if "--self-check" in sys.argv:
        from spinslicer.release_check import check_release

        output = Path(sys.argv[sys.argv.index("--self-check")+1])
        raise SystemExit(check_release(app, window, output))
    window.restore_window()
    window.show()
    window.updates.start_auto()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
