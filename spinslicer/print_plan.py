"""Turn a relative dose plan into an exposure plan for a real print.

FastCAL dose D (Cartesian-pixel units, see optics.fastcal.VialDosePlanner)
relates to absorbed optical energy per volume as

    E [mJ/cm^3] = 1000 * alpha[1/mm] * I0[mW/mm^2] * t[s] * (w_det / h^2)[1/mm] * D[mm]

where I0 is the full-white irradiance at the vial axis, t the accumulated
display time of each frame (all turns together), w_det the width of one
detector bin at the axis plane and h the voxel pitch. Every attenuated
photon is assumed to be absorbed by the photoinitiator (scattering ignored).

Given the resin's gel (critical) dose Dc, the printed boundary sits where
E = Dc. Without a virtual print the plan puts Dc at the centre of the process
window: the dose gap between the dimmest in-part voxel and the brightest
out-of-part voxel. With one (virtual_print.py) the exposure is the one whose
cured part matches the model best, and the tolerance is the exposure range
that keeps the part's size within half a voxel.
"""
from __future__ import annotations

import math
from typing import Any, Optional

MISSING_EXPOSURE_WARNING = (
    "Время печати не рассчитано: задай поглощение смолы (затухание), "
    "облучённость проектора и дозу гелеобразования смолы."
)
TURNS_WARNING = "По расчёту меньше трёх оборотов. Ошибки синхронизации могут стать заметнее."
BLACK_WARNING = "По оценке, один только чёрный фон даёт больше 20 % пороговой дозы."
EXPOSURE_WARNING = "Выбранная экспозиция выходит за расчётный допуск. Проверь карту дозы."


def validate_print_plan(plan: dict[str, Any]) -> None:
    """Check optional fields used by the print screen and exporters before showing a run."""
    def numeric(data: dict[str, Any], key: str, *, signed: bool = False) -> None:
        if key not in data:
            return
        value = data[key]
        # A freshly calculated plan may contain JSON-compatible NumPy float64 values.
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                or (not signed and value < 0)):
            raise ValueError(f"Invalid print plan field: {key}")

    if not isinstance(plan, dict):
        raise ValueError("Invalid print plan")
    for key in ("frame_exposure_total_s", "exposure_tolerance_pct", "print_time_s",
                "print_time_min_s", "print_time_max_s", "black_level_dose_pct_of_threshold"):
        numeric(plan, key)
    if plan.get("frame_exposure_total_s") == 0:
        raise ValueError("Invalid frame exposure")
    if plan.get("print_time_min_s", 0) > plan.get("print_time_max_s", math.inf):
        raise ValueError("Reversed exposure interval")
    warnings = plan.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
        raise ValueError("Invalid print warnings")
    virtual = plan.get("virtual_print", {})
    if not isinstance(virtual, dict):
        raise ValueError("Invalid virtual print")
    numeric(virtual, "iou")
    if virtual.get("iou", 0) > 1:
        raise ValueError("Invalid virtual print overlap")
    for sample in ("best", "minus5", "plus5"):
        result = virtual.get(sample, {})
        if not isinstance(result, dict):
            raise ValueError(f"Invalid virtual print: {sample}")
        numeric(result, "missing_pct")
        numeric(result, "extra_pct")
        numeric(result, "offset_mm", signed=True)


def playback_warnings(plan: dict[str, Any], fps: float, exposure: float, brightness: float) -> list[str]:
    """Warnings for the selected playback values. Keep the original run unchanged."""
    warnings = [str(w) for w in plan.get("warnings", [])]
    per_frame = plan.get("frame_exposure_total_s")
    if not per_frame:
        return warnings
    scale = exposure / brightness
    warnings = [w for w in warnings if w not in (TURNS_WARNING, BLACK_WARNING, EXPOSURE_WARNING)]
    if float(per_frame) * fps * scale < 3:
        warnings.append(TURNS_WARNING)
    if float(plan.get("black_level_dose_pct_of_threshold", 0)) * scale > 20:
        warnings.append(BLACK_WARNING)
    # The simulated interval can be asymmetric. The tolerance displayed in
    # the summary is only its narrower half.
    if all(key in plan for key in ("print_time_s", "print_time_min_s", "print_time_max_s")):
        adjusted = float(plan["print_time_s"]) * exposure
        if not float(plan["print_time_min_s"]) - 1e-8 <= adjusted <= float(plan["print_time_max_s"]) + 1e-8:
            warnings.append(EXPOSURE_WARNING)
    return warnings


