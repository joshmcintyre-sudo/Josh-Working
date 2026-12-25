"""Proves this PC can run a check: packages, camera support, folders, key encryption and a real pass and fail.
The installer runs it before it switches to a new version.      python -m pokayoke.selfcheck"""
from __future__ import annotations

import platform
import sys
import tempfile
import time
from pathlib import Path


def packages() -> str:
    import cheroot.ssl.builtin  # noqa: F401
    import cryptography
    import cv2
    import flask  # noqa: F401
    import segno  # noqa: F401
    import zxingcpp  # noqa: F401
    return f"Python {platform.python_version()}, OpenCV {cv2.__version__}, cryptography {cryptography.__version__}"


def camera_support() -> str:
    import cv2
    names = [cv2.videoio_registry.getBackendName(b) for b in cv2.videoio_registry.getCameraBackends()]
    if platform.system() == "Windows" and not {"DSHOW", "MSMF"} & set(names):
        raise RuntimeError(f"no Windows camera support in this OpenCV build (only {names})")
    return "camera support: " + ", ".join(names)


def folders() -> str:
    from .config import data_dir
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    t = d / ".write-test"
    t.write_text("ok")
    t.unlink()
    return f"data folder {d} can be written"


def keys() -> str:
    if platform.system() != "Windows":
        return "key encryption is Windows only (skipped)"
    from .config import _dpapi
    if _dpapi(_dpapi(b"round trip", True), False) != b"round trip":
        raise RuntimeError("Windows key encryption didn't return the same key")
    return "key encryption works"


def checks() -> str:
    from . import demo
    from .app import create_app
    from .camera import FileCamera
    from .config import DEFAULTS, merge
    from .station import Station
    bare = demo.bare_board()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        demo.build(Path(tmp) / "boards", Path(tmp) / "img")
        cam = FileCamera("x")
        st = Station(merge(DEFAULTS, {"boards_dir": f"{tmp}/boards", "results_dir": f"{tmp}/results", "data_dir": tmp,
                                      "stable_frames": 2, "fps": 10, "auto_stop_pass_seconds": 0, "export": {"webhook": {"enabled": False}}}), cam)
        c = create_app(st).test_client()
        out = []
        for img, want in ((demo.kitted(bare), "PASS"), (demo.kitted(bare, seal=False), "FAIL")):
            cam.frame = img
            r = c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W100000", "operator": "TEST"})
            if r.status_code != 200:
                raise RuntimeError(r.get_json()["error"])
            t0 = time.time()
            while not st.settled and time.time() - t0 < 20:
                time.sleep(0.05)
            rec = c.post("/api/stop", json={}).get_json()
            if rec["result"] != want:
                raise RuntimeError(f"the demo board should {want} but gave {rec['result']}: {rec['reasons']}")
            out.append(want)
        t0 = time.time()
        for _ in range(3):
            st.inspector.inspect(cam.frame)
        ms = (time.time() - t0) / 3 * 1000
        for u in ("/", "/setup", "/teach", "/log"):
            if c.get(u).status_code not in (200, 302):
                raise RuntimeError(f"screen {u} doesn't open")
    return f"demo board gives {' and '.join(out)}, {ms:.0f} ms a picture"


def main() -> int:
    bad = 0
    for f in (packages, camera_support, folders, keys, checks):
        try:
            print("  OK    " + f(), flush=True)
        except Exception as e:                           # report every problem, not just the first
            bad += 1
            print(f"  FAIL  {f.__name__}: {type(e).__name__}: {e}", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
