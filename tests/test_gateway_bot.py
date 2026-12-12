"""Standalone gateway bot (main.py + oauth_gateway.py + telegram_oauth.py + oauth_callback.py).

Regression tests for: wrong Codex client id, GitHub needing client id/secret in .env, Fernet key
regenerated every restart (all logins lost), exchange_code missing (oauth_callback.py always failed),
callback trying every provider with every code, >64-byte Telegram callback_data, Markdown crashes.
"""
import importlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def gwmod(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "oauth_data"))
    for k in ("OAUTH_ENCRYPTION_KEY", "CODEX_CLIENT_ID", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET",
              "DATABASE_URL", "KILO_CLIENT_ID", "OAUTH_REDIRECT_URI"):
        monkeypatch.delenv(k, raising=False)
    sys.modules.pop("oauth_gateway", None)
    import oauth_gateway
    importlib.reload(oauth_gateway)
    return oauth_gateway


class FakeResp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status
        self.headers = {"content-type": "application/json"}
        self.text = json.dumps(data)

    def json(self):
        return self._data


def _fake_client(monkeypatch, gw, post_map=None, get_map=None):
    post_map = {k: list(v) for k, v in (post_map or {}).items()}
    get_map = {k: list(v) for k, v in (get_map or {}).items()}

    def take(mapping, url):
        for key, queue in mapping.items():
            if key in url and queue:
                return queue.pop(0)
        raise AssertionError(f"unexpected HTTP call: {url}")

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None, headers=None, **kw):
            gw.__dict__.setdefault("_seen_headers", []).append((url, headers or {}))
            gw.__dict__.setdefault("_seen_data", []).append((url, data if data is not None else kw.get("json")))
            return take(post_map, url)

        async def get(self, url, headers=None):
            return take(get_map, url)

    monkeypatch.setattr(gw.httpx, "AsyncClient", FakeClient)


def _jwt(payload):
    import base64
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc(payload)}.sig"


# --------------------------------------------------------------------------- built-in clients, key persistence

def test_codex_client_id_is_the_real_muse_one(gwmod, monkeypatch):
    # Current Muse/OpenCode client (openai/codex source CLIENT_ID; live-probed: authorize -> 302,
    # deviceauth/usercode -> 200). Case-sensitive: lowercase k in ...f0CkXa... — the uppercase-K
    # spelling and the retired ...hrengo client both fail invalid_client/invalid_authorize_client.
    assert gwmod.PROVIDERS["codex"]["client_id"] == "app_EMoamEEZ73f0CkXaXp7hrann"
    assert gwmod.CODEX_CLIENT_ID_TYPO == "app_EMoamEEZ73f0CKXaXp7hrann"  # the dead misspelling we shipped
    assert gwmod.PROVIDERS["github"]["client_id"]     # built in: no GITHUB_CLIENT_ID in .env needed
    # Copilot device client is OpenCode's (live: /login/device/code -> 200). The VS Code app id
    # 404s there — "GitHub device login could not start: {'error': 'Not Found'}".
    assert gwmod.PROVIDERS["github"]["client_id"] == "Ov23li8tweQw6odWQebz"
    assert gwmod.COPILOT_CLIENT_ID_DEAD == "Iv1.b507a08c87ec62998a0"
    monkeypatch.setenv("GITHUB_CLIENT_ID", gwmod.COPILOT_CLIENT_ID_DEAD)
    assert gwmod._copilot_client_id() == gwmod.COPILOT_CLIENT_ID_DEFAULT   # dead VS Code id in env ignored
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    assert gwmod.PROVIDERS["github"].get("device_flow") is True
    with pytest.raises(RuntimeError, match="device"):
        gwmod.start_login(1, "github", "https://example.invalid/callback")
    # a stale ...hrengo left in CODEX_CLIENT_ID (e.g. Railway variables) must not break login again
    monkeypatch.setenv("CODEX_CLIENT_ID", gwmod.CODEX_CLIENT_ID_STALE)
    assert gwmod._codex_client_id() == gwmod.CODEX_CLIENT_ID_DEFAULT
    # ...and neither must the uppercase-K typo value copied from older versions of this repo
    monkeypatch.setenv("CODEX_CLIENT_ID", gwmod.CODEX_CLIENT_ID_TYPO)
    assert gwmod._codex_client_id() == gwmod.CODEX_CLIENT_ID_DEFAULT


def test_github_generic_flow_uses_public_domain_only_with_own_oauth_app(gwmod):
    """Separation: GitHub with OWN OAuth app (client id AND secret in .env) -> public domain callback
    is correct. Secret alone must NOT hijack login into the browser flow (it would use the built-in
    device client with a redirect_uri that app never registered). Without own_app, GitHub stays
    device-flow. Codex never uses the domain (covered above)."""
    from urllib.parse import parse_qs, urlparse
    domain_cb = "https://trad.jrockmachine.dpdns.org/oauth/callback"
    gwmod.PROVIDERS["github"]["client_secret"] = "test-secret"
    with pytest.raises(RuntimeError, match="device login"):
        gwmod.start_login(7, "github", domain_cb)   # secret without own client id: still device flow
    gwmod.PROVIDERS["github"]["own_app"] = True
    url, _ = gwmod.start_login(7, "github", domain_cb)
    assert parse_qs(urlparse(url).query)["redirect_uri"][0] == domain_cb


