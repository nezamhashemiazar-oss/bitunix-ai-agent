"""OAuth gateway: codex/copilot/gateway providers + login with NO client id/key in .env."""
import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from bitunix_agent.agent import oauth as oauth_mod
from bitunix_agent.agent.core import Agent
from bitunix_agent.agent.llm import LLM, _is_reasoning_model
from bitunix_agent.agent.oauth import ConnectionStore, public_connection
from bitunix_agent.config import Settings
from bitunix_agent.interfaces import http_api as http_mod
from bitunix_agent.interfaces.http_api import build_app

TOOLS = [{"name": "market_snapshot", "description": "d", "parameters": {"type": "object", "properties": {"symbol": {"type": "string"}}}}]
HIST = [
    {"role": "user", "content": "btc?"},
    {"role": "assistant", "content": "", "tool_calls": [{"id": "a1", "type": "function", "function": {"name": "market_snapshot", "arguments": "{\"symbol\":\"BTC\"}"}}]},
    {"role": "tool", "tool_call_id": "a1", "content": "{\"last\":\"1\"}"},
]
BOT_TOKEN = "123456:TEST-token-for-telegram-login"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL", "OAUTH_CONNECTION_ID",
              "CODEX_CLIENT_ID", "COPILOT_CLIENT_ID", "GITHUB_COPILOT_CLIENT_ID", "API_TOKEN",
              "TELEGRAM_ALLOWED_USER_IDS", "TELEGRAM_BOT_TOKEN", "PUBLIC_URL", "TELEGRAM_BOT_USERNAME"):
        monkeypatch.delenv(k, raising=False)


def _jwt(payload: dict) -> str:
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc(payload)}.sig"


# --------------------------------------------------------------------------- LLM provider fixes

def test_codex_and_gateway_providers_exist_without_any_key():
    llm = LLM("codex", "")
    assert llm.provider == "codex" and llm.model == "gpt-5-codex" and llm.transport == "responses"
    assert LLM("chatgpt", "x").provider == "codex"
    assert LLM("github-copilot", "x").provider == "copilot"
    gw = LLM("9router", "")
    assert gw.provider == "gateway" and "20128" in gw.base_url
    # an invented gateway name with a URL must not crash startup any more
    assert LLM("my-fancy-gateway", "", base_url="http://127.0.0.1:9999/v1").provider == "custom"
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        LLM("my-fancy-gateway", "")


@pytest.mark.asyncio
async def test_gateway_without_key_sends_no_empty_bearer():
    llm = LLM("gateway", "", base_url="http://127.0.0.1:20128/v1", model="some-model")
    seen = {}

    async def post(url, headers, body):
        seen.update(url=url, headers=headers, body=body)
        return {"choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": None}}]}

    llm._post = post
    await llm.chat("sys", [{"role": "user", "content": "hi"}], [])
    assert "Authorization" not in seen["headers"]          # local gateways 401 on a bare "Bearer "
    assert seen["url"].endswith("/v1/chat/completions")


@pytest.mark.asyncio
async def test_codex_responses_translation_and_headers():
    llm = LLM("codex", "tok123", account_id="acc-9")
    seen = {}

    async def post(url, headers, body):
        seen.update(url=url, headers=headers, body=body)
        return {"output": [
            {"type": "message", "content": [{"type": "output_text", "text": "hi"}]},
            {"type": "function_call", "call_id": "c9", "name": "market_snapshot", "arguments": "{\"symbol\":\"ETH\"}"},
        ]}

    llm._post = post
    out = await llm.chat("be brief", HIST, TOOLS)
    assert seen["url"] == "https://chatgpt.com/backend-api/codex/responses"
    assert seen["headers"]["Authorization"] == "Bearer tok123"
    assert seen["headers"]["ChatGPT-Account-Id"] == "acc-9"
    assert seen["body"]["instructions"] == "be brief" and "temperature" not in seen["body"]
    assert seen["body"]["tools"][0]["name"] == "market_snapshot"        # flat Responses shape
    kinds = [i.get("type") or i.get("role") for i in seen["body"]["input"]]
    assert "function_call" in kinds and "function_call_output" in kinds  # history tool call + result converted
    assert out["content"] == "hi"
    assert out["tool_calls"] == [{"id": "c9", "name": "market_snapshot", "arguments": {"symbol": "ETH"}}]


