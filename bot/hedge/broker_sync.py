"""Keeps stored combos in step with the broker account: manual exits made in the broker app are booked on the combo.

Never places orders, except the unwind that follows a late order result (ComboExecutor.resolve_pending).
A leg counts as exited outside the bot when the broker holds less than the bot expects AND either an order the bot did
not place explains it (two checks in a row, or at once just before the bot itself exits), or the shortfall lasted
NO_ORDER_CHECKS checks (e.g. closed on an earlier day: the exit price is then an estimate).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Dict, List

from ..brokers.base import Instrument
from ..data.candle import now_ist

log = logging.getLogger("broker_sync")
LIVE_COMBO = ("OPEN", "CLOSE_FAILED", "CHECK_BROKER")
LIVE_LEG = ("OPEN", "OPEN_PARTIAL", "CLOSE_FAILED")
SETTLE_SEC = 30            # broker position lists may lag behind a fresh fill
NO_ORDER_CHECKS = 12


def strategy_of(c: dict) -> str:
    """Which strategy opened a combo. Combos from before multi-strategy support belong to Nexus."""
    return c.get("strategy") or "nexus"


def remaining(side_leg: dict) -> int:
    return int(side_leg.get("qty", 0) or 0) - int(side_leg.get("exit_qty", 0) or 0)


def is_fresh(combo: dict) -> bool:
    try:
        return now_ist() - datetime.fromisoformat(combo["opened_at"]) < timedelta(seconds=SETTLE_SEC)
    except Exception:  # noqa
        return False


def book_exit(side_leg: dict, qty: int, avg: float, order_ids: List[str]) -> None:
    done = side_leg.get("exit_qty", 0)
    value = side_leg.get("exit", 0.0) * done + avg * qty
    done += qty
    side_leg["exit_qty"] = done
    side_leg["exit"] = round(value / done, 2) if done else 0.0
    side_leg["exit_orders"] = side_leg.get("exit_orders", []) + list(order_ids)


def finish_leg(leg: dict) -> bool:
    """Mark the leg CLOSED with its P&L once nothing is left on either side."""
    b, s = leg["buy"], leg["sell"]
    if leg.get("pending") or remaining(b) > 0 or remaining(s) > 0:
        return False
    leg["status"] = "CLOSED"
    leg["pnl"] = round((b.get("exit", 0) - b.get("entry", 0)) * b.get("qty", 0)
                       + (s.get("entry", 0) - s.get("exit", 0)) * s.get("qty", 0), 2)
    return True


def expected_by_key(combos: List[dict], name: str) -> Dict[str, List[tuple]]:
    """key -> [(signed remaining qty, combo, leg, 'buy'|'sell')] for every live leg on one broker."""
    out: Dict[str, List[tuple]] = {}
    for c in combos:
        leg = (c.get("legs") or {}).get(name) or {}
        if leg.get("status") not in LIVE_LEG:
            continue
        for side, sign in (("buy", 1), ("sell", -1)):
            rem = remaining(leg.get(side) or {})
            if rem > 0 and leg[side].get("key"):
                out.setdefault(leg[side]["key"], []).append((sign * rem, c, leg, side))
    return out


def known_order_ids(combos: List[dict]) -> set:
    ids = set()
    for c in combos:
        for leg in (c.get("legs") or {}).values():
            ids.update(leg.get("unwind_orders") or [])
            ids.update(p["id"] for p in leg.get("pending") or [])
            for side in ("buy", "sell"):
                d = leg.get(side) or {}
                ids.update(d.get("orders") or [])
                ids.update(d.get("exit_orders") or [])
    return ids


class BrokerSync:
    def __init__(self, executor, storage, notifier, owner: str = "nexus"):
        self.ex, self.storage, self.notify = executor, storage, notifier
        self.owner = owner          # strategy whose combos this process manages (each strategy runs its own process)
        self.miss: Dict[tuple, int] = {}

    def mine(self, c: dict) -> bool:
        return strategy_of(c) == self.owner

    def run(self, force: bool = False) -> None:
        all_c = self.storage.find("combos")
        combos = [c for c in all_c if c.get("status") in LIVE_COMBO]
        manual = {i for c in all_c for i in c.get("manual_orders") or []}
        snap = {}
        for name, br in self.ex.brokers.items():
            self._resolve_pending(name, br, [c for c in combos if self.mine(c)])
            known = known_order_ids(all_c)
            try:
                pos = br.net_positions()
                if pos is None:
                    continue                                        # paper / not supported
                orders = br.order_book()
            except Exception as e:  # noqa - never act on a failed read
                snap[name] = {"error": str(e)[:200]}
                continue
            snap[name] = {"positions": [p for p in pos if p["qty"] or p.get("pnl")],
                          "orders": [{**o, "by": "Bot" if (o["id"] in known and o["id"] not in manual)
                                      or o.get("tag") == "nexus-smc" else "Manual"} for o in orders]}
            self._reconcile(name, br, combos, pos, orders, known, force)
        if snap:
            self.storage.upsert("broker_sync", {"id": "live"}, {"id": "live", "at": now_ist().isoformat(), "brokers": snap})

    # ------------------------------------------------------------------ orders whose result was not known yet
    def _resolve_pending(self, name, br, combos):
        for c in combos:
            leg = (c.get("legs") or {}).get(name) or {}
            before = leg.get("pending")
            if not before:
                continue
            self.ex.resolve_pending(name, br, leg)
            if leg["pending"] == before:
                continue
            self._save(c)
            self.notify.send(f"ℹ [{c.get('tid') or c['id']}] {name}: order status is now known - leg {leg['status']}. "
                             f"{(leg.get('msg') or '').strip()}")

    # ------------------------------------------------------------------ manual exits
    def _reconcile(self, name, br, combos, pos, orders, known, force):
        net: Dict[str, int] = {}
        for p in pos:
            net[p["key"]] = net.get(p["key"], 0) + int(p["qty"])
        touched, still = {}, set()
        for key, items in expected_by_key(combos, name).items():
            if len({q > 0 for q, *_ in items}) > 1 or any(x[2].get("pending") for x in items):
                continue                                            # bot itself long and short here: cannot attribute
            if any(is_fresh(x[1]) for x in items):
                continue
            if any(not self.mine(x[1]) for x in items):
                continue                                            # another strategy's leg (or shared key): not ours
            sign = 1 if items[0][0] > 0 else -1
            want = sum(abs(q) for q, *_ in items)
            missing = want - min(max(net.get(key, 0) * sign, 0), want)
            if missing <= 0:
                continue
            mk = (name, key)
            still.add(mk)
            self.miss[mk] = n = self.miss.get(mk, 0) + (0 if force else 1)
            opened = min(str(x[1].get("opened_at", "")) for x in items)[:19]
            pool = [o for o in orders if o["key"] == key and o["filled"] > 0 and o["id"] not in known
                    and o["side"] == ("SELL" if sign > 0 else "BUY") and str(o["time"]).replace(" ", "T")[:19] >= opened]
            found = sum(o["filled"] for o in pool)
            if found >= missing:
                if not force and n < 2:
                    continue
                price, ids, est = sum(o["filled"] * o["avg"] for o in pool) / found, [o["id"] for o in pool], False
            elif n >= NO_ORDER_CHECKS:
                try:
                    price = br.ltp([Instrument(key, items[0][2][items[0][3]].get("symbol", ""), None, None, "")]).get(key)
                except Exception:  # noqa
                    price = None
                ids, est = [], True
            else:
                continue
            still.discard(mk)
            for q, c, leg, side in sorted(items, key=lambda x: str(x[1].get("opened_at"))):
                take = min(abs(q), missing)
                if take <= 0:
                    break
                missing -= take
                px = price if price is not None else leg[side].get("entry", 0.0)
                book_exit(leg[side], take, px, ids)
                c["manual_exit"] = True
                c["manual_orders"] = c.get("manual_orders", []) + ids
                leg["msg"] = ((leg.get("msg") or "") + f" {side} leg {take} qty exited manually @ {px:.2f}"
                              + (" (price estimated)" if est else "") + ";").strip()
                touched.setdefault(c["id"], (c, leg, []))[2].append((side, take, px, est))
        for mk in [k for k in self.miss if k[0] == name and k not in still]:
            self.miss.pop(mk)
        for c, leg, what in touched.values():
            finish_leg(leg)
            self._save(c)
            self._alert(name, c, leg, what)

    def _alert(self, name, c, leg, what):
        lines = [f"✋ MANUAL EXIT seen at {name}  [{c.get('tid') or c['id']}]"]
        for side, qty, px, est in what:
            lines.append(f"  {side.upper()} leg {leg[side].get('symbol', '')} x{qty} exited @ {px:.2f}"
                         + (" (estimated - no order found)" if est else ""))
        if leg["status"] == "CLOSED":
            lines.append(f"Both legs closed. P&L Rs {leg['pnl']:,.0f}")
        elif remaining(leg["sell"]) > remaining(leg["buy"]):
            lines.append("🚨 SHORT LEG IS NOW WITHOUT ITS HEDGE - margin and loss risk. Check the broker app now.")
        else:
            lines.append("The rest is still open; the bot keeps managing it.")
        self.notify.send("\n".join(lines))

    def _save(self, c):
        legs = c.get("legs") or {}
        st = [x.get("status") for x in legs.values()]
        if any(x in ("OPEN", "OPEN_PARTIAL") for x in st):
            if c["status"] == "CHECK_BROKER":
                c["status"] = "OPEN"
        elif "CHECK_BROKER" in st or "CLOSE_FAILED" in st:
            if "CHECK_BROKER" not in st:
                c["status"] = "CLOSE_FAILED"
        elif "CLOSED" in st:
            c.update(status="CLOSED", closed_at=now_ist().isoformat(),
                     exit_reason=c.get("exit_reason") or ("MANUAL_EXIT" if c.get("manual_exit") else "UNWOUND"),
                     pnl={n: x.get("pnl", 0) for n, x in legs.items()})
        else:
            c["status"] = "FAILED"
        self.storage.upsert("combos", {"id": c["id"]}, c)
