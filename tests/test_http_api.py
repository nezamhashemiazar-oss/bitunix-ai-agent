import httpx
from starlette.testclient import TestClient

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.interfaces.http_api import build_app
from tests.fake_exchange import FakeExchange


def test_http_api_end_to_end():
    fx = FakeExchange("HEDGE")
    a = Agent(Settings(db_path=":memory:", api_token="tok", dry_run=False, confirm_trades="always",
                       bitunix_api_key="K", bitunix_secret_key="S", llm_api_key=""))
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert c.get("/v1/overview").status_code == 401
        assert c.get("/v1/market/BTCUSDT", headers=H).json()["last"] == "60000"
        size = c.post("/v1/tools/calc_position_size", json={"symbol": "BTC", "margin_usdt": 60, "leverage": 10}, headers=H).json()
        assert size["qty"] == "0.01"
        pend = c.post("/v1/tools/open_position", json={"symbol": "BTC", "side": "LONG", "qty": 0.01}, headers=H).json()
        assert pend["status"] == "PENDING_CONFIRMATION"
        done = c.post(f"/v1/confirm/{pend['confirmation_id']}", headers=H).json()
        assert done["ok"] is True
        assert len(c.get("/v1/tools", headers=H).json()) >= 75
        assert c.get("/v1/journal", headers=H).json()[0]["action"] == "open_position"
        chat = c.post("/v1/chat", json={"chat_id": "x"}, headers=H).json()
        assert chat["error"] == "missing_field"
        assert c.get("/health").json()["ok"] is True


def test_health_exposes_telegram_diagnosis():
    """/ (health) must show the Telegram interface state, so a silent bot can be
    diagnosed from outside (ready / last_error / conflict) without server logs."""
    from types import SimpleNamespace as NS
    a = Agent(Settings(db_path=":memory:", llm_api_key="", telegram_token="123456:TEST-token-for-telegram-login"))
    a.telegram = NS(status={"ready": False, "last_error": "Conflict: terminated by other getUpdates",
                            "conflict": True, "username": ""})
    with TestClient(build_app(a)) as c:
        tg = c.get("/").json()["telegram"]
    assert tg["ready"] is False and tg["conflict"] is True
    assert "Conflict" in tg["last_error"]


def test_telegram_webhook_route_feeds_updates():
    """Conflict takeover: Telegram posts updates to /telegram/webhook; the route must
    check the secret header and hand the payload to the interface."""
    from types import SimpleNamespace as NS
    fed = []

    async def feed_update(payload):
        fed.append(payload)
        return True

    a = Agent(Settings(db_path=":memory:", llm_api_key="", telegram_token="123456:TEST-token-for-telegram-login"))
    a.telegram = NS(webhook_active=True, webhook_secret="s3cret", feed_update=feed_update)
    with TestClient(build_app(a)) as c:
        bad = c.post("/telegram/webhook", json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "nope"})
        assert bad.status_code == 401 and fed == []
        ok = c.post("/telegram/webhook", json={"update_id": 2}, headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
        assert ok.status_code == 200 and fed == [{"update_id": 2}]
    # inactive webhook: acknowledge (never make Telegram retry), do not feed
    a.telegram = NS(webhook_active=False, webhook_secret="s3cret", feed_update=feed_update)
    with TestClient(build_app(a)) as c:
        r = c.post("/telegram/webhook", json={"update_id": 3}, headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
        assert r.status_code == 200 and len(fed) == 1


def test_public_base_normalizes_schemeless_oauth_redirect(monkeypatch):
    from bitunix_agent.interfaces.telegram_bot import TelegramInterface
    iface = TelegramInterface.__new__(TelegramInterface)
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    monkeypatch.setenv("OAUTH_REDIRECT_URI", "trad.example.com/oauth/callback")
    assert iface._public_base() == "https://trad.example.com"
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "svc.up.railway.app")
    assert iface._public_base() == "https://svc.up.railway.app"   # Railway domain wins over redirect


def test_telegram_status_tracks_poll_errors():
    from bitunix_agent.interfaces import telegram_bot as tb
    iface = tb.TelegramInterface.__new__(tb.TelegramInterface)   # no real Application needed
    iface.status = {"ready": True, "username": "x", "last_error": "", "last_error_at": 0.0, "conflict": False}
    iface._last_poll_err = 0.0
    iface.webhook_active = False
    iface._conflicts = []
    iface._switching = False
    iface._poll_error(RuntimeError("Conflict: terminated by other getUpdates request"))
    assert iface.status["conflict"] is True and "Conflict" in iface.status["last_error"]
    assert iface.status["ready"] is True   # polling keeps retrying; only the error is recorded


def test_openai_compatible_endpoint():
    a = Agent(Settings(db_path=":memory:", api_token="tok", llm_api_key=""))
    seen = {}

    async def fake_chat(cid, text):
        seen["cid"], seen["text"] = cid, text
        return "pong"
    a.chat = fake_chat
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert c.post("/v1/chat/completions", json={}).status_code == 401
        assert c.get("/v1/models", headers=H).json()["data"][0]["id"] == "j-rock"
        r = c.post("/v1/chat/completions", headers=H, json={"model": "j-rock", "max_tokens": 16, "messages": [
            {"role": "system", "content": "you are an app"}, {"role": "user", "content": "old"},
            {"role": "assistant", "content": "x"}, {"role": "user", "content": "ping"}]}).json()
        assert r["choices"][0]["message"]["content"] == "pong"
        assert seen == {"cid": "app:openai", "text": "ping"}
