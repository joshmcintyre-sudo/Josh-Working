"""Local web app: runs on the inspection PC, used in a browser on the station monitor.

    python -m pokayoke.app     -> http://127.0.0.1:8080        check boards
                                  http://127.0.0.1:8080/teach  engineer: build / tune boards
                                  http://127.0.0.1:8080/setup  camera, station name, keys, health
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import logging
import logging.handlers
import os
import re
import secrets as pysecrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import cv2
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_from_directory, session
from werkzeug.exceptions import HTTPException

from . import health, reasons, scanner
from .board import Component
from .camera import CameraError, FileCamera, probe
from .config import DEFAULTS, ROOT, VERSION, SecretStore, check_pin, hash_pin, load_settings, save_local
from .config import merge as _merge                       # noqa: F401  (used by tests)
from .inspector import Inspector, annotate
from .learn import LearnSession, propose_outline
from .orders import clean_model, parse_order
from .shared import Shared
from .station import Busy, Station

log = logging.getLogger("pokayoke")
PIN_MINUTES = 30


def _secret_key(settings: dict) -> bytes:
    """Signs the engineer sign-in cookie. Kept in the data folder so a restart doesn't sign people out."""
    folder = settings.get("data_dir")
    if not folder:
        return pysecrets.token_bytes(32)
    p = Path(folder) / ".session-key"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(pysecrets.token_bytes(32))
    return p.read_bytes()


