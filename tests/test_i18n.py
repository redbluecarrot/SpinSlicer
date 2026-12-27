from spinslicer.i18n import language, set_language, tr, triangle_count


def test_russian_is_the_default_language() -> None:
    assert language() == "ru"


def test_triangle_count_includes_the_right_unit():
    original = language()
    try:
        set_language("ru")
        assert triangle_count(21) == "21 треугольник"
        assert triangle_count(61952) == "61\u202f952 треугольника"
        assert triangle_count(111) == "111 треугольников"
        set_language("en")
        assert triangle_count(1) == "1 triangle"
        assert triangle_count(61952) == "61,952 triangles"
    finally:
        set_language(original)


def test_english_translation_is_available_and_russian_can_be_restored() -> None:
    original = language()
    try:
        set_language("en")
        assert tr("Настройки процесса") == "Process settings"
        set_language("ru")
        assert tr("Настройки процесса") == "Настройки процесса"
    finally:
        set_language(original)


def test_corrupt_preferences_do_not_prevent_startup_or_create_extreme_values(desktop_app):
    from spinslicer.app import CALSlicerMainWindow
    from spinslicer.preferences import app_settings

    settings = app_settings()
    settings.setValue("ui/window_geometry", "invalid")
    for key, value in {"ui/panel_width": "wide", "game/last": "4.5", "game/best_cure": "x",
                       "ui/resolution2": "inf", "physics/gamma": "nan", "print/exposure": "inf",
                       "ui/diameter": "NaN", "physics/irradiance": "5.5"}.items():
        settings.setValue(key, value)
    window = CALSlicerMainWindow()
    try:
        window.restore_window()
        available = window.screen().availableGeometry().size().expandedTo(window.minimumSize())
        assert window.width() <= available.width() and window.height() <= available.height()
        panel = window.settings_tab
        assert panel.projector_gamma.value() == 2.2
        assert panel.vat_diameter_mm() == 60
        assert panel.projector_irradiance.value() == 5.5
        assert panel.game.best() == 0
        assert panel.exposure_factor() == 1
    finally:
        window.close()
        window.deleteLater()
        desktop_app.processEvents()


def test_switching_back_and_forth_retranslates_every_label() -> None:
    """Live switching RU → EN → RU → EN leaves no text in the other language."""
    import os
    import re

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QAbstractButton, QApplication, QLabel

    from spinslicer import app as SpinSlicer
    from spinslicer.i18n import _EN
    from spinslicer.ui_kit import NavButton

    app = QApplication.instance() or QApplication([])
    set_language("ru")
    window = SpinSlicer.CALSlicerMainWindow()
    window.show()
    cyrillic = re.compile("[А-Яа-яЁё]")
    english = {v for v in _EN.values() if re.search("[A-Za-z]{3}", v)}

    def shown() -> list[str]:
        out = []
        for widget in window.findChildren(QLabel) + window.findChildren(QAbstractButton):
            if widget.isVisible() and widget.text() and "<" not in widget.text():
                out.append(widget.text())
        for nav in window.findChildren(NavButton):          # paints its own text
            out += [t for t in (tr(nav._title), tr(nav._sub)) if t and t != "—"]
        return out

    def switch(lang: str) -> None:
        window.language_combo.setCurrentIndex(window.language_combo.findData(lang))
        app.processEvents()

    try:
        window.slicer_tab.load_test_nut()
        for page in ("setup", "model", "light", "print"):
            window._select_page(page)
            for lang in ("en", "ru", "en", "ru"):
                switch(lang)
                texts = shown()
                if lang == "en":
                    assert not [t for t in texts if cyrillic.search(t) and t != "Русский"], (page, lang)
                    if page == "model":
                        assert any("triangles" in text for text in texts)
                else:
                    assert not [t for t in texts if t in english and t != "English"], (page, lang)
                    if page == "model":
                        assert any("треугольник" in text for text in texts)
    finally:
        window.close()
        set_language("ru")
