"""Late / unknown order results, manual exits in the broker app, and the buy-leg premium limits."""
from datetime import date

import pytest

import bot.hedge.executor as ex_mod
from bot.brokers.base import BrokerError, Instrument, OrderResult
from bot.config import Section
from bot.hedge.broker_sync import NO_ORDER_CHECKS, BrokerSync
from bot.hedge.executor import ComboExecutor
from bot.hedge.scanner import find_pair, range_text
from bot.services.storage import LocalStorage
from tests.test_sheet_rules import ATM, chain_example, cfg

PX = {"25900PE": 64.0, "25750PE": 27.0}
B, S = "25750PE", "25900PE"


class Acct:
    """Fake live broker with a real position ledger."""
    name = "upstox"

    def __init__(self):
        self.o, self.net, self.hide, self.hidden, self.reads_fail = {}, {}, 0, set(), False

    def option_instrument(self, e, k, t):
        key = f"{int(k)}{t}"
        return Instrument(key, key, e, k, t, 65)

    def ltp(self, insts):
        return {i.key: PX[i.key] for i in insts}

    def do(self, key, side, qty, tag="", time="2999-01-01 10:00:00"):
        oid = str(len(self.o) + 1)
        self.o[oid] = {"id": oid, "key": key, "symbol": key, "side": side, "qty": qty, "filled": qty, "avg": PX[key],
                       "status": "complete", "time": time, "tag": tag, "message": ""}
        self.net[key] = self.net.get(key, 0) + (qty if side == "BUY" else -qty)
        return oid

    def place_order(self, inst, side, qty, *a, tag=""):
        return self.do(inst.key, side, qty, tag)

    def order_status(self, oid):
        if self.hide > 0 or oid in self.hidden:
            self.hide -= 1
            raise BrokerError("Upstox error 404: Order not found")
        o = self.o[oid]
        return OrderResult("COMPLETE", o["filled"], o["avg"])

    def cancel_order(self, oid):
        raise BrokerError("cannot cancel")

    def net_positions(self):
        if self.reads_fail:
            raise BrokerError("network")
        return [{"key": k, "symbol": k, "qty": v, "pnl": 0} for k, v in self.net.items()]

    def order_book(self):
        return list(self.o.values())


class Msgs(list):
    def send(self, m):
        self.append(m)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ex_mod, "CANCEL_WAIT", 0.0)
    monkeypatch.setattr(ex_mod.time, "sleep", lambda s: None)
    br, st, n = Acct(), LocalStorage(tmp_path), Msgs()
    ex = ComboExecutor({"upstox": br}, Section({"lots": {"upstox": 1}, "leg_fill_timeout_sec": 0.2, "leg_retry_count": 1}), st, n)
    return br, ex, st, BrokerSync(ex, st, n), n


def open_one(ex, st, aged=True):
    pair, _ = find_pair(1, chain_example(), 25900.0, ATM)
    pair.buy.strike, pair.sell.strike = 25750.0, 25900.0
    c = ex.open_combo(pair, date(2026, 12, 8), {"mode": "live"})
    if aged:
        c["opened_at"] = "2026-11-30T10:00:00+05:30"
        st.upsert("combos", {"id": c["id"]}, c)
    return c


def get(st):
    return st.find("combos")[0]


def test_order_not_found_right_after_placing_still_sells(env):     # the 30-Nov 14:20 trade
    br, ex, st, _, _ = env
    br.hide = 3
    c = open_one(ex, st)
    assert c["status"] == "OPEN" and br.net == {B: 65, S: -65} and len(br.o) == 2


def test_never_confirmed_buy_is_kept_not_resent_then_unwound(env):
    br, ex, st, sync, _ = env
    br.hidden = {"1"}
    c = open_one(ex, st)
    assert c["status"] == "CHECK_BROKER" and len(br.o) == 1          # no second buy, nothing sold
    br.hidden = set()
    sync.run()
    assert br.net[B] == 0 and get(st)["status"] == "FAILED"


def test_never_confirmed_sell_opens_once_known(env):
    br, ex, st, sync, _ = env
    br.hidden = {"2"}
    assert open_one(ex, st)["status"] == "CHECK_BROKER" and br.net == {B: 65, S: -65}   # hedge kept
    br.hidden = set()
    sync.run()
    leg = get(st)["legs"]["upstox"]
    assert get(st)["status"] == "OPEN" and leg["sell"]["qty"] == 65 and len(br.o) == 2


