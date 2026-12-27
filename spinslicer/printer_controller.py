"""Glue between the main window and a SpinPrinter.

Settings → Printer: connect (the printer's profile fills the slicer), write the slicer's vial,
projector and calibration back to the printer. Print step: "Print" (upload the .spin, ask the
printer to print it; its screen asks "Print?", then the slicer follows the print and can stop
it) and "To USB stick". The panel (ui_panels.ProcessSettingsPanel) shows it all, the projector
tab (video_tab.ProjectorTab) encodes and packs, and every network call runs in a thread.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict
from typing import Any, Callable, Optional

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, QTimer
from PyQt6.QtWidgets import QInputDialog, QMessageBox, QWidget

from spinslicer import printer_link, removable
from spinslicer.frame_io import load_manifest
from spinslicer.i18n import num, tr
from spinslicer.preferences import app_settings
from spinslicer.printer_workers import CallWorker, DiscoverWorker, ProfileWorker
from spinslicer.projector_canvas import RESOLUTIONS
from spinslicer.spin_format import PrintJob, preview_from_frame, render_preview, spin_name

SETTINGS_ADDRESS = "printer/address"


def load_json(path: str) -> Optional[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def build_job(panel: Any, out_dir: str, name: str, frames: int, width: int, height: int,
              fps: float) -> PrintJob:
    """The print job for the frames in `out_dir` with the panel's current print settings."""
    manifest = load_manifest(out_dir)
    if manifest and (not manifest.complete or manifest.frame_count != frames):
        raise ValueError(tr("Число кадров не совпадает с планом."))
    if panel.run_manifest is not None and manifest != panel.run_manifest:
        raise ValueError(tr("Параметры кадров изменились. Пересчитай свет."))
    slice_parameters = manifest.slice_parameters if manifest else {}
    plan = slice_parameters.get("print_plan")
    if plan is None:  # pre-manifest frame sets
        plan = load_json(os.path.join(out_dir, "print_plan.json")) or {}
    if not isinstance(plan, dict):
        raise ValueError(tr("Параметры кадров изменились. Пересчитай свет."))
    direction = slice_parameters.get("angle_direction", 1)
    if direction not in (1, -1) or isinstance(direction, bool):
        raise ValueError(tr("Параметры кадров изменились. Пересчитай свет."))
    optics = slice_parameters.get("optics") or {}
    canvas = panel.canvas_geometry()
    resin: dict[str, Any] = {
        "alpha_per_mm": float(optics.get("alpha_per_mm", panel.alpha_absorption.value())),
        "n_resin": float(optics.get("n_resin", panel.n_resin.value())),
        "gel_dose_mj_cm3": float(optics.get("gel_dose_mj_cm3", panel.gel_dose.value())),
    }
    resin["id"] = printer_link.resin_id(resin["alpha_per_mm"], resin["n_resin"])  # its correction on the printer
    printer: dict[str, Any] = {
        "vial_diameter_mm": float(slice_parameters.get("diameter_mm", panel.vat_diameter_mm())),
        "vial_wall_mm": float(panel.glass_thickness_mm()),
        "immersion": bool(panel.has_bath()),
        "projector": {
            "width": int(width), "height": int(height),
            "irradiance_mw_cm2": float(optics.get("irradiance_mw_cm2", panel.projector_irradiance.value())),
            "refresh_hz": float(panel.projector_hz.value()),
            "gamma": float(optics.get("projector_gamma", panel.projector_gamma.value())),
            "contrast": float(optics.get("projector_contrast", panel.projector_contrast.value())),
            "vial_width_px": int(slice_parameters.get("output_res", panel.output_res.value_int())),
            "offset_px": [canvas.offset_x, canvas.offset_y],
        },
    }
    if panel.printer_profile_id():
        printer["profile_id"] = panel.printer_profile_id()
    return PrintJob(name=name, frames=frames, fps=fps, width=width, height=height,
                    angle_direction=direction, plan=plan,
                    exposure=float(panel.exposure_factor()), brightness=float(panel.brightness_factor()),
                    resin=resin, printer=printer,
                    offset_px=(canvas.offset_x, canvas.offset_y))


