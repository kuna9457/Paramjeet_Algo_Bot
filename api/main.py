"""uvicorn api.main:app --host 127.0.0.1 --port 8000     (from the nexus_smc_bot folder)"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from bot.config import DEFAULT_SETTINGS, ROOT, env, load_preset, load_settings
from bot.data.candle import now_ist
from bot.services.tokens import save_token
from bot.ui import charts, process, settings_io, signal_view

from bot.live import brokers_for
from bot.services.notifier import Notifier

from . import auth, data, schema

load_settings()                                    # also loads .env


@asynccontextmanager
async def _life(_):
    threading.Thread(target=data.sampler, daemon=True).start()
    yield


app = FastAPI(title="Nexus SMC API", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_life)
app.add_middleware(CORSMiddleware, allow_origins=auth.origins(), allow_methods=["GET", "POST", "PUT"],
                   allow_headers=["Authorization", "Content-Type", "X-Requested-With"], max_age=600)
USER, ADMIN, BROKER = [Depends(auth.user)], [Depends(auth.admin)], [Depends(auth.broker_admin)]
BROKERS = ("upstox", "zerodha")


@app.exception_handler(ValueError)
def _bad(_, e):
    return JSONResponse({"detail": str(e)}, 400)


# ---------------------------------------------------------------- login
class Pw(BaseModel):
    password: str


@app.post("/api/login")
def login(b: Pw, request: Request, response: Response):
    role = auth.login(b.password, request, response)
    # a frontend on another site cannot use our cookie (browsers block it), so an allowed one gets a token
    cross = request.headers.get("origin") in auth.origins()
    return {"role": role, **({"token": auth.make_token(role)} if cross else {})}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(role: str = Depends(auth.user)):
    return {"role": role, "control": role == "admin" and auth.control_on(), "demo": data.demo()}


# ---------------------------------------------------------------- read
@app.get("/api/overview", dependencies=USER)
def overview():
    s, st, b, t = load_settings(), data.storage(), data.bot_state(), data.today()
    combos = data.coll("combos")
    opened = [c for c in combos if c.get("status") in signal_view.OPEN_STATUSES]
    evs = [e for e in data.coll("events") if str(e.get("time", "")).startswith(t)]
    today_c = [{**c, "mode": data.mode_of(c)} for c in combos if signal_view.active_between(c, t, t)]
    online = getattr(st, "online", None)
    return {"day": t, "bot": b, "market_open": data.market_open(), "pnl": data.day_pnl(), "series": data.pnl_series(),
            "funds": data.funds(), "open": opened, "today": sorted(today_c, key=lambda c: str(c.get("opened_at")), reverse=True),
            "signals": signal_view.signal_rows(evs, combos, data.coll("signal_actions")),
            "storage": "local" if online is None else "mongo" if online else "mongo-offline",
            "brokers": {x: {**data.token_state(x), "enabled": x in (s.brokers.enabled or [])} for x in BROKERS},
            "data_source": s.brokers.data_source, "lots": s.brokers.lots, "default_mode": s.bot.mode,
            "version": s.strategy.strategy_version}


@app.get("/api/signals", dependencies=USER)
def signals(days: int = 30):
    since = (now_ist().date() - timedelta(days=max(0, min(days, 3650)))).isoformat()
    evs = [e for e in data.coll("events") if str(e.get("time", "")) >= since]
    acts, combos = data.coll("signal_actions"), data.coll("combos")
    by = {a.get("id"): a for a in acts}
    rows = signal_view.signal_rows(evs, combos, acts)
    ent = sorted((e for e in evs if e.get("kind") == "ENTRY"), key=lambda x: str(x.get("time")), reverse=True)
    for r, e in zip(rows, ent):                    # signal_rows uses the same order
        a = by.get(signal_view.action_id(e))
        c = signal_view.find_combo(e, combos, a)
        r["timeline"] = signal_view.timeline(c or {}, e, a)
        r["legs"] = signal_view.leg_rows(c) if c else []
        r["candidates"] = (a or {}).get("top_candidates") or []
    other = sorted((e for e in evs if e.get("kind") != "ENTRY"), key=lambda x: str(x.get("time")), reverse=True)
    return {"rows": rows, "events": other[:300]}


@app.get("/api/history", dependencies=USER)
def history():
    out = [{**c, "mode": data.mode_of(c), "total": data.total(c) if c.get("pnl") else None,
            "leg_rows": signal_view.leg_rows(c)} for c in data.coll("combos")]
    return sorted(out, key=lambda c: str(c.get("opened_at")), reverse=True)


@app.get("/api/broker-account", dependencies=USER)
def broker_account():
    return data.storage().find_one("broker_sync", {"id": "live"}) or {}


@app.get("/api/chart", dependencies=USER)
def chart():
    d = data.cached("chart", 5, lambda: data.storage().find_one("chart", {"id": "live"})) or {}
    bars = d.get("bars") or []
    t0 = str(bars[0]["t"])[:10] if bars else ""
    b = data.bot_state()
    return {"tf": d.get("tf"), "updated_at": d.get("updated_at"), "bars": bars,
            "events": [e for e in data.coll("events") if str(e.get("time", "")) >= t0] if bars else [],
            "position": b.get("position") if b["running"] else None}


IMPORTANT = ("ALERT", "WARNING", "ERROR", "Traceback", "ombo", "ENTRY", "EXIT", "rder", "KILL", "ogin", "stopped",
             "started", "Warm-up", "connected")


@app.get("/api/logs", dependencies=USER)
def logs(file: str = "bot", lines: int = 200, important: bool = False, q: str = ""):
    path = {"console": process.CONSOLE_LOG, "v5": ROOT / "logs" / "bot_v5.log",
            "sixm": ROOT / "logs" / "bot_sixm.log"}.get(file, ROOT / "logs" / "bot.log")
    lines = max(1, min(lines, 3000))
    ls = process.tail(path, 5000 if important or q else lines).splitlines()
    if important:
        ls = [x for x in ls if any(k in x for k in IMPORTANT)]
    if q:
        ls = [x for x in ls if q.lower() in x.lower()]
    return {"lines": ls[-lines:][::-1]}


# ---------------------------------------------------------------- bot control (same functions Streamlit uses)
class Start(BaseModel):
    mode: str
    confirm: str = ""
    strategy: str = "nexus"


def _strategy(name: str) -> str:
    if name not in process.STRATEGIES:
        raise HTTPException(404, "Unknown strategy")
    return name


@app.post("/api/bot/start", dependencies=ADMIN)
def bot_start(b: Start):
    k = _strategy(b.strategy)
    if b.mode == "live" and b.confirm != "LIVE":
        raise HTTPException(400, "Type LIVE to start live trading")
    if process.KILL_FILE.exists():
        raise HTTPException(409, "Clear the kill switch first")
    st = data.bot_state(k)
    if st["running"]:
        raise HTTPException(409, "The bot is already running")
    rec = process.info(k)
    if rec and st.get("last_state") in ("STOPPED", "KILLED") and st.get("pid") == rec.get("pid"):
        process.force_stop(data.storage(), k)
    try:
        rec = process.start(b.mode, k)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    data.clear_cache()
    return rec


@app.post("/api/bot/stop", dependencies=ADMIN)
def bot_stop(force: bool = False, strategy: str = "nexus"):
    k = _strategy(strategy)
    if force:
        process.force_stop(data.storage(), k)
    else:
        process.request_stop(k)
    data.clear_cache()
    return {"ok": True}


@app.get("/api/strategies", dependencies=USER)
def strategies():
    """The three strategy bots side by side: status, open combos, today's P&L, recent strategy events."""
    from bot.hedge.broker_sync import strategy_of
    t = data.today()
    combos = data.coll("combos")
    evs = data.coll("strategy_events")
    out = []
    for k in process.STRATEGIES:
        b = data.bot_state(k)
        mine = [c for c in combos if strategy_of(c) == k]
        opened = [c for c in mine if c.get("status") in signal_view.OPEN_STATUSES]
        closed = [c for c in mine if signal_view.closed_on(c, t)]
        mtm = (b.get("mtm") or {}) if b["running"] else {}
        recent = sorted((e for e in evs if e.get("strategy") == k and e.get("kind") != "ORDER"),
                        key=lambda e: str(e.get("logged_at")), reverse=True)[:25]
        out.append({"key": k, "label": schema.STRATEGY_LABELS[k], "bot": b, "open": opened,
                    "today": {"realized": sum(map(data.total, closed)), "closed": len(closed),
                              "open_pnl": sum(sum(v.values()) for v in mtm.values())},
                    "trades": sorted(({**c, "total": data.total(c) if c.get("pnl") else None} for c in mine),
                                     key=lambda c: str(c.get("opened_at")), reverse=True)[:20],
                    "events": recent})
    return {"strategies": out, "market_open": data.market_open(), "kill": process.KILL_FILE.exists()}


