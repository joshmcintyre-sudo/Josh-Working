"""Order log (SQLite, one row per inspection record). Survives restarts; viewed at /log."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

COLS = ["record_id", "finished", "order_ref", "order_type", "board_id", "operator", "vision_result",
        "final_result", "qc_by", "qc_note", "qc_at", "problems", "json_path", "image_path", "export_status",
        "station", "session_id", "source", "reasons"]


class OrderLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._db() as db:
            db.execute(f"CREATE TABLE IF NOT EXISTS records ({', '.join(c + ' TEXT' for c in COLS)}, "
                       "PRIMARY KEY (record_id))")
            have = {r["name"] for r in db.execute("PRAGMA table_info(records)")}
            for c in COLS:                                     # a log written by an older version keeps its rows
                if c not in have:
                    db.execute(f"ALTER TABLE records ADD COLUMN {c} TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS ix_order ON records(order_ref)")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()                                         # an open handle would lock the file on Windows

    def upsert(self, row: dict) -> None:
        vals = {c: row.get(c) for c in COLS}
        with self._lock, self._db() as db:
            db.execute(f"INSERT OR REPLACE INTO records ({', '.join(COLS)}) VALUES ({', '.join('?' * len(COLS))})",
                       [None if v is None else str(v) for v in vals.values()])

    def set_export_status(self, record_id: str, status: str) -> None:
        with self._lock, self._db() as db:
            db.execute("UPDATE records SET export_status=? WHERE record_id=?", (status, record_id))

    def get(self, record_id: str) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT * FROM records WHERE record_id=?", (record_id,)).fetchone()
            return dict(r) if r else None

    def query(self, q: str = "", result: str = "", limit: int = 200) -> list[dict]:
        sql, args = "SELECT * FROM records WHERE 1=1", []
        if q:
            sql += " AND (order_ref LIKE ? OR board_id LIKE ? OR operator LIKE ?)"
            args += [f"%{q}%"] * 3
        if result:
            sql += " AND final_result=?"
            args.append(result)
        sql += " ORDER BY finished DESC LIMIT ?"
        args.append(max(1, min(int(limit), 5000)))
        with self._db() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def backup(self, dest: Path) -> None:
        """A consistent copy even while checks are being logged."""
        with self._db() as db:
            out = sqlite3.connect(dest)
            try:
                db.backup(out)
            finally:
                out.close()
