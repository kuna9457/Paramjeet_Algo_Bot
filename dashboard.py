"""Nexus SMC bot – web dashboard.

    streamlit run dashboard.py

Pages: Bot control (ONE live page: status, chart, open combos, today's trades & signals, activity log,
start/stop/kill), Settings, Login & connections,
History, Backtest (strategy on a historical chart), Logs.
"""
from __future__ import annotations

import dataclasses
import hmac
import inspect
import os
import shutil
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pandas as pd
import streamlit as st
from dotenv import load_dotenv, set_key

from bot.config import DEFAULT_SETTINGS, ROOT, SL_MODES, STRATEGY_VERSIONS, env, load_preset, load_settings
from bot.data.candle import now_ist
from bot.services.notifier import Notifier
from bot.services.storage import LocalStorage, ResilientMongoStorage, make_storage
from bot.services.tokens import ENV_KEYS, save_token, token_day
from bot.ui import charts, process, settings_io, signal_view

st.set_page_config(page_title="Nexus SMC Bot", page_icon="📈", layout="wide")
load_dotenv(ROOT / ".env", override=True)
ON_RENDER = bool(os.getenv("RENDER"))   # set automatically by Render

# ====================================================================================== helpers
PINE_TITLES = {
    "strategy_version": "Strategy Logic Version (v7.4 original / v8.0 / v8.7 / v9.2 latest)",
    "strictTriggerLock": "Strict Lock Per Trigger (v8.0 / v8.7: no duplicate FVG/IDM/OB/CHoCH till its Target/SL)",
    "strat1_IDM": "Enable IDM Pullback Trigger", "idmTf": "IDM Sweep Timeframe",
    "idmLookback": "IDM Minor Pivot Lookback (Bars)", "strat6_IDM_Precision": "Require Strict OB/FVG Confluence for IDM",
    "strat8_HTF_IDM_Trap": "HTF IDM Trap Filter", "strat2_CHOCH": "Enable CHoCH Reversal Trigger",
    "chochStructureTf": "CHoCH Structure Timeframe", "strat9_Fake_CHOCH": "Fake Breakout Filter (Body Close Required)",
    "htfSwingLength": "CHoCH Structure Pivot Lookback", "swingLength": "Local Chart Pivot Lookback (If Chart TF)",
    "strat3_OB": "Enable Order Block (OB) Trigger", "obTimeframe": "Order Block Timeframe (blank = chart TF)",
    "obMitigation": "OB Mitigation Style", "maxOrderBlocks": "Max Stored OB Boxes (v8.0 default 25, max 60)",
    "strat4_FVG": "Enable Fair Value Gap (FVG) Trigger", "fvgTimeframe": "Fair Value Gap Timeframe (blank = chart TF)",
    "fvgAtrMultiplier": "FVG Min Gap Size (x ATR)",
    "maxFvgCount": "Max Stored FVG Boxes (v8.0 default 25, max 60)",
    "strat5_MTF": "Enable HTF Trend Filter (60m/15m Alignment)", "htfTimeframe": "HTF Macro Trend Timeframe",
    "strat7_PD_Filter": "Premium & Discount Filter (Strict 50% Rule)",
    "strat12_OB_Confirm": "Candlestick Confirmation (Rejection Wick + HH/LL)",
    "strat13_Psychology1": "Anti-FOMO Opposing Zone Barrier",
    "strat10_Momentum_CISD": "Displacement Filter (Body >= Min % of Range)", "minDisplacementPct": "Min Body Displacement %",
    "strat11_3Condition": "3-Condition Mandatory Lock", "strat16_POI_Confluence": "Master POI Confluence Mode",
    "filterEmaSqueeze": "Filter EMA Compression / Squeeze", "enableChopFilter": "Enable Choppiness Index Filter",
    "chopIndexMax": "Max Chop Index Ceiling", "enableAdxFilter": "Enable ADX Trend Strength Filter",
    "adxThreshold": "ADX Strength Threshold", "opposingZoneBufferAtr": "Opposing Zone Buffer Distance (ATR)",
    "signalCooldownBars": "Signal Cooldown Bars", "filterDuplicateTrades": "Wait for Active Trade to Close Before New Entry",
    "allowMultiTriggerEntries": "Allow Cross-Trigger Entries / Pyramiding (opens extra combos live)", "slMode": "Stop Loss Mode",
    "slFixedPreset": "Fixed SL Preset", "slCustomPoints": "Custom SL Points (If Custom Selected)",
    "slSwingLookback": "Swing High/Low SL Lookback (Bars)", "slBufferPoints": "SL Safety Buffer Points", "strat14_Psychology2": "Pre-Sweep SL Protection (Behind Sweep Extreme)",
    "maxAllowedSlPoints": "Maximum Allowed SL Distance (Points)", "minTargetRr": "Minimum Target R:R Multiple",
    "subMinTargetAction": "Sub-Minimum Target Action", "enableMaxTargetCap": "Enable Max Target Cap",
    "maxTargetRr": "Max Target R:R Ceiling (If Enabled)", "enableBreakEven": "Move SL to Break-Even at TP1",
    "tp1RrMultiple": "TP1 Milestone R:R (Triggers Break-Even)",
    "strat15_LiquidityRun": "Target Nearest Institutional Swing Liquidity",
    "costPerTradePoints": "Estimated Cost / Slippage (Points per Trade)", "maxTradeDuration": "Max Swing Hold Duration (Bars)",
    "enableTimeExit": "Enable Time-Based Exit (v9.2; OFF = pure swing)",
    "enableLossHold": "Hold Trading after 2 Consecutive Losses (v9.2)", "holdDurationHours": "Hold Duration (Hours, v9.2)",
    "fix_sl_lookback": "Apply Swing SL Lookback (Pine ignores it; false = identical to TradingView)",
    "fix_ob_mitigation": "Fix Pine OB-mitigation quirk (false = identical to TradingView)",
}
TF_OPTS = ["", "1", "3", "5", "10", "15", "30", "60", "120", "240"]
CHOICES = {
    "bot.mode": ["paper", "live"], "bot.chart_timeframe": [1, 3, 5, 10, 15, 30, 60],
    "bot.signal_symbol": ["NIFTY_SPOT", "NIFTY_FUT"], "bot.exit_monitoring": ["tick", "candle_close"],
    "brokers.data_source": ["upstox", "zerodha"], "brokers.product": ["NRML", "MIS"],
    "brokers.order_type": ["LIMIT", "MARKET"], "brokers.leg_order": ["buy_first", "simultaneous"],
    "hedge.expiry_mode": ["min_days", "nearest_weekly", "next_weekly", "current_monthly", "next_monthly", "fixed_date"],
    "hedge.strike_mode": ["atm_premium", "atm_offset", "premium_band"],
    "hedge.sell_otm_points": [0, 50, 100, 150],
    "hedge.hedge_otm_points": [100, 150, 200, 250, 300, 350, 400],
    "hedge.buy_strike_rule": ["any", "ends_with_00", "ends_with_50"],
    "hedge.sell_strike_rule": ["ends_with_50", "ends_with_00", "any"],
    "hedge.atm_sell_strike_rule": ["ends_with_00", "ends_with_50", "any"],
    "hedge.atm_buy_strike_rule": ["ends_with_50", "ends_with_00", "any"],
    "storage.backend": ["mongo", "local"],
    "strategy.strategy_version": list(STRATEGY_VERSIONS),
    "strategy.idmTf": TF_OPTS, "strategy.chochStructureTf": TF_OPTS, "strategy.obTimeframe": TF_OPTS, "strategy.fvgTimeframe": TF_OPTS,
    "strategy.htfTimeframe": TF_OPTS,
    "strategy.obMitigation": ["Wick Touch", "50% Mean Threshold", "Full Candle Body"],
    "strategy.slMode": list(SL_MODES),
    "strategy.slFixedPreset": ["70 Points", "80 Points", "90 Points"],
    "strategy.subMinTargetAction": ["Extend to Min R:R", "Skip Trade"],
}
MULTI = {k: ["upstox", "zerodha"] for k in ("brokers.enabled", "brokers.nexus_brokers", "brokers.v5_brokers",
                                            "brokers.sixm_brokers")}
SECTION_TITLES = {"bot": "Bot & chart", "brokers": "Brokers & orders", "hedge": "Options hedge",
                  "safety": "Safety", "alerts": "Alerts", "storage": "Storage", "strategy": "Strategy (Pine inputs)"}


def S():
    return load_settings()


@st.cache_resource(show_spinner="Connecting to storage ...")
def _storage(backend: str, uri: str, db: str):
    return make_storage(backend, uri, db, ROOT / "data_cache", role="dashboard")


def storage():
    s = S()
    return _storage(s.storage.get("backend", "mongo"), env("MONGO_URI"), env("MONGO_DB", "nexus_smc_bot"))


def parse_t(x):
    try:
        t = pd.Timestamp(x)
        return t.tz_convert("Asia/Kolkata").tz_localize(None) if t.tzinfo else t
    except Exception:  # noqa
        return None


def combo_mode(c: dict) -> str:
    if c.get("mode"):
        return c["mode"]
    return "paper" if any(str(k).startswith("paper-") for k in (c.get("legs") or {})) else "live"


def combo_total(c: dict) -> float:
    return float(sum((c.get("pnl") or {}).values()) or 0)


def fmt_dir(d) -> str:
    return {1: "🟢 LONG", -1: "🔴 SHORT"}.get(d, "⚪ FLAT")


def fmt_trend(d) -> str:
    return {1: "🟢 Bullish", -1: "🔴 Bearish"}.get(d, "—")


