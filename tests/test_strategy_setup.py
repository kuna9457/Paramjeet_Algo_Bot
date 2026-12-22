"""Each strategy trades on its own broker(s) and sends to its own Telegram bot."""
from bot.live import brokers_for
from bot.services.notifier import Notifier
from tests.test_runner import make_bot


def test_choice_falls_back_to_enabled(tmp_path):
    bot, _ = make_bot(tmp_path)
    B = bot.S.brokers
    assert brokers_for.chosen(B, "nexus") == list(B.enabled)
    B.nexus_brokers = ["zerodha"]
    assert brokers_for.chosen(B, "nexus") == ["zerodha"] and brokers_for.chosen(B, "v5") == list(B.enabled)


def test_broker_with_an_open_trade_stays_connected(tmp_path):
    bot, _ = make_bot(tmp_path)
    bot.S.brokers.v5_brokers = ["zerodha"]
    bot.storage.upsert("combos", {"id": "1"}, {"id": "1", "status": "OPEN", "strategy": "v5", "legs": {"upstox": {}}})
    assert brokers_for.needed(bot.S.brokers, bot.storage, "v5", "live") == (["zerodha"], ["zerodha", "upstox"])
    assert brokers_for.needed(bot.S.brokers, bot.storage, "v5", "paper") == (["zerodha"], ["zerodha"])
    assert brokers_for.needed(bot.S.brokers, bot.storage, "sixm", "live")[1] == brokers_for.chosen(bot.S.brokers, "sixm")


def test_new_trades_only_on_chosen_broker(tmp_path, monkeypatch):
    from datetime import datetime
    import bot.live.runner as runner_mod
    from bot.data.candle import IST
    from bot.strategy.engine import Event, NexusEngine
    bot, fake = make_bot(tmp_path)
    monkeypatch.setattr(runner_mod, "now_ist", lambda: datetime(2026, 11, 9, 10, 0, tzinfo=IST))
    bot.engine = NexusEngine(bot.S.strategy)
    bot.executor.entry_names = ["paper-zerodha"]
    bot.handle_events([Event("ENTRY", 1, "t", 1, "OB", 23480.0, 23400.0, 23640.0, 23560.0, 2.0)])
    assert list(bot.open_combos()[0]["legs"]) == ["paper-zerodha"]


def test_own_telegram_bot_needs_both_values(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "common")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_V5", "own")
    monkeypatch.delenv("TELEGRAM_CHAT_ID_V5", raising=False)
    assert Notifier.for_strategy(True, "v5").token == "common"
    monkeypatch.setenv("TELEGRAM_CHAT_ID_V5", "2")
    assert (Notifier.for_strategy(True, "v5").token, Notifier.for_strategy(True, "v5").chat_id) == ("own", "2")
    assert Notifier.for_strategy(True, "nexus").token == "common"