def plan_summary(plan: printer_link.PrinterPlan) -> str:
    """Keep printer time, dose error and any corrections distinct from the slicer's estimate."""
    summary = tr("Принтер рассчитал {turns} об. за {time} с при {rpm} об/мин.").format(
        turns=plan.turns, time=num(plan.time_s, 2), rpm=num(plan.rpm, 2))
    if plan.deviation_pct is not None:
        sign = "+" if plan.deviation_pct > 0.05 else ""
        dev = plan.deviation_pct if abs(plan.deviation_pct) >= 0.05 else 0.0
        summary += " " + tr("Отклонение от заданной дозы {error} %.").format(error=sign + num(dev))
    else:
        summary += " " + tr("Доза не рассчитана. Принтер взял число оборотов из настроек.")
    if abs(plan.exposure_factor - 1) > 0.0001:
        summary += " " + tr("Поправка принтера ×{factor}.").format(factor=num(plan.exposure_factor, 3))
    if not plan.cadence_ok:
        summary += " " + tr("Проектор будет показывать кадры разное время.")
    return summary


def plan_blocker(plan: printer_link.PrinterPlan) -> str:
    if plan.vial_mismatch:
        return tr("На принтере другая ширина колбы. Обнови профиль и пересчитай свет.")
    if plan.other_printer:
        return tr("Файл рассчитан для другого принтера. Проверь подключение и профиль.")
    if plan.max_rpm is not None and plan.rpm > plan.max_rpm + 1e-9:
        return tr("Проектор пропустит кадры. Снизь скорость до {rpm} об/мин или ниже.").format(
            rpm=num(plan.max_rpm, 4))
    if plan.rpm < 1 or plan.rpm > 30:
        return tr("Принтер поддерживает скорость от 1 до 30 об/мин.")
    return ""


def state_text(state: dict[str, Any]) -> tuple[str, str, bool, bool]:
    """What to show for the printer's /api/state: (kind, text, warn, still going)."""
    what, progress, turn, turns, left = printer_link.describe_state(state)
    request = state.get("request")
    msg = str((request.get("error") if isinstance(request, dict) else None) or state.get("msg") or "").strip()
    final = {"cancelled": (tr("Печать отменена на экране принтера."), False),
             "expired": (tr("Принтер не дождался ответа на экране (10 минут)."), True),
             "replaced": (tr("На принтере запустили другую печать."), True),
             "done": (tr("Готово!"), False),
             "stopped": (f"{tr('Печать остановлена.')} {msg}".strip(), True),
             "error": (f"{tr('Ошибка печати:')} {msg}".strip(), True)}
    if what in final:
        text, warn = final[what]
        return what, text, warn, False
    if what == "waiting_confirm":
        return what, tr("Нажми энкодер на принтере."), False, True
    if what == "starting":
        return what, tr("Принтер готовится: разгон, прогрев, пауза до света…"), False, True
    mins, secs = divmod(int(left + 0.99), 60)
    return what, (f"{tr('Печать')}: {int(progress * 100)}% · {tr('оборот')} {turn} {tr('из')} {turns} · "
                  f"{tr('осталось')} {mins}:{secs:02d}"), False, True