@pytest.mark.asyncio
async def test_codex_authorize_url_matches_muse_opencode_params(gwmod):
    from urllib.parse import parse_qs, urlparse
    url = await gwmod.start_codex_manual(5)
    q = parse_qs(urlparse(url).query)
    assert q["client_id"][0] == "app_EMoamEEZ73f0CkXaXp7hrann"
    assert q["redirect_uri"][0] == "http://localhost:1455/auth/callback"
    assert q["codex_cli_simplified_flow"][0] == "true" and q["originator"][0] == "codex_cli_rs"
    assert "audience" not in q
    # generic start_login must also force the registered loopback redirect for codex, never the bot domain
    url2, _ = gwmod.start_login(5, "codex", "https://bot.example.invalid/oauth/callback")
    assert parse_qs(urlparse(url2).query)["redirect_uri"][0] == "http://localhost:1455/auth/callback"


def test_fernet_key_survives_restart(gwmod, tmp_path, monkeypatch):
    saved = gwmod._enc({"access_token": "sekret"})
    assert saved.startswith("gAAAA")
    importlib.reload(gwmod)   # same DATA_DIR, no env key: must reuse oauth_data/.fernet_key, not mint a new one
    assert gwmod._dec(saved) == {"access_token": "sekret"}
    assert gwmod._dec(gwmod._enc({"x": 1})) == {"x": 1}


# --------------------------------------------------------------------------- Neon token persistence

class _FakePgConn:
    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.executed = []

    async def fetch(self, sql):
        return [{"key": k, "value": v} for k, v in self.rows.items()]

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        if sql.startswith("DELETE"):
            self.rows.clear()
        elif sql.startswith("INSERT"):
            self.rows[args[0]] = args[1]

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *a):
                return False
        return _Tx()


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Acq:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *a):
                return False
        return _Acq()


@pytest.mark.asyncio
async def test_neon_load_decodes_and_drops_undecryptable(gwmod, monkeypatch):
    """Read-back (the missing half): Neon rows decode, :default stays plain, and an entry
    encrypted under a lost key is dropped instead of becoming a phantom {} login."""
    enc = gwmod._enc({"access_token": "tok-1"})
    conn = _FakePgConn({"1:codex": enc, "1:default": "codex", "1:github": "gAAAAdeadbeef-not-decryptable"})

    async def fake_pg():
        return _FakePool(conn)
    monkeypatch.setattr(gwmod, "_pg", fake_pg)
    monkeypatch.setattr(gwmod, "DATABASE_URL", "postgresql://x")
    out = await gwmod._load_neon_all()
    assert out == {"1:codex": {"access_token": "tok-1"}, "1:default": "codex"}


@pytest.mark.asyncio
async def test_neon_save_is_full_replace_so_logouts_stick(gwmod, monkeypatch):
    conn = _FakePgConn({"9:codex": "stale", "9:default": "codex"})

    async def fake_pg():
        return _FakePool(conn)
    monkeypatch.setattr(gwmod, "_pg", fake_pg)
    monkeypatch.setattr(gwmod, "DATABASE_URL", "postgresql://x")
    await gwmod._save_neon({"1:codex": {"access_token": "t"}})   # user 9 logged out: its keys must vanish
    assert set(conn.rows) == {"1:codex"}
    assert gwmod._dec(conn.rows["1:codex"]) == {"access_token": "t"}
    assert conn.executed[0][0].startswith("DELETE")


@pytest.mark.asyncio
async def test_bootstrap_neon_wins_and_migrates_file_when_empty(gwmod, monkeypatch):
    monkeypatch.setattr(gwmod, "DATABASE_URL", "postgresql://x")
    saved_all, saved_neon = [], []

    async def fake_save_neon(m):
        saved_neon.append(dict(m))
    monkeypatch.setattr(gwmod, "_save_neon", fake_save_neon)
    monkeypatch.setattr(gwmod, "_save_all", lambda m: saved_all.append(dict(m)))

    async def neon_with():
        return {"1:codex": {"access_token": "neon-tok"}}
    monkeypatch.setattr(gwmod, "_load_neon_all", neon_with)
    monkeypatch.setattr(gwmod, "_load_all", lambda: {"1:codex": {"access_token": "stale-file-tok"}})
    await gwmod.bootstrap_tokens_from_neon()
    assert saved_all == [{"1:codex": {"access_token": "neon-tok"}}] and saved_neon == []

    async def neon_empty():
        return {}
    monkeypatch.setattr(gwmod, "_load_neon_all", neon_empty)
    await gwmod.bootstrap_tokens_from_neon()
    assert saved_neon == [{"1:codex": {"access_token": "stale-file-tok"}}]   # first-migration upload

    async def neon_none():
        return None
    monkeypatch.setattr(gwmod, "_load_neon_all", neon_none)
    saved_all.clear(); saved_neon.clear()
    await gwmod.bootstrap_tokens_from_neon()
    assert saved_all == [] and saved_neon == []          # unavailable: file-only, unchanged


# --------------------------------------------------------------------------- callback routing

@pytest.mark.asyncio
async def test_exchange_code_routes_to_the_provider_that_started_login(gwmod, monkeypatch):
    (gwmod.DATA_DIR / "pending_777_github.json").write_text(json.dumps(
        {"state": "st-1", "verifier": None, "redirect_uri": "https://x.invalid/cb", "created": time.time()}))
    _fake_client(monkeypatch, gwmod, post_map={
        "github.com/login/oauth/access_token": [FakeResp({"access_token": "gh-tok", "expires_in": 3600})]})
    user_id, prov = await gwmod.exchange_code("st-1", "code-1")
    assert (user_id, prov) == (777, "github")
    assert gwmod.list_logged_in(777) == ["github"]
    assert gwmod.get_default_provider(777) == "github"


