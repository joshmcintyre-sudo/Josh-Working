"""Which taught board is this? Used to name the board when the wrong one is under the camera, and by the
phone check. Coarse pass (small ORB) over every board, then the full landmark check on the best few."""
from __future__ import annotations

import cv2
import numpy as np

from . import lighting
from .board import BoardLibrary

_cache: dict[tuple, tuple] = {}


def _small(img: np.ndarray, w: int = 800) -> np.ndarray:
    s = w / max(img.shape[:2])
    return cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else img


def _features(orb, img, mask=None):
    return orb.detectAndCompute(lighting.clahe_gray(img), mask)


def rank(lib: BoardLibrary, frame: np.ndarray, skip: str | None = None) -> list[tuple[str, int]]:
    """[(board_id, matching points)] best first."""
    orb, bf = cv2.ORB_create(1200), cv2.BFMatcher(cv2.NORM_HAMMING)
    kp, des = _features(orb, _small(frame))
    out = []
    if des is None:
        return out
    for b in lib._all():
        if b.board_id == skip or not b.taught:
            continue
        key = (str(b.folder), b.version, b.updated_at)
        if key not in _cache:
            img = b.empty()
            if img is None:
                img = next(iter(b.refs()), None)
            if img is None:
                continue
            small = _small(img)
            mask = None
            if b.outline:
                mask = np.zeros(small.shape[:2], np.uint8)
                cv2.fillConvexPoly(mask, np.int32(np.float32(b.outline) * small.shape[1] / img.shape[1]), 255)
            k, d = _features(orb, small, mask)
            _cache[key] = (np.float32([p.pt for p in k]), d)
        pts, d = _cache[key]
        if d is None or len(d) < 20:
            continue
        good = [m for m, *n in bf.knnMatch(des, d, k=2) if n and m.distance < 0.75 * n[0].distance]
        if len(good) < 12:
            continue
        H, mask = cv2.findHomography(np.float32([kp[m.queryIdx].pt for m in good]),
                                     np.float32([pts[m.trainIdx] for m in good]), cv2.RANSAC, 4.0)
        if H is not None and mask.sum() >= 12:
            out.append((b.board_id, int(mask.sum())))
    return sorted(out, key=lambda t: -t[1])


def identify(lib: BoardLibrary, frame: np.ndarray, skip: str | None = None) -> str | None:
    """The one taught board this clearly is, or None."""
    from .inspector import Inspector
    best, best_score = None, 0.0
    for bid, _ in rank(lib, frame, skip)[:3]:
        try:
            r, _ = Inspector(lib.get(bid)).inspect(frame)
        except (ValueError, OSError):
            continue
        if r.board_ok and r.match_score > best_score:
            best, best_score = bid, r.match_score
    return best
