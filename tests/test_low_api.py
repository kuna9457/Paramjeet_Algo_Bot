"""low_api_mode must give exactly the same candles, signals and exits as the original loop - only fewer Upstox calls."""
from datetime import datetime, timedelta

import pytest

import bot.live.runner as runner_mod
from bot.config import load_settings
from bot.data.candle import IST, resample
from bot.live.runner import LiveBot
from bot.services.notifier import Notifier
from bot.services.storage import LocalStorage
from bot.strategy.engine import NexusEngine
from tests.fakes import FakeBroker, synthetic_1m

M1 = synthetic_1m(days=25, seed=11, start_price=24000.0)
DAYS = sorted({c.time.date() for c in M1})


class Counting(FakeBroker):
    def __init__(self, today, now):
        super().__init__(spot=24000.0)
        self.today, self.now, self.calls = today, now, {"candles": 0, "ltp": 0}

    def candles_1m_today(self, inst):
        self.calls["candles"] += 1
        n = self.now()
        return [c for c in M1 if c.time.date() == self.today and c.time + timedelta(minutes=1) <= n]

    def ltp(self, insts):
        self.calls["ltp"] += 1
        n = self.now()
        last = [c for c in M1 if c.time + timedelta(minutes=1) <= n][-1]
        self.spot = last.close
        return super().ltp(insts)


def replay(low_api: bool, tmp_path, monkeypatch, step_sec=1):
    """Warm up on the earlier days, then run the real loop functions second by second through the last day."""
    day = DAYS[-1]
    clock = {"t": datetime(day.year, day.month, day.day, 9, 15, 0, tzinfo=IST)}
    now = lambda: clock["t"]   # noqa: E731
    monkeypatch.setattr(runner_mod, "now_ist", now)
    monkeypatch.setattr(runner_mod.time, "time", lambda: clock["t"].timestamp())
    S = load_settings()
    S.bot.low_api_mode = low_api
    S.bot.candle_close_delay_sec = 0
    fake = Counting(day, now)
    bot = LiveBot(S, LocalStorage(tmp_path / ("new" if low_api else "old")), Notifier(False, "", ""), "paper")
    bot.data, bot.signal_inst = fake, fake.signal_instrument("NIFTY_SPOT")
    bot.engine = NexusEngine(S.strategy)
    for b in resample([c for c in M1 if c.time.date() < day], bot.tf):
        bot.engine.on_bar(b)
        bot.last_bar_time = b.time
    seen = []
    bot.handle_events = lambda evs: seen.extend(e.to_dict() for e in evs)
    end = datetime(day.year, day.month, day.day, 15, 32, tzinfo=IST)
    while clock["t"] <= end:
        bot.process_new_bars()
        clock["t"] += timedelta(seconds=step_sec)
    return seen, bot.last_bar_time, fake.calls, bot.engine.stats()


def test_same_bars_and_signals_with_far_fewer_candle_calls(tmp_path, monkeypatch):
    old = replay(False, tmp_path, monkeypatch)
    new = replay(True, tmp_path, monkeypatch)
    assert new[0] == old[0]                   # identical engine events (entries / exits / TP1 / SL moves)
    assert new[1] == old[1]                   # same last candle processed
    assert new[3] == old[3]                   # same strategy stats
    assert old[2]["candles"] > 20000          # original: a request every loop
    assert new[2]["candles"] < 400            # low_api: only around each 5m candle close


def test_flag_off_is_original_behaviour(tmp_path):
    S = load_settings()
    S.bot.low_api_mode = False
    bot = LiveBot(S, LocalStorage(tmp_path), Notifier(False, "", ""), "paper")
    assert bot.low_api is False and bot._poll() == float(S.bot.get("ltp_poll_sec", 1.0))
    S.bot.low_api_mode = True
    assert LiveBot(S, LocalStorage(tmp_path), Notifier(False, "", ""), "paper")._poll() >= 1.5


def test_shared_prices_one_request_for_nifty_and_legs(tmp_path, monkeypatch):
    day = DAYS[-1]
    t = datetime(day.year, day.month, day.day, 11, 0, tzinfo=IST)
    monkeypatch.setattr(runner_mod, "now_ist", lambda: t)
    S = load_settings()
    S.bot.low_api_mode = True
    fake = Counting(day, lambda: t)
    bot = LiveBot(S, LocalStorage(tmp_path), Notifier(False, "", ""), "paper")
    bot.data, bot.signal_inst = fake, fake.signal_instrument("NIFTY_SPOT")
    leg = {"status": "OPEN", "buy": {"key": "FO|NIFTY26111023800PE", "symbol": "NIFTY26111023800PE", "qty": 75, "entry": 50},
           "sell": {"key": "FO|NIFTY26111024000PE", "symbol": "NIFTY26111024000PE", "qty": 75, "entry": 100}}
    bot.storage.upsert("combos", {"id": "c1"}, {"id": "c1", "status": "OPEN", "legs": {"paper-upstox": leg}})
    px = bot._prices(1.5)
    assert set(px) == {"IDX|NIFTY", "FO|NIFTY26111023800PE", "FO|NIFTY26111024000PE"} and fake.calls["ltp"] == 1
    bot._prices(1.5)
    bot._nifty_ltp()
    assert fake.calls["ltp"] == 1             # reused, no new request inside the poll interval
