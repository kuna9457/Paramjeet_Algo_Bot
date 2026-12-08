"""Read side: storage, bot status, P&L sampling, broker funds."""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from bot.config import ROOT, env, load_settings
from bot.data.candle import now_ist, session_close_dt, session_open_dt
from bot.services.storage import LocalStorage, make_storage
from bot.services.tokens import ENV_KEYS, get_token, token_day
from bot.ui import process, signal_view

FOLDER = Path(os.getenv("NEXUS_API_DATA") or ROOT / "data_cache" / "api")
_lock = threading.Lock()
_st = None
_cache: dict = {}


def demo() -> bool:
    return os.getenv("NEXUS_API_DEMO") == "1"


def storage():
    global _st
    with _lock:
        if _st is None:
            s = load_settings()
            _st = LocalStorage(FOLDER) if demo() else make_storage(
                s.storage.get("backend", "mongo"), env("MONGO_URI"), env("MONGO_DB", "nexus_smc_bot"), FOLDER, role="api")
        return _st


def cached(key: str, sec: float, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < sec:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def coll(name: str) -> list:
    return cached("c:" + name, 2, lambda: storage().find(name))


def clear_cache() -> None:
    _cache.clear()


def age(ts):
    try:
        t = datetime.fromisoformat(ts)
        return (now_ist() - (t if t.tzinfo else t.replace(tzinfo=now_ist().tzinfo))).total_seconds()
    except Exception:  # noqa
        return None


def today() -> str:
    return now_ist().date().isoformat()


def market_open() -> bool:
    n = now_ist()
    return n.weekday() < 5 and session_open_dt(n) <= n <= session_close_dt(n)


def total(c: dict) -> float:
    return float(sum(v or 0 for v in (c.get("pnl") or {}).values()))


def mode_of(c: dict) -> str:
    return c.get("mode") or ("paper" if any(str(k).startswith("paper-") for k in c.get("legs") or {}) else "live")


def bot_state(strategy: str = "nexus") -> dict:
    sid = process.status_id(strategy)
    doc = cached("status:" + sid, 2, lambda: storage().find_one("status", {"id": sid})) or {}
    a = age(doc.get("updated_at"))
    running = a is not None and a < 40 and doc.get("state") not in ("STOPPED", "KILLED")
    return {**doc, "running": running, "age": a, "tick_age": age(doc.get("ltp_at")), "candle_age": age(doc.get("last_candle_at")), "state": doc.get("state", "STOPPED") if running else "STOPPED",
            "last_state": doc.get("state"), "kill": process.KILL_FILE.exists()}


def token_state(b: str) -> dict:
    if env(ENV_KEYS[b]):
        return {"ok": True, "text": "from .env"}
    d = cached("tok:" + b, 5, lambda: storage().find_one("tokens", {"broker": b})) or {}
    if d.get("day") == token_day():
        return {"ok": True, "text": "logged in " + str(d.get("saved_at", ""))[11:16]}
    return {"ok": False, "text": f"expired ({d['day']})" if d else "not logged in"}


def funds():
    """Upstox available / used margin (read-only call, at most once a minute). None when not logged in."""
    def get():
        try:
            from bot.brokers.upstox import API, UpstoxBroker
            tok = get_token(storage(), "upstox")
            if not tok:
                return None
            d = UpstoxBroker(tok)._req("GET", f"{API}/v2/user/get-funds-and-margin", params={"segment": "SEC"})
            e = (d.get("data") or {}).get("equity") or {}
            return {"available": float(e.get("available_margin") or 0), "used": float(e.get("used_margin") or 0)}
        except Exception:  # noqa
            return None
    return None if demo() else cached("funds", 60, get)


def day_pnl() -> dict:
    t, b = today(), bot_state()
    closed = [c for c in coll("combos") if signal_view.closed_on(c, t) and (not b.get("mode") or mode_of(c) == b["mode"])]
    mtm = (b.get("mtm") or {}) if b["running"] else {}
    return {"realized": sum(map(total, closed)), "open": sum(sum(v.values()) for v in mtm.values()),
            "closed": len(closed), "wins": sum(total(c) > 0 for c in closed)}


# ------------------------------------------------------------------ intraday P&L (sampled while the API runs)
def _file() -> Path:
    return FOLDER / "_pnl_day.json"


def pnl_series() -> list:
    try:
        d = json.loads(_file().read_text())
        return d["points"] if d["day"] == today() else []
    except Exception:  # noqa
        return []


def sampler():
    while True:
        try:
            if market_open() and bot_state()["running"]:
                p = day_pnl()
                pts = pnl_series() + [{"t": now_ist().strftime("%H:%M:%S"), "v": round(p["realized"] + p["open"], 2)}]
                FOLDER.mkdir(parents=True, exist_ok=True)
                _file().write_text(json.dumps({"day": today(), "points": pts[-900:]}))
        except Exception:  # noqa
            pass
        time.sleep(30)
