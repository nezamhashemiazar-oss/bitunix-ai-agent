"""OAuth gateway connections: log in to a provider once (browser), use it forever — no client id in .env.

Like the "Add Connection" buttons in a gateway dashboard (9Router etc.), the public OAuth client ids of the
official CLI apps are built in here, so the user never has to create/register an OAuth app or paste a client id
into .env:

  codex    ChatGPT/Codex subscription — PKCE flow (redirect lands on localhost:1455; paste that URL back here,
           which also works headless/on Railway where nothing listens on localhost).
  copilot  GitHub Copilot — device flow (open the verification URL, type the code; no secret needed either).
  gateway  any OpenAI-compatible gateway you already logged into elsewhere (9Router on :20128, a router URL...):
           just its base URL, key optional.

Connections (access + refresh tokens) live in the same DB as everything else (SQLite file or DATABASE_URL
Postgres), survive redeploys, and can be listed/activated/removed from chat (`oauth ...`), Telegram, or the
web gateway at /gateway. Tokens are never returned by the API — only a masked hint.

`CODEX_CLIENT_ID` / `GITHUB_COPILOT_CLIENT_ID` env vars may override the built-ins, but are never required.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from ..storage.backend import connect

log = logging.getLogger("bitunix.oauth")

# Public OAuth client ids shipped in the official open-source CLIs (Muse, VS Code Copilot).
# These are NOT secrets — that is why a gateway can offer "login with X" without asking for a client id.
# Codex: app_EMoamEEZ73f0CkXaXp7hrann is the CURRENT Muse/OpenCode client (byte-verified against
# openai/codex source and the OpenCode v2.5.1 binary — note lowercase 'k' in CkXa; the CKXa spelling
# fails authorize with invalid_authorize_client, which is exactly the bug this default once had).
# The older ...hrengo client now fails with invalid_authorize_client ("client_id and redirect_uri
# match your app's registration") — treat it as stale if someone still has it in CODEX_CLIENT_ID.
CODEX_CLIENT_ID_DEFAULT = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_CLIENT_ID_STALE = "app_EMoamEEZ73f0CkXaXp7hrengo"
CODEX_CLIENT_ID_TYPO = "app_EMoamEEZ73f0CKXaXp7hrann"  # uppercase-K misspelling: dead client, never use
# GitHub Copilot DEVICE flow client: OpenCode's Copilot client (opencode provider/github-copilot.ts clientID).
# Live-probed: POST /login/device/code with this id -> 200 + device_code; the VS Code app id below returns
# 404 Not Found (that app has no device flow) — the "GitHub login could not start: {'error': 'Not Found'}" bug.
COPILOT_CLIENT_ID_DEFAULT = "Ov23li8tweQw6odWQebz"
COPILOT_CLIENT_ID_DEAD = "Iv1.b507a08c87ec62998a0"   # VS Code Copilot app: device endpoint 404s for it, never use

CODEX_AUTH_URL = "https://auth.openai.com/oauth/authorize"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_REDIRECT_URI = "http://localhost:1455/auth/callback"
CODEX_DEVICE_USERCODE_URL = "https://auth.openai.com/api/accounts/deviceauth/usercode"
CODEX_DEVICE_TOKEN_URL = "https://auth.openai.com/api/accounts/deviceauth/token"
CODEX_DEVICE_VERIFY_URL = "https://auth.openai.com/codex/device"
CODEX_DEVICE_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"
CODEX_DEFAULT_MODEL = "gpt-5-codex"

# NEW "Sign in with ChatGPT" dynamic-registration flow (what current OpenCode uses; verified in its
# chatgpt provider source): first sign-in presents client_id=dynamic_agent_client, OpenAI registers a
# user-owned client and returns its issued client_id in the callback. No static client/redirect
# registration is involved.
# NOTE: kept only for same-host/local deployments (bot + browser on one machine/IP, like OpenCode
# itself). From a server, exchanging these codes fails invalid_grant (bound to the authorizing
# host/session) — so the DEFAULT flows offered anywhere are legacy browser and device code, which
# exchange server-side. (The legacy authorize failures seen earlier were the dead client ids above,
# not IP gating: with the correct client, /oauth/authorize returns 302 to /log-in.)
CODEX_DYNAMIC_AUTH_URL = "https://auth.openai.com/api/accounts/authorize"
CODEX_DYNAMIC_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
CODEX_DYNAMIC_CLIENT_ID = "dynamic_agent_client"
CODEX_DYNAMIC_REDIRECT_URI = "http://localhost:1455/auth/callback"  # Codex: loopback ONLY, never the public domain
CODEX_DYNAMIC_RESOURCE = "https://api.openai.com/v1"
CODEX_DYNAMIC_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"

COPILOT_DEVICE_URL = "https://github.com/login/device/code"
COPILOT_TOKEN_URL = "https://github.com/login/oauth/access_token"
COPILOT_EXCHANGE_URL = "https://api.github.com/copilot_internal/v2/token"
COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
COPILOT_BASE_URL = "https://api.githubcopilot.com"
COPILOT_DEFAULT_MODEL = "gpt-4o"

GATEWAY_DEFAULT_BASE_URL = "http://127.0.0.1:20128/v1"   # 9Router's default local port

PROVIDER_ALIASES = {
    "chatgpt": "codex", "chatgpt-codex": "codex", "openai-codex": "codex", "codex": "codex",
    "github": "copilot", "github-copilot": "copilot", "copilot": "copilot",
    "9router": "gateway", "router": "gateway", "local-gateway": "gateway", "gateway": "gateway", "custom": "gateway",
}


def normalize_provider(name: str | None) -> str:
    p = (name or "").strip().lower().replace("_", "-")
    return PROVIDER_ALIASES.get(p, p)


def codex_client_id() -> str:
    env = (os.getenv("CODEX_CLIENT_ID") or "").strip()
    if env and env != CODEX_CLIENT_ID_DEFAULT and env.lower() in (
            CODEX_CLIENT_ID_STALE.lower(), CODEX_CLIENT_ID_DEFAULT.lower()):
        # retired ...hrengo client, or the current client with wrong letter casing (CKXa) — both fail authorize
        log.warning("CODEX_CLIENT_ID is stale/wrong-case (fails invalid_authorize_client); "
                    "using the current built-in %s instead — delete/fix that env var.", CODEX_CLIENT_ID_DEFAULT)
        return CODEX_CLIENT_ID_DEFAULT
    return env or CODEX_CLIENT_ID_DEFAULT


def copilot_client_id() -> str:
    env = (os.getenv("GITHUB_COPILOT_CLIENT_ID") or os.getenv("COPILOT_CLIENT_ID") or "").strip()
    if env == COPILOT_CLIENT_ID_DEAD:
        log.warning("GITHUB_COPILOT_CLIENT_ID is the VS Code Copilot app (device endpoint 404s); "
                    "using the built-in OpenCode Copilot client %s instead — delete that env var.", COPILOT_CLIENT_ID_DEFAULT)
        return COPILOT_CLIENT_ID_DEFAULT
    return env or COPILOT_CLIENT_ID_DEFAULT


def mask_token(token: str | None) -> str:
    t = token or ""
    if len(t) > 12:
        return t[:4] + "…" + t[-4:]
    return "••••" if t else "(none)"


def decode_jwt_claims(token: str | None) -> dict:
    """Read (not verify) a JWT's claims. Only used to learn the account id/email from a token we just
    received directly from the provider's token endpoint over TLS."""
    try:
        payload = (token or "").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode()))
    except Exception:  # noqa: BLE001
        return {}


