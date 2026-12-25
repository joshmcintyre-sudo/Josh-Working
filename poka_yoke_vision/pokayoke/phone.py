"""Phase 2: check a board with a phone. Photo, short video or live view -> pass / fail and why.

The phone is only the camera: the picture goes over the workshop Wi-Fi to this PC, which does the check with the same
taught boards and the same rules, and writes the result to the same order log (station name "<this station>-PHONE").

It runs as its own small web server on the network (HTTPS, port 8443), holding only the phone screens. The station
itself still answers on this PC only. Off until it is switched on in Setup; a phone must scan the pairing code first.
"""
from __future__ import annotations

import datetime as dt
import hmac
import ipaddress
import logging
import re
import secrets as pysecrets
import socket
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import cv2
import numpy as np
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_from_directory, session
from werkzeug.exceptions import HTTPException

from . import lighting, reasons, scanner
from .archive import decode, upright
from .config import ROOT, VERSION, save_local
from .files import read_json, write_bytes, write_json
from .identify import identify
from .inspector import InspectionResult, Inspector, annotate
from .orders import parse_order
from .station import vote

log = logging.getLogger("pokayoke.phone")
NEED = 3                 # live view: pictures that must agree before it says PASS
SESSION_SECONDS = 900


def lan_ips() -> list[str]:
    ips = []
    try:                                       # no packet is sent: this only asks which network card would be used
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        ips += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    return [i for i in dict.fromkeys(ips) if not i.startswith("127.") and not i.startswith("169.254.")]


