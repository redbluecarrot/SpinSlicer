"""Printing on a SpinPrinter from the slicer: start (confirmed on the printer), follow, stop,
write the profile back, and the USB stick."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from spinslicer import printer_link, removable


class _Pi(BaseHTTPRequestHandler):
    posts: list[tuple[str, dict]] = []
    state: dict = {}
    screen = True
    plan: dict = {}

    def log_message(self, *_args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path == "/api/state":
            return self._json(self.state)
        self._json({"error": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        self.posts.append((self.path, body))
        if self.path == "/api/plan":
            return self._json(self.plan)
        if self.path == "/api/print":
            if not self.screen:
                return self._json({"ok": False, "error": "экран принтера не подключён", "request": None}, 409)
            if body.get("id") == "lib/missing.spin":
                return self._json({"ok": False, "error": "no such video", "request": None})
            request = {"state": "waiting_confirm", "id": body["id"], "name": "part.spin"}
            _Pi.state = {"state": "idle", "request": request}
            return self._json({"ok": True, "error": None, "request": request})
        if self.path == "/api/request/cancel":
            _Pi.state = {"state": "idle", "request": {"id": "lib/part.spin", "state": "cancelled"}}
            return self._json({"ok": True})
        if self.path == "/api/result":
            return self._json({"ok": True, "factor_pct": 6.0})
        if self.path in ("/api/stop", "/api/printer", "/api/calibration", "/api/settings"):
            return self._json({"ok": True})
        self._json({"error": "not found"}, 404)


@pytest.fixture
def pi():
    _Pi.posts, _Pi.state, _Pi.screen = [], {}, True
    _Pi.plan = {"revs": 5, "rpm": 4 * 5 / 5.35, "time_s": 80.25, "dose_dev_pct": 0.0,
                "tolerance_pct": 5.0, "max_rpm": 10, "cadence_ok": False, "plan_revs": 5.35}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Pi)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield printer_link.PrinterAddress("127.0.0.1", server.server_address[1], name="bench")
    finally:
        server.shutdown()
        server.server_close()


def test_print_is_sent_to_wait_for_the_printers_screen(pi):
    request = printer_link.start_print(pi, "part.spin")
    assert _Pi.posts == [("/api/print", {"id": "lib/part.spin", "confirm": True})]
    assert request["state"] == "waiting_confirm"


def test_print_refused(pi):
    with pytest.raises(printer_link.PrinterError, match="no such video"):
        printer_link.start_print(pi, "missing.spin")
    _Pi.screen = False
    with pytest.raises(printer_link.PrinterError, match="экран"):
        printer_link.start_print(pi, "part.spin")


def test_state_and_stop(pi):
    _Pi.state = {"state": "print", "request": {"state": "started"}, "job": {"progress": 0.5, "turn": 3, "revs": 6,
                                                                            "left_s": 40}}
    st = printer_link.get_state(pi)
    assert printer_link.describe_state(st) == ("printing", 0.5, 3, 6, 40)
    _Pi.state = {"state": "idle", "request": {"state": "waiting_confirm"}}
    assert printer_link.describe_state(printer_link.get_state(pi))[0] == "waiting_confirm"
    _Pi.state = {"state": "idle", "request": {"state": "cancelled"}}
    assert printer_link.describe_state(printer_link.get_state(pi))[0] == "cancelled"
    _Pi.state = {"state": "done", "request": {"state": "started"}}
    assert printer_link.describe_state(printer_link.get_state(pi))[0] == "done"
    _Pi.state = {"state": "error", "msg": "ESP не отвечает", "request": {"state": "started"}}
    assert printer_link.describe_state(printer_link.get_state(pi))[0] == "error"
    printer_link.stop_print(pi)
    assert _Pi.posts[-1][0] == "/api/stop"


def test_state_of_our_own_print_only():
    """Right after the yes the printer still says "done" for its last print: that is not ours."""
    describe = printer_link.describe_state
    assert describe({"state": "done", "request": {"state": "starting"}})[0] == "starting"
    old = {"state": "done", "job": {"seq": 4, "progress": 1.0}, "request": {"state": "started", "job_seq": 5}}
    assert describe(old)[0] == "starting"
    ours = {"state": "print", "job": {"seq": 5, "progress": 0.25, "turn": 2, "revs": 8, "left_s": 90},
            "request": {"state": "started", "job_seq": 5}}
    assert describe(ours) == ("printing", 0.25, 2, 8, 90)
    assert describe(dict(ours, state="done"))[0] == "done"
    later = {"state": "print", "job": {"seq": 6}, "request": {"state": "started", "job_seq": 5}}
    assert describe(later)[0] == "replaced"   # someone started another print after ours


def test_can_confirm():
    assert printer_link.can_confirm({"features": ["confirm", "job_seq"]})
    assert not printer_link.can_confirm({"features": ["job_seq"]})
    assert printer_link.can_confirm({"software": {"spinpi": "0.8.0"}})       # confirms, no features list yet
    assert not printer_link.can_confirm({"software": {"spinpi": "0.6.0"}})   # would start at once
    assert not printer_link.can_confirm({})
    assert not printer_link.can_confirm(None)                                 # no /api/printer at all


def test_profile_offset_x_only():
    """SpinPi sends center_offset_px [x, 0]: it has no vertical offset, the slicer's Y stays."""
    s = printer_link.profile_settings({"calibration": {"center_offset_px": [7, 0], "vial_width_px": 812}})
    assert s["offset_x_px"] == 7 and "offset_y_px" not in s and s["vial_width_px"] == 812
    s = printer_link.profile_settings({"calibration": {"offset_x_px": 3, "center_offset_px": [7, 0]}})
    assert s["offset_x_px"] == 3
    uncalibrated = {"calibration": {"offset_px": None, "offset_x_px": None, "center_offset_px": None,
                                    "vial_width_px": None}}
    assert printer_link.profile_settings(uncalibrated) == {}


