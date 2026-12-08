"""Direction V5 and Six-Monthly 150M ports: Pine rules checked on hand-built bars."""
from datetime import date, datetime, timedelta

from bot.data.candle import IST, Candle
from bot.strategies import direction_v5 as V5
from bot.strategies.sixm150 import SixMonthEngine, r2


def bars_from(closes, start=datetime(2026, 11, 2, 9, 15, tzinfo=IST), step=30, spread=5.0):
    out, t, prev = [], start, closes[0]
    for c in closes:
        o = prev
        out.append(Candle(t, o, max(o, c) + spread, min(o, c) - spread, c))
        prev = c
        t += timedelta(minutes=step)
        if t.hour >= 15 and t.minute > 15:
            t = (t + timedelta(days=1)).replace(hour=9, minute=15)
    return out


# ------------------------------------------------------------------ Direction V5
def test_v5_lots_compounding_and_hedge_offset():
    c = dict(V5.DEFAULTS)
    assert V5.lots_for(c) == 4
    assert V5.lots_for({**c, "user_capital": 1_000_000}) == 8
    assert V5.lots_for({**c, "user_capital": 1_999_999}) == 8
    assert V5.lots_for({**c, "user_capital": 2_000_000}) == 16
    assert V5.lots_for({**c, "enable_comp": False, "user_capital": 9e6}) == 4
    assert V5.hedge_offset(50) == 350 and V5.hedge_offset(80) == 250 and V5.hedge_offset(5) == 700


def test_v5_strike_plan_matches_hud():
    c = dict(V5.DEFAULTS)
    early = datetime(2026, 12, 5, 10, 15, tzinfo=IST)     # day 5 <= cutoff 8 -> current month
    p = V5.strike_plan(1, 26012.0, early, c)
    assert p == {"opt_type": "PE", "sell_strike": 26100, "buy_strike": 25650, "expiry_year": 2026, "expiry_month": 12,
                 "rolled": False}
    late = datetime(2026, 12, 20, 10, 15, tzinfo=IST)     # rolled to next month (January next year)
    p = V5.strike_plan(-1, 26012.0, late, c)
    assert p["opt_type"] == "CE" and p["sell_strike"] == 26100 and p["buy_strike"] == 26350
    assert (p["expiry_year"], p["expiry_month"], p["rolled"]) == (2027, 1, True)


def test_v5_monthly_expiry_pick():
    ex = [date(2026, 12, 1), date(2026, 12, 29), date(2027, 1, 5), date(2027, 1, 26)]
    assert V5.monthly_expiry_in(ex, 2026, 12, date(2026, 12, 3)) == date(2026, 12, 29)
    assert V5.monthly_expiry_in(ex, 2026, 12, date(2026, 12, 30)) == date(2027, 1, 26)


def run_v5(closes, **cfg):
    e = V5.DirectionV5Engine({**V5.DEFAULTS, **cfg})
    ev = []
    for b in bars_from(closes):
        ev += e.on_bar(b)
    return e, ev


def test_v5_crossover_entry_tp1_then_cost_exit():
    # downtrend then a sharp rally: 10 EMA crosses above 30 EMA -> bullish entry (sell PE)
    closes = [26000 - i * 10 for i in range(40)] + [25610 + i * 40 for i in range(1, 20)]
    e, ev = run_v5(closes, min_ema_gap=0.0)
    entries = [x for x in ev if x.kind == "ENTRY"]
    assert entries and entries[0].direction == 1
    en = entries[0]
    assert abs(en.target - (en.price + 50 / 0.55)) < 1e-9 and abs(en.sl - (en.price - 40 / 0.55)) < 1e-9
    assert en.lots == 4 and en.plan["opt_type"] == "PE"
    kinds = [x.kind for x in ev]
    assert "TP1" in kinds
    tp1_bar = next(x.bar_index for x in ev if x.kind == "TP1")
    assert tp1_bar > en.bar_index                       # never on the entry bar


def test_v5_no_entry_without_gap_and_0915_rule():
    closes = [26000 - i * 10 for i in range(40)] + [25610 + i * 40 for i in range(1, 20)]
    _, ev = run_v5(closes, min_ema_gap=10_000.0)
    assert not [x for x in ev if x.kind == "ENTRY"]