@pytest.mark.asyncio
async def test_codex_device_flow(gwmod, monkeypatch):
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-dev1"}})
    _fake_client(monkeypatch, gwmod, post_map={
        "deviceauth/usercode": [FakeResp({"device_auth_id": "da-9", "user_code": "KLMN-2345", "interval": "5"})],
        "deviceauth/token": [FakeResp({}, 403),
                             FakeResp({"authorization_code": "ac-9", "code_verifier": "cv-9", "code_challenge": "cc"})],
        "auth.openai.com/oauth/token": [FakeResp({"access_token": access, "refresh_token": "rt", "expires_in": 3600})],
    })
    url, code = await gwmod.start_codex_device(31)
    assert url == "https://auth.openai.com/codex/device" and code == "KLMN-2345"
    assert (await gwmod.poll_codex_device(31)).get("pending") is True
    tok = await gwmod.poll_codex_device(31)
    assert tok["account_id"] == "acc-dev1" and gwmod.get_default_provider(31) == "codex"
    assert not (gwmod.DATA_DIR / "codex_device_31.json").exists()


@pytest.mark.asyncio
async def test_codex_dynamic_flow_and_refresh(gwmod, monkeypatch):
    from urllib.parse import parse_qs, urlparse
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-dyn1"}})
    _fake_client(monkeypatch, gwmod, post_map={
        "api/accounts/oauth/token": [FakeResp({"access_token": access, "refresh_token": "rt-1", "expires_in": 3600}),
                                     FakeResp({"access_token": access, "refresh_token": "rt-2", "expires_in": 3600})],
    })
    url = await gwmod.start_codex_dynamic(41)
    q = parse_qs(urlparse(url).query)
    assert q["client_id"][0] == "dynamic_agent_client"
    assert "chatgpt.tokens.use.direct" in q["scope"][0] and q["resource"][0] == "https://api.openai.com/v1"
    assert q["redirect_uri"][0] == "http://localhost:1455/auth/callback"  # Codex: loopback ONLY, never the public domain
    state = q["state"][0]
    pasted = f"http://localhost:1455/auth/callback?code=zz&state={state}&client_id=issued-41"
    tok = await gwmod.exchange_codex_paste(41, pasted)
    assert tok["flow"] == "dynamic" and tok["client_id"] == "issued-41" and tok["account_id"] == "acc-dyn1"
    token_headers = [h for u, h in gwmod._seen_headers if "api/accounts/oauth/token" in u]
    assert token_headers and token_headers[0].get("User-Agent", "").startswith("codex_cli_rs")
    assert gwmod.get_default_provider(41) == "codex"
    # expiry -> refresh uses the ISSUED client id at the accounts token endpoint
    all_toks = gwmod._load_all()
    all_toks["41:codex"]["expires_at"] = time.time() - 10
    gwmod._save_all(all_toks)
    refreshed = await gwmod.get_valid_token(41, "codex")
    assert refreshed["access_token"] == access and refreshed["refresh_token"] == "rt-2"


@pytest.mark.asyncio
async def test_codex_paste_dispatches_by_callback_shape(gwmod, monkeypatch):
    """Both pendings exist: a legacy callback (no client_id) must use the legacy exchange even though
    a dynamic sign-in was started earlier (stale pending must not hijack it), and vice versa."""
    from urllib.parse import parse_qs, urlparse
    (gwmod.DATA_DIR / "codex_41.json").write_text(json.dumps(
        {"verifier": "manual-ver", "state": "legacy-state", "created": time.time()}))
    dyn_url = await gwmod.start_codex_dynamic(41)
    dyn_state = parse_qs(urlparse(dyn_url).query)["state"][0]
    dyn_access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-dyn2"}})
    _fake_client(monkeypatch, gwmod, post_map={
        "api/accounts/oauth/token": [FakeResp({"access_token": dyn_access, "refresh_token": "rtd", "expires_in": 3600})],
        "auth.openai.com/oauth/token": [FakeResp({"access_token": "legacy-access", "refresh_token": "rtl", "expires_in": 3600})],
    })
    legacy = await gwmod.exchange_codex_paste(
        41, "http://localhost:1455/auth/callback?code=legcode&state=legacy-state")
    assert legacy["access_token"] == "legacy-access" and not legacy.get("flow")
    dynamic = await gwmod.exchange_codex_paste(
        41, f"http://localhost:1455/auth/callback?code=dyncode&state={dyn_state}&client_id=issued-41")
    assert dynamic["access_token"] == dyn_access and dynamic.get("flow") == "dynamic"


@pytest.mark.asyncio
async def test_codex_dynamic_invalid_grant_explains_same_host_binding(gwmod, monkeypatch):
    """A dynamic paste rejected invalid_grant must tell the user why (same-host binding) and what
    to use instead — not leave them with a raw {'error': 'invalid_grant'} dict (the reported bug)."""
    from urllib.parse import parse_qs, urlparse
    dyn_url = await gwmod.start_codex_dynamic(43)
    dyn_state = parse_qs(urlparse(dyn_url).query)["state"][0]
    _fake_client(monkeypatch, gwmod, post_map={
        "api/accounts/oauth/token": [FakeResp({"error": "invalid_grant"}, 400)],
    })
    with pytest.raises(RuntimeError) as ei:
        await gwmod.exchange_codex_paste(
            43, f"http://localhost:1455/auth/callback?code=zz&state={dyn_state}&client_id=issued-43")
    msg = str(ei.value)
    assert msg.startswith("Codex exchange failed: {'error': 'invalid_grant'}")
    assert "same machine" in msg and "Device code" in msg


