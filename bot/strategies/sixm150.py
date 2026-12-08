"""Nifty Six-Monthly 150M Option Sell (strategy/Nifty_SixMonthly_150M_Sell.pine) - bar-by-bar port.

The script is a Pine `strategy()` on a 150-minute chart of one option contract, so this module also emulates the
TradingView broker emulator for the orders it uses (process_orders_on_close = false, no bar magnifier):
  * orders placed at a bar's close work from the next bar and stay active until filled or replaced
    (an unfilled SELL_2L stop order keeps working on later bars even when the setup is gone, as in Pine);
  * inside a bar the price is assumed to travel open -> high -> low -> close when the high is nearer the open,
    otherwise open -> low -> high -> close; an order whose price is already passed at the open fills at the open;
  * strategy.close() is a market order filled at the next bar's open.

Script logic (all lots = `lots`, default 2; TP1 books half):
  setup  : close[1] <= ema50[1] and rsi[1] < sma(rsi,20)[1] and rsiMin < rsi[1] < rsiMax
  entry  : sell stop at low[1] while flat
  on fill: SL = entry + atrSlMult x atr[1], TP1 = entry x (1 - tp1Pct)   (rounded to 0.01)
  before TP1: half exits at TP1 limit or SL stop, the other half at SL stop
  after TP1 : rest exits at break-even stop (entry) or, after a close above the 50 EMA, at the next open
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import List, Optional

from ..data.candle import Candle, to_ist
from ..pine.ta import ATR, EMA, RMA

DEFAULTS = dict(ema_len=50, rsi_len=14, rsi_sma_len=20, atr_len=14, rsi_min=18.0, rsi_max=90.0,
                atr_sl_mult=4.0, tp1_pct=12.0, lots=2, timeframe=150)


@dataclass
class SixMEvent:
    kind: str            # ORDER (entry stop placed / changed) | ENTRY | TP1 | PART (other partial) | EXIT
    bar_index: int
    time: str
    price: Optional[float] = None
    lots: int = 0        # lots filled by this event
    reason: str = ""     # EXIT: SL | BE | EMA ; TP1: TP1
    sl: Optional[float] = None
    tp1: Optional[float] = None

    def to_dict(self):
        return asdict(self)


def r2(x: float) -> float:
    """Pine math.round(x, 2)."""
    import math
    v = abs(x) * 100.0
    return (1 if x >= 0 else -1) * math.floor(v + 0.5) / 100.0


class RSI:
    """ta.rsi(src, len): RMA of gains / losses; 100 when there are no losses, 0 when there are no gains."""

    def __init__(self, length: int):
        self.up, self.dn = RMA(length), RMA(length)
        self.prev = None

    def update(self, x: float):
        if self.prev is None:
            u = d = None
        else:
            u, d = max(x - self.prev, 0.0), max(self.prev - x, 0.0)
        self.prev = x
        au, ad = self.up.update(u), self.dn.update(d)
        if au is None or ad is None:
            return None
        if ad == 0:
            return 100.0
        if au == 0:
            return 0.0
        return 100.0 - 100.0 / (1.0 + au / ad)


class SMA:
    def __init__(self, length: int):
        self.n, self.buf = length, []

    def update(self, x):
        self.buf.append(x)
        self.buf = self.buf[-self.n:]
        if len(self.buf) < self.n or any(v is None for v in self.buf):
            return None
        return sum(self.buf) / self.n


class SixMonthEngine:
    def __init__(self, cfg: dict):
        self.c = c = {**DEFAULTS, **cfg}
        self.N = int(c["lots"])
        self.half = self.N // 2
        self.ema, self.rsi, self.rsi_sma = EMA(int(c["ema_len"])), RSI(int(c["rsi_len"])), SMA(int(c["rsi_sma_len"]))
        self.atr = ATR(int(c["atr_len"]))
        self.bar_index = -1
        self.prev_close = None
        self.p = None                       # previous bar: dict(close, ema, rsi, rsi_sma, low, atr)
        self.pos = 0                        # open short lots
        self.pos_prev_close = 0             # strategy.position_size[1]
        self.fill_px: Optional[float] = None
        self.entry_px: Optional[float] = None
        self.init_sl: Optional[float] = None
        self.tp1_px: Optional[float] = None
        self.tp1_hit = False
        self.atr_at_ent: Optional[float] = None
        self.entry_stop: Optional[float] = None    # pending SELL_2L stop
        self.exits: dict = {}                      # id -> {qty, limit, stop}
        self.close_next_open = False
        self.entry_time = ""
        self.trades: List[dict] = []
        self.diag: dict = {}
        self._lots_closed: List[tuple] = []        # (qty, price) for the trade being built

    # ------------------------------------------------------------------ public state (used by the live runner)
    def orders(self) -> dict:
        return {"entry_stop": self.entry_stop if self.pos == 0 else None, "exits": {k: dict(v) for k, v in self.exits.items()},
                "close_next_open": self.close_next_open}

    def position(self) -> dict:
        return {"lots": self.pos, "entry": self.entry_px, "sl": (self.entry_px if self.tp1_hit else self.init_sl) if self.pos else None,
                "tp1": self.tp1_px if self.pos and not self.tp1_hit else None, "tp1_hit": self.tp1_hit,
                "entry_time": self.entry_time, "entry_stop": self.entry_stop if self.pos == 0 else None,
                "close_next_open": self.close_next_open}

    def stats(self) -> dict:
        n = len(self.trades)
        return {"trades": n, "wins": sum(1 for t in self.trades if t["points"] > 0),
                "points": round(sum(t["points"] for t in self.trades), 2)}

    # ------------------------------------------------------------------ broker emulator
    def _path(self, b: Candle) -> List[float]:
        if abs(b.high - b.open) < abs(b.open - b.low):
            return [b.open, b.high, b.low, b.close]
        return [b.open, b.low, b.high, b.close]

    def _fill_exit(self, oid: str, qty: int, px: float, bi: int, tstr: str, ev: list, kind: str = ""):
        qty = min(qty, self.pos)
        if qty <= 0:
            return
        self.pos -= qty
        self._lots_closed.append((qty, px))
        if oid == "TP1_LOT1" and kind == "buy_limit":
            reason = "TP1"
        else:
            reason = {"TP1_LOT1": "SL", "SL_LOT2": "SL", "BE_LOT2": "BE", "CLOSE": "EMA"}.get(oid, oid)
        evk = "EXIT" if self.pos == 0 else ("TP1" if reason == "TP1" else "PART")
        ev.append(SixMEvent(evk, bi, tstr, px, qty, reason, self.init_sl, self.tp1_px))
        if self.pos == 0:
            pts = sum(q * (self.entry_px - p) for q, p in self._lots_closed) / max(self.N, 1)
            self.trades.append({"entry_time": self.entry_time, "exit_time": tstr, "entry": self.entry_px,
                                "exits": list(self._lots_closed), "reason": reason, "points": round(pts, 2)})
            self._lots_closed = []
            self.exits = {}
            self.close_next_open = False

    def _emulate(self, b: Candle, bi: int, tstr: str, ev: list):
        # market close from the previous bar first
        if self.close_next_open and self.pos > 0:
            self._fill_exit("CLOSE", self.pos, b.open, bi, tstr, ev)
        self.close_next_open = False
        path = self._path(b)
        cur = path[0]
        # orders already through at the open
        self._trigger(cur, cur, bi, tstr, ev, at_open=True)
        for nxt in path[1:]:
            self._trigger(cur, nxt, bi, tstr, ev)
            cur = nxt

    def _levels(self):
        """(price, kind, id) of every live order. kind: 'sell_stop' (entry), 'buy_stop', 'buy_limit'."""
        out = []
        if self.pos == 0 and self.entry_stop is not None:
            out.append((self.entry_stop, "sell_stop", "SELL_2L"))
        if self.pos > 0:
            for oid, o in self.exits.items():
                if o.get("stop") is not None:
                    out.append((o["stop"], "buy_stop", oid))
                if o.get("limit") is not None:
                    out.append((o["limit"], "buy_limit", oid))
        return out

    def _trigger(self, a: float, b: float, bi, tstr, ev, at_open=False):
        while True:
            hits = []
            for px, kind, oid in self._levels():
                if at_open:
                    if (kind == "sell_stop" and a <= px) or (kind == "buy_stop" and a >= px) or (kind == "buy_limit" and a <= px):
                        hits.append((0.0, a, kind, oid))
                    continue
                lo, hi = min(a, b), max(a, b)
                if not (lo <= px <= hi):
                    continue
                if kind == "buy_stop" and b < a:       # a buy stop fills on the way up only
                    continue
                if kind in ("sell_stop", "buy_limit") and b > a:
                    continue
                hits.append((abs(px - a), px, kind, oid))
            if not hits:
                return
            hits.sort(key=lambda x: x[0])
            _, px, kind, oid = hits[0]
            if kind == "sell_stop":
                self.pos = self.N
                self.fill_px = px
                self.entry_stop = None
                ev.append(SixMEvent("ENTRY", bi, tstr, px, self.N))
                return                              # exits are placed at this bar's close
            o = self.exits.pop(oid, None)
            if o is None:
                continue
            self._fill_exit(oid, int(o["qty"]), px, bi, tstr, ev, kind)
            if self.pos == 0:
                return

    # ------------------------------------------------------------------ one closed bar
    def on_bar(self, b: Candle) -> List[SixMEvent]:
        c = self.c
        self.bar_index += 1
        bi = self.bar_index
        tstr = to_ist(b.time).isoformat()
        ev: List[SixMEvent] = []
        self._emulate(b, bi, tstr, ev)

        ema = self.ema.update(b.close)
        rsi = self.rsi.update(b.close)
        rsi_sma = self.rsi_sma.update(rsi)
        atr = self.atr.update(b.high, b.low, self.prev_close)
        self.prev_close = b.close
        p = self.p or {}
        in_short = self.pos > 0

        # reset state when flat
        if not in_short and self.pos_prev_close != 0:
            self.entry_px = self.init_sl = self.tp1_px = self.atr_at_ent = None
            self.tp1_hit = False

        setup = (p.get("close") is not None and p.get("ema") is not None and p["close"] <= p["ema"]
                 and p.get("rsi") is not None and p.get("rsi_sma") is not None and p["rsi"] < p["rsi_sma"]
                 and c["rsi_min"] < p["rsi"] < c["rsi_max"])
        if not in_short and setup and p.get("rsi_sma") is not None:
            if self.entry_stop != p["low"]:
                ev.append(SixMEvent("ORDER", bi, tstr, p["low"], self.N))
            self.entry_stop = p["low"]

        if in_short and self.pos_prev_close == 0:
            self.entry_px = self.fill_px
            self.atr_at_ent = p.get("atr")
            self.init_sl = r2(self.entry_px + float(c["atr_sl_mult"]) * self.atr_at_ent) if self.atr_at_ent is not None else None
            self.tp1_px = r2(self.entry_px * (1.0 - float(c["tp1_pct"]) / 100.0))
            self.tp1_hit = False
            self.entry_time = tstr
            self._lots_closed = []

        if in_short and self.entry_px is not None:
            if self.pos <= self.half and not self.tp1_hit:
                self.tp1_hit = True
            if not self.tp1_hit:
                self.exits["TP1_LOT1"] = {"qty": self.half, "limit": self.tp1_px, "stop": self.init_sl}
                self.exits["SL_LOT2"] = {"qty": self.N - self.half, "stop": self.init_sl}
            else:
                self.exits.pop("TP1_LOT1", None)
                self.exits["BE_LOT2"] = {"qty": self.N - self.half, "stop": self.entry_px}
                if ema is not None and b.close > ema:
                    self.close_next_open = True

        self.pos_prev_close = self.pos
        self.p = {"close": b.close, "ema": ema, "rsi": rsi, "rsi_sma": rsi_sma, "low": b.low, "atr": atr}
        self.diag = {"ema": ema, "rsi": rsi, "rsi_sma": rsi_sma, "atr": atr, "setup": setup}
        return ev
