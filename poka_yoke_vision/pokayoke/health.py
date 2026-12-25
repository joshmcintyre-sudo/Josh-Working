"""Everything that could stop a check, tested and explained: ok, what, why, what to do."""
from __future__ import annotations

import json
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import scanner
from .export import _multipart, why_failed
from .inspector import lighting


def row(name: str, ok: bool | None, what: str, why: str = "", do: str = "") -> dict:
    """ok: True = good, False = stops checks or loses data, None = works but worth fixing."""
    return {"name": name, "ok": ok, "what": what, "why": why, "do": do}


def ago(t: float | None) -> str:
    if not t:
        return "never"
    s = time.time() - t
    return f"{s:.0f} s ago" if s < 90 else f"{s / 60:.0f} min ago" if s < 5400 else f"{s / 3600:.0f} h ago"


def report(st, shared=None, phone=None) -> list[dict]:
    out = []
    cam = st.camera.state()
    if st.camera.is_open:
        out.append(row("Camera", cam["ok"], f"Camera {cam['index']} running at {cam['size'][0]} x {cam['size'][1]}"
                       if cam["ok"] else "No picture", cam["reason"], "" if cam["ok"] else "Fix the cable, or pick the camera again below."))
        f = st.camera.read()
        if f is not None:
            q = lighting.assess(f)
            out.append(row("Light", q.ok, f"Brightness {q.brightness:.0f} of 255" if q.ok else q.message, q.why, q.do))
            if f.shape[1] < 1280:
                out.append(row("Picture size", None, f"Only {f.shape[1]} x {f.shape[0]}",
                               "Small nuts and washers cover too few dots to count reliably.",
                               "Use a 1080p webcam (e.g. Logitech C920 / C922) on its own USB port."))
    else:
        out.append(row("Camera", None if not st.camera.reason else False,
                       f"Camera {st.camera.index} is off (it switches on for each check)", st.camera.reason,
                       "Press Find cameras to test it."))
    boards = st.lib.summary()
    ready = [b for b in boards if b["taught"] and not b["why"]]
    out.append(row("Boards", True if ready else False, f"{len(ready)} of {len(boards)} boards ready to check",
                   "" if ready else "No board has been taught on this station yet.",
                   "" if ready else "Scan an order, type the model and use Learn mode, or set the shared folder to get "
                                    "boards taught on other stations."))
    for bid, why in st.lib.damaged.items():
        out.append(row(f"Board {bid}", False, "Can't be opened", why, "Restore it from the board's history folder or teach it again."))
    if scanner.available() != "zxing-cpp":
        out.append(row("Barcode reader", None, "QR codes only", "The zxing-cpp package isn't installed.", "Run INSTALL again."))
    for p in st.s.get("config_problems") or []:
        key = "settings file" not in p
        out.append(row("Saved key" if key else "Settings file", False if key else None, "Can't be read" if key else "Was damaged", p,
                       "Enter the Ops Hub key again below." if key else "Check the name, camera and folders on this page."))
    if st.exporter:
        h = st.exporter.health()
        wh = st.s["export"].get("webhook", {})
        if not h["targets"]:
            out.append(row("Ops Hub", None, "Sending is switched off", "Results stay on this station.", ""))
        else:
            ok = not h["failed"] and not h["last_error"]
            what = f"{h['waiting']} waiting, {h['failed']} not sent. Last sent {ago(h['last_ok'])}."
            out.append(row("Ops Hub", True if ok else (False if h["failed"] else None), what, h["last_error"],
                           "" if ok else "Results are safe on this station and go by themselves once this is fixed. "
                                         "Then press Send again in the order log."))
        if wh.get("enabled") and not wh.get("token"):
            out.append(row("Ops Hub key", None, "Not entered",
                           "Checks launched from Ops Hub still go through. Checks started here, from Production Controls or "
                           "a phone, and QC confirmations made more than 12 h later, stay on this station.",
                           "Enter the key below (Ops Hub admin: secret POKAYOKE_INGEST_KEY)."))
    if shared:
        why = shared.why if shared.root else shared.check()        # tested in the background: a dead network drive can hang
        out.append(row("Shared boards and backup", True if not why and not shared.error else None if not shared.root else False,
                       f"Last synced {ago(shared.last_ok)}, last backup {shared.last_backup or 'not yet'}" if shared.root
                       else "Not set", why or shared.error, "Set the shared folder below." if not shared.root else ""))
    free = shutil.disk_usage(st.results_dir).free / 1e9
    out.append(row("Disk", free > 2, f"{free:.0f} GB free", "" if free > 2 else "Results can't be saved when the disk is full.",
                   "" if free > 2 else "Free up space on this PC."))
    if phone:
        out.append(phone.health())
    if not st.s.get("engineer_pin"):
        out.append(row("Engineer PIN", None, "Not set", "Anyone at this screen can teach, change or replace a board.",
                       "Set a PIN below."))
    return out


def test_ops_hub(st, key: str | None = None) -> dict:
    """Ask Ops Hub whether it is reachable and accepts the key, without recording anything."""
    wh = st.s["export"].get("webhook", {})
    url = wh.get("url")
    if not wh.get("enabled") or not url:
        return row("Ops Hub test", False, "Sending is switched off", "export.webhook is not enabled in settings.json.", "")
    body, ctype = _multipart([("record", "ping.json", json.dumps(
        {"record_id": "ping", "event": "ping", "order_ref": "PING", "station": st.name}).encode(), "application/json")])
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": ctype, wh.get("token_header") or "x-pokayoke-key": key or wh.get("token") or "none"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            code, said = r.status, r.read(300).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code, said = e.code, e.read(300).decode("utf-8", "replace")
    except Exception as e:
        return row("Ops Hub test", False, "Can't reach Ops Hub", why_failed(e, url), "Check this PC's internet, then test again.")
    if 200 <= code < 300:
        return row("Ops Hub test", True, "Ops Hub answered and accepts the key")
    if code in (401, 403):
        return row("Ops Hub test", False, "Ops Hub refused the key", said, "Copy the key again from the Ops Hub admin.")
    if code == 400 and "event must be" in said:
        return row("Ops Hub test", None, "Ops Hub answered, but can't test the key yet",
                   "The live Ops Hub doesn't have the key test yet.",
                   "Run one check: the order log then says 'sent', or exactly why not.")
    return row("Ops Hub test", False, f"Ops Hub answered {code}", said, "Send this message to whoever looks after Ops Hub.")


def log_tail(path: Path, n: int = 40) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return ""