def make_cert(folder: Path, ips: list[str]) -> tuple[Path, Path]:
    """Self-signed certificate for this PC (phones only allow the camera on https). Renewed when the address changes."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    crt, key = folder / "phone.crt", folder / "phone.key"
    now = dt.datetime.now(dt.timezone.utc)
    if crt.exists() and key.exists():
        try:
            c = x509.load_pem_x509_certificate(crt.read_bytes())
            san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            have = {str(i) for i in san.get_values_for_type(x509.IPAddress)}
            if set(ips) <= have and c.not_valid_after_utc > now + dt.timedelta(days=14):
                return crt, key
        except (ValueError, x509.ExtensionNotFound):
            pass
    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Poka-Yoke Station")])
    san = [x509.IPAddress(ipaddress.ip_address(i)) for i in ips] + [x509.DNSName(socket.gethostname()), x509.DNSName("localhost")]
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
         .not_valid_after(now + dt.timedelta(days=390))
         .add_extension(x509.SubjectAlternativeName(san), False)
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False).sign(k, hashes.SHA256()))
    write_bytes(key, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    write_bytes(crt, c.public_bytes(serialization.Encoding.PEM))
    return crt, key


def frames_of(path: str, most: int = 6) -> list[np.ndarray]:
    """The sharpest pictures, spread through a short video."""
    cap = cv2.VideoCapture(path)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    if not cap.isOpened() or n == 0:
        cap.release()
        raise ValueError("That video can't be read. Record 3 to 10 seconds with the phone's normal camera, or take a photo.")
    if n / max(1.0, fps) > 60:
        cap.release()
        raise ValueError("That video is longer than a minute. Record 3 to 10 seconds with the whole board in the picture.")
    step, picks, i = max(1, n // 30), [], 0
    while True:
        if not cap.grab():
            break
        if i % step == 0:
            ok, f = cap.retrieve()
            if ok:
                f = upright(f)
                picks.append((lighting.sharpness(f), i, f))
        i += 1
    cap.release()
    if not picks:
        raise ValueError("No picture could be read from that video. Take a photo instead.")
    slot = max(1, i // most)                                           # best one from each part of the video
    best: dict[int, tuple] = {}
    for p in picks:
        k = min(most - 1, p[1] // slot)
        if k not in best or p[0] > best[k][0]:
            best[k] = p
    return [best[k][2] for k in sorted(best)]


class Phone:
    def __init__(self, station):
        self.st = station
        self.srv = None
        self.error = ""
        self.address = ""
        self._pool: dict[tuple, tuple[Inspector, threading.Lock]] = {}
        self._lock = threading.Lock()
        self._work = threading.Semaphore(2)                            # leave processor time for the fixed camera
        self.sessions: dict[str, dict] = {}
        self.shots: dict[str, bytes] = {}

    # ---------------------------------------------------------------- on / off
    @property
    def cfg(self) -> dict:
        return self.st.s.get("phone") or {}

    @property
    def running(self) -> bool:
        return self.srv is not None

    @property
    def folder(self) -> Path:
        return Path(self.st.s.get("data_dir") or self.st.results_dir.parent)

    def token(self, new: bool = False) -> str:
        p = self.folder / "phone.json"
        if new or not p.exists():
            write_json(p, {"token": pysecrets.token_urlsafe(24)})
        return read_json(p)["token"]

    def apply(self) -> None:
        """Match the running state to the Setup page."""
        want = bool(self.cfg.get("enabled"))
        if want and self.srv is None:
            try:
                self._start()
                self.error = ""
            except (OSError, ValueError, ImportError) as e:
                self.srv = None
                self.error = (f"The phone page couldn't start on port {self.cfg.get('port', 8443)}: {e}. If the port is in use, "
                              f"change phone.port in station.json.")
                log.exception("phone page")
        elif not want:
            self.stop()

    def _start(self) -> None:
        from cheroot.ssl.builtin import BuiltinSSLAdapter

        from .app import serve
        ips = lan_ips()
        if not ips:
            raise OSError("this PC isn't on a network")
        crt, key = make_cert(self.folder, ips)
        port = int(self.cfg.get("port", 8443))
        srv = serve(self.app(), "0.0.0.0", port, threads=8, ssl=BuiltinSSLAdapter(str(crt), str(key)))
        srv.prepare()
        self.srv, self.address = srv, f"https://{ips[0]}:{port}"
        threading.Thread(target=srv.serve, daemon=True).start()

    def stop(self) -> None:
        if self.srv is not None:
            self.srv.stop()
            self.srv = None

    def info(self) -> dict:
        return {"enabled": bool(self.cfg.get("enabled")), "running": self.running, "address": self.address, "error": self.error}

    def health(self) -> dict:
        from .health import row
        if not self.cfg.get("enabled"):
            return row("Phone check", True, "Switched off")
        if not self.running:
            return row("Phone check", False, "Not running", self.error, "Fix that, then switch it off and on again below.")
        if lan_ips() and not self.address.startswith(f"https://{lan_ips()[0]}:"):
            return row("Phone check", None, f"Running at {self.address}", "This PC's network address has changed since it started.",
                       "Switch the phone check off and on again below, then pair the phones again.")
        return row("Phone check", True, f"Running at {self.address}")

    def admin_routes(self, app: Flask, engineer) -> None:
        """Pairing, on the station's own Setup page."""
        @app.get("/api/phone/pair.svg")
        def pair():
            import segno
            engineer()
            if not self.running:
                abort(404, "Switch the phone check on first")
            return Response(segno.make(f"{self.address}/p/{self.token()}", error="m", micro=False).svg_inline(scale=5, border=4),
                            mimetype="image/svg+xml")

        @app.post("/api/phone/unpair")
        def unpair():
            who = engineer()
            self.token(new=True)
            self.st.audit.add("phones unpaired", who)
            return jsonify({"ok": True})

    # ---------------------------------------------------------------- checking
    def inspector(self, bid: str) -> tuple[Inspector, threading.Lock]:
        b = self.st.lib.get(bid)
        why = b.why_not_ready()
        if why:
            raise ValueError(why)
        key = (b.board_id, b.version, b.updated_at)
        with self._lock:
            if key not in self._pool:
                insp = Inspector(b)
                insp.moved_warn = 9.0                                  # handheld: no fixed position to compare with
                self._pool = {k: v for k, v in list(self._pool.items())[-7:] if k[0] != b.board_id}
                self._pool[key] = (insp, threading.Lock())
            return self._pool[key]

    def which_board(self, img: np.ndarray, asked: str) -> str:
        """The model picked on the phone, else the board's own label, else what the board looks like."""
        if asked:
            return asked
        for c in scanner.decode(img):
            bid = self.st.lib.lookup(c["text"])
            if bid:
                return bid
        small = upright(img)
        with self._work:
            bid = identify(self.st.lib, small)
        if not bid:
            n = sum(b["taught"] for b in self.st.lib.summary())
            raise ValueError(f"This doesn't look like any of the {n} boards taught on this station. Pick the model, get all "
                             f"four corners of the board in the picture, and take it again.")
        return bid

    def look(self, bid: str, img: np.ndarray) -> tuple[InspectionResult, np.ndarray, Inspector]:
        insp, lock = self.inspector(bid)
        with self._work, lock:
            insp._last_H = None
            label = next((o for o in (self.st.lib.lookup(c["text"]) for c in scanner.decode(img, retry=False)) if o), None)
            res, view = insp.inspect(upright(img), board_ok_override=False if label and label != insp.board.board_id else None)
        return res, view, insp

    def shot(self, view: np.ndarray, res: InspectionResult) -> str:
        sid = uuid.uuid4().hex
        self.shots[sid] = cv2.imencode(".jpg", upright(annotate(view, res), 1600), [cv2.IMWRITE_JPEG_QUALITY, 82])[1].tobytes()
        while len(self.shots) > 40:
            self.shots.pop(next(iter(self.shots)))
        return sid

    def judge(self, bid: str, imgs: list[np.ndarray]) -> tuple[InspectionResult, np.ndarray, Inspector]:
        """One photo, or the best pictures of a video put to the vote."""
        seen = [self.look(bid, i) for i in imgs]
        good = [s for s in seen if s[0].board_ok and s[0].lighting_ok]
        if not good:
            return max(seen, key=lambda s: s[0].match_score)
        res = vote([g[0] for g in good], good[0][2].board.components)
        # show the picture that agrees best with the vote
        want = [(c.found, c.status) for c in res.components]
        pick = max(good, key=lambda s: sum((c.found, c.status) == w for c, w in zip(s[0].components, want)))
        return res, pick[1], pick[2]

    def job(self, form) -> dict:
        code = (form.get("order") or "").strip()
        o = parse_order(code, self.st.s["order_types"], self.st.s["order_pattern"]) if code else {"order_ref": "", "order_type": ""}
        return {**o, "operator": (form.get("operator") or "").strip()[:40], "session_id": uuid.uuid4().hex, "launch": None,
                "started": dt.datetime.now().astimezone().isoformat(timespec="seconds")}

    def answer(self, res: InspectionResult, view: np.ndarray, insp: Inspector, job: dict | None, save: bool) -> dict:
        out = {"board_id": insp.board.board_id, "name": insp.board.name, "passed": res.passed, "message": res.message,
               "code": res.code, "reasons": res.reasons or ([] if res.passed else [reasons.NOT_CHECKED]),
               "parts": [{"label": c.label, "found": c.found, "expected": c.expected, "status": c.status} for c in res.components],
               "shot": self.shot(view, res), "record_id": None}
        out["prompt"] = self.st.s["pass_message"] if res.passed else self.st.s["fail_message"]
        if save:
            rec, _ = self.st.write_record(job, insp.board.board_id, insp.board.version, res, annotate(view, res),
                                          station=f"{self.st.name}-PHONE")
            out.update(record_id=rec["record_id"], result=rec["result"])
        return out

    # ---------------------------------------------------------------- phone web app
    def app(self) -> Flask:
        app = Flask("pokayoke.phone", template_folder=str(ROOT / "templates"), static_folder=None)
        app.secret_key = pysecrets.token_bytes(32) if not self.folder.exists() else self._key()
        app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                          SESSION_COOKIE_NAME="pokayoke_phone", MAX_CONTENT_LENGTH=200 * 1024 * 1024,
                          PERMANENT_SESSION_LIFETIME=dt.timedelta(days=180))
        fails: deque = deque(maxlen=200)

        @app.errorhandler(Exception)
        def oops(e):
            if isinstance(e, HTTPException):
                code = e.code
                text = ("That file is too big. Record 3 to 10 seconds, or take a photo." if code == 413 else e.description)
                return (jsonify({"error": text}), code) if request.path.startswith("/api/") else (
                    render_template("phone.html", station=self.st.name, version=VERSION, why=text), code)
            if not isinstance(e, (ValueError, RuntimeError, FileNotFoundError)):
                log.exception("phone request failed: %s", request.path)
            return jsonify({"error": str(e)}), 400

        @app.before_request
        def guard():
            if re.fullmatch(r"/(p/[\w-]+|static/(style\.css|brand/[\w.-]+))", request.path):
                return
            ok = hmac.compare_digest(session.get("t", ""), self.token())
            if not ok:
                abort(401, "This phone isn't paired with the station. On the station PC open Setup and scan the phone code.")
            origin = request.headers.get("Origin")
            if request.method == "POST" and origin and origin.split("//")[-1] != request.host:
                abort(403, "Refused: this came from another web page")

        @app.after_request
        def headers(r):
            r.headers.setdefault("X-Content-Type-Options", "nosniff")
            r.headers.setdefault("X-Frame-Options", "DENY")
            r.headers.setdefault("Referrer-Policy", "no-referrer")
            return r

        @app.get("/static/<path:p>")
        def static(p):
            return send_from_directory(ROOT / "static", p)

        @app.get("/p/<tok>")
        def pair(tok):
            now = time.time()
            if sum(now - t < 60 for t in fails) >= 20:
                abort(429, "Too many wrong codes. Wait a minute.")
            if not hmac.compare_digest(tok, self.token()):
                fails.append(now)
                abort(401, "That code is out of date. Scan the phone code on the station's Setup page again.")
            session.permanent = True
            session["t"] = tok
            self.st.audit.add("phone paired", request.remote_addr or "")
            return redirect("/")

        @app.get("/")
        def home():
            return render_template("phone.html", station=self.st.name, version=VERSION, why="")

        @app.get("/api/boards")
        def boards():
            return jsonify([{"board_id": b["board_id"], "name": b["name"]} for b in self.st.lib.summary() if not b["why"]])

        @app.get("/api/order")
        def order():
            return jsonify(parse_order(request.args.get("code", ""), self.st.s["order_types"], self.st.s["order_pattern"]))

        @app.post("/api/code")
        def code():
            """Read an order barcode / QR from a phone picture."""
            for c in scanner.decode(upright(decode(request.files["photo"].read()))):
                try:
                    return jsonify(parse_order(c["text"], self.st.s["order_types"], self.st.s["order_pattern"]))
                except ValueError:
                    continue
            raise ValueError("No order barcode could be read in that picture. Fill the picture with the barcode, or type it.")

        @app.post("/api/check")
        def check():
            """Photo or short video, judged and recorded."""
            job = self.job(request.form)
            f = request.files.get("photo")
            if f is None:
                raise ValueError("No photo arrived. Check the Wi-Fi and try again.")
            if (f.mimetype or "").startswith("video") or Path(f.filename or "").suffix.lower() in (".mov", ".mp4", ".webm", ".m4v", ".3gp"):
                with tempfile.TemporaryDirectory() as tmp:
                    p = Path(tmp) / ("v" + (Path(f.filename or "").suffix.lower() or ".mp4")[:6])
                    f.save(p)
                    imgs = frames_of(str(p))
            else:
                imgs = [decode(f.read())]
            bid = self.which_board(imgs[len(imgs) // 2], request.form.get("board_id", ""))
            res, view, insp = self.judge(bid, imgs)
            return jsonify({**self.answer(res, view, insp, job, save=True), "pictures": len(imgs)})

        @app.post("/api/live")
        def live():
            """One picture of the live view. PASS only counts once NEED pictures in a row agree."""
            sid = re.sub(r"[^\w-]", "", request.form.get("session", ""))[:64]
            if not sid:
                raise ValueError("Start the live check again")
            now = time.time()
            for k in [k for k, v in self.sessions.items() if now - v["t"] > SESSION_SECONDS]:
                self.sessions.pop(k, None)
            s = self.sessions.setdefault(sid, {"t": now, "job": self.job(request.form), "bid": request.form.get("board_id", ""),
                                               "hist": deque(maxlen=NEED), "last": None, "done": None})
            s["t"] = now
            if s["done"]:
                return jsonify(s["done"])
            img = decode(request.files["photo"].read())
            s["bid"] = s["bid"] or self.which_board(img, "")
            res, view, insp = self.look(s["bid"], img)
            s["hist"].append(res)
            seen = vote(list(s["hist"]), insp.board.components)
            ready = len(s["hist"]) == NEED and all(r.board_ok and r.lighting_ok for r in s["hist"]) and \
                sum(r.passed for r in s["hist"]) >= NEED - 1
            s["last"] = (seen, view, insp, ready)
            finish = seen.passed and ready and request.form.get("auto") == "1"
            out = self.answer(seen, view, insp, s["job"], save=finish)
            out["settled"] = ready or not seen.passed
            if finish:
                s["done"] = out
            return jsonify(out)

        @app.post("/api/finish")
        def finish():
            """Record what the live view shows now (a FAIL the operator wants on file)."""
            s = self.sessions.get(re.sub(r"[^\w-]", "", request.form.get("session", ""))[:64])
            if not s or not s["last"]:
                raise ValueError("The live check has no picture yet. Point the phone at the board and wait for the parts list.")
            if s["done"] is None:
                res, view, insp, ready = s["last"]
                if res.passed and not ready:
                    raise ValueError("Hold still: the pictures don't all agree yet. Wait for PASS to settle.")
                s["done"] = self.answer(res, view, insp, s["job"], save=True)
            return jsonify(s["done"])

        @app.get("/api/shot/<sid>.jpg")
        def shot(sid):
            data = self.shots.get(sid)
            return Response(data, mimetype="image/jpeg") if data else (jsonify({"error": "That picture has gone. Check again."}), 404)

        @app.post("/api/qc")
        def qc():
            b = request.get_json(force=True, silent=True) or {}
            return jsonify(self.st.qc_confirm(str(b.get("qc_by", "")), str(b.get("note", "")), str(b.get("record_id", ""))))

        return app

    def _key(self) -> bytes:
        p = self.folder / ".phone-key"
        if not p.exists():
            write_bytes(p, pysecrets.token_bytes(32))
        return p.read_bytes()

    def set_enabled(self, on: bool) -> None:
        save_local(self.st.s, {"phone": {"enabled": on}})
        self.apply()