class Kill(BaseModel):
    on: bool
    confirm: str = ""


@app.post("/api/bot/kill", dependencies=ADMIN)
def bot_kill(b: Kill):
    if b.on and b.confirm != "KILL":
        raise HTTPException(400, "Type KILL to square off everything")
    process.kill_switch(b.on)
    return {"ok": True}


# ---------------------------------------------------------------- settings
def _push():
    data.storage().upsert("config", {"id": "settings"}, {"id": "settings", "saved_at": now_ist().isoformat(),
                                                         "text": DEFAULT_SETTINGS.read_text(encoding="utf-8")})


@app.get("/api/settings", dependencies=USER)
def settings():
    from bot.hedge.expiry import expiry_options, load_expiry_list
    try:                                            # adds the v5 / sixm sections to settings saved before they existed
        if settings_io.ensure_new_keys():
            _push()
    except Exception:  # noqa
        pass
    raw, text = settings_io.read_raw()
    comments, groups = settings_io.scan(text)
    out = []
    for p, v in settings_io.flatten(raw).items():
        key = ".".join(p)
        if p[0] not in schema.SECTION_TITLES:
            continue
        titles = (schema.PINE_TITLES if p[0] == "strategy" else schema.HEDGE_TITLES if p[0] == "hedge"
                  else schema.SECTION_LABELS.get(p[0], {}))
        label = titles.get(p[-1], p[-1].replace("_", " ").capitalize())
        if p[:2] == ("brokers", "lots"):
            label = f"Lots on {p[-1]}"
        kind = ("multi" if key in schema.MULTI else "choice" if key in schema.CHOICES else "bool" if isinstance(v, bool)
                else "int" if isinstance(v, int) else "float" if isinstance(v, float) else "text")
        out.append({"key": key, "section": p[0], "group": groups.get(p, ""), "label": label, "help": comments.get(p, ""),
                    "kind": kind, "value": v, "options": schema.MULTI.get(key) or schema.CHOICES.get(key)})
    try:
        exp = expiry_options(load_expiry_list(data.storage()), now_ist().date())
    except Exception:  # noqa
        exp = []
    return {"sections": schema.SECTION_TITLES, "items": out, "expiries": exp, "expiry_modes": schema.EXPIRY_AUTO,
            "backup": DEFAULT_SETTINGS.with_name("settings.backup.yaml").exists(), "versions": schema.STRATEGY_VERSIONS}


