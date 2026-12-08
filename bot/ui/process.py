"""Start / stop the trading bot as a background process from the dashboard."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Optional

from ..config import ROOT
from ..data.candle import now_ist

PID_FILE = ROOT / "logs" / "bot_process.json"
CONSOLE_LOG = ROOT / "logs" / "bot_console.log"
STOP_FILE = ROOT / "STOP"
KILL_FILE = ROOT / "KILL"
STOP_GRACE_SEC = 45   # after this a bot that ignores the stop request is force-killed
STRATEGIES = ("nexus", "v5", "sixm")   # each runs as its own process; Nexus keeps the original file names


def files(strategy: str = "nexus"):
    """(pid file, console log, stop file) of one strategy process."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy}")
    if strategy == "nexus":
        return PID_FILE, CONSOLE_LOG, STOP_FILE
    return (ROOT / "logs" / f"bot_process_{strategy}.json", ROOT / "logs" / f"bot_console_{strategy}.log",
            ROOT / f"STOP_{strategy}")


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], capture_output=True,
                             text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return f'"{pid}"' in out and "python" in out.lower()   # guards against a reused PID
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def info(strategy: str = "nexus") -> Optional[dict]:
    """Process record if the bot started from the dashboard is still alive."""
    PID_FILE, _, STOP_FILE = files(strategy)
    if not PID_FILE.exists():
        return None
    try:
        rec = json.loads(PID_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa
        return None
    if not _alive(int(rec.get("pid", 0))):
        PID_FILE.unlink(missing_ok=True)
        return None
    # A stop was requested but the process is still alive after the grace period -> it is hung; kill it.
    if STOP_FILE.exists() and time.time() - STOP_FILE.stat().st_mtime > STOP_GRACE_SEC:
        _kill(int(rec["pid"]))
        PID_FILE.unlink(missing_ok=True)
        STOP_FILE.unlink(missing_ok=True)
        return None
    return rec


def start(mode: str, strategy: str = "nexus") -> dict:
    if mode not in ("paper", "live"):
        raise ValueError("mode must be paper or live")
    pid_file, console, stop_file = files(strategy)
    if info(strategy):
        raise RuntimeError("bot is already running")
    stop_file.unlink(missing_ok=True)
    (ROOT / "logs").mkdir(exist_ok=True)
    log = open(console, "a", encoding="utf-8")
    log.write(f"\n===== {now_ist():%Y-%m-%d %H:%M:%S} start --mode {mode} =====\n")
    log.flush()
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True
    env = dict(os.environ, NEXUS_FROM_DASHBOARD="1", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    cmd = [sys.executable, str(ROOT / "main.py"), "run", "--mode", mode]
    if strategy != "nexus":
        cmd += ["--strategy", strategy]
    p = subprocess.Popen(cmd, cwd=str(ROOT),
                         stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, **kw)
    rec = {"pid": p.pid, "mode": mode, "started_at": now_ist().isoformat(), "strategy": strategy}
    pid_file.write_text(json.dumps(rec), encoding="utf-8")
    return rec


def request_stop(strategy: str = "nexus") -> None:
    """Graceful: the bot finishes its current step and exits; open combos stay open."""
    files(strategy)[2].write_text(now_ist().isoformat(), encoding="utf-8")


def kill_switch(on: bool) -> None:
    """Kill switch: the bot squares off every open combo and stops. Stays on until cleared."""
    if on:
        KILL_FILE.write_text(now_ist().isoformat(), encoding="utf-8")
    else:
        KILL_FILE.unlink(missing_ok=True)


def _kill(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        import signal
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def status_id(strategy: str = "nexus") -> str:
    return "bot" if strategy == "nexus" else f"bot_{strategy}"


def force_stop(storage=None, strategy: str = "nexus") -> bool:
    """Kill the process, clear the stale files and mark the status STOPPED so Start works immediately."""
    pid_file, _, stop_file = files(strategy)
    rec = info(strategy)
    if rec:
        _kill(int(rec["pid"]))
    pid_file.unlink(missing_ok=True)
    stop_file.unlink(missing_ok=True)
    if storage is not None:
        try:
            storage.upsert("status", {"id": status_id(strategy)}, {"state": "STOPPED", "msg": "force stopped from dashboard",
                                                     "updated_at": now_ist().isoformat()})
        except Exception:  # noqa
            pass
    return bool(rec)


def tail(path, lines: int = 300) -> str:
    if not path.exists():
        return ""
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 400_000))
        data = fh.read().decode("utf-8", errors="replace")
    return "\n".join(data.splitlines()[-lines:])