@pytest.mark.asyncio
async def test_gateway_400_on_temperature_is_retried_without_it():
    llm = LLM("custom", "k", "my-reasoner", base_url="http://gw/v1")
    calls = []

    async def post(url, headers, body):
        calls.append(dict(body))
        if "temperature" in body:
            raise RuntimeError("LLM HTTP 400: 'temperature' is not supported with this model")
        return {"choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": None}}]}

    llm._post = post
    out = await llm.chat("sys", [{"role": "user", "content": "hi"}], [])
    assert out["content"] == "ok" and len(calls) == 2 and "temperature" not in calls[1]
    assert _is_reasoning_model("codex/gpt-5-codex") and _is_reasoning_model("gpt-5-mini")
    assert not _is_reasoning_model("deepseek-chat")


# --------------------------------------------------------------------------- OAuth module

def test_builtin_oauth_clients_need_no_env(monkeypatch):
    assert oauth_mod.codex_client_id() == oauth_mod.CODEX_CLIENT_ID_DEFAULT
    assert oauth_mod.copilot_client_id() == oauth_mod.COPILOT_CLIENT_ID_DEFAULT
    url = oauth_mod.build_codex_auth_url("state-1", "verifier-x" * 8)
    q = parse_qs(urlparse(url).query)
    assert q["client_id"][0] == oauth_mod.CODEX_CLIENT_ID_DEFAULT == "app_EMoamEEZ73f0CkXaXp7hrann"
    assert q["redirect_uri"][0] == oauth_mod.CODEX_REDIRECT_URI
    assert q["code_challenge_method"][0] == "S256" and q["state"][0] == "state-1"
    # required by OpenAI's authorize endpoint today (missing => invalid_authorize_client in the browser)
    assert q["codex_cli_simplified_flow"][0] == "true" and q["originator"][0] == "codex_cli_rs"
    assert "audience" not in q
    monkeypatch.setenv("CODEX_CLIENT_ID", oauth_mod.CODEX_CLIENT_ID_STALE)
    assert oauth_mod.codex_client_id() == oauth_mod.CODEX_CLIENT_ID_DEFAULT   # stale env value ignored
    monkeypatch.setenv("CODEX_CLIENT_ID", oauth_mod.CODEX_CLIENT_ID_TYPO)
    assert oauth_mod.codex_client_id() == oauth_mod.CODEX_CLIENT_ID_DEFAULT   # uppercase-K typo ignored too
    # Copilot device client is OpenCode's (live: /login/device/code -> 200); the VS Code app id 404s there.
    assert oauth_mod.COPILOT_CLIENT_ID_DEFAULT == "Ov23li8tweQw6odWQebz"
    monkeypatch.setenv("GITHUB_COPILOT_CLIENT_ID", oauth_mod.COPILOT_CLIENT_ID_DEAD)
    assert oauth_mod.copilot_client_id() == oauth_mod.COPILOT_CLIENT_ID_DEFAULT   # dead VS Code id ignored
    assert oauth_mod.normalize_provider("GitHub_Copilot") == "copilot"


def test_connection_store_masks_tokens(tmp_path):
    store = ConnectionStore(str(tmp_path / "agent.db"))
    conn = store.save({"provider": "gateway", "access_token": "gw-secret-key-1234", "base_url": "http://h/v1"})
    pub = public_connection(conn)
    assert "access_token" not in pub and "gw-secret-key-1234" not in json.dumps(pub)
    assert pub["has_token"] and pub["token_hint"].endswith("1234")
    assert store.get("gateway")["access_token"] == "gw-secret-key-1234"


def test_telegram_login_widget_verification():
    params = {"id": "4242", "first_name": "A", "username": "someuser", "auth_date": str(int(time.time()))}
    params["hash"] = oauth_mod.telegram_login_hash(params, BOT_TOKEN)
    user = oauth_mod.verify_telegram_login(params, BOT_TOKEN)
    assert user and user["id"] == "4242"
    tampered = {**params, "username": "evil"}
    assert oauth_mod.verify_telegram_login(tampered, BOT_TOKEN) is None
    old = {**params, "auth_date": str(int(time.time()) - 7200)}
    old["hash"] = oauth_mod.telegram_login_hash(old, BOT_TOKEN)
    assert oauth_mod.verify_telegram_login(old, BOT_TOKEN) is None
    assert oauth_mod.first_telegram_owner([], "4242") and not oauth_mod.first_telegram_owner(["9"], "4242")


# --------------------------------------------------------------------------- chat commands (no LLM needed)

def _agent(**kw):
    return Agent(Settings(db_path=":memory:", llm_api_key="", **kw))