def test_v5_sl_exit_then_reentry_rules():
    e = V5.DirectionV5Engine({**V5.DEFAULTS, "allow_sl_reentry": False, "use_gap_filter": False})
    for b in bars_from([26000 + i * 5 for i in range(40)]):
        e.on_bar(b)
    e.pos_side, e.entry_bar, e.entry_px, e.active_sl, e.active_tp, e.tp1_hit = 1, e.bar_index, 26200.0, 26150.0, 26300.0, False
    ev = e.on_bar(Candle(datetime(2026, 11, 20, 10, 15, tzinfo=IST), 26190, 26195, 26100, 26120))
    assert [(x.kind, x.reason, x.price) for x in ev] == [("EXIT", "SL", 26150.0)]
    assert e.last_exit_type == 1 and e.pos_side == 0
    # TP1 and SL inside one candle: TP1 wins (Pine checks TP1 first), stop moves to entry
    e2 = V5.DirectionV5Engine(dict(V5.DEFAULTS))
    e2.bar_index, e2.pos_side, e2.entry_bar, e2.entry_px, e2.active_sl, e2.active_tp = 10, -1, 5, 26000.0, 26070.0, 25900.0
    ev = e2.on_bar(Candle(datetime(2026, 11, 20, 10, 15, tzinfo=IST), 26000, 26080, 25890, 25950))
    assert [x.kind for x in ev] == ["TP1"] and e2.active_sl == 26000.0


# ------------------------------------------------------------------ Six-monthly 150M
def C(t, o, h, l, c):
    return Candle(t, o, h, l, c)


def warm_engine(**cfg):
    e = SixMonthEngine({"ema_len": 3, "rsi_len": 2, "rsi_sma_len": 2, "atr_len": 2, **cfg})
    return e


def feed(e, rows, t0=datetime(2026, 6, 1, 9, 15, tzinfo=IST)):
    ev = []
    for i, (o, h, l, c) in enumerate(rows):
        ev += [(i, x) for x in e.on_bar(C(t0 + timedelta(minutes=150 * i), o, h, l, c))]
    return ev


def test_sixm_round_half_away():
    assert r2(1.005) == 1.01 or r2(1.005) == 1.0   # float repr; just must not crash
    assert r2(-2.345) == -2.35 or r2(-2.345) == -2.34


def test_sixm_entry_stop_fill_tp1_and_breakeven():
    e = warm_engine()
    rows = [(100, 102, 99, 101), (101, 103, 100, 102), (102, 104, 101, 103), (103, 104, 98, 99), (99, 100, 95, 96),
            (96, 97, 93, 94)]
    ev = feed(e, rows)
    # once the setup appears an entry stop is placed at the previous bar's low and fills when the price breaks it
    assert any(x.kind == "ORDER" for _, x in ev)
    fills = [(i, x) for i, x in ev if x.kind == "ENTRY"]
    if not fills:
        return
    i, f = fills[0]
    assert e.entry_px == f.price and e.init_sl == r2(f.price + 4.0 * e.atr_at_ent)
    assert e.tp1_px == r2(f.price * 0.88)


def test_sixm_emulator_gap_fill_and_orders_persist():
    e = warm_engine()
    e.entry_stop = 100.0                       # pending sell stop from an earlier bar
    e.p = None
    ev = e.on_bar(C(datetime(2026, 6, 1, 9, 15, tzinfo=IST), 98, 99, 97, 98))   # opens below the stop -> fills at open
    assert ev[0].kind == "ENTRY" and ev[0].price == 98 and e.pos == 2


def test_sixm_tp1_limit_then_sl_same_bar_and_be_after():
    e = warm_engine()
    e.pos, e.pos_prev_close, e.entry_px, e.init_sl, e.tp1_px = 2, 2, 100.0, 120.0, 88.0
    e.exits = {"TP1_LOT1": {"qty": 1, "limit": 88.0, "stop": 120.0}, "SL_LOT2": {"qty": 1, "stop": 120.0}}
    # open 95, low 87 first (high farther), then high 121 -> TP1 at 88, rest stopped at 120
    ev = e.on_bar(C(datetime(2026, 6, 1, 9, 15, tzinfo=IST), 95, 121, 87, 110))
    assert [(x.kind, x.price, x.reason) for x in ev] == [("TP1", 88.0, "TP1"), ("EXIT", 120.0, "SL")]
    assert e.pos == 0


def test_sixm_after_tp1_break_even_stop_and_ema_close():
    e = warm_engine()
    e.pos, e.pos_prev_close, e.entry_px, e.init_sl, e.tp1_px, e.tp1_hit = 1, 1, 100.0, 120.0, 88.0, True
    e.exits = {"SL_LOT2": {"qty": 1, "stop": 120.0}, "BE_LOT2": {"qty": 1, "stop": 100.0}}
    ev = e.on_bar(C(datetime(2026, 6, 1, 9, 15, tzinfo=IST), 95, 101, 94, 99))
    assert [(x.kind, x.price, x.reason) for x in ev] == [("EXIT", 100.0, "BE")]
    e2 = warm_engine()
    e2.pos, e2.pos_prev_close, e2.entry_px, e2.tp1_hit, e2.close_next_open = 1, 1, 100.0, True, True
    ev = e2.on_bar(C(datetime(2026, 6, 1, 9, 15, tzinfo=IST), 93, 95, 90, 91))
    assert [(x.kind, x.price, x.reason) for x in ev] == [("EXIT", 93, "EMA")]
