"""USB camera: always the newest picture, and it always knows when there isn't one.

A picture older than `stale` seconds is never handed out, so an unplugged, frozen or hung camera can't
leave a good picture on screen that then passes. The grab thread reconnects by itself.
"""
from __future__ import annotations

import platform
import threading
import time
import zlib

import cv2
import numpy as np

from .files import read_image


class CameraError(RuntimeError):
    """Message is written for the operator: what is wrong and what to do."""


def _backends() -> list[int]:
    return [cv2.CAP_DSHOW, cv2.CAP_MSMF] if platform.system() == "Windows" else [cv2.CAP_ANY]


def open_capture(index: int, width: int, height: int, focus=None):
    """An opened VideoCapture, or None. MJPG first: USB 2 can't carry uncompressed 1080p."""
    for b in _backends():
        cap = cv2.VideoCapture(index, b)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if focus is not None:                       # fixed camera: a locked focus can't hunt mid-check
                cap.set(cv2.CAP_PROP_AUTOFOCUS, 0)
                cap.set(cv2.CAP_PROP_FOCUS, float(focus))
            return cap
        cap.release()
    return None


class Camera:
    def __init__(self, index: int = 0, width: int = 1920, height: int = 1080, focus=None, stale: float = 3.0,
                 opener=open_capture):
        self.index, self.width, self.height, self.focus, self.stale = index, width, height, focus, stale
        self.opener = opener
        self.frame: np.ndarray | None = None
        self._at = 0.0                       # when self.frame arrived
        self._changed = 0.0                  # when the picture last differed from the one before it
        self._sig = None
        self._want_focus = threading.Event()
        self._focus_seen: float | None = None
        self._lock = threading.Lock()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self.reason = ""                     # why there's no picture ("" = fine)

    # ---- lifecycle
    @property
    def is_open(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def open(self) -> None:
        """Start the camera and wait for its first picture. Raises CameraError saying why not."""
        if self.is_open and self.read() is not None:
            return
        self.close()
        cap = self.opener(self.index, self.width, self.height, self.focus)
        if cap is None:
            self.reason = (f"Camera {self.index} isn't there. Check its USB plug, close Teams / Zoom / the Windows "
                           f"Camera app if one is using it, then try again. Different camera? Pick it on the Setup page.")
            raise CameraError(self.reason)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, args=(cap, self._stop), daemon=True)
        self._thread.start()
        t0 = time.time()
        while self.frame is None and time.time() - t0 < 6:
            time.sleep(0.05)
        if self.frame is None:
            self.close()
            self.reason = (f"Camera {self.index} opened but sent no picture. Another program may be using it "
                           f"(Teams, Zoom, Windows Camera), or Windows is blocking camera access "
                           f"(Settings > Privacy > Camera). Fix that, or unplug the camera and plug it back in.")
            raise CameraError(self.reason)
        time.sleep(0.5)                      # let auto-exposure settle
        self.reason = ""

    def _loop(self, cap, stop: threading.Event):
        """Only this thread touches the capture, so it can't be released in the middle of a read."""
        bad_since, next_open = None, 0.0
        try:
            while not stop.is_set():
                if cap is None:                                    # lost: keep trying to get it back
                    if time.time() < next_open:
                        stop.wait(0.1)
                        continue
                    next_open = time.time() + 2.0
                    cap = self.opener(self.index, self.width, self.height, self.focus)
                    continue
                ok, f = cap.read()
                now = time.time()
                if ok and f is not None and f.size:
                    bad_since = None
                    sig = zlib.crc32(np.ascontiguousarray(f[::8]))  # a live sensor always has some noise
                    with self._lock:
                        if sig != self._sig:
                            self._sig, self._changed = sig, now
                        self.frame, self._at = f, now
                    if self._want_focus.is_set():
                        self._focus_seen = float(cap.get(cv2.CAP_PROP_FOCUS))
                        self._want_focus.clear()
                    stop.wait(0.05)                                # ~10-15 pictures/s is plenty
                else:
                    bad_since = bad_since or now
                    if now - bad_since > 1.0:
                        cap.release()
                        cap, bad_since, next_open = None, None, now + 1.0
                    stop.wait(0.05)
        finally:
            if cap is not None:
                cap.release()

    def close(self) -> None:
        t, self._thread = self._thread, None
        if self._stop is not None:
            self._stop.set()
        if t is not None and t is not threading.current_thread():
            t.join(timeout=4)
        with self._lock:
            self.frame, self._at, self._changed, self._sig = None, 0.0, 0.0, None

    # ---- pictures
    def read(self) -> np.ndarray | None:
        """The newest picture, or None when the camera is closed, lost or frozen (see .reason)."""
        with self._lock:
            if self.frame is None:
                return None
            now = time.time()
            if now - self._at > self.stale:
                self.reason = (f"Lost the camera: no new picture for {now - self._at:.0f} s. Check its USB plug and "
                               f"cable. It reconnects by itself.")
                return None
            if now - self._changed > max(self.stale, 4.0) and self._sig is not None:
                self.reason = ("The camera picture is frozen (exactly the same picture over and over). Check nothing "
                               "covers the lens, then unplug the camera, wait 5 s and plug it back in.")
                return None
            self.reason = ""
            return self.frame.copy()

    def current_focus(self) -> float | None:
        """Focus position the camera reports now (to lock it on the Setup page), None if it doesn't say."""
        if not self.is_open:
            return None
        self._focus_seen = None
        self._want_focus.set()
        t0 = time.time()
        while self._want_focus.is_set() and time.time() - t0 < 2:
            time.sleep(0.05)
        return self._focus_seen if self._focus_seen is not None and self._focus_seen >= 0 else None

    def state(self) -> dict:
        f = self.read()
        return {"open": self.is_open, "ok": f is not None, "reason": self.reason, "index": self.index,
                "size": None if f is None else [f.shape[1], f.shape[0]]}


