"""
inbox_runner.py - when the inbox agent thinks. Asks scripts/inbox_agent_run.ps1
to start a run (Claude Code on the subscription), from inside the WhatsApp
agent's process:

  - when Godson answers one of its questions      -> at once
  - when the feed saves new email                 -> at most every MIN_GAP minutes
  - on the hour, 07:00-22:00 Lagos                -> to catch what has gone late

The run script itself makes sure only one run happens at a time, and goes
round again if asked mid-run - so asking twice is harmless.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "inbox_agent_run.ps1")
WAT = timezone(timedelta(hours=1))

MIN_GAP = int(os.environ.get("INBOX_RUN_MIN_GAP_MIN", "30")) * 60
HOURS = (int(os.environ.get("INBOX_ASK_FROM", "7")), int(os.environ.get("INBOX_ASK_UNTIL", "22")))

_last = 0.0
_last_hour = None


def enabled() -> bool:
    return os.environ.get("INBOX_AGENT") == "1"


def request(reason: str, urgent: bool = False) -> bool:
    """Start a run now, unless one started less than MIN_GAP ago (urgent
    requests - Godson's answers - always go)."""
    global _last
    if not enabled():
        return False
    if not urgent and time.time() - _last < MIN_GAP:
        return False
    _last = time.time()
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", SCRIPT],
                     cwd=ROOT, creationflags=flags,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"[inbox] agent run started ({reason})", flush=True)
    return True


def hourly() -> None:
    """Called every minute or so: one run per hour within the asking hours."""
    global _last_hour
    now = datetime.now(WAT)
    key = now.strftime("%Y-%m-%d %H")
    if HOURS[0] <= now.hour < HOURS[1] and key != _last_hour:
        _last_hour = key
        request("hourly check", urgent=True)
