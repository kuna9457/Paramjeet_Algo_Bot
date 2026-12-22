"""API: login, roles, read-only default, settings validation. Local demo storage only."""
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from bot.ui import process, settings_io


@pytest.fixture
def api(tmp_path, monkeypatch):
    from api import auth, data, main
    for k, v in (("NEXUS_API_DEMO", "1"), ("DASHBOARD_PASSWORD", "admin-pass-1"), ("VIEWER_PASSWORD", "view-pass-1"),
                 ("API_ALLOW_CONTROL", "0")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(data, "FOLDER", tmp_path)
    monkeypatch.setattr(data, "_st", None)
    data.clear_cache()
    auth._fails.clear()
    started = []
    monkeypatch.setattr(process, "start", lambda m, k="nexus": started.append(m) or {"pid": 1})
    monkeypatch.setattr(process, "info", lambda k="nexus": None)
    monkeypatch.setattr(process, "KILL_FILE", tmp_path / "KILL")
    monkeypatch.setattr(process, "STOP_FILE", tmp_path / "STOP")
    cfg = tmp_path / "settings.yaml"
    cfg.write_text(settings_io.DEFAULT_SETTINGS.read_text(encoding="utf-8"), encoding="utf-8")
    real_read, real_save = settings_io.read_raw, settings_io.save
    monkeypatch.setattr(settings_io, "read_raw", lambda path=cfg: real_read(path))
    monkeypatch.setattr(settings_io, "save", lambda ch: real_save(ch, cfg))
    monkeypatch.setattr(main, "DEFAULT_SETTINGS", cfg)
    return TestClient(main.app), started


H = {"X-Requested-With": "nexus"}
READS = ("overview", "signals", "history", "chart", "logs", "settings", "brokers", "backtest", "broker-account")


def login(c, pw="admin-pass-1"):
    return c.post("/api/login", json={"password": pw})


def test_everything_needs_login(api):
    c, _ = api
    for u in READS + ("me",):
        assert c.get("/api/" + u).status_code == 401, u
    c.cookies.set("nexus_session", "abc.def")
    assert c.get("/api/me").status_code == 401


def test_reads_work_and_hide_secrets(api, monkeypatch):
    monkeypatch.setenv("UPSTOX_API_SECRET", "TOPSECRET")
    c, _ = api
    assert login(c).json() == {"role": "admin"}
    for u in READS:
        r = c.get("/api/" + u)
        assert r.status_code == 200 and "TOPSECRET" not in r.text, u


def test_wrong_password_is_limited(api):
    c, _ = api
    assert [login(c, "x").status_code for _ in range(9)] == [401] * 8 + [429]
    assert login(c).status_code == 429


def test_controls_off_by_default_viewer_and_foreign_pages_blocked(api, monkeypatch):
    c, started = api
    login(c)
    assert c.post("/api/bot/start", json={"mode": "paper"}, headers=H).status_code == 403
    monkeypatch.setenv("API_ALLOW_CONTROL", "1")
    assert c.post("/api/bot/start", json={"mode": "paper"}).status_code == 403          # header missing
    login(c, "view-pass-1")
    for m, u in (("post", "bot/start"), ("post", "bot/stop"), ("post", "bot/kill"), ("put", "settings"), ("post", "scan/BUY"),
                 ("post", "brokers/upstox/token"), ("post", "brokers/upstox/test"), ("post", "backtest"),
                 ("post", "settings/restore"), ("post", "settings/preset/v9.2"), ("post", "expiries/refresh")):
        body = {"mode": "paper", "on": True, "changes": {}, "url": "x"}
        assert getattr(c, m)("/api/" + u, json=body, headers=H).status_code == 403, u
    assert started == []


def test_live_needs_typed_word_and_kill_blocks_start(api, monkeypatch):
    c, started = api
    monkeypatch.setenv("API_ALLOW_CONTROL", "1")
    login(c)
    assert c.post("/api/bot/start", json={"mode": "live"}, headers=H).status_code == 400
    assert c.post("/api/bot/kill", json={"on": True}, headers=H).status_code == 400
    assert c.post("/api/bot/start", json={"mode": "live", "confirm": "LIVE"}, headers=H).status_code == 200
    c.post("/api/bot/kill", json={"on": True, "confirm": "KILL"}, headers=H)
    assert c.post("/api/bot/start", json={"mode": "paper"}, headers=H).status_code == 409
    assert started == ["live"]


def test_settings_save_validates(api, monkeypatch):
    c, _ = api
    monkeypatch.setenv("API_ALLOW_CONTROL", "1")
    login(c)

    def put(d):
        return c.put("/api/settings", json={"changes": d}, headers=H)
    assert put({"hedge.hedge_max_premium": 60.5}).status_code == 200
    val = {i["key"]: i["value"] for i in c.get("/api/settings").json()["items"]}
    assert val["hedge.hedge_max_premium"] == 60.5
    for bad in ({"hedge.nope": 1}, {"hedge.min_days_to_expiry": 1}, {"brokers.enabled": ["x"]}, {"bot.mode": "x"},
                {"hedge.hedge_min_premium": "abc"}, {"hedge.hedge_min_premium": 90}, {"hedge.expiry_date": "a\nb"},
                {"brokers.lots.upstox": 1.5}, {"brokers.lots.upstox": 0}):
        assert put(bad).status_code == 400, bad


def test_cors_frontend_gets_token_others_do_not(api, monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://a.vercel.app/, *")
    c, _ = api

    def go(origin):
        return c.post("/api/login", json={"password": "admin-pass-1"}, headers={"Origin": origin}).json()
    assert "token" not in go("https://evil.com")
    tok = go("https://a.vercel.app")["token"]
    c.cookies.clear()
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers={"Authorization": "Bearer " + tok}).json()["role"] == "admin"
    assert c.get("/api/me", headers={"Authorization": "Bearer x" + tok}).status_code == 401


def test_broker_keys_and_login_work_with_controls_off(api, tmp_path, monkeypatch):
    from api import main
    monkeypatch.setattr(main, "ROOT", tmp_path)
    for k in ("UPSTOX_API_KEY", "UPSTOX_API_SECRET", "UPSTOX_REDIRECT_URI"):
        monkeypatch.setenv(k, "")
    c, _ = api
    login(c)
    put = lambda d, h=H: c.put("/api/brokers/upstox/keys", json={"values": d}, headers=h)
    ok = {"UPSTOX_API_KEY": "abcd-1234-efgh-5678", "UPSTOX_API_SECRET": "s3cretVALUE", "UPSTOX_REDIRECT_URI": "https://x.vercel.app/broker"}
    assert put(ok).status_code == 200
    env = (tmp_path / ".env").read_text()
    assert "UPSTOX_API_SECRET=s3cretVALUE" in env and "UPSTOX_API_KEY=abcd-1234-efgh-5678" in env
    up = [b for b in c.get("/api/brokers").json() if b["name"] == "upstox"][0]
    assert "s3cretVALUE" not in str(up) and up["configured"] and up["keys"]["UPSTOX_API_KEY"]["hint"] == "•••• 5678"
    assert "x.vercel.app" in up["login_url"]
    assert put({"UPSTOX_API_SECRET": ""}).status_code == 400                          # empty = keep, nothing to save
    for bad in ({"UPSTOX_API_SECRET": "a\nMONGO_URI=x"}, {"UPSTOX_REDIRECT_URI": "http://x"}, {"KITE_API_KEY": "abcdef"},
                {"MONGO_URI": "mongodb://x"}):
        assert put(bad).status_code == 400, bad
    assert put(ok, {}).status_code == 403
    login(c, "view-pass-1")
    assert put(ok).status_code == 403
    assert c.post("/api/brokers/upstox/token", json={"url": "x"}, headers=H).status_code == 403


def test_site_does_not_leak_files(api):
    c, _ = api
    assert c.get("/api/unknown").status_code == 404
    for u in ("/..%2f..%2fnexus_smc_bot/.env", "/%2e%2e/%2e%2e/nexus_smc_bot/.env"):
        assert "MONGO_URI" not in c.get(u).text


def test_strategy_setup_saves_broker_and_telegram(api, tmp_path, monkeypatch):
    from api import main
    c, _ = api
    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "load_settings", lambda: __import__("bot.config").config.load_settings(tmp_path / "settings.yaml"))
    monkeypatch.setattr(main, "_push", lambda: None)
    for k in ("TELEGRAM_BOT_TOKEN_V5", "TELEGRAM_CHAT_ID_V5"):
        monkeypatch.setenv(k, "")
    assert c.get("/api/strategy-setup").status_code == 401
    assert login(c).status_code == 200
    token = "123456789:" + "A" * 35
    r = c.put("/api/strategy-setup/v5", json={"brokers": ["zerodha"], "token": token, "chat_id": "-100123"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["uses"] == ["zerodha"] and r.json()["telegram"]["own"] and token not in r.text
    assert token in (tmp_path / ".env").read_text()
    assert c.put("/api/strategy-setup/v5", json={"token": "bad"}, headers=H).status_code == 400
    r = c.put("/api/strategy-setup/v5", json={"use_common": True, "brokers": []}, headers=H)
    assert not r.json()["telegram"]["own"] and token not in (tmp_path / ".env").read_text()
