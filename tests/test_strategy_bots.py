"""Paper flow of the Direction V5 and Six-Monthly bots with a fake broker; Nexus never sees their combos."""
from datetime import date, datetime

import pytest

import bot.live.strategy_bots as sb
from bot.brokers.paper import PaperBroker
from bot.config import load_settings
from bot.data.candle import IST, Candle
from bot.hedge.executor import ComboExecutor
from bot.live.runner import LiveBot
from bot.services.notifier import Notifier
from bot.services.storage import LocalStorage
from bot.strategies.direction_v5 import V5Event
from bot.strategies.sixm150 import SixMonthEngine
from tests.fakes import FakeBroker

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=IST)


def wire(bot, fake):
    bot.data = fake
    bot.exec_brokers = {"paper-upstox": PaperBroker(fake, "upstox")}
    bot.executor = ComboExecutor(bot.exec_brokers, bot.S.brokers, bot.storage, bot.notifier)
    return bot


def make(cls, tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "now_ist", lambda: NOW)
    S = load_settings()
    S.brokers.leg_fill_timeout_sec = 1
    fake = FakeBroker(spot=26000.0, expiries=[date(2026, 12, 8), date(2026, 12, 29), date(2027, 1, 26),
                                              date(2027, 6, 29), date(2027, 12, 28)])
    return wire(cls(S, LocalStorage(tmp_path), Notifier(False, "", ""), "paper"), fake), fake


def test_v5_entry_tp1_exit_on_its_own_combo(tmp_path, monkeypatch):
    bot, fake = make(sb.V5Bot, tmp_path, monkeypatch)
    from bot.strategies import direction_v5 as V5
    bot.engine = V5.DirectionV5Engine(bot.cfg())
    plan = V5.strike_plan(1, 26010.0, NOW, bot.cfg())
    bot.engine.entry_time = NOW.isoformat()
    bot.handle(V5Event("ENTRY", 50, NOW.isoformat(), 1, 26010.0, 25937.27, 26100.9, lots=4, plan=plan))
    opened = bot.my_open()
    assert len(opened) == 1
    c = opened[0]
    assert c["strategy"] == "v5" and c["lots"] == 4 and c["expiry"] == "2026-12-29"
    assert (c["sell"]["strike"], c["buy"]["strike"], c["sell"]["type"]) == (26100.0, 25650.0, "PE")
    leg = c["legs"]["paper-upstox"]
    assert leg["sell"]["qty"] == 4 * 75 and leg["buy"]["qty"] == 4 * 75

    # the Nexus bot does not see (or close) this combo
    nexus = LiveBot(bot.S, bot.storage, Notifier(False, "", ""), "paper")
    assert nexus.open_combos() == []

    bot.handle(V5Event("TP1", 52, NOW.isoformat(), 1, 26100.9, 26010.0, 26100.9, lots=4))
    c = bot.storage.find_one("combos", {"id": c["id"]})
    leg = c["legs"]["paper-upstox"]
    assert leg["sell"]["exit_qty"] == leg["buy"]["exit_qty"] == 2 * 75 and c["status"] == "OPEN"     # both legs
    bot.handle(V5Event("TP1", 52, NOW.isoformat(), 1, 26100.9, 26010.0, 26100.9, lots=4))     # never twice
    assert bot.storage.find_one("combos", {"id": c["id"]})["legs"]["paper-upstox"]["sell"]["exit_qty"] == 150

    bot.handle(V5Event("EXIT", 54, NOW.isoformat(), 1, 26010.0, reason="COST", lots=4))
    c = bot.storage.find_one("combos", {"id": c["id"]})
    assert c["status"] == "CLOSED" and c["exit_reason"] == "COST"
    assert c["legs"]["paper-upstox"]["sell"]["exit_qty"] == 300


