"""Outbound queue: every saved record (JSON + image) is queued in results/outbox/ and sent to
  - webhook: POST multipart (record.json + image.jpg) to your other app
  - box:     Box "upload file to folder" API (POST upload.box.com/api/2.0/files/content)
Jobs survive restarts and network drops. Failed sends retry with a growing gap (1 min to 1 h). A record the
other end keeps refusing is parked in outbox/failed with the reason, and can be sent again from the order log.
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .files import read_json, write_bytes, write_json


def _multipart(parts: list[tuple[str, str | None, bytes, str]]) -> tuple[bytes, str]:
    """parts: (field, filename|None, data, content_type) -> (body, content-type header)."""
    b = uuid.uuid4().hex
    out = bytearray()
    for name, fname, data, ctype in parts:
        disp = f'form-data; name="{name}"' + (f'; filename="{fname}"' if fname else "")
        out += f"--{b}\r\nContent-Disposition: {disp}\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n"
    out += f"--{b}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={b}"


def _post(url: str, body: bytes, ctype: str, headers: dict | None = None, timeout: int = 30) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": ctype, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class BoxUploader:
    """Box server-side auth: Client Credentials Grant (recommended) or a developer token (60 min, testing)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.api = cfg.get("api_base", "https://api.box.com")
        self.upload = cfg.get("upload_base", "https://upload.box.com")
        self._token, self._exp = None, 0.0

    def token(self) -> str:
        if self.cfg.get("developer_token"):
            return self.cfg["developer_token"]
        if self._token and time.time() < self._exp - 60:
            return self._token
        form = urllib.parse.urlencode({
            "grant_type": "client_credentials", "client_id": self.cfg["client_id"],
            "client_secret": self.cfg["client_secret"],
            "box_subject_type": self.cfg.get("subject_type", "enterprise"),
            "box_subject_id": self.cfg["subject_id"]}).encode()
        code, body = _post(f"{self.api}/oauth2/token", form, "application/x-www-form-urlencoded")
        if code != 200:
            raise RuntimeError(f"Box auth failed {code}: {body[:200]!r}")
        j = json.loads(body)
        self._token, self._exp = j["access_token"], time.time() + int(j.get("expires_in", 3600))
        return self._token

    def put(self, path: Path, name: str | None = None) -> str:
        attrs = json.dumps({"name": name or path.name, "parent": {"id": str(self.cfg["folder_id"])}}).encode()
        body, ctype = _multipart([("attributes", None, attrs, "application/json"),
                                  ("file", name or path.name, path.read_bytes(), "application/octet-stream")])
        code, resp = _post(f"{self.upload}/api/2.0/files/content", body, ctype,
                           {"Authorization": f"Bearer {self.token()}"})
        if code == 201:
            return json.loads(resp)["entries"][0]["id"]
        if code == 409:                       # same name already in folder = already delivered
            return "exists"
        if code == 401:
            self._token = None
        raise RuntimeError(f"Box upload {path.name} failed {code}: {resp[:200]!r}")


class SendError(RuntimeError):
    """permanent = sending the same thing again can't work (Ops Hub refused the record itself)."""

    def __init__(self, msg: str, permanent: bool = False):
        super().__init__(msg)
        self.permanent = permanent


def why_failed(e: Exception, url: str) -> str:
    """Network errors in words an operator or supervisor can act on."""
    host = urllib.parse.urlsplit(url).netloc or url
    text = str(getattr(e, "reason", "") or e)
    low = text.lower()
    if "getaddrinfo" in low or "name or service" in low or "name resolution" in low:
        return f"no internet, or the network can't find {host}"
    if "timed out" in low:
        return f"{host} didn't answer within 30 s"
    if "refused" in low:
        return f"{host} refused the connection"
    if "certificate" in low:
        return f"the network is intercepting secure traffic to {host} (certificate: {text}) - ask IT to allow it"
    return text


