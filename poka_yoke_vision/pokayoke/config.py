"""Settings, encrypted secrets and the engineer PIN.

Order (later wins): DEFAULTS < settings.json (ships with the app) < <data>/station.json (this PC, written
by the Setup page) < secrets. Boards, results and station.json live in the data folder, outside the app
folder, so updating the app can never overwrite them.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import os
import platform
import secrets as pysecrets
from pathlib import Path

from .files import read_json, write_bytes, write_json

ROOT = Path(__file__).resolve().parent.parent
VERSION = (ROOT / "VERSION").read_text().strip() if (ROOT / "VERSION").exists() else "dev"

DEFAULTS = {
    "station_name": "",           # set on the Setup page; blank = the PC's own name
    "camera_index": 0,
    "width": 1920,
    "height": 1080,
    "focus": None,                # None = camera autofocus; a number = locked focus (set on the Setup page)
    "camera_stale_seconds": 3,    # no new picture for this long = camera lost: never judge an old picture
    "moved_warn": 0.03,           # fixed camera: warn when the board has shifted > 3% of the picture width
    "fps": 2,
    "stable_frames": 3,
    "auto_stop_pass_seconds": 2,
    "learn_repeats": 3,
    "pass_message": "Now ready to bag and package kit",
    "fail_message": "Review despatch list and verify all items are present",
    "qr_autoselect": False,       # True = no model step: the label on the board picks the model
    "board_labels": True,         # a board's QR label seen by the camera must match the chosen model
    "boards_dir": "boards",
    "results_dir": "results",
    "shared_dir": "",             # network / Box Drive folder shared by all stations (boards + backups)
    "archive_dir": "",            # Box Drive "QC Completions" folder: past board photos to look at or test with
    "keep_days": 365,             # result pictures older than this are removed (0 = keep for ever)
    "host": "127.0.0.1",
    "port": 8080,
    "order_types": {"W": "Work order", "S": "Sales order"},
    "order_pattern": "^[A-Z]\\d{4,10}$",
    "no_model_values": ["No WO entered", "None", "N/A", "TBC", "Unknown", "-"],   # launch text that isn't a model
    "qc_must_differ": True,
    "camera_scan": True,          # show "scan with camera" on order / model / QC screens
    "camera_scan_auto": True,     # start camera scanning automatically on those screens
    "scan_fps": 5,
    # web apps allowed to launch this station, ping it and receive the "Return" link
    "launch_origins": {},         # {"https://host": "Name shown to the operator"}
    "ops_hub_origins": [],
    "phone": {"enabled": False, "port": 8443},
    "export": {
        "retry_seconds": 60,
        "webhook": {"enabled": False, "url": "", "token": ""},
        "box": {"enabled": False, "folder_id": "", "client_id": "", "client_secret": "",
                "subject_type": "enterprise", "subject_id": "", "developer_token": ""},
    },
}
SECRETS = {                       # name -> where it goes in the settings tree
    "ingest_key": ("export", "webhook", "token"),
    "box_client_id": ("export", "box", "client_id"),
    "box_client_secret": ("export", "box", "client_secret"),
    "box_subject_id": ("export", "box", "subject_id"),
}


def merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def data_dir(root: Path = ROOT) -> Path:
    """POKAYOKE_DATA, else the installer's ../data folder, else the app folder (developer copy)."""
    env = os.environ.get("POKAYOKE_DATA")
    if env:
        return Path(env)
    installed = root.parent / "data"
    return installed if (installed / ".pokayoke-data").exists() else root


