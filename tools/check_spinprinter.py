"""Check a local SpinPrinter checkout over loopback, without hardware or a real print.

Run from the SpinSlicer root with
    python -m tools.check_spinprinter ../SpinPrinter
Only load trusted source trees. No Pi service, serial port or projector process is started.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from spinslicer import __version__, printer_link
from spinslicer.printer_controller import plan_blocker
from spinslicer.projector_canvas import CanvasGeometry, compose
from spinslicer.spin_format import (
    PrintJob,
    mp4_comment,
    preview_from_frame,
    read_spin,
    upload_name,
    write_spin,
)
from spinslicer.workers import VideoExportWorker


def check(condition, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


@contextmanager
def local_printer(root: Path, data: Path):
    source = root / "controller" / "spinpi.py"
    spec = importlib.util.spec_from_file_location("spinpi", source)
    if not spec or not spec.loader or not source.is_file():
        raise FileNotFoundError(source)
    pi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pi)
    pi.log = lambda *items: print(*items, file=sys.stderr)  # Keep stdout machine readable.
    sent: list[str] = []
    esp = SimpleNamespace(connected=True, version="0.8.11", send=sent.append)
    projector = SimpleNamespace(engine="angle", hz=60.0, size=(1280, 800), ok=True, err="")
    warm = SimpleNamespace(connected=True, left=lambda _: 0.0)
    data.mkdir()
    library = pi.Library(str(data), lambda: [])
    device = pi.Printer(esp, projector, library, str(data), 1280, 800, warm)

    class LocalHandler(pi.Handler):
        app = SimpleNamespace(lib=library, printer=device, proj=projector)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield printer_link.PrinterAddress("127.0.0.1", server.server_port), device, sent
        finally:
            server.shutdown()
            thread.join()


def check_protocol(root: Path, tmp: Path) -> dict:
    with local_printer(root, tmp / "data") as (address, device, sent):
        profile = printer_link.get_printer_profile(address)
        check(printer_link.can_confirm(profile), "This SpinPi cannot confirm on its screen")
        settings = printer_link.profile_settings(profile)
        canvas = CanvasGeometry(settings["projector_width"], settings["projector_height"], 4, -2)
        job = PrintJob("Проба", frames=360, fps=24.0, width=canvas.width, height=canvas.height,
                       printer={"profile_id": settings["profile_id"], "projector": {"vial_width_px": 96}},
                       offset_px=(canvas.offset_x, canvas.offset_y),
                       plan={"frame_exposure_total_s": 5.35 / 24, "exposure_tolerance_pct": 5.0})
        # A known moving pattern exercises all 360 positions and the real H.264 encoder.
        strip = np.zeros((64, 96), np.uint8)
        strip[8:-8, 24:36] = 192
        frames = [np.roll(strip, i % 96, axis=1) for i in range(job.frames)]
        video = tmp / "probe.mp4"
        worker = VideoExportWorker(frames, job.fps, str(video), canvas=canvas, for_spin=True,
                                   comment=mp4_comment(job))
        errors: list[str] = []
        worker.failed.connect(errors.append)
        worker.run()
        check(not errors, "\n".join(errors))
        path = tmp / "Проба.spin"
        write_spin(path, job, video, preview_png=preview_from_frame(strip))
        package = read_spin(path)
        check(package.read("video.mp4") == video.read_bytes(), "Packed video changed")
        target = upload_name(package.manifest)
        reply = printer_link.upload(address, str(path), target)
        name = reply["name"]
        check(name == target and reply["ok"] is True, "Printer did not confirm the submitted name")
        item, unpacked = device.lib.resolve("lib/" + name)
        check(item and item["format"] == "spin", "File could not be opened by SpinPi")
        check(Path(unpacked).read_bytes() == video.read_bytes(), "Unpacked video changed")
        capture = cv2.VideoCapture(str(unpacked))
        count = 0
        try:
            while True:
                ok, image = capture.read()
                if not ok:
                    break
                check(image.shape[:2] == (canvas.height, canvas.width), "Decoded dimensions changed")
                check(count < len(frames) and np.array_equal(image[:, :, 0], compose(frames[count], canvas)),
                      f"Frame {count} changed brightness, placement or order")
                count += 1
        finally:
            capture.release()
        check(count == job.frames, f"Expected {job.frames} frames, decoded {count}")
        plan = printer_link.get_plan(address, name)
        check(not plan.needs_review and not plan_blocker(plan), "Unexpected correction or mismatch")
        check(plan.turns == 5 and math.isclose(plan.time_s, 80.25) and math.isclose(plan.rpm, 20 / 5.35),
              f"Unexpected SpinPi plan {plan!r}")
        request = printer_link.start_print(address, name)
        check(request["state"] == "waiting_confirm", "Printer did not ask for confirmation")
        state = printer_link.get_state(address)
        check(printer_link.is_busy(state) and state["request"]["id"] == request["id"], "Request identity lost")
        check(not printer_link.changed_profile_fields(settings, state["settings"]),
              "Uncalibrated defaults mistaken for real measurements")
        check(any(line.startswith("ASK ") for line in sent), "No confirmation reached the screen")
        printer_link.cancel_request(address)
        state = printer_link.get_state(address)
        check(state["request"]["state"] == "cancelled" and not printer_link.is_busy(state),
              "Failed to cancel the pending request")
        check(device.job is None and not any(line.startswith("RPM ") for line in sent), "Motor command emitted")
        # The same bytes must not be approved silently after changing the hardware calibration.
        device.settings.update(calibrated=True, vial_px=150)
        changed = printer_link.get_plan(address, name)
        check(changed.vial_mismatch and bool(plan_blocker(changed)), "Missed a vial-width mismatch")
        device.settings["profile"]["irradiance_mw_cm2"] = 3.8
        drift = printer_link.changed_profile_fields(settings, printer_link.get_state(address)["settings"])
        check({"vial_width_px", "irradiance_mw_cm2"}.issubset(drift), "Missed a calibration change")
        return {"spinslicer": __version__, "spinpi": state["version"], "frames_decoded": count,
                "size": [canvas.width, canvas.height], "time_s": plan.time_s, "turns": plan.turns,
                "rpm": plan.rpm, "deviation_pct": plan.deviation_pct, "confirmed_by_user": False,
                "request": state["request"]["state"], "vial_mismatch_blocked": True,
                "changed_profile_fields": drift}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spinprinter", type=Path, help="Local SpinPrinter working tree")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="spinslicer-contract-") as directory:
        result = check_protocol(args.spinprinter.resolve(), Path(directory))
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
