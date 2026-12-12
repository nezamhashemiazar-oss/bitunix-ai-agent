"""Merged entrypoint (main.py): ONE Telegram app serving BOTH the standalone
/login OAuth menu AND full agent chat — previously Railway ran main.py alone,
so the agent never answered in Telegram except /login.

Regression coverage: handler registration (login/codex + agent commands +
catch-all chat), the owner allow-list gate, gateway->agent token sync for
codex/github/opencode/kilo (incl. not stealing an agent-native active brain),
and the chat reply path.
"""
import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def mainmod(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "oauth_data"))
    for k in ("TELEGRAM_BOT_TOKEN", "OAUTH_ENCRYPTION_KEY", "CODEX_CLIENT_ID",
              "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "DATABASE_URL"):
        monkeypatch.delenv(k, raising=False)
    for mod in ("main", "oauth_gateway", "telegram_oauth"):
        sys.modules.pop(mod, None)
    import main as m
    m._agent = None
    m._agent_init_task = None
    m._agent_error = ""
    m._allowed_cache = set()
    m._pending_owner_note = None
    m._tg_ready = False
    return m


class FakeStore:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self._n = 0

    def save(self, conn):
        row = dict(conn)
        if not row.get("id"):
            self._n += 1
            row["id"] = f"id-{self._n}"
        self.rows[row["id"]] = row
        return dict(row)

    def get(self, ref):
        row = self.rows.get(ref)
        return dict(row) if row else None

    def latest(self, provider):
        rows = [r for r in self.rows.values() if r.get("provider") == provider]
        return dict(rows[-1]) if rows else None

    def delete(self, ref):
        row = self.get(ref)
        if not row:
            return False
        self.rows.pop(row["id"], None)
        return True


def _fake_agent(store=None):
    agent = NS(oauth=store or FakeStore(),
               settings=NS(oauth_connection_id="", telegram_allowed_users=[], agent_name="J-Rock"),
               activated=[])
    agent._active_oauth_connection = lambda: agent.oauth.get(agent.settings.oauth_connection_id) \
        if agent.settings.oauth_connection_id else None

    def activate(conn):
        agent.activated.append(conn["id"])
        agent.settings.oauth_connection_id = conn["id"]
        return "Brain connected."
    agent.activate_connection = activate
    return agent


def _upd(uid=7, chat_id=99):
    async def send_action(*a, **k):
        return None
    replies = []

    async def reply_text(text):
        replies.append(text)
    update = NS(effective_user=NS(id=uid),
                effective_chat=NS(id=chat_id, send_action=send_action),
                message=NS(reply_text=reply_text, text="hello"))
    return update, replies


# --------------------------------------------------------------------------- handlers

def test_build_app_registers_merged_handlers(mainmod, monkeypatch):
    from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler
    monkeypatch.setattr(mainmod, "TOKEN", "123456:fake-token")
    app = mainmod._build_tg_app()
    handlers = [h for group in app.handlers.values() for h in group]
    commands = set()
    for h in handlers:
        if isinstance(h, CommandHandler):
            commands |= set(h.commands)
    assert {"start", "help", "id", "status", "positions", "kill", "dryrun", "reset",
            "gateway", "login", "codex", "set", "settings", "restart", "oauth"} <= commands
    assert any(isinstance(h, CallbackQueryHandler) for h in handlers)      # /login buttons
    assert sum(isinstance(h, MessageHandler) for h in handlers) >= 2       # plain chat + unknown-command catch-alls
    # Concurrent updates: a chat call retrying a 429 for minutes must not block /login behind it.
    assert getattr(app, "concurrent_updates", None)   # PTB stores it as an int semaphore when enabled


# --------------------------------------------------------------------------- allow-list

def test_caller_allowed_claims_first_user_as_owner(mainmod):
    store_calls = []
    agent = _fake_agent()
    agent.store = NS(set=lambda k, v: store_calls.append((k, v)))
    agent.reload_settings = lambda changed=None: store_calls.append(("reload", changed))
    mainmod._agent = agent
    upd, _ = _upd(uid=42)
    assert mainmod._caller_allowed(upd) is True
    assert store_calls == [("TELEGRAM_ALLOWED_USER_IDS", "42"), ("reload", "TELEGRAM_ALLOWED_USER_IDS")]
    assert mainmod._pending_owner_note == "42"
    # once an allow-list exists, strangers are denied
    agent.settings.telegram_allowed_users = ["42"]
    assert mainmod._caller_allowed(_upd(uid=42)[0]) is True
    assert mainmod._caller_allowed(_upd(uid=43)[0]) is False


# --------------------------------------------------------------------------- token sync

@pytest.mark.asyncio
async def test_sync_opencode_and_kilo_become_gateway_conns(mainmod, monkeypatch):
    uid = 5001
    future = time.time() + 3600
    toks = {
        "opencode": {"access_token": "oc-at", "refresh_token": "oc-rt", "expires_at": future,
                     "account_id": "u1", "email": "e@x.io", "org_id": "org-1"},
        "kilo": {"access_token": "ki-inf", "refresh_token": "ki-rt", "expires_at": future},
        "hermes": {"access_token": "agent-key-1", "oauth_access_token": "nous-at-1",
                   "refresh_token": "nous-rt-1", "expires_at": future, "agent_key_id": "key-1"},
    }

    async def fake_valid(user_id, provider=None):
        return toks.get(provider)

    monkeypatch.setattr(mainmod.oauth, "get_valid_token", fake_valid)
    monkeypatch.setattr(mainmod.oauth, "_load_all",
                        lambda: {f"{uid}:default": "opencode", f"{uid}:default_model": "big-pickle",
                                 f"{uid}:opencode": {}, f"{uid}:kilo": {}, f"{uid}:hermes": {}})
    agent = _fake_agent()
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    oc = agent.oauth.get("standalone-opencode")
    assert oc["provider"] == "gateway" and oc["base_url"] == "https://opencode.ai/inference/openai/v1"
    assert oc["access_token"] == "oc-at" and oc["model"] == "big-pickle"
    ki = agent.oauth.get("standalone-kilo")
    assert ki["provider"] == "gateway" and ki["base_url"] == "https://ai-gateway.kilo.ai/api/v1"
    assert ki["model"] == "kilo-auto/free"
    he = agent.oauth.get("standalone-hermes")
    assert he["provider"] == "gateway" and he["base_url"] == "https://inference-api.nousresearch.com/v1"
    assert he["access_token"] == "agent-key-1" and he["model"] == "upstage/solar-mini-4-5:free"  # hermes fallback (free tier)
    assert agent.activated == ["standalone-opencode"]     # gateway default wins when nothing active
    # Menu model pick (force_default) overrides the connection's stored model immediately…
    monkeypatch.setattr(mainmod.oauth, "_load_all",
                        lambda: {f"{uid}:default": "opencode", f"{uid}:default_model": "mimo-v2.6-flash-free",
                                 f"{uid}:opencode": {}, f"{uid}:kilo": {}, f"{uid}:hermes": {}})
    await mainmod._sync_gateway_tokens_to_agent(agent, uid, force_default=True)
    assert agent.oauth.get("standalone-opencode")["model"] == "mimo-v2.6-flash-free"
    # …but a plain chat sync keeps it (and would keep a chat-set model over the menu default).
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    assert agent.oauth.get("standalone-opencode")["model"] == "mimo-v2.6-flash-free"


@pytest.mark.asyncio
async def test_sync_codex_and_github_direct(mainmod, monkeypatch):
    uid = 5002
    future = time.time() + 3600
    toks = {
        "codex": {"access_token": "cx-at", "refresh_token": "cx-rt", "expires_at": future, "account_id": "acc-1"},
        "github": {"access_token": "gh-at", "github_token": "gh-at", "direct": True,
                   "api_base": "https://api.githubcopilot.com", "expires_at": 0},
    }

    async def fake_valid(user_id, provider=None):
        return toks.get(provider)

    monkeypatch.setattr(mainmod.oauth, "get_valid_token", fake_valid)
    monkeypatch.setattr(mainmod.oauth, "_load_all",
                        lambda: {f"{uid}:default": "codex", f"{uid}:codex": {}, f"{uid}:github": {}})
    agent = _fake_agent()
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    cx = agent.oauth.latest("codex")
    assert cx["base_url"] == "https://chatgpt.com/backend-api/codex" and cx["model"] == "gpt-5-codex"
    gh = agent.oauth.latest("copilot")
    assert gh["access_token"] == "gh-at"
    import json as _json
    extra = _json.loads(gh["extra"]) if isinstance(gh["extra"], str) else gh["extra"]
    assert extra["direct_github_token"] is True and extra["github_token"] == "gh-at"
    assert agent.activated == [cx["id"]]                  # codex is the gateway default


@pytest.mark.asyncio
async def test_sync_does_not_steal_agent_native_active_brain(mainmod, monkeypatch):
    uid = 5003
    agent = _fake_agent()
    native = agent.oauth.save({"provider": "copilot", "access_token": "agent-cop", "extra": "{}"})
    agent.settings.oauth_connection_id = native["id"]

    async def fake_valid(user_id, provider=None):
        return {"access_token": "cx-at", "refresh_token": "cx-rt", "expires_at": time.time() + 3600} \
            if provider == "codex" else None

    monkeypatch.setattr(mainmod.oauth, "get_valid_token", fake_valid)
    monkeypatch.setattr(mainmod.oauth, "_load_all",
                        lambda: {f"{uid}:default": "codex", f"{uid}:codex": {}})
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    assert agent.oauth.latest("codex") is not None        # synced in…
    assert agent.activated == []                          # …but the chat-picked brain stays active


@pytest.mark.asyncio
async def test_ensure_agent_dedups_concurrent_init(mainmod, monkeypatch):
    """Background startup + first chat must share ONE init (no double Agent/DB/MCP)."""
    calls = 0
    fake = object()

    async def fake_init():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        mainmod._agent = fake
        return fake

    monkeypatch.setattr(mainmod, "_init_agent", fake_init)
    r1, r2 = await asyncio.gather(mainmod._ensure_agent(), mainmod._ensure_agent())
    assert calls == 1 and r1 is fake and r2 is fake


@pytest.mark.asyncio
async def test_sync_replaces_synced_connection_after_relogin(mainmod, monkeypatch):
    """Re-login (new token for the same provider) must REPLACE the old synced connection,
    not keep its rejected token forever (save() only updates by id)."""
    uid = 5005
    agent = _fake_agent()
    # Fixed-id synced connection (opencode/kilo/hermes use fixed ids) holding a rejected token
    old = agent.oauth.save({"id": "standalone-kilo", "provider": "gateway", "access_token": "kilo-old",
                            "base_url": "https://ai-gateway.kilo.ai/api/v1", "model": "kilo-auto/free",
                            "extra": '{"synced_from_gateway": "kilo"}'})

    async def fake_valid(user_id, provider=None):
        return {"access_token": "kilo-new", "expires_at": time.time() + 3600} if provider == "kilo" else None

    monkeypatch.setattr(mainmod.oauth, "get_valid_token", fake_valid)
    monkeypatch.setattr(mainmod.oauth, "_load_all", lambda: {f"{uid}:kilo": {}})
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    new = agent.oauth.get(old["id"])                                # same id, fresh token
    assert new is not None and new["access_token"] == "kilo-new"


@pytest.mark.asyncio
async def test_sync_adopts_native_brain_then_follows_new_login_default(mainmod, monkeypatch):
    """First sync must not steal an agent-native brain (e.g. user's 9Router gateway), but it
    records it as the marker — so the NEXT /login default change does take over."""
    uid = 5004
    kv: dict[str, str] = {}
    agent = _fake_agent()
    agent.store = NS(get=lambda k: kv.get(k), set=lambda k, v: kv.__setitem__(k, v))
    native = agent.oauth.save({"provider": "gateway", "access_token": "router-key",
                               "base_url": "https://9router.example/v1", "model": "m1", "extra": "{}"})
    agent.settings.oauth_connection_id = native["id"]

    async def fake_valid(user_id, provider=None):
        return {"access_token": "cx-at", "refresh_token": "cx-rt", "expires_at": time.time() + 3600} \
            if provider == "codex" else None

    monkeypatch.setattr(mainmod.oauth, "get_valid_token", fake_valid)
    monkeypatch.setattr(mainmod.oauth, "_load_all",
                        lambda: {f"{uid}:default": "codex", f"{uid}:codex": {}})
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    assert agent.activated == []                                   # not stolen on first sync
    assert kv.get("GATEWAY_SYNC_ACTIVE_ID") == native["id"]        # adopted as marker
    await mainmod._sync_gateway_tokens_to_agent(agent, uid)
    assert agent.activated and agent.activated[-1] != native["id"]  # now the /login default wins
    assert kv.get("GATEWAY_SYNC_ACTIVE_ID") == agent.activated[-1]


@pytest.mark.asyncio
async def test_sync_is_serialized_across_concurrent_callers(mainmod, monkeypatch):
    """Concurrent updates (chat + model picker) must never sync/refresh at the same time —
    Kilo refresh tokens rotate, and a concurrent refresh revokes the grant family."""
    active = {"n": 0, "max": 0}

    async def fake_valid(user_id, provider=None):
        active["n"] += 1
        active["max"] = max(active["max"], active["n"])
        await asyncio.sleep(0.02)
        active["n"] -= 1
        return {"access_token": "tok", "expires_at": time.time() + 3600} if provider == "kilo" else None

    monkeypatch.setattr(mainmod.oauth, "get_valid_token", fake_valid)
    monkeypatch.setattr(mainmod.oauth, "_load_all", lambda: {})
    agent = _fake_agent()
    await asyncio.gather(mainmod._sync_gateway_tokens_to_agent(agent, 5006),
                         mainmod._sync_gateway_tokens_to_agent(agent, 5006))
    assert active["max"] == 1


# --------------------------------------------------------------------------- chat path

@pytest.mark.asyncio
async def test_agent_run_replies_via_agent_chat(mainmod, monkeypatch):
    agent = _fake_agent()
    agent.settings.telegram_allowed_users = ["7"]
    calls = []

    async def fake_chat(chat_id, text, on_progress=None):
        calls.append((chat_id, text))
        return "pong"

    agent.chat = fake_chat
    agent.db = NS(register_chat=lambda *a: calls.append(("register", a)))
    mainmod._agent = agent

    async def fake_sync(a, u):
        calls.append(("sync", u))
    monkeypatch.setattr(mainmod, "_sync_gateway_tokens_to_agent", fake_sync)
    upd, replies = _upd(uid=7)
    await mainmod._agent_run(upd, "hello")
    assert replies == ["pong"]
    assert ("tg:99", "hello") in calls and ("sync", 7) in calls


@pytest.mark.asyncio
async def test_agent_run_setup_error_when_agent_missing(mainmod, monkeypatch):
    async def fake_ensure():
        return None
    monkeypatch.setattr(mainmod, "_ensure_agent", fake_ensure)
    monkeypatch.setattr(mainmod, "_agent_error", "BoomError: db locked")
    upd, replies = _upd(uid=7)
    await mainmod._agent_run(upd, "hello")
    assert replies and "Agent failed to start" in replies[0] and "/login" in replies[0]
