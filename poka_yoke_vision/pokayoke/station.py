"""Camera + operator session: START opens the camera and inspects at low fps, STOP closes it and
writes the result file (JSON + annotated JPG + one CSV row).

One camera, one check at a time. Any number of screens can watch; only the screen that started a check
(it holds the session id) can finish it, and a second person is told whose check is running.
"""
from __future__ import annotations

import csv
import json
import platform
import shutil
import threading
import time
import uuid
from collections import Counter, deque
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

from . import reasons, scanner
from .audit import Audit
from .board import BoardLibrary
from .camera import Camera, CameraError, FileCamera      # noqa: F401  (FileCamera re-exported for tests / demo)
from .export import Exporter
from .files import read_json, slug, write_image, write_json
from .inspector import InspectionResult, Inspector, annotate, component_status, part_reasons, verdict
from .orderlog import OrderLog
from .orders import parse_order

PLAIN = ("OK", "MISSING", "SHORT", "EXTRA")


class Busy(RuntimeError):
    """Someone else is using the camera. Message says who and for which order."""


def _clean_launch(launch: dict | None) -> dict | None:
    """Launch context carried on every record (launch_id ties the result to an Ops Hub checklist step)."""
    if not launch or not (launch.get("launch_id") or launch.get("source")):
        return None
    keep = ("launch_id", "source", "step", "checklist", "model", "order")
    return {k: str(launch.get(k) or "")[:120] for k in keep}


def vote(history: list[InspectionResult], parts: list) -> InspectionResult:
    """Vote over the last pictures so a hand passing over the board doesn't flip the result."""
    last = history[-1]
    if not last.board_ok or not last.lighting_ok or len(history) == 1:
        return last                         # wrong board / bad light is shown as-is, never voted into a PASS
    frames = [r for r in history if r.board_ok and len(r.components) == len(last.components)]
    comps = []
    for i, c in enumerate(parts):
        # vote on (count, status) so a WRONG_PART / GLARE verdict survives the vote with its message
        key = Counter((r.components[i].found, r.components[i].status) for r in frames).most_common(1)[0][0]
        pick = next(r.components[i] for r in reversed(frames) if (r.components[i].found, r.components[i].status) == key)
        score = float(np.mean([r.components[i].score for r in frames]))
        plain = pick.status in PLAIN and not pick.variant and not pick.grid
        comps.append(component_status(c, pick.found, score, pick.why) if plain else replace(pick, score=round(score, 3)))
    bad = part_reasons(comps)
    return InspectionResult(last.board_id, True, last.match_score, not bad, comps, verdict(comps),
                            lighting=last.lighting, code="PARTS" if bad else "OK", reasons=bad, warnings=last.warnings)