class PrinterController(QObject):
    def __init__(self, window: QWidget, panel: Any, projector_tab: Any,
                 out_dir: Callable[[], str], model: Callable[[], Any], log: Callable[[str], None]) -> None:
        super().__init__(window)
        self._window = window
        self._panel = panel
        self._tab = projector_tab
        self._out_dir = out_dir
        self._model = model
        self._log = log
        self._settings = app_settings()
        self._discover: Optional[DiscoverWorker] = None
        self._profile: Optional[ProfileWorker] = None
        self._connection_number = 0
        self._connected: Optional[printer_link.PrinterAddress] = None
        self._printer_settings: dict[str, Any] = {}   # printer_link.profile_settings of the connected one
        self._suggestion: tuple[str, float, float] | None = None  # resin id, previous and proposed gel dose
        self._history: dict[str, Any] = {}
        self._history_number = 0
        self._applying_dose = False
        self._profile_raw: Optional[dict[str, Any]] = None   # its GET /api/printer, as sent
        self._calls: list[CallWorker] = []
        self._printing: Optional[printer_link.PrinterAddress] = None   # the print the slicer follows
        self._preparing: tuple | None = None
        self._request_id = ""
        self._job_seq: int | None = None
        self._waiting = False
        self._closing = False
        self._polling = False
        self._poll = QTimer(self)
        self._poll.setInterval(1000)
        self._poll.timeout.connect(self._poll_state)
        projector_tab.job_provider = self._job
        projector_tab.spin_extras = self._extras
        projector_tab.spinFailed.connect(self._on_spin_failed)
        panel.printer_box.currentIndexChanged.connect(self._on_printer_chosen)
        for field in (panel.gel_dose, panel.n_resin, panel.alpha_absorption):
            field.valueChanged.connect(self._update_suggestion)
        panel.exposureChanged.connect(self._update_suggestion)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)
        stored = str(self._settings.value(SETTINGS_ADDRESS, "") or "")
        if stored:
            try:
                panel.set_printers([], keep=printer_link.parse_address(stored))
                QTimer.singleShot(0, self._connect_stored)   # the printer from last time
            except printer_link.PrinterError:
                pass

    def shutdown(self) -> bool:
        """Before the app goes: let the printer requests in flight finish (a QThread destroyed
        while running takes the whole process down). Each gives up after its own timeout."""
        self._poll.stop()
        self._closing = True
        for worker in [*self.findChildren(ProfileWorker), self._discover, *self._calls]:
            if worker is not None and not sip.isdeleted(worker) and worker.isRunning():
                if not worker.wait(12000):
                    self._closing = False
                    if self._printing is not None:
                        self._poll.start()
                    return False
        return True

    # ------------------------------------------------------------------ job
    def _name(self) -> str:
        manifest = self._panel.run_manifest
        if manifest:
            if manifest.slice_parameters.get("model_type") == "calibration_ladder":
                return "calibration_ladder"
            if manifest.source_name:
                return os.path.splitext(os.path.basename(manifest.source_name))[0]
        node = self._model()
        source = getattr(node, "source_path", "") if node is not None else ""
        return os.path.splitext(os.path.basename(source))[0] if source else "print"

    def _job(self, frames: int, width: int, height: int, fps: float) -> Optional[PrintJob]:
        out_dir = self._out_dir()
        if not out_dir:
            return None
        return build_job(self._panel, out_dir, self._name(), frames, width, height, fps)

    def _extras(self) -> tuple[Optional[bytes], Optional[dict[str, Any]]]:
        manifest = self._panel.run_manifest
        settings = asdict(manifest) if manifest is not None else None
        preview: Optional[bytes] = None
        try:
            if manifest and manifest.slice_parameters.get("model_type") == "calibration_ladder":
                from spinslicer.calibration import Ladder
                mesh = Ladder().mesh()
            else:
                node = self._model()
                mesh = node.get_transformed_mesh() if node is not None else None
            if mesh is not None:
                preview = render_preview(mesh.vertices, mesh.faces)
        except Exception:  # noqa: BLE001 - the preview is optional
            preview = None
        if preview is None:
            frame = self._tab.composed_frame(0)
            if frame is not None:
                preview = preview_from_frame(frame)
        return preview, settings

    # ------------------------------------------------------------------ actions
    def handle(self, action: str) -> bool:
        actions: dict[str, Callable[[], Any]] = {
            "spin_export": lambda: self._tab.export_spin(), "spin_print": self.print_now,
            "spin_stick": self.to_stick, "spin_stop": self.stop, "printer_find": self.find,
            "printer_manual": self.ask_address, "printer_connect": lambda: self.connect_printer(),
            "printer_refresh": lambda: self.connect_printer(self._connected),
            "printer_disconnect": self.disconnect_printer,
            "printer_write": self.write_to_printer,
            "printer_apply_dose": self.apply_dose,
        }
        if action not in actions:
            return False
        actions[action]()
        return True

    def _call(self, fn: Callable[..., Any], *args: Any, done: Callable[[Any], Any],
              failed: Callable[[str], Any]) -> None:
        worker = CallWorker(fn, *args, parent=self)

        def alive(callback: Callable[[Any], Any]) -> Callable[[Any], None]:
            # the window may be gone by the time the printer answers (closed mid-request)
            return lambda value: None if sip.isdeleted(self) or self._closing else callback(value)
        worker.done.connect(alive(done))
        worker.failed.connect(alive(failed))
        worker.finished.connect(lambda: self._calls.remove(worker) if worker in self._calls else None)
        worker.finished.connect(worker.deleteLater)
        self._calls.append(worker)
        worker.start()

    def _not_connected(self) -> None:
        QMessageBox.information(self._window, tr("Принтер не подключён"),
                                tr("Подключи принтер: Настройки → Принтер → «Подключить»."))

    # ------------------------------------------------------------------ print
    def print_now(self) -> None:
        """Upload the .spin and ask the printer to print it (its screen asks first)."""
        printer = self._connected
        if printer is None:
            self._not_connected()
            return
        if self._printing is not None:
            QMessageBox.information(self._window, tr("Внимание"), tr("Принтер уже печатает отправленную деталь."))
            return
        if not printer_link.can_confirm(self._profile_raw):
            # an older SpinPi would start the motor and the light at once, while the slicer says
            # "confirm on the printer's screen": nobody would check that the vial is in place
            QMessageBox.warning(
                self._window, tr("Обнови принтер"),
                tr("Программа этого принтера не спрашивает «Печатать?» на его экране и начала бы печать "
                   "сразу. Обнови SpinPrinter (на Raspberry Pi ещё раз команду установки) или "
                   "печатай с флешки."))
            return
        if self._preparing is not None or self._closing:
            return
        self._preparing = (printer, self._connection_number, self._panel.print_signature())
        self._panel.set_print_pending(True)
        self._panel.set_print_status(tr("Проверяю принтер…"))
        self._call(printer_link.get_state, printer,
                   done=lambda state: self._send_if_free(printer, state),
                   failed=lambda msg: self._end_send(f"{tr('Нет связи с принтером:')} {msg}"))

    def _end_send(self, message: str = "", *, warn: bool = True) -> None:
        self._preparing = None
        self._panel.set_print_pending(False)
        self._panel.set_print_status(message, warn=bool(message) and warn)

    def _still_current(self) -> bool:
        if self._closing or self._preparing is None:
            return False
        if self._preparing != (self._connected, self._connection_number, self._panel.print_signature()):
            self._end_send(tr("Принтер, модель или настройки изменились. Проверь их и отправь файл снова."))
            return False
        return True

    def _can_send(self, state: dict) -> bool:
        if not self._still_current():
            return False
        settings = state.get("settings")
        actual = settings.get("printer_id") if isinstance(settings, dict) else None
        expected = self._printer_settings.get("profile_id")
        if actual and expected and actual != expected:
            self._end_send(tr("Файл рассчитан для другого принтера. Проверь подключение и профиль."))
            return False
        if isinstance(settings, dict):
            changed = printer_link.changed_profile_fields(self._printer_settings, settings)
            if changed:
                self._panel.require_profile_refresh()
                if "vial_width_px" in changed:
                    self._end_send(tr("На принтере другая ширина колбы. Обнови профиль и пересчитай свет."))
                else:
                    labels = ", ".join(tr(printer_link.PROFILE_FIELDS[key][0]) for key in changed)
                    self._end_send(tr("Проверь настройки принтера ({fields}). Обнови профиль.").format(fields=labels))
                return False
        if "version" in state and not printer_link.can_confirm({"software": {"spinpi": state["version"]}}):
            self._end_send(tr("Обнови принтер"))
            return False
        if printer_link.is_busy(state):
            self._end_send(tr("Принтер печатает или ждёт подтверждения. Проверь его экран."))
            return False
        if state.get("esp") is False:
            self._end_send(tr(printer_link.ERROR_CODES["no_screen"]))
            return False
        if state.get("hdmi") is False:
            self._end_send(tr(printer_link.ERROR_CODES["no_hdmi"]))
            return False
        return True

    def _send_if_free(self, printer: printer_link.PrinterAddress, state: dict) -> None:
        if not self._can_send(state):
            return
        if not self._panel.output_dir() or self._panel.frame_clipped():
            self._end_send(tr("Сначала рассчитай свет."))
            return
        seen = self._printer_settings
        size = (seen.get("projector_width"), seen.get("projector_height"))
        if all(size) and size != self._panel.screen_size():
            self._panel.require_profile_refresh()
            self._end_send(tr("Размер видео не совпадает с разрешением проектора. Обнови профиль принтера."))
            return
        if seen.get("vial_width_px") and seen["vial_width_px"] != self._panel.output_res.value_int():
            self._panel.require_profile_refresh()
            self._end_send(tr("На принтере другая ширина колбы. Обнови профиль и пересчитай свет."))
            return
        self._panel.set_print_status(tr("Готовлю файл и отправляю на принтер…"))
        self._log(f"{tr('Отправка на принтер')} {printer.label}…")
        if not self._tab.export_spin(printer, on_uploaded=lambda _label, answer: self._after_upload(printer, answer)):
            self._end_send()

    def _after_upload(self, printer: printer_link.PrinterAddress, answer: object) -> None:
        if not self._still_current():
            return
        name = answer.get("name", "") if isinstance(answer, dict) else ""
        if not isinstance(name, str) or not name:
            self._end_send(tr("Принтер не назвал загруженный файл."))
            return
        self._log(f"{tr('Отправлено на принтер')} {printer.label}: {name}")
        self._panel.set_print_status(tr("Проверяю план печати…"))
        self._call(printer_link.get_plan, printer, name,
                   done=lambda plan: self._review_plan(printer, name, plan),
                   failed=lambda msg: self._end_send(f"{tr('План печати недоступен.')} {msg}"))

    def _review_plan(self, printer: printer_link.PrinterAddress, name: str, plan: printer_link.PrinterPlan) -> None:
        if not self._still_current():
            return
        summary = plan_summary(plan)
        self._log(summary)
        self._panel.set_printer_plan(summary)
        blocked = plan_blocker(plan)
        if blocked:
            if plan.vial_mismatch:
                self._panel.require_profile_refresh()
            self._end_send(blocked)
            return
        if plan.needs_review:
            warning = ""
            if plan.deviation_pct is not None:
                warning = tr("Отклонение больше допуска ±{limit} %.").format(limit=num(plan.tolerance_pct or 0))
            question = "\n\n".join(filter(None, (summary, warning, tr("Запросить подтверждение на принтере?"))))
            if QMessageBox.question(self._window, tr("Проверь экспозицию"), question,
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                self._end_send(tr("Файл загружен. Печать не запрошена."), warn=False)
                return
        if not self._still_current():
            return
        # The printer could have accepted another client while we encoded the video.
        def submit(state: dict) -> None:
            if self._can_send(state):
                self._call(printer_link.start_print, printer, name,
                           done=lambda request: self._start_following(printer, request),
                           failed=lambda msg: self._end_send(f"{tr('Принтер не принял печать:')} {msg}"))
        self._call(printer_link.get_state, printer, done=submit,
                   failed=lambda msg: self._end_send(f"{tr('Нет связи с принтером:')} {msg}"))

    def _start_following(self, printer: printer_link.PrinterAddress, request: dict) -> None:
        self._printing = printer
        self._request_id = request["id"]
        self._job_seq = request.get("job_seq")
        self._waiting = request["state"] == "waiting_confirm"
        self._panel.set_print_progress(*printer_link.print_stage({"request": request}))
        self._end_send()
        self._poll.start()

    def _poll_state(self) -> None:
        printer = self._printing
        if printer is None or self._polling:
            return
        self._polling = True

        def done(state: Any) -> None:
            self._polling = False
            if printer == self._printing:
                self._show_state(state if isinstance(state, dict) else {})

        def failed(msg: str) -> None:
            self._polling = False
            if printer == self._printing:
                self._panel.set_print_status(f"{tr('Нет связи с принтером:')} {msg}", warn=True, stoppable=True)
        self._call(printer_link.get_state, printer, done=done, failed=failed)

    def _show_state(self, state: dict[str, Any]) -> None:
        request = state.get("request") or {}
        # A second client can replace the last request on SpinPi. Do not follow
        # that client's job or offer to stop it or rate its result.
        if self._request_id and (
            request.get("id") != self._request_id
            or (self._job_seq is not None and request.get("job_seq") != self._job_seq)
            or (request.get("state") == "started" and (state.get("job") or {}).get("id", self._request_id)
                != self._request_id)
        ):
            state = {"request": {"state": "replaced"}}
        elif request.get("job_seq") is not None:
            self._job_seq = request["job_seq"]
        what, text, warn, going = state_text(state)
        self._waiting = what == "waiting_confirm"
        printer = self._printing
        if not going:
            self._poll.stop()
            self._printing = None
            self._log(text)
        if hasattr(self._panel, "set_print_progress"):
            stage, progress, detail = printer_link.print_stage(state) if going else ("", None, "")
            self._panel.set_print_progress(stage, progress, detail)
            self._panel.set_print_status("" if going else text, warn=warn and not going, stoppable=False)
        else:
            self._panel.set_print_status(text, warn=warn, stoppable=going and what != "waiting_confirm")
        history = state.get("history")
        latest = history[-1] if isinstance(history, list) and history and isinstance(history[-1], dict) else {}
        if (what == "done" and printer is not None and not latest.get("result")
                and latest.get("id") == self._request_id and latest.get("n") is not None):
            self._history_number = latest["n"]
            self._ask_result(printer)

    def _ask_result(self, printer: printer_link.PrinterAddress) -> None:
        """The print is done: how did it come out? The answer goes to the printer like one given on its
        screen (it moves the exposure correction for the next print)."""
        box = QMessageBox(self._window)
        box.setWindowTitle(tr("Готово!"))
        box.setText(tr("Как получилась деталь?"))
        buttons: dict[object, str] = {}
        for key, label in (("under", "Недосвет"), ("ok", "Норма"), ("over", "Пересвет")):
            buttons[box.addButton(tr(label), QMessageBox.ButtonRole.AcceptRole)] = key
        box.addButton(tr("Не знаю, пропустить"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        result = buttons.get(box.clickedButton())
        if result is None:
            return
        def sent(answer: dict) -> None:
            factor = answer.get("factor_pct")
            suffix = f" · {tr('поправка')} {factor:+.0f} %" if isinstance(factor, (float, int)) else ""
            self._log(f"{tr('Ответ отправлен на принтер')}: {tr(result)}{suffix}")
            if printer == self._connected:
                self.load_suggestion()

        self._call(printer_link.rate_print, printer, result, self._request_id, self._history_number,
                   done=sent, failed=lambda msg: self._log(f"{tr('Ответ не отправлен:')} {tr(msg)}"))

    def stop(self) -> None:
        printer = self._printing
        if printer is None:
            return
        waiting = self._waiting
        title = tr("Отменить заявку?") if waiting else tr("Остановить печать?")
        body = (tr("Запрос исчезнет с экрана принтера.") if waiting
                else tr("Свет погаснет, деталь останется недосвеченной."))
        if QMessageBox.question(self._window, title, body) != QMessageBox.StandardButton.Yes:
            return
        if printer != self._printing or waiting != self._waiting:
            return
        def checked(state: dict) -> None:
            if self._printing != printer:
                return
            self._show_state(state)
            if self._printing != printer or waiting != self._waiting:
                return
            self._call(printer_link.cancel_request if waiting else printer_link.stop_print,
                       printer, done=lambda _r: self._poll_state(), failed=failed)

        def failed(message: str) -> None:
            if waiting:
                message += "\n" + tr("Отмени заявку на экране принтера.")
            QMessageBox.warning(self._window, tr("Не удалось остановить"), message)
        self._call(printer_link.get_state, printer, done=checked, failed=failed)

    def _on_spin_failed(self, msg: str) -> None:
        if self._preparing is not None:
            self._end_send(tr("Файл не отправлен.") if msg else "")
            return
        if self._printing is None:
            self._panel.set_print_status(tr("Файл не отправлен.") if msg else "", warn=bool(msg))

    # ------------------------------------------------------------------ USB stick
    def to_stick(self) -> None:
        """Write the .spin onto a USB stick; no stick: the usual "Save as"."""
        sticks = removable.find_sticks()
        if not sticks:
            QMessageBox.information(self._window, tr("Флешка не найдена"),
                                    tr("Вставь флешку в компьютер. Пока сохраню файл туда, куда скажешь."))
            self._tab.export_spin()
            return
        stick = sticks[0]
        if len(sticks) > 1:
            labels = [s.label for s in sticks]
            choice, ok = QInputDialog.getItem(self._window, tr("На какую флешку?"), tr("Флешка"), labels, 0, False)
            if not ok:
                return
            stick = sticks[labels.index(choice)]
        path = os.path.join(stick.path, spin_name(self._name()))
        if os.path.exists(path) and QMessageBox.question(
                self._window, tr("Файл уже есть"),
                f"{tr('На флешке уже есть')} {os.path.basename(path)}. {tr('Заменить?')}") != QMessageBox.StandardButton.Yes:
            return
        if self._tab.export_spin(path=path, on_saved=lambda saved: self._offer_eject(stick, saved)):
            self._panel.set_print_status(f"{tr('Записываю на флешку')} {stick.label}…")

    def _offer_eject(self, stick: removable.Stick, path: str) -> None:
        self._panel.set_print_status(f"{tr('Записано на флешку')} {stick.label}: {os.path.basename(path)}")
        self._log(f".spin: {path}")
        answer = QMessageBox.question(self._window, tr("Готово"),
                                      f"{tr('Файл записан на флешку')} {stick.label}.\n"
                                      f"{tr('Извлечь флешку? Потом вставь её в Raspberry Pi принтера.')}")
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._call(removable.eject, stick,
                   done=lambda ok: self._panel.set_print_status(
                       tr("Флешку можно вынимать.") if ok else tr("Не удалось извлечь: извлеки её сами."),
                       warn=not ok),
                   failed=lambda msg: self._panel.set_print_status(msg, warn=True))

    # ------------------------------------------------------------------ finding and connecting
    def find(self) -> None:
        if self._discover is not None and self._discover.isRunning():
            return
        if not printer_link.zeroconf_available():
            self._log(tr("Поиск по mDNS недоступен (pip install zeroconf): проверяю spinslicer.local и spinprinter.local."))
        else:
            self._log(tr("Ищу принтеры в сети…"))
        self._discover = DiscoverWorker(parent=self)
        self._discover.found.connect(self._on_found)
        self._discover.start()

    def _on_found(self, printers: list) -> None:
        if self._closing:
            return
        self._panel.set_printers(printers)
        if printers:
            self._log(f"{tr('Найдено принтеров:')} {len(printers)}")
            if self._panel.selected_printer() is None:
                self._panel.printer_box.setCurrentIndex(1)
        else:
            self._log(tr("Принтер в сети не найден. Введи его адрес."))

    def ask_address(self) -> Optional[printer_link.PrinterAddress]:
        current = self._panel.selected_printer()
        default = current.endpoint if current is not None else str(
            self._settings.value(SETTINGS_ADDRESS, "") or printer_link.DEFAULT_HOST)
        text, ok = QInputDialog.getText(self._window, tr("Адрес принтера"),
                                        tr("IP-адрес или имя принтера, например spinprinter.local"),
                                        text=default)
        if not ok or not text.strip():
            return None
        try:
            address = printer_link.parse_address(text)
        except printer_link.PrinterError as exc:
            QMessageBox.warning(self._window, tr("Адрес принтера"), str(exc))
            return None
        self._panel.set_printers([self._panel.printer_box.itemData(i)
                                  for i in range(1, self._panel.printer_box.count())], keep=address)
        self.connect_printer()
        return address

    def _on_printer_chosen(self, _index: int = 0) -> None:
        if self._panel.selected_printer() is None:
            self.disconnect_printer()
            return
        self.connect_printer()

    def _connect_stored(self) -> None:
        if not self._closing and not self._connection_number and self._panel.selected_printer() is not None:
            self.connect_printer()

    def _clear_connection(self) -> None:
        self._connection_number += 1
        self._profile = None
        self._connected = None
        self._profile_raw = None
        self._printer_settings = {}
        self._history = {}
        self._applying_dose = False
        self._suggestion = None
        self._panel.set_dose_suggestion(0, None, 0)

    def connect_printer(self, printer: Optional[printer_link.PrinterAddress] = None) -> None:
        """Talk to the chosen printer (or `printer`) and take its profile into the slicer."""
        printer = printer or self._panel.selected_printer()
        if printer is None:
            self.ask_address()          # chooses one, and connects to it
            return
        if self._closing:
            return
        self._clear_connection()
        self._settings.setValue(SETTINGS_ADDRESS, printer.endpoint)
        self._panel.set_printer_connected(False, f"{tr('Подключаюсь к')} {printer.label}…", state="busy")
        self._profile = ProfileWorker(printer, parent=self)
        self._profile.loaded.connect(self._on_profile)
        self._profile.failed.connect(self._on_profile_failed)
        self._profile.finished.connect(self._profile.deleteLater)
        self._profile.start()

    def disconnect_printer(self) -> None:
        """Forget the connection: the printer stays chosen, but it is not talked to until Connect."""
        self._clear_connection()
        self._settings.setValue(SETTINGS_ADDRESS, "")     # not reconnected on the next start
        self._panel.set_printer_connected(False, tr("Принтер не подключён"), state="off")
        self._log(tr("Принтер отключён."))

    def _on_profile_failed(self, address: printer_link.PrinterAddress, msg: str) -> None:
        if self._closing or (self.sender() is not None and self.sender() is not self._profile):
            return
        self._log(f"{tr('Принтер недоступен:')} {msg}")
        self._panel.set_printer_connected(False, f"{tr('Не подключён:')} {address.label} {tr('не отвечает')}",
                                          state="error")

    def _on_profile(self, address: printer_link.PrinterAddress, profile: Optional[dict]) -> None:
        if self._closing or (self.sender() is not None and self.sender() is not self._profile):
            return
        self._connected = address
        self._profile_raw = profile if isinstance(profile, dict) else None
        if profile is None:
            self._printer_settings = {}
            self._panel.set_printer_connected(True, f"{tr('Подключён:')} {address.label}")
            self._log(f"{address.label}: {tr('принтер не отдаёт профиль, настройки остаются как есть.')}")
            return
        settings = printer_link.profile_settings(profile)
        self._printer_settings = settings
        changed = self._panel.apply_printer_profile(settings)
        software: dict[str, Any] = profile.get("software") or {} if isinstance(profile.get("software"), dict) else {}
        status = f"{tr('Подключён:')} {settings.get('name') or address.label}"
        if software.get("spinpi"):
            status += f" · SpinPi {software['spinpi']}"
        status += f" · {tr('из принтера:')} " + (", ".join(tr(c) for c in changed) if changed else tr("ничего нового"))
        self._panel.set_printer_connected(True, status)
        size = (settings.get("projector_width"), settings.get("projector_height"))
        if None not in size and size not in RESOLUTIONS:
            self._log(f"{tr('Разрешения проектора нет в списке:')} {size[0]}×{size[1]}")
        self.load_suggestion()
        name = settings.get("name") or address.label
        if changed:
            self._log(f"{tr('Профиль принтера')} {name}: " + ", ".join(tr(c) for c in changed))
        else:
            self._log(f"{tr('Профиль принтера')} {name}: {tr('ничего не изменилось')}")

    # ------------------------------------------------------------------ the resin's dose, from the answers
    def _resin_now(self) -> tuple[str, float]:
        p = self._panel
        return (printer_link.resin_id(p.alpha_absorption.value(), p.n_resin.value()), float(p.gel_dose.value()))

    def load_suggestion(self) -> None:
        printer, connection = self._connected, self._connection_number
        if printer is None:
            return

        def got(history: dict) -> None:
            if self._connection_number != connection:
                return
            pid = self._printer_settings.get("profile_id")
            if pid and history.get("printer_id") not in (None, pid):
                return
            self._history = history
            self._update_suggestion()

        self._call(printer_link.get_history, printer, done=got, failed=lambda _m: None)

    def _update_suggestion(self) -> None:
        rid, gel = self._resin_now()
        self._suggestion = None
        if not self._applying_dose and self._history and self._panel.exposure_factor() == 1.0:
            found = printer_link.dose_suggestion(self._history, rid, gel)
            if found:
                dose = round(found[0], 1)
                if 0 < dose <= 5000 and abs(dose - gel) > 0.01 * gel:
                    self._suggestion = (rid, gel, dose)
                    self._panel.set_dose_suggestion(gel, dose, found[1])
                    return
        self._panel.set_dose_suggestion(gel, None, 0)

    def apply_dose(self) -> None:
        """Only change the local dose after the printer has reset its resin correction."""
        printer, sug, connection = self._connected, self._suggestion, self._connection_number
        if printer is None or not sug or self._applying_dose:
            return
        rid, previous, dose = sug
        if self._resin_now() != (rid, previous) or self._panel.exposure_factor() != 1.0:
            self._update_suggestion()
            return
        self._applying_dose = True
        self._update_suggestion()

        def reset(_reply: dict) -> None:
            if connection == self._connection_number:
                self._applying_dose = False
                if self._resin_now() == (rid, previous) and self._panel.exposure_factor() == 1.0:
                    self._panel.gel_dose.setValue(dose)
                    self._log(f"{tr('Доза геля')}: {num(dose)} · {tr('поправка смолы на принтере сброшена')}")
                    return
            self._log(tr("Поправка сброшена. Настройки изменились, поэтому доза осталась прежней."))

        def failed(message: str) -> None:
            if connection == self._connection_number:
                self._applying_dose = False
                self._update_suggestion()
            self._log(f"{tr('Поправка на принтере не сброшена:')} {message}")

        self._call(printer_link.reset_resin_factor, printer, rid, done=reset, failed=failed)

    def write_to_printer(self) -> None:
        """Store the slicer's vial, projector and calibration on the printer, after showing what changes."""
        printer = self._connected
        if printer is None:
            self._not_connected()
            return
        diff = printer_link.profile_diff(self._printer_settings, self._panel.printer_values())
        if not diff:
            QMessageBox.information(self._window, tr("Записать в принтер"), tr("В принтере уже те же настройки."))
            return

        def fmt(value: Any) -> str:
            return "—" if value is None else (f"{value:g}" if isinstance(value, float) else str(value))
        lines = "\n".join(f"{tr(label)}: {fmt(theirs)} → {fmt(mine)}" for _key, label, theirs, mine in diff)
        if QMessageBox.question(self._window, tr("Записать в принтер"),
                                f"{tr('В принтере изменится:')}\n\n{lines}") != QMessageBox.StandardButton.Yes:
            return
        values = {key: mine for key, _label, _theirs, mine in diff}

        def written(_result: Any) -> None:
            self._log(tr("Настройки записаны в принтер."))
            if self._connected == printer and self._connection_number == connection:
                self.connect_printer(printer)
        connection = self._connection_number
        self._call(printer_link.write_profile, printer, values, done=written,
                   failed=lambda msg: QMessageBox.warning(self._window, tr("Не удалось записать в принтер"), msg))