class Exporter:
    GIVE_UP = 8            # tries for a record the other end refuses, before it's parked in outbox/failed

    def __init__(self, settings: dict, results_dir: Path, on_status=None):
        self.cfg = settings.get("export", {})
        self.dir = Path(results_dir) / "outbox"
        for d in ("pending", "sent", "failed"):
            (self.dir / d).mkdir(parents=True, exist_ok=True)
        self.on_status = on_status or (lambda rid, st: None)
        self.box = self.webhook = None
        self.configure(settings)
        self.last_ok: float | None = None
        self.last_error = ""
        self._seq = 0
        self._flush_lock = threading.Lock()
        self._wake = threading.Event()
        self._run = True
        threading.Thread(target=self._loop, daemon=True).start()

    def configure(self, settings: dict) -> None:
        """Called again when the Setup page saves a new key, so no restart is needed."""
        self.cfg = settings.get("export", {})
        self.box = BoxUploader(self.cfg["box"]) if self.cfg.get("box", {}).get("enabled") else None
        self.webhook = self.cfg.get("webhook", {}) if self.cfg.get("webhook", {}).get("enabled") else None

    def targets(self) -> list[str]:
        return [t for t, on in (("webhook", self.webhook), ("box", self.box)) if on]

    def enqueue(self, record: dict, json_path: Path, image_path: Path | None, only: list[str] | None = None) -> str:
        targets = [t for t in self.targets() if only is None or t in only]
        if not targets:
            return "not configured"
        # snapshot the payload: the source JSON is rewritten later (e.g. by a QC confirmation)
        snap = self.dir / "payload" / f"{record['record_id']}.json"
        write_bytes(snap, Path(json_path).read_bytes())
        self._seq += 1
        job = {"record_id": record["record_id"], "queued": time.time() + self._seq * 1e-6, "json": str(snap),
               "image": str(image_path) if image_path else None, "session_id": record.get("session_id"),
               "done": {t: False for t in targets}, "attempts": 0, "refused": 0, "next_try": 0, "last_error": None}
        write_json(self.dir / "pending" / f"{record['record_id']}.json", job)
        self._wake.set()
        return "queued"

    def _loop(self):
        while self._run:
            try:
                self.flush(force=False)
            except Exception as e:                     # one bad file must never stop everything after it
                self.last_error = f"export queue: {e}"
            self._wake.wait(timeout=float(self.cfg.get("retry_seconds", 60)))
            self._wake.clear()

    def flush(self, force: bool = True) -> None:
        with self._flush_lock:
            self._flush(force)

    def _jobs(self) -> list[tuple[Path, dict]]:
        """Oldest first, so 'started' always reaches Ops Hub before 'completed' and the QC stamp."""
        jobs = []
        for f in (self.dir / "pending").glob("*.json"):
            try:
                job = read_json(f)
                job["record_id"], job["done"]          # a half-written or hand-edited file
                jobs.append((f, job))
            except (ValueError, KeyError, TypeError, OSError) as e:
                self.last_error = f"{f.name} in the send queue is damaged and was set aside: {e}"
                shutil.move(str(f), self.dir / "failed" / f"{f.name}.damaged")
        return sorted(jobs, key=lambda j: (j[1].get("queued", 0), j[0].name))

    def _flush(self, force: bool) -> None:
        now, blocked = time.time(), {}                 # session -> why its earlier event hasn't gone
        for f, job in self._jobs():
            sid = job.get("session_id")
            if (not force and job.get("next_try", 0) > now) or (sid and sid in blocked):
                if sid:                                # keep one check's events in order
                    if sid in blocked and blocked[sid]:
                        self.on_status(job["record_id"], f"retrying ({blocked[sid]})"[:300])
                    blocked.setdefault(sid, job.get("last_error"))
                continue
            permanent = False
            for t in [t for t, ok in job["done"].items() if not ok]:
                try:
                    self._send(t, job)
                    job["done"][t] = True
                    self.last_ok, self.last_error = time.time(), ""
                except Exception as e:                 # network down, key refused, etc. - keep for retry
                    where = {"webhook": "Ops Hub", "box": "Box"}[t]
                    text = str(e) if isinstance(e, SendError) else why_failed(e, (self.webhook or {}).get("url", where))
                    job["last_error"] = f"{where}: {text}"
                    self.last_error = job["last_error"]
                    permanent |= getattr(e, "permanent", False)
            job["attempts"] = job.get("attempts", 0) + 1
            if all(job["done"].values()):
                job["last_error"] = None
                write_json(self.dir / "sent" / f.name, job)
                f.unlink(missing_ok=True)
                self.on_status(job["record_id"], "sent: " + ", ".join(job["done"]))
                continue
            job["refused"] = job.get("refused", 0) + 1 if permanent else 0
            if job["refused"] >= self.GIVE_UP:
                write_json(self.dir / "failed" / f.name, job)
                f.unlink(missing_ok=True)
                self.on_status(job["record_id"], f"NOT SENT ({job['last_error']}). Fix the cause, then press Send again."[:300])
                continue
            job["next_try"] = time.time() + min(3600, 30 * 2 ** min(job["attempts"], 7))
            write_json(f, job)
            if sid:
                blocked[sid] = job["last_error"]
            self.on_status(job["record_id"], f"retrying ({job['last_error']})"[:300])

    def resend_failed(self) -> int:
        """Put parked records back in the queue (after the key or the launch has been fixed)."""
        n = 0
        with self._flush_lock:
            for f in (self.dir / "failed").glob("*.json"):
                try:
                    job = read_json(f)
                except ValueError:
                    continue
                job.update(refused=0, next_try=0)
                write_json(self.dir / "pending" / f.name, job)
                f.unlink()
                n += 1
        self._wake.set()
        return n

    def health(self) -> dict:
        return {"targets": self.targets(), "waiting": len(list((self.dir / "pending").glob("*.json"))),
                "failed": len(list((self.dir / "failed").glob("*"))), "last_ok": self.last_ok,
                "last_error": self.last_error}

    def _post_webhook(self, parts: list) -> None:
        body, ctype = _multipart(parts)
        hdr = dict(self.webhook.get("headers") or {})
        if self.webhook.get("token"):      # e.g. token_header "x-pokayoke-key" for a Supabase edge function
            th = self.webhook.get("token_header") or "Authorization"
            hdr[th] = self.webhook["token"] if th != "Authorization" else f"Bearer {self.webhook['token']}"
        code, resp = _post(self.webhook["url"], body, ctype, hdr)
        if 200 <= code < 300:
            return
        said = resp[:200].decode("utf-8", "replace").strip()
        if code in (401, 403):
            raise SendError(f"the ingest key was refused ({code} {said}). Enter the key again on the Setup page.", True)
        # 408 / 425 / 429 and 5xx pass by themselves; any other 4xx is about this record
        raise SendError(f"answered {code}: {said}", 400 <= code < 500 and code not in (408, 425, 429))

    def _send(self, target: str, job: dict):
        jp = Path(job["json"])
        ip = Path(job["image"]) if job["image"] and Path(job["image"]).exists() else None
        if target == "box":
            if self.box is None:
                raise SendError("direct Box upload has been switched off", True)
            self.box.put(jp)
            if ip:
                self.box.put(ip)
        elif target == "webhook":
            if self.webhook is None:
                raise SendError("sending has been switched off", True)
            parts = [("record", jp.name, jp.read_bytes(), "application/json")]
            if ip and self.webhook.get("send_image", True):
                parts.append(("image", ip.name, ip.read_bytes(), "image/jpeg"))
            self._post_webhook(parts)

    def stop(self):
        self._run = False
        self._wake.set()