class Changes(BaseModel):
    changes: dict


def _typed(old, new, key):
    if key in schema.MULTI:
        if not isinstance(new, list) or any(x not in schema.MULTI[key] for x in new):
            raise ValueError(f"{key}: invalid choice")
        return new
    if key in schema.CHOICES:
        hit = [o for o in schema.CHOICES[key] if str(o) == str(new)]
        if not hit:
            raise ValueError(f"{key}: invalid choice")
        return hit[0]
    if isinstance(old, bool):
        if not isinstance(new, bool):
            raise ValueError(f"{key}: must be on / off")
        return new
    if isinstance(old, (int, float)):
        try:
            f = float(new)
        except (TypeError, ValueError):
            raise ValueError(f"{key}: must be a number")
        if f != f or abs(f) > 1e9:
            raise ValueError(f"{key}: must be a number")
        if isinstance(old, int):
            return int(f) if f == int(f) else f
        return f
    if "\n" in str(new) or len(str(new)) > 200:
        raise ValueError(f"{key}: invalid text")
    return str(new)


@app.put("/api/settings", dependencies=ADMIN)
def settings_save(b: Changes):
    flat = settings_io.flatten(settings_io.read_raw()[0])
    ch = {}
    for k, v in b.changes.items():
        p = tuple(k.split("."))
        if p not in flat or p[0] not in schema.SECTION_TITLES:
            raise ValueError(f"Unknown setting {k}")
        nv = _typed(flat[p], v, k)
        # decimals only where they make sense (premium limits are stored as 0 but may be 12.5)
        if isinstance(flat[p], int) and isinstance(nv, float) and not (k.startswith("hedge.") and "premium" in k):
            raise ValueError(f"{k}: must be a whole number")
        if k.startswith("brokers.lots.") and nv < 1:
            raise ValueError(f"{k}: must be at least 1")
        if nv != flat[p] and not (nv == "" and flat[p] is None):
            ch[p] = nv
    if ch:
        settings_io.save(ch)
        _push()
    return {"saved": [f"{'.'.join(p)} = {settings_io.fmt_value(v)}" for p, v in ch.items()]}