def create_app(station: Station, shared: Shared | None = None, phone=None) -> Flask:
    app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
    app.secret_key = _secret_key(station.s)
    app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True, MAX_CONTENT_LENGTH=40 * 1024 * 1024,
                      SESSION_COOKIE_NAME="pokayoke")
    st = station
    pin_fails = {"n": 0, "until": 0.0}

    # ---------------- every failure is JSON with a reason a person can act on
    def err(msg, code=400, **extra):
        return jsonify({"error": str(msg), **extra}), code

    @app.errorhandler(Exception)
    def oops(e):
        if isinstance(e, HTTPException):
            if request.path.startswith("/api/"):
                return err(e.description or e.name, e.code)
            return e
        if isinstance(e, Busy):
            return err(e, 409, code="BUSY")
        if isinstance(e, FileNotFoundError) and request.path.startswith("/api/boards"):
            return err(e, 404)
        if isinstance(e, (CameraError, ValueError, KeyError, RuntimeError, OSError)):
            if not isinstance(e, (CameraError, RuntimeError, ValueError)):
                log.exception("request failed: %s", request.path)
            return err(e)
        log.exception("unexpected error: %s", request.path)
        return err(f"The station program hit an unexpected error ({type(e).__name__}: {e}). It is saved in the log on the "
                   f"Setup page.", 500)

    @app.before_request
    def guard():
        """Only pages served by this station may drive it: a web page open in another tab can't."""
        host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in {"127.0.0.1", "localhost", "::1", str(st.s.get("host", "")).lower()}:
            return err("This station only answers on its own PC (http://127.0.0.1).", 403)
        if request.method in ("POST", "PUT", "DELETE"):
            origin = request.headers.get("Origin")
            if origin and urllib.parse.urlsplit(origin).netloc != request.host:
                return err("Refused: this request came from another web page, not this station's own screen.", 403)

    @app.after_request
    def headers(r):
        r.headers.setdefault("X-Content-Type-Options", "nosniff")
        r.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        r.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/api/"):
            r.headers.setdefault("Cache-Control", "no-store")
        return r

    def body() -> dict:
        b = request.get_json(force=True, silent=True)
        return b if isinstance(b, dict) else {}

    # ---------------- engineer sign-in (only when a PIN is set)
    def engineer() -> str:
        """Who is making this change. Aborts with need=pin when a PIN is set and nobody is signed in."""
        if not st.s.get("engineer_pin"):
            return session.get("eng") or "engineer (no PIN set)"
        if session.get("eng") and time.time() - session.get("eng_at", 0) < PIN_MINUTES * 60:
            session["eng_at"] = time.time()
            return session["eng"]
        abort(Response(json.dumps({"error": "Teaching and setup need the engineer PIN.", "need": "pin"}), 401,
                       mimetype="application/json"))

    @app.post("/api/engineer")
    def engineer_in():
        b = body()
        who = str(b.get("name", "")).strip()[:40]
        if time.time() < pin_fails["until"]:
            return err(f"Too many wrong PINs. Try again in {pin_fails['until'] - time.time():.0f} s.", 429)
        if not who:
            return err("Enter your name or initials, so the change log shows who did it.")
        if not check_pin(str(b.get("pin", "")), st.s.get("engineer_pin")):
            pin_fails["n"] += 1
            if pin_fails["n"] >= 5:
                pin_fails.update(n=0, until=time.time() + 60)
            st.audit.add("engineer PIN refused", who)
            return err("Wrong PIN. If it has been lost, delete the engineer_pin lines from station.json in the data folder.", 403)
        pin_fails["n"] = 0
        session.update(eng=who, eng_at=time.time())
        st.audit.add("engineer signed in", who)
        return jsonify({"ok": True, "name": who})

    @app.post("/api/engineer/out")
    def engineer_out():
        session.clear()
        return jsonify({"ok": True})

    # ---------------- pages
    def page(name, **kw):
        return render_template(name, station=st.name, version=VERSION, eng=session.get("eng", ""), **kw)

    @app.get("/")
    def operator():
        if not st.s.get("configured", True):
            return redirect("/setup?first=1")
        return page("operator.html", launch=None)

    def source_of(url: str) -> tuple[str, str] | None:
        """(origin, name) when this web app may launch the station and be returned to, else None."""
        p = urllib.parse.urlparse(url or "")
        origin = f"{p.scheme}://{p.netloc}".lower() if p.scheme in ("http", "https") and p.netloc else ""
        for pat, name in {**{o: "Ops Hub" for o in st.s.get("ops_hub_origins", [])}, **st.s.get("launch_origins", {})}.items():
            if origin and fnmatch.fnmatch(origin, pat.lower()):
                return origin, name
        return None

    @app.get("/launch")
    def launch():
        """Opened by a button on another screen (Ops Hub checklist, Production Controls, ...):
        /launch?order=W234566&model=<assembly item>&operator=JM&return=<that page's address>
        Ops Hub also sends launch_id, checklist and step, so the result lands on that checklist step."""
        a = request.args
        ret = a.get("return", "")
        src = source_of(ret)
        lid = re.sub(r"[^A-Za-z0-9-]", "", a.get("launch_id", ""))[:64]
        name = src[1] if src else ("Ops Hub" if lid else "another screen")
        try:
            order = parse_order(a.get("order", ""), st.s["order_types"], st.s["order_pattern"])
        except ValueError as e:
            return page("operator.html", launch={"error": str(e), "source": name})
        raw_model = a.get("model", "")
        info = {
            "launch_id": lid, "order": " ".join(a.get("order", "").upper().split())[:60], "order_ref": order["order_ref"],
            "model": clean_model(raw_model, st.s.get("no_model_values")),
            "operator": a.get("operator", "").strip()[:40], "step": a.get("step", "").strip()[:120],
            "checklist": a.get("checklist", "").strip()[:120], "return_url": ret if src else "", "source": name,
            "note": "" if src or not ret else "The return link was ignored: that web address isn't on this station's list "
                                              "(launch_origins in settings.json).",
        }
        if raw_model.strip() and not info["model"]:
            info["note"] = f"{name} sent \"{raw_model.strip()[:40]}\" instead of a model, so pick the model here."
        return page("operator.html", launch=info)

    @app.route("/api/ping", methods=["GET", "OPTIONS"])
    def ping():
        """Lets an allowed web app check the station is running before launching it (CORS + Private Network Access)."""
        src = source_of(request.headers.get("Origin", ""))
        resp = jsonify({"ok": True, "app": "pokayoke", "station": st.name, "mode": st.mode, "version": VERSION}) \
            if request.method == "GET" else Response(status=204)
        if src:
            resp.headers["Access-Control-Allow-Origin"] = src[0]
            resp.headers["Access-Control-Allow-Methods"] = "GET"
            resp.headers["Access-Control-Allow-Private-Network"] = "true"
            resp.headers["Access-Control-Allow-Local-Network"] = "true"
            resp.headers["Vary"] = "Origin"
        return resp

    @app.get("/teach")
    def teach():
        return page("teach.html")

    @app.get("/log")
    def log_page():
        return page("log.html")

    @app.get("/setup")
    def setup_page():
        return page("setup.html", first=request.args.get("first") == "1")

    # ---------------- live picture (fetched one at a time by the page: no endless streams to run out of threads)
    @app.get("/api/frame.jpg")
    def frame():
        if st.jpeg is None or request.args.get("after") == str(st.jpeg_seq):
            return Response(status=204)
        return Response(st.jpeg, mimetype="image/jpeg", headers={"X-Seq": str(st.jpeg_seq)})

    # ---------------- operator
    @app.get("/api/status")
    def status():
        return jsonify(st.status())

    @app.post("/api/start")
    def start():
        b = body()
        st.start(b.get("board_id") or None, b.get("order_ref", ""), b.get("operator", ""), b.get("launch"))
        return jsonify(st.status())

    @app.post("/api/stop")
    def stop():
        rec = st.stop(body().get("session_id"))
        return jsonify(rec) if rec else err("There is no check running to finish. Start the check again.", 409)

    @app.get("/api/order")
    def order():
        o = parse_order(request.args.get("code", ""), st.s["order_types"], st.s["order_pattern"])
        o["history"] = [r for r in st.log.query(q=o["order_ref"], limit=10)]
        return jsonify(o)

    @app.post("/api/qc")
    def qc():
        b = body()
        return jsonify(st.qc_confirm(str(b.get("qc_by", "")), str(b.get("note", "")), b.get("record_id")))

    @app.get("/api/log")
    def log_api():
        try:
            limit = int(request.args.get("limit", 200))
        except ValueError:
            limit = 200
        rows = st.log.query(request.args.get("q", ""), request.args.get("result", ""), limit)
        for r in rows:
            p = Path(r["image_path"] or "")
            r["image_url"] = f"/results/{p.parent.name}/{p.name}" if r["image_path"] and p.exists() else ""
            r["reasons"] = json.loads(r["reasons"]) if r.get("reasons") else []
        return jsonify(rows)

    @app.get("/api/audit")
    def audit_api():
        return jsonify(st.audit.tail(300))

    @app.post("/api/export/flush")
    def export_flush():
        if st.exporter is None or not st.exporter.targets():
            return err("Sending is switched off on this station, so there is nothing to send.")
        n = st.exporter.resend_failed()
        st.exporter.flush()
        return jsonify({"ok": True, "requeued": n, **st.exporter.health()})

    @app.post("/api/scan")
    def scan_onoff():
        st.scan(bool(body().get("on")))
        return jsonify({"mode": st.mode, "engine": scanner.available()})

    @app.get("/api/scan")
    def scan_read():
        """Latest camera barcode read. Each code is tagged as an order and/or a known model board."""
        r = dict(st.scan_result)
        codes = []
        for c in r["codes"]:
            try:
                found = parse_order(c["text"], st.s["order_types"], st.s["order_pattern"])
            except ValueError:
                found = None
            codes.append({**c, "order": found, "board_id": st.lib.lookup(c["text"])})
        return jsonify({"seq": r["seq"], "age": round(time.time() - r["at"], 2) if r["at"] else None,
                        "codes": codes, "mode": st.mode, "engine": scanner.available(), "error": st.error})

    @app.get("/api/config")
    def config():
        return jsonify({**{k: st.s[k] for k in ("camera_scan", "camera_scan_auto", "station_name")},
                        "pin": bool(st.s.get("engineer_pin")), "phone": bool(phone and phone.running),
                        "archive": bool(st.s.get("archive_dir"))})

    @app.post("/api/cancel")
    def cancel():
        st.cancel(body().get("session_id"))
        return jsonify(st.status())

    @app.get("/api/lookup")
    def lookup():
        """Scanned model barcode -> board. taught = has parts + reference so it can be verified."""
        code = request.args.get("code", "")
        bid = st.lib.lookup(code)
        if not bid:
            return jsonify({"code": code, "board_id": None, "taught": False,
                            "why": f"No board on this station is called \"{code}\"."})
        b = st.lib.get(bid)
        why = b.why_not_ready()
        return jsonify({"code": code, "board_id": bid, "name": b.name, "product_line": b.product_line,
                        "taught": not why, "why": why, "parts": len(b.components), "updated_at": b.updated_at,
                        "updated_by": b.updated_by})

    # ---------------- guided learn mode
    def learn_state():
        if st.learn is None:
            return err("Learn mode isn't running (it was cancelled, or the station restarted). Start it again.", 409)
        return jsonify(st.learn.state())

    @app.post("/api/learn/start")
    def learn_start():
        who = engineer()
        b = body()
        code = str(b.get("code") or b.get("board_id") or "").strip()
        with st._ctl:
            st._not_during_check()
            st._not_during_learn()
            bid = st.lib.lookup(code)
            if not bid:
                bid = st.lib.create(code, b.get("name", ""), b.get("product_line", ""), by=who).board_id
                st.audit.add("board created", who, bid)
            board = st.lib.get(bid)
            if code and code.lower() != bid.lower() and code not in board.barcodes:
                board.barcodes.append(code)          # remember the scanned model barcode for next time
            st.cancel()
            st.preview(True)
            st.learn = LearnSession(board, b.get("repeats") or st.s["learn_repeats"], by=f"{who} @ {st.name}")
        return learn_state()

    @app.get("/api/learn/state")
    def learn_get():
        return learn_state()

    @app.post("/api/learn/<action>")
    def learn_action(action):
        who = engineer()
        L = st.learn
        if L is None:
            return learn_state()
        b = body()
        if action == "capture":
            L.capture(st.snapshot())
        elif action == "outline":
            L.set_outline(b.get("points"))
        elif action == "part":
            L.name_part(str(b.get("label", "")), str(b.get("part_number", "")), int(b.get("qty") or 1),
                        b.get("material", "auto"), b.get("alt_materials") or [], b.get("roi"),
                        b.get("layout", "auto"), int(b.get("rows") or 0), int(b.get("cols") or 0))
        elif action in ("retry", "undo", "parts_done"):
            getattr(L, action)()
        elif action == "save":
            if L.step != "done":
                return err("Learning isn't finished: take all the reference pictures first.")
            before = {"version": L.board.version, "parts": len(L.board.components)}
            board = L.commit()
            st.audit.add("board taught", who, board.board_id, before,
                         {"version": board.version, "parts": [f"{c.expected_count} x {c.label}" for c in board.components]})
            st.learn = None
            st.cancel()
            return jsonify({"step": "saved", "board_id": board.board_id, "notes": L.notes,
                            "message": "Board saved - load a finished board and VERIFY"})
        else:
            abort(404)
        return learn_state()

    @app.get("/api/learn/image.jpg")
    def learn_image():
        img = st.learn.image(raw=request.args.get("raw") == "1") if st.learn else None
        if img is None:
            abort(404)
        return Response(cv2.imencode(".jpg", img)[1].tobytes(), mimetype="image/jpeg")

    @app.get("/results/<path:p>")
    def results(p):
        if Path(p).suffix.lower() not in (".jpg", ".json"):
            abort(404)
        return send_from_directory(st.results_dir, p)

    # ---------------- boards (teach)
    @app.get("/api/boards")
    def boards():
        return jsonify(st.lib.summary())

    @app.post("/api/boards")
    def new_board():
        who = engineer()
        b = body()
        board = st.lib.create(str(b.get("board_id", "")), b.get("name", ""), b.get("product_line", ""), by=f"{who} @ {st.name}")
        st.audit.add("board created", who, board.board_id)
        return jsonify({"board_id": board.board_id})

    @app.get("/api/boards/<bid>")
    def get_board(bid):
        b = st.lib.get(bid)
        return jsonify({**b.to_dict(), "why": b.why_not_ready()})

    def reload_board(b):
        if st.board_id == b.board_id and st.mode != "inspect" and b.taught:
            st.select_board(b.board_id)

    @app.put("/api/boards/<bid>")
    def save_board(bid):
        who = engineer()
        b = st.lib.get(bid)
        d = body()
        before = {"version": b.version, "parts": [f"{c.expected_count} x {c.label}" for c in b.components]}
        b.name = str(d.get("name", b.name))[:120]
        b.product_line = str(d.get("product_line", b.product_line))[:120]
        b.align = bool(d.get("align", b.align))
        b.min_match_score = min(0.95, max(0.1, float(d.get("min_match_score", b.min_match_score))))
        b.barcodes = [str(x).strip()[:120] for x in d.get("barcodes", b.barcodes) if str(x).strip()]
        if "outline" in d:
            b.outline = [[int(x), int(y)] for x, y in d["outline"]] if d["outline"] else None
        b.components = [Component.from_dict(c) for c in d.get("components", [])]
        notes = Inspector(b).calibrate() if b.refs() else []
        b.save(f"{who} @ {st.name}")
        st.audit.add("board changed", who, b.board_id, before,
                     {"version": b.version, "parts": [f"{c.expected_count} x {c.label}" for c in b.components]})
        reload_board(b)
        return jsonify({"ok": True, "notes": notes, "version": b.version})

    @app.post("/api/boards/<bid>/capture/<kind>")
    def capture(bid, kind):
        who = engineer()
        if kind not in ("empty", "ref"):
            abort(404)
        b = st.lib.get(bid)
        frame = st.snapshot()
        name = b.set_empty(frame) if kind == "empty" else b.add_reference(frame)
        if not b.outline:
            b.outline = propose_outline(frame)
        b.save(f"{who} @ {st.name}")
        st.audit.add(f"board picture added ({kind})", who, b.board_id, after=name)
        return jsonify({"saved": name})

    @app.delete("/api/boards/<bid>/refs")
    def clear_refs(bid):
        who = engineer()
        b = st.lib.get(bid)
        before, b.reference_images = b.reference_images, []       # files stay: earlier versions can be restored
        b.save(f"{who} @ {st.name}")
        st.audit.add("board pictures cleared", who, b.board_id, before, [])
        return jsonify({"ok": True})

    @app.get("/api/boards/<bid>/image/<name>")
    def board_image(bid, name):
        return send_from_directory(st.lib.get(bid).folder, name)

    @app.get("/api/boards/<bid>/label.svg")
    def board_label(bid):
        """QR label to stick on the board: the camera reads it, so the wrong board can never be checked."""
        import segno
        b = st.lib.get(bid)
        qr = segno.make(b.board_id, error="m", micro=False)
        return Response(qr.svg_inline(scale=6, border=4), mimetype="image/svg+xml")

    @app.get("/label/<bid>")
    def label_page(bid):
        return page("label.html", board=st.lib.get(bid))

    @app.post("/api/boards/<bid>/test")
    def test_board(bid):
        """One-shot check of the current camera view against this board (no result file)."""
        b = st.lib.get(bid)
        why = b.why_not_ready()
        if why:
            return err(why)
        res, view = Inspector(b).inspect(st.snapshot())
        st._publish(annotate(view, res), keep=False)
        return jsonify(res.to_dict())

    @app.post("/api/preview")
    def preview():
        st.preview(bool(body().get("on")))
        return jsonify({"mode": st.mode})

    # ---------------- setup + health
    @app.get("/api/health")
    def health_api():
        return jsonify({"station": st.name, "version": VERSION, "mode": st.mode, "error": st.error,
                        "checks": health.report(st, shared, phone)})

    @app.get("/api/setup")
    def setup_get():
        s = st.s
        cams = {k: s[k] for k in ("camera_index", "width", "height", "focus")}
        return jsonify({"station_name": s["station_name"], **cams, "shared_dir": s.get("shared_dir", ""),
                        "archive_dir": s.get("archive_dir", ""), "has_pin": bool(s.get("engineer_pin")),
                        "has_key": bool(s["export"].get("webhook", {}).get("token")), "data_dir": s.get("data_dir", ""),
                        "phone": phone.info() if phone else {"enabled": False}, "configured": s.get("configured", True)})

    @app.post("/api/setup/cameras")
    def setup_cameras():
        engineer()
        with st._ctl:
            st._not_during_check()
            st._halt()
            found = probe()
        for c in found:
            f = c.pop("frame")
            if f is not None:
                k = 480 / f.shape[1]
                c["jpeg"] = "data:image/jpeg;base64," + base64.b64encode(
                    cv2.imencode(".jpg", cv2.resize(f, None, fx=k, fy=k, interpolation=cv2.INTER_AREA))[1]).decode()
        return jsonify({"cameras": found, "why": "" if found else
                        "Windows can't see any camera. Plug the webcam straight into the PC (not a hub), wait 10 s and press "
                        "Find cameras again. Still nothing: Windows Settings > Privacy > Camera must allow desktop apps."})

    @app.post("/api/setup")
    def setup_save():
        who = engineer()
        b = body()
        ch: dict = {}
        if "station_name" in b:
            name = re.sub(r"[^A-Za-z0-9 _.-]", "", str(b["station_name"])).strip()[:40]
            if not name:
                return err("Give this station a name, e.g. CANOPY-1. Each station needs its own.")
            ch["station_name"] = name
        if "camera_index" in b:
            ch["camera_index"] = int(b["camera_index"])
        for k in ("shared_dir", "archive_dir"):
            if k in b:
                p = str(b[k]).strip().strip('"')
                if p and not Path(p).is_dir():
                    return err(f"The folder {p} doesn't exist or can't be reached from this PC. Open it in File Explorer, "
                               f"copy its address from the bar at the top and paste it here.")
                ch[k] = p
        if "engineer_pin" in b:
            ch["engineer_pin"] = hash_pin(str(b["engineer_pin"])) if b["engineer_pin"] else None
        if "phone_enabled" in b:
            ch["phone"] = {"enabled": bool(b["phone_enabled"])}
        hide = {"engineer_pin"}
        before = {k: ("set" if st.s.get(k) else "not set") if k in hide else st.s.get(k) for k in ch}
        save_local(st.s, ch)
        st.audit.station = st.name
        st.audit.add("setup changed", who, "station.json", before, {k: ("set" if v else "removed") if k in hide else v
                                                                    for k, v in ch.items()})
        if "camera_index" in ch and not isinstance(st.camera, FileCamera):
            with st._ctl:
                st._not_during_check()
                st._halt()
                st.camera = st.new_camera()
        if "engineer_pin" in ch and ch["engineer_pin"]:
            session.update(eng=session.get("eng") or "setup", eng_at=time.time())
        if "phone" in ch and phone:
            phone.apply()
        if shared and "shared_dir" in ch:
            threading.Thread(target=lambda: (shared.sync(), shared.backup_if_due()), daemon=True).start()
        return jsonify({"ok": True})

    @app.post("/api/setup/focus")
    def setup_focus():
        """Lock the focus where it is now (fixed camera), or give it back to autofocus."""
        who = engineer()
        if body().get("lock"):
            st.preview(True)
            time.sleep(1.0)
            f = st.camera.current_focus()
            if f is None:
                return err("This camera doesn't report its focus, so it can't be locked from here. Use the maker's app (e.g. "
                           "Logi Tune or Logitech G HUB) to switch autofocus off.")
        else:
            f = None
        save_local(st.s, {"focus": f})
        with st._ctl:
            st._halt()
            if not isinstance(st.camera, FileCamera):
                st.camera = st.new_camera()
        st.preview(True)
        st.audit.add("camera focus " + ("locked" if f is not None else "set to auto"), who, after=f)
        return jsonify({"ok": True, "focus": f})

    @app.post("/api/setup/key")
    def setup_key():
        """Ops Hub ingest key: typed here, encrypted by Windows, never shown again."""
        who = engineer()
        key = str(body().get("key", "")).strip()
        if key:
            t = health.test_ops_hub(st, key)
            if t["ok"] is False and "refused" in t["what"]:
                return err(f"{t['what']}. {t['why']} {t['do']}")
        SecretStore(Path(st.s["data_dir"])).set("ingest_key", key)
        st.s["export"]["webhook"]["token"] = key
        if st.exporter:
            st.exporter.configure(st.s)
            st.exporter.resend_failed()
        st.audit.add("Ops Hub key " + ("saved" if key else "removed"), who)
        return jsonify({"ok": True, "test": t if key else None})

    @app.post("/api/setup/test")
    def setup_test():
        return jsonify(health.test_ops_hub(st))

    @app.get("/api/setup/log")
    def setup_log():
        engineer()
        return Response(health.log_tail(Path(st.s.get("data_dir", ".")) / "logs" / "station.log", 200), mimetype="text/plain")

    from . import archive
    archive.routes(app, st, engineer, err, body)
    if phone:
        phone.admin_routes(app, engineer)
    app.view_reason = reasons                              # kept importable for templates / tests
    return app


