"""Read / write config/settings.yaml from the dashboard while keeping its comments and layout."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

from ..config import DEFAULT_SETTINGS, load_settings

LINE = re.compile(r"^(?P<ind>\s*)(?P<key>[A-Za-z0-9_]+):(?P<sp>[ \t]*)(?P<val>.*?)(?P<cmt>\s+#.*)?$")
GROUP = re.compile(r"^\s*#\s*===\s*(?P<name>.+?)\s*===\s*$")
YAML_WORDS = {"true", "false", "yes", "no", "on", "off", "null", "none", "~"}

Path_ = Tuple[str, ...]


def fmt_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(fmt_value(x) for x in v) + "]"
    s = "" if v is None else str(v)
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s) and s.lower() not in YAML_WORDS:
        return s
    return json.dumps(s)


def scan(text: str) -> Tuple[Dict[Path_, str], Dict[Path_, str]]:
    """-> ({path: inline comment}, {strategy path: Pine group name})"""
    comments: Dict[Path_, str] = {}
    groups: Dict[Path_, str] = {}
    stack: List[Tuple[int, str]] = []
    group = ""
    for line in text.splitlines():
        g = GROUP.match(line)
        if g:
            group = g.group("name")
            continue
        m = LINE.match(line)
        if not m or line.lstrip().startswith("#"):
            continue
        ind = len(m.group("ind"))
        while stack and stack[-1][0] >= ind:
            stack.pop()
        path = tuple(k for _, k in stack) + (m.group("key"),)
        if m.group("cmt"):
            comments[path] = m.group("cmt").strip().lstrip("#").strip()
        if path[0] in GROUPED and len(path) == 2:
            groups[path] = group
        if m.group("val").strip() == "":
            stack.append((ind, m.group("key")))
    return comments, groups


def update_text(text: str, updates: Dict[Path_, Any]) -> str:
    out = []
    stack: List[Tuple[int, str]] = []
    done = set()
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        nl = line[len(body):]
        m = LINE.match(body)
        if m and not body.lstrip().startswith("#"):
            ind = len(m.group("ind"))
            while stack and stack[-1][0] >= ind:
                stack.pop()
            path = tuple(k for _, k in stack) + (m.group("key"),)
            if m.group("val").strip() == "":
                stack.append((ind, m.group("key")))
            elif path in updates:
                sp = m.group("sp") or " "
                body = f"{m.group('ind')}{m.group('key')}:{sp}{fmt_value(updates[path])}{m.group('cmt') or ''}"
                done.add(path)
        out.append(body + nl)
    missing = set(updates) - done
    if missing:
        raise KeyError(f"settings keys not found in YAML: {sorted(missing)}")
    return "".join(out)


GROUPED = ("strategy", "v5", "sixm")       # sections whose keys are shown under "# === group ===" headings
STRATEGY_SECTIONS = DEFAULT_SETTINGS.with_name("strategy_sections.yaml")


def add_missing_sections(saved_text: str, default_text: str) -> str:
    """Append whole top-level sections (e.g. v5 / sixm added with the new strategies) that the saved copy lacks."""
    saved = yaml.safe_load(saved_text) or {}
    blocks, cur, out = {}, None, saved_text
    for ln in default_text.splitlines():
        m = LINE.match(ln)
        if m and not ln.lstrip().startswith("#") and not m.group("ind"):
            cur = m.group("key")
            blocks[cur] = [ln]
        elif cur and (ln.startswith((" ", "\t")) or not ln.strip()):
            blocks[cur].append(ln)
        else:
            cur = None
    nl = "\r\n" if "\r\n" in saved_text else "\n"
    for key, lines in blocks.items():
        if key not in saved:
            out = out.rstrip("\r\n") + nl + nl + nl.join(lines).rstrip() + nl
    return out


def add_missing_keys(saved_text: str, default_text: str) -> str:
    """Insert keys that exist in the repo's default YAML but not in an older saved copy (e.g. settings
    restored from MongoDB before a feature was added). Saved values are never changed. Top-level
    sections with one nesting level only, which is how settings.yaml is laid out."""
    saved = flatten(yaml.safe_load(saved_text) or {})
    dflt = flatten(yaml.safe_load(default_text) or {})
    saved_text = add_missing_sections(saved_text, default_text)
    saved = flatten(yaml.safe_load(saved_text) or {})
    missing = [p for p in dflt if p not in saved and len(p) == 2]
    if not missing:
        return saved_text
    lines = saved_text.splitlines(keepends=True)
    dlines = default_text.splitlines()

    def default_line(path):
        sect = None
        for ln in dlines:
            m = LINE.match(ln)
            if not m or ln.lstrip().startswith("#"):
                continue
            if not m.group("ind") and m.group("val").strip() == "":
                sect = m.group("key")
            elif sect == path[0] and m.group("key") == path[1] and m.group("ind"):
                return ln
        return None

    def find_line(path):  # index of a key's line in `lines`
        sect = None
        for i, ln in enumerate(lines):
            m = LINE.match(ln.rstrip("\r\n"))
            if not m or ln.lstrip().startswith("#"):
                continue
            if not m.group("ind") and m.group("val").strip() == "":
                sect = m.group("key")
            elif sect == path[0] and m.group("key") == path[1] and m.group("ind"):
                return i
        return None

    order = list(dflt)
    for path in missing:
        new_line = default_line(path)
        if new_line is None:
            continue
        idx = None
        for prev in reversed(order[:order.index(path)]):      # nearest earlier sibling already present
            if prev[0] == path[0] and (idx := find_line(prev)) is not None:
                break
        if idx is None:
            idx = next((i for i, ln in enumerate(lines) if ln.startswith(path[0] + ":")), None)
        if idx is None:
            continue
        if not lines[idx].endswith(("\n", "\r\n")):
            lines[idx] += "\n"
        lines.insert(idx + 1, new_line + "\n")
    return "".join(lines)


# Keys added after the first release. Older settings.yaml files (kept by the installer on update) get them
# inserted with values that reproduce the previous behaviour exactly (v7.4 logic, debit pairs).
NEW_KEYS = {
    "bot": (
        "  low_api_mode: true          # TESTING: fewer Upstox calls (candles only after a candle closes, one shared price request, SL/target check every 1.5 s, quiet back-off on rate limit). false = original behaviour",
    ),
    "strategy": (
        '  strategy_version: "v7.4"     # v7.4 = original logic | v8.0 = Strict Per-Trigger Lock | v8.7 = HTML-backtest sync | v9.2 = Trial v9.2 | v9.3 = Nexus v9.3',
        "  strictTriggerLock: true      # v8.0 only: no new FVG/IDM/OB/CHoCH while that same trigger's trade is running",
        "  enableTimeExit: true        # v9.2 only: close after maxTradeDuration bars (Pine v9.2 default false = pure swing)",
        "  enableLossHold: false       # v9.2 only: pause new entries after 2 consecutive losses (Pine v9.2 default true)",
        "  holdDurationHours: 2        # v9.2 only: pause length in hours (1 - 6)",
    ),
    "hedge": (
        "  sell_min_premium: 0         # SELL leg premium band (0 = no limit). The bot sells the richest option inside it",
        "  sell_max_premium: 55        # e.g. 55 -> sells the put/call whose premium is closest to 55 without going over",
        "  hedge_diff_min: 10          # Sell premium - hedge (buy) premium must be inside this range (0 = no limit)",
        "  hedge_diff_max: 15          # e.g. sell 52, range 10-15 -> hedge premium 37-42, strike beyond the sold one",
        "  min_days_to_expiry: 7       # expiry_mode = min_days: first weekly/monthly expiry with at least this many days left (>= 2)",
        "  max_days_to_expiry: 0       # expiry_mode = min_days: and at most this many (0 = no limit)",
        "  strike_mode: atm_offset      # atm_offset = sell ATM / up to sell_otm_points OTM + hedge hedge_otm_points OTM | premium_band = sell <= premium + hedge by premium gap",
        "  sell_otm_points: 50         # atm_offset: sold leg = ATM or up to this many points OTM (0 = ATM only)",
        "  hedge_otm_points: 200       # atm_offset: hedge leg strike = ATM -/+ this (PUT below / CALL above) -> width 150-200",
        "  atm_sell_strike_rule: ends_with_00 # atm_offset: sold strike must end with any | ends_with_00 | ends_with_50",
        "  atm_buy_strike_rule: ends_with_50  # atm_offset: hedge strike must end with any | ends_with_00 | ends_with_50 (nearest to the hedge distance)",
        "  atm_sell_min_premium: 0     # atm_offset: sold leg premium must be >= this (0 = no limit)",
        "  atm_sell_max_premium: 0     # atm_offset: sold leg premium must be <= this (0 = no limit)",
        "  hedge_min_premium: 0        # BUY (hedge) leg premium must be >= this, else the trade is skipped (0 = no limit)",
        "  hedge_max_premium: 0        # BUY (hedge) leg premium must be <= this, else the trade is skipped (0 = no limit)",
    ),
}
NEW_KEYS.setdefault("bot", ())
NEW_KEYS["bot"] = tuple(NEW_KEYS["bot"]) + (
    "  setup_alerts: true          # Nexus v9.3: Telegram alert on CHoCH direction change and READY FOR TRADE (no orders)",
)
NEW_KEYS["hedge"] += (
    "  tp1_book_half: true         # Nexus: at TP1 exit half the lots of BOTH legs, rest runs with SL at entry (needs 2+ lots). false = only trail the SL",
)
NEW_KEYS["brokers"] = NEW_KEYS.get("brokers", ()) + (
    "  nexus_brokers: []           # brokers for Nexus orders, e.g. [zerodha]. [] = every broker in `enabled`",
    "  v5_brokers: []              # brokers for Direction V5 orders. [] = every broker in `enabled`",
    "  sixm_brokers: []            # brokers for Six-Monthly orders. [] = every broker in `enabled`",
)
NEW_KEYS["sixm"] = (
    "  strike_mode: itm_round      # itm_round (Pine: CE = spot rounded down, PE = spot rounded up to itm_step) | atm_offset",
    "  itm_step: 1000              # itm_round: round-figure step (Pine \"Round-Figure ITM Step\")",
)
NEW_STRATEGY_KEYS = NEW_KEYS["strategy"]   # kept for backwards compatibility
# Hedge keys of the old debit/credit pair modes - no longer used, removed from older settings files.
LEGACY_KEYS = {"hedge": ("pair_mode", "range_min", "range_max", "credit_min", "credit_max",
                         "buy_min_premium", "buy_max_premium", "max_bid_ask_spread")}
NL = chr(10)


def drop_legacy_keys(text: str) -> str:
    """Remove LEGACY_KEYS lines from a settings.yaml text (one-line scalar keys only, which is all they are)."""
    out, sect = [], None
    for ln in text.splitlines(keepends=True):
        m = LINE.match(ln.rstrip("\r\n"))
        if m and not ln.lstrip().startswith("#"):
            if not m.group("ind"):
                sect = m.group("key")
            elif m.group("key") in LEGACY_KEYS.get(sect, ()):
                continue
        out.append(ln)
    return "".join(out)


def ensure_new_keys(path: Path = DEFAULT_SETTINGS) -> bool:
    """Insert NEW_KEYS missing from an older settings.yaml and drop LEGACY_KEYS. Saved values are never changed."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    default = "".join(f"{sec}:" + NL + NL.join(lines) + NL for sec, lines in NEW_KEYS.items())
    if STRATEGY_SECTIONS.exists():          # new strategy sections (v5 / sixm) for settings saved before they existed
        text = add_missing_sections(text, STRATEGY_SECTIONS.read_text(encoding="utf-8"))
    merged = drop_legacy_keys(add_missing_keys(text, default))
    if merged == path.read_text(encoding="utf-8"):
        return False
    path.write_text(merged, encoding="utf-8")
    load_settings(path)  # validate
    return True


def read_raw(path: Path = DEFAULT_SETTINGS) -> Tuple[dict, str]:
    text = Path(path).read_text(encoding="utf-8")
    return yaml.safe_load(text) or {}, text


def flatten(d: dict, prefix: Path_ = ()) -> Dict[Path_, Any]:
    out: Dict[Path_, Any] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(flatten(v, prefix + (k,)))
        else:
            out[prefix + (k,)] = v
    return out


def save(updates: Dict[Path_, Any], path: Path = DEFAULT_SETTINGS) -> Path:
    """Write changed values, validate with the real loader, keep a backup. Raises on invalid settings."""
    path = Path(path)
    _, text = read_raw(path)
    new = update_text(text, updates)
    backup = path.with_name("settings.backup.yaml")
    shutil.copyfile(path, backup)
    path.write_text(new, encoding="utf-8")
    try:
        load_settings(path)
    except Exception:
        shutil.copyfile(backup, path)
        raise
    return backup
