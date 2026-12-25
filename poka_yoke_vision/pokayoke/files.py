"""Safe file handling: atomic writes (a power cut never leaves half a file), JSON that tolerates a
Windows BOM, and image read/write that works on any Windows path (accents, macrons, OneDrive names)."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

import cv2
import numpy as np


def _replace(tmp: Path, path: Path) -> None:
    """os.replace, retried: Box Drive, OneDrive and antivirus briefly lock files on Windows."""
    for i in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 5:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.1 * (i + 1))


def write_bytes(path: Path, data: bytes) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    _replace(tmp, path)
    return path


def write_json(path: Path, obj) -> Path:
    return write_bytes(path, json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8"))


def read_json(path: Path) -> dict:
    """Raises ValueError naming the file, so the screen can say exactly which file is damaged."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is damaged (line {e.lineno}: {e.msg})") from e


def read_image(path: Path) -> np.ndarray | None:
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None


def write_image(path: Path, img: np.ndarray, quality: int = 90) -> Path:
    ext = Path(path).suffix.lower() or ".jpg"
    ok, buf = cv2.imencode(ext, img, [cv2.IMWRITE_JPEG_QUALITY, quality] if ext in (".jpg", ".jpeg") else [])
    if not ok:
        raise OSError(f"Could not encode the picture for {path}")
    return write_bytes(Path(path), buf.tobytes())


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(s).strip()).strip("-.")


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