@pytest.mark.asyncio
async def test_agent_without_key_or_connection_has_no_llm_but_gateway_provider_works():
    a = _agent()
    assert a.llm is None
    await a.stop()
    b = _agent(llm_provider="gateway")
    assert b.llm is not None and b.llm.provider == "gateway"
    await b.stop()


@pytest.mark.asyncio
async def test_oauth_login_codex_from_chat_needs_no_env(monkeypatch):
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-123", "chatgpt_plan_type": "plus"},
                   "email": "a@b.c"})

    async def fake_post_form(url, data, headers=None):
        assert url == oauth_mod.CODEX_TOKEN_URL and data["code"] == "abc123" and data["code_verifier"]
        return {"access_token": access, "refresh_token": "rt-1", "expires_in": 3600}

    monkeypatch.setattr(oauth_mod, "_post_form", fake_post_form)
    a = _agent()
    try:
        r1 = await a._local_command("oauth login codex browser")
        assert "auth.openai.com/oauth/authorize" in r1 and oauth_mod.CODEX_CLIENT_ID_DEFAULT in r1
        state = parse_qs(urlparse(r1.splitlines()[1]).query)["state"][0]
        reply = await a.chat("tg:1", f"oauth codex http://localhost:1455/auth/callback?code=abc123&state={state}")
        assert "Brain connected: codex" in reply
        assert a.llm.provider == "codex" and a.llm.account_id == "acc-123"
        assert "ACTIVE" in await a._local_command("oauth list")
    finally:
        await a.stop()


@pytest.mark.asyncio
async def test_oauth_login_codex_device_flow_from_chat(monkeypatch):
    """Default `oauth login codex` is now the device flow (no redirect_uri -> no invalid_authorize_client)."""
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-dev"}, "email": "d@e.f"})
    polls = iter([(403, {}), (200, {"authorization_code": "ac-1", "code_verifier": "cv-1", "code_challenge": "cc"})])

    async def fake_post_json_status(url, body, headers=None):
        if "deviceauth/usercode" in url:
            assert body["client_id"] == oauth_mod.CODEX_CLIENT_ID_DEFAULT
            return 200, {"device_auth_id": "da-1", "user_code": "WXYZ-9876", "interval": "5"}
        assert "deviceauth/token" in url and body["device_auth_id"] == "da-1" and body["user_code"] == "WXYZ-9876"
        return next(polls)

    async def fake_post_form(url, data, headers=None):
        assert data["redirect_uri"] == oauth_mod.CODEX_DEVICE_REDIRECT_URI and data["code"] == "ac-1"
        return {"access_token": access, "refresh_token": "rt-d", "expires_in": 3600}

    monkeypatch.setattr(oauth_mod, "_post_json_status", fake_post_json_status)
    monkeypatch.setattr(oauth_mod, "_post_form", fake_post_form)
    a = _agent()
    try:
        r1 = await a._local_command("oauth login codex device")
        assert "auth.openai.com/codex/device" in r1 and "WXYZ-9876" in r1
        assert "oauth/authorize" not in r1
        pending = await a._local_command("oauth codex done")
        assert "Still waiting" in pending
        reply = await a._local_command("oauth codex done")
        assert "Brain connected: codex" in reply
        assert a.llm.provider == "codex" and a.llm.account_id == "acc-dev"
    finally:
        await a.stop()


@pytest.mark.asyncio
async def test_oauth_login_codex_dynamic_from_chat(monkeypatch):
    """`oauth login codex dynamic` = dynamic 'Sign in with ChatGPT' flow (same-host/local only;
    the default `oauth login codex` is the legacy browser flow a server can redeem)."""
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-dyn"}, "email": "x@y.z"})

    async def fake_post_form(url, data, headers=None):
        assert url == oauth_mod.CODEX_DYNAMIC_TOKEN_URL, url
        assert (headers or {}).get("User-Agent", "").startswith("codex_cli_rs")  # not python-httpx UA
        assert data["client_id"] == "issued-9" and data["resource"] == oauth_mod.CODEX_DYNAMIC_RESOURCE
        assert data["redirect_uri"] == oauth_mod.CODEX_DYNAMIC_REDIRECT_URI and data["code"] == "zz"
        return {"access_token": access, "refresh_token": "rt-dyn", "expires_in": 3600}

    monkeypatch.setattr(oauth_mod, "_post_form", fake_post_form)
    a = _agent()
    try:
        r1 = await a._local_command("oauth login codex dynamic")
        assert "/api/accounts/authorize" in r1 and "dynamic_agent_client" in r1
        assert "chatgpt.tokens.use.direct" in r1
        url = next(line for line in r1.splitlines() if line.startswith("http"))
        state = parse_qs(urlparse(url).query)["state"][0]
        reply = await a._local_command(
            f"oauth codex http://localhost:1455/auth/callback?code=zz&state={state}&client_id=issued-9")
        assert "Brain connected: codex" in reply
        assert a.llm.provider == "codex" and a.llm.account_id == "acc-dyn"
        assert a.llm.base_url == "https://api.openai.com/v1"   # dynamic tokens live on the API resource
        conn = a.oauth.latest("codex")
        assert json.loads(conn["extra"])["flow"] == "dynamic"
    finally:
        await a.stop()