class FileCamera(Camera):
    """Stand-in that serves a still picture (demo and tests). `lost` simulates an unplugged camera."""

    def __init__(self, path: str = ""):
        super().__init__()
        self.path, self.lost = path, False
        self._opened = False

    @property
    def is_open(self) -> bool:
        return self._opened

    def open(self):
        if self.lost:
            self.reason = "Camera 0 isn't there. Check its USB plug."
            raise CameraError(self.reason)
        if self.frame is None:
            self.frame = read_image(self.path)
        if self.frame is None:
            raise CameraError(f"Cannot read the picture {self.path}")
        self._opened, self.reason = True, ""

    def read(self):
        if self.lost:
            self.reason = "Lost the camera: no new picture. Check its USB plug and cable. It reconnects by itself."
            return None
        self.reason = ""
        return None if self.frame is None else self.frame.copy()

    def close(self):
        self._opened = False


def probe(width: int = 1280, height: int = 720, last: int = 5, skip: dict | None = None, opener=open_capture) -> list[dict]:
    """Every camera Windows can open, with a picture of what it sees, so the user picks by looking.
    skip = {index: frame} for a camera this app already has open."""
    out, misses = [], 0
    for i in range(last + 1):
        frame = (skip or {}).get(i)
        if frame is None:
            cap = opener(i, width, height)
            if cap is None:
                misses += 1
                if misses >= 3:                      # three gaps in a row: no more cameras
                    break
                continue
            t0 = time.time()
            while time.time() - t0 < 2.0:            # first pictures are dark while exposure settles
                ok, f = cap.read()
                if ok and f is not None and f.size:
                    frame = f
                    if time.time() - t0 > 0.8:
                        break
            cap.release()
        misses = 0
        out.append({"index": i, "ok": frame is not None, "frame": frame,
                    "size": None if frame is None else [frame.shape[1], frame.shape[0]],
                    "reason": "" if frame is not None else "Opened but sent no picture - another program may be using it"})
    return out