@app.post("/api/settings/restore", dependencies=ADMIN)
def settings_restore():
    bk = DEFAULT_SETTINGS.with_name("settings.backup.yaml")
    if not bk.exists():
        raise HTTPException(404, "No earlier settings saved")
    load_settings(bk)
    shutil.copyfile(bk, DEFAULT_SETTINGS)
    _push()
    return {"ok": True}


@app.post("/api/settings/preset/{ver}", dependencies=ADMIN)
def settings_preset(ver: str):
    if ver not in schema.STRATEGY_VERSIONS:
        raise HTTPException(404, "Unknown version")
    flat = settings_io.flatten(settings_io.read_raw()[0])
    ch = {("strategy", k): v for k, v in load_preset(ver).items() if ("strategy", k) in flat and flat[("strategy", k)] != v}
    if ch:
        settings_io.save(ch)
        _push()
    return {"changed": len(ch)}


# ---------------------------------------------------------------- brokers
def _broker(name):
    if name not in BROKERS:
        raise HTTPException(404, "Unknown broker")
    from bot.live.runner import build_broker
    return build_broker(name, data.storage())


@app.get("/api/brokers")
def brokers(role: str = Depends(auth.user)):
    from bot.brokers.upstox import UpstoxBroker
    s, out = load_settings(), []
    for n in BROKERS:
        key, sec = (env("UPSTOX_API_KEY"), env("UPSTOX_API_SECRET")) if n == "upstox" else (env("KITE_API_KEY"), env("KITE_API_SECRET"))
        red = env("UPSTOX_REDIRECT_URI") if n == "upstox" else "-"
        ready, url = bool(key and sec and red), ""
        if ready:
            try:
                if n == "upstox":
                    url = UpstoxBroker.login_url(key, red)
                else:
                    from bot.brokers.zerodha import ZerodhaBroker
                    url = ZerodhaBroker.login_url(key)
            except Exception:  # noqa
                pass
        out.append({"name": n, **data.token_state(n), "enabled": n in (s.brokers.enabled or []), "configured": ready,
                    "data_source": s.brokers.data_source == n, "login_url": url, "lots": (s.brokers.lots or {}).get(n),
                    "keys": {f: {"set": bool(env(f)), "hint": _hint(f)} for f in KEY_FIELDS[n]}})
    return out


# ---------------------------------------------------------------- per strategy: broker(s) and Telegram bot
def _strategy_setup(k: str) -> dict:
    s, u = load_settings(), k.upper()
    token, chat = env(f"TELEGRAM_BOT_TOKEN_{u}"), env(f"TELEGRAM_CHAT_ID_{u}")
    return {"key": k, "label": schema.STRATEGY_LABELS[k], "brokers": list(s.brokers.get(f"{k}_brokers") or []),
            "uses": brokers_for.chosen(s.brokers, k), "telegram": {"own": bool(token and chat), "chat_id": chat,
                                                                  "token_set": bool(token)}}


@app.get("/api/strategy-setup", dependencies=BROKER)
def strategy_setup():
    return [_strategy_setup(k) for k in process.STRATEGIES]


class Setup(BaseModel):
    brokers: list | None = None
    token: str = ""
    chat_id: str = ""
    use_common: bool = False