def test_profile_written_back_to_the_printer(pi):
    printer = {"vial_diameter_mm": 25.0, "vial_wall_mm": 1.2, "n_glass": 1.47, "irradiance_mw_cm2": 4.1,
               "contrast": 1000.0, "vial_width_px": 400, "offset_x_px": 0}
    slicer = dict(printer, vial_diameter_mm=30.0, vial_width_px=860, offset_x_px=12, irradiance_mw_cm2=0.0)
    diff = printer_link.profile_diff(printer, slicer)
    assert [d[0] for d in diff] == ["vial_diameter_mm", "vial_width_px", "offset_x_px"]  # 0 irradiance = unknown
    printer_link.write_profile(pi, {k: slicer[k] for k, *_ in diff})
    assert _Pi.posts == [("/api/printer", {"vial_diameter_mm": 30.0}),
                         ("/api/calibration", {"offset_px": 12, "vial_px": 860})]
    _Pi.posts.clear()
    printer_link.write_profile(pi, {"n_glass": 1.5, "contrast": 900.0})
    assert _Pi.posts == [("/api/printer", {"vial_n": 1.5, "contrast": 900.0})]


# ------------------------------------------------------------------ USB sticks
def test_sticks_on_linux():
    mounts = ("/dev/sda2 / ext4 rw 0 0\n"
              "/dev/sdb1 /media/anna/SPIN\\040STICK vfat rw 0 0\n"
              "/dev/sdc1 /run/media/anna/KINGSTON exfat rw 0 0\n"
              "tmpfs /run/user/1000 tmpfs rw 0 0\n")
    sticks = removable.find_sticks(system="Linux", mounts=mounts)
    assert [(s.path, s.label) for s in sticks] == [("/media/anna/SPIN STICK", "SPIN STICK"),
                                                    ("/run/media/anna/KINGSTON", "KINGSTON")]


def test_sticks_on_windows():
    types = {"C:\\": 3, "E:\\": 2, "F:\\": 2, "D:\\": 5}
    labels = {"E:\\": "SPIN", "F:\\": ""}
    sticks = removable.find_sticks(system="Windows", drives=list(types), drive_type=types.get,
                                   volume_label=labels.get)
    assert [(s.path, s.label) for s in sticks] == [("E:\\", "SPIN (E:)"), ("F:\\", "F:")]


def test_sticks_on_mac(tmp_path):
    (tmp_path / "Macintosh HD").mkdir()
    (tmp_path / "SPIN").mkdir()
    sticks = removable.find_sticks(system="Darwin", volumes=str(tmp_path),
                                   is_system=lambda p: p.endswith("Macintosh HD"))
    assert [s.label for s in sticks] == ["SPIN"]