@pytest.mark.asyncio
async def test_complete_codex_paste_dispatches_by_shape(monkeypatch, tmp_path):
    """Legacy callback (no client_id) must not be hijacked by a stale dynamic pending."""
    store = ConnectionStore(str(tmp_path / "agent.db"))
    store.save_state("legacy-state", "codex", verifier="manual-ver", ttl=900)
    store.save_state("dyn-state", "codex-dynamic", verifier="dyn-ver", device_code="urn:uuid:x", ttl=900)
    seen = {}

    async def fake_post_form(url, data, headers=None):
        seen["url"] = url
        return {"access_token": _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-leg"}}),
                "refresh_token": "rt", "expires_in": 3600}

    monkeypatch.setattr(oauth_mod, "_post_form", fake_post_form)
    conn = await oauth_mod.complete_codex_paste(
        store, redirect_url="http://localhost:1455/auth/callback?code=legcode&state=legacy-state")
    assert seen["url"] == oauth_mod.CODEX_TOKEN_URL
    assert json.loads(conn["extra"]).get("flow") != "dynamic"


@pytest.mark.asyncio
async def test_oauth_login_copilot_device_flow_from_chat(monkeypatch):
    async def fake_post_form(url, data, headers=None):
        if "device/code" in url:
            return {"device_code": "dev-1", "user_code": "WDXY-1234", "verification_uri": "https://github.com/login/device",
                    "interval": 5, "expires_in": 900}
        assert data.get("device_code") == "dev-1"
        return {"access_token": "gh-token-1"}

    async def fake_get_json(url, headers=None):
        assert headers["Authorization"] == "token gh-token-1"
        return {"token": "cop-token-1", "expires_at": time.time() + 1800}

    monkeypatch.setattr(oauth_mod, "_post_form", fake_post_form)
    monkeypatch.setattr(oauth_mod, "_get_json", fake_get_json)
    a = _agent()
    try:
        r1 = await a._local_command("oauth login copilot")
        assert "WDXY-1234" in r1 and "github.com/login/device" in r1   # no client id anywhere
        reply = await a._local_command("oauth copilot done")
        assert "Brain connected: copilot" in reply
        assert a.llm.provider == "copilot"
        assert await a.llm._auth_headers() == {"X-GitHub-Api-Version": "2025-04-01", "x-initiator": "user",
                                               "Authorization": "Bearer cop-token-1"}
    finally:
        await a.stop()


@pytest.mark.asyncio
async def test_oauth_login_copilot_direct_fallback_from_chat(monkeypatch):
    """If the v2 exchange yields no token, fall back to current OpenCode method: use the GitHub
    token directly with the account endpoint from copilot_internal/user."""
    seen_clients = []

    async def fake_post_form(url, data, headers=None):
        seen_clients.append(data.get("client_id"))
        if "device/code" in url:
            return {"device_code": "dev-9", "user_code": "ZZZZ-9", "verification_uri": "https://github.com/login/device",
                    "interval": 5, "expires_in": 900}
        return {"access_token": "gh-token-9"}

    async def fake_get_json(url, headers=None):
        if "copilot_internal/v2/token" in url:
            return {}   # exchange yields nothing (e.g. endpoint changed) -> direct fallback
        assert "copilot_internal/user" in url
        assert headers["Authorization"] == "Bearer gh-token-9"
        return {"chat_enabled": True, "endpoints": {"api": "https://api.githubcopilot.com"}}

    monkeypatch.setattr(oauth_mod, "_post_form", fake_post_form)
    monkeypatch.setattr(oauth_mod, "_get_json", fake_get_json)
    a = _agent()
    try:
        await a._local_command("oauth login copilot")
        reply = await a._local_command("oauth copilot done")
        assert "Brain connected: copilot" in reply
        assert seen_clients and all(c == "Ov23li8tweQw6odWQebz" for c in seen_clients)
        conn = a.oauth.latest("copilot")
        assert conn["access_token"] == "gh-token-9"
        extra = json.loads(conn["extra"])
        assert extra["direct_github_token"] is True and extra["github_token"] == "gh-token-9"
        assert await a.oauth.fresh_token(conn) == "gh-token-9"   # direct token returned as-is, no re-exchange
    finally:
        await a.stop()


