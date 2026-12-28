"""Generate the web LaunchAgent. Extra arguments (e.g. --host 0.0.0.0) are passed to web.py."""
import plistlib
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
logs = Path.home() / "Library" / "Logs"
plistlib.dump(dict(Label="local.cn-social-publisher-web", RunAtLoad=True, KeepAlive=True,
    ProgramArguments=[str(root/".venv/bin/python"),"-u",str(root/"web.py"),*sys.argv[1:]],
    WorkingDirectory=str(root), StandardOutPath=str(logs/"cn-social-web.log"),
    StandardErrorPath=str(logs/"cn-social-web.err")), sys.stdout.buffer)
