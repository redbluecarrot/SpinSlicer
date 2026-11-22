"""Exposure calibration dialog: make the ladder print, then read the result back."""
from __future__ import annotations

import json
import math
import os
from typing import Callable, Optional

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from spinslicer.calibration import PILLARS, Ladder, gel_dose_factor
from spinslicer.i18n import tr

SETTINGS_KEY = "calibration/last_plan"


class CalibrationDialog(QDialog):
    """Two steps: generate the exposure ladder, then enter which pillars cured."""

    def __init__(self, settings: QSettings, generate: Callable[[], None],
                 gel_dose: Callable[[], float], set_gel_dose: Callable[[float], None],
                 parent: Optional[QWidget] = None, *,
                 exposure_profile: Optional[Callable[[], str]] = None):
        super().__init__(parent)
        self.setWindowTitle(tr("Калибровка экспозиции"))
        self._settings = settings
        self._exposure_profile = exposure_profile
        self._gel_dose = gel_dose
        self._set_gel_dose = set_gel_dose
        heights = Ladder().heights()
        root = QVBoxLayout(self)

        intro = QLabel(tr(
            "Сгенерируйте шкалу и напечатайте её на полной яркости целыми оборотами. "
            "Если плана времени ещё нет, задайте обороты вручную. Запишите время от включения "
            "проекций до их выключения. После промывки выберите самый короткий уцелевший столбик."
        ))
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.generate_btn = QPushButton(tr("Сгенерировать калибровку"))
        self._generate = generate
        self.generate_btn.clicked.connect(self._on_generate)
        root.addWidget(self.generate_btn)

        row = QHBoxLayout()
        row.addWidget(QLabel(tr("Самый короткий затвердевший столбик:")))
        self.result_choice = QComboBox()
        for i in range(PILLARS):
            self.result_choice.addItem(f"{i + 1}  ({heights[i]:.0f} {tr('мм')})", i + 1)
        self.result_choice.addItem(tr("Ни один не затвердел"), 0)
        self.result_choice.setCurrentIndex(PILLARS // 2)
        row.addWidget(self.result_choice, 1)
        root.addLayout(row)

        self._plan = self._load_plan()
        self.seconds = QDoubleSpinBox()
        self.seconds.setDecimals(2)
        self.seconds.setRange(0, 86400)
        self.seconds.setSpecialValueText(tr("не введено"))
        if self._plan and self._plan.get("exposure_profile"):
            root.addWidget(QLabel(tr("Фактическое время засветки шкалы, с")))
            root.addWidget(self.seconds)
            self.result_choice.setCurrentIndex(-1)
        self.apply_btn = QPushButton(tr("Применить"))
        self.apply_btn.clicked.connect(self._apply)
        root.addWidget(self.apply_btn)
        self.apply_btn.setEnabled(self._plan is not None)
        if self._plan is None:
            self.apply_btn.setToolTip(tr("Сначала сгенерируй калибровку."))

    def _on_generate(self) -> None:
        self._generate()
        self.accept()

    def _load_plan(self) -> Optional[dict]:
        path = self._settings.value(SETTINGS_KEY, "")
        if not isinstance(path, str) or not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                plan = json.load(handle)
                ladder = plan.get("calibration")
                if isinstance(ladder, dict):
                    return dict(ladder, dose_rate=plan.get("threshold_dose_rate_mj_cm3_s"))
                return None
        except (OSError, ValueError):
            return None

    def factor(self) -> float:
        assert self._plan is not None
        choice = int(self.result_choice.currentData())
        return gel_dose_factor(self._plan, choice if choice > 0 else None)

    def _apply(self) -> None:
        if self._plan is None:
            return
        if self.result_choice.currentData() is None:
            QMessageBox.warning(self, tr("Калибровка экспозиции"), tr("Выберите результат промытой шкалы."))
            return
        f = self.factor()
        profile = self._plan.get("exposure_profile")
        if profile:
            title = tr("Калибровка экспозиции")
            if self._exposure_profile is None or profile != self._exposure_profile():
                QMessageBox.warning(self, title, tr("Настройки отличаются от шкалы. Сгенерируйте новую шкалу."))
                return
            rate = self._plan.get("dose_rate")
            if not rate:
                QMessageBox.warning(self, title, tr("Задайте облучённость и поглощение, затем пересчитайте шкалу."))
                return
            if self.seconds.value() <= 0:
                QMessageBox.warning(self, title, tr("Введите измеренное время засветки."))
                return
            choice = self.result_choice.currentData()
            if choice in (0, 1):
                self._settings.remove("calibration/dose/" + profile)
                msg = ("Все столбики затвердели. Повторите пробу с меньшей выдержкой." if choice == 1 else
                       "Ни один столбик не затвердел. Повторите пробу с большей выдержкой.")
                QMessageBox.information(self, title, tr(msg))
                return
            dose = round(rate * self.seconds.value() * f, 1)
            if not math.isfinite(dose) or not 0 < dose <= 5000:
                QMessageBox.warning(self, title, tr("Полученная доза вне диапазона настройки. Проверьте время и единицы."))
                return
            self._settings.setValue("calibration/dose/" + profile, str(dose))
            self._set_gel_dose(dose)
            QMessageBox.information(self, title, tr("Доза геля сохранена: {dose} мДж/см³. Рассчитайте свет для детали.").format(dose=dose))
            self.accept()
            return
        old = float(self._gel_dose())
        if old > 0:
            self._set_gel_dose(old * f)
            text = tr("Доза гелеобразования: {old:.1f} → {new:.1f} мДж/см³. Время печати изменится в {f:.2f} раза.")
            text = text.format(old=old, new=old * f, f=f)
        else:
            text = tr("Доза гелеобразования не задана: умножь время печати на {f:.2f}.").format(f=f)
        QMessageBox.information(self, tr("Калибровка экспозиции"), text)
        self.accept()
