"""Append-only audit log: who did what, when, on which station, with before / after values.
One JSON line per event in <results>/audit.jsonl. The app only ever adds lines to it."""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path


class Audit:
    def __init__(self, path: Path, station: str):
        self.path, self.station = Path(path), station
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def add(self, action: str, who: str = "", target: str = "", before=None, after=None, note: str = "") -> None:
        row = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "station": self.station,
               "who": who or "operator", "action": action, "target": target, "before": before, "after": after,
               "note": note}
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    def tail(self, n: int = 200) -> list[dict]:
        if not self.path.exists():
            return []
        with self._lock:
            lines = self.path.read_text(encoding="utf-8").splitlines()[-n:]
        out = []
        for ln in reversed(lines):
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return out
