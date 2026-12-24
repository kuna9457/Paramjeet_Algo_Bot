"""Strategy history: replays the Nexus and Direction V5 engines over NIFTY 5-minute candles since 2022 and saves every
trade with the setup that fired it. Nifty points only - old option prices are not available.

Run as its own low-priority process (python -m bot.services.journal) so it cannot slow the bots."""
from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, timedelta
from typing import List
from urllib.parse import quote

import requests

from ..config import ROOT, load_settings
from ..data.candle import Candle, now_ist, resample

FILE = ROOT / "data_cache" / "journal.json"
START = date(2022, 1, 1)                      # the first month Upstox serves minute candles for
URL = "https://api.upstox.com/v3/historical-candle/" + quote("NSE_INDEX|Nifty 50", safe="") + "/minutes/5/{}/{}"


def candles_5m(start: date, end: date) -> List[Candle]:
    """Public Upstox history, one calendar month per request (no login needed)."""
    out, d = [], start.replace(day=1)
    while d <= end:
        nxt = (d + timedelta(days=32)).replace(day=1)
        for attempt in range(4):
            try:
                r = requests.get(URL.format(min(nxt - timedelta(days=1), end).isoformat(), d.isoformat()),
                                 headers={"Accept": "application/json"}, timeout=60)
                r.raise_for_status()
                rows = r.json()["data"]["candles"]
                break
            except (requests.RequestException, KeyError, ValueError):
                if attempt == 3:
                    raise                                        # a missing month would silently change the results
                time.sleep(2 + 3 * attempt)
        out += [Candle(datetime.fromisoformat(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]))
                for c in reversed(rows)]
        d = nxt
        time.sleep(0.25)
    return out


def replay(engine, bars: List[Candle], cost: float = 0.0) -> List[dict]:
    """Every closed trade of one engine. `tp1` = points at TP1 if it was reached (for half booking), else None."""
    out, hit, seen = [], None, 0
    for bar in bars:
        events = engine.on_bar(bar)
        for e in events:
            if e.kind == "TP1":
                hit = e.price
        for t in engine.trades[seen:]:
            rec = t if isinstance(t, dict) else {
                "dir": t.direction, "trigger": t.trigger, "entry_time": t.entry_time, "exit_time": t.exit_time,
                "entry": t.entry, "exit": t.exit, "reason": t.reason, "points": t.pnl_points}
            if rec["reason"] != "REPLACED":
                d = rec["dir"]
                out.append({"d": d, "trig": rec.get("trigger") or "V5", "in": rec["entry_time"], "out": rec["exit_time"],
                            "entry": round(rec["entry"], 2), "exit": round(rec["exit"], 2), "reason": rec["reason"],
                            "pts": round(rec["points"] or 0, 2),
                            "tp1": None if hit is None else round((hit - rec["entry"]) * d - cost, 2)})
            hit = None
        seen = len(engine.trades)
        if any(e.kind == "ENTRY" for e in events):
            hit = None
    return out


def build(bars: List[Candle], settings) -> dict:
    from ..strategies.direction_v5 import DirectionV5Engine, cfg_of
    from ..strategy.engine import NexusEngine
    s, v5 = settings.strategy, cfg_of(settings.v5)
    tf = int(s.chart_timeframe)
    nexus = replay(NexusEngine(s), bars if tf == 5 else resample(bars, tf, 5), float(s.costPerTradePoints))
    return {"built_at": now_ist().isoformat(), "from": bars[0].time.date().isoformat(),
            "to": bars[-1].time.date().isoformat(),
            "labels": {"nexus": f"{s.strategy_version} · {tf}m", "v5": f"{int(v5['timeframe'])}m"},
            "cost": {"nexus": float(s.costPerTradePoints), "v5": 0.0},     # points already deducted per trade
            "trades": {"nexus": nexus, "v5": replay(DirectionV5Engine(v5), resample(bars, int(v5["timeframe"]), 5))}}


def main() -> None:
    today = now_ist().date()
    bars = candles_5m(START, today)
    if not bars:
        sys.exit("no candles received")
    out = build(bars, load_settings())
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out), encoding="utf-8")
    tmp.replace(FILE)


if __name__ == "__main__":
    main()
