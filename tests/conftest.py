"""Use an independent settings file for every test and one application for the session."""
from __future__ import annotations

import os

import PyQt6.QtCore as QtCore
import pytest

from spinslicer.preferences import isolated_settings


@pytest.fixture(autouse=True)
def isolate_settings(tmp_path):
    # A previous printer test must not reconnect to its stopped HTTP server
    # when a later test opens a fresh main window.
    with isolated_settings(tmp_path / "settings.ini"):
        yield


@pytest.fixture(scope="session", autouse=True)
def desktop_app():
    """Keep one GUI application alive across tests, including QCoreApplication users."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
    app.closeAllWindows()
    app.processEvents()
    app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
