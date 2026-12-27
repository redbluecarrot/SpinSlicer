"""Use the native Qt store in the desktop app and an isolated INI for diagnostics."""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from PyQt6.QtCore import QSettings

from spinslicer.constants import APP_ORG, APP_TITLE

_ini: Path | None = None


def app_settings() -> QSettings:
    if _ini is not None:
        return QSettings(str(_ini), QSettings.Format.IniFormat)
    return QSettings(APP_ORG, APP_TITLE)


def last_directory(purpose: str) -> str:
    """Let Qt pick its default when a saved folder has moved or been unplugged."""
    path = app_settings().value(f"directories/{purpose}", "")
    return path if isinstance(path, str) and os.path.isabs(path) and os.path.isdir(path) else ""


def remember_directory(purpose: str, filename: str) -> None:
    app_settings().setValue(f"directories/{purpose}", os.path.dirname(os.path.abspath(filename)))


def integer_setting(settings: QSettings, key: str, default: int = 0) -> int:
    """A stale UI preference must never keep the application from starting."""
    try:
        value = int(settings.value(key, default))
    except (TypeError, ValueError, OverflowError):
        return default
    return value if 0 <= value <= 2**31 - 1 else default


@contextmanager
def isolated_settings(path: Path) -> Iterator[None]:
    """Keep printer addresses, calibration and UI preferences out of tests and smoke checks."""
    global _ini
    previous, _ini = _ini, path
    try:
        yield
    finally:
        _ini = previous