@pytest.mark.asyncio
async def test_codex_manual_stores_account_id(gwmod, monkeypatch):
    (gwmod.DATA_DIR / "codex_88.json").write_text(json.dumps(
        {"verifier": "v" * 43, "state": "s" * 8, "created": time.time()}))
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acc-42"}})
    _fake_client(monkeypatch, gwmod, post_map={
        "auth.openai.com/oauth/token": [FakeResp({"access_token": access, "refresh_token": "rt", "expires_in": 3600})]})
    tok = await gwmod.exchange_codex_manual(88, "the-code")
    assert tok["account_id"] == "acc-42"
    assert gwmod._load_all()["88:codex"]["account_id"] == "acc-42"


# --------------------------------------------------------------------------- GitHub Copilot device flow

@pytest.mark.asyncio
async def test_github_copilot_device_flow_and_refresh(gwmod, monkeypatch):
    future = time.time() + 1800
    _fake_client(monkeypatch, gwmod,
                 post_map={
                     "device/code": [FakeResp({"device_code": "dev-1", "user_code": "WDXY-1",
                                               "verification_uri": "https://github.com/login/device",
                                               "interval": 5, "expires_in": 900})],
                     "oauth/access_token": [FakeResp({"error": "authorization_pending"}),
                                            FakeResp({"access_token": "gh-token"})],
                 },
                 get_map={
                     "copilot_internal/v2/token": [FakeResp({"token": "cop-1", "expires_at": future}),
                                                   FakeResp({"token": "cop-2", "expires_at": future + 900})],
                 })
    uri, code = await gwmod.start_github_device(55)
    assert uri == "https://github.com/login/device" and code == "WDXY-1"
    assert (await gwmod.poll_github_device(55)).get("pending") is True
    tok = await gwmod.poll_github_device(55)
    assert tok["access_token"] == "cop-1" and tok["github_token"] == "gh-token"
    assert gwmod.list_logged_in(55) == ["github"]
    # expiry -> refresh re-exchanges the GitHub token for a fresh Copilot token (no re-login needed)
    all_toks = gwmod._load_all()
    all_toks["55:github"]["expires_at"] = time.time() - 10
    gwmod._save_all(all_toks)
    refreshed = await gwmod.get_valid_token(55, "github")
    assert refreshed["access_token"] == "cop-2"
    # device start/poll must present the OpenCode Copilot client id (the VS Code id 404s live)
    sent = [d for _u, d in gwmod._seen_data if isinstance(d, dict)]
    assert sent and all(d.get("client_id") == "Ov23li8tweQw6odWQebz" for d in sent if "client_id" in d)


@pytest.mark.asyncio
async def test_github_copilot_direct_fallback_when_v2_exchange_fails(gwmod, monkeypatch):
    """Current OpenCode method: if the v2 token exchange yields nothing, use the GitHub token
    directly with the account endpoint from copilot_internal/user."""
    _fake_client(monkeypatch, gwmod,
                 post_map={
                     "device/code": [FakeResp({"device_code": "dev-2", "user_code": "ABCD-1",
                                               "verification_uri": "https://github.com/login/device",
                                               "interval": 5, "expires_in": 900})],
                     "oauth/access_token": [FakeResp({"access_token": "gh-token-2"})],
                 },
                 get_map={
                     "copilot_internal/v2/token": [FakeResp({"message": "nope"}, 401)],
                     "copilot_internal/user": [FakeResp({"chat_enabled": True,
                                                         "endpoints": {"api": "https://api.githubcopilot.com/"}})],
                 })
    await gwmod.start_github_device(56)
    tok = await gwmod.poll_github_device(56)
    assert tok["access_token"] == "gh-token-2" and tok["direct"] is True
    assert tok["api_base"] == "https://api.githubcopilot.com" and tok["expires_at"] == 0
    # direct tokens never "refresh" via the v2 exchange
    assert (await gwmod.get_valid_token(56, "github"))["access_token"] == "gh-token-2"


# --------------------------------------------------------------------------- OpenCode Console device flow

