"""Generate a LaunchAgent without installing or starting it."""
import plistlib
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
logs = Path.home() / "Library" / "Logs"
plistlib.dump({
    "Label": "local.cn-social-publisher",
    "ProgramArguments": [str(root / ".venv/bin/python"), "-u", str(root / "cli.py"), "run-due"],
    "WorkingDirectory": str(root),
    "StartInterval": 60,
    "RunAtLoad": True,
    "StandardOutPath": str(logs / "cn-publisher.log"),
    "StandardErrorPath": str(logs / "cn-publisher.err"),
}, sys.stdout.buffer)
