"""Boards shared by every station, plus backups, through one folder all stations can see
(a network share or a Box Drive folder set to "available offline").

<shared_dir>/boards/<board_id>/...            newest teaching of every board
<shared_dir>/backup/<station>/<weekday>.zip   boards, order log, audit log, station settings (7 days kept)

Teach a board once on any station: the others pick it up within a minute. The newer teaching wins; the one it
replaces stays in that board's history folder. A check never waits on this folder: each station works from its
own copy, so a network drop changes nothing on the line.
"""
from __future__ import annotations

import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

from .board import BoardLibrary
from .files import read_json, slug, write_bytes


def _stamp_of(folder: Path) -> tuple[str, int]:
    try:
        d = read_json(folder / "board.json")
        return str(d.get("updated_at") or ""), int(d.get("version") or 0)
    except (OSError, ValueError, TypeError):
        return "", -1


def _newer(a: tuple[str, int], b: tuple[str, int]) -> bool:
    def key(t):
        try:
            return datetime.fromisoformat(t[0]).timestamp() if t[0] else 0.0, t[1]
        except ValueError:
            return 0.0, t[1]
    return key(a) > key(b)


def copy_board(src: Path, dst: Path) -> None:
    """Pictures first, board.json last, so the other side never sees a board whose pictures aren't there yet."""
    d = read_json(src / "board.json")
    names = [n for n in [*d.get("reference_images", []), d.get("empty_image")] if n]
    for n in names:
        if "/" in n or "\\" in n:
            raise ValueError(f"{src.name}: bad picture name {n}")
        if not (src / n).exists():
            raise FileNotFoundError(f"{src.name}: picture {n} hasn't arrived yet")
        if not (dst / n).exists() or (dst / n).stat().st_size != (src / n).stat().st_size:
            write_bytes(dst / n, (src / n).read_bytes())
    old = dst / "board.json"
    if old.exists():
        t, v = _stamp_of(dst)
        write_bytes(dst / "history" / f"board_v{v:04d}_{slug(t) or 'old'}.json", old.read_bytes())
    write_bytes(old, (src / "board.json").read_bytes())


class Shared:
    def __init__(self, station):
        self.st = station
        self.error = ""
        self.why = "" if self.root is None else "Not tested yet. Look again in a minute."
        self.last_ok: float | None = None
        self.last_backup = ""
        self.moved = {"in": 0, "out": 0}
        self._lock = threading.Lock()
        self._stop = threading.Event()

    @property
    def root(self) -> Path | None:
        d = (self.st.s.get("shared_dir") or "").strip()
        return Path(d) if d else None

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.sync()
                self.backup_if_due()
                self.st.tidy()
            except Exception as e:                       # shared drive trouble never touches the line
                self.error = str(e)
            self._stop.wait(60)

    def check(self) -> str:
        """'' when the folder is usable, else exactly why not."""
        if self.root is None:
            return "No shared folder is set, so boards stay on this station and there is no backup."
        if not self.root.exists():
            return (f"The shared folder {self.root} can't be reached. Check the network, or that Box Drive is running and "
                    f"signed in.")
        try:
            t = self.root / f".write-test-{slug(self.st.name)}"
            t.write_text("ok")
            t.unlink()
        except OSError as e:
            return f"The shared folder {self.root} can be read but not written ({e}). Ask for edit access to it."
        return ""

    def sync(self) -> dict:
        with self._lock:
            if self.root is None:
                self.error = ""
                return {"in": 0, "out": 0}
            self.why = why = self.check()
            if why:
                self.error = why
                return {"in": 0, "out": 0}
            here, there = Path(self.st.s["boards_dir"]), self.root / "boards"
            there.mkdir(parents=True, exist_ok=True)
            ids = {p.name for p in [*here.iterdir(), *there.iterdir()] if (p / "board.json").exists()}
            moved, problems = {"in": 0, "out": 0}, []
            for bid in sorted(ids):
                a, b = _stamp_of(here / bid), _stamp_of(there / bid)
                try:
                    if _newer(a, b):
                        if BoardLibrary(here).get(bid).taught:           # half-taught boards stay local
                            copy_board(here / bid, there / bid)
                            moved["out"] += 1
                    elif _newer(b, a):
                        if self.st.mode == "inspect" and self.st.board_id == bid:
                            continue                                     # not in the middle of a check
                        copy_board(there / bid, here / bid)
                        moved["in"] += 1
                except (OSError, ValueError) as e:
                    problems.append(str(e))
            self.error = "; ".join(problems[:3])
            self.last_ok = time.time()
            for k in moved:
                self.moved[k] += moved[k]
            return moved

    def backup_if_due(self) -> None:
        day = datetime.now().strftime("%Y-%m-%d")
        if self.root is None or self.last_backup == day or self.check():
            return
        self.backup()
        self.last_backup = day

    def backup(self) -> Path:
        """One zip per weekday, so the last 7 days are always there. Restore = unzip into the data folder."""
        dest = self.root / "backup" / slug(self.st.name) / f"{datetime.now():%a}.zip"
        data = Path(self.st.s.get("data_dir") or self.st.results_dir.parent)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "order_log.db"
            self.st.log.backup(db)
            z = Path(tmp) / "b.zip"
            with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
                f.write(db, "results/order_log.db")
                for n in ("audit.jsonl", "inspections.csv"):
                    if (self.st.results_dir / n).exists():
                        f.write(self.st.results_dir / n, f"results/{n}")
                if (data / "station.json").exists():
                    f.write(data / "station.json", "station.json")
                root = Path(self.st.s["boards_dir"])
                for p in root.rglob("*"):
                    if p.is_file() and not p.name.endswith(".tmp"):
                        f.write(p, f"boards/{p.relative_to(root)}")
            write_bytes(dest, z.read_bytes())
        return dest

    def health(self) -> dict:
        return {"folder": str(self.root or ""), "error": self.error, "last_ok": self.last_ok, "moved": self.moved,
                "last_backup": self.last_backup}
