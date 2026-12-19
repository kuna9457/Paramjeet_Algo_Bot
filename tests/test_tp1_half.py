"""Nexus: half the lots of BOTH legs are exited at TP1, once, and the rest keeps running."""
from datetime import datetime

import pytest

import bot.live.runner as runner_mod
from bot.data.candle import IST
from bot.strategy.engine import Event, NexusEngine
from tests.test_runner import make_bot


def opened(tmp_path, monkeypatch, d=1, lots=2):
    bot, fake = make_bot(tmp_path)
    monkeypatch.setattr(runner_mod, "now_ist", lambda: datetime(2026, 11, 9, 10, 0, tzinfo=IST))
    bot.S.brokers.lots = {"upstox": lots, "zerodha": lots}
    bot.sent = []
    bot.notify.send = bot.sent.append
    e = bot.engine = NexusEngine(bot.S.strategy)
    e.activeTradeDir, e.entryPrice, e.tp1Hit = d, 23480.0, False
    e.slPrice, e.tp1Price, e.targetPrice = 23480 - 80 * d, 23480 + 44 * d, 23480 + 160 * d
    bot.handle_events([Event("ENTRY", 1, "t", d, "OB", 23480.0, e.slPrice, e.targetPrice, e.tp1Price, 2.0)])
    assert len(bot.open_combos()) == 1
    return bot, fake


def legs(bot):
    return bot.storage.find("combos")[0]["legs"].values()


@pytest.mark.parametrize("d", [1, -1])
def test_half_of_both_legs_on_live_touch_then_rest_at_break_even(tmp_path, monkeypatch, d):
    bot, fake = opened(tmp_path, monkeypatch, d)
    fake.spot = 23480 + 43 * d
    bot.monitor()
    assert all(not l["sell"].get("exit_qty") for l in legs(bot))          # just before TP1: nothing
    fake.spot = 23480 + 45 * d
    for _ in range(3):
        bot.monitor()                                                     # booked once only
    for l in legs(bot):
        assert l["status"] == "OPEN" and l["sell"]["qty"] == l["buy"]["qty"] == 150
        assert l["sell"]["exit_qty"] == l["buy"]["exit_qty"] == 75
    assert sum("HALF QUANTITY BOOKED" in m for m in bot.sent) == 1
    assert bot.storage.find("combos")[0]["sl"] == 23480.0                 # SL at entry at once ...
    assert bot.engine.slPrice == 23480 - 80 * d and not bot.engine.tp1Hit # ... the strategy engine is untouched
    assert sum("STOP-LOSS TRAILED" in m for m in bot.sent) == 1
    bot.handle_events([Event("TP1", 2, "t", d, price=23480 + 44.0 * d), Event("SL_MOVE", 2, "t", d, sl=23480.0)])
    assert sum("STOP-LOSS TRAILED" in m for m in bot.sent) == 1 and not any("TP1 REACHED" in m for m in bot.sent)
    fake.spot = 23480 + 1 * d
    bot.monitor()
    assert bot.open_combos()                                              # still above entry: the rest runs
    fake.spot = 23480 - 1 * d                                             # back through entry, same candle
    bot.monitor()
    c = bot.storage.find("combos")[0]
    assert c["status"] == "CLOSED" and c["exit_reason"] == "SL_TICK"
    for l in c["legs"].values():
        b, s = l["buy"], l["sell"]
        assert s["exit_qty"] == b["exit_qty"] == 150
        assert l["pnl"] == pytest.approx((b["exit"] - b["entry"]) * 150 + (s["entry"] - s["exit"]) * 150, abs=0.02)


def test_one_lot_and_switch_off_only_trail(tmp_path, monkeypatch):
    bot, fake = opened(tmp_path / "a", monkeypatch, lots=1)
    fake.spot = 23530
    bot.monitor()
    assert all(not l["sell"].get("exit_qty") for l in legs(bot)) and not any("HALF" in m for m in bot.sent)
    assert bot.storage.find("combos")[0]["sl"] == 23480.0                 # 1 lot: SL to entry at once
    bot, fake = opened(tmp_path / "b", monkeypatch)
    bot.S.hedge.tp1_book_half = False
    fake.spot = 23530
    bot.monitor()
    assert all(not l["sell"].get("exit_qty") for l in legs(bot))
    assert bot.storage.find("combos")[0]["sl"] == 23400.0                 # off = old behaviour (candle close)


def test_three_lots_book_one(tmp_path, monkeypatch):
    bot, fake = opened(tmp_path, monkeypatch, lots=3)
    fake.spot = 23530
    bot.monitor()
    assert all(l["sell"]["exit_qty"] == l["buy"]["exit_qty"] == 75 for l in legs(bot))


def test_candle_close_tp1_also_books_but_not_after_market(tmp_path, monkeypatch):
    bot, fake = opened(tmp_path, monkeypatch)
    bot.S.bot.exit_monitoring = "candle_close"
    fake.spot = 23530
    bot.monitor()
    assert all(not l["sell"].get("exit_qty") for l in legs(bot))          # waits for the candle
    bot.engine.tp1Hit = True
    monkeypatch.setattr(runner_mod, "now_ist", lambda: datetime(2026, 11, 9, 15, 31, tzinfo=IST))
    bot.monitor()
    assert all(not l["sell"].get("exit_qty") for l in legs(bot))          # market closed: no order
    monkeypatch.setattr(runner_mod, "now_ist", lambda: datetime(2026, 11, 10, 9, 15, 5, tzinfo=IST))
    bot.monitor()
    assert all(l["sell"]["exit_qty"] == l["buy"]["exit_qty"] == 75 for l in legs(bot))


def test_hedge_is_kept_when_buy_back_fails(tmp_path, monkeypatch):
    from bot.hedge.executor import Fill
    bot, fake = opened(tmp_path, monkeypatch)
    real, sides = bot.executor._fill, []
    bot.executor._fill = lambda br, inst, side, qty, exiting=False: sides.append(side) or Fill(msg="rejected")
    fake.spot = 23530
    bot.monitor()
    bot.monitor()
    assert sides == ["BUY", "BUY"]                                        # one try per broker, hedge never sold
    assert any("HALF BOOKING INCOMPLETE" in m for m in bot.sent)
    bot.executor._fill = real
    fake.spot = 23399
    bot.monitor()
    c = bot.storage.find("combos")[0]
    assert c["status"] == "CLOSED" and all(l["sell"]["exit_qty"] == l["buy"]["exit_qty"] == 150 for l in c["legs"].values())