def bot_status():
    st_ = storage()
    doc = st_.find_one("status", {"id": "bot"}) or {}
    proc = process.info()
    age = None
    if doc.get("updated_at"):
        t = parse_t(doc["updated_at"])
        age = (pd.Timestamp(now_ist().replace(tzinfo=None)) - t).total_seconds() if t is not None else None
    alive_hb = age is not None and age < 40 and doc.get("state") not in ("STOPPED", "KILLED")
    if proc and doc.get("state") in ("STOPPED", "KILLED") and doc.get("pid") == proc.get("pid"):
        alive_hb = False   # bot reported it stopped; don't let a lingering process block Start
        if age is not None and age > 10:
            process.force_stop(st_)
            proc = None
    running = bool(proc) or alive_hb
    return doc, proc, age, running


def events_to_trades(events: list) -> list:
    trades, cur = [], None
    for e in sorted(events, key=lambda x: str(x.get("time"))):
        k = e.get("kind")
        if k == "ENTRY":
            if cur:
                trades.append(cur)
            cur = {"direction": e.get("direction"), "trigger": e.get("trigger"), "entry_time": e.get("time"),
                   "entry": e.get("price"), "sl": e.get("sl"), "target": e.get("target"), "rr": e.get("rr"),
                   "exit_time": None, "exit": None, "reason": "", "pnl_points": None, "net_r": None}
        elif k == "SL_MOVE" and cur:
            cur["sl"] = e.get("sl")
        elif k == "EXIT" and cur:
            cur.update(exit_time=e.get("time"), exit=e.get("price"), reason=e.get("reason"),
                       pnl_points=e.get("pnl_points"))
            trades.append(cur)
            cur = None
    if cur:
        trades.append(cur)
    return trades


# ====================================================================================== auth
def check_password() -> bool:
    pw = env("DASHBOARD_PASSWORD")
    if not pw or st.session_state.get("auth_ok"):
        return True
    st.title("🔒 Nexus SMC Bot")
    entered = st.text_input("Dashboard password", type="password")
    if st.button("Log in", type="primary"):
        if hmac.compare_digest(entered, pw):
            st.session_state["auth_ok"] = True
            st.rerun()
        st.error("Wrong password")
    return False


# ====================================================================================== live monitoring panels
IMPORTANT_LOG = ("ALERT", "WARNING", "ERROR", "Traceback", "ombo", "ENTRY", "EXIT", "rder", "KILL", "ogin", "stopped",
                 "started", "Warm-up", "connected")
_CODE_KW = {"wrap_lines": True} if "wrap_lines" in inspect.signature(st.code).parameters else {}


def _hms(x) -> str:
    t = parse_t(x) if x else None
    return "" if t is None or pd.isna(t) else t.strftime("%H:%M:%S")


def _dhm(x) -> str:
    t = parse_t(x) if x else None
    return "" if t is None or pd.isna(t) else t.strftime("%d-%b %H:%M")


def trades_today_panel(today_c: list, events: list, actions: list | None = None) -> None:
    """Trades live today (incl. carried overnight) and today's strategy signals, newest first."""
    st.subheader("🧾 Trades today")
    if not today_c:
        st.info("No open or closed trades today. Entries appear here the moment the bot places them.")
    else:
        rows = []
        for c in sorted(today_c, key=lambda x: str(x.get("opened_at", "")), reverse=True):
            b, sl = c.get("buy") or {}, c.get("sell") or {}
            pnl = c.get("pnl") or {}
            carried = str(c.get("opened_at", ""))[:10] < now_ist().date().isoformat()
            rows.append({"opened": _dhm(c.get("opened_at")), "closed": _dhm(c.get("closed_at")),
                         "carried": "overnight" if carried else "",
                         "mode": combo_mode(c), "side": c.get("side"), "trigger": c.get("trigger"),
                         "status": c.get("status"), "BUY leg": f"{b.get('strike', '')} {b.get('type', '')}".strip(),
                         "SELL leg": f"{sl.get('strike', '')} {sl.get('type', '')}".strip(),
                         "Nifty entry": c.get("nifty_entry"), "SL": c.get("sl"), "Target": c.get("target"),
                         "exit reason": c.get("exit_reason", ""), "P&L ₹": round(combo_total(c)) if pnl else None})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    st.subheader("🔔 Signals & events today")
    signals_panel(events, today_c, actions or [], key="today")


def signals_panel(events: list, combos: list, actions: list, key: str) -> None:
    """Every strategy signal with what the bot did: option legs, premiums, net premium, exit and P&L."""
    if not events:
        st.info("No strategy signals yet.")
        return
    rows = signal_view.signal_rows(events, combos, actions)
    if rows:
        summ = signal_view.summarize(rows)
        cols = st.columns(min(len(summ) + 1, 6))
        cols[0].metric("Signals", len(rows))
        for i, (k, v) in enumerate(sorted(summ.items()), start=1):
            if i < len(cols):
                cols[i].metric(k.title(), v)
        df = pd.DataFrame(rows)
        st.dataframe(df, hide_index=True, width="stretch")
        st.caption("TRADED = option combo placed · SKIPPED = signal not traded (reason shown) · FAILED = order legs did not "
                   "fill. Premium columns show scan price → actual fill price. Net premium = sell premium − buy premium.")
        by_ev = {signal_view.action_id(e): e for e in events if e.get("kind") == "ENTRY"}
        act_by = {a.get("id"): a for a in actions}
        pick = st.selectbox("Signal details", ["—"] + [f"{r['time']} · {r['signal']} · {r['trigger']}" for r in rows],
                            key=f"sigpick_{key}")
        if pick != "—":
            r = rows[[f"{x['time']} · {x['signal']} · {x['trigger']}" for x in rows].index(pick)]
            ev = next((e for e in events if e.get("kind") == "ENTRY"
                       and str(e.get("time", ""))[:19].replace("T", " ") == r["time"]
                       and e.get("trigger") == r["trigger"] and SIDE_OF(e) == r["signal"]), None)
            combo = signal_view.find_combo(ev, combos, act_by.get(signal_view.action_id(ev))) if ev else None
            act = act_by.get(signal_view.action_id(ev)) if ev else None
            for line in signal_view.timeline(combo or {}, ev or {}, act):
                st.markdown(f"- {line}")
            if combo:
                st.markdown("**Option legs per broker**")
                st.dataframe(pd.DataFrame(signal_view.leg_rows(combo)), hide_index=True, width="stretch")
            if act and act.get("top_candidates"):
                st.markdown("**Best matching pairs found at scan time**")
                st.dataframe(pd.DataFrame(act["top_candidates"]), hide_index=True, width="stretch")
    others = [e for e in events if e.get("kind") != "ENTRY"]
    if others:
        with st.expander(f"Other strategy events ({len(others)}): exits, TP1, break-even moves"):
            orows = [{"time": _hms(e.get("time")), "event": e.get("kind"), "direction": fmt_dir(e.get("direction")),
                      "trigger": e.get("trigger"), "price": e.get("price"), "SL": e.get("sl"), "target": e.get("target"),
                      "reason": e.get("reason"), "pts": e.get("pnl_points"), "mode": e.get("mode")}
                     for e in sorted(others, key=lambda x: str(x.get("time")), reverse=True)]
            st.dataframe(pd.DataFrame(orows), hide_index=True, width="stretch")


def leg_text(d: dict) -> str:
    txt = f"{d.get('symbol', '')} x{d.get('qty', 0)} @ {d.get('entry', 0)}"
    return txt + (f" → exited {d['exit_qty']} @ {d.get('exit', 0)}" if d.get("exit_qty") else "")


def broker_panel(st_) -> None:
    """Positions and orders as the broker reports them (live mode, refreshed by the bot every ~10 s)."""
    doc = st_.find_one("broker_sync", {"id": "live"}) or {}
    if str(doc.get("at", ""))[:10] != now_ist().date().isoformat():
        return
    st.subheader("🏦 Broker account")
    st.caption(f"As reported by the broker at {_hms(doc['at'])}. Manual exits in the broker app appear here and on the trade.")
    for name, d in (doc.get("brokers") or {}).items():
        if d.get("error"):
            st.warning(f"{name}: could not read positions ({d['error']})")
            continue
        pos, orders = d.get("positions") or [], d.get("orders") or []
        st.markdown(f"**{name.capitalize()} positions**" + ("" if pos else ": none"))
        if pos:
            st.dataframe(pd.DataFrame(pos)[["symbol", "qty", "avg", "ltp", "pnl"]], hide_index=True, width="stretch")
        if orders:
            st.markdown(f"**{name.capitalize()} orders today**")
            st.dataframe(pd.DataFrame(sorted(orders, key=lambda o: o["time"], reverse=True))[
                ["time", "by", "side", "symbol", "qty", "filled", "avg", "status", "message"]],
                hide_index=True, width="stretch")


def SIDE_OF(e: dict) -> str:
    return signal_view.SIDE.get(e.get("direction"), "")


def activity_log_panel() -> None:
    """Newest-first tail of the bot log. Refreshes together with the live panel."""
    c1, c2 = st.columns([3, 2])
    view = c1.radio("Log view", ["Important", "Everything"], horizontal=True, label_visibility="collapsed",
                    key="act_view")
    n = int(c2.selectbox("Lines", [50, 100, 200, 500], index=1, label_visibility="collapsed", key="act_n"))
    path = ROOT / "logs" / "bot.log"
    if not path.exists():
        path = process.CONSOLE_LOG
    lines = process.tail(path, 3000 if view == "Important" else n).splitlines()
    if view == "Important":
        lines = [ln for ln in lines if any(k in ln for k in IMPORTANT_LOG)]
    lines = lines[-n:][::-1]
    with st.container(height=520):
        st.code("\n".join(lines) or "(no log lines yet - start the bot)", language="log", **_CODE_KW)


