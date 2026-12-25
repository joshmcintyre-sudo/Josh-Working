"""Poka-yoke board definitions: one folder per board under boards/<board_id>/.

boards/<board_id>/
    board.json        - metadata + labelled component regions
    empty_<time>.png  - photo of the bare board, no parts
    ref_<time>.png    - photo(s) of a correctly kitted board
    history/          - every earlier board.json (pictures are never overwritten, so any version can be restored)
"""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

import numpy as np

from .files import read_image, read_json, slug, stamp, write_image, write_json

METHODS = ("presence", "count", "grid")   # grid = one part per cell of a rows x cols matrix (e.g. 24 nylocs)
MATERIALS = ("auto", "steel", "black", "white", "bag", "colour")


@dataclass
class Component:
    id: str
    label: str                       # shown to operator, e.g. "M8 x 25 flange bolt"
    roi: list[int]                   # [x, y, w, h] in reference-image pixels
    expected_count: int = 1
    method: str = "presence"         # "presence" (one part in its pocket) | "count" (loose, anywhere in the box)
    part_number: str = ""
    threshold: float = 0.5           # presence: 0..1 decision point (0.5 = halfway between empty and full)
    unit_area: float = 0.0           # count: learned px area of one part (set by calibrate)
    fg_level: float = 25.0           # colour-difference level that counts as "part" (set by calibrate)
    material: str = "auto"           # steel | black | white | bag | colour | auto - what the part usually looks like
    grid_rows: int = 0               # grid method: rows x cols cells inside the box, one part per cell
    grid_cols: int = 0
    cell_fg: float = 0.0             # grid: learned share of a full cell that the part covers (set by calibrate)
    alt_materials: list[str] = field(default_factory=list)   # also-allowed variants, e.g. ["white"] for a bracket
                                                              # that is black 95% of the time
    colour_lab: list[float] | None = None   # learned median LAB colour of the part (set by calibrate)
    ref_fg_area: float = 0.0         # learned px area that differs from the empty board (set by calibrate)
    ref_mat_area: float = 0.0        # learned px area that matches the material rule (set by calibrate)

    def __post_init__(self):
        name = self.label or self.id
        if self.method not in METHODS:
            raise ValueError(f"{name}: method must be one of {METHODS}")
        if self.material not in MATERIALS:
            raise ValueError(f"{name}: material must be one of {MATERIALS}")
        self.alt_materials = [m for m in dict.fromkeys(self.alt_materials or []) if m != self.material]
        bad = [m for m in self.alt_materials if m not in ("steel", "black", "white")]
        if bad:
            raise ValueError(f"{name}: variant materials must be steel / black / white, not {bad}")
        if len(self.roi) != 4 or self.roi[2] <= 0 or self.roi[3] <= 0:
            raise ValueError(f"{name}: its box must be [x, y, w, h] with w,h > 0")
        self.roi = [int(v) for v in self.roi]
        self.expected_count = max(1, int(self.expected_count))
        if self.method == "grid":
            self.grid_rows, self.grid_cols = int(self.grid_rows), int(self.grid_cols)
            if not (1 <= self.grid_rows <= 50 and 1 <= self.grid_cols <= 50):
                raise ValueError(f"{name}: a grid needs 1-50 rows and 1-50 columns")
            self.expected_count = self.grid_rows * self.grid_cols

    @classmethod
    def from_dict(cls, d: dict) -> "Component":
        """Ignores keys this version doesn't know (a board taught by a newer station still opens)."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Board:
    board_id: str
    name: str = ""
    product_line: str = ""
    components: list[Component] = field(default_factory=list)
    reference_images: list[str] = field(default_factory=list)
    empty_image: str = ""
    align: bool = True               # warp live frame onto reference (board can shift on bench)
    min_match_score: float = 0.5     # below this the board is flagged as wrong / not found
    barcodes: list[str] = field(default_factory=list)   # model / SKU barcodes that select this board
    outline: list[list[int]] | None = None   # 4 corners of the board in the reference picture; everything outside
                                             # (bench, bins, hands) is ignored
    version: int = 0
    updated_at: str = ""
    updated_by: str = ""             # who + station
    folder: Path | None = None

    # ---------- persistence ----------
    @classmethod
    def load(cls, folder: Path) -> "Board":
        data = read_json(folder / "board.json")
        comps = [Component.from_dict(c) for c in data.pop("components", [])]
        known = {f.name for f in fields(cls)} - {"components", "folder"}
        return cls(components=comps, folder=folder, **{k: v for k, v in data.items() if k in known})

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("folder")
        return d

    def save(self, by: str = "") -> None:
        assert self.folder is not None
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / "board.json"
        if path.exists():                                # keep the version being replaced
            old = path.read_bytes()
            (self.folder / "history").mkdir(exist_ok=True)
            (self.folder / "history" / f"board_v{self.version:04d}_{stamp()}_{uuid.uuid4().hex[:4]}.json").write_bytes(old)
        self.version += 1
        self.updated_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        self.updated_by = by or self.updated_by
        write_json(path, self.to_dict())

    @property
    def taught(self) -> bool:
        return bool(self.components and self.reference_images)

    def why_not_ready(self) -> str:
        """Exactly what is missing before this board can be checked ('' = ready)."""
        if not self.reference_images:
            return f"{self.board_id} has no photo of a complete board yet. Teach it with Learn mode."
        if not self.components:
            return f"{self.board_id} has a photo but no parts marked on it. Teach it with Learn mode."
        gone = [n for n in [*self.reference_images, self.empty_image] if n and not (self.folder / n).exists()]
        if gone:
            return (f"{self.board_id} is missing its taught photo {gone[0]} (deleted, or still copying from the shared "
                    f"folder). Wait a minute and try again, or teach it again.")
        return ""

    # ---------- images ----------
    def _read(self, name: str) -> np.ndarray | None:
        return read_image(self.folder / name) if name and self.folder is not None else None

    def refs(self) -> list[np.ndarray]:
        return [im for im in (self._read(n) for n in self.reference_images) if im is not None]

    def empty(self) -> np.ndarray | None:
        return self._read(self.empty_image)

    def _new_image(self, kind: str, frame: np.ndarray) -> str:
        name = f"{kind}_{stamp()}_{uuid.uuid4().hex[:6]}.png"       # new name every time: nothing is overwritten
        write_image(self.folder / name, frame)
        return name

    def add_reference(self, frame: np.ndarray) -> str:
        name = self._new_image("ref", frame)
        self.reference_images.append(name)
        return name

    def set_empty(self, frame: np.ndarray) -> str:
        self.empty_image = self._new_image("empty", frame)
        return self.empty_image


class BoardLibrary:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.damaged: dict[str, str] = {}                # board_id -> why it can't be opened

    def ids(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if (p / "board.json").exists())

    def _all(self) -> list[Board]:
        """Every readable board; a damaged one is listed in .damaged instead of breaking the rest."""
        out, self.damaged = [], {}
        for bid in self.ids():
            try:
                out.append(self.get(bid))
            except (ValueError, TypeError, KeyError, OSError) as e:
                self.damaged[bid] = str(e)
        return out

    def summary(self) -> list[dict]:
        return [{"board_id": b.board_id, "name": b.name, "product_line": b.product_line,
                 "components": len(b.components), "refs": len(b.reference_images), "has_empty": bool(b.empty_image),
                 "taught": b.taught, "why": b.why_not_ready(), "version": b.version, "updated_at": b.updated_at,
                 "updated_by": b.updated_by} for b in self._all()]

    def get(self, board_id: str) -> Board:
        bid = safe_id(board_id)
        if not (self.root / bid / "board.json").exists():
            raise FileNotFoundError(f"There is no board called {bid} on this station")
        return Board.load(self.root / bid)

    def lookup(self, code: str) -> str | None:
        """Scanned barcode / typed text -> board_id (matches ID, alias barcodes or name)."""
        key = code.strip().lower()
        if not key:
            return None
        for b in self._all():
            if key in (b.board_id.lower(), b.name.lower()) or key in (x.lower() for x in b.barcodes):
                return b.board_id
        try:
            return safe_id(code) if safe_id(code) in self.ids() else None
        except ValueError:
            return None

    def create(self, board_id: str, name: str = "", product_line: str = "", by: str = "") -> Board:
        bid = safe_id(board_id)
        if (self.root / bid / "board.json").exists():
            raise ValueError(f"Board {bid} already exists")
        b = Board(board_id=bid, name=name or bid, product_line=product_line, folder=self.root / bid)
        b.save(by)
        return b


def safe_id(s: str) -> str:
    s = slug(s or "")
    if not s:
        raise ValueError("The board needs a model name or code")
    if re.fullmatch(r"(?i)con|prn|aux|nul|com\d|lpt\d", s.split(".")[0]):
        raise ValueError(f"Windows doesn't allow a folder called {s} - use another name")
    return s
