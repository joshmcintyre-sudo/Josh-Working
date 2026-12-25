"""Past board photos: the "QC Completions" folder Ops Hub fills in Box (seen through Box Drive), or any photo
picked from this computer. Used to see how a complete board looks, and to try a taught board against real photos.

These photos are taken freehand, so they never become the reference of a fixed camera board. They are good for:
look-up while teaching, trying a board against history, and starting a board for the phone check.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from flask import Response, jsonify, request

from .files import read_image
from .inspector import Inspector, annotate

ORDER = re.compile(r"^[A-Z]\d{4,10}")
NAME = re.compile(r"(?P<date>\d{4}-\d{2}-\d{2})?\s*(?P<n>\d{2,3})?\s*-\s*(?P<step>[^-].*)$")
# the checklist steps that show a kitted board, in Ops Hub's own words
KINDS = {"canopy": ("dispatch correct quantity", "canopy"), "lid": ("ll final assembly", "load-lid", "lids"),
         "gf lid": ("gf assembly", "gearforce", "gf ")}
ANY = ("fitting kit", "fasteners", "despatch", "dispatch", "poka")
JPG = (".jpg", ".jpeg", ".png")


def _step(name: str) -> tuple[str, str]:
    m = NAME.search(Path(name).stem)
    return (m["step"].strip(), m["date"] or "") if m else (Path(name).stem, "")


def _match(name: str, kind: str) -> bool:
    n = name.lower()
    return any(w in n for w in (KINDS.get(kind) or ANY))


class Archive:
    def __init__(self, root: str):
        self.root = Path(root) if root else None

    def why_not(self) -> str:
        if self.root is None:
            return "No photo archive folder is set. Set it on the Setup page (the Box Drive folder \"QC Completions\")."
        if not self.root.is_dir():
            return (f"The photo archive {self.root} can't be reached. Check that Box Drive is running and signed in on this "
                    f"PC, then open the folder once in File Explorer.")
        return ""

    def path(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if self.root.resolve() not in p.parents or p.suffix.lower() not in JPG or not p.is_file():
            raise FileNotFoundError("That photo is no longer in the archive folder")
        return p

    def find(self, q: str = "", kind: str = "", limit: int = 60, folders: int = 150) -> list[dict]:
        """Newest orders first. q = order number (or the start of one). Only the newest folders are opened: Box Drive
        downloads folder lists one at a time, so reading thousands would take minutes."""
        q = q.strip().upper()
        dirs = [d for d in self.root.iterdir() if d.is_dir() and ORDER.match(d.name.upper()) and d.name.upper().startswith(q)]
        dirs.sort(key=lambda d: (int(re.search(r"\d+", d.name)[0]), d.name), reverse=True)
        # work orders and sales orders have their own number ranges: take turns so neither hides the other
        groups: dict[str, list[Path]] = {}
        for d in dirs:
            groups.setdefault(d.name[0].upper(), []).append(d)
        mixed = [g[i] for i in range(max(map(len, groups.values()), default=0)) for g in groups.values() if i < len(g)]
        out = []
        for d in mixed[:folders]:
            for f in sorted(d.iterdir()):
                if f.suffix.lower() in JPG and (_match(f.name, kind) or (q and not kind)):
                    step, date = _step(f.name)
                    out.append({"path": f"{d.name}/{f.name}", "order": d.name, "step": step, "date": date})
            if len(out) >= limit:
                break
        return out[:limit]


def upright(img: np.ndarray, most: int = 1920) -> np.ndarray:
    s = most / max(img.shape[:2])
    return cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else img


def flatten(img: np.ndarray, corners, width: int = 1600) -> np.ndarray:
    """The board seen square-on, from a photo taken at an angle. corners = its 4 corners, clockwise from top-left."""
    c = np.float32(corners)
    if c.shape != (4, 2) or not cv2.isContourConvex(np.int32(c)) or cv2.contourArea(c) < 0.05 * img.shape[0] * img.shape[1]:
        raise ValueError("Drag the four corners onto the four corners of the board, clockwise from the top left")
    w = (np.linalg.norm(c[1] - c[0]) + np.linalg.norm(c[2] - c[3])) / 2
    h = (np.linalg.norm(c[3] - c[0]) + np.linalg.norm(c[2] - c[1])) / 2
    k = min(1.5, width / max(w, h))
    W, H, m = round(w * k), round(h * k), 20                       # a little of the bench around the edge
    M = cv2.getPerspectiveTransform(c, np.float32([[m, m], [W + m, m], [W + m, H + m], [m, H + m]]))
    return cv2.warpPerspective(img, M, (W + 2 * m, H + 2 * m), borderMode=cv2.BORDER_REPLICATE)


def decode(data: bytes) -> np.ndarray:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None      # applies EXIF rotation
    if img is None:
        raise ValueError("That file isn't a photo this station can read (JPG or PNG). iPhone: Settings > Camera > Formats > "
                         "Most Compatible.")
    return img


def try_photo(insp: Inspector, img: np.ndarray) -> tuple[dict, np.ndarray]:
    insp._last_H, insp.moved_warn = None, 9.0                       # a stranger's photo: no fixed position to expect
    res, view = insp.inspect(upright(img))
    return res.to_dict(), annotate(view, res)


def routes(app, st, engineer, err, body) -> None:
    last: dict[str, bytes] = {}

    def arc() -> Archive:
        a = Archive(st.s.get("archive_dir", ""))
        why = a.why_not()
        if why:
            raise ValueError(why)
        return a

    @app.get("/api/archive")
    def archive_list():
        rows = arc().find(request.args.get("q", ""), request.args.get("kind", ""))
        return jsonify({"photos": rows, "why": "" if rows else "No board photo matches. Try the order number on its own, or "
                                                                "another product."})

    @app.get("/api/archive/photo")
    def archive_photo():
        img = read_image(arc().path(request.args.get("p", "")))
        if img is None:
            return err("Box Drive hasn't downloaded that photo. Open it once in File Explorer, then try again.")
        img = upright(img, min(2400, max(120, int(request.args.get("w") or 1600))))
        return Response(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])[1].tobytes(), mimetype="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})

    def photos() -> list[tuple[str, np.ndarray]]:
        """Photos in this request: files dropped on the page, or paths in the archive."""
        got = [(f.filename or "photo", decode(f.read())) for f in request.files.getlist("photo")]
        paths = request.form.getlist("path") or body().get("paths") or []
        for p in paths[:40]:
            img = read_image(arc().path(p))
            if img is not None:
                got.append((p, img))
        if not got:
            raise ValueError("Pick at least one photo")
        return got

    @app.post("/api/boards/<bid>/try")
    def archive_try(bid):
        """Check past photos against a taught board: how often would it have passed, and why not? Nothing is recorded."""
        engineer()
        b = st.lib.get(bid)
        why = b.why_not_ready()
        if why:
            return err(why)
        insp, rows = Inspector(b), []
        last.clear()
        for name, img in photos():
            r, view = try_photo(insp, img)
            last[name] = cv2.imencode(".jpg", upright(view, 1400))[1].tobytes()
            rows.append({"photo": name, "passed": r["passed"], "message": r["message"], "reasons": r["reasons"],
                         "code": r["code"]})
        return jsonify({"rows": rows, "passed": sum(r["passed"] for r in rows), "checked": len(rows)})

    @app.get("/api/archive/tried")
    def archive_tried():
        data = last.get(request.args.get("p", ""))
        return Response(data, mimetype="image/jpeg") if data else err("Run the check again to see this picture", 404)

    @app.post("/api/boards/<bid>/from-photo")
    def archive_board(bid):
        """Use a freehand photo as the taught picture of a phone board, squared up from its 4 corners."""
        who = engineer()
        b = st.lib.get(bid)
        kind = request.form.get("kind", "ref")
        corners = [[float(x) for x in p.split(",")] for p in request.form.get("corners", "").split(";") if p]
        img = flatten(photos()[0][1], corners)
        b.set_empty(img) if kind == "empty" else b.add_reference(img)
        h, w = img.shape[:2]
        if not b.outline:
            b.outline = [[20, 20], [w - 20, 20], [w - 20, h - 20], [20, h - 20]]
        b.save(f"{who} @ {st.name}")
        st.audit.add(f"board picture added from a photo ({kind})", who, bid)
        return jsonify({"ok": True, "saved": kind, "taken": f"{datetime.now():%Y-%m-%d}"})