@pytest.mark.asyncio
async def test_opencode_device_flow_and_refresh_and_models(gwmod, monkeypatch):
    """OpenCode Console has no /oauth/authorize (404): device login at {console}/auth/device/code
    with client_id=opencode-cli, poll {console}/auth/device/token, models at /inference/v1/models."""
    assert gwmod.PROVIDERS["opencode"]["client_id"] == "opencode-cli"
    assert gwmod.PROVIDERS["opencode"]["device_flow"] is True
    assert gwmod.PROVIDERS["opencode"]["models_url"] == "https://opencode.ai/inference/v1/models"
    _fake_client(monkeypatch, gwmod,
                 post_map={
                     "console/auth/device/code": [FakeResp({
                         "device_code": "oc-dev-1", "user_code": "PBKF-MLQC",
                         "verification_uri": "/console/device",
                         "verification_uri_complete": "/console/device?user_code=PBKF-MLQC&client_id=opencode-cli",
                         "expires_in": 600, "interval": 5})],
                     "console/auth/device/token": [
                         FakeResp({"error": "authorization_pending"}, 400),
                         FakeResp({"access_token": "oc-at-1", "refresh_token": "oc-rt-1",
                                   "expires_in": 3600, "org_id": "org-1"}),
                         FakeResp({"access_token": "oc-at-2", "refresh_token": "oc-rt-2", "expires_in": 3600}),
                     ],
                 },
                 get_map={
                     "console/api/user": [FakeResp({"id": "user-9", "email": "oc@example.com"})],
                     "console/api/orgs": [FakeResp([{"id": "org-1", "name": "Acme"}])],
                     "inference/v1/models": [FakeResp({"object": "list", "data": [{"id": "big-pickle"}, {"id": "gpt-5.6-sol"}]})],
                 })
    verify_url, user_code = await gwmod.start_opencode_device(71)
    # relative verification_uri_complete is absolutized against the console server
    assert verify_url == "https://opencode.ai/console/device?user_code=PBKF-MLQC&client_id=opencode-cli"
    assert user_code == "PBKF-MLQC"
    sent = [d for _u, d in gwmod._seen_data if isinstance(d, dict)]
    assert sent[0] == {"client_id": "opencode-cli", "supports_org_scope": True}
    assert (await gwmod.poll_opencode_device(71)).get("pending") is True
    tok = await gwmod.poll_opencode_device(71)
    assert tok["access_token"] == "oc-at-1" and tok["refresh_token"] == "oc-rt-1"
    assert tok["account_id"] == "user-9" and tok["org_id"] == "org-1" and tok["org_name"] == "Acme"
    assert gwmod.get_default_provider(71) == "opencode"
    assert not (gwmod.DATA_DIR / "opencode_device_71.json").exists()
    # models list comes from the public inference endpoint shape {data:[{id}]}
    assert await gwmod.list_models_for_provider(71, "opencode") == ["big-pickle", "gpt-5.6-sol"]
    # expiry -> refresh posts the refresh grant to the same console token endpoint
    all_toks = gwmod._load_all()
    all_toks["71:opencode"]["expires_at"] = time.time() - 10
    gwmod._save_all(all_toks)
    refreshed = await gwmod.get_valid_token(71, "opencode")
    assert refreshed["access_token"] == "oc-at-2" and refreshed["refresh_token"] == "oc-rt-2"
    assert refreshed["org_id"] == "org-1"


@pytest.mark.asyncio
async def test_list_models_filters_non_chat_entries(gwmod, monkeypatch):
    """Catalogues mix chat with image/embedding/video/decision entries (OpenCode: 84 chat of
    118; jev-* are decision-only). The picker must only offer chat-usable ids, and must not
    truncate at 50 like before. Entries without type/modalities info are kept (simple shapes)."""
    gwmod._save_all({"77:opencode": {"access_token": "oc-at", "expires_at": time.time() + 3600},
                      "77:default": "opencode"})
    _fake_client(monkeypatch, gwmod, get_map={
        "inference/v1/models": [FakeResp({"data": [
            {"id": "big-pickle", "type": "chat"},
            {"id": "jev-1.13", "type": "decision"},
            {"id": "gpt-image-2", "type": "image"},
            {"id": "text-embedding-3-small", "type": "embedding"},
            {"id": "plain-model"},                                            # no type -> kept
            {"id": "img-only", "type": "chat", "modalities": {"output": ["image"]}},  # type wins (chat) -> kept per rule
            {"id": "artembed", "architecture": {"output_modalities": ["embedding"]}},  # no type, non-text output -> dropped
            {"id": "vision-chat", "architecture": {"output_modalities": ["text", "image"]}},
        ]})],
    })
    models = await gwmod.list_models_for_provider(77, "opencode")
    assert models == ["big-pickle", "plain-model", "img-only", "vision-chat"]


# --------------------------------------------------------------------------- Kilo device flow + unavailable providers