@app.put("/api/strategy-setup/{k}", dependencies=BROKER)
def strategy_setup_save(k: str, b: Setup):
    """Brokers go to settings.yaml, the Telegram token and chat id to the server .env. Empty = keep the saved value."""
    import os
    import re
    from dotenv import set_key, unset_key
    _strategy(k)
    token, chat, u = b.token.strip(), b.chat_id.strip(), k.upper()
    if token and not re.fullmatch(r"\d{5,20}:[A-Za-z0-9_\-]{20,100}", token):
        raise ValueError("That is not a Telegram bot token (BotFather gives one like 123456:ABC...)")
    if chat and not re.fullmatch(r"-?\d{3,20}|@[A-Za-z0-9_]{5,64}", chat):
        raise ValueError("Chat id must be a number (groups start with -) or @channelname")
    if b.brokers is not None:
        if any(x not in BROKERS for x in b.brokers):
            raise ValueError("Unknown broker")
        new = [x for x in BROKERS if x in b.brokers]
        if new != list(load_settings().brokers.get(f"{k}_brokers") or []):
            settings_io.ensure_new_keys(DEFAULT_SETTINGS)      # settings saved before this option existed
            settings_io.save({("brokers", f"{k}_brokers"): new})
            _push()
    envp = ROOT / ".env"
    if (token or chat or b.use_common) and not envp.exists():
        envp.touch(mode=0o600)
    for name, v in ((f"TELEGRAM_BOT_TOKEN_{u}", token), (f"TELEGRAM_CHAT_ID_{u}", chat)):
        if b.use_common:
            unset_key(str(envp), name)
            os.environ.pop(name, None)
        elif v:
            set_key(str(envp), name, v, quote_mode="never")
            os.environ[name] = v
    data.clear_cache()
    return _strategy_setup(k)


@app.post("/api/strategy-setup/{k}/test", dependencies=BROKER)
def strategy_setup_test(k: str):
    import requests
    _strategy(k)
    n = Notifier.for_strategy(True, k)
    if not n.enabled:
        raise HTTPException(400, "No Telegram bot saved")
    try:
        r = requests.post(f"https://api.telegram.org/bot{n.token}/sendMessage", timeout=10,
                          json={"chat_id": n.chat_id, "text": f"✅ Test: {schema.STRATEGY_LABELS[k]} alerts come here."})
        body = r.json()
    except Exception:  # noqa - the error text would contain the token
        raise HTTPException(400, "Could not reach Telegram")
    if not body.get("ok"):
        raise HTTPException(400, f"Telegram refused: {body.get('description', 'unknown error')}")
    return {"text": "Test message sent"}


class Tok(BaseModel):
    url: str


KEY_FIELDS = {"upstox": ("UPSTOX_API_KEY", "UPSTOX_API_SECRET", "UPSTOX_REDIRECT_URI"),
              "zerodha": ("KITE_API_KEY", "KITE_API_SECRET")}
SECRET_FIELDS = ("UPSTOX_API_SECRET", "KITE_API_SECRET")


def _hint(f: str) -> str:
    """Enough to recognise a value, never the secret itself."""
    v = env(f)
    if not v:
        return ""
    if f.endswith("REDIRECT_URI"):
        return v
    return ("•••• " + v[-4:]) if f not in SECRET_FIELDS and len(v) > 8 else "••••"


class Keys(BaseModel):
    values: dict


@app.put("/api/brokers/{name}/keys", dependencies=BROKER)
def broker_keys(name: str, b: Keys):
    """Save new API key / secret / redirect URL into the server .env. Empty = keep the saved value."""
    import os
    import re
    from dotenv import set_key
    if name not in BROKERS:
        raise HTTPException(404, "Unknown broker")
    new = {k: str(v).strip() for k, v in b.values.items() if str(v or "").strip()}
    for k, v in new.items():
        if k not in KEY_FIELDS[name]:
            raise ValueError(f"Unknown field {k}")
        if k.endswith("REDIRECT_URI"):
            if not re.fullmatch(r"https://[A-Za-z0-9.\-]+(:\d+)?(/[A-Za-z0-9._~/\-]*)?", v):
                raise ValueError("Redirect URL must be a plain https:// address")
        elif not re.fullmatch(r"[A-Za-z0-9\-_]{4,128}", v):
            raise ValueError(f"{k} has invalid characters")
    if not new:
        raise ValueError("Nothing to save")
    envp = ROOT / ".env"
    if not envp.exists():
        envp.touch(mode=0o600)
    for k, v in new.items():
        set_key(str(envp), k, v, quote_mode="never")
        os.environ[k] = v
    if "UPSTOX_API_KEY" in new:          # the old login token belongs to the old app
        data.storage().upsert("tokens", {"broker": "upstox"}, {"broker": "upstox", "token": "", "day": "",
                                                              "saved_at": now_ist().isoformat()})
    data.clear_cache()
    return {"saved": sorted(new), "note": "Log in again with the new app. Restart the bot (Stop, Start) so it uses the new login."}