# ====================================================================================== page: bot control
def page_control():
    st.title("🤖 Bot control")
    s = S()
    ctrl = st.container(border=True)      # always visible

    @st.fragment(run_every="5s")
    def live_panel():
        doc, proc, age, running = bot_status()
        state = doc.get("state", "—") if running else "STOPPED"
        c = st.columns(5)
        c[0].metric("Bot", ("🟢 " if running else "🔴 ") + state,
                    help=doc.get("msg") or None)
        c[1].metric("Mode", (doc.get("mode") or (proc or {}).get("mode") or "—").upper())
        c[2].metric(f"{doc.get('signal_symbol', s.bot.signal_symbol)} LTP",
                    f"{doc['ltp']:,.2f}" if doc.get("ltp") else "—")
        c[3].metric("Trend (chart / HTF)", f"{fmt_trend(doc.get('trend'))} / {fmt_trend(doc.get('htf_bias'))}")
        pos = doc.get("position") or {}
        c[4].metric("Strategy position", fmt_dir(pos.get("dir")))
        cap = []
        if age is not None:
            cap.append(f"last heartbeat {age:,.0f}s ago")
        if doc.get("last_bar"):
            cap.append(f"last closed candle {str(doc['last_bar'])[:16].replace('T', ' ')}")
        if doc.get("brokers"):
            cap.append("execution: " + ", ".join(doc["brokers"]))
        if proc:
            cap.append(f"pid {proc['pid']}, started {proc['started_at'][:19].replace('T', ' ')}")
        st.caption(" · ".join(cap) or "Bot has not run yet.")
        if running:
            def _age(key):
                t = parse_t(doc.get(key)) if doc.get(key) else None
                return None if t is None else (pd.Timestamp(now_ist().replace(tzinfo=None)) - t).total_seconds()
            tick, cndl = _age("ltp_at"), _age("last_candle_at")
            fresh = tick is not None and tick < 15
            market_open = doc.get("state") == "RUNNING"
            line = (f"📡 **Ticker: {doc.get('signal_symbol', s.bot.signal_symbol)}** via {doc.get('data_source', '—')} · "
                    f"chart {doc.get('tf', s.bot.chart_timeframe)}m · last tick "
                    + (f"{tick:,.0f}s ago" if tick is not None else "none yet")
                    + (f" · newest 1m candle {str(doc['last_candle_at'])[11:16]}" if doc.get("last_candle_at") else ""))
            if not market_open:
                st.info(line + " · market closed / idle")
            elif fresh:
                st.success(line + " · ✅ data flowing")
            else:
                st.error(line + " · ⚠ NO FRESH DATA" + (f" – {doc['data_err']}" if doc.get("data_err") else ""))
        if doc.get("state") == "WAITING_LOGIN" and running:
            st.error(f"Waiting for broker login: {doc.get('msg')}. Open **Login & connections**.")
        if process.KILL_FILE.exists():
            st.error("⛔ Kill switch is ON – the bot will square off and stop. Clear it below before starting.")

        if pos.get("dir"):
            p = st.columns(6)
            p[0].metric("Trigger", pos.get("trigger") or "—")
            p[1].metric("Entry", f"{pos.get('entry') or 0:,.2f}")
            p[2].metric("Stop loss", f"{pos.get('sl') or 0:,.2f}")
            p[3].metric("TP1", f"{pos.get('tp1') or 0:,.2f}", "hit" if pos.get("tp1Hit") else None, delta_arrow="off")
            p[4].metric("Target", f"{pos.get('target') or 0:,.2f}")
            p[5].metric("R:R", f"{pos.get('rr') or 0:.2f}")

        st_ = storage()
        combos = st_.find("combos")
        open_c = [x for x in combos if x.get("status") in signal_view.OPEN_STATUSES]
        today = now_ist().date().isoformat()
        today_c = [x for x in combos if signal_view.active_between(x, today, today)]
        realized = sum(combo_total(x) for x in combos if signal_view.closed_on(x, today))
        mtm_all = doc.get("mtm") or {}
        unreal = sum(sum(v.values()) for v in mtm_all.values()) if mtm_all else 0.0
        k = st.columns(4)
        k[0].metric("Open combos", len(open_c))
        k[1].metric("Trades today", len(today_c), help="Opened today, closed today or carried overnight")
        k[2].metric("Realized P&L today", f"₹{realized:,.0f}")
        k[3].metric("Open MTM", f"₹{unreal:,.0f}" if mtm_all else "—")

        if open_c:
            st.subheader("Open combos")
            rows = []
            for x in open_c:
                for bname, leg in (x.get("legs") or {}).items():
                    b, sl = leg.get("buy", {}), leg.get("sell", {})
                    rows.append({"combo": x["id"], "broker": bname, "side": x.get("side"), "status": leg.get("status"),
                                 "BUY": leg_text(b), "SELL": leg_text(sl),
                                 "expiry": x.get("expiry"), "Nifty SL": x.get("sl"), "Nifty target": x.get("target"),
                                 "MTM ₹": round((mtm_all.get(x["id"]) or {}).get(bname, 0), 0)})
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            if any(x.get("status") == "CLOSE_FAILED" for x in open_c):
                st.error("🚨 A combo exit failed – the bot retries every 30 s. Check broker positions now.")
            if any(x.get("status") == "CHECK_BROKER" for x in open_c):
                st.error("🚨 The broker has not confirmed an order – the bot keeps asking. Check broker positions now.")

        st.divider()
        trades_today_panel(today_c, [e for e in st_.find("events") if str(e.get("time", "")).startswith(today)],
                           st_.find("signal_actions"))
        st.subheader("📟 Activity log")
        activity_log_panel()
        broker_panel(st_)

    @st.fragment(run_every="30s")
    def live_chart():
        st_ = storage()
        pos = (bot_status()[0] or {}).get("position") or {}
        chart = st_.find_one("chart", {"id": "live"})
        if chart and chart.get("bars"):
            df = charts.bars_frame(chart["bars"])
            t0 = str(chart["bars"][0]["t"])
            evs = [e for e in st_.find("events") if str(e.get("time", "")) >= t0[:10]]
            trades = events_to_trades(evs)
            start = df["t"].iloc[max(0, len(df) - 150)]
            fig = charts.price_chart(df, trades, int(chart.get("tf", s.bot.chart_timeframe)),
                                     position=pos if pos.get("dir") else None, height=520,
                                     xrange=(start, df["t"].iloc[-1] + timedelta(minutes=30)),
                                     title=f"Live strategy chart – {chart.get('tf')}m (updated "
                                           f"{str(chart.get('updated_at', ''))[11:19]})")
            st.plotly_chart(fig, width="stretch", key="livechart")
        else:
            st.info("The live chart appears after the bot finishes its warm-up.")

    live_panel()
    with st.expander("📈 Live strategy chart", expanded=False):
        live_chart()

    with ctrl:
        doc, proc, age, running = bot_status()
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            st.markdown("**Start**")
            mode = st.radio("Mode", ["paper", "live"], horizontal=True, index=0 if s.bot.mode != "live" else 1,
                            label_visibility="collapsed")
            confirm = True
            if mode == "live":
                if ON_RENDER:
                    st.warning("Render has no fixed outgoing IP, so brokers will reject live orders. Use paper mode here.")
                confirm = st.checkbox("I understand real orders will be placed on " + ", ".join(s.brokers.enabled))
            if st.button("▶ Start bot", type="primary", disabled=running or not confirm or process.KILL_FILE.exists(),
                         width="stretch"):
                try:
                    rec = process.start(mode)
                    st.success(f"Started ({mode}), pid {rec['pid']}. Warm-up takes ~1 minute.")
                    time.sleep(2)
                    st.rerun()
                except Exception as e:  # noqa
                    st.error(str(e))
        with c2:
            st.markdown("**Stop**")
            st.caption("Graceful stop. Open combos stay open.")
            if st.button("⏹ Stop bot", disabled=not running, width="stretch"):
                process.request_stop()
                st.info("Stop requested – the bot exits within a few seconds.")
            if st.button("Force stop (kill process)", disabled=not proc, width="stretch"):
                process.force_stop(storage())
                st.warning("Process killed.")
                time.sleep(1)
                st.rerun()
        with c3:
            st.markdown("**Kill switch**")
            st.caption("Squares off ALL open combos, then stops the bot.")
            if process.KILL_FILE.exists():
                if st.button("Clear kill switch", width="stretch"):
                    process.kill_switch(False)
                    st.rerun()
            else:
                sure = st.checkbox("Yes, square off everything")
                if st.button("⛔ KILL – exit all", disabled=not sure, width="stretch"):
                    process.kill_switch(True)
                    st.error("Kill switch ON.")
        with c4:
            st.markdown("**Quick scan**")
            st.caption("Which option pair would be traded right now (no orders).")
            side = st.radio("Side", ["BUY", "SELL"], horizontal=True, label_visibility="collapsed")
            if st.button("🔎 Scan option chain", width="stretch"):
                scan_now(side)


