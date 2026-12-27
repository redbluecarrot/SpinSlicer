import sys
import threading

import pytest

PyQt6 = pytest.importorskip("PyQt6")
from PyQt6.QtCore import QCoreApplication, Qt, QThread  # noqa: E402

from spinslicer.job_controller import JobController  # noqa: E402


class CancellableThread(QThread):
    def __init__(self) -> None:
        super().__init__()
        self.cancel_requested = threading.Event()

    def request_cancel(self) -> None:
        self.cancel_requested.set()

    def run(self) -> None:
        while not self.cancel_requested.wait(0.01):
            pass


@pytest.fixture(scope="module")
def qt_app():
    return QCoreApplication.instance() or QCoreApplication([])


def test_shutdown_requests_and_waits_for_every_worker(qt_app) -> None:
    controller = JobController()
    first = CancellableThread()
    second = CancellableThread()
    controller.register(first)
    controller.register(second)
    first.start()
    second.start()

    assert controller.shutdown(timeout_ms=1000)
    assert not first.isRunning()
    assert not second.isRunning()
    assert first.cancel_requested.is_set()
    assert second.cancel_requested.is_set()
    first.wait()
    second.wait()
    qt_app.processEvents()


def test_shutdown_stops_a_child_that_cannot_poll_the_cancel_flag(qt_app, tmp_path, monkeypatch):
    """A slow native import can block before the engine's first cancellation check."""
    import trimesh

    from spinslicer.slicing_engine import ResinSettings, SliceParams
    from spinslicer.workers import GenerationWorker

    monkeypatch.delenv("SPINSLICER_INPROCESS", raising=False)
    params = SliceParams(60, 24, 32, 8, True, ResinSettings(), str(tmp_path))
    worker = GenerationWorker(trimesh.creation.box(), params)
    child = "import time; print('{\"p\":0}', flush=True); time.sleep(8)"
    monkeypatch.setattr(worker, "_child_command", lambda *_: [sys.executable, "-I", "-S", "-c", child])
    ready = threading.Event()
    result = []
    worker.progress.connect(lambda *_: ready.set(), Qt.ConnectionType.DirectConnection)
    worker.cancelled.connect(lambda: result.append("cancelled"))
    worker.failed.connect(result.append, Qt.ConnectionType.DirectConnection)
    controller = JobController()
    controller.register(worker)
    worker.start()
    try:
        assert ready.wait(30), result
        assert controller.shutdown()
    finally:
        worker.request_cancel()
        worker.wait(20000)
        qt_app.processEvents()
    assert result == ["cancelled"]
    assert not controller.active()