@app.post("/api/brokers/{name}/token", dependencies=BROKER)
def broker_token(name: str, b: Tok):
    if name not in BROKERS:
        raise HTTPException(404, "Unknown broker")
    raw, param = b.url.strip(), "code" if name == "upstox" else "request_token"
    code = parse_qs(urlparse(raw).query).get(param, [raw])[0]
    try:
        if name == "upstox":
            from bot.brokers.upstox import UpstoxBroker
            tok = UpstoxBroker.exchange_code(env("UPSTOX_API_KEY"), env("UPSTOX_API_SECRET"), env("UPSTOX_REDIRECT_URI"), code)
        else:
            from bot.brokers.zerodha import ZerodhaBroker
            tok = ZerodhaBroker.exchange_request_token(env("KITE_API_KEY"), env("KITE_API_SECRET"), code)
    except Exception as e:  # noqa
        raise HTTPException(400, f"Login failed: {e}"[:400])
    save_token(data.storage(), name, tok)
    data.clear_cache()
    return {"ok": True}


@app.post("/api/brokers/{name}/test", dependencies=BROKER)
def broker_test(name: str):
    try:
        b = _broker(name)
        b.connect()
        feed = load_settings().brokers.data_source
        if name != feed:                  # order-only broker: asking it for a price needs a paid data plan
            return {"text": f"Connected. Used for orders only; prices come from {feed}."}
        inst = b.signal_instrument("NIFTY_SPOT")
        return {"text": f"Connected. NIFTY {b.ltp([inst]).get(inst.key)}"}
    except HTTPException:
        raise
    except Exception as e:  # noqa
        raise HTTPException(400, f"Connection failed: {e}"[:400])


@app.post("/api/expiries/refresh", dependencies=ADMIN)
def expiries():
    from bot.hedge.expiry import save_expiry_list
    s = load_settings()
    try:
        b = _broker(s.brokers.data_source)
        b.connect()
        b.load_instruments()
        save_expiry_list(data.storage(), s.bot.signal_symbol, b.option_expiries())
    except Exception as e:  # noqa
        raise HTTPException(400, f"Could not fetch expiries: {e}"[:400])
    return {"ok": True}


# ---------------------------------------------------------------- option scan (no orders) / backtest
@app.post("/api/scan/{side}", dependencies=ADMIN)
def scan(side: str):
    from bot.hedge.expiry import expiry_for
    from bot.hedge.scanner import find_pair, range_text, strike_window
    s = load_settings()
    H = s.hedge
    try:
        b = _broker(s.brokers.data_source)
        b.connect()
        b.load_instruments()
        exp, note = expiry_for(b.option_expiries(), H, now_ist().date())
        if not exp:
            return {"note": note or "No valid expiry", "pairs": []}
        inst = b.signal_instrument(s.bot.signal_symbol)
        ref = b.ltp([inst]).get(inst.key)
        if not ref:
            raise RuntimeError("no Nifty price from the broker")
        _, strikes = strike_window(ref, int(H.strike_step), int(H.strike_scan_width))
        chain = b.option_chain(exp, strikes)
        _, m = find_pair(1 if side.upper() == "BUY" else -1, chain, ref, H)
    except Exception as e:  # noqa
        raise HTTPException(400, f"Scan failed: {e}"[:400])
    return {"ref": ref, "expiry": exp.isoformat(), "rules": range_text(H), "note": note, "quotes": len(chain),
            "pairs": [{"sell": f"{int(p.sell.strike)} {p.sell.opt_type}", "sell_ltp": p.sell.ltp, "sell_spread": p.sell.spread,
                       "buy": f"{int(p.buy.strike)} {p.buy.opt_type}", "buy_ltp": p.buy.ltp, "buy_spread": p.buy.spread,
                       "net": round(p.net, 2)} for p in m[:10]]}


