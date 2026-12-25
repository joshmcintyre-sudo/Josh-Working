"""Guided learn mode for operators: empty board -> load parts one at a time (system finds each
new part and asks for its name) -> repeat captures of the full board -> save & calibrate.

Everything is held in memory until commit(), so cancelling never breaks an existing board.
"""
from __future__ import annotations

import cv2
import numpy as np

from .board import Board, Component
from . import colour, lighting
from .inspector import Aligner, Landmarks

STEPS = ("empty", "part", "name", "repeat", "done")


def propose_outline(img: np.ndarray) -> list[list[int]] | None:
    """4 corners of the board (the big flat panel in the middle of the picture), or None when it isn't clear.
    Order: top-left, top-right, bottom-right, bottom-left."""
    s = 480 / max(img.shape[:2])
    small = cv2.GaussianBlur(cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA), (5, 5), 0)
    h, w = small.shape[:2]
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32)
    mid = lab[h // 4:3 * h // 4, w // 4:3 * w // 4].reshape(-1, 3)
    # the panel is the commonest colour in the middle of the picture (parts cover far less than half of it)
    q = (mid // 12).astype(np.int32)
    vals, inv, counts = np.unique(q, axis=0, return_inverse=True, return_counts=True)
    core = np.median(mid[inv.ravel() == counts.argmax()], axis=0)
    d = np.abs(lab - core) * np.float32([0.45, 1.3, 1.3])
    mask = (d.max(axis=2) < 16).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    k = max(9, w // 14) | 1                                    # parts on the board are holes in the panel: close them
    big = cv2.copyMakeBorder(mask, k, k, k, k, cv2.BORDER_CONSTANT, value=0)
    big = cv2.morphologyEx(big, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    mask = cv2.morphologyEx(big[k:-k, k:-k], cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    cs, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cs:
        return None
    c = max(cs, key=cv2.contourArea)
    hull = cv2.convexHull(c)
    area = cv2.contourArea(hull)
    if area < 0.35 * h * w or cv2.contourArea(c) < 0.8 * area:      # not clearly the whole board: let the user draw it
        return None
    quad = None
    for eps in np.linspace(0.02, 0.12, 21):
        a = cv2.approxPolyDP(hull, eps * cv2.arcLength(hull, True), True)
        if len(a) == 4:
            quad = a.reshape(4, 2).astype(np.float32)
            break
        if len(a) < 4:
            break
    if quad is None or cv2.contourArea(quad) < 0.8 * area:
        quad = cv2.boxPoints(cv2.minAreaRect(hull))
        if area < 0.8 * cv2.contourArea(quad):
            return None
    quad = np.clip(quad, 0, [w - 1, h - 1])
    c0 = quad.mean(axis=0)
    quad = quad[np.argsort(np.arctan2(quad[:, 1] - c0[1], quad[:, 0] - c0[0]))]
    quad = np.roll(quad, -int(np.argmin(quad.sum(axis=1))), axis=0)
    return [[int(round(x / s)), int(round(y / s))] for x, y in quad]


def find_added_part(prev: np.ndarray, curr: np.ndarray, min_frac: float = 0.0004, pad: int = 12,
                    within: np.ndarray | None = None):
    """Box around what changed between two aligned captures (the part just placed), or None."""
    curr = lighting.match_global(curr, prev)
    a = cv2.GaussianBlur(prev, (7, 7), 0).astype(np.int16)
    b = cv2.GaussianBlur(curr, (7, 7), 0).astype(np.int16)
    diff = np.abs(a - b).max(axis=2).astype(np.uint8)
    if within is not None:                                # changes off the board (hands, bins, bench) aren't parts
        diff = cv2.bitwise_and(diff, diff, mask=within)
    level, _ = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    mask = (diff > max(30, level)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    mask = cv2.dilate(mask, np.ones((15, 15), np.uint8))   # join bolts in one pocket into one box
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    min_area = min_frac * mask.size
    blobs = [stats[i] for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= min_area]
    if not blobs:
        return None
    big = max(s[cv2.CC_STAT_AREA] for s in blobs)
    blobs = [s for s in blobs if s[cv2.CC_STAT_AREA] >= 0.05 * big]   # drop specks far from the part
    x0 = min(s[0] for s in blobs); y0 = min(s[1] for s in blobs)
    x1 = max(s[0] + s[2] for s in blobs); y1 = max(s[1] + s[3] for s in blobs)
    H, W = mask.shape
    x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
    x1, y1 = min(W, x1 + pad), min(H, y1 + pad)
    return [int(x0), int(y0), int(x1 - x0), int(y1 - y0)]


class LearnSession:
    def __init__(self, board: Board, repeats: int = 3, by: str = ""):
        self.board = board
        self.by = by
        self.notes: list[str] = []                # what calibration found, shown after saving
        self.outline: list[list[int]] | None = None
        self.mask: np.ndarray | None = None
        self.repeats = max(1, int(repeats))
        self.step = "empty"
        self.empty: np.ndarray | None = None
        self.prev: np.ndarray | None = None       # last accepted capture (aligned to empty)
        self.pending: np.ndarray | None = None
        self.proposal: list[int] | None = None
        self.components: list[Component] = []
        self.refs: list[np.ndarray] = []
        self.message = "Place the EMPTY board under the camera, hands clear, then press CAPTURE"
        self._aligner: Aligner | None = None

    # ---- helpers
    def _align(self, frame: np.ndarray) -> np.ndarray | None:
        """The picture lined up on the empty board, or None (self.message says why) when it can't be."""
        if self._aligner is None:
            return frame
        warped, score, _ = self._aligner.align(frame)
        if warped is not None and score > 0.2:
            return warped
        if frame.shape == self.empty.shape and self._marks.usable and self._marks.score(frame) >= 0.4:
            return frame                                      # fixed camera, board hasn't moved
        self.message = (f"Couldn't line this picture up with the empty board. {self._aligner.why} Push the board back to "
                        f"its stops, take your hands away and CAPTURE again.")
        return None

    def _use_outline(self, pts: list[list[int]] | None) -> None:
        self.outline = pts
        h, w = self.empty.shape[:2]
        self.mask = np.full((h, w), 255, np.uint8)
        if pts:
            self.mask[:] = 0
            cv2.fillConvexPoly(self.mask, np.int32(pts), 255)
        self._aligner = Aligner(self.empty, mask=self.mask if pts else None)
        self._marks = Landmarks(self.empty, self.mask)

    def set_outline(self, pts) -> dict:
        """The 4 corners the user dragged onto the board's edge (None = use the whole picture)."""
        if self.empty is None:
            self.message = "Capture the empty board first"
            return self.state()
        if pts:
            pts = [[int(round(float(x))), int(round(float(y)))] for x, y in pts]
            if len(pts) != 4 or not cv2.isContourConvex(np.int32(pts)) or \
                    cv2.contourArea(np.int32(pts)) < 0.05 * self.empty.shape[0] * self.empty.shape[1]:
                self.message = "Drag the four corners onto the four corners of the board"
                return self.state()
        self._use_outline(pts or None)
        self.message = f"Board edge set. Load PART {len(self.components) + 1} onto the board, hands clear, then press CAPTURE"
        return self.state()

    def _suggest(self) -> str:
        """Material the camera thinks the just-placed part is (operator confirms or changes it)."""
        if self.proposal is None or self.pending is None or self.prev is None:
            return "auto"
        x, y, w, h = self.proposal
        cur = self.pending[y:y + h, x:x + w]
        before = lighting.match_global(self.prev, self.pending)[y:y + h, x:x + w]
        lab = cv2.cvtColor(cv2.GaussianBlur(cur, (3, 3), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
        diff = np.abs(lab - cv2.cvtColor(before, cv2.COLOR_BGR2LAB).astype(np.float32)).max(axis=2)
        changed = diff > max(20.0, float(np.percentile(diff, 60)))
        if changed.sum() < 30:
            return "auto"
        return colour.suggest([float(v) for v in np.median(lab[changed], axis=0)])

    def state(self) -> dict:
        return {"step": self.step, "message": self.message, "proposal": self.proposal, "outline": self.outline,
                "marks": len(self._marks.pts) if self._aligner else 0,
                "suggested_material": self._suggest() if self.step == "name" else None,
                "parts": [{"label": c.label, "part_number": c.part_number, "qty": c.expected_count,
                           "method": c.method, "material": c.material, "alt_materials": c.alt_materials,
                           "grid": [c.grid_rows, c.grid_cols] if c.method == "grid" else None,
                           "roi": c.roi} for c in self.components],
                "ref_count": len(self.refs), "repeats": self.repeats, "board_id": self.board.board_id}

    def image(self, raw: bool = False) -> np.ndarray | None:
        """Taught-so-far picture. raw=True leaves out the proposal box (the screen draws an editable one)."""
        img = self.pending if self.pending is not None else self.prev
        if img is None:
            return None
        out = img.copy()
        for c in self.components:
            x, y, w, h = c.roi
            cv2.rectangle(out, (x, y), (x + w, y + h), (255, 255, 255), 2)
            cv2.putText(out, f"{c.label} x{c.expected_count}", (x + 4, max(18, y - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
        if self.proposal and not raw:
            x, y, w, h = self.proposal
            cv2.rectangle(out, (x, y), (x + w, y + h), (68, 96, 135), 5)
            cv2.putText(out, "NEW PART", (x + 4, max(18, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (68, 96, 135), 2)
        return out

    # ---- operator actions
    def capture(self, frame: np.ndarray) -> dict:
        if self.step == "empty":
            self.empty = frame
            q = lighting.assess(frame)
            self._use_outline(propose_outline(frame))
            if not q.ok or len(self._aligner.kp) < 50:
                self.message = (f"{q.message}. {q.why} {q.do} Then CAPTURE again." if not q.ok else
                                "Not enough detail seen on the board. Check the picture is sharp and the board has its "
                                "printing, cut-outs or a label on it, then CAPTURE again.")
                self.empty = self._aligner = None
                return self.state()
            self.prev = frame
            self.step = "part"
            self.message = ("Check the bronze line follows the edge of the board (drag its corners if not). "
                            "Then load PART 1, hands clear, and press CAPTURE") if self.outline else \
                "Load PART 1 onto the board, hands clear, then press CAPTURE"
        elif self.step == "part":
            f = self._align(frame)
            if f is None:
                return self.state()
            roi = find_added_part(self.prev, f, within=self.mask if self.outline else None)
            self.pending, self.proposal = f, roi
            self.step = "name"
            if roi is None:      # e.g. a part that barely shows against the board: let the operator box it
                self.message = ("Couldn't find the new part automatically - drag a box around the part area "
                                "on the picture, then name it" +
                                (". If the bronze board line cuts through the board, press Wrong area and drag its "
                                 "corners to the real edge" if self.outline else ""))
            else:
                self.message = ("Check the bronze box covers the whole part area (drag a new one if not), "
                                "then name the part and SAVE PART")
        elif self.step == "undo":
            f = self._align(frame)
            if f is None:
                return self.state()
            self.prev = f
            self.step = "part"
            self.message = f"Load PART {len(self.components) + 1} and CAPTURE - or press ALL PARTS LOADED"
        elif self.step == "repeat":
            f = self._align(frame)
            if f is None:
                return self.state()
            self.refs.append(f)
            self._repeat_message()
        return self.state()

    def name_part(self, label: str, part_number: str = "", qty: int = 1, material: str = "auto",
                  alt_materials: list[str] | None = None, roi: list[int] | None = None,
                  layout: str = "auto", rows: int = 0, cols: int = 0) -> dict:
        """layout: single (one part in its pocket) | loose (qty counted anywhere in the box; qty 1 = one item that can
        lie anywhere, e.g. a bag or sheet) | grid (rows x cols, one per cell); auto = single when qty is 1, else loose. roi = the box the operator drew (replaces the proposal)."""
        if self.step != "name" or not label.strip():
            self.message = "Enter a part name"
            return self.state()
        if roi:
            H, W = self.pending.shape[:2]
            x, y, w, h = (int(round(float(v))) for v in roi)
            x, y = max(0, min(x, W - 1)), max(0, min(y, H - 1))
            w, h = min(w, W - x), min(h, H - y)
            if w < 12 or h < 12:
                self.message = "That box is too small - drag a box around the whole part area"
                return self.state()
            self.proposal = [x, y, w, h]
        if not self.proposal:
            self.message = "Drag a box around the part area on the picture first"
            return self.state()
        qty = max(1, int(qty))
        grid = {}
        if layout == "grid":
            rows, cols = int(rows or 0), int(cols or 0)
            if not (1 <= rows <= 50 and 1 <= cols <= 50):
                self.message = "Enter the grid's rows and columns"
                return self.state()
            method, qty, grid = "grid", rows * cols, {"grid_rows": rows, "grid_cols": cols}
        elif layout == "single":
            method, qty = "presence", 1
        else:
            method = "count" if qty > 1 or layout == "loose" else "presence"
        self.components.append(Component(
            id=f"c{len(self.components) + 1}", label=label.strip(), part_number=part_number.strip(),
            roi=self.proposal, expected_count=qty, method=method, **grid,
            material=material if material in colour.MATERIALS else "auto",
            alt_materials=[m for m in (alt_materials or []) if m in ("steel", "black", "white") and m != material]))
        self.prev, self.pending, self.proposal = self.pending, None, None
        self.step = "part"
        self.message = f"Saved. Load PART {len(self.components) + 1} and CAPTURE - or press ALL PARTS LOADED"
        return self.state()

    def retry(self) -> dict:
        self.pending = self.proposal = None
        self.step = "part"
        self.message = f"Adjust PART {len(self.components) + 1} (hands clear) and CAPTURE again"
        return self.state()

    def undo(self) -> dict:
        """Remove the last saved part (operator must take it off the board)."""
        if self.step == "part" and self.components:
            c = self.components.pop()
            self.message = f"Removed '{c.label}'. Take it OFF the board, then CAPTURE"
            self.step = "undo"
        return self.state()

    def parts_done(self) -> dict:
        if self.step != "part" or not self.components:
            self.message = "Teach at least one part first"
            return self.state()
        self.refs = [self.prev]
        self.step = "repeat"
        self._repeat_message()
        return self.state()

    def _repeat_message(self):
        if len(self.refs) >= self.repeats:
            self.step = "done"
            self.message = "Learning complete - press SAVE BOARD"
        else:
            self.message = (f"Reference {len(self.refs) + 1} of {self.repeats}: lift and re-place the parts "
                            "(as an operator normally would), hands clear, then CAPTURE")

    def commit(self) -> Board:
        """Write images + board.json, calibrate counts. Replaces any previous teaching."""
        from .inspector import Inspector
        b = self.board
        b.folder.mkdir(parents=True, exist_ok=True)
        b.reference_images, b.components = [], list(self.components)     # old pictures stay on disk (history)
        b.outline = self.outline
        b.set_empty(self.empty)
        for r in self.refs:
            b.add_reference(r)
        insp = Inspector(b)
        self.notes = insp.calibrate()
        if not insp.landmarks.usable:
            self.notes.insert(0, f"  ! Only {len(insp.landmarks.pts)} fixed marks can be seen on this board (20 is good). "
                                 f"Print its QR label from the Engineer page and stick it on, so a wrong board can't be checked.")
        b.save(self.by)
        self.step = "saved"
        return b