def compute_print_plan(stats: dict[str, float], *, alpha_per_mm: float, irradiance_mw_cm2: float,
                       gel_dose_mj_cm3: float, detector_bin_mm: float, voxel_pitch_mm: float,
                       frame_rate_hz: float, num_frames: int, coverage_radius_mm: float,
                       part_radius_mm: float, part_fraction_outside: float,
                       projector_contrast: float,
                       exposure: dict[str, Any] | None = None) -> dict[str, Any]:
    threshold = float(stats["threshold"])
    window = float(stats["window"])
    low, high = 1.0 - max(window, 0.0), 1.0 + max(window, 0.0)
    tolerance = max(0.0, 100.0 * window)
    if exposure is not None:
        # Exposure factor e on the window-centre dose: gel threshold at dose threshold / e.
        e = float(exposure["best_exposure"])
        threshold /= e
        low, high = float(exposure["exposure_low"]) / e, float(exposure["exposure_high"]) / e
        tolerance = float(exposure["tolerance_pct"])
    plan: dict[str, Any] = {
        "relative_threshold_dose": threshold,
        "process_window": window,
        "exposure_tolerance_pct": tolerance,
        "misprinted_volume_pct": 100.0 * float(stats["misprinted_fraction"]),
        "full_coverage_radius_mm": coverage_radius_mm,
        "part_radius_mm": part_radius_mm,
        "warnings": [],
    }
    warnings: list[str] = plan["warnings"]
    revolution_s = num_frames / frame_rate_hz
    plan["revolution_s"] = revolution_s
    # Full turns give each frame 1/num_frames of the total light-on time.
    dose_rate = 0.0
    if alpha_per_mm > 0 and irradiance_mw_cm2 > 0 and voxel_pitch_mm > 0 and num_frames > 0:
        per_second = 1000.0 * alpha_per_mm * (irradiance_mw_cm2 / 100.0) * (detector_bin_mm / voxel_pitch_mm**2)
        dose_rate = per_second * threshold / num_frames
    if dose_rate > 0:
        plan["threshold_dose_rate_mj_cm3_s"] = dose_rate
    if dose_rate > 0 and gel_dose_mj_cm3 > 0:
        frame_time_s = gel_dose_mj_cm3 / (dose_rate * num_frames)
        revolutions = frame_time_s * frame_rate_hz
        plan.update(
            frame_exposure_total_s=frame_time_s,
            revolutions=revolutions,
            print_time_s=revolutions * revolution_s,
            print_time_min_s=revolutions * revolution_s * low,
            print_time_max_s=revolutions * revolution_s * high,
        )
        if revolutions < 3:
            warnings.append(TURNS_WARNING)
    else:
        warnings.append(MISSING_EXPOSURE_WARNING)
    if window <= 0:
        warnings.append(
            "Нет экспозиции, при которой вся деталь печатается чисто (окно процесса "
            "отрицательное). Увеличь число кадров или сетку либо используй иммерсию."
        )
    if part_fraction_outside > 0.001:
        warnings.append(
            f"{100 * part_fraction_outside:.1f}% детали лежит дальше r = "
            f"{coverage_radius_mm:.1f} мм от оси: из-за преломления туда приходят лучи "
            "не со всех сторон. Сдвинь деталь к оси или используй иммерсию."
        )
    if projector_contrast > 0:
        black = float(stats["background_per_unit_black"]) / projector_contrast
        plan["black_level_dose_pct_of_threshold"] = 100.0 * black / threshold if threshold > 0 else math.inf
        if threshold > 0 and black / threshold > 0.2:
            warnings.append(BLACK_WARNING)
    return plan