def test_kilo_cimd_document_shape(gwmod, monkeypatch):
    """Kilo fetches client_id as a JSON metadata document: it must name itself exactly, declare the
    device grant, and carry no secret. Served at /oauth/client.json by main.py."""
    doc = gwmod.kilo_client_metadata()
    base = gwmod._public_base_url()
    assert doc["client_id"] == f"{base}/oauth/client.json"
    assert doc["client_id"] == gwmod.PROVIDERS["kilo"]["client_id"]
    assert 1 <= len(doc["client_name"]) <= 200
    assert doc["redirect_uris"] == [f"{base}/oauth/callback"]
    assert "urn:ietf:params:oauth:grant-type:device_code" in doc["grant_types"]
    assert "refresh_token" in doc["grant_types"]
    assert doc["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in doc
    assert gwmod.PROVIDERS["kilo"]["token_url"] == "https://uts.kiloapps.io/token"
    assert gwmod.PROVIDERS["kilo"]["device_url"] == "https://uts.kiloapps.io/device_authorization"
    assert gwmod.PROVIDERS["kilo"]["models_url"] == "https://ai-gateway.kilo.ai/api/v1/models"
    assert gwmod.PROVIDERS["kilo"].get("device_flow") is True
    # Railway's OAUTH_REDIRECT_URI is schemeless — the CIMD must still come out https://
    monkeypatch.setenv("OAUTH_REDIRECT_URI", "trad.example.com/oauth/callback")
    assert gwmod.kilo_client_metadata()["client_id"] == "https://trad.example.com/oauth/client.json"


@pytest.mark.asyncio
async def test_kilo_device_flow_and_refresh(gwmod, monkeypatch):
    """Device flow at uts.kiloapps.io; issued_tokens inference token wins over the profile token."""
    _fake_client(monkeypatch, gwmod, post_map={
        "device_authorization": [FakeResp({
            "device_code": "kilo-dev-1", "user_code": "KILO-1234",
            "verification_uri": "https://uts.kiloapps.io/device",
            "verification_uri_complete": "https://uts.kiloapps.io/device?user_code=KILO-1234",
            "expires_in": 600, "interval": 5})],
        "uts.kiloapps.io/token": [
            FakeResp({"error": "authorization_pending"}, 400),
            FakeResp({"access_token": "kilo-inf-1", "token_type": "Bearer", "expires_in": 600,
                      "scope": "kilo-gateway:inference", "refresh_token": "kilo-rt-1",
                      "issued_tokens": [{"scope": "kilo-gateway:profile.read", "access_token": "kilo-prof-1"},
                                        {"scope": "kilo-gateway:inference", "access_token": "kilo-inf-1"}]}),
            FakeResp({"access_token": "kilo-inf-2", "token_type": "Bearer", "expires_in": 600,
                      "refresh_token": "kilo-rt-2",
                      "issued_tokens": [{"scope": "kilo-gateway:inference", "access_token": "kilo-inf-2"}]}),
        ],
    })
    verify_url, user_code = await gwmod.start_kilo_device(81)
    assert verify_url == "https://uts.kiloapps.io/device" and user_code == "KILO-1234"
    sent = [d for _u, d in gwmod._seen_data if isinstance(d, dict)]
    assert sent[0]["client_id"].endswith("/oauth/client.json") and sent[0]["scope"] == "kilo-gateway:inference"
    assert (await gwmod.poll_kilo_device(81)).get("pending") is True
    tok = await gwmod.poll_kilo_device(81)
    assert tok["access_token"] == "kilo-inf-1" and tok["refresh_token"] == "kilo-rt-1"
    assert gwmod.get_default_provider(81) == "kilo"
    assert not (gwmod.DATA_DIR / "kilo_device_81.json").exists()
    # refresh rotates the refresh token and persists the new one
    all_toks = gwmod._load_all()
    all_toks["81:kilo"]["expires_at"] = time.time() - 10
    gwmod._save_all(all_toks)
    refreshed = await gwmod.get_valid_token(81, "kilo")
    assert refreshed["access_token"] == "kilo-inf-2" and refreshed["refresh_token"] == "kilo-rt-2"
    assert gwmod._load_all()["81:kilo"]["refresh_token"] == "kilo-rt-2"


@pytest.mark.asyncio
async def test_hermes_device_flow_mints_agent_key_and_refresh(gwmod, monkeypatch):
    """Nous Portal device flow (hermes-cli): poll -> mint agent key via /api/oauth/agent-key and
    store THAT as the inference credential (raw OAuth token kept alongside); refresh re-mints."""
    _fake_client(monkeypatch, gwmod, post_map={
        "oauth/device/code": [FakeResp({
            "device_code": "dc_1", "user_code": "5CW4-QEJ5",
            "verification_uri": "https://portal.nousresearch.com/manage-subscription",
            "verification_uri_complete": "https://portal.nousresearch.com/manage-subscription?user_code=5CW4-QEJ5",
            "expires_in": 600, "interval": 5})],
        "api/oauth/token": [
            FakeResp({"error": "authorization_pending"}, 400),
            FakeResp({"access_token": "nous-at-1", "refresh_token": "nous-rt-1", "expires_in": 3600,
                      "scope": "inference:invoke inference:mint_agent_key"}),
            FakeResp({"access_token": "nous-at-2", "refresh_token": "nous-rt-2", "expires_in": 3600}),
        ],
        "oauth/agent-key": [
            FakeResp({"api_key": "agent-key-1", "key_id": "key-1", "expires_in": 7200}),
            FakeResp({"api_key": "agent-key-2", "key_id": "key-2", "expires_in": 7200}),
        ],
    }, get_map={
        "inference-api.nousresearch.com/v1/models": [FakeResp({"data": [{"id": "upstage/solar-mini-4-5:free"}]})],
    })
    verify_url, user_code = await gwmod.start_hermes_device(83)
    assert verify_url == "https://portal.nousresearch.com/manage-subscription?user_code=5CW4-QEJ5"
    assert user_code == "5CW4-QEJ5"
    sent = [d for _u, d in gwmod._seen_data if isinstance(d, dict)]
    assert sent[0] == {"client_id": "hermes-cli", "scope": "inference:invoke inference:mint_agent_key"}
    assert (await gwmod.poll_hermes_device(83)).get("pending") is True
    tok = await gwmod.poll_hermes_device(83)
    assert tok["access_token"] == "agent-key-1"           # minted agent key is the inference credential
    assert tok["oauth_access_token"] == "nous-at-1" and tok["agent_key_id"] == "key-1"
    assert tok["refresh_token"] == "nous-rt-1"
    assert gwmod.get_default_provider(83) == "hermes"
    assert (await gwmod.list_models_for_provider(83, "hermes")) == ["upstage/solar-mini-4-5:free"]
    # refresh: new OAuth pair + fresh agent key minted from it
    all_toks = gwmod._load_all()
    all_toks["83:hermes"]["expires_at"] = time.time() - 10
    gwmod._save_all(all_toks)
    refreshed = await gwmod.get_valid_token(83, "hermes")
    assert refreshed["access_token"] == "agent-key-2" and refreshed["oauth_access_token"] == "nous-at-2"
    assert refreshed["refresh_token"] == "nous-rt-2" and refreshed["agent_key_id"] == "key-2"


def test_kiro_is_unavailable_not_dead_browser_flow(gwmod):
    """Kiro has no third-party OAuth: start_login must refuse with the explanation instead of
    building a URL on a NXDOMAIN host (404/name-error in the browser)."""
    assert gwmod.PROVIDERS["kiro"].get("unavailable") is True
    with pytest.raises(RuntimeError, match="no|not available|only|does not exist"):
        gwmod.start_login(5, "kiro", "https://trad.jrockmachine.dpdns.org/oauth/callback")
    # Hermes is NOT unavailable anymore: real Nous Portal device flow (portal.nousresearch.com).
    assert not gwmod.PROVIDERS["hermes"].get("unavailable")
    assert gwmod.PROVIDERS["hermes"]["client_id"] == "hermes-cli"
    assert gwmod.PROVIDERS["hermes"]["device_url"] == "https://portal.nousresearch.com/api/oauth/device/code"
    assert gwmod.PROVIDERS["hermes"]["models_url"] == "https://inference-api.nousresearch.com/v1/models"


# --------------------------------------------------------------------------- Telegram handlers

@pytest.fixture()
def tgmod(gwmod, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    sys.modules.pop("telegram_oauth", None)
    import telegram_oauth
    telegram_oauth.oauth = gwmod      # point the UI at the tmp-DATA_DIR gateway module
    return telegram_oauth


@pytest.mark.asyncio
async def test_codex_handler_accepts_full_redirect_url(tgmod, gwmod, monkeypatch):
    seen = {}

    async def fake_exchange(user_id, code):
        seen.update(user_id=user_id, code=code)

    monkeypatch.setattr(gwmod, "exchange_codex_manual", fake_exchange)
    replies = []

    async def reply(text):
        replies.append(text)

    update = NS(effective_user=NS(id=88), message=NS(reply_text=reply))
    ctx = NS(args=["http://localhost:1455/auth/callback?code=AbC123&state=xyz"])
    await tgmod.codex_code_handler(update, ctx)
    assert seen == {"user_id": 88, "code": "AbC123"}
    assert "Logged in to Codex" in replies[0]


@pytest.mark.asyncio
async def test_telegram_codex_button_offers_device_and_browser_not_dynamic(tgmod, gwmod, monkeypatch):
    """The Codex button must NOT start the dynamic 'Sign in with ChatGPT' flow: its codes are bound
    to the authorizing host/session, so a server bot redeeming them always gets invalid_grant
    (the reported bug). It offers the two server-redeemable flows instead."""
    started = {}

    async def fake_dynamic(user_id):
        started["dynamic"] = True
        return "https://auth.openai.com/api/accounts/authorize?client_id=dynamic_agent_client&state=s1"

    monkeypatch.setattr(gwmod, "start_codex_dynamic", fake_dynamic)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=66), data="oauth_login:codex")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert started == {}                                  # dynamic flow was not started
    assert "Device code" in captured["text"] and "Browser login" in captured["text"]
    assert "invalid_grant" in captured["text"]            # explains why old links are dead
    buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
    datas = [b.callback_data for b in buttons if b.callback_data]
    assert "oauth_codex_device" in datas and "oauth_codex_browser" in datas
    assert all(not b.url for b in buttons)                # no direct (dynamic) sign-in URL button