# ---------------------------------------------------------------- secrets
class _Blob(ctypes.Structure):
    _fields_ = [("n", ctypes.c_uint32), ("p", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Windows Data Protection API, machine scope: the file is useless on any other computer."""
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x4 | 0x1, ctypes.byref(out)):   # LOCAL_MACHINE | no UI
        raise OSError("Windows could not " + ("encrypt" if protect else "decrypt") +
                      " the saved key (it was saved on another computer?) - enter it again on the Setup page")
    try:
        return ctypes.string_at(out.p, out.n)
    finally:
        ctypes.windll.kernel32.LocalFree(out.p)


class SecretStore:
    """Encrypted on Windows. Elsewhere (developer machines) read from POKAYOKE_<NAME> only: never written."""

    def __init__(self, folder: Path):
        self.path = Path(folder) / "secrets.enc.json"
        self.encrypts = platform.system() == "Windows"

    def _all(self) -> dict:
        return read_json(self.path) if self.path.exists() else {}

    def get(self, name: str) -> str:
        env = os.environ.get("POKAYOKE_" + name.upper())
        if env:
            return env
        v = self._all().get(name) if self.encrypts else None
        return _dpapi(base64.b64decode(v), False).decode() if v else ""

    def set(self, name: str, value: str) -> None:
        if name not in SECRETS:
            raise ValueError(f"Unknown secret {name}")
        if not self.encrypts:
            raise RuntimeError(f"Keys are only saved on Windows, where they can be encrypted. "
                               f"On this computer set the environment variable POKAYOKE_{name.upper()}")
        d = self._all()
        if value:
            d[name] = base64.b64encode(_dpapi(value.encode(), True)).decode()
        else:
            d.pop(name, None)
        write_json(self.path, d)


def _import_plain_secrets(plain: Path, store: SecretStore) -> dict:
    """An old plain-text secrets.json: move its keys into the encrypted store, then remove the plain file."""
    d = read_json(plain)
    if not store.encrypts:
        return d
    for name, path in SECRETS.items():
        v = d
        for k in path:
            v = v.get(k, {}) if isinstance(v, dict) else {}
        if isinstance(v, str) and v and not v.lower().startswith(("same value", "from box", "your box")):
            store.set(name, v)
            if store.get(name) != v:
                raise OSError("Could not verify the encrypted copy of " + name)
    plain.unlink()
    return {}


# ---------------------------------------------------------------- settings
def load_settings(path: Path, data: Path | None = None) -> dict:
    path = Path(path)
    data = Path(data) if data else (data_dir() if path.parent == ROOT else path.parent)
    s = merge(DEFAULTS, read_json(path)) if path.exists() else merge(DEFAULTS, {})
    local, problems = data / "station.json", []
    if local.exists():
        try:
            s = merge(s, read_json(local))
        except ValueError as e:                              # never let one bad file stop the line
            keep = local.with_name("station.json.damaged")
            local.replace(keep)
            good = data / "station.last-good.json"
            problems.append(f"The settings file was damaged ({e}) and was set aside as {keep.name}. "
                            + ("The last good copy is in use; check the settings on this page." if good.exists()
                               else "Name the station and pick the camera again on this page."))
            if good.exists():
                write_bytes(local, good.read_bytes())
                s = merge(s, read_json(local))
    store = SecretStore(data)
    for plain in {path.with_name("secrets.json"), data / "secrets.json"}:
        if plain.exists():
            s = merge(s, _import_plain_secrets(plain, store))
    for name, (a, b, c) in SECRETS.items():
        try:
            v = store.get(name)
        except (OSError, ValueError) as e:
            problems.append(str(e))
            continue
        if v:
            s[a][b][c] = v
    for k in ("boards_dir", "results_dir"):
        p = Path(s[k])
        s[k] = str(p if p.is_absolute() else data / p)
    s["data_dir"] = str(data)
    s["configured"] = local.exists()
    s["config_problems"] = problems
    return s


def save_local(settings: dict, changes: dict) -> None:
    """Merge changes into <data>/station.json and into the running settings."""
    path = Path(settings["data_dir"]) / "station.json"
    cur = read_json(path) if path.exists() else {}
    write_json(path, merge(cur, changes))
    write_bytes(path.with_name("station.last-good.json"), path.read_bytes())
    for k, v in changes.items():
        settings[k] = merge(settings[k], v) if isinstance(v, dict) and isinstance(settings.get(k), dict) else v
    settings["configured"] = True


# ---------------------------------------------------------------- engineer PIN
def hash_pin(pin: str) -> dict:
    if not (4 <= len(pin) <= 32):
        raise ValueError("The PIN needs 4 to 32 characters")
    salt = pysecrets.token_bytes(16)
    return {"salt": salt.hex(), "hash": hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()}


def check_pin(pin: str, stored: dict | None) -> bool:
    if not stored:
        return True
    h = hashlib.scrypt((pin or "").encode(), salt=bytes.fromhex(stored["salt"]), n=2 ** 14, r=8, p=1).hex()
    return hmac.compare_digest(h, stored["hash"])