def format_print_plan(plan: dict[str, Any], english: Optional[bool] = None) -> str:
    """Short human-readable summary for the log, in the interface language."""
    if english is None:
        try:
            from spinslicer.i18n import language
            english = language() == "en"
        except ImportError:  # pragma: no cover - i18n ships with the app
            english = False
    try:
        from spinslicer.i18n import tr
    except ImportError:  # pragma: no cover
        def tr(text: str) -> str:
            return text

    def t(ru: str, en: str) -> str:
        return en if english else ru

    lines = []
    if "print_time_s" in plan:
        lines.append(t(
            f"Время печати: {plan['print_time_s']:.1f} с ({plan['revolutions']:.1f} об., "
            f"оборот {plan['revolution_s']:.1f} с)",
            f"Print time: {plan['print_time_s']:.1f} s ({plan['revolutions']:.1f} turns, "
            f"{plan['revolution_s']:.1f} s per turn)"))
        if plan["exposure_tolerance_pct"] > 0:
            lines.append(t(
                f"Допуск экспозиции: ±{plan['exposure_tolerance_pct']:.1f}% "
                f"({plan['print_time_min_s']:.1f}–{plan['print_time_max_s']:.1f} с)",
                f"Exposure tolerance: ±{plan['exposure_tolerance_pct']:.1f}% "
                f"({plan['print_time_min_s']:.1f}–{plan['print_time_max_s']:.1f} s)"))
    else:
        lines.append(t(f"Окно процесса: {100 * plan['process_window']:+.1f}%",
                       f"Process window: {100 * plan['process_window']:+.1f}%"))
    if not plan.get("calibration"):
        lines.append(t(f"Ошибочно засвеченный объём (модель): {plan['misprinted_volume_pct']:.2f}%",
                       f"Wrongly cured volume (model): {plan['misprinted_volume_pct']:.2f}%"))
    cal = plan.get("calibration")
    if cal:
        rel = ", ".join(f"{i + 1}: {100 * r:.0f}%" for i, r in enumerate(cal["relative_dose"]))
        h0, h1 = cal["heights_mm"][0], cal["heights_mm"][-1]
        lines.append(t(
            f"Калибровочная печать: время рассчитано на столбик {cal['reference_pillar']}. "
            f"Доза столбиков (высота {h0:.0f}–{h1:.0f} мм): {rel}",
            f"Calibration print: the time is set for pillar {cal['reference_pillar']}. "
            f"Pillar doses (height {h0:.0f}–{h1:.0f} mm): {rel}"))
    vp = plan.get("virtual_print")
    if vp:
        verdicts = {"ok": ("✅ печатается с запасом", "✅ prints with margin"),
                    "tight": ("⚠ печатается, но экспозицию нужно попасть точно",
                              "⚠ prints, but the exposure has to be hit precisely"),
                    "bad": ("❌ деталь получится с ошибками", "❌ the part will come out with errors")}
        verdict = t(*verdicts.get(vp.get("verdict", ""), ("", "")))
        best = vp.get("best", {})
        extra, missing = best.get("extra_pct", 0), best.get("missing_pct", 0)
        lines.append(t(
            f"Виртуальная печать: {verdict}. Совпадение с моделью {100 * vp['iou']:.1f}% "
            f"(лишнее {extra:.2f}%, недосвет {missing:.2f}% объёма)",
            f"Virtual print: {verdict}. Match with the model {100 * vp['iou']:.1f}% "
            f"(extra {extra:.2f}%, under-cured {missing:.2f}% of the volume)"))
        lo, hi = vp.get("minus5", {}), vp.get("plus5", {})
        if lo and hi:
            lines.append(t(
                f"Если экспозиция ошибётся на 5%: деталь {lo['offset_mm']:+.2f} / {hi['offset_mm']:+.2f} мм "
                f"по поверхности (недосвет / пересвет)",
                f"If the exposure is off by 5%: the part changes by {lo['offset_mm']:+.2f} / "
                f"{hi['offset_mm']:+.2f} mm at the surface (under / over)"))
    for warning in plan["warnings"]:
        lines.append("⚠ " + (tr(warning) if english else warning))
    return "\n".join(lines)
