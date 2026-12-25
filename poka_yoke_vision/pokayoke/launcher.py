"""Opens the station: desktop icon, Windows start-up, and pokayoke:// links from Ops Hub / Production Controls.

    station.pyw                                 start if needed, open the check screen
    station.pyw --background                    start if needed, open nothing (Windows start-up)
    station.pyw "pokayoke://launch?order=W234566&model=..&return=.."   -> /launch with the same details
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from .config import ROOT, data_dir, load_settings


def _port() -> int:
    try:
        return int(load_settings(ROOT / "settings.json")["port"])
    except (OSError, ValueError, KeyError):
        return 8080


def running(base: str) -> bool:
    """Our station answers here (another program on the same port doesn't count)."""
    try:
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # a company proxy can't reach this PC
        with direct.open(base + "/api/ping", timeout=2) as r:
            return json.load(r).get("app") == "pokayoke"
    except (OSError, ValueError, AttributeError):
        return False


def to_http(link: str, base: str) -> str:
    q = urllib.parse.urlsplit(link).query
    return f"{base}/launch?{q}" if q else base + "/"


def start(base: str, wait: float = 45) -> str:
    """'' once the station answers, else exactly why it didn't start."""
    if running(base):
        return ""
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    p = subprocess.Popen([str(pyw if pyw.exists() else exe), "-m", "pokayoke.app"], cwd=ROOT, creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.time()
    while time.time() - t0 < wait:
        if running(base):
            return ""
        if p.poll() not in (None, 0):
            break
        time.sleep(0.4)
    logfile = data_dir() / "logs" / "station.log"
    try:
        last = logfile.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
    except (OSError, IndexError):
        last = "nothing was logged"
    how = f"stopped straight away (code {p.poll()})" if p.poll() not in (None, 0) else f"didn't answer within {wait:.0f} s"
    return f"The station program {how}.\n\nLast log line: {last}\n\nFull log: {logfile}\n\nRun INSTALL again to repair it."


def main(argv: list[str]) -> int:
    base = f"http://127.0.0.1:{_port()}"
    arg = argv[1] if len(argv) > 1 else ""
    why = start(base)
    if why:
        from .app import _message
        _message("Poka-Yoke Station didn't start", why)
        return 1
    if arg != "--background":
        webbrowser.open(to_http(arg, base))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
