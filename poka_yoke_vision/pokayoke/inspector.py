"""Vision engine: align live frame to the taught reference, then check every labelled region.

Classic OpenCV only (ORB + homography, LAB colour difference, foreground area) so it runs
on an office PC CPU at 1-5 fps with no GPU and no model training.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

import cv2
import numpy as np

from . import colour, lighting
from .board import Board, Component
from .reasons import reason

SOMETHING = 14.0  # low difference level: "is ANY object in this pocket?" (catches wrong-colour parts)
PATCH = 24  # presence patches are shrunk to <= 24 px: tolerant to small part shifts / wrinkles


# ---------------------------------------------------------------- helpers
def _lab(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)


def _crop(img: np.ndarray, roi) -> np.ndarray:
    x, y, w, h = roi
    H, W = img.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(W, x + w), min(H, y + h)
    return img[y0:y1, x0:x1]


def _small(patch: np.ndarray) -> np.ndarray:
    h, w = patch.shape[:2]
    s = PATCH / max(h, w)
    size = (max(2, round(w * s)), max(2, round(h * s)))
    return _lab(cv2.resize(cv2.GaussianBlur(patch, (5, 5), 0), size, interpolation=cv2.INTER_AREA))


def _patch_dist(a: np.ndarray, b: np.ndarray) -> float:
    """0 = identical. LAB mean abs diff (colour weighted x2) + histogram distance."""
    la, lb = _small(a), _small(b)
    d = np.abs(la - lb)
    pix = (d[..., 0].mean() + 2 * d[..., 1].mean() + 2 * d[..., 2].mean()) / (5 * 255)
    ha = cv2.calcHist([cv2.cvtColor(a, cv2.COLOR_BGR2HSV)], [0, 1], None, [16, 8], [0, 180, 0, 256])
    hb = cv2.calcHist([cv2.cvtColor(b, cv2.COLOR_BGR2HSV)], [0, 1], None, [16, 8], [0, 180, 0, 256])
    cv2.normalize(ha, ha); cv2.normalize(hb, hb)
    hist = cv2.compareHist(ha, hb, cv2.HISTCMP_BHATTACHARYYA)
    return float(0.7 * pix * 4 + 0.3 * hist)  # pix scaled so both terms are ~0..1



def _fg_mask(live: np.ndarray, empty: np.ndarray, level: float) -> np.ndarray:
    d = np.abs(_lab(cv2.GaussianBlur(live, (5, 5), 0)) - _lab(cv2.GaussianBlur(empty, (5, 5), 0)))
    diff = np.maximum(d[..., 0] * 0.5, np.maximum(d[..., 1], d[..., 2]) * 1.5)
    mask = (diff > level).astype(np.uint8) * 255
    k = np.ones((3, 3), np.uint8)
    return cv2.morphologyEx(cv2.morphologyEx(mask, cv2.MORPH_OPEN, k), cv2.MORPH_CLOSE, k)


# ---------------------------------------------------------------- alignment
class Aligner:
    """Finds the taught board anywhere in a picture: feature matching + robust homography.
    orb = quick; sift = slower but copes with freehand angles and boards with little printing."""

    def __init__(self, ref: np.ndarray, n_features: int = 3000, mask: np.ndarray | None = None, method: str = "orb"):
        self.shape = ref.shape[:2]
        self.sift = method == "sift"
        self.orb = cv2.SIFT_create(n_features, contrastThreshold=0.02) if self.sift else cv2.ORB_create(n_features)
        self.kp, self.des = self._features(ref, mask)
        self.matcher = cv2.BFMatcher(cv2.NORM_L2 if self.sift else cv2.NORM_HAMMING)
        self.why = ""                                  # why the last align() found nothing

    def _features(self, img, mask=None):
        kp, des = self.orb.detectAndCompute(lighting.clahe_gray(img), mask)
        if self.sift and des is not None:              # RootSIFT: steadier across lighting
            des = np.sqrt(des / (des.sum(axis=1, keepdims=True) + 1e-6)).astype(np.float32)
        return kp, des

    def align(self, frame: np.ndarray):
        """Return (warped_frame_in_ref_coords | None, match_score 0..1, homography | None)."""
        self.why = ""
        if self.des is None or len(self.kp) < 20:
            self.why = "The taught photo of this board has almost no detail to recognise it by."
            return None, 0.0, None
        kp, des = self._features(frame)
        if des is None or len(kp) < 20:
            self.why = "The picture has almost no detail in it (covered lens, blank bench or badly out of focus)."
            return None, 0.0, None
        pairs = self.matcher.knnMatch(des, self.des, k=2)
        good = [m for m, *n in pairs if n and m.distance < 0.75 * n[0].distance]
        if len(good) < 12:
            self.why = f"Only {len(good)} points in the picture match the taught board (needs at least 12)."
            return None, 0.0, None
        src = np.float32([kp[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
        dst = np.float32([self.kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
        H, mask = cv2.findHomography(src, dst, cv2.USAC_MAGSAC if self.sift else cv2.RANSAC, 5.0, maxIters=4000)
        if H is None or not self._sane(H, frame.shape):
            self.why = "The points that match the taught board don't line up as one flat board."
            return None, 0.0, None
        inl = int(mask.sum())
        score = (inl / len(good)) * min(1.0, inl / 40)
        h, w = self.shape
        return cv2.warpPerspective(frame, H, (w, h)), float(score), H

    def _sane(self, H: np.ndarray, shape) -> bool:
        """The board stays a sensible, un-mirrored four-sided shape: chance matches on another board don't."""
        if not 0.2 < np.linalg.det(H[:2, :2]) < 5.0:
            return False
        h, w = shape[:2]
        q = cv2.perspectiveTransform(np.float32([[[0, 0], [w, 0], [w, h], [0, h]]]), H)[0]
        area = cv2.contourArea(q, oriented=True) / (self.shape[0] * self.shape[1])
        return bool(cv2.isContourConvex(q.astype(np.float32))) and 0.2 < area < 8.0


