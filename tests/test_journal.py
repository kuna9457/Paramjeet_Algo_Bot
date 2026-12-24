"""Strategy history journal: same trades as the engine itself, with the setup name and the TP1 points."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from bot.config import load_settings
from bot.data.candle import resample
from bot.services import journal
from bot.strategy.engine import NexusEngine
from tests.fakes import synthetic_1m


def test_journal_matches_the_engine(tmp_path):
    s = load_settings()
    bars = resample(synthetic_1m(days=120, seed=7), 5)
    doc = journal.build(bars, s)
    eng = NexusEngine(s.strategy)
    for b in bars:
        eng.on_bar(b)
    real = [t for t in eng.trades if t.reason != "REPLACED"]
    got = doc["trades"]["nexus"]
    assert [(r["in"], r["out"], r["trig"], r["pts"]) for r in got] == \
           [(t.entry_time, t.exit_time, t.trigger, round(t.pnl_points, 2)) for t in real]
    assert got and any(r["tp1"] is not None for r in got)
    assert all(r["tp1"] is None or r["tp1"] > -s.strategy.costPerTradePoints for r in got)
    assert all(r["trig"] == "V5" for r in doc["trades"]["v5"])


def test_performance_api(tmp_path, monkeypatch):
    import api.main as m
    monkeypatch.setattr(journal, "FILE", tmp_path / "journal.json")
    m.app.dependency_overrides = {m.auth.user: lambda: "admin", m.auth.admin: lambda: "admin"}
    try:
        c = TestClient(m.app)
        assert c.get("/api/performance").json()["history"] is None
        journal.FILE.write_text('{"trades": {"nexus": []}}')
        assert c.get("/api/performance").json()["history"] == {"trades": {"nexus": []}}
        started = []
        monkeypatch.setattr(m.subprocess, "Popen", lambda *a, **k: started.append(a) or SimpleNamespace(poll=lambda: None))
        monkeypatch.setattr(m, "now_ist", lambda: SimpleNamespace(weekday=lambda: 2, hour=11))
        assert c.post("/api/performance/rebuild", headers={"X-Requested-With": "nexus"}).status_code == 409 and not started
        monkeypatch.setattr(m, "now_ist", lambda: SimpleNamespace(weekday=lambda: 2, hour=17))
        assert c.post("/api/performance/rebuild", headers={"X-Requested-With": "nexus"}).status_code == 200 and started
        assert c.get("/api/performance").json()["state"] == "running"
    finally:
        m.app.dependency_overrides = {}
        m.PERF["proc"] = None