@pytest.mark.parametrize("d", [1, -1])
def test_v5_live_tp1_books_half_of_both_legs_then_live_break_even(tmp_path, monkeypatch, d):
    from bot.strategies import direction_v5 as V5
    bot, fake = make(sb.V5Bot, tmp_path, monkeypatch)
    sent = []
    bot.notifier.send = sent.append
    bot.LIVE_SEC = 0
    bot.inst = fake.signal_instrument("NIFTY_SPOT")
    monkeypatch.setattr(bot, "new_closed_bars", lambda inst: [])
    e = bot.engine = V5.DirectionV5Engine(bot.cfg())
    entry, tp, sl = 26010.0, 26010.0 + 90.9 * d, 26010.0 - 72.7 * d
    e.pos_side, e.entry_px, e.active_tp, e.active_sl, e.entry_time = d, entry, tp, sl, NOW.isoformat()
    bot.handle(V5Event("ENTRY", 50, NOW.isoformat(), d, entry, sl, tp, lots=4, plan=V5.strike_plan(d, entry, NOW, bot.cfg())))
    get = lambda: bot.storage.find("combos")[0]     # noqa: E731
    fake.spot = entry - 5 * d
    bot.step(NOW)
    fake.spot = entry + 90 * d
    bot.step(NOW)
    assert get()["status"] == "OPEN" and not get().get("partials")        # no live SL before TP1, TP1 not touched yet
    fake.spot = entry + 91 * d
    monkeypatch.setattr(sb, "now_ist", lambda: NOW.replace(hour=15, minute=31))
    bot.step(NOW.replace(hour=15, minute=31))
    assert not get().get("partials")                                      # market closed: no orders
    monkeypatch.setattr(sb, "now_ist", lambda: NOW)
    for _ in range(3):
        bot.step(NOW)
    leg = get()["legs"]["paper-upstox"]
    assert leg["sell"]["exit_qty"] == leg["buy"]["exit_qty"] == 150 and get()["sl"] == entry
    assert sum("HALF QUANTITY BOOKED" in m for m in sent) == sum("STOP-LOSS TRAILED" in m for m in sent) == 1
    assert not e.tp1_hit and e.active_sl == sl                            # strategy engine untouched
    bot.handle(V5Event("TP1", 52, NOW.isoformat(), d, tp, entry, tp, lots=4))
    assert get()["legs"]["paper-upstox"]["sell"]["exit_qty"] == 150       # candle close: nothing twice
    fake.spot = entry - 1 * d
    bot.step(NOW)
    c = get()
    assert c["status"] == "CLOSED" and c["exit_reason"] == "COST"
    leg = c["legs"]["paper-upstox"]
    assert leg["sell"]["exit_qty"] == leg["buy"]["exit_qty"] == 300
    n = len(sent)
    bot.handle(V5Event("EXIT", 54, NOW.isoformat(), d, entry, reason="COST", lots=4))
    assert len(sent) == n                                                 # no late message for a closed trade


def test_sixm_contract_pick_and_price_triggers(tmp_path, monkeypatch):
    bot, fake = make(sb.SixMBot, tmp_path, monkeypatch)
    bot.use("PE")
    assert bot.pick_expiry(NOW.date()) == date(2027, 6, 29)          # nearest June / December monthly
    k = bot.pick_contract()
    assert (k["sell_strike"], k["buy_strike"], k["opt_type"]) == (26000.0, 25000.0, "PE")
    bot.k = k
    bot.inst = fake.option_instrument(date(2027, 6, 29), 26000.0, "PE")
    bot.engine = SixMonthEngine(bot.cfg())
    bot.fired = set()
    bot.engine.entry_stop = 200.0

    bot.on_price(205.0)
    assert bot.my_open() == []
    bot.on_price(199.5)                                               # stop touched -> sell + hedge
    c = bot.my_open()[0]
    assert c["strategy"] == "sixm" and c["lots"] == 2 and c["expiry"] == "2027-06-29"
    assert c["buy"]["strike"] == 25000.0 and c["sell"]["strike"] == 26000.0

    # candle close: engine confirms the fill; then TP1 / SL levels come from the engine
    e = bot.engine
    e.pos, e.pos_prev_close, e.entry_px, e.init_sl, e.tp1_px, e.tp1_hit = 2, 2, 200.0, 260.0, 176.0, False
    bot.on_price(175.0)
    c = bot.storage.find_one("combos", {"id": c["id"]})
    assert c["legs"]["paper-upstox"]["sell"]["exit_qty"] == 75 and c["status"] == "OPEN"
    e.pos, e.tp1_hit = 1, True
    bot.on_price(199.0)                                                # below entry: break-even not hit
    assert bot.my_open()
    bot.on_price(200.5)
    c = bot.storage.find_one("combos", {"id": c["id"]})
    assert c["status"] == "CLOSED" and c["exit_reason"] == "BE"


