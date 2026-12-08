"""NIFTY Direction Base V5 (strategy/Nifty Direction V5.pine) - index-chart logic, bar by bar.

Port of the script running on the NIFTY index chart with the analysis timeframe (default 30m) as the chart
timeframe, so request.security(...) returns the same bar's values. Order of the Pine blocks is kept:
  core (EMAs, regime, crossover, Mode-3 setup/breakout) -> exit-type reset on crossover -> entry checks
  (bull, then bear) -> manage bull -> manage bear.
Entries and exits happen at the close of the 30m bar; exit checks use that bar's high / low (as Pine does).

Inputs that do nothing on the index chart in the Pine script are not ported: entry_mode, mode2_require_break,
the ADX filter (never computed) and the RSI filter (option chart only).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import List, Optional

from ..data.candle import Candle, to_ist
from ..pine.ta import EMA

SL_TYPES = ("Fixed Points (~55 pts)", "Entry Candle Low/High", "Below 20 EMA / Swing Low")

DEFAULTS = dict(
    timeframe=30, allow_0915=True,
    use_gap_filter=True, fast_ema_len=10, slow_ema_len=30, min_ema_gap=15.0, conf_bars=3,
    allow_sl_reentry=True, allow_tp_reentry=True, sl_type="Fixed Points (~55 pts)",
    tgt_points=50.0, sl_points=40.0, use_ema9_exit=True,
    enable_comp=True, user_capital=500000.0, base_lots=4,
    buy_hedge_prem=50.0, rollover_mid=True, rollover_cutoff_day=8,
)


@dataclass
class V5Event:
    kind: str                     # ENTRY | TP1 | EXIT
    bar_index: int
    time: str
    direction: int                # 1 = bullish (sell PE spread), -1 = bearish (sell CE spread)
    price: float                  # index close of the bar
    sl: Optional[float] = None
    target: Optional[float] = None
    reason: str = ""              # EXIT: SL | COST | EMA9 | REVERSAL
    lots: int = 0
    plan: dict = field(default_factory=dict)   # ENTRY: strikes / expiry month from the Pine HUD rule

    def to_dict(self):
        return asdict(self)


def cfg_of(section) -> dict:
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        v = section.get(k) if hasattr(section, "get") else None
        if v is not None:
            out[k] = type(DEFAULTS[k])(v) if not isinstance(DEFAULTS[k], bool) else bool(v)
    return out


def lots_for(c: dict) -> int:
    """Pine: tier = floor(log2(capital / 5L)), lots = base_lots * 2^tier (when compounding is on)."""
    tier = int(math.floor(math.log(max(1.0, c["user_capital"] / 500000.0)) / math.log(2.0))) if c["enable_comp"] else 0
    return int(c["base_lots"]) * int(math.pow(2, max(0, tier)))


def hedge_offset(prem: float) -> float:
    return round(max(250.0, 750.0 - prem * 8.0) / 50.0) * 50.0


def _pine_round(x: float) -> float:
    """Pine math.round: half away from zero (Python round() is banker's rounding)."""
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


def strike_plan(direction: int, spot: float, bar_time: datetime, c: dict) -> dict:
    """HUD block of the script: sold / hedge strike, option type and the expiry month to trade."""
    atm_strike = _pine_round(spot / 50.0) * 50.0
    atm_100 = int(_pine_round(spot / 100.0) * 100.0)
    t = to_ist(bar_time)
    use_curr = (not c["rollover_mid"]) or (t.day <= int(c["rollover_cutoff_day"]))
    exp_m = t.month if use_curr else (1 if t.month == 12 else t.month + 1)
    exp_y = t.year if use_curr else (t.year + 1 if t.month == 12 else t.year)
    off = hedge_offset(float(c["buy_hedge_prem"]))
    if direction == 1:
        sell = (atm_100 + 100) if use_curr else (atm_100 - 100)
        raw = atm_strike - off
    else:
        sell = (atm_100 - 100) if use_curr else (atm_100 + 100)
        raw = atm_strike + off
    buy = int(_pine_round((raw - 50.0) / 100.0) * 100.0 + 50.0)
    return {"opt_type": "PE" if direction == 1 else "CE", "sell_strike": int(sell), "buy_strike": buy,
            "expiry_year": exp_y, "expiry_month": exp_m, "rolled": not use_curr}


class DirectionV5Engine:
    def __init__(self, cfg: dict):
        self.c = {**DEFAULTS, **cfg}
        c = self.c
        self.e9, self.e20, self.e50 = EMA(9), EMA(int(c["fast_ema_len"])), EMA(int(c["slow_ema_len"]))
        self.bar_index = -1
        self.prev = None                    # previous bar values: (high, low, e20, e50)
        self.bs_bull: Optional[int] = None  # ta.barssince(setup) (None = never)
        self.bs_bear: Optional[int] = None
        self.last_exit_type = 0
        self.last_exit_bar = -999
        self.pos_side = 0
        self.entry_bar = -999
        self.entry_px: Optional[float] = None
        self.active_tp: Optional[float] = None
        self.active_sl: Optional[float] = None
        self.tp1_hit = False
        self.tp1_bar = -999
        self.lots = 0
        self.plan: dict = {}
        self.entry_time = ""
        self.diag: dict = {}
        self.trades: List[dict] = []

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _cross(a, b, pa, pb) -> bool:
        return None not in (a, b, pa, pb) and a > b and pa <= pb

    def position(self) -> dict:
        return {"dir": self.pos_side, "entry": self.entry_px, "sl": self.active_sl, "target": self.active_tp,
                "tp1_hit": self.tp1_hit, "lots": self.lots, "plan": self.plan, "entry_time": self.entry_time}

    def stats(self) -> dict:
        n = len(self.trades)
        wins = sum(1 for t in self.trades if t["points"] > 0)
        return {"trades": n, "wins": wins, "points": round(sum(t["points"] for t in self.trades), 2)}

    # ------------------------------------------------------------------ one closed bar
    def on_bar(self, bar: Candle) -> List[V5Event]:
        c = self.c
        self.bar_index += 1
        bi = self.bar_index
        o, h, l, cl = bar.open, bar.high, bar.low, bar.close
        tstr = to_ist(bar.time).isoformat()
        ev: List[V5Event] = []

        e9, e20, e50 = self.e9.update(cl), self.e20.update(cl), self.e50.update(cl)
        ph, pl, pe20, pe50 = self.prev if self.prev else (None, None, None, None)
        gap = abs(e20 - e50) if e20 is not None and e50 is not None else None
        gap_pass = (not c["use_gap_filter"]) or (gap is not None and gap >= float(c["min_ema_gap"]))
        bull = e20 is not None and e50 is not None and e20 > e50 and gap_pass
        bear = e20 is not None and e50 is not None and e20 < e50 and gap_pass
        cross_bull = self._cross(e20, e50, pe20, pe50)
        cross_bear = self._cross(e50, e20, pe50, pe20)
        setup_bull = bull and (cross_bull or (e20 is not None and l <= e20 * 1.002) or (e9 is not None and l <= e9))
        setup_bear = bear and (cross_bear or (e20 is not None and h >= e20 * 0.998) or (e9 is not None and h >= e9))
        self.bs_bull = 0 if setup_bull else (None if self.bs_bull is None else self.bs_bull + 1)
        self.bs_bear = 0 if setup_bear else (None if self.bs_bear is None else self.bs_bear + 1)
        k = int(c["conf_bars"])
        m3_bull = (bull and self.bs_bull is not None and 1 <= self.bs_bull <= k and ph is not None and h > ph
                   and cl > o and gap_pass)
        m3_bear = (bear and self.bs_bear is not None and 1 <= self.bs_bear <= k and pl is not None and l < pl
                   and cl < o and gap_pass)
        self.prev = (h, l, e20, e50)

        t = to_ist(bar.time)
        trade_time_allowed = c["allow_0915"] or not (t.hour == 9 and t.minute == 15)
        if cross_bull or cross_bear:
            self.last_exit_type = 0
        can_reenter = bi > self.last_exit_bar and (
            self.last_exit_type == 0 or (self.last_exit_type == 1 and c["allow_sl_reentry"])
            or (self.last_exit_type == 2 and c["allow_tp_reentry"]))
        final_bull = trade_time_allowed and gap_pass and bull and (cross_bull or m3_bull) and can_reenter
        final_bear = trade_time_allowed and gap_pass and bear and (cross_bear or m3_bear) and can_reenter
        self.diag = {"e9": e9, "e20": e20, "e50": e50, "gap": gap, "gap_pass": gap_pass, "bull": bull, "bear": bear,
                     "cross_bull": cross_bull, "cross_bear": cross_bear, "m3_bull": m3_bull, "m3_bear": m3_bear}

        tp_pts = float(c["tgt_points"]) / 0.55
        sl_pts = float(c["sl_points"]) / 0.55
        st = c["sl_type"]
        if final_bull and self.pos_side == 0:
            if st == "Entry Candle Low/High":
                sl = max(cl - sl_pts, l - 2.0)
            elif st == "Below 20 EMA / Swing Low":
                sl = max(cl - sl_pts, min(l - 2.0, min((pl if pl is not None else math.nan) - 2.0, e20 - 25.0)))
            else:
                sl = cl - sl_pts
            self._open(1, bi, tstr, bar.time, cl, cl + tp_pts, sl, ev)
        if final_bear and self.pos_side == 0:
            if st == "Entry Candle Low/High":
                sl = min(cl + sl_pts, h + 2.0)
            elif st == "Below 20 EMA / Swing Low":
                sl = min(cl + sl_pts, max(h + 2.0, max((ph if ph is not None else math.nan) + 2.0, e20 + 25.0)))
            else:
                sl = cl + sl_pts
            self._open(-1, bi, tstr, bar.time, cl, cl - tp_pts, sl, ev)

        if self.pos_side == 1 and bi > self.entry_bar:
            if not self.tp1_hit:
                if h >= self.active_tp:
                    self._tp1(bi, tstr, ev)
                elif l <= self.active_sl:
                    self._exit(bi, tstr, 1, "SL", self.active_sl, ev)
            elif bi > self.tp1_bar:
                if l <= self.active_sl:
                    self._exit(bi, tstr, 2, "COST", self.active_sl, ev)
                elif c["use_ema9_exit"] and e9 is not None and cl < e9:
                    self._exit(bi, tstr, 2, "EMA9", cl, ev)
                elif cross_bear:
                    self._exit(bi, tstr, 3, "REVERSAL", cl, ev)
        if self.pos_side == -1 and bi > self.entry_bar:
            if not self.tp1_hit:
                if l <= self.active_tp:
                    self._tp1(bi, tstr, ev)
                elif h >= self.active_sl:
                    self._exit(bi, tstr, 1, "SL", self.active_sl, ev)
            elif bi > self.tp1_bar:
                if h >= self.active_sl:
                    self._exit(bi, tstr, 2, "COST", self.active_sl, ev)
                elif c["use_ema9_exit"] and e9 is not None and cl > e9:
                    self._exit(bi, tstr, 2, "EMA9", cl, ev)
                elif cross_bull:
                    self._exit(bi, tstr, 3, "REVERSAL", cl, ev)
        return ev

    # ------------------------------------------------------------------ state changes
    def _open(self, d, bi, tstr, bar_time, close, tp, sl, ev):
        self.pos_side, self.entry_bar, self.entry_px = d, bi, close
        self.active_tp, self.active_sl = tp, sl
        self.tp1_hit, self.tp1_bar = False, -999
        self.lots = lots_for(self.c)
        self.plan = strike_plan(d, close, bar_time, self.c)
        self.entry_time = tstr
        ev.append(V5Event("ENTRY", bi, tstr, d, close, sl, tp, lots=self.lots, plan=dict(self.plan)))

    def _tp1(self, bi, tstr, ev):
        self.tp1_hit, self.tp1_bar = True, bi
        self.active_sl = self.entry_px
        ev.append(V5Event("TP1", bi, tstr, self.pos_side, self.active_tp, self.active_sl, self.active_tp,
                          lots=self.lots))

    def _exit(self, bi, tstr, kind, reason, price, ev):
        d = self.pos_side
        pts = (price - self.entry_px) * d
        self.trades.append({"dir": d, "entry_time": self.entry_time, "exit_time": tstr, "entry": self.entry_px,
                            "exit": price, "reason": reason, "tp1": self.tp1_hit, "points": round(pts, 2)})
        ev.append(V5Event("EXIT", bi, tstr, d, price, self.active_sl, self.active_tp, reason, self.lots))
        self.pos_side = 0
        self.last_exit_bar = bi
        self.last_exit_type = kind


def monthly_expiry_in(expiries: List[date], year: int, month: int, today: date) -> Optional[date]:
    """The monthly contract (last expiry) of the given month; the next month's when that one has passed."""
    for _ in range(3):
        inside = sorted(e for e in expiries if e.year == year and e.month == month)
        if inside and inside[-1] >= today:
            return inside[-1]
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return None