class Station:
    def __init__(self, settings: dict, camera: Camera | None = None):
        self.s = settings
        self.lib = BoardLibrary(Path(settings["boards_dir"]))
        self.results_dir = Path(settings["results_dir"])
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.camera = camera or self.new_camera()
        self.mode = "idle"                    # idle | scan | preview | inspect | saving
        self.board_id: str | None = None
        self.inspector: Inspector | None = None
        self.job = {}
        self.history: deque[InspectionResult] = deque(maxlen=max(1, settings["stable_frames"]))
        self.latest: InspectionResult | None = None
        self.jpeg: bytes | None = None
        self.jpeg_seq = 0
        self.last_file: str | None = None
        self.last_record: dict | None = None
        self.error: str | None = None
        self._last_img = None
        self._pass_since: float | None = None
        self.scan_result = {"seq": 0, "at": 0.0, "codes": []}
        self._lookup_cache: dict[str, str | None] = {}
        self._lookup_t = 0.0
        self._wrong_since: float | None = None
        self._looks_like = ""
        self.learn = None                     # LearnSession while in guided learn mode
        self.started_at = time.time()
        self.log = OrderLog(self.results_dir / "order_log.db")
        self.audit = Audit(self.results_dir / "audit.jsonl", self.name)
        self.exporter = Exporter(settings, self.results_dir,
                                 lambda rid, st: self.log.set_export_status(rid.removesuffix("_QC"), st)) \
            if settings.get("export") else None
        self._lock = threading.Lock()         # guards the latest result / scan
        self._ctl = threading.RLock()         # one mode change at a time
        self._thread: threading.Thread | None = None

    @property
    def name(self) -> str:
        return self.s.get("station_name") or platform.node()

    def new_camera(self) -> Camera:
        s = self.s
        return Camera(s["camera_index"], s["width"], s["height"], s.get("focus"), s.get("camera_stale_seconds", 3))

    # ------------------------------------------------ board selection
    def select_board(self, board_id: str) -> None:
        board = self.lib.get(board_id)
        why = board.why_not_ready()
        if why:
            raise RuntimeError(why)
        self.inspector = Inspector(board)
        self.inspector.moved_warn = float(self.s.get("moved_warn", 0.03))
        self.board_id = board.board_id

    # ------------------------------------------------ camera lifecycle
    def _ensure_camera(self):
        if self.camera.read() is None:
            self.camera.open()

    def _halt(self, mode: str = "idle") -> None:
        """Loop finished and camera released."""
        self.mode = mode
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(timeout=5)
        self._thread = None
        self.camera.close()

    def _not_during_check(self) -> None:
        if self.mode == "inspect":
            j = self.job
            raise Busy(f"This station is busy: {j.get('operator') or 'someone'} is checking "
                       f"{j.get('order_ref') or 'a board'} ({self.board_id}). Finish or cancel that check first.")

    def _not_during_learn(self) -> None:
        if self.learn is not None and self.learn.step not in ("saved",):
            raise Busy(f"This station is busy: {self.learn.board.board_id} is being taught in Learn mode. "
                       f"Finish or cancel that first.")

    def scan(self, on: bool) -> None:
        """Camera as barcode scanner (order / model / QC badge). Stays open into verify or learn."""
        with self._ctl:
            if self.mode in ("inspect", "preview"):
                return
            if on:
                self._ensure_camera()
                self.mode = "scan"
                self._start_loop()
            elif self.mode == "scan":
                self._halt()

    def preview(self, on: bool) -> None:
        with self._ctl:
            if self.mode == "inspect":
                self._not_during_check()
            if on:                                 # from idle or scan (camera already open)
                self._ensure_camera()
                self.mode = "preview"
                self._start_loop()
            else:
                self._halt()

    def snapshot(self) -> np.ndarray:
        with self._ctl:
            opened_here = self.camera.read() is None
            self._ensure_camera()
            frame = self.camera.read()
            if opened_here and self.mode == "idle":
                self.camera.close()
            if frame is None:
                raise CameraError(self.camera.reason or "The camera gave no picture. Try again.")
            return frame

    # ------------------------------------------------ inspection session
    def start(self, board_id: str | None, order_ref: str = "", operator: str = "", launch: dict | None = None) -> None:
        with self._ctl:
            self._not_during_check()
            self._not_during_learn()
            if board_id:
                self.select_board(board_id)
            elif not self.s.get("qr_autoselect"):
                raise RuntimeError("No model picked. Scan the model barcode or pick it from the list.")
            else:
                self.inspector, self.board_id = None, None        # the label on the board decides
            order = parse_order(order_ref, self.s.get("order_types"), self.s.get("order_pattern")) if order_ref else \
                {"order_ref": "", "order_type": ""}
            launch = _clean_launch(launch)
            self._ensure_camera()                                 # may refuse: nothing is stamped as started then
            # Ops Hub ties the result to its order by the exact text it sent ("W274882 +additions")
            sent = " ".join((launch or {}).get("order", "").upper().split())
            ref = sent if launch and launch["launch_id"] and sent.startswith(order["order_ref"]) else order["order_ref"]
            self.job = {"order_ref": ref, "order_type": order["order_type"], "operator": operator.strip(),
                        "started": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "session_id": uuid.uuid4().hex, "launch": launch}
            with self._lock:
                self.history.clear()
                self.latest, self.last_file, self.error, self._pass_since = None, None, None, None
                self.last_record, self._last_img, self._wrong_since, self._looks_like = None, None, None, ""
            self._send_started()
            self.mode = "inspect"
            self._start_loop()

    def stop(self, session_id: str | None = None) -> dict | None:
        """Finish the check and write its result, exactly once however many screens or timers ask."""
        with self._ctl:
            if self.mode != "inspect":
                # auto-confirm got there first: hand back the record it wrote
                same = self.last_record and session_id and self.last_record["session_id"] == session_id
                return self.last_record if same else None
            if session_id and session_id != self.job.get("session_id"):
                self._not_during_check()
            # CONFIRM pressed on the first good picture: wait for the rest of the vote before calling it a PASS
            t0 = time.time()
            while self.latest is not None and self.latest.passed and not self.settled and time.time() - t0 < 4:
                time.sleep(0.05)
            self._halt("saving")                      # screens keep waiting until the result is on disk
            try:
                return self._write_result()
            except Exception as e:
                self.error = (f"The check finished but its result couldn't be saved: {e}. Free some disk space or tell "
                              f"your supervisor, then check the board again.")
                raise RuntimeError(self.error) from e
            finally:
                self.mode = "idle"

    def cancel(self, session_id: str | None = None) -> None:
        """Back to idle without writing a result (operator abort / leaving learn mode)."""
        with self._ctl:
            if self.mode == "inspect" and session_id and session_id != self.job.get("session_id"):
                self._not_during_check()
            if self.mode == "inspect":
                self.audit.add("check cancelled", self.job.get("operator", ""), self.job.get("order_ref", ""),
                               after={"board": self.board_id})
            self._halt()
            self.learn = None

    def _start_loop(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while self.mode in ("preview", "inspect", "scan"):
            t0 = time.time()
            period = 1.0 / max(0.2, float(self.s["scan_fps"] if self.mode == "scan" else self.s["fps"]))
            frame = self.camera.read()
            try:
                if frame is not None:
                    self._process(frame)
                    self.error = None
                else:
                    self._no_picture()
            except Exception as e:                        # keep the line running; say what broke
                self.error = f"The check hit an error: {e}. Cancel and start it again; if it repeats, tell your supervisor."
                with self._lock:
                    self.history.clear()                  # never let an earlier PASS stand on its own
                    self.latest = None
            if self.mode == "inspect" and self._auto_stop_due():
                threading.Thread(target=self.stop, args=(self.job["session_id"],), daemon=True).start()
                return
            time.sleep(max(0.0, period - (time.time() - t0)))

    def _no_picture(self):
        """Camera out mid-session: say so, and drop every earlier frame so it can't be confirmed as a PASS."""
        why = self.camera.reason or "The camera has stopped sending pictures."
        self.error = why
        if self.mode == "inspect":
            r = reasons.camera(why)
            with self._lock:
                self.history.clear()
                self._pass_since = None
                self.latest = InspectionResult(self.board_id or "", False, 0.0, False, [], "CHECK CAMERA - no picture",
                                               lighting_ok=False, code="CAMERA", reasons=[r])

    def _lookup(self, code: str) -> str | None:
        """Barcode -> board_id, cached so per-frame label checks don't re-read every board file."""
        if time.time() - self._lookup_t > 10:
            self._lookup_cache, self._lookup_t = {}, time.time()
        if code not in self._lookup_cache:
            self._lookup_cache[code] = self.lib.lookup(code)
        return self._lookup_cache[code]

    def _process(self, frame: np.ndarray):
        if self.mode == "scan":
            codes = scanner.decode(frame)
            if codes:
                with self._lock:
                    self.scan_result = {"seq": self.scan_result["seq"] + 1, "at": time.time(), "codes": [
                        {"text": c["text"], "format": c["format"]} for c in codes]}
            self._publish(scanner.draw(frame, codes, "SCANNER - hold barcode under camera"), keep=False)
            return
        auto = self.s.get("qr_autoselect")
        if self.mode == "preview" or (self.inspector is None and not auto):
            self._publish(frame)
            return
        other = None
        if auto or self.s.get("board_labels", True):     # any barcode/QR on the board that maps to a board
            for c in scanner.decode(frame, retry=self.inspector is None):
                bid = self._lookup(c["text"])
                if bid and bid != self.board_id:
                    if self.inspector is None:
                        self.select_board(bid)
                    else:
                        other = bid                      # label says a different board than the one selected
                    break
        if self.inspector is None:
            self._publish(frame, "Show board label to camera")
            return
        res, view = self.inspector.inspect(frame, board_ok_override=False if other else None)
        if other and res.code == "WRONG_BOARD":
            res.reasons[0]["why"] = f"The label on this board says {other}, but {self.board_id} was picked."
        elif res.code in ("WRONG_BOARD", "BOARD_NOT_FOUND"):
            self._name_the_board(frame, res)
        else:
            self._wrong_since, self._looks_like = None, ""
        with self._lock:
            self.history.append(res)
            self.latest = self._stable()
            shown = self.latest
        self._publish(annotate(view, shown))

    def _name_the_board(self, frame: np.ndarray, res: InspectionResult) -> None:
        """After 2 s of wrong board, work out which taught board it is and say so."""
        now = time.time()
        if self._wrong_since is None:
            self._wrong_since = now
        elif now - self._wrong_since > 2:
            from .identify import identify
            best = identify(self.lib, frame, skip=self.board_id)
            self._looks_like, self._wrong_since = best or "", now + 8          # then only every 10 s
        if self._looks_like:
            res.message = f"WRONG BOARD - this looks like {self._looks_like}"
            res.reasons[0].update(what=res.message, why=f"It matches the taught photo of {self._looks_like}, not "
                                  f"{self.board_id}.", do=f"Put the {self.board_id} board down, or go back and pick "
                                                          f"{self._looks_like}.")

    def _publish(self, img: np.ndarray, text: str | None = None, keep: bool = True):
        if text:
            img = img.copy()
            cv2.putText(img, text, (12, 36), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            self.jpeg = buf.tobytes()
            self.jpeg_seq += 1
            if keep:
                self._last_img = img

    def _stable(self) -> InspectionResult:
        return vote(list(self.history), self.inspector.board.components)

    @property
    def settled(self) -> bool:
        """Enough pictures in a row to trust the result."""
        return len(self.history) == self.history.maxlen

    def _auto_stop_due(self) -> bool:
        secs = float(self.s.get("auto_stop_pass_seconds", 0))
        if secs <= 0 or self.latest is None:
            return False
        if self.latest.passed and self.settled:
            self._pass_since = self._pass_since or time.time()
            return time.time() - self._pass_since >= secs
        self._pass_since = None
        return False

    # ------------------------------------------------ output
    def _write_result(self) -> dict:
        rec, path = self.write_record(self.job, self.board_id, self.inspector.board.version if self.inspector else None,
                                      self.latest, self._last_img, self.settled)
        self.last_file, self.last_record = str(path), rec
        return rec

    def write_record(self, job: dict, board_id: str | None, version: int | None, res: InspectionResult | None,
                     img: np.ndarray | None, settled: bool = True, station: str = "") -> tuple[dict, Path]:
        """Save one finished check: result file, picture, order log, spreadsheet, send queue."""
        now = datetime.now().astimezone()        # timezone-aware: Ops Hub stores timestamptz
        if res is not None and res.passed and not settled:
            res = InspectionResult(res.board_id, False, 0.0, False, [], "Not enough clear pictures to confirm",
                                   lighting_ok=False, code="NOT_CHECKED", reasons=[reasons.NOT_CHECKED])
        # an image not fit to judge (too dark, glare, covered lens) is recorded as NO_RESULT, not FAIL
        vision = "NO_RESULT" if res is None or not res.lighting_ok else ("PASS" if res.passed else "FAIL")
        why = [] if vision == "PASS" else (res.reasons if res and res.reasons else [reasons.NOT_CHECKED])
        station = station or self.name
        # station + part of the session id: two stations finishing the same order in the same second can't collide
        stem = "_".join(slug(x) for x in (job.get("order_ref"), board_id or "unknown", station,
                                          f"{now:%Y%m%d-%H%M%S}", job.get("session_id", "")[:4]) if x)
        launch = job.get("launch")
        record = {
            "record_id": stem,
            "event": "completed",
            "launch_id": (launch or {}).get("launch_id") or None,
            "launch": launch,
            "session_id": job.get("session_id"),
            "station": station,
            "order_ref": job.get("order_ref", ""),
            "order_type": job.get("order_type", ""),
            "board_id": board_id,
            "board_version": version,
            "operator": job.get("operator", ""),
            "started": job.get("started"),
            "finished": now.isoformat(timespec="seconds"),
            "vision_result": vision,
            "result": vision,                      # final result; becomes QC_CONFIRMED after secondary QC
            "reasons": why,                        # exactly why it isn't a PASS: what / why / do
            "warnings": res.warnings if res else [],
            "qc": None,
            "operator_prompt": self.s["pass_message"] if vision == "PASS" else self.s["fail_message"],
            "inspection": None if res is None else res.to_dict(),
        }
        day = self.results_dir / now.strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        if img is not None:
            write_image(day / f"{stem}.jpg", img)
            record["image"] = f"{stem}.jpg"
        path = day / f"{stem}.json"
        self._save(record, path)
        return record, path

    def _record(self, record_id: str | None) -> tuple[dict, Path]:
        """The check to confirm: the one on screen, or any earlier one from the order log (survives a restart)."""
        if record_id and (not self.last_record or self.last_record["record_id"] != record_id):
            row = self.log.get(record_id)
            if row is None:
                raise RuntimeError(f"There is no check {record_id} on this station")
            path = Path(row["json_path"])
            if not path.exists():
                raise RuntimeError(f"The result file for {record_id} is no longer on this station ({path})")
            return read_json(path), path
        if self.last_record is None:
            raise RuntimeError("There is no check to confirm. Open the order log and pick the check to confirm.")
        return self.last_record, Path(self.last_file)

    def qc_confirm(self, qc_by: str, note: str = "", record_id: str | None = None) -> dict:
        """Secondary QC physically checked a board the camera could not confirm."""
        with self._ctl:
            rec, path = self._record(record_id)
            if rec["result"] == "PASS":
                raise RuntimeError("Board already passed - no QC override needed")
            if rec["result"] == "QC_CONFIRMED":
                raise RuntimeError(f"Already confirmed by {rec['qc']['by']} at {rec['qc']['at'][11:16]}")
            qc_by = qc_by.strip()[:40]
            if not qc_by:
                raise RuntimeError("QC initials required")
            if self.s.get("qc_must_differ", True) and qc_by.lower() == (rec.get("operator") or "").strip().lower():
                raise RuntimeError(f"Secondary QC must be a different person to the operator ({rec['operator']})")
            before = rec["result"]
            rec["qc"] = {"by": qc_by, "note": note.strip()[:500], "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                         "statement": "Physically confirmed by secondary QC"}
            rec["result"] = "QC_CONFIRMED"
            rec["event"] = "qc_confirmed"
            rec["operator_prompt"] = f"Physically confirmed by secondary QC ({qc_by}) - {self.s['pass_message']}"
            self.last_file = str(path)
            self.last_record = rec
            self._save(rec, path, suffix="_QC")
            self.audit.add("qc confirmed", qc_by, rec["record_id"], before, "QC_CONFIRMED", note.strip())
            return rec

    def _targets(self, record: dict) -> list[str]:
        """Where this record can actually go. Ops Hub only accepts a launched check (launch_id) or a
        keyed one, so a standalone check with no key isn't queued to retry forever."""
        if self.exporter is None:
            return []
        wh = (self.s.get("export") or {}).get("webhook", {})
        return [t for t in self.exporter.targets()
                if not (t == "webhook" and (not record.get("order_ref") or
                                            (not wh.get("token") and not record.get("launch_id"))))]

    def _send_started(self) -> None:
        """'Order logged / check started' stamp to the webhook (Ops Hub) as soon as verify begins."""
        wh = (self.s.get("export") or {}).get("webhook", {})
        if self.exporter is None or not wh.get("enabled") or not wh.get("send_started", True) or not self.job["order_ref"]:
            return
        if not wh.get("token") and not (self.job.get("launch") or {}).get("launch_id"):
            return                                   # standalone check, no key: Ops Hub would refuse it
        ev = {"event": "started", "record_id": f"{self.job['session_id']}_started",
              "session_id": self.job["session_id"], "station": self.name,
              "order_ref": self.job["order_ref"], "order_type": self.job["order_type"], "board_id": self.board_id,
              "operator": self.job["operator"], "started": self.job["started"],
              "launch_id": (self.job.get("launch") or {}).get("launch_id") or None, "launch": self.job.get("launch")}
        p = write_json(self.results_dir / "outbox" / "events" / f"{ev['record_id']}.json", ev)
        self.exporter.enqueue(ev, p, None, only=["webhook"])

    def _save(self, record: dict, json_path: Path, suffix: str = "") -> None:
        """JSON file + CSV audit row + order log + export queue."""
        write_json(json_path, record)
        image_path = json_path.with_name(record["image"]) if record.get("image") else None
        why = record.get("reasons") or []
        probs = reasons.summary(why)
        qc = record["qc"] or {}
        self._csv([qc.get("at") or record["finished"], record["station"], record["order_ref"],
                   record["order_type"], record["board_id"], record["operator"], record["vision_result"],
                   record["result"], qc.get("by", ""), qc.get("note", ""), probs, str(json_path)])

        # log row first, so a fast background send can't be overwritten by a stale "queued" status
        targets = self._targets(record)
        export = "queued" if targets else (
            "not sent: standalone check (no Ops Hub launch, no ingest key)"
            if self.exporter is not None and self.exporter.targets() else "not configured")
        self.log.upsert({**record, "qc_by": qc.get("by"), "qc_note": qc.get("note"), "qc_at": qc.get("at"),
                         "final_result": record["result"], "problems": probs, "json_path": str(json_path),
                         "image_path": str(image_path) if image_path else "", "export_status": export,
                         "source": (record.get("launch") or {}).get("source", ""),
                         "reasons": json.dumps(why, ensure_ascii=False)})
        if export == "queued":
            # QC update goes out as its own file so the original camera record is never overwritten downstream
            out = json_path
            if suffix:
                out = write_json(json_path.with_name(json_path.stem + suffix + ".json"), record)
            self.exporter.enqueue({**record, "record_id": record["record_id"] + suffix}, out,
                                  None if suffix else image_path, only=targets)

    def _csv(self, row: list) -> None:
        """Spreadsheet copy of the log. Excel locks an open file, which must not stop the check being saved."""
        path = self.results_dir / "inspections.csv"
        head = ["finished", "station", "order_ref", "order_type", "board_id", "operator",
                "vision_result", "result", "qc_by", "qc_note", "problems", "file"]
        safe = ["'" + v if isinstance(v, str) and v[:1] in "=+-@" else v for v in row]     # no formulas from typed text
        for p in (path, path.with_name("inspections_while_open.csv")):
            try:
                new = not p.exists()
                with p.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(head)
                    w.writerow(safe)
                return
            except PermissionError:
                continue

    def tidy(self) -> int:
        """Remove result days older than keep_days (their rows stay in the order log)."""
        keep = int(self.s.get("keep_days") or 0)
        if keep <= 0:
            return 0
        limit, n = (datetime.now() - timedelta(days=keep)).strftime("%Y-%m-%d"), 0
        for d in self.results_dir.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"):
            if d.is_dir() and d.name < limit:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        for sub in ("sent", "payload", "events"):
            for f in (self.results_dir / "outbox" / sub).glob("*.json"):
                if f.stat().st_mtime < time.time() - min(keep, 30) * 86400 and \
                        not (self.results_dir / "outbox" / "pending" / f.name).exists() and \
                        not (self.results_dir / "outbox" / "failed" / f.name).exists():
                    f.unlink(missing_ok=True)
        return n

    def status(self) -> dict:
        with self._lock:
            rec = self.last_record
            res = self.latest
            return {
                "mode": self.mode,
                "board_id": self.board_id,
                "job": self.job,
                "result": None if res is None else res.to_dict(),
                "settled": self.settled,
                "last_file": self.last_file,
                "last_image": self.last_file and "/results/" + "/".join(Path(self.last_file).with_suffix(".jpg").parts[-2:]),
                "last_record_id": rec and rec["record_id"],
                "last_result": rec and rec["result"],
                "last_reasons": (rec and rec.get("reasons")) or [],
                "prompt": rec and rec["operator_prompt"],
                "qc": rec and rec["qc"],
                "error": self.error,
            }