def test_unknown_exit_is_not_sent_twice(env):
    br, ex, st, sync, _ = env
    c = open_one(ex, st)
    br.hidden = {"3"}
    c = ex.close_combo(c, "SL_TICK")
    assert c["status"] == "CLOSE_FAILED" and br.net == {B: 65, S: 0}   # hedge kept while the short is unconfirmed
    c = ex.close_combo(c, "SL_TICK")
    assert len(br.o) == 3
    br.hidden = set()
    c = ex.close_combo(c, "SL_TICK")
    assert c["status"] == "CLOSED" and br.net == {B: 0, S: 0} and len(br.o) == 4


def test_manual_exit_of_both_legs_closes_combo_with_real_price(env):
    br, ex, st, sync, n = env
    open_one(ex, st)
    sync.run()
    assert get(st)["status"] == "OPEN"
    br.do(S, "BUY", 65); br.do(B, "SELL", 65)
    sync.run()
    assert get(st)["status"] == "OPEN"                                # needs two checks
    sync.run()
    c = get(st)
    assert c["status"] == "CLOSED" and c["exit_reason"] == "MANUAL_EXIT" and c["pnl"]["upstox"] == 0
    assert any("MANUAL EXIT" in m for m in n) and len(br.o) == 4
    sync.run()


def test_manual_exit_of_hedge_only_alerts_and_bot_closes_only_the_short(env):
    br, ex, st, sync, n = env
    open_one(ex, st)
    br.do(B, "SELL", 65)
    sync.run(); sync.run()
    assert get(st)["status"] == "OPEN" and "WITHOUT ITS HEDGE" in n[-1]
    c = ex.close_combo(get(st), "SL_TICK")
    assert c["status"] == "CLOSED" and br.net == {B: 0, S: 0}


def test_forced_sync_before_exit_books_manual_exit_at_once(env):
    br, ex, st, sync, _ = env
    open_one(ex, st)
    br.do(S, "BUY", 65); br.do(B, "SELL", 65)
    sync.run(force=True)
    assert get(st)["status"] == "CLOSED" and br.net == {B: 0, S: 0}


def test_close_never_opens_a_new_position_when_broker_is_flat(env):
    br, ex, st, _, _ = env
    c = open_one(ex, st)
    br.net = {}
    c = ex.close_combo(c, "SL_TICK")
    assert c["status"] == "CLOSE_FAILED" and len(br.o) == 2


def test_no_order_found_waits_then_estimates(env):
    br, ex, st, sync, _ = env
    open_one(ex, st)
    br.net = {}
    for _ in range(NO_ORDER_CHECKS - 1):
        sync.run()
    assert get(st)["status"] == "OPEN"
    sync.run()
    assert get(st)["status"] == "CLOSED" and "estimated" in get(st)["legs"]["upstox"]["msg"]


def test_failed_read_and_fresh_trade_change_nothing(env):
    br, ex, st, sync, _ = env
    open_one(ex, st)
    br.reads_fail = True
    for _ in range(30):
        sync.run()
    assert get(st)["status"] == "OPEN"
    c = ex.close_combo(get(st), "SL_TICK")                            # exits still work without the check
    assert c["status"] == "CLOSED" and br.net == {B: 0, S: 0}


def test_partial_manual_exit(env):
    br, ex, st, sync, _ = env
    ex.cfg = Section({"lots": {"upstox": 2}, "leg_fill_timeout_sec": 0.2, "leg_retry_count": 1})
    open_one(ex, st)
    br.do(S, "BUY", 65); br.do(B, "SELL", 65)
    sync.run(); sync.run()
    leg = get(st)["legs"]["upstox"]
    assert get(st)["status"] == "OPEN" and leg["sell"]["exit_qty"] == leg["buy"]["exit_qty"] == 65
    assert ex.close_combo(get(st), "T")["status"] == "CLOSED" and br.net == {B: 0, S: 0}


def test_buy_leg_premium_limits():
    ch = chain_example()                                              # hedge 25700 PE @ 52
    assert find_pair(1, ch, 25900.0, cfg(hedge_min_premium=50, hedge_max_premium=55))[0].buy.strike == 25700
    assert find_pair(1, ch, 25900.0, cfg(hedge_max_premium=50))[0] is None
    assert find_pair(1, ch, 25900.0, cfg(hedge_min_premium=60))[0] is None    # skipped, not moved to 25750
    assert "hedge premium 20-50" in range_text(cfg(hedge_min_premium=20, hedge_max_premium=50))
