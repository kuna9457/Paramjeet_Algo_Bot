"""A restart keeps a really placed trade even when the history replay does not rebuild it."""
from datetime import timedelta

import pytest

import bot.live.runner as runner_mod
from bot.data.candle import resample
from tests.fakes import synthetic_1m
from tests.test_runner import make_bot


def setup(tmp_path, monkeypatch, target_pts, d=-1, status="OPEN", reason="", age=3):
    bot, fake = make_bot(tmp_path)
    fake.history = synthetic_1m(days=40)
    end = fake.history[-1].time + timedelta(minutes=2)
    monkeypatch.setattr(runner_mod, "now_ist", lambda: end)
    bar = resample(fake.history, 5)[-age]
    entry, risk = bar.close, 400.0
    bot.sent = []
    bot.notify.send = bot.sent.append
    bot.storage.upsert("combos", {"id": "c1"}, {
        "id": "c1", "tid": "T1", "status": status, "exit_reason": reason, "mode": "paper", "direction": d,
        "signal_time": bar.time.isoformat(), "nifty_entry": entry, "trigger": "OB", "opened_at": bar.time.isoformat(),
        "sl": entry - d * risk, "tp1": entry + d * risk * bot.S.strategy.tp1RrMultiple,
        "target": entry + d * target_pts, "expiry": "2030-01-01",
        "legs": {"paper-upstox": {"status": status, "buy": {"qty": 75, "key": "a", "symbol": "a", "entry": 1},
                                  "sell": {"qty": 75, "key": "b", "symbol": "b", "entry": 2}}}})
    return bot


@pytest.mark.parametrize("d", [1, -1])
def test_open_trade_is_kept(tmp_path, monkeypatch, d):
    bot = setup(tmp_path, monkeypatch, 900.0, d)
    bot.warmup()
    closed = []
    monkeypatch.setattr(bot, "_close", lambda c, r: closed.append(r))
    bot.sync_positions()
    assert bot.engine.activeTradeDir == d and not closed and bot.open_combos()[0]["status"] == "OPEN"
    assert any("keeping [T1]" in m for m in bot.sent)


def test_failed_restart_close_is_undone(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch, 900.0, status="CLOSE_FAILED", reason="RESTART_SYNC")
    bot.warmup()
    c = bot.open_combos()[0]
    assert c["status"] == "OPEN" and c["legs"]["paper-upstox"]["status"] == "OPEN" and not c["exit_reason"]


def test_failed_sl_exit_is_not_reopened(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch, 900.0, status="CLOSE_FAILED", reason="SL_TICK")
    bot.warmup()
    assert bot.open_combos()[0]["status"] == "CLOSE_FAILED"


def test_target_hit_while_down_still_closes(tmp_path, monkeypatch):
    bot = setup(tmp_path, monkeypatch, 0.05, age=20)
    bot.warmup()
    closed = []
    monkeypatch.setattr(bot, "_close", lambda c, r: closed.append(r))
    bot.sync_positions()
    assert closed == ["RESTART_SYNC"]
