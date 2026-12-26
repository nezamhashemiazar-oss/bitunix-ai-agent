"""Web app / Telegram Mini App: page, Telegram initData sign-in, session tokens, klines, config."""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import httpx
from starlette.testclient import TestClient

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.interfaces.http_api import build_app
from bitunix_agent.interfaces.webapp import check_init_data, check_session, make_session, public_url
from tests.fake_exchange import FakeExchange

BOT = "123456:TEST-token"


def init_data(uid=42, bot=BOT, auth_date=None):
    fields = {"auth_date": str(auth_date or int(time.time())), "query_id": "AAE",
              "user": json.dumps({"id": uid, "first_name": "Ali"}, separators=(",", ":"))}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    key = hmac.new(b"WebAppData", bot.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def agent(**kw):
    s = dict(db_path=":memory:", telegram_token=BOT, telegram_allowed_users=["42"], llm_api_key="",
             bitunix_api_key="K", bitunix_secret_key="S", dry_run=False)
    s.update(kw)
    return Agent(Settings(**s))


def test_init_data_check():
    assert check_init_data(init_data(), BOT, ["42"])["id"] == 42
    assert check_init_data(init_data(uid=7), BOT, ["42"]) is None            # not the owner
    assert check_init_data(init_data(bot="999:other"), BOT, ["42"]) is None  # signed by another bot
    assert check_init_data(init_data(auth_date=int(time.time()) - 3 * 86400), BOT, ["42"]) is None  # stale
    assert check_init_data(init_data().replace("Ali", "Bob"), BOT, ["42"]) is None  # tampered


def test_session_tokens():
    s = Settings(db_path=":memory:", telegram_token=BOT, telegram_allowed_users=["42"])
    tok = make_session(s, "42")
    assert check_session(s, tok) == "42"
    assert check_session(s, tok[:-1] + ("0" if tok[-1] != "0" else "1")) is None
    assert check_session(s, make_session(s, "42", now=time.time() - 8 * 86400)) is None
    assert check_session(s, make_session(s, "7")) is None  # removed from the allow-list
    assert check_session(Settings(db_path=":memory:"), tok) is None  # no secret configured


def test_page_auth_and_guarded_routes():
    fx = FakeExchange("HEDGE")
    t0 = 1_700_000_000_000
    fx.klines = [{"open": "1", "high": "2", "low": "0.5", "close": "1.5", "baseVol": "10", "time": str(t0 + i * 900_000)}
                 for i in range(5)]
    a = agent()
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    with TestClient(build_app(a)) as c:
        page = c.get("/app")
        assert page.status_code == 200 and "telegram-web-app.js" in page.text and BOT not in page.text
        assert c.post("/v1/webapp/auth", json={"initData": init_data(uid=7)}).status_code == 401
        r = c.post("/v1/webapp/auth", json={"initData": init_data()}).json()
        H = {"Authorization": "Bearer " + r["token"]}
        cfg = c.get("/v1/webapp/config", headers=H).json()
        assert cfg["chat_id"] == "webapp" and "BTCUSDT" in cfg["watch_symbols"]
        k = c.get("/v1/klines/btc?interval=15m&limit=100", headers=H).json()
        assert k["symbol"] == "BTCUSDT" and k["ms"] == 900_000
        assert [x["t"] for x in k["candles"]] == [t0 + i * 900_000 for i in range(5)]
        assert k["candles"][0]["c"] == 1.5
        assert c.get("/v1/klines/BTCUSDT?interval=7m", headers=H).json()["error"] == "bad_interval"
        # the session also opens the existing API (overview) and the live account stream
        assert c.get("/v1/overview", headers=H).status_code == 200
        with c.websocket_connect("/v1/stream?token=" + r["token"]):
            pass


def test_api_token_still_works_and_public_url(monkeypatch):
    a = agent(api_token="tok")
    with TestClient(build_app(a)) as c:
        assert c.get("/v1/webapp/config").status_code == 401
        assert c.get("/v1/webapp/config", headers={"Authorization": "Bearer tok"}).status_code == 200
        assert c.get("/v1/overview", headers={"Authorization": "Bearer wa1.42.9999999999.bad"}).status_code == 401
        good = make_session(a.settings, "42")
        assert c.get("/v1/webapp/config", headers={"Authorization": "Bearer " + good}).status_code == 200
    monkeypatch.delenv("WEBAPP_URL", raising=False)
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "jrock.up.railway.app")
    assert public_url() == "https://jrock.up.railway.app/app"
    monkeypatch.setenv("WEBAPP_URL", "https://x.example/")
    assert public_url() == "https://x.example/app"
