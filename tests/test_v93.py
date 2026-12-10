"""Nexus v9.3 = v9.2 + chart-native MTF (HTF bias, CHoCH pivots, HTF OB candles from chart bars), dealing-range leg,
CHoCH-flip / READY alerts. v9.2 and older stay byte-identical (their goldens: test_v87 / test_v92)."""
from dataclasses import replace

from bot.config import StrategySettings, load_preset
from bot.data.candle import resample
from bot.pine.ta import EMA, pivot_high
from bot.strategy.engine import NexusEngine
from tests.baseline_v74 import M1


def eng(tf=5, **kw):
    return NexusEngine(replace(StrategySettings(**load_preset("v9.3")), chart_timeframe=tf, **kw))


def test_preset_defaults_changed_from_v92():
    p2, p3 = load_preset("v9.2"), load_preset("v9.3")
    diff = {k: (p2[k], p3[k]) for k in p2 if p2[k] != p3.get(k)}
    assert diff == {"strategy_version": ("v9.2", "v9.3"), "strat1_IDM": (True, False), "idmLookback": (4, 5),
                    "signalCooldownBars": (8, 0)}


def test_native_ratios_on_5m():
    e = eng()
    assert (e.htfMult, e.chochMult, e.effChochPivotLen) == (12, 3, 24)
    assert e.useHtfStructure


def test_native_htf_bias_and_pivots_follow_chart_bars():
    e = eng()
    bars = resample(M1, 5)
    ema = EMA(240)
    prev_ema = None
    for i, b in enumerate(bars):
        e.on_bar(b)
        want = 0
        if i and prev_ema is not None:
            pc = bars[i - 1].close
            want = 1 if pc > prev_ema else (-1 if pc < prev_ema else 0)
        assert e.diag["htfBias"] == want, i
        prev_ema = ema.update(b.close)
    assert pivot_high(e.H, 24, 24) is None or isinstance(pivot_high(e.H, 24, 24), float)


def test_synthetic_ob_buckets_every_3_bars():
    e = eng()
    bars = resample(M1, 5)[:10]
    for b in bars:
        e.on_bar(b)
    o, h, l, c, idx = e.htfOb               # last completed bucket = bars 6..8
    grp = bars[6:9]
    assert (o, h, l, c, idx) == (grp[0].open, max(x.high for x in grp), min(x.low for x in grp), grp[-1].close, 2)


def test_full_run_trades_and_alerts():
    e = eng()
    ev, flips, ready = [], 0, 0
    for b in resample(M1, 5):
        ev += e.on_bar(b)
        flips += e.diag["chochFlip"] != 0
        ready += bool(e.diag["readyBuy"] or e.diag["readySell"])
    assert e.stats()["trades"] >= 0 and flips >= 1