def _account_and_email(access_token: str, id_token: str = "") -> tuple[str, str]:
    account = email = ""
    for tok in (access_token, id_token):
        c = decode_jwt_claims(tok)
        auth = c.get("https://api.openai.com/auth") if isinstance(c, dict) else None
        if isinstance(auth, dict):
            account = account or str(auth.get("chatgpt_account_id") or "")
        email = email or str(c.get("email") or "") if isinstance(c, dict) else email
    return account, email


# --------------------------------------------------------------------------- plain HTTP helpers
# (module-level on purpose: tests monkeypatch these instead of the network)

async def _post_form(url: str, data: dict, headers: dict | None = None) -> dict:
    async with httpx.AsyncClient(timeout=60, trust_env=True) as c:
        r = await c.post(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        return r.json()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"OAuth HTTP {r.status_code}: {(r.text or '')[:300]}") from e


async def _post_json_status(url: str, body: dict, headers: dict | None = None) -> tuple[int, dict]:
    """POST JSON, return (status, parsed-body-or-{}). Used by the Codex device flow (403/404 = still waiting)."""
    async with httpx.AsyncClient(timeout=60, trust_env=True) as c:
        r = await c.post(url, json=body, headers={"Accept": "application/json", **(headers or {})})
    try:
        d = r.json()
    except Exception:  # noqa: BLE001
        d = {}
    return r.status_code, d if isinstance(d, dict) else {}


def _codex_device_headers() -> dict:
    # Muse's default auth client sends this UA + originator header on deviceauth calls.
    return {"Content-Type": "application/json", "User-Agent": "codex_cli_rs/0.0.0 (Linux; x86_64)",
            "originator": "codex_cli_rs"}


