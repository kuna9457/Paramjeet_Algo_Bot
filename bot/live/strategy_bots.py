"""Live / paper loops of the extra strategies (each runs as its own process, next to the Nexus bot):

  v5   Nifty Direction V5      - NIFTY index 30m candles; entries / exits at candle close (as the Pine script). TP1 is
                                 booked on the live price (half of both legs) and the rest then has a live SL at entry
  sixm Six-Monthly 150M sell   - one option's own 150m candles; stop entry, TP1, SL and break-even checked on the
                                 option price every `poll_sec` (the Pine orders work inside the candle)

Both trade a two-leg combo through the same ComboExecutor as Nexus (sold option + bought hedge), tagged with
`strategy` so every process only ever touches its own combos. Upstox calls are kept low: candles are fetched only
when a candle has closed, prices only while an order or a position is live.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from ..brokers.base import BrokerError, Instrument, OptionQuote
from ..brokers.feed_priced import FeedPriced
from ..brokers.paper import PaperBroker
from ..config import ROOT, Settings
from ..data.candle import bucket_bounds, closed_only, now_ist, resample, session_close_dt, session_open_dt, to_ist
from ..hedge.broker_sync import LIVE_COMBO, BrokerSync, strategy_of
from ..hedge.executor import ComboExecutor
from ..hedge.expiry import monthly_expiries
from ..hedge.scanner import HedgePair
from ..services import messages as M
from ..services.notifier import Notifier
from ..services.storage import Storage
from ..strategies import direction_v5 as V5
from ..strategies.sixm150 import DEFAULTS as SIXM_DEFAULTS, SixMonthEngine
from . import brokers_for
from .runner import KILL_FILE, build_broker


def six_monthly_target(today: date):
    """Pine activeExpStr: Jan-May -> June, Jun-Nov -> December, December -> next June (year, month)."""
    if today.month < 6:
        return today.year, 6
    if today.month < 12:
        return today.year, 12
    return today.year + 1, 6


def snap_strike(listed, target: float, direction: int) -> float:
    """target if listed; else the nearest listed strike on the given side (+1 above, -1 below); else the nearest."""
    if not listed or target in listed:
        return float(target)
    side = [s for s in listed if (s - target) * direction > 0]
    pool = side or listed
    return float(min(pool, key=lambda s: abs(s - target)))


def itm_round_strike(spot: float, opt_type: str, step: int = 1000) -> int:
    """Pine round-figure ITM strike: CE = floor(spot/step)*step, PE = ceil(spot/step)*step."""
    import math
    return int((math.ceil if opt_type == "PE" else math.floor)(spot / step) * step)

LABELS = {"v5": "Nifty Direction V5", "sixm": "Six-Monthly 150M Sell"}
SHORT = {"v5": "V5", "sixm": "6M"}


class StrategyBot:
    key = ""

    def __init__(self, settings: Settings, storage: Storage, notifier: Notifier, mode: str):
        self.S, self.storage, self.notifier, self.mode = settings, storage, notifier, mode
        self.log = logging.getLogger(self.key)
        self.data = None
        self.exec_brokers: Dict[str, object] = {}
        self.executor: Optional[ComboExecutor] = None
        self.prepared_day = None
        self.running = True
        self.state, self.state_msg = "STARTING", ""
        self.started_at = now_ist().isoformat()
        self.last_hb = 0.0
        self.last_mtm = 0.0
        self.mtm: Dict[str, dict] = {}
        self.last_bar_time: Optional[datetime] = None
        self.last_candle_at: Optional[datetime] = None
        self.ltp: Optional[float] = None
        self.ltp_at: Optional[datetime] = None
        self.data_err = ""
        self.summary_day = None
        self._sync = None
        self._last_sync = 0.0
        self.stop_file = ROOT / f"STOP_{self.key}"

    # ------------------------------------------------------------------ small helpers
    def notify(self, text: str):
        self.notifier.send(f"[{SHORT[self.key]}] {text}")

    def cfg(self) -> dict:
        raise NotImplementedError

    def tf(self) -> int:
        return int(self.cfg()["timeframe"])

    def my_open(self) -> List[dict]:
        return [c for c in self.storage.find("combos") if c.get("status") in LIVE_COMBO and strategy_of(c) == self.key]

    def kill_active(self) -> bool:
        return bool(self.S.safety.get("kill_switch")) or KILL_FILE.exists()

    def stop_requested(self) -> bool:
        return self.stop_file.exists()

    def record(self, event_kind: str, **doc):
        """Strategy event log (own collection, so the Nexus signal views are not mixed up)."""
        try:
            self.storage.insert("strategy_events", {"strategy": self.key, "mode": self.mode,
                                                    "logged_at": now_ist().isoformat(), **doc, "kind": event_kind})
        except Exception:  # noqa
            self.log.exception("could not store strategy event")

    # ------------------------------------------------------------------ brokers
    def connect(self):
        entry, names = brokers_for.needed(self.S.brokers, self.storage, self.key, self.mode)
        ds = self.S.brokers.data_source
        built = {}
        for n in (set(names + [ds]) if self.mode == "live" else {ds}):
            b = build_broker(n, self.storage)
            b.connect()
            b.load_instruments()
            built[n] = b
        self.data = built[ds]
        self.exec_brokers = ({n: built[n] if n == ds else FeedPriced(built[n], built[ds]) for n in names} if self.mode == "live"
                             else {f"paper-{n}": PaperBroker(self.data, n) for n in names})
        self.executor = ComboExecutor(self.exec_brokers, self.S.brokers, self.storage, self.notifier)
        self.executor.entry_names = [n if self.mode == "live" else f"paper-{n}" for n in entry]
        self.log.info("%s connected | data %s | execution %s | mode %s", LABELS[self.key], ds, list(self.exec_brokers),
                      self.mode)

    def sync_broker(self, force: bool = False):
        if self.mode != "live" or self.executor is None:
            return
        if not force and time.time() - self._last_sync < 15:
            return
        self._last_sync = time.time()
        if self._sync is None:
            self._sync = BrokerSync(self.executor, self.storage, self.notifier, owner=self.key)
        self._sync.ex = self.executor
        try:
            self._sync.run(force)
        except Exception:  # noqa
            self.log.exception("broker sync failed")

    def open_combo(self, direction: int, expiry: date, opt_type: str, sell_strike: float, buy_strike: float,
                   lots: int, signal: dict) -> dict:
        sell_i = self.data.option_instrument(expiry, float(sell_strike), opt_type)
        buy_i = self.data.option_instrument(expiry, float(buy_strike), opt_type)
        if not sell_i or not buy_i:
            missing = [f"{int(k)} {opt_type}" for k, i in ((sell_strike, sell_i), (buy_strike, buy_i)) if not i]
            raise BrokerError(f"option not listed for {expiry}: {', '.join(missing)}")
        px = self.data.ltp([sell_i, buy_i])
        q = lambda i: OptionQuote(i.strike, opt_type, float(px.get(i.key) or 0), i)   # noqa: E731
        pair = HedgePair(direction, q(buy_i), q(sell_i), signal.get("price") or 0.0, 0.0, 1)
        combo = self.executor.open_combo(pair, expiry, {**signal, "mode": self.mode, "strategy": self.key, "lots": lots})
        legs = "; ".join(f"{n}: {l.get('status')} {l.get('msg', '').strip()}" for n, l in combo["legs"].items())
        self.notify(f"{'✅' if combo['status'] == 'OPEN' else '❌'} [{combo.get('tid')}] SELL {int(sell_strike)} {opt_type} + "
                    f"BUY {int(buy_strike)} {opt_type} (hedge) | expiry {expiry} | {lots} lots | {combo['status']}\n{legs}")
        return combo

    def close(self, c: dict, reason: str):
        self.sync_broker(force=True)
        c = self.storage.find_one("combos", {"id": c["id"]}) or c
        if c.get("status") not in LIVE_COMBO:
            return
        c = self.executor.close_combo(c, reason)
        self.notify(f"🔚 [{c.get('tid') or c['id']}] closed ({reason}) | {c['status']} | "
                    f"P&L ₹{sum((c.get('pnl') or {}).values()):,.0f}")

    def reduce(self, c: dict, lots: int, reason: str):
        c = self.storage.find_one("combos", {"id": c["id"]}) or c
        if c.get("status") not in LIVE_COMBO or c.get("partials"):
            return
        c = self.executor.reduce_short(c, lots, reason)
        self.storage.upsert("combos", {"id": c["id"]}, {"tp1_hit": True, "tp1_at": now_ist().isoformat()})
        self.notify(f"🎯 [{c.get('tid') or c['id']}] {reason}: bought back {lots} lot(s) of the sold option; hedge kept")

    def expiry_day_exit(self):
        n = now_ist()
        t = self.S.hedge.get("expiry_exit_time", "15:15")
        for c in self.my_open():
            if c.get("expiry") == n.date().isoformat() and n.strftime("%H:%M") >= t:
                self.close(c, "EXPIRY_EOD")

    def retry_failed_exits(self):
        if time.time() - getattr(self, "_last_retry", 0) < 30:
            return
        self._last_retry = time.time()
        for c in self.my_open():
            if c.get("status") == "CLOSE_FAILED":
                self.close(c, c.get("exit_reason") or "RETRY")

    # ------------------------------------------------------------------ candles
    def history(self, inst: Instrument, days: int):
        n = now_ist()
        m1 = self.data.candles_1m(inst, session_open_dt(n - timedelta(days=days)), n)
        return closed_only(resample(m1, self.tf()), self.tf(), n)

    def new_closed_bars(self, inst: Instrument) -> list:
        """Closed candles not processed yet. Fetches only when a candle has closed (never every loop)."""
        n = now_ist()
        start, end = bucket_bounds(n - timedelta(seconds=1), self.tf())
        due = end if end <= n else start                       # end of the newest candle that has closed
        if due <= session_open_dt(n) or getattr(self, "_done_due", None) == due:
            return []                                          # no candle closed today yet / this one already handled
        if self.last_bar_time is not None and bucket_bounds(self.last_bar_time, self.tf())[1] >= due:
            self._done_due = due
            return []
        if time.time() - getattr(self, "_last_fetch", 0) < 5:
            return []
        self._last_fetch = time.time()
        try:
            m1 = self.data.candles_1m_today(inst)
        except BrokerError as e:
            self.data_err = f"candle fetch failed: {e}"
            self.log.warning(self.data_err)
            return []
        self.data_err = ""
        if m1:
            self.last_candle_at = max(c.time for c in m1)
        have = {c.time for c in m1}
        m1 = [c for c in m1 if c.time + timedelta(minutes=1) <= n]
        out = []
        for b in resample(m1, self.tf()):
            if self.last_bar_time and b.time <= self.last_bar_time:
                continue
            s, e = bucket_bounds(b.time, self.tf())
            if e > n:
                break
            if e - timedelta(minutes=1) not in have and n < e + timedelta(seconds=90):
                break                                          # last minute of the candle not published yet
            out.append(b)
        if (out and bucket_bounds(out[-1].time, self.tf())[1] >= due) or n > due + timedelta(seconds=120):
            self._done_due = due                               # done (or no trade at all in that candle: none on TV either)
        return out

    # ------------------------------------------------------------------ status for the dashboard
    def heartbeat(self, force: bool = False):
        if not force and time.time() - self.last_hb < 5:
            return
        self.last_hb = time.time()
        try:
            opened = self.my_open()
            if opened and self.state == "RUNNING" and time.time() - self.last_mtm > 30 and self.executor:
                self.last_mtm = time.time()
                self.mtm = {}
                for c in opened:
                    try:
                        self.mtm[c["id"]] = self.executor.combo_mtm(c, self.data)
                    except Exception as e:  # noqa
                        self.log.debug("mtm failed: %s", e)
            elif not opened:
                self.mtm = {}
            self.storage.upsert("status", {"id": f"bot_{self.key}"}, {
                "id": f"bot_{self.key}", "strategy": self.key, "label": LABELS[self.key], "pid": os.getpid(),
                "mode": self.mode, "state": self.state, "msg": self.state_msg, "started_at": self.started_at,
                "updated_at": now_ist().isoformat(), "tf": self.tf(), "data_err": self.data_err,
                "last_bar": self.last_bar_time.isoformat() if self.last_bar_time else None,
                "last_candle_at": self.last_candle_at.isoformat() if self.last_candle_at else None,
                "ltp": self.ltp, "ltp_at": self.ltp_at.isoformat() if self.ltp_at else None,
                "brokers": list(self.exec_brokers), "mtm": self.mtm, **self.status_extra()})
        except Exception as ex:  # noqa
            self.log.warning("heartbeat failed: %s", ex)

    def status_extra(self) -> dict:
        return {}

    # ------------------------------------------------------------------ main loop
    def prepare(self) -> bool:
        while True:
            try:
                self.connect()
                break
            except Exception as e:  # noqa
                self.state, self.state_msg = "WAITING_LOGIN", str(e)
                self.heartbeat(force=True)
                self.notify(f"🔑 Broker login needed / failed: {e}. Retrying in 60s")
                for _ in range(60):
                    if self.stop_requested():
                        return False
                    time.sleep(1)
        self.warmup()
        self.prepared_day = now_ist().date()
        self.state, self.state_msg = "RUNNING", ""
        return True

    def warmup(self):
        raise NotImplementedError

    def step(self, n: datetime):
        raise NotImplementedError

    def summary(self) -> str:
        return ""

    def run(self):
        self.stop_file.unlink(missing_ok=True)
        self.heartbeat(force=True)
        try:
            ok = self.prepare()
        except Exception as e:  # noqa - a start-up failure must reach the log and Telegram, not only stderr
            self.log.exception("start-up failed")
            self.notify(f"❌ {LABELS[self.key]} could not start: {e}")
            return self._stopped(f"start-up failed: {e}")
        if not ok:
            return self._stopped("stopped while waiting for login")
        while self.running:
            try:
                n = now_ist()
                if self.stop_requested():
                    self._stopped("stop requested from dashboard (positions left as they are)")
                    break
                if n.date() != self.prepared_day and n.hour >= 8 and n.weekday() < 5:
                    if not self.prepare():
                        self._stopped("stopped while waiting for login")
                        break
                if self.kill_active():
                    for c in self.my_open():
                        self.close(c, "KILL_SWITCH")
                    self.notify("⛔ Kill switch: combos closed, bot stopped")
                    self._stopped("kill switch", state="KILLED")
                    break
                market = n.weekday() < 5 and session_open_dt(n) <= n <= session_close_dt(n) + timedelta(minutes=2)
                self.state = "RUNNING" if market else "MARKET_CLOSED"
                self.heartbeat()
                if market:
                    self.sync_broker()
                    self.retry_failed_exits()
                    self.expiry_day_exit()
                    self.step(n)
                elif (n > session_close_dt(n) + timedelta(minutes=5) and self.summary_day != n.date()
                      and n.weekday() < 5):
                    self.summary_day = n.date()
                    txt = self.summary()
                    if txt:
                        self.notify(txt)
                time.sleep(1 if market else 5)
            except KeyboardInterrupt:
                self._stopped("stopped by user (Ctrl+C)")
                break
            except Exception as e:  # noqa
                self.log.exception("loop error")
                self.notify(f"⚠ Bot error: {e}")
                time.sleep(5)

    def _stopped(self, msg: str, state: str = "STOPPED"):
        self.stop_file.unlink(missing_ok=True)
        self.log.info("Bot stopped: %s", msg)
        self.state, self.state_msg = state, msg
        self.heartbeat(force=True)


def tid_of(prefix: str, direction: int, t: str) -> str:
    try:
        d = to_ist(datetime.fromisoformat(str(t)))
        return f"{prefix}-{'B' if direction == 1 else 'S'}{d:%d%m-%H%M}"
    except ValueError:
        return f"{prefix}-{'B' if direction == 1 else 'S'}"


# =====================================================================================================================
class V5Bot(StrategyBot):
    """Nifty Direction V5: signals and exits at the close of the 30m NIFTY candle (like the Pine script), except TP1:
    on the live touch half of both legs is booked and the SL of the rest moves to entry, checked on the live price."""
    key = "v5"
    LIVE_SEC = 3                    # NIFTY price check while a trade is open

    def cfg(self) -> dict:
        return V5.cfg_of(self.S.v5)

    def warmup(self):
        self.inst = self.data.signal_instrument("NIFTY_SPOT")
        self.engine = V5.DirectionV5Engine(self.cfg())
        bars = self.history(self.inst, int(self.S.v5.get("warmup_days", 90) or 90))
        for b in bars:
            self.engine.on_bar(b)
        self.last_bar_time = bars[-1].time if bars else None
        p = self.engine.position()
        self.log.info("Warm-up %d bars, last %s, position %s", len(bars), self.last_bar_time, p)
        self.notify(f"{LABELS[self.key]} bot started ({self.mode}) · {self.tf()}m · warm-up {len(bars)} bars\n"
                    f"Strategy position: {'BULL (sell PE)' if p['dir'] == 1 else 'BEAR (sell CE)' if p['dir'] == -1 else 'flat'}"
                    f" | stats {self.engine.stats()}")
        # restart sync: never leave a combo open that the strategy no longer holds
        for c in self.my_open():
            if p["dir"] == 0 or c.get("direction") != p["dir"]:
                self.notify(f"Restart sync: strategy is flat / opposite -> closing [{c.get('tid')}]")
                self.close(c, "RESTART_SYNC")
        # a TP1 reached while the bot was down is booked by live_check once the market is open

    def live_check(self, n: datetime):
        """Live NIFTY price: TP1 -> half of both legs + SL to entry; afterwards the break-even stop of the rest."""
        opened = [c for c in self.my_open() if c["status"] == "OPEN"]
        if (not opened or not session_open_dt(n) <= n < session_close_dt(n)
                or time.time() < getattr(self, "_next_live", 0)):
            return
        self._next_live = time.time() + self.LIVE_SEC
        try:
            ltp = self.data.ltp([self.inst]).get(self.inst.key)
        except BrokerError as e:
            self._next_live = time.time() + 15
            self.log.warning("live price failed: %s", e)
            return
        if not ltp:
            return
        self.ltp, self.ltp_at = ltp, now_ist()
        e = self.engine
        for c in opened:
            d, be = c["direction"], c.get("be_sl")
            if be is not None:
                if (ltp - be) * d <= 0:
                    self.notify(f"[{c.get('tid') or c['id']}] NIFTY {ltp:.2f} hit SL {be:.2f} (entry)")
                    self.close(c, "COST")
            elif d == e.pos_side and (e.tp1_hit or (ltp - e.active_tp) * d >= 0):
                self.book_tp1(c)

    def book_tp1(self, c: dict):
        """Once per trade: exit half the lots of both legs, then SL to entry. The strategy engine is not touched."""
        if not session_open_dt(now_ist()) <= now_ist() < session_close_dt(now_ist()):
            return                                                 # no orders after hours: live_check does it next session
        self.sync_broker(force=True)                               # a leg already exited by hand is not exited again
        c = self.storage.find_one("combos", {"id": c["id"]}) or c
        if c.get("status") != "OPEN" or c.get("be_sl") is not None:
            return
        e, tid = self.engine, c.get("tid") or c["id"]
        if not c.get("partials") and any(self.executor.half_qty(x) for x in c["legs"].values()):
            c = self.executor.reduce_half(c, "TP1")
            self.notify(M.half_booked_msg(tid, c, c.get("tp1")))
        old_sl, entry = c.get("sl"), e.entry_px if e.entry_px is not None else c["nifty_entry"]
        self.storage.upsert("combos", {"id": c["id"]}, {"tp1_hit": True, "tp1_at": now_ist().isoformat(),
                                                        "sl": entry, "be_sl": entry})
        self.notify(M.sl_move_msg(tid, old_sl, entry, entry))

    def status_extra(self) -> dict:
        e = getattr(self, "engine", None)
        if e is None:
            return {}
        d = e.diag
        trend = 1 if d.get("bull") else -1 if d.get("bear") else 0
        return {"position": e.position(), "stats": e.stats(), "trend": trend,
                "diag": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()},
                "lots_now": V5.lots_for(e.c)}

    def step(self, n: datetime):
        for b in self.new_closed_bars(self.inst):
            self.ltp, self.ltp_at = b.close, now_ist()
            events = self.engine.on_bar(b)
            self.last_bar_time = b.time
            self.log.info("Bar %s O%.2f H%.2f L%.2f C%.2f | pos %d | events %s", b.time.strftime("%d-%b %H:%M"),
                          b.open, b.high, b.low, b.close, self.engine.pos_side, [x.kind for x in events])
            for ev in events:
                self.handle(ev)
        self.live_check(n)

    def handle(self, ev):
        tid = tid_of("V5", ev.direction, self.engine.entry_time or ev.time)
        self.record(ev.kind, tid=tid, **ev.to_dict())
        if ev.kind == "ENTRY":
            self.entry(ev, tid)
        elif ev.kind == "TP1":
            for c in self.my_open():                               # normally already booked at the live touch
                self.book_tp1(c)
        elif ev.kind == "EXIT":
            opened = self.my_open()
            if opened:                                             # else already closed at the live SL, or never traded
                self.notify(f"🚪 [{tid}] EXIT {ev.reason} at NIFTY {ev.price:.2f}")
            for c in opened:
                self.close(c, ev.reason)

    def entry(self, ev, tid: str):
        side = "BULLISH -> SELL PE spread" if ev.direction == 1 else "BEARISH -> SELL CE spread"
        p = ev.plan
        self.notify(f"{'🟢' if ev.direction == 1 else '🔴'} [{tid}] {side} | NIFTY {ev.price:.2f} | TP1 {ev.target:.2f} | "
                    f"SL {ev.sl:.2f} | {ev.lots} lots | SELL {p['sell_strike']} {p['opt_type']} + BUY {p['buy_strike']} "
                    f"{p['opt_type']} ({p['expiry_year']}-{p['expiry_month']:02d}{' rolled' if p['rolled'] else ''})")
        act = {"id": f"{self.key}|{ev.time}|{self.mode}", "strategy": self.key, "tid": tid, "signal_time": ev.time,
               "direction": ev.direction, "mode": self.mode, "decided_at": now_ist().isoformat()}
        if self.kill_active():
            self.storage.upsert("strategy_actions", {"id": act["id"]}, {**act, "outcome": "SKIPPED", "reason": "Kill switch"})
            return self.notify(f"[{tid}] ⛔ Kill switch active - not traded")
        for c in self.my_open():                                   # left over from an earlier trade
            self.close(c, "REVERSE")
        exp = V5.monthly_expiry_in(self.data.option_expiries(), p["expiry_year"], p["expiry_month"], now_ist().date())
        if not exp:
            self.storage.upsert("strategy_actions", {"id": act["id"]}, {**act, "outcome": "SKIPPED", "reason": "no monthly expiry"})
            return self.notify(f"[{tid}] ❌ No monthly expiry found for {p['expiry_year']}-{p['expiry_month']:02d} - skipped")
        try:
            c = self.open_combo(ev.direction, exp, p["opt_type"], p["sell_strike"], p["buy_strike"], ev.lots,
                                {"tid": tid, "time": ev.time, "price": ev.price, "sl": ev.sl, "target": ev.target,
                                 "tp1": ev.target, "trigger": "V5", "direction": ev.direction})
            self.storage.upsert("strategy_actions", {"id": act["id"]},
                                {**act, "outcome": "TRADED" if c["status"] == "OPEN" else c["status"], "combo_id": c["id"],
                                 "expiry": exp.isoformat(), "reason": ""})
        except Exception as e:  # noqa
            self.log.exception("V5 entry failed")
            self.storage.upsert("strategy_actions", {"id": act["id"]}, {**act, "outcome": "FAILED", "reason": str(e)})
            self.notify(f"[{tid}] ❌ Entry failed: {e}")

    def summary(self) -> str:
        return f"📊 Day end · position {self.engine.position()['dir']} · stats {self.engine.stats()}"


# =====================================================================================================================
class SixMBot(StrategyBot):
    """Six-Monthly 150M: the engine replays the Pine orders on candle close; between closes the live option price
    triggers the same orders (entry stop, TP1 limit, SL / break-even stops) as soon as they are touched."""
    key = "sixm"
    SIDE_ATTRS = ("k", "inst", "engine", "fired", "last_bar_time", "_done_due", "_last_fetch", "_last_px", "ltp", "ltp_at")

    # ------------------------------------------------------------------ CE / PE sides
    def side_types(self) -> List[str]:
        """option_type BOTH = one independent strategy on a CE chart and one on a PE chart (as two TradingView
        charts running the same script); whichever side gives a signal is traded."""
        ot = str(self.S.sixm.get("option_type", "BOTH") or "BOTH").upper()
        return ["CE", "PE"] if ot == "BOTH" else [ot]

    def use(self, ot: Optional[str]):
        """Switch the per-side state (contract, chart, engine, candle bookkeeping) to side ot (None = all sides)."""
        sides = self.__dict__.setdefault("sides", {})
        cur = self.__dict__.get("side")
        if cur is not None:
            sides[cur] = {a: getattr(self, a, None) for a in self.SIDE_ATTRS}
        self.side = ot
        if ot is not None:
            st = sides.get(ot) or {"fired": set(), "_last_px": 0, "_last_fetch": 0}
            for a in self.SIDE_ATTRS:
                setattr(self, a, st.get(a))

    def my_open(self) -> List[dict]:
        mine = super().my_open()
        side = self.__dict__.get("side")
        return [c for c in mine if (c.get("sell") or {}).get("type", "PE") == side] if side else mine

    def record(self, event_kind: str, **doc):
        side = self.__dict__.get("side")
        super().record(event_kind, **({"side": side, **doc} if side else doc))

    def cfg(self) -> dict:
        c = dict(SIXM_DEFAULTS)
        for k in c:
            if self.S.sixm.get(k) is not None:
                c[k] = type(c[k])(self.S.sixm.get(k))
        return c

    # ------------------------------------------------------------------ contract
    def pick_expiry(self, today: date) -> Optional[date]:
        X = self.S.sixm
        mode, min_days = X.get("expiry_mode", "six_monthly"), int(X.get("min_days_to_expiry", 30) or 0)
        ex = sorted(e for e in self.data.option_expiries() if e >= today)
        months = [e for e in monthly_expiries(ex) if (e - today).days >= min_days]
        if mode == "fixed_date":
            d = date.fromisoformat(str(X.get("expiry_date")))
            return d if d in ex else None
        if mode == "six_monthly":
            y, m = six_monthly_target(today)
            inside = [e for e in ex if e.year == y and e.month == m]
            return inside[-1] if inside else None
        if mode == "six_monthly_min_days":
            return next((e for e in months if e.month in (6, 12)), None)
        if mode == "current_monthly":
            return months[0] if months else None
        return months[1] if len(months) > 1 else (months[0] if months else None)

    def pick_contract(self, ot: Optional[str] = None) -> dict:
        X = self.S.sixm
        exp = self.pick_expiry(now_ist().date())
        if not exp:
            raise BrokerError(f"no expiry for expiry_mode {X.get('expiry_mode')}")
        idx = self.data.signal_instrument("NIFTY_SPOT")
        spot = self.data.ltp([idx]).get(idx.key)
        if not spot:
            raise BrokerError("no NIFTY price to choose the strike")
        ot = ot or self.side or self.side_types()[0]
        sgn = -1 if ot == "PE" else 1                                       # OTM: PE below, CE above
        if X.get("strike_mode", "itm_round") == "itm_round":
            sell = itm_round_strike(spot, ot, int(X.get("itm_step", 1000) or 1000))
        else:
            step = int(X.get("strike_step", 100) or 100)
            sell = round(spot / step) * step + sgn * int(X.get("strike_otm_points", 0) or 0)
        buy = sell + sgn * int(X.get("hedge_otm_points", 1000) or 1000)
        # Far expiries are listed only every 1,500 points (e.g. June 2027: 24000, 25500, 27000 ...): when the
        # wanted strike is not listed, take the nearest listed one deeper ITM (sold) / further OTM (hedge).
        listed = sorted({s for (e, s, t) in getattr(self.data, "options", {}) if e == exp and t == ot})
        want_sell, want_buy = sell, buy
        sell = snap_strike(listed, sell, -sgn)
        buy = snap_strike(listed, sell + sgn * int(X.get("hedge_otm_points", 1000) or 1000), sgn)
        note = ""
        if listed and (sell != want_sell or buy != want_buy):
            note = f"{int(want_sell)}/{int(want_buy)} {ot} not listed for {exp}; using {int(sell)}/{int(buy)}"
            self.log.info(note)
            self.notify(f"ℹ️ Strike adjusted: {note}")
        return {"expiry": exp.isoformat(), "opt_type": ot, "sell_strike": float(sell), "buy_strike": float(buy),
                "spot": spot, "picked_at": now_ist().isoformat(), "rule": self.contract_rule(ot), "note": note}

    def contract_rule(self, ot: Optional[str] = None) -> str:
        """The settings a contract was picked with; a saved pick made under other settings is not reused."""
        X = self.S.sixm
        return "|".join([str(ot or self.side)] + [str(X.get(k, "")) for k in ("strike_mode", "itm_step", "strike_step",
                                                    "strike_otm_points", "hedge_otm_points", "expiry_mode",
                                                    "expiry_date", "min_days_to_expiry")])

    def contract(self) -> dict:
        """Keep the charted contract while a combo is open; otherwise (re)pick it each morning when enabled."""
        doc_id = f"sixm_contract_{self.side}"
        saved = (self.storage.find_one("config", {"id": doc_id}) or {}).get("contract")
        if saved and (self.my_open() or not self.S.sixm.get("reselect_daily", True)):
            return saved
        if saved and str(saved.get("picked_at", ""))[:10] == now_ist().date().isoformat() and \
                saved.get("rule") == self.contract_rule(self.side) and \
                self.data.option_instrument(date.fromisoformat(saved["expiry"]), saved["sell_strike"], saved["opt_type"]):
            return saved
        c = self.pick_contract(self.side)
        self.storage.upsert("config", {"id": doc_id}, {"id": doc_id, "contract": c})
        return c

    def warmup(self):
        self.use(None)
        self.sides = {}
        errors = []
        for ot in self.side_types():
            self.use(ot)
            try:
                self.warmup_side()
            except Exception as e:  # noqa - one side failing must not stop the other
                if len(self.side_types()) == 1:
                    raise
                self.log.exception("%s side could not start", ot)
                self.notify(f"❌ {ot} side could not start: {e}")
                errors.append(ot)
            self.use(None)
        for ot in errors:
            self.sides.pop(ot, None)
        if not self.sides:
            raise BrokerError("no CE / PE side could start")

    def warmup_side(self):
        self.k = self.contract()
        exp = date.fromisoformat(self.k["expiry"])
        self.inst = self.data.option_instrument(exp, self.k["sell_strike"], self.k["opt_type"])
        if not self.inst:
            raise BrokerError(f"contract {int(self.k['sell_strike'])} {self.k['opt_type']} {exp} not listed")
        self.engine = SixMonthEngine(self.cfg())
        bars = self.history(self.inst, int(self.S.sixm.get("warmup_days", 150) or 150))
        for b in bars:
            self.engine.on_bar(b)
        self.last_bar_time = bars[-1].time if bars else None
        self.fired = set()
        p = self.engine.position()
        self.notify(f"{LABELS[self.key]} {self.side} side started ({self.mode}) · chart {self.inst.symbol} {self.tf()}m · "
                    f"warm-up {len(bars)} bars\nStrategy: {p['lots']} lots short" +
                    (f" @ {p['entry']:.2f} SL {p['sl']:.2f}" if p["lots"] else
                     f" flat · entry stop {p['entry_stop']}" if p["entry_stop"] else " flat") +
                    f" | stats {self.engine.stats()}")
        for c in self.my_open():
            if self.engine.pos == 0:
                self.notify(f"Restart sync: strategy is flat -> closing [{c.get('tid')}]")
                self.close(c, "RESTART_SYNC")
            elif self.engine.tp1_hit and not c.get("partials"):
                self.reduce(c, self.engine.half, "TP1 (restart sync)")

    def status_extra(self) -> dict:
        out = {}
        for ot, st in (self.__dict__.get("sides") or {}).items():
            if self.__dict__.get("side") == ot:
                st = {a: getattr(self, a, None) for a in self.SIDE_ATTRS}
            e = st.get("engine")
            if e is None:
                continue
            out[ot] = {"position": e.position(), "stats": e.stats(), "contract": st.get("k"),
                       "chart_symbol": getattr(st.get("inst"), "symbol", None), "ltp": st.get("ltp"),
                       "last_bar": st["last_bar_time"].isoformat() if st.get("last_bar_time") else None,
                       "diag": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in e.diag.items()}}
        if not out:
            return {}
        stats = [s["stats"] for s in out.values()]
        total = {k: round(sum(s.get(k) or 0 for s in stats), 2) for k in ("trades", "wins", "points")}
        first = next(iter(out.values()))
        return {"sides": out, "stats": total, "position": first["position"], "contract": first["contract"],
                "chart_symbol": " + ".join(s["chart_symbol"] or "" for s in out.values())}

    # ------------------------------------------------------------------ live order triggers
    def step(self, n: datetime):
        for ot in list(self.__dict__.get("sides") or {}):
            self.use(ot)
            try:
                self.step_side(n)
            finally:
                self.use(None)

    def step_side(self, n: datetime):
        e = self.engine
        o = e.orders()
        live = o["entry_stop"] is not None or e.pos > 0 or bool(self.my_open()) or o["close_next_open"]
        if live and time.time() - getattr(self, "_last_px", 0) >= float(self.S.sixm.get("poll_sec", 10) or 10):
            self._last_px = time.time()
            try:
                px = self.data.ltp([self.inst]).get(self.inst.key)
            except BrokerError as ex:
                px = None
                self.data_err = f"ltp failed: {ex}"
            if px:
                self.ltp, self.ltp_at = px, now_ist()
                self.on_price(px)
        for b in self.new_closed_bars(self.inst):
            self.on_close(b)

    def on_price(self, px: float):
        e, opened = self.engine, self.my_open()
        if e.close_next_open and opened and "close" not in self.fired:
            self.fired.add("close")
            for c in opened:
                self.close(c, "EMA")
            return
        if not opened:
            stop = e.orders()["entry_stop"]
            if e.pos == 0 and stop is not None and px <= stop and "entry" not in self.fired:
                self.fired.add("entry")
                self.enter(px, f"price {px:.2f} <= entry stop {stop:.2f}")
            return
        if e.pos == 0:
            return                                       # entered on a price touch: exits are set at the candle close
        for c in opened:
            if not e.tp1_hit:
                if px >= e.init_sl:
                    self.close(c, "SL")
                elif px <= e.tp1_px and not c.get("partials"):
                    self.reduce(c, e.half, "TP1")
            elif px >= e.entry_px:
                self.close(c, "BE")

    def enter(self, px: float, why: str):
        tid = tid_of(f"6M{self.side or ''}", -1, now_ist().isoformat())
        self.notify(f"🔴 [{tid}] SELL {self.inst.symbol} ({why}) | {self.engine.N} lots")
        if self.kill_active():
            return self.notify(f"[{tid}] ⛔ Kill switch active - not traded")
        k = self.k
        try:
            self.open_combo(-1, date.fromisoformat(k["expiry"]), k["opt_type"], k["sell_strike"], k["buy_strike"],
                            self.engine.N, {"tid": tid, "time": now_ist().isoformat(), "price": px, "trigger": "6M",
                                            "direction": -1})
        except Exception as ex:  # noqa
            self.log.exception("6M entry failed")
            self.notify(f"[{tid}] ❌ Entry failed: {ex}")
        self.record("LIVE_ENTRY", tid=tid, price=px, why=why)

    def on_close(self, b):
        e = self.engine
        events = e.on_bar(b)
        self.last_bar_time = b.time
        self.fired = set()
        self.log.info("Bar %s O%.2f H%.2f L%.2f C%.2f | lots %d | events %s", b.time.strftime("%d-%b %H:%M"),
                      b.open, b.high, b.low, b.close, e.pos, [x.kind for x in events])
        for ev in events:
            self.record(ev.kind, **ev.to_dict())
        opened = self.my_open()
        kinds = [x.kind for x in events]
        # keep the real combo in step with the strategy as replayed on the closed candle
        if e.pos == 0 and opened:
            reason = next((x.reason for x in events if x.kind == "EXIT"), "SYNC")
            for c in opened:
                self.close(c, reason)
        elif e.pos > 0 and not opened:
            if "ENTRY" in kinds and self.S.sixm.get("late_entry_on_bar_close", True):
                self.enter(b.close, "entry stop was touched inside the candle")
            elif "ENTRY" in kinds:
                self.notify("⚠ Entry stop was touched inside the candle but not traded (late entry is off)")
        elif e.pos > 0 and e.pos <= e.half:
            for c in opened:
                if not c.get("partials"):
                    self.reduce(c, e.half, "TP1")
        if e.close_next_open and self.my_open() and now_ist() < session_close_dt(now_ist()):
            self.fired.add("close")
            for c in self.my_open():
                self.close(c, "EMA")
        for ev in events:
            if ev.kind == "ORDER":
                self.notify(f"📌 Entry stop placed at {ev.price:.2f} on {self.inst.symbol} (setup: close <= 50 EMA, "
                            f"RSI below its SMA)")
            elif ev.kind in ("TP1", "EXIT", "PART"):
                self.notify(f"ℹ Candle close {b.time:%d-%b %H:%M}: strategy {ev.kind} {ev.reason} @ {ev.price:.2f}")

    def summary(self) -> str:
        parts = []
        for ot in list(self.__dict__.get("sides") or {}):
            self.use(ot)
            parts.append(f"{ot}: {self.inst.symbol if self.inst else ''} · {self.engine.position()} · stats {self.engine.stats()}")
            self.use(None)
        return "📊 Day end\n" + "\n".join(parts)


BOTS = {"v5": V5Bot, "sixm": SixMBot}
