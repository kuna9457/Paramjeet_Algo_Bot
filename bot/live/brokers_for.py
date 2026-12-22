"""Which brokers each strategy trades on."""
from __future__ import annotations

from typing import List, Tuple

from ..hedge.broker_sync import LIVE_COMBO, strategy_of

KNOWN = ("upstox", "zerodha")


def chosen(brokers_cfg, strategy: str) -> List[str]:
    """Brokers new trades of this strategy go to: its own list, or every enabled broker when the list is empty."""
    own = list(brokers_cfg.get(f"{strategy}_brokers") or [])
    return own or list(brokers_cfg.get("enabled") or [])


def needed(brokers_cfg, storage, strategy: str, mode: str) -> Tuple[List[str], List[str]]:
    """(brokers for new trades, brokers to connect). A broker that still holds an open trade of this strategy stays
    connected after it is un-ticked, so that trade can still be exited there."""
    entry = chosen(brokers_cfg, strategy)
    held = []
    for c in storage.find("combos"):
        if c.get("status") not in LIVE_COMBO or strategy_of(c) != strategy:
            continue
        for name in (c.get("legs") or {}):
            paper = name.startswith("paper-")
            base = name.replace("paper-", "")
            if paper == (mode != "live") and base in KNOWN and base not in entry + held:
                held.append(base)
    return entry, entry + held