def _device_interval(raw) -> float:
    try:
        return max(1.0, float(str(raw or 5)))
    except (TypeError, ValueError):
        return 5.0


async def _get_json(url: str, headers: dict | None = None) -> dict:
    async with httpx.AsyncClient(timeout=60, trust_env=True) as c:
        r = await c.get(url, headers={"Accept": "application/json", **(headers or {})})
    try:
        d = r.json()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"OAuth HTTP {r.status_code}: {(r.text or '')[:300]}") from e
    if r.status_code >= 400:
        raise RuntimeError(f"OAuth HTTP {r.status_code}: {str(d)[:300]}")
    return d


# --------------------------------------------------------------------------- storage

class ConnectionStore:
    """oauth_connections + one-shot oauth_states (PKCE verifier / device code), in the agent's own DB."""

    def __init__(self, db_path: str):
        self.path = db_path
        self.conn = connect(db_path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS oauth_connections (id TEXT PRIMARY KEY, provider TEXT, name TEXT,"
            " access_token TEXT, refresh_token TEXT, expires_at REAL, account_id TEXT, email TEXT,"
            " base_url TEXT, model TEXT, extra TEXT, created REAL, updated REAL)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS oauth_states (state TEXT PRIMARY KEY, provider TEXT, verifier TEXT,"
            " device_code TEXT, created REAL, expires REAL)")

    # -- connections
    def save(self, conn: dict) -> dict:
        now = time.time()
        cid = conn.get("id") or uuid.uuid4().hex[:24]
        extra = conn.get("extra")
        row = {
            "id": cid, "provider": normalize_provider(conn.get("provider", "")),
            "name": conn.get("name") or "", "access_token": conn.get("access_token") or "",
            "refresh_token": conn.get("refresh_token") or "", "expires_at": float(conn.get("expires_at") or 0),
            "account_id": conn.get("account_id") or "", "email": conn.get("email") or "",
            "base_url": conn.get("base_url") or "", "model": conn.get("model") or "",
            "extra": json.dumps(extra) if isinstance(extra, (dict, list)) else (extra or ""),
            "created": float(conn.get("created") or now), "updated": now,
        }
        if self.get(cid):
            self.conn.execute(
                "UPDATE oauth_connections SET provider=?, name=?, access_token=?, refresh_token=?, expires_at=?,"
                " account_id=?, email=?, base_url=?, model=?, extra=?, updated=? WHERE id=?",
                (row["provider"], row["name"], row["access_token"], row["refresh_token"], row["expires_at"],
                 row["account_id"], row["email"], row["base_url"], row["model"], row["extra"], row["updated"], cid))
        else:
            self.conn.execute(
                "INSERT INTO oauth_connections (id, provider, name, access_token, refresh_token, expires_at,"
                " account_id, email, base_url, model, extra, created, updated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["id"], row["provider"], row["name"], row["access_token"], row["refresh_token"],
                 row["expires_at"], row["account_id"], row["email"], row["base_url"], row["model"],
                 row["extra"], row["created"], row["updated"]))
        return self.get(cid) or row

    def get(self, ref: str | None) -> dict | None:
        """By id, else the newest connection of that provider name (so 'activate codex' works)."""
        if not ref:
            return None
        rows = self.conn.execute("SELECT * FROM oauth_connections WHERE id=?", (ref,))
        if rows:
            return dict(rows[0])
        rows = self.conn.execute(
            "SELECT * FROM oauth_connections WHERE provider=? ORDER BY updated DESC LIMIT 1",
            (normalize_provider(ref),))
        return dict(rows[0]) if rows else None

    def latest(self, provider: str) -> dict | None:
        return self.get(provider)

    def list(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM oauth_connections ORDER BY provider, updated DESC")]

    def delete(self, ref: str) -> bool:
        conn = self.get(ref)
        if not conn:
            return False
        self.conn.execute("DELETE FROM oauth_connections WHERE id=?", (conn["id"],))
        return True

    # -- one-shot login states
    def save_state(self, state: str, provider: str, verifier: str = "", device_code: str = "", ttl: float = 600):
        now = time.time()
        self.conn.execute("DELETE FROM oauth_states WHERE state=?", (state,))
        self.conn.execute(
            "INSERT INTO oauth_states (state, provider, verifier, device_code, created, expires) VALUES (?,?,?,?,?,?)",
            (state, normalize_provider(provider), verifier, device_code, now, now + ttl))

    def pop_state(self, state: str | None = None, provider: str | None = None) -> dict | None:
        if state:
            rows = self.conn.execute("SELECT * FROM oauth_states WHERE state=?", (state,))
        elif provider:
            rows = self.conn.execute(
                "SELECT * FROM oauth_states WHERE provider=? ORDER BY created DESC LIMIT 1",
                (normalize_provider(provider),))
        else:
            return None
        if not rows:
            return None
        row = dict(rows[0])
        self.conn.execute("DELETE FROM oauth_states WHERE state=?", (row["state"],))
        if row.get("expires") and float(row["expires"]) < time.time():
            return None
        return row

    def peek_state(self, provider: str) -> dict | None:
        rows = self.conn.execute(
            "SELECT * FROM oauth_states WHERE provider=? ORDER BY created DESC LIMIT 1",
            (normalize_provider(provider),))
        if not rows:
            return None
        row = dict(rows[0])
        return row if not row.get("expires") or float(row["expires"]) >= time.time() else None

    # -- token freshness
    async def fresh_token(self, conn: dict | None) -> str:
        """A currently-valid access token for this connection (refreshing/exchanging when needed)."""
        if not conn:
            return ""
        provider = normalize_provider(conn.get("provider", ""))
        access = conn.get("access_token") or ""
        expires = float(conn.get("expires_at") or 0)
        if provider == "gateway":
            return access
        if access and (not expires or expires > time.time() + 60):
            return access
        if provider == "codex":
            try:
                extra = json.loads(conn.get("extra") or "{}")
            except (TypeError, ValueError):
                extra = {}
            if isinstance(extra, dict) and extra.get("flow") == "dynamic" and conn.get("refresh_token"):
                return (await refresh_codex_dynamic(self, conn)).get("access_token") or ""
        if provider == "codex" and conn.get("refresh_token"):
            return (await refresh_codex(self, conn)).get("access_token") or ""
        if provider == "copilot":
            try:
                extra = json.loads(conn.get("extra") or "{}")
            except (TypeError, ValueError):
                extra = {}
            gh = extra.get("github_token") or ""
            if gh:
                return (await exchange_copilot_token(self, conn, gh)).get("access_token") or ""
        return access


def public_connection(conn: dict) -> dict:
    """What the API/UI may show: never the tokens themselves, only a masked hint."""
    extra = {}
    try:
        extra = json.loads(conn.get("extra") or "{}")
        if not isinstance(extra, dict):
            extra = {}
    except (TypeError, ValueError):
        extra = {}
    token = conn.get("access_token") or ""
    return {
        "id": conn.get("id"), "provider": conn.get("provider"), "name": conn.get("name") or "",
        "label": conn.get("email") or conn.get("name") or conn.get("provider"),
        "email": conn.get("email") or "", "account_id": conn.get("account_id") or "",
        "has_token": bool(token), "token_hint": mask_token(token),
        "expires_at": conn.get("expires_at") or 0, "expired": bool(conn.get("expires_at") and float(conn["expires_at"]) <= time.time()),
        "base_url": conn.get("base_url") or "", "model": conn.get("model") or "",
        "plan": extra.get("plan") or "", "created": conn.get("created") or 0, "updated": conn.get("updated") or 0,
    }


# --------------------------------------------------------------------------- Codex (ChatGPT subscription)

def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def build_codex_auth_url(state: str, verifier: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    # Exact parameter set Muse / OpenCode (legacy browser flow) send — OpenAI rejects the
    # authorize request with invalid_authorize_client when codex_cli_simplified_flow/originator are missing.
    return CODEX_AUTH_URL + "?" + urlencode({
        "response_type": "code", "client_id": codex_client_id(), "redirect_uri": CODEX_REDIRECT_URI,
        "scope": "openid profile email offline_access", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true", "originator": "codex_cli_rs",
    })


async def start_codex_login(store: ConnectionStore) -> dict:
    verifier, _ = _pkce()
    state = secrets.token_urlsafe(24)
    store.save_state(state, "codex", verifier=verifier, ttl=900)
    return {"provider": "codex", "auth_url": build_codex_auth_url(state, verifier), "state": state,
            "expires_in": 900,
            "instruction": "Open the link, log in, then paste the full localhost:1455 URL from the address bar "
                           "(or just the code) back: 'oauth codex <paste>' in chat, or the gateway page."}


async def _codex_token_exchange(store: ConnectionStore, data: dict, existing: dict | None = None,
                                token_url: str = CODEX_TOKEN_URL) -> dict:
    # Structured product UA + originator (like Muse/OpenCode): the accounts token endpoint
    # rejects the default python-httpx UA with invalid_grant.
    resp = await _post_form(token_url, data, headers={"User-Agent": "codex_cli_rs/0.0.0 (Linux; x86_64)",
                                                       "originator": "codex_cli_rs"})
    if not isinstance(resp, dict) or resp.get("error") or not resp.get("access_token"):
        err = (resp or {}).get("error_description") or (resp or {}).get("error") or resp
        hint = ""
        if (resp or {}).get("error") == "invalid_grant" and token_url == CODEX_DYNAMIC_TOKEN_URL:
            # Dynamic codes are bound to the authorizing host/session; a server cannot redeem them.
            hint = (" — this was a dynamic 'Sign in with ChatGPT' code, which can only be redeemed by "
                    "the same machine that authorized it, not by this server. Start again with "
                    "'oauth login codex' (legacy browser) or 'oauth login codex device'.")
        raise RuntimeError(f"Codex OAuth failed: {str(err)[:300]}{hint}")
    access = resp["access_token"]
    account, email = _account_and_email(access, resp.get("id_token") or "")
    claims = decode_jwt_claims(resp.get("id_token") or "") or decode_jwt_claims(access)
    auth = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
    plan = str(auth.get("chatgpt_plan_type") or "") if isinstance(auth, dict) else ""
    conn = dict(existing or {})
    prev_extra = conn.get("extra") if isinstance(conn.get("extra"), dict) else {}
    if not prev_extra:
        try:
            prev_extra = json.loads(conn.get("extra") or "{}")
            if not isinstance(prev_extra, dict):
                prev_extra = {}
        except (TypeError, ValueError):
            prev_extra = {}
    extra = {"plan": plan or prev_extra.get("plan", "")}
    if prev_extra.get("flow") == "dynamic":
        extra.update({"flow": "dynamic", "client_id": prev_extra.get("client_id", "")})
    conn.update({
        "provider": "codex", "access_token": access,
        "refresh_token": resp.get("refresh_token") or conn.get("refresh_token") or "",
        "expires_at": time.time() + float(resp.get("expires_in") or 3600),
        "account_id": account or conn.get("account_id") or "", "email": email or conn.get("email") or "",
        "base_url": conn.get("base_url") or "https://chatgpt.com/backend-api/codex",
        "model": conn.get("model") or CODEX_DEFAULT_MODEL,
        "extra": extra,
    })
    return store.save(conn)


async def complete_codex_login(store: ConnectionStore, code: str | None = None,
                               redirect_url: str | None = None, state: str | None = None) -> dict:
    if redirect_url:
        q = parse_qs(urlparse(redirect_url).query)
        if q.get("error"):
            raise RuntimeError(f"Codex login was cancelled/failed: {(q.get('error_description') or q['error'])[0]}")
        code = code or (q.get("code") or [""])[0]
        state = state or (q.get("state") or [None])[0]
    if not code:
        raise ValueError("No code found. Paste the full http://localhost:1455/auth/callback?... URL, or the code itself.")
    row = store.pop_state(state, "codex")
    if not row or not row.get("verifier"):
        raise RuntimeError("This login link has expired (15 min). Send 'oauth login codex' again and paste the new redirect URL.")
    return await _codex_token_exchange(store, {
        "grant_type": "authorization_code", "client_id": codex_client_id(), "code": code,
        "redirect_uri": CODEX_REDIRECT_URI, "code_verifier": row["verifier"],
    })


def build_codex_dynamic_auth_url(state: str, verifier: str, host_id: str, nonce: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return CODEX_DYNAMIC_AUTH_URL + "?" + urlencode({
        "client_id": CODEX_DYNAMIC_CLIENT_ID, "agent_name_hint": "J-Rock", "ext_agent_host_id": host_id,
        "response_type": "code", "redirect_uri": CODEX_DYNAMIC_REDIRECT_URI, "scope": CODEX_DYNAMIC_SCOPE,
        "resource": CODEX_DYNAMIC_RESOURCE, "state": state, "nonce": nonce,
        "code_challenge_method": "S256", "code_challenge": challenge,
    })


async def start_codex_dynamic(store: ConnectionStore) -> dict:
    """NEW 'Sign in with ChatGPT' dynamic-registration flow (what current OpenCode uses). First sign-in
    registers a user-owned client; OpenAI returns its issued client_id in the callback URL."""
    verifier, _ = _pkce()
    state = secrets.token_urlsafe(24)
    host_id = f"urn:uuid:{uuid.uuid4()}"
    # states row: verifier=PKCE verifier, device_code=ext_agent_host_id (repurposed fields, internal only)
    store.save_state(state, "codex-dynamic", verifier=verifier, device_code=host_id, ttl=900)
    return {"provider": "codex", "flow": "dynamic", "auth_url": build_codex_dynamic_auth_url(state, verifier, host_id, secrets.token_urlsafe(24)),
            "state": state, "expires_in": 900,
            "instruction": "Open the link, sign in with ChatGPT, then paste the FULL localhost callback URL back "
                           "(it contains code + the issued client_id): 'oauth codex <paste>' in chat, or the gateway page."}


async def complete_codex_dynamic(store: ConnectionStore, code: str | None = None,
                                 redirect_url: str | None = None, state: str | None = None) -> dict:
    issued_client_id = ""
    if redirect_url:
        q = parse_qs(urlparse(redirect_url).query)
        if q.get("error"):
            raise RuntimeError(f"ChatGPT sign-in was cancelled/failed: {(q.get('error_description') or q['error'])[0]}")
        code = code or (q.get("code") or [""])[0]
        state = state or (q.get("state") or [None])[0]
        issued_client_id = (q.get("client_id") or [""])[0]
    if not code:
        raise ValueError("No code found. Paste the FULL http://localhost:1455/auth/callback?... URL (it also carries the issued client_id).")
    if not issued_client_id:
        raise RuntimeError("This callback has no client_id — paste the FULL redirect URL from the address bar, not just the code.")
    row = store.pop_state(state, "codex-dynamic")
    if not row or not row.get("verifier"):
        raise RuntimeError("This login link has expired (15 min). Send 'oauth login codex' again and paste the new redirect URL.")
    existing = {"provider": "codex", "base_url": CODEX_DYNAMIC_RESOURCE, "model": CODEX_DEFAULT_MODEL,
                "extra": {"flow": "dynamic", "client_id": issued_client_id}}
    return await _codex_token_exchange(store, {
        "grant_type": "authorization_code", "client_id": issued_client_id, "code": code,
        "code_verifier": row["verifier"], "redirect_uri": CODEX_DYNAMIC_REDIRECT_URI,
        "resource": CODEX_DYNAMIC_RESOURCE,
    }, existing=existing, token_url=CODEX_DYNAMIC_TOKEN_URL)


async def refresh_codex_dynamic(store: ConnectionStore, conn: dict) -> dict:
    try:
        extra = json.loads(conn.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    issued = (extra.get("client_id") or "") if isinstance(extra, dict) else ""
    if not issued or not conn.get("refresh_token"):
        raise RuntimeError("Dynamic Codex connection has no issued client/refresh token; log in again: oauth login codex")
    return await _codex_token_exchange(store, {
        "grant_type": "refresh_token", "client_id": issued,
        "refresh_token": conn["refresh_token"], "resource": CODEX_DYNAMIC_RESOURCE,
    }, existing=conn, token_url=CODEX_DYNAMIC_TOKEN_URL)


async def complete_codex_paste(store: ConnectionStore, code: str | None = None,
                               redirect_url: str | None = None, state: str | None = None) -> dict:
    """Paste completion dispatch by callback SHAPE: dynamic callbacks carry client_id=oaiapp_...;
    legacy ones don't. (A stale dynamic pending must never hijack a legacy paste.)"""
    q = parse_qs(urlparse(redirect_url).query) if redirect_url else {}
    if q.get("client_id") and store.peek_state("codex-dynamic"):
        return await complete_codex_dynamic(store, code=code, redirect_url=redirect_url, state=state)
    if store.peek_state("codex"):
        return await complete_codex_login(store, code=code, redirect_url=redirect_url, state=state)
    if store.peek_state("codex-dynamic"):
        return await complete_codex_dynamic(store, code=code, redirect_url=redirect_url, state=state)
    return await complete_codex_login(store, code=code, redirect_url=redirect_url, state=state)


async def start_codex_device(store: ConnectionStore) -> dict:
    """Codex DEVICE flow (Muse --device-auth / OpenCode headless): the browser step has NO
    redirect_uri at all, so OpenAI's invalid_authorize_client cannot happen; works best on a phone."""
    status, resp = await _post_json_status(CODEX_DEVICE_USERCODE_URL, {"client_id": codex_client_id()},
                                           headers=_codex_device_headers())
    if status != 200 or not resp.get("device_auth_id"):
        raise RuntimeError(f"Codex device login could not start (HTTP {status}): {str(resp)[:220]}")
    state = secrets.token_urlsafe(24)
    store.save_state(state, "codex-device", verifier=resp.get("user_code") or resp.get("usercode") or "",
                     device_code=resp["device_auth_id"], ttl=900)
    return {"provider": "codex", "verification_uri": CODEX_DEVICE_VERIFY_URL,
            "user_code": resp.get("user_code") or resp.get("usercode") or "",
            "interval": _device_interval(resp.get("interval")), "expires_in": 900,
            "instruction": f"Open {CODEX_DEVICE_VERIFY_URL}, sign in and enter the code, then send 'oauth codex done'."}


async def complete_codex_device(store: ConnectionStore) -> dict:
    """One poll attempt: {'pending': True} while waiting, saved connection dict when approved."""
    row = store.peek_state("codex-device")
    if not row or not row.get("device_code"):
        raise RuntimeError("No Codex device login in progress. Send 'oauth login codex' first.")
    status, resp = await _post_json_status(CODEX_DEVICE_TOKEN_URL,
                                           {"device_auth_id": row["device_code"], "user_code": row.get("verifier") or ""},
                                           headers=_codex_device_headers())
    if status in (403, 404):
        return {"pending": True, "provider": "codex", "interval": 5}
    if status != 200 or not resp.get("authorization_code") or not resp.get("code_verifier"):
        raise RuntimeError(f"Codex device login failed (HTTP {status}): {str(resp)[:220]}")
    conn = await _codex_token_exchange(store, {
        "grant_type": "authorization_code", "client_id": codex_client_id(),
        "code": resp["authorization_code"], "redirect_uri": CODEX_DEVICE_REDIRECT_URI,
        "code_verifier": resp["code_verifier"],
    })
    store.pop_state(row["state"], "codex-device")
    return conn


async def refresh_codex(store: ConnectionStore, conn: dict) -> dict:
    if not conn.get("refresh_token"):
        raise RuntimeError("Codex connection has no refresh token; log in again: oauth login codex")
    return await _codex_token_exchange(store, {
        "grant_type": "refresh_token", "client_id": codex_client_id(),
        "refresh_token": conn["refresh_token"],
    }, existing=conn)


# --------------------------------------------------------------------------- GitHub Copilot (device flow)

async def start_copilot_login(store: ConnectionStore) -> dict:
    resp = await _post_form(COPILOT_DEVICE_URL, {"client_id": copilot_client_id(), "scope": "read:user"})
    if not isinstance(resp, dict) or not resp.get("device_code"):
        raise RuntimeError(f"GitHub device flow failed: {str(resp)[:300]}")
    state = secrets.token_urlsafe(24)
    store.save_state(state, "copilot", device_code=resp["device_code"], ttl=float(resp.get("expires_in") or 900))
    return {"provider": "copilot", "verification_uri": resp.get("verification_uri") or "https://github.com/login/device",
            "user_code": resp.get("user_code") or "", "device_code": resp["device_code"],
            "interval": float(resp.get("interval") or 5), "expires_in": float(resp.get("expires_in") or 900),
            "instruction": "Open the verification link, enter the code, then send 'oauth copilot done'."}


async def _copilot_user_info(github_token: str) -> dict | None:
    """Current OpenCode method: GET copilot_internal/user with the GitHub token itself returns
    {chat_enabled, endpoints:{api}} — the account's Copilot API endpoint. None on any failure."""
    try:
        user = await _get_json(COPILOT_USER_URL, headers={
            "Authorization": f"Bearer {github_token}", "Accept": "application/json",
            "X-GitHub-Api-Version": "2025-04-01",
        })
    except Exception:  # noqa: BLE001 - lookup is best-effort fallback; caller reports the combined failure
        return None
    return user if isinstance(user, dict) else None


def _copilot_entitlement_error(user: dict | None) -> str | None:
    """Mirror OpenCode copilotEntitlementError: explicit chat_enabled=False is the only denial signal."""
    if not isinstance(user, dict) or user.get("chat_enabled") is not False:
        return None
    if user.get("can_signup_for_limited"):
        return ("This GitHub account is not signed up for GitHub Copilot. Sign up for Copilot Free at "
                "https://github.com/features/copilot/plans and connect again.")
    return ("This GitHub account does not have GitHub Copilot access. It needs an active Copilot "
            "subscription or a seat assigned by an organization.")


async def exchange_copilot_token(store: ConnectionStore, conn: dict, github_token: str) -> dict:
    try:
        extra = json.loads(conn.get("extra") or "{}")
        if not isinstance(extra, dict):
            extra = {}
    except (TypeError, ValueError):
        extra = {}
    extra["github_token"] = github_token
    updated = dict(conn)
    resp: dict = {}
    try:
        resp = await _get_json(COPILOT_EXCHANGE_URL, headers={
            "Authorization": f"token {github_token}", "Editor-Version": "vscode/1.0.0",
            "Copilot-Integration-Id": "vscode-chat", "X-GitHub-Api-Version": "2025-04-01",
        })
    except Exception:  # noqa: BLE001 - fall through to the direct-token method below
        resp = {}
    if isinstance(resp, dict) and resp.get("token"):
        updated.update({"provider": "copilot", "access_token": resp["token"],
                        "expires_at": float(resp.get("expires_at") or 0),
                        "base_url": COPILOT_BASE_URL, "model": conn.get("model") or COPILOT_DEFAULT_MODEL,
                        "extra": extra})
        return store.save(updated)
    # Fallback (current OpenCode): use the GitHub token directly against the account endpoint.
    user = await _copilot_user_info(github_token)
    denied = _copilot_entitlement_error(user)
    if denied:
        raise RuntimeError(denied)
    if not user:
        raise RuntimeError(f"Copilot token exchange failed: {str(resp)[:300]} "
                           "(and the Copilot user lookup failed — is Copilot enabled on this account?)")
    endpoint = ((user.get("endpoints") or {}).get("api") or COPILOT_BASE_URL).rstrip("/")
    extra["direct_github_token"] = True
    updated.update({"provider": "copilot", "access_token": github_token,
                    "expires_at": 0,   # device-flow GitHub tokens do not expire here; fresh_token returns as-is
                    "base_url": endpoint, "model": conn.get("model") or COPILOT_DEFAULT_MODEL,
                    "extra": extra})
    return store.save(updated)


async def poll_copilot_login(store: ConnectionStore, device_code: str | None = None) -> dict:
    if not device_code:
        row = store.peek_state("copilot")
        device_code = (row or {}).get("device_code") or ""
    if not device_code:
        raise RuntimeError("No Copilot login in progress. Send 'oauth login copilot' first.")
    resp = await _post_form(COPILOT_TOKEN_URL, {
        "client_id": copilot_client_id(), "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    })
    if not isinstance(resp, dict):
        raise RuntimeError(f"GitHub device flow failed: {str(resp)[:200]}")
    if resp.get("access_token"):
        conn = store.save({"provider": "copilot", "access_token": "",
                           "base_url": COPILOT_BASE_URL, "model": COPILOT_DEFAULT_MODEL})
        return await exchange_copilot_token(store, conn, resp["access_token"])
    err = str(resp.get("error") or "")
    if err in ("authorization_pending", "slow_down"):
        return {"pending": True, "provider": "copilot", "interval": float(resp.get("interval") or 5),
                "detail": "waiting for you to approve on github.com"}
    if err in ("expired_token", "access_denied"):
        raise RuntimeError("GitHub Copilot login expired/was denied. Send 'oauth login copilot' again.")
    raise RuntimeError(f"GitHub device flow failed: {str(resp)[:300]}")


# --------------------------------------------------------------------------- generic gateway connection

def normalize_base_url(base_url: str) -> str:
    u = (base_url or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")].rstrip("/")
    return u


def add_gateway_connection(store: ConnectionStore, base_url: str, api_key: str = "", model: str = "",
                           name: str = "") -> dict:
    base_url = normalize_base_url(base_url)
    if not base_url:
        raise ValueError("base_url is required (e.g. http://127.0.0.1:20128/v1 for 9Router)")
    if "://" not in base_url:
        base_url = "http://" + base_url
    label = name or urlparse(base_url).netloc or "gateway"
    return store.save({"provider": "gateway", "name": label, "access_token": (api_key or "").strip(),
                       "base_url": base_url, "model": model or "auto"})


# --------------------------------------------------------------------------- Telegram Login (web OAuth)

def telegram_login_hash(params: dict, bot_token: str) -> str:
    """The hash Telegram's Login Widget signs, so the web gateway can verify a login with the BOT token
    the agent already has — no Telegram client_id/secret to put in .env."""
    check = "\n".join(f"{k}={params[k]}" for k in sorted(params) if k != "hash" and params.get(k) not in (None, ""))
    secret = hashlib.sha256((bot_token or "").encode()).digest()
    return hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()


def verify_telegram_login(params: dict, bot_token: str, max_age: float = 3600, now: float | None = None) -> dict | None:
    """Return the verified Telegram user dict, or None. `params` = the widget callback query params."""
    if not bot_token or not params or not params.get("hash"):
        return None
    try:
        given = str(params["hash"]).lower()
    except Exception:  # noqa: BLE001
        return None
    if not hmac.compare_digest(telegram_login_hash(params, bot_token), given):
        return None
    try:
        auth_date = int(params.get("auth_date") or 0)
    except (TypeError, ValueError):
        return None
    now = time.time() if now is None else now
    if auth_date <= 0 or now - auth_date > max_age or auth_date > now + 300:
        return None
    return {k: params.get(k) for k in ("id", "first_name", "last_name", "username", "photo_url", "auth_date")}


def first_telegram_owner(allowed: list[str], uid: str | int) -> bool:
    """True when nobody owns the bot yet: the first Telegram user (via bot message OR web login) becomes
    the owner — saved automatically, TELEGRAM_ALLOWED_USER_IDS in .env is optional."""
    return not [a for a in (allowed or []) if str(a).strip()]