def scan_now(side: str):
    from bot.hedge.expiry import expiry_for
    from bot.hedge.scanner import find_pair, range_text, strike_window
    from bot.live.runner import build_broker
    s = S()
    H = s.hedge
    try:
        with st.spinner("Loading instruments and option chain ..."):
            b = build_broker(s.brokers.data_source, storage())
            b.connect()
            b.load_instruments()
            exp, note = expiry_for(b.option_expiries(), H, now_ist().date())
            if note:
                st.warning(note)
            inst = b.signal_instrument(s.bot.signal_symbol)
            ref = b.ltp([inst]).get(inst.key)
            _, strikes = strike_window(ref, int(H.strike_step), int(H.strike_scan_width))
            chain = b.option_chain(exp, strikes)
            best, matches = find_pair(1 if side == "BUY" else -1, chain, ref, H)
        st.write(f"Reference {ref} · expiry {exp} · {range_text(H)} · {len(chain)} quotes")
        if not matches:
            st.warning("No pair in range right now.")
        for i, p in enumerate(matches[:10]):
            st.write(("✅ " if i == 0 else "· ") + p.describe())
    except Exception as e:  # noqa
        st.error(f"Scan failed: {e}")


# ====================================================================================== page: settings
def _push_settings():
    """Keep a copy of settings.yaml in MongoDB (Render free plan has no disk; render_start.py restores it)."""
    try:
        storage().upsert("config", {"id": "settings"}, {"id": "settings", "saved_at": now_ist().isoformat(),
                                                       "text": DEFAULT_SETTINGS.read_text(encoding="utf-8")})
    except Exception as e:  # noqa
        st.warning(f"Settings saved locally but not backed up to MongoDB: {e}")


HEDGE_TITLES = {
    "strike_mode": "Strike rule (atm_premium = ATM/OTM by premium, no distance limit · atm_offset = fixed points OTM · premium_band = old rule)",
    "tp1_book_half": "At TP1: book half quantity (both legs)",
    "sell_otm_points": "Sell strike: ATM up to this many points OTM", "hedge_otm_points": "Hedge strike: points OTM from ATM",
    "atm_sell_min_premium": "Sell leg MIN premium", "atm_sell_max_premium": "Sell leg MAX premium",
    "hedge_min_premium": "Buy leg MIN premium", "hedge_max_premium": "Buy leg MAX premium",
    "sell_min_premium": "Sell leg MIN premium", "sell_max_premium": "Sell leg MAX premium",
    "min_days_to_expiry": "Min days to expiry",
    "max_days_to_expiry": "Max days to expiry (0 = no limit)",
    "atm_sell_strike_rule": "Sold strike must end with", "atm_buy_strike_rule": "Hedge strike must end with",
}


EXPIRY_AUTO = {"min_days": "First expiry with at least N days left (client sheet: 7+, never 0/1 day)",
               "nearest_weekly": "Nearest upcoming expiry (auto)",
               "next_weekly": "The expiry after the nearest (auto)",
               "current_monthly": "Current monthly expiry (auto)",
               "next_monthly": "Next monthly expiry (auto)"}


def _expiry_widget(flat, prefix="set:"):
    """One dropdown for expiry: automatic rules, or an exact expiry date taken from the broker's real list."""
    from bot.hedge.expiry import expiry_options, load_expiry_list
    mode = str(flat.get(("hedge", "expiry_mode")) or "nearest_weekly")
    fixed = str(flat.get(("hedge", "expiry_date")) or "")
    try:
        opts = expiry_options(load_expiry_list(storage()), now_ist().date())
    except Exception:  # noqa
        opts = []
    labels = dict(EXPIRY_AUTO)
    labels.update({"fixed:" + o["date"]: "Exact date: " + o["label"] for o in opts})
    cur = "fixed:" + fixed if mode == "fixed_date" else (mode if mode in EXPIRY_AUTO else "min_days")
    if cur not in labels:     # saved date is no longer listed (expired): show it, the bot falls back to the nearest
        labels[cur] = f"Exact date: {fixed} (not in the broker list - nearest will be used)"
    keys = list(labels)
    pick = st.selectbox("Expiry to trade", keys, index=keys.index(cur), format_func=labels.get, key=prefix + "hedge.expiry_pick",
                        help="Both legs of every trade use this expiry. 'Nearest upcoming' always takes the next real "
                             "NIFTY expiry from the broker. To choose an exact date press 'Fetch expiries from broker' "
                             "above (once) - the list then shows every live expiry.")
    st.session_state["_exp_sel"] = ("fixed_date", pick[6:]) if pick.startswith("fixed:") else (pick, "")
    return st.session_state["_exp_sel"][0]


def _fetch_expiries():
    """Read the live NIFTY option expiries from the data broker and remember them. Returns the count."""
    from bot.hedge.expiry import expiry_options, save_expiry_list
    from bot.live.runner import build_broker
    s = S()
    b = build_broker(s.brokers.data_source, storage())
    b.connect()
    b.load_instruments()
    ex = b.option_expiries()
    save_expiry_list(storage(), s.bot.signal_symbol, ex)
    return len(expiry_options(ex, now_ist().date()))


def expiry_fetch_panel():
    """Expiry dates come from the broker. Fetched automatically when none are stored yet (once per visit)."""
    from bot.hedge.expiry import load_expiry_list
    try:
        have = [e for e in load_expiry_list(storage()) if e >= now_ist().date()]
    except Exception:  # noqa
        have = []
    if not have and not st.session_state.get("_exp_autofetch"):
        st.session_state["_exp_autofetch"] = True
        try:
            with st.spinner("Fetching expiry dates from your broker ..."):
                _fetch_expiries()
            st.rerun()
        except Exception as e:  # noqa
            if "Rerun" in type(e).__name__:
                raise
            st.caption(f"Could not fetch expiry dates automatically ({e}). Log in to the broker, then press the button.")
    c1, c2 = st.columns([1, 3])
    c2.caption(f"Expiry dates stored from broker: {len(have)}" + (f" (next: {min(have)})" if have else "")
               + " - the bot also refreshes them every day.")
    if c1.button("🔄 Refresh expiry dates from broker"):
        try:
            with st.spinner("Loading instruments from the broker ..."):
                n = _fetch_expiries()
            st.success(f"{n} live expiries loaded.")
            st.rerun()
        except Exception as e:  # noqa
            if "Rerun" in type(e).__name__:
                raise
            st.error(f"Could not fetch expiries: {e}")


def hedge_layout(flat, comments) -> dict:
    """Option-hedge settings grouped by purpose: pair type, expiry, BUY / SELL premium, ranges, scan, exits."""
    out, used = {}, set()

    def w(name):
        p = ("hedge", name)
        if p not in flat:
            return None
        used.add(name)
        out[p] = _widget(p, flat[p], comments, flat=flat)
        return out[p]

    st.caption("BUY signal → SELL PUT + BUY a lower-strike PUT (hedge) · SELL signal → SELL CALL + BUY a higher-strike "
               "CALL (hedge). An order is placed only when both legs fit the rules below. All of this runs only "
               "after a signal; it never changes signal generation.")
    st.markdown("##### 1 · Expiry")
    c1, c2, c3 = st.columns(3)
    with c1:
        mode = w("expiry_mode")
        w("expiry_date")
    with c2:
        if mode == "min_days":
            w("min_days_to_expiry")
            w("max_days_to_expiry")
            st.caption("Weekly or monthly - the first expiry with at least this many days left (max 0 = no limit).")
        else:
            used.update({"min_days_to_expiry", "max_days_to_expiry"})
        w("use_next_expiry_on_expiry_day")
    with c3:
        w("expiry_day_exit")
        w("tp1_book_half")
        w("expiry_exit_time")
    st.caption("Exact dates come from the broker (use the refresh button above the tabs).")
    st.divider()
    st.markdown("##### 2 · Strikes, sell premium and hedge")
    smode = w("strike_mode")
    ATM_KEYS = {"sell_otm_points", "hedge_otm_points", "atm_sell_min_premium", "atm_sell_max_premium",
                "atm_sell_strike_rule", "atm_buy_strike_rule"}
    BAND_KEYS = {"sell_strike_rule", "sell_min_premium", "sell_max_premium", "buy_strike_rule", "hedge_diff_min",
                 "hedge_diff_max"}
    cs, cb = st.columns(2)
    if smode == "atm_premium":
        used.update(BAND_KEYS | {"sell_otm_points", "hedge_otm_points"})
        with cs:
            st.markdown("**🔴 SELL leg** (ATM or out of the money, any distance)")
            w("atm_sell_strike_rule")
            st.markdown("Sell leg premium (0 = no limit)")
            w("atm_sell_min_premium")
            w("atm_sell_max_premium")
        with cb:
            st.markdown("**🟢 BUY leg – hedge** (nearest strike beyond the sold one)")
            w("atm_buy_strike_rule")
            st.markdown("Buy leg premium (0 = no limit)")
            w("hedge_min_premium")
            w("hedge_max_premium")
        st.caption("No points-OTM limits: the highest-premium sold strike inside its range, hedged with the nearest "
                   "strike beyond it inside the hedge range.")
    elif smode == "atm_offset":
        used.update(BAND_KEYS)
        with cs:
            st.markdown("**🔴 SELL leg** (PUT on BUY signal · CALL on SELL signal)")
            w("sell_otm_points")
            w("atm_sell_strike_rule")
            st.markdown("Sell leg premium (0 = no limit)")
            w("atm_sell_min_premium")
            w("atm_sell_max_premium")
        with cb:
            st.markdown("**🟢 BUY leg – hedge**")
            w("hedge_otm_points")
            w("atm_buy_strike_rule")
            st.markdown("Buy leg premium (0 = no limit · outside it the trade is skipped)")
            w("hedge_min_premium")
            w("hedge_max_premium")
        st.caption("Sells the ATM option or one up to the chosen points out of the money whose strike has the chosen "
                   "ending (the richest one inside the min / max premium), and hedges with the strike of the chosen "
                   "ending nearest to the hedge distance (a tie goes to the one nearer ATM). Example with sold = 00, "
                   "hedge = 50, 50 / 200 OTM: Nifty 25,910 (ATM 25900) BUY → SELL 25900 PE + BUY 25750 PE; "
                   "Nifty 25,940 (ATM 25950) BUY → SELL 25900 PE + BUY 25750 PE; SELL signals mirror with calls.")
    else:
        used.update(ATM_KEYS)
        with cs:
            st.markdown("**🔴 SELL leg** (PUT on BUY signal · CALL on SELL signal)")
            w("sell_strike_rule")
            st.markdown("Sell leg premium (0 = no limit)")
            w("sell_min_premium")
            w("sell_max_premium")
        with cb:
            st.markdown("**🟢 BUY leg – hedge** (strike beyond the sold strike)")
            w("buy_strike_rule")
            st.markdown("Buy leg premium (0 = no limit)")
            w("hedge_min_premium")
            w("hedge_max_premium")
            st.markdown("Range: **Sell premium − Buy premium**")
            w("hedge_diff_min")
            w("hedge_diff_max")
        st.caption("0 = no limit on that side. The bot sells the option with the highest premium inside the sell range "
                   "(e.g. closest to 55), then buys the nearest hedge strike beyond it where Sell − Buy premium is inside "
                   "the range (e.g. sell 52, range 10-15 → hedge premium 37-42). "
                   "Strike rule: any / ends_with_00 / ends_with_50.")
    c1, _ = st.columns(2)
    with c1:
        w("min_leg_premium")
    st.divider()
    st.markdown("##### 3 · Strike scan")
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        w("strike_step")
    with c2:
        w("strike_scan_width")
    with c3:
        w("rescan_interval_sec")
    with c4:
        w("max_rescan_sec")
    st.divider()
    st.markdown("##### 4 · Combo exits (optional, 0 = off)")
    c1, c2 = st.columns(2)
    with c1:
        w("combo_sl_rs")
    with c2:
        w("combo_target_rs")
    rest = [q[1] for q in flat if q[0] == "hedge" and len(q) == 2 and q[1] not in used]
    if rest:
        st.divider()
        st.markdown("##### Other")
        cols = st.columns(3)
        for i, k in enumerate(rest):
            with cols[i % 3]:
                w(k)
    return out