class Landmarks:
    """Fixed marks on the bare board (lettering, cut-out corners, printed outlines) checked one by one.

    Share of them found in the right place = "is this the taught board?". Unlike whole-picture similarity it
    isn't fooled by the bench around a fixed camera, by uneven light or by a sheet of paper on one corner."""

    def __init__(self, ref: np.ndarray, mask: np.ndarray, n: int = 260):
        self.g = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY)
        self.k = ref.shape[1] / 1280                               # sizes below are for a 1280 px wide picture
        self.r, self.search = max(6, round(9 * self.k)), max(3, round(5 * self.k))
        m = self.r + self.search + 1
        inner = np.zeros_like(mask)
        inner[m:-m, m:-m] = cv2.erode(mask, np.ones((self.r, self.r), np.uint8))[m:-m, m:-m]
        pts = cv2.goodFeaturesToTrack(cv2.GaussianBlur(self.g, (3, 3), 0), n, 0.03, 14 * self.k, mask=inner, blockSize=5)
        pts = [] if pts is None else [(int(x), int(y)) for x, y in pts.reshape(-1, 2)]
        self.pts = [(x, y) for x, y in pts if self._patch(self.g, x, y, self.r).std() > 9]

    @staticmethod
    def _patch(g, x, y, r):
        return g[y - r:y + r + 1, x - r:x + r + 1]

    @property
    def usable(self) -> bool:
        return len(self.pts) >= 20

    def match(self, live: np.ndarray, valid: np.ndarray | None = None, reach: int | None = None):
        """(share found, where they should be, where they are): one entry per landmark found within `reach` px."""
        g = cv2.cvtColor(live, cv2.COLOR_BGR2GRAY)
        H, W = g.shape
        R = self.r + (reach or self.search)
        seen, want, got = 0, [], []
        for x, y in self.pts:
            if x < R or y < R or x + R >= W or y + R >= H:
                continue
            if valid is not None and not (valid[y - R, x - R] and valid[y + R, x + R] and valid[y - R, x + R]
                                          and valid[y + R, x - R]):
                continue
            seen += 1
            area = self._patch(g, x, y, R)
            if area.std() <= 3:
                continue
            _, v, _, at = cv2.minMaxLoc(cv2.matchTemplate(area, self._patch(self.g, x, y, self.r), cv2.TM_CCOEFF_NORMED))
            if v > 0.6:
                want.append((x, y))
                got.append((x - R + self.r + at[0], y - R + self.r + at[1]))
        return (len(want) / seen if seen >= 12 else 0.0), np.float32(want), np.float32(got)

    def score(self, live: np.ndarray, valid: np.ndarray | None = None) -> float:
        return self.match(live, valid)[0]

    def keep(self, img: np.ndarray) -> None:
        """Drop marks that aren't in this other picture of the same board (a loose tag, a pencil, a shadow)."""
        _, want, _ = self.match(img)
        held = {(int(x), int(y)) for x, y in want}
        left = [p for p in self.pts if p in held]
        if len(left) >= 20:
            self.pts = left

    def refine(self, live: np.ndarray, reach: int) -> np.ndarray | None:
        """Small correction (live -> taught position) worked out from marks all over the board, or None."""
        share, want, got = self.match(live, reach=reach)
        if share < 0.3 or len(want) < 12:
            return None
        # few marks can't pin down perspective: shift / turn / scale only
        if len(want) >= 40:
            H, inl = cv2.findHomography(got, want, cv2.RANSAC, 2.5 * max(1.0, self.k))
        else:
            M, inl = cv2.estimateAffinePartial2D(got, want, ransacReprojThreshold=2.5 * max(1.0, self.k))
            H = None if M is None else np.vstack([M, [0, 0, 1]])
        return H if H is not None and inl is not None and inl.sum() >= max(10, 0.4 * len(want)) else None


# ---------------------------------------------------------------- results
@dataclass
class ComponentResult:
    id: str
    label: str
    part_number: str
    expected: int
    found: int
    status: str        # OK | MISSING | SHORT | EXTRA | WRONG_PART (wrong colour/material) | GLARE | HIDDEN (can't be seen)
    score: float
    message: str
    roi: list[int]
    variant: str | None = None   # which allowed variant was seen when it isn't the usual one (e.g. "white")
    grid: list[int] | None = None          # grid parts: [rows, cols]
    empty_cells: list[list[int]] | None = None   # grid parts: [[row, col], ...] 1-based, cells with no part
    why: str = ""                          # what the camera saw that led to this status
    do: str = ""                           # what the operator should do about it


@dataclass
class InspectionResult:
    board_id: str
    board_ok: bool
    match_score: float
    passed: bool
    components: list[ComponentResult]
    message: str
    lighting_ok: bool = True        # False = image not fit to judge (too dark, glare, covered lens)
    lighting: dict | None = None    # brightness / clipped / relative-to-reference measurements
    code: str = "OK"                # OK | PARTS | WRONG_BOARD | BOARD_NOT_FOUND | LIGHTING | CAMERA | NOT_CHECKED
    reasons: list[dict] = field(default_factory=list)    # never empty unless passed: what / why / do
    warnings: list[str] = field(default_factory=list)    # doesn't stop a PASS (e.g. the camera has been bumped)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def problems(self) -> list[ComponentResult]:
        return [c for c in self.components if c.status != "OK"]