# ---------------------------------------------------------------- run
def _message(title: str, text: str) -> None:
    """A window the user can read: pythonw has no console to print to."""
    print(f"{title}: {text}", file=sys.stderr)
    if sys.platform == "win32" and not os.environ.get("POKAYOKE_QUIET"):
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 | 0x40000)


def _logging(data: Path) -> Path:
    path = data / "logs" / "station.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(h)
    threading.excepthook = lambda a: log.error("thread %s failed", a.thread and a.thread.name,
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    return path


def serve(app, host: str, port: int, threads: int = 16, ssl=None):
    """cheroot: a production web server (Flask's own is for development only)."""
    from cheroot import wsgi
    srv = wsgi.Server((host, port), app, numthreads=threads, server_name="pokayoke", timeout=20, request_queue_size=30)
    srv.ssl_adapter = ssl
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Poka-yoke board vision station")
    ap.add_argument("--settings", default=str(ROOT / "settings.json"))
    ap.add_argument("--image", help="use a still image instead of a camera (demo / testing)")
    a = ap.parse_args(argv)
    from .launcher import running
    try:
        s = load_settings(Path(a.settings))
    except (ValueError, OSError) as e:
        _message("Poka-Yoke Station can't start", f"Its settings can't be read.\n\n{e}\n\nFix or delete that file, then start "
                                                  f"the station again.")
        return 2
    logfile = _logging(Path(s["data_dir"]))
    base = f"http://127.0.0.1:{s['port']}"
    if running(base):
        log.info("already running at %s", base)
        return 0
    try:
        station = Station(s, FileCamera(a.image) if a.image else None)
        shared = Shared(station)
        from .phone import Phone
        phone = Phone(station)
        srv = serve(create_app(station, shared, phone), s["host"], int(s["port"]))
        srv.prepare()
    except OSError as e:
        log.exception("could not start")
        _message("Poka-Yoke Station can't start", f"{e}\n\nIf it says the address is in use, another program is using port "
                 f"{s['port']}: change \"port\" in station.json.\n\nLog: {logfile}")
        return 2
    shared.start()
    phone.apply()
    log.info("station %s v%s ready at %s", station.name, VERSION, base)
    print(f"Operator screen: {base}/   Teach: {base}/teach   Setup: {base}/setup")
    try:
        srv.serve()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        phone.stop()
        shared.stop()
        station.cancel()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
