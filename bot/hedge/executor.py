"""Places / squares off the 2-leg option combo on every enabled broker."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List

from ..brokers.base import BrokerError, Instrument, round_tick
from ..data.candle import now_ist
from .broker_sync import LIVE_COMBO, book_exit, expected_by_key, finish_leg, is_fresh, remaining
from .scanner import HedgePair

log = logging.getLogger("executor")


@dataclass
class Fill:
    filled: int = 0
    avg: float = 0.0
    order_ids: List[str] = field(default_factory=list)
    msg: str = ""
    unknown: List[str] = field(default_factory=list)   # orders the broker never gave a final status for


CANCEL_WAIT = 5.0


class ComboExecutor:
    def __init__(self, brokers: Dict[str, object], bcfg, storage, notifier):
        self.brokers = brokers                  # name -> broker (real or paper)
        self.cfg = bcfg
        self.storage = storage
        self.notifier = notifier
        self.entry_names = None                 # brokers new trades go to (None = all); exits always use every broker

    # ------------------------------------------------------------------ order filling
    def _fill(self, broker, inst: Instrument, side: str, qty: int, exiting: bool = False) -> Fill:
        cfg = self.cfg
        order_type = cfg.get("order_type", "LIMIT")
        buffer = float(cfg.get("limit_buffer_pts", 2.0))
        timeout = float(cfg.get("leg_fill_timeout_sec", 10))
        retries = int(cfg.get("leg_retry_count", 3))
        if exiting:
            retries = max(retries * 3, 6)
        freeze = int(cfg.get("freeze_qty", 1755))
        if inst.freeze_qty:
            freeze = min(freeze, inst.freeze_qty)
        lot = max(inst.lot_size, 1)
        max_slice = max((freeze // lot) * lot, lot)
        product = cfg.get("product", "NRML")
        res = Fill()
        value = 0.0
        remaining = qty
        while remaining > 0:
            slice_left = min(remaining, max_slice)
            for attempt in range(retries + 1):
                if slice_left <= 0:
                    break
                price = 0.0
                if order_type == "LIMIT":
                    try:
                        ltp = broker.ltp([inst]).get(inst.key)
                    except BrokerError as e:
                        log.warning("ltp %s: %s", inst.symbol, e)
                        ltp = None
                    if not ltp:
                        res.msg = f"no LTP for {inst.symbol}"
                        time.sleep(1)
                        continue
                    step = buffer * (1 + attempt)  # widen on every retry
                    price = round_tick(ltp + step if side == "BUY" else max(ltp - step, 0.05))
                try:
                    oid = broker.place_order(inst, side, slice_left, order_type, price, product, tag="nexus-smc")
                except BrokerError as e:
                    res.msg = str(e)
                    log.error("%s place %s %s x%d failed: %s", broker.name, side, inst.symbol, slice_left, e)
                    time.sleep(1)
                    continue
                res.order_ids.append(oid)
                st = self._await(broker, oid, timeout)
                if st is None or st.status == "OPEN":
                    self._quiet(broker.cancel_order, oid)
                    st = self._await(broker, oid, CANCEL_WAIT)
                if st is None or st.status == "OPEN":      # result unknown: never re-send, it may still be live
                    res.unknown.append(oid)
                    res.msg = f"order {oid} status unknown at broker"
                    log.error("%s %s %s: %s", broker.name, side, inst.symbol, res.msg)
                    break
                if st.filled_qty:
                    value += st.filled_qty * st.avg_price
                    res.filled += st.filled_qty
                    slice_left -= st.filled_qty
                    remaining -= st.filled_qty
                if st.status == "REJECTED":
                    res.msg = st.message
                    log.error("%s %s %s rejected: %s", broker.name, side, inst.symbol, st.message)
            if slice_left > 0:
                break  # could not complete this slice
        res.avg = round(value / res.filled, 2) if res.filled else 0.0
        return res

    # ------------------------------------------------------------------ open
    def new_combo(self, pair: HedgePair, expiry, signal: dict) -> dict:
        d = pair.direction
        return {
            "id": now_ist().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4],
            "status": "OPENING", "direction": d, "side": "BUY" if d == 1 else "SELL",
            "mode": signal.get("mode", ""), "tid": signal.get("tid"), "tp1_hit": False,
            "strategy": signal.get("strategy") or "nexus",
            "trigger": signal.get("trigger"), "signal_time": signal.get("time"),
            "nifty_entry": signal.get("price"), "sl": signal.get("sl"), "target": signal.get("target"),
            "tp1": signal.get("tp1"), "rr": signal.get("rr"), "expiry": expiry.isoformat(),
            "buy": {"strike": pair.buy.strike, "type": pair.buy.opt_type, "scan_ltp": pair.buy.ltp},
            "sell": {"strike": pair.sell.strike, "type": pair.sell.opt_type, "scan_ltp": pair.sell.ltp},
            "scan_diff": pair.diff, "scan_net": pair.net,
            "candidates": pair.candidates, "ref_price": pair.ref_price, "legs": {},
            "opened_at": now_ist().isoformat(),
            **({"lots": int(signal["lots"])} if signal.get("lots") else {}),
        }

    def _open_on_broker(self, name: str, broker, combo: dict, expiry) -> dict:
        b, s = combo["buy"], combo["sell"]
        buy_inst = broker.option_instrument(expiry, b["strike"], b["type"])
        sell_inst = broker.option_instrument(expiry, s["strike"], s["type"])
        leg = {"status": "FAILED", "buy": {}, "sell": {}, "msg": ""}
        if not buy_inst or not sell_inst:
            leg["msg"] = "instrument not found on broker"
            return leg
        lots = int(combo.get("lots") or (self.cfg.get("lots") or {}).get(name.replace("paper-", ""), 1))
        qty = lots * buy_inst.lot_size
        leg["buy"] = {"symbol": buy_inst.symbol, "key": buy_inst.key, "lot_size": buy_inst.lot_size}
        leg["sell"] = {"symbol": sell_inst.symbol, "key": sell_inst.key, "lot_size": sell_inst.lot_size}

        if self.cfg.get("leg_order", "buy_first") == "simultaneous":
            out: Dict[str, Fill] = {}
            t1 = threading.Thread(target=lambda: out.__setitem__("b", self._fill(broker, buy_inst, "BUY", qty)))
            t2 = threading.Thread(target=lambda: out.__setitem__("s", self._fill(broker, sell_inst, "SELL", qty)))
            t1.start(); t2.start(); t1.join(); t2.join()
            fb, fs = out["b"], out["s"]
        else:
            fb = self._fill(broker, buy_inst, "BUY", qty)
            if fb.filled == 0 and not fb.unknown:
                leg["msg"] = f"buy leg failed: {fb.msg}"
                leg["buy"].update(qty=0, entry=0, orders=fb.order_ids)
                return leg
            # the hedge must be confirmed before anything is sold
            fs = Fill(msg=fb.msg) if fb.unknown else self._fill(broker, sell_inst, "SELL", fb.filled)

        leg["buy"].update(qty=fb.filled, entry=fb.avg, orders=fb.order_ids)
        leg["sell"].update(qty=fs.filled, entry=fs.avg, orders=fs.order_ids)
        leg["want_qty"] = qty
        self._add_pending(leg, "buy", "entry", fb)
        self._add_pending(leg, "sell", "entry", fs)
        if fs.filled < fb.filled:
            leg["msg"] += f" sell leg failed: {fs.msg};"
        elif fb.filled < fs.filled or fb.unknown:
            leg["msg"] += f" buy leg failed: {fb.msg};"
        return self._settle_entry(broker, leg)

    # ------------------------------------------------------------------ orders whose result is not known yet
    @staticmethod
    def _add_pending(leg: dict, side: str, kind: str, f: Fill):
        if f.unknown:
            leg["pending"] = leg.get("pending", []) + [{"id": o, "side": side, "kind": kind} for o in f.unknown]

    def _settle_entry(self, broker, leg: dict) -> dict:
        """Equal quantities on both sides -> OPEN; unwinds any excess. Waits while an order result is unknown."""
        b, s = leg["buy"], leg["sell"]
        for side, me, other, act in (("buy", b, s, "SELL"), ("sell", s, b, "BUY")):
            extra = me.get("qty", 0) - other.get("qty", 0)
            if leg.get("pending") or extra <= 0:
                continue
            inst = Instrument(me["key"], me["symbol"], None, None, "", me.get("lot_size", 1))
            ex = self._fill(broker, inst, act, extra, exiting=True)
            leg["msg"] += f" unwound {ex.filled} excess {side} qty;"
            leg["unwind_orders"] = leg.get("unwind_orders", []) + ex.order_ids
            me["qty"] -= ex.filled
            self._add_pending(leg, side, "unwind", ex)
        if leg.get("pending"):
            leg["status"] = "CHECK_BROKER"
        elif b.get("qty", 0) != s.get("qty", 0):
            leg["status"] = "CLOSE_FAILED"                 # something is still held: the exit is retried
            leg["msg"] += " unwind incomplete;"
        elif b.get("qty", 0) > 0:                          # signed: + = net credit received, - = net debit paid
            leg["net_entry"] = round(s["entry"] - b["entry"], 2)
            leg["net_entry_rs"] = round((s["entry"] - b["entry"]) * b["qty"], 2)
            leg["status"] = "OPEN" if b["qty"] == leg.get("want_qty", b["qty"]) else "OPEN_PARTIAL"
        else:
            leg["status"] = "FAILED"
        return leg

    def resolve_pending(self, name, broker, leg: dict) -> bool:
        """Ask the broker again about unknown orders. True when nothing is pending any more."""
        if not leg.get("pending"):
            return True
        left, was_entry = [], leg.get("status") == "CHECK_BROKER"
        for p in leg["pending"]:
            try:
                st = broker.order_status(p["id"])
            except Exception as e:  # noqa
                log.warning("%s order %s still unknown: %s", name, p["id"], e)
                st = None
            if st is None or st.status == "OPEN":
                self._quiet(broker.cancel_order, p["id"])
                left.append(p)
                continue
            d = leg[p["side"]]
            if p["kind"] == "unwind":
                d["qty"] -= st.filled_qty
            elif p["kind"] == "exit":
                book_exit(d, st.filled_qty, st.avg_price, [])
            elif st.filled_qty:
                q = d.get("qty", 0) or 0
                d["entry"] = round(((d.get("entry") or 0) * q + st.avg_price * st.filled_qty) / (q + st.filled_qty), 2)
                d["qty"] = q + st.filled_qty
        leg["pending"] = left
        if left:
            return False
        if was_entry:
            self._settle_entry(broker, leg)
        else:
            finish_leg(leg)
        return not leg["pending"]

    @staticmethod
    def _quiet(fn, *a):
        try:
            fn(*a)
        except Exception as e:  # noqa
            log.warning("cancel failed: %s", e)

    @staticmethod
    def _await(broker, oid: str, timeout: float):
        """Poll one order until final. A failed status call ('Order not found' right after placing, network) is
        retried, never raised. None = broker never answered."""
        st, t_end = None, time.time() + timeout
        while True:
            try:
                st = broker.order_status(oid)
                if st.status in ("COMPLETE", "REJECTED", "CANCELLED"):
                    return st
            except Exception as e:  # noqa
                log.warning("%s order %s status: %s", broker.name, oid, e)
            if time.time() >= t_end:
                return st
            time.sleep(0.5)

    def _open_thread(self, name, broker, combo, expiry, results):
        try:
            results[name] = self._open_on_broker(name, broker, combo, expiry)
        except Exception as e:  # noqa - a crash must never hide a trade
            log.exception("%s open failed", name)
            results[name] = {"status": "FAILED", "buy": {}, "sell": {}, "msg": f"error: {e} - CHECK BROKER POSITIONS"}

    def open_combo(self, pair: HedgePair, expiry, signal: dict) -> dict:
        combo = self.new_combo(pair, expiry, signal)
        results: Dict[str, dict] = {}
        threads = []
        for name, br in self.brokers.items():
            if self.entry_names is not None and name not in self.entry_names:
                continue
            t = threading.Thread(target=self._open_thread, args=(name, br, combo, expiry, results))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()
        combo["legs"] = results
        sts = [r["status"] for r in results.values()]
        combo["status"] = ("OPEN" if any(x.startswith("OPEN") for x in sts) else
                           next((x for x in ("CHECK_BROKER", "CLOSE_FAILED") if x in sts), "FAILED"))
        self.storage.upsert("combos", {"id": combo["id"]}, combo)
        return combo

    # ------------------------------------------------------------------ close
    def _held(self, name, broker, combo: dict):
        """Most the bot may still exit per instrument, from the broker's own positions (None = no check possible).
        Stops the bot from 'exiting' a leg that was already closed by hand, which would open a new position."""
        if is_fresh(combo):
            return None
        try:
            pos = broker.net_positions()
        except Exception as e:  # noqa - exits matter more than the check
            log.warning("%s positions unavailable: %s", name, e)
            return None
        if pos is None:
            return None
        net: Dict[str, int] = {}
        for p in pos:
            net[p["key"]] = net.get(p["key"], 0) + int(p["qty"])
        out = {}
        others = expected_by_key([c for c in self.storage.find("combos") if c.get("status") in LIVE_COMBO
                                  and c.get("id") != combo["id"]], name)
        for key, items in expected_by_key([combo], name).items():
            sign = 1 if items[0][0] > 0 else -1
            if any(q * sign < 0 for q, *_ in others.get(key, [])):
                continue                                    # bot also holds the opposite side in another combo
            out[key] = max(net.get(key, 0) * sign, 0)
        return out

    def _close_on_broker(self, name, broker, combo: dict, leg: dict) -> dict:
        if not self.resolve_pending(name, broker, leg):
            return leg                                      # an earlier order may still fill: do not send another
        if leg.get("status") not in ("OPEN", "OPEN_PARTIAL", "CLOSE_FAILED"):
            return leg
        held = self._held(name, broker, combo)
        leg["msg"] = (leg.get("msg") or "")[-300:]
        # 1) buy back the short leg first (never leave a naked short), 2) then sell the long leg
        for side, act in (("sell", "BUY"), ("buy", "SELL")):
            d = leg[side]
            rem = remaining(d)
            if held is not None and d.get("key") in held and held[d["key"]] < rem:
                leg["msg"] += f" broker holds only {held[d['key']]} of {rem} {side} qty;"
                rem = held[d["key"]]
            if rem <= 0:
                continue
            f = self._fill(broker, Instrument(d["key"], d["symbol"], None, None, "", d.get("lot_size", 1)), act, rem,
                           exiting=True)
            book_exit(d, f.filled, f.avg, f.order_ids)
            self._add_pending(leg, side, "exit", f)
            if side == "sell" and f.filled < rem:
                break                                       # short not fully bought back: keep its hedge
        if not finish_leg(leg):
            b, s = leg["buy"], leg["sell"]
            leg["status"] = "CLOSE_FAILED"
            leg["msg"] += (f" exit incomplete (short {s.get('exit_qty', 0)}/{s.get('qty')}, "
                           f"long {b.get('exit_qty', 0)}/{b.get('qty')})")
        return leg

    def _close_thread(self, name, broker, combo, leg):
        try:
            self._close_on_broker(name, broker, combo, leg)
        except Exception as e:  # noqa
            log.exception("%s close failed", name)
            leg["status"], leg["msg"] = "CLOSE_FAILED", f"error: {e}"

    def close_combo(self, combo: dict, reason: str) -> dict:
        threads = []
        for name, leg in combo["legs"].items():
            br = self.brokers.get(name)
            if br is None:
                continue
            t = threading.Thread(target=self._close_thread, args=(name, br, combo, leg))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()
        bad = [n for n, l in combo["legs"].items() if l.get("status") in ("CLOSE_FAILED", "CHECK_BROKER")]
        combo["status"] = "CLOSE_FAILED" if bad else "CLOSED"
        combo["exit_reason"] = reason
        combo["closed_at"] = now_ist().isoformat()
        combo["pnl"] = {n: l.get("pnl", 0) for n, l in combo["legs"].items()}
        self.storage.upsert("combos", {"id": combo["id"]}, combo)
        return combo

    # ------------------------------------------------------------------ partial exit (TP1 of Direction V5 / Six-Monthly)
    def reduce_short(self, combo: dict, lots: int, reason: str) -> dict:
        """Buy back `lots` of the SOLD leg on every broker; the hedge stays. Booked like a part exit."""
        for name, leg in combo["legs"].items():
            br = self.brokers.get(name)
            if br is None or leg.get("status") not in ("OPEN", "OPEN_PARTIAL") or leg.get("pending"):
                continue
            s = leg["sell"]
            qty = min(int(lots) * int(s.get("lot_size", 1) or 1), remaining(s))
            if qty <= 0:
                continue
            try:
                f = self._fill(br, Instrument(s["key"], s["symbol"], None, None, "", s.get("lot_size", 1)), "BUY", qty,
                               exiting=True)
            except Exception as e:  # noqa
                log.exception("%s partial exit failed", name)
                leg["msg"] = (leg.get("msg") or "") + f" partial exit error: {e};"
                continue
            book_exit(s, f.filled, f.avg, f.order_ids)
            self._add_pending(leg, "sell", "exit", f)
            leg["msg"] = (leg.get("msg") or "") + f" {reason}: bought back {f.filled}/{qty} sold qty;"
        combo.setdefault("partials", []).append({"at": now_ist().isoformat(), "lots": int(lots), "reason": reason})
        self.storage.upsert("combos", {"id": combo["id"]}, combo)
        return combo

    # ------------------------------------------------------------------ half exit of BOTH legs (TP1 of Nexus)
    @staticmethod
    def half_qty(leg: dict) -> int:
        """Half of the open lots in quantity, rounded down to whole lots. 0 = cannot be split (1 lot) / not open."""
        if leg.get("status") not in ("OPEN", "OPEN_PARTIAL") or leg.get("pending"):
            return 0
        lot = int(leg["sell"].get("lot_size", 1) or 1)
        return min(remaining(leg["sell"]), remaining(leg["buy"])) // lot // 2 * lot

    def _half_on_broker(self, name, broker, combo: dict, leg: dict):
        qty = self.half_qty(leg)
        if qty <= 0:
            return
        held = self._held(name, broker, combo) or {}
        for side in ("sell", "buy"):
            if held.get(leg[side]["key"], remaining(leg[side])) < remaining(leg[side]):
                leg["msg"] = (leg.get("msg") or "")[-300:] + " TP1 half not booked: broker holds less than expected;"
                return
        s, b = leg["sell"], leg["buy"]
        f = self._fill(broker, Instrument(s["key"], s["symbol"], None, None, "", s.get("lot_size", 1)), "BUY", qty)
        book_exit(s, f.filled, f.avg, f.order_ids)
        self._add_pending(leg, "sell", "exit", f)
        # the hedge is reduced only by what was really bought back: the short is never left without its hedge
        sold = Fill()
        if f.filled > 0:
            sold = self._fill(broker, Instrument(b["key"], b["symbol"], None, None, "", b.get("lot_size", 1)), "SELL",
                              f.filled)
            book_exit(b, sold.filled, sold.avg, sold.order_ids)
            self._add_pending(leg, "buy", "exit", sold)
        leg["half"] = {"want": qty, "sell": f.filled, "sell_px": f.avg, "buy": sold.filled, "buy_px": sold.avg}
        leg["msg"] = (leg.get("msg") or "")[-300:] + f" TP1: booked {f.filled}/{qty} sold qty, {sold.filled}/{qty} hedge qty;"

    def _half_thread(self, name, broker, combo, leg):
        try:
            self._half_on_broker(name, broker, combo, leg)
        except Exception as e:  # noqa - the rest stays managed by the normal SL / target exit
            log.exception("%s half exit failed", name)
            leg["msg"] = (leg.get("msg") or "")[-300:] + f" TP1 half exit error: {e};"

    def reduce_half(self, combo: dict, reason: str) -> dict:
        """Exit half of the lots on both legs at every broker (short first). Tried once per trade."""
        combo.setdefault("partials", []).append({"at": now_ist().isoformat(), "reason": reason, "legs": "both"})
        self.storage.upsert("combos", {"id": combo["id"]}, combo)     # saved first: a restart must not book twice
        threads = []
        for name, leg in combo["legs"].items():
            if self.brokers.get(name) is None:
                continue
            t = threading.Thread(target=self._half_thread, args=(name, self.brokers[name], combo, leg))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()
        self.storage.upsert("combos", {"id": combo["id"]}, combo)
        return combo

    # ------------------------------------------------------------------ live P&L (for rupee SL/target)
    def combo_mtm(self, combo: dict, data_broker, prices: Dict[str, float] = None) -> Dict[str, float]:
        """prices: optional {instrument key: LTP} already fetched (low_api_mode) - used when it has both legs."""
        out = {}
        for name, leg in combo["legs"].items():
            if not leg.get("status", "").startswith("OPEN"):
                continue
            br = self.brokers.get(name)
            b, s = leg["buy"], leg["sell"]
            insts = [Instrument(b["key"], b["symbol"], None, None, ""), Instrument(s["key"], s["symbol"], None, None, "")]
            px = prices if prices and b["key"] in prices and s["key"] in prices else br.ltp(insts)
            if b["key"] in px and s["key"] in px:
                # a part already exited (e.g. one leg closed by hand) counts at its exit price
                bx, sx = b.get("exit_qty", 0), s.get("exit_qty", 0)
                out[name] = ((px[b["key"]] - b["entry"]) * (b["qty"] - bx) + (b.get("exit", 0) - b["entry"]) * bx
                             + (s["entry"] - px[s["key"]]) * (s["qty"] - sx) + (s["entry"] - s.get("exit", 0)) * sx)
        return out
