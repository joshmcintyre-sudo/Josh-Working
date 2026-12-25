"""Double-click (or shortcut / pokayoke:// link) entry point. Works from any working directory."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pokayoke.launcher import main  # noqa: E402

raise SystemExit(main(sys.argv))