def component_status(c: Component, found: int, score: float, why: str = "") -> ComponentResult:
    exp = c.expected_count
    pn = f" ({c.part_number})" if c.part_number else ""
    if found == exp:
        st, msg, do = "OK", f"{c.label}: OK", ""
    elif found == 0:
        st, msg, do = "MISSING", f"MISSING {exp} x {c.label}{pn}", f"Put {exp} x {c.label} in its place on the board."
    elif found < exp:
        st, msg = "SHORT", f"Need {exp - found} more {c.label}{pn}  ({found}/{exp})"
        do = f"Add {exp - found} x {c.label}. Spread them out so none are hidden under another."
    else:
        st, msg = "EXTRA", f"Remove {found - exp} x {c.label}{pn}  ({found}/{exp})"
        do = f"Take out {found - exp} x {c.label}, or spread them out if the count is right."
    return ComponentResult(c.id, c.label, c.part_number, exp, found, st, round(score, 3), msg, c.roi,
                           why="" if st == "OK" else why, do=do)


def wrong_part(c: Component, seen: list[float] | None, score: float, want: str | None = None) -> ComponentResult:
    usual = c.material if c.material in colour.RULED and c.material != "colour" else colour.describe(c.colour_lab)
    accepted = " or ".join([usual] + list(c.alt_materials))          # e.g. "black or white"
    looks = colour.describe(seen)
    msg = f"WRONG PART? {c.label} should be {accepted}, this looks {looks}"
    why = f"Something is there, but it looks {looks} and this part was taught as {accepted}."
    if looks == accepted and seen and c.colour_lab:              # same colour word: say how it differs instead
        dl = seen[0] - c.colour_lab[0]
        shade = "lighter" if dl > 12 else "darker" if dl < -12 else "a different shade"
        msg = f"WRONG PART? {c.label} doesn't look like the taught part ({looks}, but {shade})"
        why = f"Something {looks} is there, but it is {shade} than the taught part or a different shape."
        why = why.replace("a different shade than the taught part or", "not the taught shade or it is")
    return ComponentResult(c.id, c.label, c.part_number, c.expected_count, 0, "WRONG_PART", round(score, 3), msg, c.roi,
                           why=why,
                           do=f"Swap it for the right {c.label}, or take out whatever is covering it.")


def part_reasons(comps: list[ComponentResult]) -> list[dict]:
    rank = {"MISSING": 0, "SHORT": 1, "WRONG_PART": 2, "EXTRA": 3, "GLARE": 4, "HIDDEN": 5}
    return [reason(c.status, c.message, c.why, c.do, c.label, c.part_number, c.roi)
            for c in sorted((c for c in comps if c.status != "OK"), key=lambda c: rank[c.status])]


def verdict(comps: list[ComponentResult]) -> str:
    bad = [c for c in comps if c.status != "OK"]
    return "PASS - board complete" if not bad else f"FAIL - {len(bad)} item(s) to fix"