def _widget(path, value, comments, prefix="set:", flat=None):
    key = ".".join(path)
    name = path[-1]
    if key == "hedge.expiry_mode" and flat is not None:
        return _expiry_widget(flat, prefix)
    if key == "hedge.expiry_date" and flat is not None:
        return st.session_state.get("_exp_sel", ("", str(value or "")))[1]
    label = PINE_TITLES.get(name, name.replace("_", " ").capitalize()) if path[0] == "strategy" else \
        HEDGE_TITLES.get(name, name.replace("_", " ").capitalize()) if path[0] == "hedge" else \
        name.replace("_", " ").capitalize()
    if path[0] == "brokers" and path[1] == "lots":
        label = f"Lots on {name}"
    help_ = comments.get(path)
    if path[0] == "strategy":
        help_ = f"`{name}`" + (f" – {help_}" if help_ else "")
    wkey = prefix + key
    if key in MULTI:
        return st.multiselect(label, MULTI[key], default=list(value or []), help=help_, key=wkey)
    if key in CHOICES:
        opts = CHOICES[key]
        v = value if value in opts else (str(value) if str(value) in opts else opts[0])
        return st.selectbox(label, opts, index=opts.index(v), help=help_, key=wkey,
                            format_func=lambda o: "(chart timeframe)" if o == "" else str(o))
    if isinstance(value, bool):
        return st.toggle(label, value=value, help=help_, key=wkey)
    if isinstance(value, int):
        return int(st.number_input(label, value=value, step=1, help=help_, key=wkey))
    if isinstance(value, float):
        step = 0.05 if abs(value) < 5 else (0.5 if abs(value) < 100 else 5.0)
        return float(st.number_input(label, value=value, step=step, help=help_, key=wkey, format="%.2f"))
    return st.text_input(label, value="" if value is None else str(value), help=help_, key=wkey)


def preset_panel(flat: dict) -> None:
    """Strategy logic version + one-click load of a version's Pine default settings."""
    cur = str(flat.get(("strategy", "strategy_version")) or "v7.4")
    st.markdown(f"**Strategy logic version in use: `{cur}`**")
    with st.expander("🔁 Strategy version presets (load all Pine default settings of a version)"):
        st.caption("Changing only **Strategy Logic Version** (Strategy tab) switches the logic and keeps all your other "
                   "settings. Loading a preset below overwrites every **strategy** setting with that version's Pine "
                   "defaults (bot / broker / hedge / safety settings are untouched). The previous file is kept as a backup "
                   "so you can undo with ↩ Restore.")
        ver = st.selectbox("Preset", list(STRATEGY_VERSIONS), index=list(STRATEGY_VERSIONS).index(cur)
                           if cur in STRATEGY_VERSIONS else 0, key="preset_ver")
        try:
            preset = load_preset(ver)
        except Exception as e:  # noqa
            st.error(f"Preset file missing: {e}")
            return
        def _same(a, b):      # False/0 must not look like "" ; None and "" are the same (blank timeframe)
            return (a in (None, "") and b in (None, "")) or (a == b and type(a) is type(b)) or \
                   (isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool)
                    and not isinstance(b, bool) and float(a) == float(b))
        changes = {("strategy", k): v for k, v in preset.items()
                   if ("strategy", k) in flat and not _same(flat[("strategy", k)], v)}
        if not changes:
            st.success(f"Your strategy settings already equal the {ver} defaults.")
            return
        st.dataframe(pd.DataFrame([{"setting": p[1], "current": str(flat[p]), f"{ver} default": str(v)}
                                   for p, v in changes.items()]), width="stretch", hide_index=True)
        if ver == "v8.0" and preset.get("allowMultiTriggerEntries"):
            st.warning("v8.0 defaults turn ON cross-trigger entries: in paper/live the bot can hold more than one "
                       "options combo at the same time (more margin).")
        sure = st.checkbox(f"I want to replace {len(changes)} strategy settings with the {ver} defaults",
                           key="preset_sure")
        if st.button(f"Load {ver} defaults", type="primary", disabled=not sure):
            try:
                settings_io.save(changes)
                _push_settings()
                for k in [k for k in st.session_state if str(k).startswith("set:") or k == "preset_sure"]:
                    del st.session_state[k]
                st.success(f"{ver} defaults loaded. Restart the bot to apply.")
                st.rerun()
            except Exception as e:  # noqa
                st.error(f"Not loaded – {e}")


def page_settings():
    st.title("⚙️ Settings")
    try:
        if settings_io.ensure_new_keys():
            _push_settings()
    except Exception as e:  # noqa
        st.warning(f"Could not add new strategy settings to settings.yaml: {e}")
    raw, text = settings_io.read_raw()
    comments, groups = settings_io.scan(text)
    flat = settings_io.flatten(raw)
    doc, proc, age, running = bot_status()
    if running:
        st.info("The bot is running. Saved changes apply after you restart it (Stop → Start on Bot control).")
    preset_panel(flat)
    expiry_fetch_panel()
    sections = [k for k in SECTION_TITLES if k in raw]
    new_vals = {}
    with st.form("settings"):
        tabs = st.tabs([SECTION_TITLES[k] for k in sections])
        for tab, sec in zip(tabs, sections):
            with tab:
                paths = [p for p in flat if p[0] == sec]
                if sec == "strategy":
                    by_group = {}
                    for p in paths:
                        by_group.setdefault(groups.get(p) or "Other", []).append(p)
                    for g, ps in by_group.items():
                        st.markdown(f"##### {g}")
                        cols = st.columns(3)
                        for i, p in enumerate(ps):
                            with cols[i % 3]:
                                new_vals[p] = _widget(p, flat[p], comments)
                else:
                    if sec == "hedge":
                        new_vals.update(hedge_layout(flat, comments))
                        continue
                    cols = st.columns(3)
                    for i, p in enumerate(paths):
                        with cols[i % 3]:
                            new_vals[p] = _widget(p, flat[p], comments, flat=flat)
        saved = st.form_submit_button("💾 Save settings", type="primary")
    if saved:
        changes = {p: v for p, v in new_vals.items() if v != flat[p] and not (v == "" and flat[p] is None)}
        if not changes:
            st.info("Nothing changed.")
        else:
            try:
                settings_io.save(changes)
                _push_settings()
                st.success("Saved: " + ", ".join(f"{'.'.join(p)} = {settings_io.fmt_value(v)}" for p, v in changes.items()))
            except Exception as e:  # noqa
                st.error(f"Not saved – invalid settings: {e}")
    c1, c2 = st.columns(2)
    with c1:
        bk = DEFAULT_SETTINGS.with_name("settings.backup.yaml")
        if bk.exists() and st.button("↩ Restore previous settings (undo last save)"):
            shutil.copyfile(bk, DEFAULT_SETTINGS)
            _push_settings()
            for k in [k for k in st.session_state if str(k).startswith("set:")]:
                del st.session_state[k]
            st.rerun()
    with c2:
        st.download_button("⬇ Download settings.yaml", text, file_name="settings.yaml")
    with st.expander("View raw settings.yaml"):
        st.code(text, language="yaml")


# ====================================================================================== page: login
ENV_FIELDS = [
    ("MONGO_URI", True, "MongoDB connection string"), ("MONGO_DB", False, "Database name (default nexus_smc_bot)"),
    ("UPSTOX_API_KEY", False, ""), ("UPSTOX_API_SECRET", True, ""), ("UPSTOX_REDIRECT_URI", False,
                                                                     "Must match the Upstox developer app"),
    ("KITE_API_KEY", False, ""), ("KITE_API_SECRET", True, ""),
    ("TELEGRAM_BOT_TOKEN", True, ""), ("TELEGRAM_CHAT_ID", False, ""),
    ("DASHBOARD_PASSWORD", True, "Password for this dashboard (recommended on a VPS)"),
]