# ------------------------------------------------------------------ the slicer's side, with Qt
_APP = []
_KEEP: list = []


@pytest.fixture(autouse=True, scope="module")
def _join_printer_calls():
    """Before the interpreter tears Qt down: let every printer call of every test finish,
    then delete the windows in order (a running QThread destroyed at exit is a crash)."""
    yield
    from PyQt6.QtWidgets import QApplication
    for _window, _panel, _tab, ctl in _KEEP:
        ctl.shutdown()
    if _APP:
        _APP[0].processEvents()
    for window, panel, _tab, _ctl in _KEEP:
        panel.deleteLater()
        window.deleteLater()
    if QApplication.instance() is not None:
        QApplication.processEvents()
    _KEEP.clear()


def _qt():
    """The QApplication, kept alive for the whole run (a collected one takes Qt down with it)."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    if not _APP:
        _APP.append(QApplication.instance() or QApplication([]))
    return _APP[0]


def _wait(cond, timeout=5.0):
    import time

    from PyQt6.QtWidgets import QApplication
    end = time.time() + timeout
    while time.time() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_state_text():
    from spinslicer.printer_controller import state_text
    assert state_text({"request": {"state": "waiting_confirm"}})[0::3] == ("waiting_confirm", True)
    kind, text, warn, going = state_text({"state": "print", "request": {"state": "started"},
                                          "job": {"progress": 0.42, "turn": 3, "revs": 6, "left_s": 61}})
    assert (kind, going, warn) == ("printing", True, False) and "42%" in text and "1:01" in text
    assert state_text({"state": "done", "request": {"state": "started"}})[3] is False
    assert state_text({"state": "idle", "msg": "остановлено с экрана принтера",
                       "request": {"state": "started"}})[0:3:2] == ("stopped", True)


class _FakeTab:
    """What the controller needs from the projector tab: export_spin, uploading at once."""

    def __init__(self):
        from PyQt6.QtCore import QObject, pyqtSignal

        class Signals(QObject):
            spinFailed = pyqtSignal(str)
        self._signals = Signals()
        self.spinFailed = self._signals.spinFailed
        self.job_provider = self.spin_extras = None
        self.exports: list[tuple] = []

    def export_spin(self, printer=None, *, path=None, on_saved=None, on_uploaded=None):
        self.exports.append((printer, path))
        if printer is not None and on_uploaded:
            on_uploaded(printer.label, {"ok": True, "name": "part.spin"})
        if path is not None and on_saved:
            on_saved(path)
        return True


def test_print_from_the_slicer_follows_the_printer(pi, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    from spinslicer.printer_controller import PrinterController
    window, panel, tab, ctl = _controller()
    assert not panel.print_button.isEnabled()                       # no printer, no frames
    assert not panel.stick_button.isEnabled()                       # no frames yet
    ctl._on_profile(pi, {"id": "spinpi-1", "name": "Bench", "vial": {"diameter_mm": 25.0},
                         "software": {"spinpi": "0.8.2"}, "features": ["confirm", "job_seq"]})
    assert not panel.print_button.isEnabled()                       # connected, but no frames
    panel.set_results({}, "frames")                                 # the light is computed
    assert panel.print_button.isEnabled() and not panel.r_printer_write.isHidden()
    assert "Bench" in panel.printer_state.text() and "0.8.2" in panel.printer_state.text()

    _Pi.state = {"state": "idle"}
    ctl.print_now()
    ctl.print_now()  # a double click must not start another export
    assert _wait(lambda: ("/api/print", {"id": "lib/part.spin", "confirm": True}) in _Pi.posts)
    assert _wait(lambda: ctl._printing is not None)
    assert len(tab.exports) == 1
    assert _Pi.posts[:2] == [("/api/plan", {"id": "lib/part.spin"}),
                             ("/api/print", {"id": "lib/part.spin", "confirm": True})]
    assert "80" in panel.printer_plan.text().replace(",", ".")
    # the progress card: the stage, then a bar with turn and time, and its own Stop
    assert _wait(lambda: not panel.prog_card.isHidden())
    assert "подтвержд" in panel.prog_stage.text() or "confirm" in panel.prog_stage.text().lower()
    _Pi.state = {"state": "print", "request": {"state": "started", "id": "lib/part.spin", "job_seq": 1},
                 "job": {"progress": 0.5, "turn": 3, "revs": 6, "left_s": 30, "seq": 1, "id": "lib/part.spin"}}
    assert _wait(lambda: panel.prog_bar.value() == 500, timeout=4)
    assert "3" in panel.prog_detail.text() and "0:30" in panel.prog_detail.text()
    assert not panel.prog_stop.isHidden()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    ctl.stop()
    assert _wait(lambda: any(p[0] == "/api/stop" for p in _Pi.posts))
    asked = []
    monkeypatch.setattr(PrinterController, "_ask_result", lambda self, printer: asked.append(printer))
    _Pi.state["state"] = "done"
    _Pi.state["history"] = [{"n": 2, "id": "lib/part.spin", "result": None}]
    assert _wait(lambda: ctl._printing is None, timeout=4)
    assert panel.prog_card.isHidden() and panel.stop_link.isHidden()
    assert asked == [pi]  # "how did it come out?" is asked in the slicer, not only on the printer

    # the slicer's vial goes back to the printer, after the question
    panel.diameter.setValue(30.0)
    ctl.write_to_printer()
    assert _wait(lambda: any(path == "/api/printer" and body.get("vial_diameter_mm") == 30.0
                             for path, body in _Pi.posts))
    assert _wait(lambda: ctl._connected is not None and not ctl._calls)   # reconnected, nothing left running


def _controller():
    _qt()
    from PyQt6.QtWidgets import QWidget

    from spinslicer.printer_controller import PrinterController
    from spinslicer.ui_panels import ProcessSettingsPanel
    window, panel, tab = QWidget(), ProcessSettingsPanel(), _FakeTab()
    ctl = PrinterController(window, panel, tab, lambda: "", lambda: None, lambda _m: None)
    # Kept for the whole run: a test may end while its printer calls still run in threads that
    # are children of this window; collecting it would delete running QThreads (a segfault later).
    _KEEP.append((window, panel, tab, ctl))
    return window, panel, tab, ctl


def test_old_printer_is_not_sent_a_print(pi, monkeypatch):
    """An older SpinPi ignores "confirm" and would start the motor and the light at once."""
    from PyQt6.QtWidgets import QMessageBox
    window, panel, tab, ctl = _controller()
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[1]))
    ctl._on_profile(pi, {"id": "spinpi-1", "software": {"spinpi": "0.6.0"}})
    ctl.print_now()
    assert warned and tab.exports == [] and _Pi.posts == []


def test_busy_printer_is_not_sent_a_print(pi):
    """Checked before the file is packed and uploaded, not after."""
    window, panel, tab, ctl = _controller()
    panel.show_page("print")
    ctl._on_profile(pi, {"id": "spinpi-1", "features": ["confirm", "job_seq"]})
    _Pi.state = {"state": "print", "job": {"seq": 3}}
    ctl.print_now()
    assert _wait(lambda: "печатает" in panel.notifications.text.text() or "printing" in panel.notifications.text.text())
    assert tab.exports == [] and not any(p[0] == "/api/print" for p in _Pi.posts)
    assert _wait(lambda: not ctl._calls)


def _ready_to_send(pi):
    _, panel, tab, ctl = _controller()
    panel.show_page("print")
    ctl._on_profile(pi, {"id": "bench", "features": ["confirm", "job_seq"]})
    panel.set_results({"frame_exposure_total_s": 0.1}, "frames")
    _Pi.state = {"state": "idle"}
    return panel, tab, ctl


def test_dont_replace_another_print_waiting_on_the_screen(pi):
    panel, tab, ctl = _ready_to_send(pi)
    _Pi.state["request"] = {"state": "waiting_confirm", "id": "lib/other.spin"}
    ctl.print_now()
    assert _wait(lambda: not ctl._calls)
    assert not tab.exports and not _Pi.posts and panel.print_button.isEnabled()


@pytest.mark.parametrize("changes", [
    {"max_rpm": 3.0}, {"vial_mismatch": True}, {"time_s": float("nan")},
    {"revs": 2.5}, {"rpm": 0}, {"time_s": None}, {"other_printer": True},
])
def test_unusable_plan_stops_before_confirmation(pi, changes):
    panel, tab, ctl = _ready_to_send(pi)
    _Pi.plan.update(changes)
    ctl.print_now()
    assert _wait(lambda: bool(tab.exports) and not ctl._calls)
    assert _Pi.posts == [("/api/plan", {"id": "lib/part.spin"})]
    assert panel.print_button.isEnabled() and not ctl._printing


def test_refresh_calibration_after_mismatch_does_not_repeat_the_upload(pi, monkeypatch):
    panel, tab, ctl = _ready_to_send(pi)
    panel.actionRequested.connect(ctl.handle)
    _Pi.plan.update(vial_mismatch=True)
    panel.print_button.click()
    assert _wait(lambda: len(tab.exports) == 1 and not ctl._calls)
    assert panel.print_button.text() == "Обновить профиль" and panel.printer_plan.isHidden()
    monkeypatch.setattr(printer_link, "get_printer_profile",
                        lambda _address, **_: {"id": "bench", "calibration": {"vial_width_px": 550}})
    panel.print_button.click()
    assert _wait(lambda: ctl._connected == pi and panel.output_res.value_int() == 550)
    assert not panel.is_done() and not panel.output_dir()
    assert panel.print_button.text() == "Напечатать" and not panel._print_status[0]
    assert len(tab.exports) == 1 and _Pi.posts == [("/api/plan", {"id": "lib/part.spin"})]


@pytest.mark.parametrize("settings", [
    {"calibrated": True, "vial_px": 600, "offset_px": 0},
    {"calibrated": True, "vial_px": 720, "offset_px": 12},
    {"calibrated": False, "vial_px": 400, "offset_px": 0},
    {"profile": {"irradiance_mw_cm2": 1.5}},
    {"profile": {"vial_wall_mm": None}},
    {"profile": {"vial_n": 1.47}},
])
def test_changed_printer_optics_block_before_upload(pi, settings):
    panel, tab, ctl = _ready_to_send(pi)
    ctl._on_profile(pi, {"id": "bench", "features": ["confirm", "job_seq"],
                         "projector": {"irradiance_mw_cm2": 4.0}, "vial": {"wall_mm": 1.2},
                         "calibration": {"vial_width_px": 720, "offset_x_px": 0}})
    panel.set_results({"frame_exposure_total_s": 0.1}, "frames")
    _Pi.state["settings"] = settings
    ctl.print_now()
    assert _wait(lambda: not ctl._calls)
    assert not tab.exports and not _Pi.posts
    assert panel.print_button.text() == "Обновить профиль" and panel._print_status[0]
    assert panel.output_dir() == "frames"  # local export remains available


def test_new_printer_defaults_are_not_calibration_measurements():
    settings = {"calibrated": False, "vial_px": 400, "offset_px": 0,
                "profile": {"contrast": None, "irradiance_mw_cm2": 0, "vial_wall_mm": 2}}
    assert not printer_link.changed_profile_fields({"vial_wall_mm": 2.0}, settings)
    assert not printer_link.changed_profile_fields({"vial_width_px": 720}, {})  # older firmware


def test_dose_outside_tolerance_warns_before_requesting_a_print(pi, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    panel, tab, ctl = _ready_to_send(pi)
    _Pi.plan.update(revs=1, time_s=15, rpm=4, dose_dev_pct=-28.57, tolerance_pct=5.0, plan_revs=1.4)
    seen = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: seen.append(a[2]) or QMessageBox.StandardButton.No)
    ctl.print_now()
    assert _wait(lambda: bool(seen))
    assert "28.6" in seen[0].replace(",", ".") and "15" in seen[0]
    assert [path for path, _ in _Pi.posts] == ["/api/plan"]
    assert panel.print_button.isEnabled()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    ctl.print_now()
    assert _wait(lambda: ctl._printing == pi)
    ctl.stop()
    assert _wait(lambda: ctl._printing is None)
    assert _Pi.posts[-1][0] == "/api/request/cancel"


def test_a_replaced_request_stops_monitoring_the_previous_file(pi):
    panel, tab, ctl = _ready_to_send(pi)
    ctl.print_now()
    assert _wait(lambda: ctl._printing == pi)
    _Pi.state = {"state": "idle", "request": {"state": "waiting_confirm", "id": "lib/other.spin"}}
    ctl._poll_state()
    assert _wait(lambda: ctl._printing is None)
    assert panel.prog_card.isHidden()


def test_changes_during_preparation_do_not_send_a_stale_request(pi, monkeypatch):
    panel, tab, ctl = _ready_to_send(pi)
    ctl.print_now()
    panel.speed.setValue(19)
    assert _wait(lambda: not ctl._calls)
    assert not tab.exports and not _Pi.posts and panel.print_button.isEnabled()


def test_disconnect_ignores_a_delayed_profile(pi, monkeypatch):
    _, panel, _, ctl = _controller()
    before = panel.diameter.value()
    monkeypatch.setattr(printer_link, "get_printer_profile",
                        lambda *_, **kw: {"id": "old", "vial": {"diameter_mm": before + 1}})
    ctl.connect_printer(pi)
    worker = ctl._profile
    ctl.disconnect_printer()
    assert worker.wait(2000)
    _qt().processEvents()
    assert ctl._connected is None and panel.diameter.value() == before


@pytest.mark.parametrize("changes", [
    {"version": "0.7.9"}, {"settings": {"printer_id": "elsewhere"}},
    {"settings": {"profile": {"irradiance_mw_cm2": 3.8}}},
    {"hdmi": False}, {"esp": False}, {"fit": "web"},
])
def test_printer_checked_again_after_upload(pi, changes, monkeypatch):
    panel, tab, ctl = _ready_to_send(pi)
    export = tab.export_spin

    def wrapped(*args, **kwargs):
        _Pi.state.update(changes)
        return export(*args, **kwargs)

    monkeypatch.setattr(tab, "export_spin", wrapped)
    ctl.print_now()
    assert _wait(lambda: not ctl._calls)
    assert len(tab.exports) == 1 and not any(p == "/api/print" for p, _ in _Pi.posts)
    assert panel.print_button.isEnabled()


def test_stop_does_not_cancel_someone_elses_request(pi, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    panel, _, ctl = _ready_to_send(pi)
    ctl.print_now()
    assert _wait(lambda: ctl._printing == pi)
    _Pi.state = {"state": "idle", "request": {"state": "waiting_confirm", "id": "lib/another.spin"}}
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    ctl.stop()
    assert _wait(lambda: not ctl._calls)
    assert panel.prog_card.isHidden()
    assert not any(p in ("/api/request/cancel", "/api/stop") for p, _ in _Pi.posts)


def test_missing_request_after_restart_does_not_report_success(pi, monkeypatch):
    _, _, ctl = _ready_to_send(pi)
    asked = []
    monkeypatch.setattr(ctl, "_ask_result", lambda *_: asked.append(True))
    ctl.print_now()
    assert _wait(lambda: ctl._printing == pi)
    ctl._show_state({"state": "done", "history": [{"n": 3, "id": "lib/part.spin"}]})
    assert ctl._printing is None and not asked


def test_profile_marks_only_what_changed(pi):
    window, panel, tab, ctl = _controller()
    panel.offset_y.setValue(5)
    panel.diameter.setValue(25.0)
    changed = panel.apply_printer_profile(printer_link.profile_settings(
        {"vial": {"diameter_mm": 25.0, "wall_mm": 1.7}, "calibration": {"center_offset_px": [4, 0]}}))
    assert "диаметр колбы" not in changed               # was already 25
    assert "стенка" in changed and "сдвиг по X" in changed
    assert panel.offset_y.value() == 5                  # the printer has no Y offset: the slicer's stays


def test_to_usb_stick(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    window, panel, tab, ctl = _controller()
    panel.show_page("print")
    stick = removable.Stick(str(tmp_path), "SPIN (E:)")
    monkeypatch.setattr(removable, "find_sticks", lambda: [stick])
    ejected = []
    monkeypatch.setattr(removable, "eject", lambda s: ejected.append(s) or True)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    ctl.to_stick()
    assert tab.exports == [(None, str(tmp_path / "print.spin"))]
    assert _wait(lambda: ejected == [stick])
    assert _wait(lambda: "вынимать" in panel.notifications.text.text() or "removed" in panel.notifications.text.text())


# ---------------------------------------------------------------- the seams with SpinPi
def test_the_baked_centering_goes_into_the_file():
    """SpinPi shifts by its calibration minus video.offset_px: the shift is not applied twice."""
    from spinslicer.spin_format import PrintJob
    job = PrintJob(name="p", frames=360, fps=24.0, width=1280, height=800, offset_px=(12, -3))
    assert job.manifest("0" * 64)["video"]["offset_px"] == [12, -3]
    assert job.mp4_tag()["offset_px"] == [12, -3]
    assert PrintJob(name="p", frames=360, fps=24.0, width=1280, height=800).video_section()["offset_px"] == [0, 0]


def test_spinprinter_projector_size_is_in_the_list():
    from spinslicer.projector_canvas import RESOLUTIONS, RESOLUTIONS_V2
    assert (1280, 800) in RESOLUTIONS
    assert set(RESOLUTIONS_V2) <= set(RESOLUTIONS)  # an old saved choice still has its size


def test_the_address_prompt_offers_a_name_that_exists(monkeypatch):
    resolves = {"spinslicer.local"}
    monkeypatch.setattr(printer_link, "resolve_default",
                        lambda host=printer_link.DEFAULT_HOST: printer_link.PrinterAddress(host) if host in resolves else None)
    assert printer_link.first_known_host() == "spinslicer.local"
    resolves.clear()
    assert printer_link.first_known_host() == "spinprinter.local"  # the printer's own name
    resolves.add("spinprinter.local")
    assert printer_link.first_known_host() == "spinprinter.local"



# ---------------------------------------------------------------- the print step talks to the printer
def test_the_answer_goes_to_the_printer(pi):
    printer_link.send_result(pi, "under")
    assert ("/api/result", {"result": "under"}) in _Pi.posts
    with pytest.raises(printer_link.PrinterError):
        printer_link.send_result(pi, "great")


def test_refusals_in_the_slicers_words():
    from spinslicer import i18n
    assert printer_link.error_from({"ok": False, "error": "busy", "code": "busy"}) == i18n.tr("Принтер занят другой печатью.")
    assert printer_link.error_from({"ok": False, "error": "что-то новое", "code": "later"}) == "что-то новое"


def test_checks_before_sending():
    _qt()
    from spinslicer.ui_panels import ProcessSettingsPanel
    panel = ProcessSettingsPanel()
    panel.apply_printer_profile(printer_link.profile_settings({
        "id": "p1", "projector": {"width": 1280, "height": 800},
        "software": {"engine": "angle"}, "storage": {"free_gb": 12.4}}))
    panel._print_revs = 5.35
    checks = dict((text, ok) for ok, text in panel.print_checks())
    size_ok = [ok for text, ok in checks.items() if "1280×800" in text]
    assert size_ok and size_ok[0] == (panel.screen_size() == (1280, 800))
    assert any("5" in text and ok for text, ok in checks.items())         # whole turns, the dose as planned
    assert any("12,4" in text and ok for text, ok in checks.items())      # room on the printer


# ---------------------------------------------------------------- step 5b: the answers reach the resin's dose
def test_resin_id_is_the_printers():
    # SpinPi makes the same id for files without one (spinpi.resin_id)
    import hashlib
    assert printer_link.resin_id(0.08, 1.5) == "r-" + hashlib.sha1(b"0.0800/1.5000").hexdigest()[:10]


def test_dose_suggestion():
    rid = printer_link.resin_id(0.08, 1.5)

    def p(result, factor=1.0, resin_factor=1.0, gel=12.0, r=rid):
        return {"result": result, "factor": factor, "resin_factor": resin_factor, "resin_id": r,
                "resin": {"gel_dose_mj_cm3": gel}}
    # under, under, then ok at +12 %: the dose that was right is 12 x 1.12
    hist = {"prints": [p("under"), p("under", resin_factor=1.06), p("ok", resin_factor=1.12)]}
    dose, n = printer_link.dose_suggestion(hist, rid, 12.0)
    assert abs(dose - 13.44) < 1e-6 and n == 3
    # under and over without an ok: in the middle
    hist = {"prints": [p("under", resin_factor=1.0), p("over", resin_factor=1.2)]}
    dose, _n = printer_link.dose_suggestion(hist, rid, 12.0)
    assert abs(dose - 12.0 * 1.2 ** 0.5) < 1e-6
    # one direction only, or another resin: nothing to say
    assert printer_link.dose_suggestion({"prints": [p("under"), p("under")]}, rid, 12.0) is None
    assert printer_link.dose_suggestion({"prints": [p("ok", r="other")]}, rid, 12.0) is None


def test_applying_resets_the_printers_correction(pi):
    printer_link.reset_resin_factor(pi, "r-1")
    assert ("/api/settings", {"resin_factor": {"resin_id": "r-1", "value": 1.0}}) in _Pi.posts


def _rated_print(rid):
    return {"n": 3, "id": "lib/part.spin", "result": "ok", "factor": 1.2, "resin_factor": 1.1,
            "resin_id": rid, "resin": {"gel_dose_mj_cm3": 12.0}}


def test_suggested_dose_keeps_general_factor_and_uses_the_run_time():
    item = _rated_print("r")
    history = {"factor": 1.2, "prints": [item]}
    dose, count = printer_link.dose_suggestion(history, "r", 12)
    assert count == 1 and dose == pytest.approx(13.2)  # 12 × 1.1, the printer still applies 1.2
    item.update(time_s=105, plan={"print_time_s": 100, "exposure_factor": 1.5, "brightness": 0.6})
    dose, _ = printer_link.dose_suggestion(history, "r", 12)
    assert dose == pytest.approx(12 * 1.05 * 1.5 / 1.2)
    assert printer_link.dose_suggestion(history, "r", dose)[0] == pytest.approx(dose)


def test_history_without_reliable_gel_dose_or_crossed_bounds_is_ignored():
    item = _rated_print("r")
    for d in ({"resin": {}}, {"factor": -1}, {"time_s": 0, "plan": {"print_time_s": 1}}):
        assert printer_link.dose_suggestion({"prints": [dict(item, **d)]}, "r", 12) is None
    assert printer_link.dose_suggestion({"prints": [dict(item, result="under"),
                                                   dict(item, result="over", resin_factor=0.9)]}, "r", 12) is None


@pytest.mark.parametrize("outcome", ["failed", "changed", "ok"])
def test_dose_changes_only_after_the_right_printer_resets(pi, monkeypatch, outcome):
    _, panel, _, ctl = _controller()
    panel.gel_dose.setValue(12.0)
    rid, _ = ctl._resin_now()
    history = {"factor": 1.2, "prints": [_rated_print(rid)]}
    monkeypatch.setattr(printer_link, "get_history", lambda *_: history)
    calls = []

    def reset(printer, resin):
        calls.append((printer, resin))
        if outcome == "failed":
            raise printer_link.PrinterError("busy")
        return {"ok": True}

    monkeypatch.setattr(printer_link, "reset_resin_factor", reset)
    ctl._on_profile(pi, {"id": "bench"})
    assert _wait(lambda: not panel.r_dose_hint.isHidden())
    ctl.apply_dose()
    ctl.apply_dose()
    assert panel.gel_dose.value() == 12.0
    if outcome == "changed":
        panel.gel_dose.setValue(19)
    assert _wait(lambda: not ctl._calls)
    assert calls == [(pi, rid)]
    assert panel.gel_dose.value() == {"failed": 12.0, "changed": 19.0, "ok": 13.2}[outcome]
    if outcome == "failed":
        assert not panel.r_dose_hint.isHidden()
    else:
        assert panel.r_dose_hint.isHidden()


def test_result_not_sent_for_an_already_rated_or_newer_print(pi, monkeypatch):
    item = _rated_print("r")
    monkeypatch.setattr(printer_link, "get_history", lambda *_: {"prints": [item]})
    with pytest.raises(printer_link.PrinterError):
        printer_link.rate_print(pi, "ok", item["id"], 3)
    item["result"] = None
    with pytest.raises(printer_link.PrinterError):
        printer_link.rate_print(pi, "under", item["id"], 2)
    assert not _Pi.posts
    printer_link.rate_print(pi, "over", item["id"], 3)
    assert _Pi.posts == [("/api/result", {"result": "over"})]
