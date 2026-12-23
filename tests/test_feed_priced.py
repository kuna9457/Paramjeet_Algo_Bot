"""Orders on a broker without market data (Zerodha free plan): prices come from the feed broker."""
from datetime import date

import pytest

import bot.live.runner as runner_mod
from bot.brokers.base import BrokerError, Instrument, OptionQuote
from bot.brokers.feed_priced import FeedPriced
from bot.hedge.executor import ComboExecutor
from bot.hedge.scanner import HedgePair
from tests.fakes import FakeBroker
from tests.test_runner import make_bot

EXP = date(2026, 11, 17)


class OrdersOnly(FakeBroker):
    """Its own instrument codes, and every price request is refused like Kite without the data plan."""
    name = "zerodha"

    def __init__(self, feed):
        super().__init__()
        self.feed_sim = feed
        self.options = {(EXP, float(k), t): Instrument(f"NFO:{k}{t}", f"{k}{t}", EXP, float(k), t, lot_size=75)
                        for k in (23350, 23500) for t in ("CE", "PE")}
        self.limits = []

    def option_instrument(self, expiry, strike, t):
        return self.options.get((expiry, float(strike), t))

    def ltp(self, insts):
        raise BrokerError("Kite: Insufficient permission for that call.")

    def place_order(self, inst, side, qty, order_type, price, product, tag=""):
        from bot.brokers.base import OrderResult
        oid = f"z{len(self.placed)}"
        self.orders[oid] = OrderResult("COMPLETE", qty, price)
        self.placed.append((side, inst.key, qty))
        self.limits.append((order_type, price))
        return oid


def setup(tmp_path):
    bot, feed = make_bot(tmp_path)
    orders = OrdersOnly(feed)
    ex = ComboExecutor({"zerodha": FeedPriced(orders, feed)}, bot.S.brokers, bot.storage, bot.notify)
    q = lambda k: OptionQuote(k, "PE", 100.0, feed.option_instrument(EXP, k, "PE"))   # noqa: E731
    pair = HedgePair(1, q(23350), q(23500), 23480.0, 0.0, 1)
    return ex, orders, feed, pair


def test_limit_orders_are_priced_from_the_feed(tmp_path):
    ex, orders, feed, pair = setup(tmp_path)
    combo = ex.open_combo(pair, EXP, {"mode": "live", "tid": "T", "lots": 2})
    assert combo["status"] == "OPEN"
    assert [(s, k, n) for s, k, n in orders.placed] == [("BUY", "NFO:23350PE", 150), ("SELL", "NFO:23500PE", 150)]
    px = [feed.ltp([feed.option_instrument(EXP, k, "PE")])[feed.option_instrument(EXP, k, "PE").key] for k in (23350, 23500)]
    assert all(t == "LIMIT" for t, _ in orders.limits)
    assert abs(orders.limits[0][1] - (px[0] + 2)) <= 0.05 and abs(orders.limits[1][1] - (px[1] - 2)) <= 0.05
    assert ex.combo_mtm(combo, feed)["zerodha"] == pytest.approx(-600, abs=30)     # live P&L works (2 pts x 2 legs)
    ex.reduce_half(combo, "TP1")
    ex.close_combo(combo, "TARGET")
    assert combo["status"] == "CLOSED" and len(orders.placed) == 6


def test_unknown_contract_gets_no_price_and_no_order(tmp_path):
    ex, orders, feed, pair = setup(tmp_path)
    assert FeedPriced(orders, feed).ltp([Instrument("NFO:OTHER", "OTHER", None, None, "")]) == {}
    assert FeedPriced(orders, feed).name == "zerodha"


@pytest.mark.parametrize("kind", ["nexus", "v5"])
def test_live_bots_price_the_order_broker_from_the_feed(tmp_path, monkeypatch, kind):
    import bot.live.strategy_bots as sb
    bot, _ = make_bot(tmp_path)
    bot.S.brokers.enabled = ["upstox", "zerodha"]
    built = {}

    def build(n, storage):
        b = built[n] = FakeBroker()
        b.name = n
        return b
    monkeypatch.setattr(runner_mod, "build_broker", build)
    monkeypatch.setattr(sb, "build_broker", build)
    target = bot if kind == "nexus" else sb.V5Bot(bot.S, bot.storage, bot.notify, "live")
    target.mode = "live"
    target.connect()
    assert target.exec_brokers["upstox"] is built["upstox"]                          # feed broker unchanged
    z = target.exec_brokers["zerodha"]
    assert isinstance(z, FeedPriced) and z.broker is built["zerodha"] and z.feed is built["upstox"]