@pytest.mark.asyncio
async def test_telegram_codex_done_shows_waiting(tgmod, gwmod, monkeypatch):
    async def fake_poll(user_id):
        return {"pending": True, "interval": 5}

    monkeypatch.setattr(gwmod, "poll_codex_device", fake_poll)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=66), data="oauth_codex_done")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "Still waiting" in captured["text"]


@pytest.mark.asyncio
async def test_telegram_opencode_button_starts_device_login(tgmod, gwmod, monkeypatch):
    """Opencode in /login must start the Console DEVICE flow, never the generic browser
    flow to opencode.ai/oauth/authorize (404 in the browser)."""
    async def fake_start(user_id):
        return ("https://opencode.ai/console/device?user_code=PBKF-MLQC&client_id=opencode-cli", "PBKF-MLQC")

    monkeypatch.setattr(gwmod, "start_opencode_device", fake_start)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=67), data="oauth_login:opencode")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "PBKF-MLQC" in captured["text"]
    buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
    assert any(b.url and "opencode.ai/console/device" in b.url for b in buttons)
    assert "oauth_opencode_done" in [b.callback_data for b in buttons if b.callback_data]


@pytest.mark.asyncio
async def test_telegram_opencode_done_shows_waiting(tgmod, gwmod, monkeypatch):
    async def fake_poll(user_id):
        return {"pending": True, "interval": 5}

    monkeypatch.setattr(gwmod, "poll_opencode_device", fake_poll)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=67), data="oauth_opencode_done")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "Still waiting" in captured["text"]


@pytest.mark.asyncio
async def test_telegram_kilo_button_starts_device_login(tgmod, gwmod, monkeypatch):
    async def fake_start(user_id):
        return ("https://uts.kiloapps.io/device", "KILO-1234")

    monkeypatch.setattr(gwmod, "start_kilo_device", fake_start)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=68), data="oauth_login:kilo")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "KILO-1234" in captured["text"]
    buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
    assert any(b.url and "uts.kiloapps.io/device" in b.url for b in buttons)
    assert "oauth_kilo_done" in [b.callback_data for b in buttons if b.callback_data]


@pytest.mark.asyncio
async def test_telegram_kilo_done_shows_waiting(tgmod, gwmod, monkeypatch):
    async def fake_poll(user_id):
        return {"pending": True, "interval": 5}

    monkeypatch.setattr(gwmod, "poll_kilo_device", fake_poll)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=68), data="oauth_kilo_done")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "Still waiting" in captured["text"]


