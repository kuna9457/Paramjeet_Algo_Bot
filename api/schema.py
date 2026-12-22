"""Labels and choices of the settings form (same as the Streamlit settings page)."""
from bot.config import SL_MODES, STRATEGY_VERSIONS

PINE_TITLES = {
    "strategy_version": "Strategy Logic Version (v7.4 original / v8.0 / v8.7 / v9.2 / v9.3 latest)",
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

HEDGE_TITLES = {
    "strike_mode": "Strike rule (atm_premium = ATM/OTM by premium, no distance limit · atm_offset = fixed points OTM · premium_band = old rule)",
    "tp1_book_half": "At TP1: book half quantity (both legs)",
    "nexus_brokers": "Nexus orders go to (none ticked = all enabled)",
    "v5_brokers": "Direction V5 orders go to (none ticked = all enabled)",
    "sixm_brokers": "Six-Monthly orders go to (none ticked = all enabled)",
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

# ---------------------------------------------------------------- extra strategies (own settings sections)
STRATEGY_LABELS = {"nexus": "Nexus SMC v9.2", "v5": "Nifty Direction V5", "sixm": "Six-Monthly 150M Sell"}
SECTION_TITLES.update({"v5": "Strategy 2: Direction V5", "sixm": "Strategy 3: Six-Monthly 150M"})
CHOICES.update({
    "v5.timeframe": [15, 30, 60],
    "v5.sl_type": ["Fixed Points (~55 pts)", "Entry Candle Low/High", "Below 20 EMA / Swing Low"],
    "sixm.option_type": ["BOTH", "CE", "PE"],
    "sixm.expiry_mode": ["six_monthly", "six_monthly_min_days", "current_monthly", "next_monthly", "fixed_date"],
    "sixm.strike_mode": ["itm_round", "atm_offset"],
    "sixm.itm_step": [500, 1000, 1500, 2000],
})
V5_TITLES = {
    "timeframe": "Analysis Timeframe (minutes)", "allow_0915": "Allow 09:15 AM Opening Candle Entry",
    "use_gap_filter": "Enable 10/30 EMA Gap Spread Filter", "fast_ema_len": "Fast Trend EMA Length",
    "slow_ema_len": "Slow Trend EMA Length", "min_ema_gap": "Min 10/30 EMA Gap (Points)",
    "conf_bars": "Mode 3 Breakout Window (Bars)", "allow_sl_reentry": "Allow Re-entry After Stop Loss",
    "allow_tp_reentry": "Allow Re-entry After Target / Profit Exit", "sl_type": "Stop Loss Placement",
    "tgt_points": "Target 1 Points (option points; index = / 0.55)", "sl_points": "Hard SL Max Points (option points; index = / 0.55)",
    "use_ema9_exit": "Exit Remaining 50% on 9 EMA Close", "enable_comp": "Auto Double Lots when Capital Doubles",
    "user_capital": "Current Account Capital (₹)", "base_lots": "Base Starting Lots (₹5L = 4 Lots)",
    "buy_hedge_prem": "BUY Hedge Target Premium (₹)", "rollover_mid": "Trade Next Month Expiry after the Cutoff Day",
    "rollover_cutoff_day": "Rollover Cutoff Day",
}
SIXM_TITLES = {
    "timeframe": "Chart Timeframe (minutes)", "ema_len": "Option EMA Length", "rsi_len": "Option RSI Length (Wilder)",
    "rsi_sma_len": "RSI SMA Length", "atr_len": "Option ATR Length (Wilder)", "rsi_min": "RSI Min (>)",
    "rsi_max": "RSI Max (<)", "lots": "Lots Sold (half booked at TP1)", "atr_sl_mult": "Initial SL = Entry + ATR x",
    "tp1_pct": "TP1 Target % (first half)", "option_type": "Option Side (BOTH = CE and PE side by side)",
    "expiry_mode": "Expiry", "expiry_date": "Exact Expiry Date (fixed_date only)",
    "min_days_to_expiry": "Min Days to Expiry (six_monthly_min_days / monthly)", "strike_step": "Strike Rounding (atm_offset only)",
    "strike_mode": "Sold Strike Rule (itm_round = Pine ITM round figure)", "itm_step": "Round-Figure ITM Step (itm_round)",
    "strike_otm_points": "Sold Strike: Points OTM (atm_offset only, 0 = ATM)", "hedge_otm_points": "Hedge: Points Further OTM than Sold",
    "reselect_daily": "Pick the Contract Again Each Morning (when flat)", "warmup_days": "History Days for Indicators",
    "poll_sec": "Option Price Check Interval (sec)", "late_entry_on_bar_close": "Enter at Candle Close if a Touch Was Missed",
}
SECTION_LABELS = {"v5": V5_TITLES, "sixm": SIXM_TITLES}