BT = {"state": "idle"}
_bt_lock = threading.Lock()


class Bt(BaseModel):
    source: str = "broker"
    days: int = 60


def _bt_run(source: str, days: int):
    try:
        from backtest.runner import run_backtest
        s = load_settings()
        if source == "demo":
            from tests.fakes import synthetic_1m
            candles = synthetic_1m(days, 7)
        else:
            from bot.data.candle import session_open_dt
            b = _broker(s.brokers.data_source)
            b.connect()
            b.load_instruments()
            n = now_ist()
            candles = b.candles_1m(b.signal_instrument(s.bot.signal_symbol), session_open_dt(n - timedelta(days=days)), n)
        if not candles:
            raise RuntimeError("no candles received")
        res = run_backtest(candles, s.strategy, None, ROOT / "logs" / "backtest")
        tr = charts.trade_dicts(res["trades"])
        rs = [t.get("net_r") or 0 for t in tr if t.get("exit_time")]
        win, loss = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
        BT.update(state="done", result={"stats": res["stats"], "bars": res["bars"], "trades": tr,
                  "label": f"{source} {days} days · {s.strategy.strategy_version} · {s.strategy.chart_timeframe}m",
                  "profit_factor": round(win / loss, 2) if loss else None, "max_dd": charts.max_drawdown(rs)})
    except Exception as e:  # noqa
        BT.update(state="error", error=str(e)[:400])


@app.post("/api/backtest", dependencies=ADMIN)
def backtest(b: Bt):
    n = now_ist()
    if n.weekday() < 5 and 9 <= n.hour < 16:
        raise HTTPException(409, "Backtests are blocked 09:00-16:00 on trading days so they cannot slow the bot")
    if b.source not in ("broker", "demo") or not 10 <= b.days <= 365:
        raise ValueError("days must be 10 - 365")
    with _bt_lock:
        if BT["state"] == "running":
            raise HTTPException(409, "A backtest is already running")
        BT.clear()
        BT["state"] = "running"
    threading.Thread(target=_bt_run, args=(b.source, b.days), daemon=True).start()
    return {"ok": True}


@app.get("/api/backtest", dependencies=USER)
def backtest_result():
    return BT


# ---------------------------------------------------------------- strategy history (performance page)
PERF: dict = {"proc": None}
_perf_lock = threading.Lock()


def _perf_state() -> str:
    p = PERF["proc"]
    if p is None:
        return "idle"
    code = p.poll()
    return "running" if code is None else "idle" if code == 0 else "error"


@app.get("/api/performance", dependencies=USER)
def performance():
    from bot.services import journal
    try:
        doc = json.loads(journal.FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    return {"state": _perf_state(), "history": doc, "tp1_half": bool(load_settings().hedge.tp1_book_half)}


@app.post("/api/performance/rebuild", dependencies=ADMIN)
def performance_rebuild():
    n = now_ist()
    if n.weekday() < 5 and 9 <= n.hour < 16:
        raise HTTPException(409, "History can be rebuilt after 16:00 or before 09:00, so it cannot slow the bot")
    with _perf_lock:
        if _perf_state() == "running":
            raise HTTPException(409, "History is already being rebuilt")
        low = (lambda: os.nice(10)) if hasattr(os, "nice") else None
        PERF["proc"] = subprocess.Popen([sys.executable, "-m", "bot.services.journal"], cwd=str(ROOT), preexec_fn=low)
    return {"ok": True}


# ---------------------------------------------------------------- built React app (frontend/dist next to this folder)
DIST = (ROOT.parent / "frontend" / "dist").resolve()


@app.get("/{path:path}")
def site(path: str):
    if path.startswith("api/"):
        raise HTTPException(404, "Not found")
    f = (DIST / path).resolve()
    if path and f.is_relative_to(DIST) and f.is_file():
        return FileResponse(f)
    if (DIST / "index.html").exists():
        return FileResponse(DIST / "index.html", headers={"Cache-Control": "no-cache"})
    raise HTTPException(404, "Frontend is not built")