def test_sixm_candle_close_syncs_flat_strategy(tmp_path, monkeypatch):
    bot, fake = make(sb.SixMBot, tmp_path, monkeypatch)
    bot.use("PE")
    bot.k = bot.pick_contract()
    bot.inst = fake.option_instrument(date(2027, 6, 29), 26000.0, "PE")
    bot.engine = SixMonthEngine(bot.cfg())
    bot.fired = set()
    bot.engine.entry_stop = 200.0
    bot.on_price(199.0)
    assert bot.my_open()
    # the closed candle never went below the stop (data differs from the tick) -> strategy flat -> combo closed
    bot.on_close(Candle(datetime(2026, 12, 3, 9, 15, tzinfo=IST), 210, 215, 205, 212))
    assert bot.my_open() == []


def test_sixm_pine_itm_strike_and_expiry_rule():
    from datetime import date
    from bot.live.strategy_bots import itm_round_strike, six_monthly_target
    assert itm_round_strike(26340, "CE") == 26000 and itm_round_strike(26340, "PE") == 27000
    assert itm_round_strike(26000, "CE") == 26000 and itm_round_strike(26000, "PE") == 26000
    assert itm_round_strike(26340, "PE", 500) == 26500
    assert six_monthly_target(date(2026, 5, 31)) == (2026, 6)
    assert six_monthly_target(date(2026, 6, 1)) == (2026, 12)
    assert six_monthly_target(date(2026, 11, 30)) == (2026, 12)
    assert six_monthly_target(date(2026, 12, 8)) == (2027, 6)


def test_sixm_snap_to_listed_far_expiry_strikes():
    from bot.live.strategy_bots import snap_strike
    L = [24000.0, 25500.0, 27000.0, 28500.0]
    assert snap_strike(L, 26000, +1) == 27000      # PE sold: deeper ITM = higher
    assert snap_strike(L, 26000, -1) == 25500      # PE hedge / CE sold: lower
    assert snap_strike(L, 25500, +1) == 25500      # listed: unchanged
    assert snap_strike([], 26000, +1) == 26000     # no list: unchanged


def test_sixm_both_sides_trade_independently(tmp_path, monkeypatch):
    bot, fake = make(sb.SixMBot, tmp_path, monkeypatch)
    bot.S.sixm.option_type = "BOTH"
    assert bot.side_types() == ["CE", "PE"]
    for ot in ("CE", "PE"):
        bot.use(ot)
        bot.k = bot.pick_contract()
        bot.inst = fake.option_instrument(date(2027, 6, 29), bot.k["sell_strike"], ot)
        bot.engine = SixMonthEngine(bot.cfg())
        bot.engine.entry_stop = 200.0
    bot.use("CE")
    assert (bot.k["opt_type"], bot.k["sell_strike"], bot.k["buy_strike"]) == ("CE", 26000.0, 27000.0)
    bot.on_price(199.0)                                    # only the CE side signals
    assert [c["sell"]["type"] for c in bot.my_open()] == ["CE"]
    bot.use("PE")
    assert bot.my_open() == []                             # PE side does not see the CE trade
    bot.on_price(199.0)
    assert [c["sell"]["type"] for c in bot.my_open()] == ["PE"]
    bot.use(None)
    assert sorted(c["sell"]["type"] for c in bot.my_open()) == ["CE", "PE"]
    bot.use("CE")
    bot.on_close(Candle(datetime(2026, 12, 3, 9, 15, tzinfo=IST), 210, 215, 205, 212))   # CE strategy flat
    bot.use(None)
    assert [c["sell"]["type"] for c in bot.my_open()] == ["PE"]  # PE trade untouched
    assert set(bot.status_extra()["sides"]) == {"CE", "PE"}