@pytest.mark.asyncio
async def test_telegram_kiro_button_explains_unavailable(tgmod, gwmod):
    """Kiro menu tap must explain (no URL buttons to dead hosts, no 404 in the browser)."""
    for pid, needle in (("kiro", "Kiro"),):
        captured = {}

        async def answer():
            pass

        async def edit(text, **kw):
            captured.update(text=text, **kw)

        q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=69), data=f"oauth_login:{pid}")
        await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
        assert needle in captured["text"] and "not available" in captured["text"]
        buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
        assert all(not b.url for b in buttons)


@pytest.mark.asyncio
async def test_telegram_hermes_button_starts_device_login(tgmod, gwmod, monkeypatch):
    """Hermes in /login starts the Nous Portal device flow (not the old unavailable dead-end)."""
    async def fake_start(user_id):
        return ("https://portal.nousresearch.com/manage-subscription?user_code=5CW4-QEJ5", "5CW4-QEJ5")

    monkeypatch.setattr(gwmod, "start_hermes_device", fake_start)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=70), data="oauth_login:hermes")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "5CW4-QEJ5" in captured["text"]
    buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
    assert any(b.url and "portal.nousresearch.com" in b.url for b in buttons)
    assert "oauth_hermes_done" in [b.callback_data for b in buttons if b.callback_data]


@pytest.mark.asyncio
async def test_telegram_hermes_done_shows_waiting(tgmod, gwmod, monkeypatch):
    async def fake_poll(user_id):
        return {"pending": True, "interval": 5}

    monkeypatch.setattr(gwmod, "poll_hermes_device", fake_poll)
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(text=text, **kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=70), data="oauth_hermes_done")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    assert "Still waiting" in captured["text"]


@pytest.mark.asyncio
async def test_telegram_models_pagination(tgmod, gwmod, monkeypatch):
    """Catalogues run to hundreds of models: the picker paginates 20/page with Prev/Next
    instead of silently truncating at the first 20 (the reported limitation)."""
    all_models = [f"model-{i:02d}" for i in range(45)]
    gwmod._save_all({"88:opencode": {"access_token": "oc-at"}, "88:default": "opencode"})

    async def fake_list(user_id, provider):
        return list(all_models)
    monkeypatch.setattr(gwmod, "list_models_for_provider", fake_list)
    ctx = NS(user_data={})

    async def tap(data):
        captured = {}

        async def answer():
            pass

        async def edit(text, **kw):
            captured.update(text=text, **kw)
        q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=88), data=data)
        await tgmod.on_oauth_button(NS(callback_query=q), ctx)
        buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
        return captured, buttons

    captured, buttons = await tap("oauth_models")
    assert "page 1/3" in captured["text"] and "45 chat models" in captured["text"]
    picks = [b.callback_data for b in buttons if (b.callback_data or "").startswith("oauth_pick_model:")]
    assert picks[0] == "oauth_pick_model:0" and picks[-1] == "oauth_pick_model:19" and len(picks) == 20
    assert "oauth_models_page:1" in [b.callback_data for b in buttons]
    assert not any((b.callback_data or "").startswith("oauth_models_page:0") for b in buttons)

    captured, buttons = await tap("oauth_models_page:1")
    assert "page 2/3" in captured["text"]
    picks = [b.callback_data for b in buttons if (b.callback_data or "").startswith("oauth_pick_model:")]
    assert picks[0] == "oauth_pick_model:20" and picks[-1] == "oauth_pick_model:39"
    assert "oauth_models_page:0" in [b.callback_data for b in buttons]
    assert "oauth_models_page:2" in [b.callback_data for b in buttons]

    captured, buttons = await tap("oauth_models_page:2")
    assert "page 3/3" in captured["text"]
    picks = [b.callback_data for b in buttons if (b.callback_data or "").startswith("oauth_pick_model:")]
    assert picks == [f"oauth_pick_model:{i}" for i in range(40, 45)]
    assert not any((b.callback_data or "").startswith("oauth_models_page:3") for b in buttons)


@pytest.mark.asyncio
async def test_pick_model_uses_index_not_long_name(tgmod, gwmod):
    async def answer():
        pass

    async def edit(text, **kw):
        pass

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=88), data="oauth_pick_model:1")
    update = NS(callback_query=q)
    ctx = NS(user_data={"oauth_models": ["short", "gpt-x-with-a-very-long-name-0123456789-abcdefghij"]})
    await tgmod.on_oauth_button(update, ctx)
    assert gwmod._load_all()["88:default_model"] == "gpt-x-with-a-very-long-name-0123456789-abcdefghij"


@pytest.mark.asyncio
async def test_models_buttons_fit_telegram_callback_limit(tgmod, gwmod, monkeypatch):
    async def fake_list(user_id, provider):
        return ["m" * 80, "ok-model"]

    monkeypatch.setattr(gwmod, "list_models_for_provider", fake_list)
    gwmod._save_all({"99:github": {"access_token": "t"}, "99:default": "github"})
    captured = {}

    async def answer():
        pass

    async def edit(text, **kw):
        captured.update(kw)

    q = NS(answer=answer, edit_message_text=edit, from_user=NS(id=99), data="oauth_models")
    await tgmod.on_oauth_button(NS(callback_query=q), NS(user_data={}))
    buttons = [b for row in captured["reply_markup"].inline_keyboard for b in row]
    pick = [b for b in buttons if b.callback_data.startswith("oauth_pick_model")]
    assert pick and all(len(b.callback_data.encode()) <= 64 for b in pick)