def token_state(broker: str):
    st_ = storage()
    envtok = env(ENV_KEYS[broker])
    doc = st_.find_one("tokens", {"broker": broker}) or {}
    if envtok:
        return "from .env", True, doc
    if doc.get("day") == token_day():
        return f"saved today {str(doc.get('saved_at', ''))[11:16]}", True, doc
    if doc:
        return f"expired (saved {doc.get('day')})", False, doc
    return "not logged in", False, doc


def page_login():
    st.title("🔑 Login & connections")
    st.caption("Broker tokens expire every day (~06:00 IST). Log in each morning before 09:15.")
    s = S()
    # Auto-capture: broker redirects back here with ?code=... (Upstox) or ?request_token=... (Kite)
    qp = st.query_params
    for _b, _p in (("upstox", "code"), ("zerodha", "request_token")):
        _v = qp.get(_p)
        if not _v:
            continue
        try:
            if _b == "upstox":
                from bot.brokers.upstox import UpstoxBroker
                _red = env("UPSTOX_REDIRECT_URI")
                _tok = UpstoxBroker.exchange_code(env("UPSTOX_API_KEY"), env("UPSTOX_API_SECRET"), _red, _v)
            else:
                from bot.brokers.zerodha import ZerodhaBroker
                _tok = ZerodhaBroker.exchange_request_token(env("KITE_API_KEY"), env("KITE_API_SECRET"), _v)
            save_token(storage(), _b, _tok)
            st.success(f"{_b.capitalize()} token captured automatically and saved for today ✅")
        except Exception as e:  # noqa
            st.error(f"{_b.capitalize()} auto-login failed: {e}  "
                     f"(redirect URI used: `{env('UPSTOX_REDIRECT_URI') if _b == 'upstox' else '-'}`)")
        st.query_params.clear()  # codes are single-use; don't retry on rerun
    cols = st.columns(2)
    for col, broker in zip(cols, ["upstox", "zerodha"]):
        with col, st.container(border=True):
            label, ok, _ = token_state(broker)
            st.subheader(("🟢 " if ok else "🔴 ") + broker.capitalize())
            st.write(f"Token: **{label}**" + ("  ·  enabled for trading" if broker in s.brokers.enabled else
                                               "  ·  not enabled") + ("  ·  data source" if broker == s.brokers.data_source else ""))
            if env(ENV_KEYS[broker]):
                st.warning(f"{ENV_KEYS[broker]} is set in .env and overrides the daily login. Clear it below to use the login flow.")
            try:
                if broker == "upstox":
                    from bot.brokers.upstox import UpstoxBroker
                    key, sec, red = env("UPSTOX_API_KEY"), env("UPSTOX_API_SECRET"), env("UPSTOX_REDIRECT_URI")
                    ready = bool(key and sec and red)
                    url = UpstoxBroker.login_url(key, red) if ready else ""
                    param = "code"
                else:
                    from bot.brokers.zerodha import ZerodhaBroker
                    key, sec = env("KITE_API_KEY"), env("KITE_API_SECRET")
                    ready = bool(key and sec)
                    url = ZerodhaBroker.login_url(key) if ready else ""
                    param = "request_token"
            except Exception as e:  # noqa
                ready, url, param = False, "", ""
                st.error(str(e))
            if not ready:
                st.info("Add the API key / secret" + (" / redirect URI" if broker == "upstox" else "") +
                        " in **API keys (.env)** below.")
                continue
            st.markdown("**1.** Open the broker login page and sign in")
            st.link_button(f"Open {broker.capitalize()} login", url, width="stretch")
            st.markdown(f"**2.** After login the browser goes to your redirect URL. Copy that full URL "
                        f"(it contains `{param}=`) and paste it here")
            raw = st.text_input("Redirected URL", key=f"redir_{broker}", placeholder=f"https://...?{param}=...")
            b1, b2 = st.columns(2)
            if b1.button("Save token", key=f"save_{broker}", type="primary", disabled=not raw, width="stretch"):
                try:
                    v = parse_qs(urlparse(raw.strip()).query).get(param, [raw.strip()])[0]
                    if broker == "upstox":
                        tok = UpstoxBroker.exchange_code(key, sec, red, v)
                    else:
                        tok = ZerodhaBroker.exchange_request_token(key, sec, v)
                    save_token(storage(), broker, tok)
                    st.success("Token saved for today ✅")
                except Exception as e:  # noqa
                    st.error(f"Login failed: {e}")
            if b2.button("Test connection", key=f"test_{broker}", width="stretch"):
                test_broker(broker)

    st.subheader("Services")
    c1, c2 = st.columns(2)
    with c1, st.container(border=True):
        st_ = storage()
        if isinstance(st_, ResilientMongoStorage):
            stt = st_.status()
            if stt["online"]:
                st.write(f"🟢 **Storage: MongoDB** (`{stt['db']}`) - connected since {stt['connected_at']}")
            else:
                st.write(f"🟠 **Storage: MongoDB offline** - working on local files, reconnecting automatically "
                         f"every {st_.RETRY_SEC} s")
                st.caption(f"Last error: {stt['last_error']}")
            if stt["pending_writes"]:
                st.caption(f"{stt['pending_writes']} write(s) waiting - they are copied to MongoDB automatically "
                           f"when it is back.")
            if not stt["online"] and st.button("Retry now"):
                st.toast("Connected ✅" if st_.reconnect() else "Still offline - will keep retrying")
                st.rerun()
        else:
            st.write("🟡 **Storage: local JSON files** (`data_cache/`)")
            st.caption("Set MONGO_URI below and storage.backend = mongo to use MongoDB. Restart the dashboard after changing it.")
            if st.button("Reconnect storage"):
                _storage.clear()
                st.rerun()
    with c2, st.container(border=True):
        tg = bool(env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID"))
        st.write(("🟢" if tg else "🔴") + " **Telegram alerts** " + ("configured" if tg else "not configured"))
        if st.button("Send test message", disabled=not tg):
            n = Notifier(True, env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID"))
            n._post(f"✅ Nexus SMC dashboard test message {now_ist():%d-%b %H:%M}")
            st.success("Sent – check Telegram.")
        st.markdown("**Trade message preview** – sends what a BUY / SELL trade would send "
                    "(signal, legs, qty, TP1, SL trail, exit). No order is placed.")
        live_px = st.checkbox("Use real option prices from the broker (needs broker login)", value=False, key="tg_live_px")
        pc1, pc2, pc3 = st.columns(3)
        which = "BUY" if pc1.button("Send BUY example", disabled=not tg) else             "SELL" if pc2.button("Send SELL example", disabled=not tg) else             "BOTH" if pc3.button("Send BUY + SELL", disabled=not tg) else ""
        if which:
            from bot.live.runner import build_broker
            from bot.services.preview import simulate_text
            try:
                S_ = S()
                data = None
                if live_px:
                    with st.spinner("Connecting to the broker ..."):
                        data = build_broker(S_.brokers.data_source, storage())
                        data.connect()
                        data.load_instruments()
                n = Notifier(True, env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID"))
                for side in (["BUY", "SELL"] if which == "BOTH" else [which]):
                    n._post(simulate_text(side, S_, data))
                st.success("Sent – check Telegram.")
            except Exception as e:  # noqa
                st.error(f"Could not build the preview: {e}")

    with st.expander("API keys (.env)", expanded=not (ROOT / ".env").exists()):
        if ON_RENDER:
            st.info("Running on Render: set these keys in the Render dashboard under Environment, then redeploy. "
                    "(Keys typed here would be lost on the next restart.)")
            return
        st.caption("Stored in the `.env` file on this machine. Secret fields are hidden; leave a field unchanged to keep it.")
        with st.form("envform"):
            vals = {}
            c = st.columns(2)
            for i, (k, secret, hlp) in enumerate(ENV_FIELDS + [(ENV_KEYS["upstox"], True, "Optional manual token (overrides login)"),
                                                             (ENV_KEYS["zerodha"], True, "Optional manual token (overrides login)")]):
                with c[i % 2]:
                    vals[k] = st.text_input(k, value=env(k), type="password" if secret else "default", help=hlp or None)
            if st.form_submit_button("Save .env", type="primary"):
                envp = ROOT / ".env"
                if not envp.exists():
                    ex = ROOT / ".env.example"
                    shutil.copyfile(ex, envp) if ex.exists() else envp.write_text("", encoding="utf-8")
                changed = [k for k, v in vals.items() if v != env(k)]
                for k in changed:
                    set_key(str(envp), k, vals[k], quote_mode="never")
                load_dotenv(envp, override=True)
                if any(k.startswith("MONGO") for k in changed):
                    _storage.clear()
                st.success(f"Saved {len(changed)} value(s). Restart the bot for it to use them.")


def test_broker(broker: str):
    from bot.live.runner import build_broker
    try:
        with st.spinner("Connecting ..."):
            b = build_broker(broker, storage())
            b.connect()
            msg = "Connected ✅"
            try:
                inst = b.signal_instrument("NIFTY_SPOT")
                px = b.ltp([inst]).get(inst.key)
                msg += f" · Nifty 50 LTP {px:,.2f}" if px else ""
            except Exception:  # noqa
                pass
        st.success(msg)
    except Exception as e:  # noqa
        st.error(f"Connection failed: {e}")


# ====================================================================================== page: history
def page_history():
    st.title("📜 Trade history")
    st_ = storage()
    combos = st_.find("combos")
    rows = []
    for c in combos:
        pnl = c.get("pnl") or {}
        rows.append({
            "id": c.get("id"), "opened": parse_t(c.get("opened_at")), "closed": parse_t(c.get("closed_at")),
            "mode": combo_mode(c), "side": c.get("side"), "trigger": c.get("trigger"), "status": c.get("status"),
            "expiry": c.get("expiry"),
            "buy leg": f"{c.get('buy', {}).get('strike')} {c.get('buy', {}).get('type')}",
            "sell leg": f"{c.get('sell', {}).get('strike')} {c.get('sell', {}).get('type')}",
            "scan diff": c.get("scan_diff"), "Nifty entry": c.get("nifty_entry"), "Nifty SL": c.get("sl"),
            "Nifty target": c.get("target"), "exit reason": c.get("exit_reason", ""),
            **{f"P&L {k}": v for k, v in pnl.items()}, "P&L total": combo_total(c) if pnl else None,
        })
    df = pd.DataFrame(rows)
    if not df.empty:
        df["opened"] = pd.to_datetime(df["opened"])
        df["closed"] = pd.to_datetime(df["closed"])
    tabs = st.tabs(["Option combos", "Strategy signals & events", "Daily summary"])
    with tabs[0]:
        if df.empty:
            st.info("No combos yet. They appear here once the bot trades (paper or live).")
        else:
            f1, f2, f3 = st.columns(3)
            mode = f1.selectbox("Mode", ["all", "paper", "live"])
            status = f2.multiselect("Status", sorted(df["status"].dropna().unique()))
            dmin, dmax = df["opened"].min().date(), df["opened"].max().date()
            rng = f3.date_input("Active between", (dmin, max(dmax, now_ist().date())),
                                help="Includes trades opened, closed or held overnight in these dates")
            v = df.copy()
            if mode != "all":
                v = v[v["mode"] == mode]
            if status:
                v = v[v["status"].isin(status)]
            if isinstance(rng, (list, tuple)) and len(rng) == 2:
                ids = {c.get("id") for c in combos
                       if signal_view.active_between(c, rng[0].isoformat(), rng[1].isoformat())}
                v = v[v["id"].isin(ids)]
            closed = v[v["status"] == "CLOSED"]
            m = st.columns(5)
            m[0].metric("Combos", len(v))
            m[1].metric("Closed", len(closed))
            tot = closed["P&L total"].sum() if not closed.empty else 0
            m[2].metric("Realized P&L", f"₹{tot:,.0f}")
            wins = (closed["P&L total"] > 0).sum() if not closed.empty else 0
            m[3].metric("Win rate", f"{wins / len(closed) * 100:.1f}%" if len(closed) else "—")
            m[4].metric("Avg per combo", f"₹{closed['P&L total'].mean():,.0f}" if len(closed) else "—")
            if not closed.empty:
                ctrades = [{"exit_time": r["closed"], "pnl": r["P&L total"]} for _, r in closed.iterrows()]
                st.markdown("**Cumulative realized P&L (₹)**")
                st.plotly_chart(charts.equity_chart(ctrades, "pnl", "Cumulative P&L ₹"), width="stretch")
            st.dataframe(v.sort_values("opened", ascending=False), hide_index=True, width="stretch")
            st.download_button("⬇ Download CSV", v.to_csv(index=False), "combos.csv")
            pick = st.selectbox("Combo details", ["—"] + list(v["id"]))
            if pick != "—":
                st.json(next(c for c in combos if c.get("id") == pick))
    with tabs[1]:
        evs = st_.find("events")
        if not evs:
            st.info("No strategy events yet.")
        else:
            acts = st_.find("signal_actions")
            days = sorted({str(x.get("time", ""))[:10] for x in evs if x.get("time")}, reverse=True)
            f1, f2 = st.columns(2)
            day_pick = f1.multiselect("Days", days, default=days[:7])
            mode_pick = f2.selectbox("Mode", ["all", "paper", "live"], key="sigmode")
            sel = [x for x in evs if str(x.get("time", ""))[:10] in day_pick and mode_pick in ("all", x.get("mode"))]
            signals_panel(sel, combos, acts, key="history")
            e = pd.DataFrame(sel)
            if not e.empty:
                keep = [c for c in ["time", "kind", "direction", "trigger", "price", "sl", "target", "tp1", "rr", "reason",
                                    "pnl_points", "mode"] if c in e]
                st.download_button("⬇ Download events CSV", e[keep].sort_values("time", ascending=False).to_csv(index=False),
                                   "events.csv")
            rows = signal_view.signal_rows(sel, combos, acts)
            if rows:
                st.download_button("⬇ Download signals + option trades CSV", pd.DataFrame(rows).to_csv(index=False),
                                   "signals_with_trades.csv")
    with tabs[2]:
        if df.empty or (df["status"] == "CLOSED").sum() == 0:
            st.info("No closed combos yet.")
        else:
            c = df[df["status"] == "CLOSED"].copy()
            c["day"] = c["closed"].dt.date
            daily = c.groupby("day").agg(combos=("id", "count"), pnl=("P&L total", "sum"),
                                         wins=("P&L total", lambda x: (x > 0).sum()))
            st.plotly_chart(charts.daily_pnl_chart(daily), width="stretch")
            st.dataframe(daily.sort_index(ascending=False), width="stretch")


# ====================================================================================== page: backtest
NIFTY_LOT_SIZE = 65   # only used for the rupee estimate on the backtest page


def page_backtest():
    st.title("📈 Backtest – strategy on historical chart")
    s = S()
    src = st.radio("Data", ["Broker history (Upstox/Kite)", "TradingView CSV export", "Demo data (synthetic, no login)"],
                   horizontal=True)
    candles, rows, label = None, None, ""
    if src.startswith("Broker"):
        c1, c2 = st.columns([1, 3])
        days = c1.number_input("Calendar days of history", 5, 730, 90, step=5)
        c2.caption(f"1-minute candles of {s.bot.signal_symbol} from **{s.brokers.data_source}** are downloaded and "
                   f"resampled to the chart timeframe. Needs today's login for {s.brokers.data_source}.")
        if c1.button("Download history"):
            try:
                with st.spinner("Downloading 1-minute candles ... (about 10 s per 28 days)"):
                    from bot.data.candle import session_open_dt
                    from bot.live.runner import build_broker
                    b = build_broker(s.brokers.data_source, storage())
                    b.connect()
                    b.load_instruments()
                    inst = b.signal_instrument(s.bot.signal_symbol)
                    n = now_ist()
                    data = b.candles_1m(inst, session_open_dt(n - timedelta(days=int(days))), n)
                st.session_state["bt_hist"] = (data, f"{s.bot.signal_symbol} {days}d from {s.brokers.data_source}")
            except Exception as e:  # noqa
                st.error(f"Download failed: {e}")
        if "bt_hist" in st.session_state:
            candles, label = st.session_state["bt_hist"]
    elif src.startswith("TradingView"):
        st.caption("TradingView: open NSE:NIFTY with the indicator → ⋯ menu → **Export chart data**. If the file "
                   "contains the indicator's BUY/SELL columns, a bar-by-bar parity check is shown.")
        up = st.file_uploader("CSV file", type=["csv"])
        if up:
            from backtest.runner import load_csv
            tmp = ROOT / "data_cache" / "uploaded_tv.csv"
            tmp.parent.mkdir(exist_ok=True)
            tmp.write_bytes(up.getvalue())
            candles, rows = load_csv(tmp)
            label = up.name
    else:
        from tests.fakes import synthetic_1m
        c1, c2 = st.columns(2)
        dd = c1.number_input("Days", 10, 250, 60)
        seed = c2.number_input("Random seed", 1, 9999, 7)
        st.caption("Random-walk data only to try the dashboard – results mean nothing for the real market.")
        candles, label = synthetic_1m(int(dd), int(seed)), f"synthetic {dd}d seed {seed}"

    # The backtest always uses the saved settings (Settings page) - there are no separate backtest inputs.
    enabled = list(s.brokers.get("enabled") or [])
    lot_map = s.brokers.get("lots") or {}
    lots = max(1, int(sum(int(lot_map.get(b, 1)) for b in enabled))) if enabled else 1
    lot_size = NIFTY_LOT_SIZE
    with st.expander("Settings used by this backtest (edit them on the ⚙️ Settings page)", expanded=False):
        st.markdown(f"Strategy: logic **{s.strategy.strategy_version}** · all **Pine inputs** from Settings · chart timeframe **{s.strategy.chart_timeframe}m** · "
                    f"lots **{lots}** ({', '.join(f'{b}: {lot_map.get(b, 1)}' for b in enabled) or 'none enabled'}) × "
                    f"lot size {lot_size}")
        st.caption("₹ ≈ Nifty points × lots × lot size (a rough guide only: the option spread gains/loses less than 1:1 with Nifty). Option "
                   "premiums, strike/expiry selection, slippage and charges are not simulated: there is no historical "
                   "option-chain data.")
        with st.expander("Full strategy settings in use"):
            st.json(dataclasses.asdict(s.strategy))

    if candles and st.button("▶ Run backtest", type="primary"):
        from backtest.runner import run_backtest
        cfg = s.strategy
        with st.spinner(f"Running strategy on {len(candles):,} candles ..."):
            res = run_backtest(candles, cfg, rows, ROOT / "logs" / "backtest")
        st.session_state["bt_res"] = (res, cfg.chart_timeframe, label, lots * lot_size)

    if "bt_res" not in st.session_state:
        return
    res, tf, label, mult = st.session_state["bt_res"]
    trades = charts.trade_dicts(res["trades"])
    for t in trades:
        t["rupees"] = round((t.get("pnl_points") or 0) * mult, 0) if t.get("exit_time") else None
    stx = res["stats"]
    st.subheader(f"Results – {label}")
    closed = [t for t in trades if t.get("exit_time")]
    rs = [t.get("net_r") or 0 for t in closed]
    gross_w = sum(r for r in rs if r > 0)
    gross_l = -sum(r for r in rs if r < 0)
    m = st.columns(7)
    m[0].metric("Bars", f"{res['bars']:,}", f"{tf}m candles", delta_color="off", delta_arrow="off")
    m[1].metric("Trades", stx["trades"])
    m[2].metric("Win rate", f"{stx['win_rate']}%", f"{stx['wins']}W / {stx['losses']}L / {stx['breakeven']}BE", delta_color="off", delta_arrow="off")
    m[3].metric("Net R", f"{stx['net_r']:+.2f}")
    m[4].metric("Profit factor", f"{gross_w / gross_l:.2f}" if gross_l else "—")
    m[5].metric("Max drawdown", f"{charts.max_drawdown(rs):.2f} R")
    m[6].metric("≈ P&L", f"₹{sum(t['rupees'] or 0 for t in closed):,.0f}")
    if "parity" in res:
        p = res["parity"]
        (st.success if p["mismatched_bars"] == 0 else st.warning)(
            f"TradingView parity: TV buys {p['tv_buys']} / sells {p['tv_sells']} · Python buys {p['py_buys']} / "
            f"sells {p['py_sells']} · mismatched bars **{p['mismatched_bars']}**")
        if p["first_mismatches"]:
            st.dataframe(pd.DataFrame(p["first_mismatches"], columns=["bar time", "difference"]), hide_index=True)

    # ------------------------------------------------------------- chart
    bars = [{"t": c.time.isoformat(), "o": c.open, "h": c.high, "l": c.low, "c": c.close,
             "sh": d.get("protectedStrongHigh"), "sl": d.get("protectedStrongLow"), "eq": d.get("equilibrium")}
            for c, d in zip(res["feed"], res["diag"])]
    df = charts.bars_frame(bars)
    if df.empty:
        return
    days = sorted(df["t"].dt.date.unique())
    c1, c2, c3, c4 = st.columns([2, 3, 1, 1])
    view = c1.radio("View", ["Date range", "One trade"], horizontal=True)
    show_lv = c3.toggle("Structure levels", True)
    show_sl = c4.toggle("SL / target", True)
    if view == "One trade" and trades:
        names = [f"#{i + 1} {t['entry_time'][:16].replace('T', ' ')} {'BUY' if t['direction'] == 1 else 'SELL'} "
                 f"{t['trigger']} → {t.get('reason') or 'open'} {(t.get('pnl_points') or 0):+.1f} pts"
                 for i, t in enumerate(trades)]
        idx = c2.selectbox("Trade", range(len(trades)), format_func=lambda i: names[i], index=len(trades) - 1)
        t = trades[idx]
        a, b = charts.window_for(t, tf)
        sub = df[(df["t"] >= a - timedelta(days=4)) & (df["t"] <= b + timedelta(days=4))]
        fig = charts.price_chart(sub, trades, tf, show_lv, show_sl, height=620, xrange=(a, b))
        cols = st.columns(6)
        cols[0].metric("Direction", "BUY" if t["direction"] == 1 else "SELL", t["trigger"], delta_color="off", delta_arrow="off")
        cols[1].metric("Entry", f"{t['entry']:,.2f}")
        cols[2].metric("SL", f"{t['sl']:,.2f}", f"{abs(t['entry'] - t['sl']):.1f} pts", delta_color="off", delta_arrow="off")
        cols[3].metric("Target", f"{t['target']:,.2f}", f"R:R {t['rr']:.2f}", delta_color="off", delta_arrow="off")
        cols[4].metric("Exit", f"{t['exit']:,.2f}" if t.get("exit") else "open", t.get("reason") or None, delta_color="off", delta_arrow="off")
        cols[5].metric("Result", f"{(t.get('pnl_points') or 0):+.1f} pts", f"₹{t['rupees'] or 0:,.0f}")
    else:
        default = (days[max(0, len(days) - 10)], days[-1])
        rng = c2.slider("Dates shown", min_value=days[0], max_value=days[-1], value=default, format="DD MMM YY") \
            if len(days) > 1 else (days[0], days[0])
        sub = df[(df["t"].dt.date >= rng[0]) & (df["t"].dt.date <= rng[1])]
        tsub = [t for t in trades if rng[0] <= pd.Timestamp(t["entry_time"]).date() <= rng[1]
                or (t.get("exit_time") and rng[0] <= pd.Timestamp(t["exit_time"]).date() <= rng[1])]
        fig = charts.price_chart(sub, tsub, tf, show_lv, show_sl, height=620)
    st.plotly_chart(fig, width="stretch")
    st.caption("▲ BUY entry · ▼ SELL entry · ✕ exit (green = profit, red = loss) · dashed red/green = SL / target "
               "while the trade was open · brown/blue lines = protected strong high / low. Scroll to zoom, drag to pan.")

    # ------------------------------------------------------------- equity + tables
    e1, e2 = st.columns(2)
    with e1:
        st.markdown("**Equity curve (net R)**")
        st.plotly_chart(charts.equity_chart(trades), width="stretch")
    with e2:
        st.markdown("**Equity curve (≈ ₹)**")
        st.plotly_chart(charts.equity_chart(trades, "rupees", "≈ ₹"), width="stretch")
    if trades:
        tdf = pd.DataFrame(trades)
        tdf["side"] = tdf["direction"].map({1: "BUY", -1: "SELL"})
        for col in ("entry_time", "exit_time"):
            tdf[col] = tdf[col].map(lambda x: str(x)[:16].replace("T", " ") if x else None)
        cols = ["side", "trigger", "entry_time", "entry", "sl", "target", "tp1", "rr", "exit_time", "exit", "reason",
                "pnl_points", "net_r", "rupees"]
        t1, t2, t3 = st.tabs(["All trades", "By trigger / exit reason", "By month"])
        with t1:
            st.dataframe(tdf[cols].round(2), hide_index=True, width="stretch")
            st.download_button("⬇ Download trades CSV", tdf[cols].to_csv(index=False), "backtest_trades.csv")
        cl = tdf[tdf["exit_time"].notna()].copy()
        with t2:
            if not cl.empty:
                agg = dict(trades=("net_r", "count"), win_rate=("net_r", lambda x: round((x > 0).mean() * 100, 1)),
                           net_r=("net_r", "sum"), points=("pnl_points", "sum"), rupees=("rupees", "sum"))
                a, b = st.columns(2)
                a.dataframe(cl.groupby(["side", "trigger"]).agg(**agg).round(2), width="stretch")
                b.dataframe(cl.groupby("reason").agg(**agg).round(2), width="stretch")
        with t3:
            if not cl.empty:
                cl["month"] = pd.to_datetime(cl["exit_time"].astype(str).str[:7])
                mm = cl.groupby(cl["month"].dt.strftime("%Y-%m")).agg(
                    trades=("net_r", "count"), win_rate=("net_r", lambda x: round((x > 0).mean() * 100, 1)),
                    net_r=("net_r", "sum"), points=("pnl_points", "sum"), rupees=("rupees", "sum")).round(2)
                st.dataframe(mm, width="stretch")


# ====================================================================================== page: logs
def page_logs():
    st.title("📄 Logs")
    files = {"Bot log (logs/bot.log)": ROOT / "logs" / "bot.log",
             "Bot console (started from dashboard)": process.CONSOLE_LOG}
    c1, c2, c3 = st.columns([2, 1, 2])
    which = c1.selectbox("File", list(files))
    n = c2.number_input("Lines", 50, 5000, 300, step=50)
    flt = c3.text_input("Filter (text)", placeholder="e.g. ALERT, ERROR, Combo")
    txt = process.tail(files[which], int(n * (5 if flt else 1)))
    if flt:
        txt = "\n".join(l for l in txt.splitlines() if flt.lower() in l.lower())[-200_000:]
    st.button("↻ Refresh")
    st.code(txt or "(empty)", language="log")


# ====================================================================================== main
def main():
    if not check_password():
        return
    pages = {"🤖 Bot control": page_control, "⚙️ Settings": page_settings, "🔑 Login & connections": page_login,
             "📜 History": page_history, "📈 Backtest": page_backtest, "📄 Logs": page_logs}
    with st.sidebar:
        st.markdown("## 📈 Nexus SMC Bot")
        _oauth = bool(st.query_params.get("code") or st.query_params.get("request_token"))
        choice = st.radio("Page", list(pages), index=2 if _oauth else 0, label_visibility="collapsed")
        st.divider()
        try:
            doc, proc, age, running = bot_status()
            st.write(("🟢 Running" if running else "🔴 Stopped") +
                     (f" · {(doc.get('mode') or '').upper()}" if running else ""))
            for b in ("upstox", "zerodha"):
                lbl, ok, _ = token_state(b)
                st.caption(f"{'🟢' if ok else '🔴'} {b}: {lbl}")
            st_ = storage()
            st.caption("🟡 Local JSON storage" if isinstance(st_, LocalStorage) else
                       ("🟢 MongoDB" if st_.online else "🟠 MongoDB offline - auto-reconnecting"))
        except Exception as e:  # noqa
            st.caption(f"status unavailable: {e}")
        if not env("DASHBOARD_PASSWORD"):
            st.caption("⚠ No DASHBOARD_PASSWORD set – anyone who can reach this port can control the bot.")
    pages[choice]()


main()
