"""A broker used only to place orders: every price comes from the data-feed broker (e.g. Upstox feed, Zerodha orders,
so Zerodha needs no market-data subscription). Orders, order status and positions go to the order broker as before."""
from __future__ import annotations

from typing import Dict, List

from .base import Broker, Instrument


class FeedPriced:
    def __init__(self, broker: Broker, feed: Broker):
        self.broker, self.feed = broker, feed
        self.name = broker.name

    def __getattr__(self, item):                 # everything except prices is the order broker itself
        return getattr(self.broker, item)

    def ltp(self, insts: List[Instrument]) -> Dict[str, float]:
        """Prices keyed by the order broker's codes. A contract is matched by expiry, strike and CE/PE; one that
        cannot be matched gets no price, so no limit order is sent for it."""
        contract = {i.key: k for k, i in self.broker.options.items()}
        twins = {}
        for i in insts:
            twin = self.feed.option_instrument(*contract[i.key]) if i.key in contract else None
            if twin:
                twins[i.key] = twin
        if not twins:
            return {}
        prices = self.feed.ltp(list(twins.values()))
        return {key: prices[t.key] for key, t in twins.items() if t.key in prices}