@pytest.mark.asyncio
async def test_set_llm_model_updates_active_connection_model():
    """While a connection is active its stored model wins in _build_llm — so
    'set LLM_MODEL=X' must update that connection or it silently does nothing."""
    a = _agent()
    try:
        conn = a.oauth.save({"provider": "gateway", "access_token": "k",
                             "base_url": "https://ai-gateway.kilo.ai/api/v1", "model": "kilo-auto/free"})
        a.activate_connection(conn)
        assert a.llm.model == "kilo-auto/free"
        reply = await a._local_command("set LLM_MODEL=TokenHarbor")
        assert "Saved LLM_MODEL = TokenHarbor" in reply and "Brain online: gateway / TokenHarbor" in reply
        assert a.llm.model == "TokenHarbor"
        assert a.oauth.get(conn["id"])["model"] == "TokenHarbor"
    finally:
        await a.stop()


def test_llm_error_text_401_gateway_names_endpoint_and_model():
    from bitunix_agent.agent.core import _llm_error_text
    text = _llm_error_text(RuntimeError('LLM HTTP 401: {"error":"invalid_token","success":false}'),
                           "gateway", "https://ai-gateway.kilo.ai/api/v1", "kilo-auto/free")
    assert "ai-gateway.kilo.ai" in text and "kilo-auto/free" in text
    assert "9Router" in text and "oauth list" in text      # distinguishes kilo-direct vs own-router keys


@pytest.mark.asyncio
async def test_oauth_gateway_add_from_chat():
    a = _agent()
    try:
        reply = await a._local_command("oauth gateway add http://127.0.0.1:20128/v1")
        assert "Brain connected: gateway" in reply
        assert a.llm.provider == "gateway" and a.llm.base_url == "http://127.0.0.1:20128/v1"
        out = await a._local_command("oauth disconnect gateway")
        assert "Disconnected" in out and a.oauth.list() == []
    finally:
        await a.stop()


# --------------------------------------------------------------------------- web gateway

def test_web_gateway_telegram_login_and_add_connection(monkeypatch):
    async def fake_username(agent, cache):
        return "my_test_bot"

    monkeypatch.setattr(http_mod, "_telegram_bot_username", fake_username)
    a = Agent(Settings(db_path=":memory:", api_token="", telegram_token=BOT_TOKEN, llm_api_key=""))
    try:
        with TestClient(build_app(a)) as c:
            page = c.get("/gateway")
            assert page.status_code == 200 and "Login with Telegram" in page.text and "Add Connection" in page.text
            assert c.get("/v1/auth/telegram/config").json() == {"enabled": True, "bot_username": "my_test_bot"}
            bad = c.get("/auth/telegram/callback?id=4242&hash=nope", follow_redirects=False)
            assert bad.status_code == 401
            params = {"id": "4242", "first_name": "A", "auth_date": str(int(time.time()))}
            params["hash"] = oauth_mod.telegram_login_hash(params, BOT_TOKEN)
            ok = c.get("/auth/telegram/callback", params=params, follow_redirects=False)
            assert ok.status_code == 303 and "owner=1" in ok.headers["location"]
            assert a.settings.telegram_allowed_users == ["4242"]     # first Telegram login = owner, no .env
            assert a.settings.api_token                              # token created for the browser session
            c.cookies.set("jr_api_token", a.settings.api_token)
            created = c.post("/v1/connections", json={"provider": "gateway", "base_url": "http://127.0.0.1:20128/v1",
                                                      "api_key": "gw-secret-key-1234"})
            assert created.json()["ok"] is True and created.json()["connection"]["id"]
            assert a.llm.provider == "gateway"
            listed = c.get("/v1/connections")
            assert "gw-secret-key-1234" not in listed.text           # tokens are never handed back
            cid = listed.json()["connections"][0]["id"]
            assert c.post(f"/v1/connections/{cid}/activate").json()["ok"] is True
            assert c.request("DELETE", f"/v1/connections/{cid}").json()["ok"] is True
            assert c.get("/v1/connections").json()["connections"] == []
    finally:
        pass