# ---------------------------------------------------------------- inspector
class Inspector:
    def __init__(self, board: Board):
        self.board = board
        self.refs = board.refs()
        if not self.refs:
            raise ValueError(f"Board {board.board_id} has no reference image - teach it first")
        self.empty = board.empty()
        self.base = self.refs[0]
        # Align on the bare board when we have it: its features don't change when parts go missing.
        # Only the board itself counts: around a fixed camera the bench and bins look the same whatever board is down.
        self.board_mask = np.full(self.base.shape[:2], 255, np.uint8)
        if board.outline:
            self.board_mask[:] = 0
            cv2.fillConvexPoly(self.board_mask, np.int32(board.outline), 255)
        bare = self.empty if self.empty is not None else self.base
        if bare.shape[:2] != self.base.shape[:2]:
            bare = cv2.resize(bare, (self.base.shape[1], self.base.shape[0]))
        self.aligner = Aligner(bare, mask=self.board_mask if board.outline else None) if board.align else None
        # Bare-board area (outside every part box): confirms the right board and measures the lighting.
        self.bg_mask = self.board_mask.copy()
        for c in board.components:
            x, y, w, h = c.roi
            self.bg_mask[max(0, y):y + h, max(0, x):x + w] = 0
        self.landmarks = Landmarks(self.base, self.bg_mask)
        self._sift: Aligner | None = None
        self._last_H = None
        # Bring extra references (and the empty board) into reference #1's position AND lighting,
        # so references taught at different times of day compare like for like.
        extra = [self._to_base(r) for r in self.refs[1:]]
        if self.empty is not None:
            self.empty = self._to_base(self.empty)
        for img in [*extra, *([self.empty] if self.empty is not None else [])]:
            self.landmarks.keep(img)               # only marks seen in every taught picture are fixed to the board
        self.refs = [self.base] + [lighting.correct(r, self.base, self.bg_mask) for r in extra]
        if self.empty is not None:
            self.empty = lighting.correct(self.empty, self.base, self.bg_mask)
            if any(c.ref_fg_area <= 0 for c in board.components):
                self.calibrate()                   # board taught before colour learning: learn it now (in memory)
        self._last_H = None
        self._loose_near = {}
        if self.empty is not None:
            for c in board.components:
                if c.method == "count" and c.expected_count == 1 and c.colour_lab:
                    e = _crop(self.empty, c.roi)
                    self._loose_near[c.id] = float(np.median([
                        self._near_colour(c, _crop(r, c.roi), self._count_mask(c, _crop(r, c.roi), e)) for r in self.refs]))
        self.shapes = {c.id: self._shape(c, self.base) for c in board.components if self._handed(c)}

    def _valid(self, H, frame: np.ndarray) -> np.ndarray:
        """Bare-board area that the live picture actually covers."""
        if H is None:
            return self.bg_mask
        hh, ww = self.base.shape[:2]
        valid = cv2.warpPerspective(np.full(frame.shape[:2], 255, np.uint8), H, (ww, hh))
        return cv2.bitwise_and(self.bg_mask, cv2.erode(valid, np.ones((15, 15), np.uint8)))

    def _board_similarity(self, live: np.ndarray, mask: np.ndarray) -> float:
        """~1 = the taught board, ~0 = a different one. Marks on the bare board, or its overall look if it has few."""
        if self.landmarks.usable:
            return self.landmarks.score(live, None if mask is self.bg_mask else mask)
        s = 240 / live.shape[1]
        a, b, m = (cv2.resize(z, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) for z in (
            cv2.cvtColor(live, cv2.COLOR_BGR2GRAY), cv2.cvtColor(self.base, cv2.COLOR_BGR2GRAY), mask))
        k = m > 200
        if k.sum() < 200:   # parts cover the whole board: nothing to compare, trust alignment
            return 1.0
        a = cv2.GaussianBlur(a, (5, 5), 0).astype(np.float32)[k]
        b = cv2.GaussianBlur(b, (5, 5), 0).astype(np.float32)[k]
        a -= a.mean(); b -= b.mean()
        return float((a * b).sum() / (np.sqrt((a * a).sum() * (b * b).sum()) + 1e-6))

    def _to_base(self, img: np.ndarray) -> np.ndarray:
        if img.shape[:2] != self.base.shape[:2]:
            img = cv2.resize(img, (self.base.shape[1], self.base.shape[0]))
        if self.aligner is not None:
            warped, score, _ = self._find(img)
            if warped is not None and score > 0.2:
                return warped
        return img

    # ---- calibration: learn each part's difference level, size and colour from the taught images
    def calibrate(self) -> list[str]:
        notes = []
        for c in self.board.components:
            if self.empty is None:
                if c.method == "count" or c.material != "auto":
                    notes.append(f"{c.label}: needs an empty-board image for counting / colour checks - capture one")
                continue
            e = _crop(self.empty, c.roi)
            levels = []
            for r in self.refs:
                d = np.abs(_lab(cv2.GaussianBlur(_crop(r, c.roi), (5, 5), 0)) - _lab(cv2.GaussianBlur(e, (5, 5), 0)))
                diff = np.maximum(d[..., 0] * 0.5, np.maximum(d[..., 1], d[..., 2]) * 1.5)
                part = diff[diff > 8]                 # pixels that clearly changed when the part went on
                # half way between "no change" and the part's typical change: keeps the whole part (a white
                # part on a light board differs only a little) while ignoring noise and light drift
                levels.append(float(np.clip(0.5 * np.median(part), 12, 40)) if part.size else 25.0)
            c.fg_level = float(np.median(levels))
            fg_areas, mat_areas, pixels = [], [], []
            for r in self.refs:
                p = _crop(r, c.roi)
                fg = _fg_mask(p, e, c.fg_level) > 0
                lab = _lab(cv2.GaussianBlur(p, (3, 3), 0))
                fg_areas.append(int(fg.sum()))
                if fg.any():
                    pixels.append(lab[fg])
            c.colour_lab = [round(float(v), 1) for v in np.median(np.concatenate(pixels), axis=0)] if pixels else None
            for r in self.refs:
                p = _crop(r, c.roi)
                mat = self._material_mask(c, p, e)
                mat_areas.append(int(mat.sum()))
            c.ref_fg_area = float(np.median(fg_areas))
            c.ref_mat_area = float(np.median(mat_areas))
            if c.method == "count":
                counted = [cv2.countNonZero(self._count_mask(c, _crop(r, c.roi), e)) for r in self.refs]
                c.unit_area = float(np.median(counted)) / max(1, c.expected_count)
            if c.method == "grid":
                fracs = np.concatenate([self._cell_fill(c, _crop(r, c.roi), e).ravel() for r in self.refs])
                c.cell_fg = float(np.median(fracs))
                if c.cell_fg < 0.03:
                    notes.append(f"  ! {c.label}: parts hardly show against the board in their cells - check the grid size")
            seen = colour.describe(c.colour_lab)
            notes.append(f"{c.label}: looks {seen}" + (f", material {c.material}" if c.material != "auto" else
                         f" (suggest material '{colour.suggest(c.colour_lab)}')"))
            if c.material in colour.RULED and c.ref_mat_area < 0.25 * max(1.0, c.ref_fg_area):
                notes.append(f"  ! {c.label}: taught part doesn't look {c.material} under this light - check the setting")
        return notes

    def _something(self, c: Component, patch: np.ndarray, empty_patch: np.ndarray):
        """(median colour of whatever is in the pocket, True if it covers a part-sized area)."""
        fg = _fg_mask(patch, empty_patch, min(c.fg_level, SOMETHING)) > 0
        if not fg.any():
            return None, False
        seen = [float(v) for v in np.median(_lab(cv2.GaussianBlur(patch, (3, 3), 0))[fg], axis=0)]
        return seen, fg.sum() >= 0.4 * c.ref_fg_area

    # ---- handedness: LH / RH parts that look identical except mirrored
    def _handed(self, c: Component) -> bool:
        return (self.empty is not None and c.method == "presence" and c.ref_fg_area > 0
                and c.material in colour.RULED)          # bags / auto parts change shape every placement

    def _shape(self, c: Component, img: np.ndarray) -> np.ndarray:
        """Part outline inside its box, small (<= 64 px) and softened so a few mm of placement doesn't matter."""
        m = self._material_mask(c, _crop(img, c.roi), _crop(self.empty, c.roi)).astype(np.float32)
        h, w = m.shape
        s = 64.0 / max(h, w)
        m = cv2.resize(m, (max(8, round(w * s)), max(8, round(h * s))), interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(m, (5, 5), 0)

    @staticmethod
    def _best_match(live: np.ndarray, tmpl: np.ndarray) -> float:
        """Best normalised match of the template anywhere within +-15% of the box (placement tolerance)."""
        ph, pw = int(tmpl.shape[0] * 0.15) + 1, int(tmpl.shape[1] * 0.15) + 1
        padded = cv2.copyMakeBorder(live, ph, ph, pw, pw, cv2.BORDER_CONSTANT, value=0)
        if tmpl.std() < 1e-3 or live.std() < 1e-3:
            return 0.0
        return float(cv2.matchTemplate(padded, tmpl, cv2.TM_CCOEFF_NORMED).max())

    def _mirrored(self, c: Component, live: np.ndarray) -> bool:
        ref = self.shapes.get(c.id)
        if ref is None:
            return False
        cur = self._shape(c, live)
        if cur.shape != ref.shape:
            cur = cv2.resize(cur, (ref.shape[1], ref.shape[0]))
        same = self._best_match(cur, ref)
        flipped = max(self._best_match(cur, np.ascontiguousarray(ref[:, ::-1])),
                      self._best_match(cur, np.ascontiguousarray(ref[::-1, :])))
        # a symmetric part matches its mirror equally well, so only a clear win for the mirror counts
        if flipped <= same + 0.12 or same >= 0.85:
            return False
        # a knob that has only been turned also looks like its mirror: allow for turning before calling it other-hand
        return self._turned(cur, ref[:, ::-1]) > self._turned(cur, ref) + 0.06

    def _turned(self, live: np.ndarray, tmpl: np.ndarray) -> float:
        """Best match of the part turned any way round."""
        n = max(tmpl.shape) + 24
        sq = np.zeros((n, n), np.float32)
        y, x = (n - tmpl.shape[0]) // 2, (n - tmpl.shape[1]) // 2
        sq[y:y + tmpl.shape[0], x:x + tmpl.shape[1]] = tmpl
        return max(self._best_match(cv2.warpAffine(sq, cv2.getRotationMatrix2D((n / 2, n / 2), a, 1), (n, n)), live)
                   for a in range(0, 360, 12))

    def _cell_fill(self, c: Component, patch: np.ndarray, empty_patch: np.ndarray) -> np.ndarray:
        """rows x cols array: share of each cell's centre (outer 18% trimmed) covered by a part."""
        mask = self._count_mask(c, patch, empty_patch) > 0
        h, w = mask.shape
        out = np.zeros((c.grid_rows, c.grid_cols), np.float32)
        for r in range(c.grid_rows):
            for k in range(c.grid_cols):
                y0, y1 = int(h * r / c.grid_rows), int(h * (r + 1) / c.grid_rows)
                x0, x1 = int(w * k / c.grid_cols), int(w * (k + 1) / c.grid_cols)
                dy, dx = int((y1 - y0) * 0.18), int((x1 - x0) * 0.18)
                cell = mask[y0 + dy:y1 - dy, x0 + dx:x1 - dx]
                out[r, k] = float(cell.mean()) if cell.size else 0.0
        return out

    def _grid(self, c: Component, live: np.ndarray):
        """One part per cell: found = filled cells; info['empty'] = 1-based [row, col] of empty cells."""
        if self.empty is None or c.cell_fg <= 0:
            return self._presence(c, live)
        fill = self._cell_fill(c, _crop(live, c.roi), _crop(self.empty, c.roi))
        filled = fill >= max(0.02, 0.35 * c.cell_fg)
        empty = [[int(r) + 1, int(k) + 1] for r, k in zip(*np.where(~filled))]
        return int(filled.sum()), float(fill.mean() / max(c.cell_fg, 1e-6)), {"empty": empty}

    def _count_mask(self, c: Component, patch: np.ndarray, empty_patch: np.ndarray) -> np.ndarray:
        """Count shape from the difference mask; with a material rule, keep only blobs that are mostly
        that material (a hand, rag or wrong fastener in the pocket isn't counted)."""
        fg = _fg_mask(patch, empty_patch, c.fg_level)
        if c.material not in colour.RULED:
            return fg
        lab = _lab(cv2.GaussianBlur(patch, (3, 3), 0))
        allowed = self._allowed(c)
        rule = np.zeros(fg.shape, bool)
        for m in allowed:                                  # any allowed variant counts (black or zinc bolts...)
            r = colour.class_mask(lab, m, c.colour_lab if m == c.material else None)
            rule |= r if r is not None else (fg > 0)
        n, lab_ids, stats, _ = cv2.connectedComponentsWithStats(fg)
        keep = np.zeros(n, bool)
        for i in range(1, n):
            blob = lab_ids == i
            keep[i] = rule[blob].mean() >= 0.5
        return (keep[lab_ids] & (fg > 0)).astype(np.uint8) * 255

    def _material_mask(self, c: Component, patch: np.ndarray, empty_patch: np.ndarray) -> np.ndarray:
        """Pixels that differ from the empty board AND (for ruled materials) look like the part's material."""
        fg = _fg_mask(patch, empty_patch, c.fg_level) > 0
        rule = colour.class_mask(_lab(cv2.GaussianBlur(patch, (3, 3), 0)), c.material, c.colour_lab)
        return fg if rule is None else (fg & rule)

    # ---- per component checks
    def _allowed(self, c: Component) -> list[str]:
        """Accepted materials: the usual one plus its allowed variants (e.g. black, or white)."""
        return [c.material] + list(c.alt_materials)

    def _presence(self, c: Component, live: np.ndarray):
        """-> (found, score, info); info may hold 'variant' (an allowed non-usual colour was seen, e.g. white)
        or 'wrong' (median colour of a wrong part) + 'want' (the accepted colours)."""
        p = _crop(live, c.roi)
        d_full = min(_patch_dist(p, _crop(r, c.roi)) for r in self.refs)
        if self.empty is not None:
            d_empty = _patch_dist(p, _crop(self.empty, c.roi))
            score = d_empty / (d_full + d_empty + 1e-6)          # 1 = looks like full, 0 = looks empty
        else:
            score = float(np.clip(1.0 - d_full * 2, 0, 1))         # similarity to reference only
        found = c.expected_count if score >= c.threshold else 0
        if self.empty is None or c.ref_fg_area <= 0:
            return found, score, {} if found else {"why": (
                f"This spot is only {score:.0%} like the taught photo of the part (needs {c.threshold:.0%}). No photo of "
                f"the empty board was taught, so a moved part and a missing part look the same.")}
        allowed = self._allowed(c)
        e = _crop(self.empty, c.roi)
        seen, something_there = self._something(c, p, e)
        why = (f"The spot looks more like the empty board than the part ({score:.0%} part, needs {c.threshold:.0%}).")
        wrong = None
        # 1) the usual material (learned colour profile)
        if c.material in colour.RULED and c.ref_mat_area > 0:
            mat_area = int(self._material_mask(c, p, e).sum())
            if mat_area < 0.4 * c.ref_mat_area:
                found = 0                                          # not enough of the usual colour
                why = (f"Only {mat_area / c.ref_mat_area:.0%} of the {c.material} area this part normally shows is there "
                       f"(needs 40%).")
                if something_there and mat_area < 0.25 * c.ref_mat_area:
                    wrong = seen
        elif something_there and colour.distance(seen, c.colour_lab) > colour.PROFILE_TOL.get(c.material, 45):
            found, wrong = 0, seen
        if found:
            if self._mirrored(c, live):
                return 0, score, {"mirrored": True}
            return found, score, {}
        # 2) an allowed variant (e.g. the white version of a usually-black bracket)
        fg = _fg_mask(p, e, min(c.fg_level, SOMETHING)) > 0
        lab = _lab(cv2.GaussianBlur(p, (3, 3), 0))
        for m in [m for m in allowed if m != c.material]:
            if (fg & colour.class_mask(lab, m)).sum() >= 0.5 * c.ref_fg_area:
                return c.expected_count, score, {"variant": m}
        if wrong is not None or (something_there and c.alt_materials):
            return 0, score, {"wrong": seen, "want": " or ".join(allowed)}
        if something_there:
            why += " Something is there: it may be lying differently, partly covered, or not this part."
        return 0, score, {"why": why}

    def _count(self, c: Component, live: np.ndarray):
        if self.empty is None or c.unit_area <= 0:
            return self._presence(c, live)
        allowed = self._allowed(c)
        mask = self._count_mask(c, _crop(live, c.roi), _crop(self.empty, c.roi))
        area = cv2.countNonZero(mask)
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        blobs = int((stats[1:, cv2.CC_STAT_AREA] >= 0.5 * c.unit_area).sum()) if n > 1 else 0
        by_area = int(round(area / c.unit_area))
        found = max(by_area, blobs) if by_area > 0 else 0
        if c.expected_count == 1:                              # one loose item (bag, sheet, keys) lying anywhere
            found = int(area >= 0.4 * c.unit_area) + int(area >= 2.2 * c.unit_area)
            if found and c.material not in colour.RULED and c.colour_lab:
                near = self._near_colour(c, _crop(live, c.roi), mask)
                want = self._loose_near.get(c.id, 0.0)
                if want and near < 0.2 * want:                 # something is lying there, but not this
                    seen, _ = self._something(c, _crop(live, c.roi), _crop(self.empty, c.roi))
                    return 0, 0.0, {"wrong": seen, "want": colour.describe(c.colour_lab)}
        why = (f"The parts seen in its box cover the area of about {area / c.unit_area:.1f} (needs {c.expected_count}), "
               f"in {blobs} separate piece{'' if blobs == 1 else 's'}.")
        if area == 0:
            why = "Its box looks the same as the empty board."
        if found == 0 and c.material in colour.RULED and c.ref_fg_area > 0:
            seen, something_there = self._something(c, _crop(live, c.roi), _crop(self.empty, c.roi))
            if something_there:                                # parts are there, but the wrong colour
                return 0, 0.0, {"wrong": seen, "want": " or ".join(allowed)}
        return found, area / (c.unit_area * c.expected_count), {"why": why}

    def _near_colour(self, c: Component, patch: np.ndarray, mask: np.ndarray) -> float:
        """Area of the item that is close to its taught colour."""
        lab = _lab(cv2.GaussianBlur(patch, (3, 3), 0))
        d = np.linalg.norm(lab - np.float32(c.colour_lab), axis=2)
        return float(((d < 40) & (mask > 0)).sum())

    def _refuse(self, code: str, message: str, why: str, do: str, score: float = 0.0, lit=None) -> InspectionResult:
        """The board itself can't be confirmed, so no part is judged."""
        return InspectionResult(self.board.board_id, False, round(score, 3), False, [], message, code=code,
                                lighting=None if lit is None else vars(lit), reasons=[reason(code, message, why, do)])

    def _shift(self, H, frame) -> float:
        """How far the board sits from where it was taught, as a share of the picture width (fixed camera)."""
        if H is None:
            return 0.0
        h, w = self.base.shape[:2]
        box = np.float32(self.board.outline or [[0, 0], [w, 0], [w, h], [0, h]]).reshape(1, -1, 2)
        live = cv2.perspectiveTransform(box, np.linalg.inv(H))[0] * [w / frame.shape[1], h / frame.shape[0]]
        return float(np.linalg.norm(live - box[0], axis=1).max() / w)

    def _warp(self, frame, H):
        h, w = self.base.shape[:2]
        return cv2.warpPerspective(frame, H, (w, h), borderMode=cv2.BORDER_CONSTANT)

    def _settle(self, frame: np.ndarray, H: np.ndarray, reaches) -> tuple:
        """Fine-tune a rough position with the board's own marks. (picture, share of marks found, homography)"""
        live = self._warp(frame, H)
        for reach in reaches:
            R = self.landmarks.refine(live, max(3, round(reach * self.landmarks.k)))
            if R is None:
                break
            if not self.aligner._sane(R @ H, frame.shape):
                break
            H = R @ H
            live = self._warp(frame, H)
        return live, self.landmarks.score(live, self._valid(H, frame)), H

    def _find(self, frame: np.ndarray):
        """(board as taught | None, score, homography). Cheapest first: a fixed camera's board hasn't moved, or sits
        where it was a moment ago; only then search the whole picture."""
        if self.aligner is None:
            return frame, 1.0, None
        if not self.landmarks.usable:                       # hardly any marks on the board: search every time
            return self.aligner.align(frame)
        S = np.diag([self.base.shape[1] / frame.shape[1], self.base.shape[0] / frame.shape[0], 1.0])
        best = (None, 0.0, None)
        for H in (S, self._last_H):
            if H is None:
                continue
            got = self._settle(frame, H, (14, 5))
            if got[1] > best[1]:
                best = got
            if best[1] >= 0.75:
                break
        need = self.board.min_match_score
        if best[1] < 0.75:
            for method in ("orb", "sift"):
                if method == "sift":
                    if best[1] >= need or not lighting.assess(frame).ok:     # found, or too dark to be worth it
                        break
                    self._sift = self._sift or Aligner(self.empty if self.empty is not None else self.base, 3000,
                                                       self.board_mask if self.board.outline else None, "sift")
                a = self.aligner if method == "orb" else self._sift
                live, _, H = a.align(frame)
                if H is not None:
                    got = self._settle(frame, H, (24, 12, 5))
                    if got[1] > best[1]:
                        best = got
                elif a is self._sift and not self.aligner.why:
                    self.aligner.why = a.why
        self._last_H = best[2] if best[1] >= need else None
        if best[1] < 0.12:                                  # nothing board-like at all
            return None, best[1], None
        return best

    def inspect(self, frame: np.ndarray, board_ok_override: bool | None = None):
        """Return (InspectionResult, aligned_frame)."""
        bid = self.board.board_id
        if frame.shape[:2] != self.base.shape[:2] and self.aligner is None:
            frame = cv2.resize(frame, (self.base.shape[1], self.base.shape[0]))
        live, score, H = self._find(frame)
        if live is None:
            q = lighting.assess(frame)
            if not q.ok:                         # can't even find the board because it's too dark / blown out
                return self._unfit(q, frame), frame
            return self._refuse("BOARD_NOT_FOUND", f"WRONG BOARD or board not in view - {bid} not found",
                                self.aligner.why or "None of the marks printed or cut into this board can be seen.",
                                f"Put the {bid} board flat under the camera with all four corners in the picture and "
                                f"nothing covering it. Different board? Go back and pick its model.", score, q), frame
        mask = self._valid(H, frame)
        q = lighting.assess(live, self.base, mask)
        if not q.ok:
            return self._unfit(q, live), live
        raw = live
        live = lighting.correct(live, self.base, mask)
        same = self._board_similarity(live, mask)
        score = same if self.landmarks.usable else min(score, same)
        need = self.board.min_match_score
        if board_ok_override is False:
            return self._refuse("WRONG_BOARD", "WRONG BOARD - label does not match selected board",
                                f"The label on this board belongs to another model, not {bid}.",
                                f"Put the {bid} board down, or go back and pick the model on the label.", score, q), frame
        if score < need:
            sharp = lighting.sharpness(raw, self.board_mask) / max(1e-6, lighting.sharpness(self.base, self.board_mask))
            if sharp < 0.35:
                return self._refuse("CAMERA", "CHECK CAMERA - picture is out of focus",
                                    f"The picture has only {sharp:.0%} of the sharpness of the taught photo, so marks on the "
                                    f"board can't be read.", "Clean the lens, check the camera hasn't been knocked, then "
                                    "press Lock focus on the Setup page.", score, q), frame
            return self._refuse("WRONG_BOARD", f"WRONG BOARD - this doesn't look like {bid}",
                                f"Only {score:.0%} of the marks on the bare board match the taught photo (needs {need:.0%}).",
                                f"Put the {bid} board down, or go back and pick the right model. Same board? Take papers, "
                                f"tools and hands off it.", score, q), frame
        inside = None if H is None else cv2.warpPerspective(np.full(frame.shape[:2], 255, np.uint8), H,
                                                            (self.base.shape[1], self.base.shape[0]))
        comps = [self._check(c, live, raw, inside) for c in self.board.components]
        glare = [r for r in comps if r.status == "GLARE"]
        hidden = [r for r in comps if r.status == "HIDDEN"]
        msg = verdict(comps)
        if hidden:
            msg = f"CHECK CAMERA - {len(hidden)} item(s) outside the picture"
        elif glare:
            msg = f"CHECK LIGHTING - glare on {len(glare)} item(s)"
        if hidden or glare:
            q.ok, q.message = False, msg
        bad = part_reasons(comps)
        warn = []
        shift = self._shift(H, frame)
        if shift > self.moved_warn:
            warn.append(f"The board or camera has moved {shift:.0%} of the picture since this board was taught. The check "
                        f"allows for it, but push the board back to its stops or straighten the camera.")
        return InspectionResult(bid, True, round(score, 3), not bad, comps, msg, lighting_ok=q.ok, lighting=vars(q),
                                code="CAMERA" if hidden else "LIGHTING" if glare else "PARTS" if bad else "OK",
                                reasons=bad, warnings=warn), live

    moved_warn = 0.03

    def _check(self, c: Component, live: np.ndarray, raw: np.ndarray, inside: np.ndarray | None = None) -> ComponentResult:
        """One part: status plus what was seen."""
        cut = 0.0 if inside is None else float((_crop(inside, c.roi) < 128).mean())
        if cut > 0.08:                                          # never judge what the camera can't see
            return ComponentResult(c.id, c.label, c.part_number, c.expected_count, 0, "HIDDEN", 0.0,
                                   f"Can't see {c.label} - outside the picture", c.roi,
                                   why=f"{cut:.0%} of its spot on the board is outside the picture.",
                                   do="Get the whole board in the picture: push it back to its stops, or move the camera back.")
        blown = float((_crop(raw, c.roi).min(axis=2) >= lighting.CLIP).mean())
        if blown > 0.3 and c.material == "white" and c.method == "presence":
            return component_status(c, c.expected_count, 1.0)   # only a bright neutral part blows out every
        if blown > 0.3:                                         # colour: the white part is there
            return ComponentResult(c.id, c.label, c.part_number, c.expected_count, 0, "GLARE", 0.0,
                                   f"Can't see {c.label} - glare, adjust the light", c.roi,
                                   why=f"{blown:.0%} of its spot is burnt out to pure white, so nothing can be seen there.",
                                   do="Move the lamp or shade the reflection, then check again.")
        found, s, info = {"count": self._count, "grid": self._grid}.get(c.method, self._presence)(c, live)
        if c.method == "grid" and "empty" in info:
            r = component_status(c, found, s)
            if info["empty"]:
                cells = ", ".join(f"R{a}C{b}" for a, b in info["empty"][:8]) + (" ..." if len(info["empty"]) > 8 else "")
                r.message += f" - empty: {cells}"
                r.why = f"No part seen in {len(info['empty'])} of {c.expected_count} places (R = row, C = column): {cells}."
                r.do = f"Fill the crossed places with {c.label}."
            r.grid, r.empty_cells = [c.grid_rows, c.grid_cols], info["empty"]
            return r
        if info.get("mirrored"):
            return ComponentResult(c.id, c.label, c.part_number, c.expected_count, 0, "WRONG_PART", round(s, 3),
                                   f"WRONG PART? {c.label} looks mirrored - other-hand part fitted?", c.roi,
                                   why="Its outline fits the mirror image of the taught part better than the part itself.",
                                   do=f"Check left / right hand and fit the correct {c.label}.")
        if "wrong" in info:
            return wrong_part(c, info["wrong"], s, info.get("want"))
        if info.get("variant") and found == c.expected_count:
            return ComponentResult(c.id, c.label, c.part_number, c.expected_count, found, "OK", round(s, 3),
                                   f"{c.label}: OK ({info['variant']} variant)", c.roi, info["variant"])
        return component_status(c, found, s, info.get("why", ""))

    def _unfit(self, q: "lighting.Quality", img: np.ndarray) -> InspectionResult:
        code = "CAMERA" if q.message.startswith("CHECK CAMERA") else "LIGHTING"
        return InspectionResult(self.board.board_id, False, 0.0, False, [], q.message, lighting_ok=False,
                                lighting=vars(q), code=code, reasons=[reason(code, q.message, q.why, q.do)])


# ---------------------------------------------------------------- drawing
# pass / fail colours are the ones on the Production Controls screens (#2E7D32, #B3261E); bronze #876044
GREEN, RED, GREY, WHITE = (50, 125, 46), (30, 38, 179), (51, 51, 51), (255, 255, 255)


def annotate(img: np.ndarray, res: InspectionResult) -> np.ndarray:
    out = img.copy()
    k = out.shape[1] / 1280                              # same look at 720p and 1080p
    t = max(1, round(2 * k))
    for c in res.components:
        x, y, w, h = c.roi
        col = GREEN if c.status == "OK" else RED
        if c.grid:
            rows, cols = c.grid
            for i in range(1, rows):
                cv2.line(out, (x, y + h * i // rows), (x + w, y + h * i // rows), col, 1)
            for i in range(1, cols):
                cv2.line(out, (x + w * i // cols, y), (x + w * i // cols, y + h), col, 1)
            for r_, k_ in c.empty_cells or []:
                cx0, cy0 = x + w * (k_ - 1) // cols, y + h * (r_ - 1) // rows
                cx1, cy1 = x + w * k_ // cols, y + h * r_ // rows
                cv2.line(out, (cx0 + 4, cy0 + 4), (cx1 - 4, cy1 - 4), RED, t + 1)
                cv2.line(out, (cx0 + 4, cy1 - 4), (cx1 - 4, cy0 + 4), RED, t + 1)
        cv2.rectangle(out, (x, y), (x + w, y + h), col, t + 1)
        if c.status != "OK":                             # a word on every problem: never colour alone
            tag = f"{c.label} {c.found}/{c.expected}"
            (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.6 * k, t)
            tx, ty = min(x, max(0, out.shape[1] - tw - 6)), max(th + 8, y)
            cv2.rectangle(out, (tx, ty - th - 8), (tx + tw + 6, ty), col, -1)
            cv2.putText(out, tag, (tx + 3, ty - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.6 * k, WHITE, t)
    banner = GREEN if res.passed else (GREY if not res.lighting_ok else RED)
    cv2.rectangle(out, (0, 0), (out.shape[1], round(44 * k)), banner, -1)
    text = f"{res.board_id}: {res.message}"
    fs = 0.9 * k
    tw = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, fs, t)[0][0]
    fs *= min(1.0, (out.shape[1] - 24 * k) / max(1, tw))
    cv2.putText(out, text, (round(12 * k), round(31 * k)), cv2.FONT_HERSHEY_SIMPLEX, fs, WHITE, t)
    return out
