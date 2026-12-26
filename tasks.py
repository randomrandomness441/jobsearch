"""Runs one browser task at a time (apply, LinkedIn scan, outreach) as a child process.

They all use the same logged-in browser profile, and Chromium allows only one process per
profile, so a second request while one is running is refused rather than queued -- you would
otherwise get two windows fighting over the login. Output goes to data/task.log; the UI polls
status() for the tail."""
import os
import subprocess
import sys
import threading
import time

import db

ROOT = os.path.dirname(os.path.abspath(__file__))
_lock = threading.Lock()
_proc = None
_info = {}


def log_path():
    return os.path.join(db.DATA_DIR, "task.log")


def start(kind, argv):
    """Launch `python <argv>`; False if another task is still running."""
    global _proc, _info
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return False
        os.makedirs(db.DATA_DIR, exist_ok=True)
        with open(log_path(), "w") as log:
            _proc = subprocess.Popen([sys.executable, "-u", *argv], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                     env={**os.environ, "JOBSEARCH_DATA": db.DATA_DIR})
        _info = {"kind": kind, "started_ts": time.time()}
        return True


def status(tail_lines=12):
    with _lock:
        running = _proc is not None and _proc.poll() is None
        code = None if _proc is None or running else _proc.returncode
        info = dict(_info)
    try:
        with open(log_path()) as f:
            tail = f.read().splitlines()[-tail_lines:]
    except FileNotFoundError:
        tail = []
    return {"running": running, "exit_code": code, "tail": tail, **info}
