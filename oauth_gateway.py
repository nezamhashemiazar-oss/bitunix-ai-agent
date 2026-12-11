from __future__ import annotations
import os
import json
import time
import secrets
import hashlib
import base64
import asyncio
import uuid
from pathlib import Path
from urllib.parse import urlencode, parse_qs, urlparse
import httpx

try:  # optional at import time: without cryptography the bot still runs (tokens kept as plain JSON + a loud warning)
    from cryptography.fernet import Fernet
except Exception:  # noqa: BLE001
    Fernet = None  # type: ignore[assignment]

DATA_DIR = Path(os.getenv("DATA_DIR", "oauth_data"))
DATA_DIR.mkdir(exist_ok=True)


def _load_fernet():
    """Encryption key that SURVIVES restarts.

    Old bug: a fresh random key was generated on every boot when OAUTH_ENCRYPTION_KEY was unset/invalid,
    so every previously stored token became undecryptable after the next deploy (silent logout of all
    providers). Now: env key wins; otherwise a generated key is persisted in oauth_data/.fernet_key.
    On ephemeral hosts (Railway without a volume) set OAUTH_ENCRYPTION_KEY explicitly — see .env.example.
    """
    if Fernet is None:
        print("WARNING: cryptography not installed — OAuth tokens will be stored UNENCRYPTED (pip install cryptography)")
        return None
    env_key = (os.getenv("OAUTH_ENCRYPTION_KEY", "") or "").strip()
    if env_key:
        try:
            return Fernet(env_key.encode())
        except Exception:
            print("WARNING: OAUTH_ENCRYPTION_KEY is not a valid Fernet key — falling back to the stored key file "
                  "(oauth_data/.fernet_key). Generate one: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")
    key_file = DATA_DIR / ".fernet_key"
    try:
        if key_file.exists():
            return Fernet(key_file.read_text().strip().encode())
        key = Fernet.generate_key()
        key_file.write_bytes(key)
        try:
            key_file.chmod(0o600)
        except Exception:
            pass
        print(f"OAuth: generated encryption key stored in {key_file} (set OAUTH_ENCRYPTION_KEY to pin it across redeploys)")
        return Fernet(key)
    except Exception as e:
        print(f"WARNING: could not load/store encryption key ({e}) — tokens will be stored unencrypted")
        return None


fernet = _load_fernet()

DATABASE_URL = os.getenv("DATABASE_URL", "")
_pg_pool = None

async def _pg():
    global _pg_pool
    if _pg_pool is None and DATABASE_URL:
        try:
            import asyncpg
            _pg_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)
            async with _pg_pool.acquire() as c:
                await c.execute(
                    "CREATE TABLE IF NOT EXISTS oauth_tokens "
                    "(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated TIMESTAMPTZ DEFAULT NOW())"
                )
        except Exception as e:
            print(f"Neon failed, using file: {e}")
            _pg_pool = False
    return _pg_pool if _pg_pool else None

def _enc(d):
    if fernet is None:
        return json.dumps(d)
    return fernet.encrypt(json.dumps(d).encode()).decode()

_warned_decrypt = False

def _dec(s):
    global _warned_decrypt
    if fernet is not None:
        try:
            return json.loads(fernet.decrypt(s.encode()).decode())
        except Exception:
            if isinstance(s, str) and s.startswith("gAAAA") and not _warned_decrypt:
                _warned_decrypt = True
                print("OAuth WARNING: a stored token could not be decrypted (OAUTH_ENCRYPTION_KEY changed or "
                      "the key file was lost) — that user must log in again. Other tokens are unaffected.")
            # fall through to the legacy plain-JSON path below
    try:
        return json.loads(s)
    except Exception:
        return {}

def _load_all():
    f = DATA_DIR / "tokens.json"
    if not f.exists():
        return {}
    try:
        raw = json.loads(f.read_text())
        out = {}
        for k, v in raw.items():
            if k.endswith(":default") or k.endswith(":default_model"):
                out[k] = v
            elif isinstance(v, str):
                out[k] = _dec(v)
            else:
                out[k] = v
        return out
    except Exception:
        return {}

def _save_all(all_tokens):
    f = DATA_DIR / "tokens.json"
    out = {}
    for k, v in all_tokens.items():
        if k.endswith(":default") or k.endswith(":default_model"):
            out[k] = v
        else:
            out[k] = _enc(v) if isinstance(v, dict) else v
    f.write_text(json.dumps(out))
    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            asyncio.create_task(_save_neon(all_tokens))
    except Exception:
        pass

async def _save_neon(all_tokens):
    pool = await _pg()
    if not pool:
        return
    try:
        async with pool.acquire() as c:
            for k, v in all_tokens.items():
                val = v if isinstance(v, str) else _enc(v)
                await c.execute(
                    "INSERT INTO oauth_tokens(key, value) VALUES($1,$2) "
                    "ON CONFLICT(key) DO UPDATE SET value=$2, updated=NOW()",
                    k, val,
                )
    except Exception as e:
        print(f"Neon save failed: {e}")

# Built-in PUBLIC OAuth client ids (the same trick every gateway dashboard uses for "Add Connection" /
# "Sign in with X": the official apps ship their client id in the binary, so the user never puts one in .env).
# CODEX_CLIENT_ID / GITHUB_CLIENT_ID env vars remain as OPTIONAL overrides.
# Codex: ...hrann is the CURRENT Muse/OpenCode client (byte-verified: lowercase 'k' in CkXa —
# the CKXa spelling fails authorize with invalid_authorize_client). The retired ...hrengo client fails authorize with
# invalid_authorize_client — if CODEX_CLIENT_ID still holds it in Railway, ignore it (see _codex_client_id).
CODEX_CLIENT_ID_DEFAULT = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_CLIENT_ID_STALE = "app_EMoamEEZ73f0CkXaXp7hrengo"
CODEX_CLIENT_ID_TYPO = "app_EMoamEEZ73f0CKXaXp7hrann"  # uppercase-K misspelling: dead client, never use
COPILOT_CLIENT_ID_DEFAULT = "Iv1.b507a08c87ec62998a0"        # VS Code GitHub Copilot app (device flow, no secret needed)


# NEW 'Sign in with ChatGPT' dynamic-registration flow (current OpenCode): first sign-in presents
# client_id=dynamic_agent_client; OpenAI returns an issued per-user client_id in the callback.
# NOTE: kept only for same-host/local deployments (bot + browser on one machine/IP, like OpenCode
# itself). From a server (Railway etc.) exchanging these codes fails invalid_grant — the flows
# offered in Telegram are device-code and legacy browser, which exchange server-side by design.
CODEX_DYNAMIC_AUTH_URL = "https://auth.openai.com/api/accounts/authorize"
CODEX_DYNAMIC_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
CODEX_DYNAMIC_CLIENT_ID = "dynamic_agent_client"
CODEX_DYNAMIC_REDIRECT_URI = "http://localhost:1455/auth/callback"  # Codex: loopback ONLY, never the public domain
CODEX_DYNAMIC_RESOURCE = "https://api.openai.com/v1"
CODEX_DYNAMIC_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"


def _codex_client_id():
    env = (os.getenv("CODEX_CLIENT_ID", "") or "").strip()
    if env and env != CODEX_CLIENT_ID_DEFAULT and env.lower() in (
            CODEX_CLIENT_ID_STALE.lower(), CODEX_CLIENT_ID_DEFAULT.lower()):
        # retired ...hrengo client, or the current client with wrong letter casing (CKXa) — both fail authorize
        print("OAuth WARNING: CODEX_CLIENT_ID is stale/wrong-case (fails invalid_authorize_client); "
              f"using the current built-in {CODEX_CLIENT_ID_DEFAULT} instead — delete/fix that env var in Railway.")
        return CODEX_CLIENT_ID_DEFAULT
    return env or CODEX_CLIENT_ID_DEFAULT

PROVIDERS = {
    "codex": {
        "name": "Codex (ChatGPT)",
        "emoji": "🌀",
        "auth_url": "https://auth.openai.com/oauth/authorize",
        "token_url": "https://auth.openai.com/oauth/token",
        "client_id": _codex_client_id(),
        "scope": "openid profile email offline_access",
        "api_base": "https://chatgpt.com/backend-api/codex",
        "models_url": "https://chatgpt.com/backend-api/codex/models",
        "use_pkce": True,
    },
    "github": {
        # GitHub Copilot via DEVICE flow with the built-in client id — no GITHUB_CLIENT_ID/SECRET in .env.
        # (The old custom-OAuth-app + models.github.ai route needed both env vars AND a PAT-shaped token.)
        "name": "GitHub Copilot",
        "emoji": "🐙",
        "auth_url": "https://github.com/login/device",
        "token_url": "https://github.com/login/oauth/access_token",
        "device_url": "https://github.com/login/device/code",
        "client_id": os.getenv("GITHUB_CLIENT_ID", "") or COPILOT_CLIENT_ID_DEFAULT,
        "client_secret": os.getenv("GITHUB_CLIENT_SECRET", ""),   # only used if you override with your OWN OAuth app
        "scope": "read:user",
        "api_base": "https://api.githubcopilot.com",
        "models_url": "https://api.githubcopilot.com/models",
        "use_pkce": False,
        "device_flow": True,
    },
    "kilo": {
        "name": "Kilo Code",
        "emoji": "⚡",
        "auth_url": os.getenv("KILO_AUTH_URL", "https://app.kilocodelabs.com/oauth/authorize"),
        "token_url": os.getenv("KILO_TOKEN_URL", "https://app.kilocodelabs.com/oauth/token"),
        "client_id": os.getenv("KILO_CLIENT_ID", ""),
        "client_secret": os.getenv("KILO_CLIENT_SECRET", ""),
        "scope": "openid profile email offline_access",
        "api_base": os.getenv("KILO_API_BASE", "https://api.kilo.ai/v1"),
        "models_url": os.getenv("KILO_MODELS_URL", "https://api.kilo.ai/v1/models"),
        "use_pkce": True,
    },
    "kiro": {
        "name": "Kiro (AWS)",
        "emoji": "🧠",
        "auth_url": os.getenv("KIRO_AUTH_URL", "https://auth.kiro.dev/oauth/authorize"),
        "token_url": os.getenv("KIRO_TOKEN_URL", "https://auth.kiro.dev/oauth/token"),
        "client_id": os.getenv("KIRO_CLIENT_ID", ""),
        "client_secret": os.getenv("KIRO_CLIENT_SECRET", ""),
        "scope": "openid profile email offline_access",
        "api_base": os.getenv("KIRO_API_BASE", "https://api.kiro.dev/v1"),
        "models_url": os.getenv("KIRO_MODELS_URL", "https://api.kiro.dev/v1/models"),
        "use_pkce": True,
    },
    "hermes": {
        "name": "Hermes",
        "emoji": "🪽",
        "auth_url": os.getenv("HERMES_AUTH_URL", "https://auth.hermes.ai/oauth/authorize"),
        "token_url": os.getenv("HERMES_TOKEN_URL", "https://auth.hermes.ai/oauth/token"),
        "client_id": os.getenv("HERMES_CLIENT_ID", ""),
        "client_secret": os.getenv("HERMES_CLIENT_SECRET", ""),
        "scope": "openid profile email offline_access",
        "api_base": os.getenv("HERMES_API_BASE", "https://api.hermes.ai/v1"),
        "models_url": os.getenv("HERMES_MODELS_URL", "https://api.hermes.ai/v1/models"),
        "use_pkce": True,
    },
    "opencode": {
        "name": "Opencode Console",
        "emoji": "🖥️",
        "auth_url": os.getenv("OPENCODE_AUTH_URL", "https://opencode.ai/oauth/authorize"),
        "token_url": os.getenv("OPENCODE_TOKEN_URL", "https://opencode.ai/oauth/token"),
        "client_id": os.getenv("OPENCODE_CLIENT_ID", ""),
        "client_secret": os.getenv("OPENCODE_CLIENT_SECRET", ""),
        "scope": "openid profile email offline_access",
        "api_base": os.getenv("OPENCODE_API_BASE", "https://opencode.ai/api/v1"),
        "models_url": os.getenv("OPENCODE_MODELS_URL", "https://opencode.ai/api/v1/models"),
        "use_pkce": True,
    },
}

def list_logged_in(user_id):
    all_tokens = _load_all()
    return [p for p in PROVIDERS if f"{user_id}:{p}" in all_tokens]

def get_default_provider(user_id):
    all_tokens = _load_all()
    d = all_tokens.get(f"{user_id}:default")
    if d and f"{user_id}:{d}" in all_tokens:
        return d
    logged = list_logged_in(user_id)
    return logged[0] if logged else None

def logout(user_id, provider):
    all_tokens = _load_all()
    all_tokens.pop(f"{user_id}:{provider}", None)
    if all_tokens.get(f"{user_id}:default") == provider:
        all_tokens.pop(f"{user_id}:default", None)
    _save_all(all_tokens)

def _pkce():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge

def start_login(user_id, provider, redirect_uri):
    cfg = PROVIDERS[provider]
    if cfg.get("device_flow") and not (provider == "github" and cfg.get("client_secret")):
        # Default GitHub = Copilot device flow (built-in client id, no redirect). ONLY when the user
        # configured their OWN GitHub OAuth app (GITHUB_CLIENT_ID + GITHUB_CLIENT_SECRET in .env) does
        # GitHub use the public domain callback below — that registration is theirs, so the domain is
        # correct there. Codex is the opposite: its app is registered ONLY for localhost:1455 (forced
        # just below), and a public-domain redirect is exactly what invalid_authorize_client means.
        raise RuntimeError("This provider uses device login (start_github_device), not a browser redirect")
    if provider == "codex":
        # The Codex client is registered ONLY for the localhost loopback redirect; sending the bot's
        # public domain here is exactly what produces invalid_authorize_client in the browser.
        redirect_uri = "http://localhost:1455/auth/callback"
    state = secrets.token_urlsafe(24)
    verifier = None
    challenge = None
    if cfg.get("use_pkce"):
        verifier, challenge = _pkce()
    pending = {
        "state": state,
        "verifier": verifier,
        "redirect_uri": redirect_uri,
        "created": time.time(),
    }
    (DATA_DIR / f"pending_{user_id}_{provider}.json").write_text(json.dumps(pending))
    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": cfg["scope"],
        "state": state,
    }
    if cfg.get("use_pkce"):
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    if provider == "codex":
        # Exact params Muse/OpenCode send; missing simplified_flow/originator (or a stray
        # `audience`) makes OpenAI reject authorize with invalid_authorize_client.
        params["id_token_add_organizations"] = "true"
        params["codex_cli_simplified_flow"] = "true"
        params["originator"] = "codex_cli_rs"
    if provider == "github":
        params["allow_signup"] = "true"
    return f"{cfg['auth_url']}?{urlencode(params)}", state

def _jwt_claims(token):
    try:
        payload = str(token or "").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode()))
    except Exception:
        return {}


def _account_id_from_tokens(access_token, id_token=""):
    for tok in (id_token, access_token):
        auth = _jwt_claims(tok).get("https://api.openai.com/auth") if tok else None
        if isinstance(auth, dict) and auth.get("chatgpt_account_id"):
            return str(auth["chatgpt_account_id"])
        c = _jwt_claims(tok) if tok else {}
        if isinstance(c, dict) and c.get("chatgpt_account_id"):
            return str(c["chatgpt_account_id"])
    return ""


def _pending_provider(pending_file, fallback):
    """pending_{user_id}_{provider}.json — the PROVIDER comes from the file that actually owns this state,
    not from whoever happens to ask (main.py used to try every provider with every code)."""
    try:
        prov = pending_file.stem.split("_", 2)[2]
        return prov if prov in PROVIDERS else fallback
    except Exception:
        return fallback


async def handle_callback(provider, code, state, user_id_hint=None):
    pending_file = None
    user_id = user_id_hint
    for f in DATA_DIR.glob("pending_*.json"):
        try:
            d = json.loads(f.read_text())
            if d.get("state") == state:
                pending_file = f
                try:
                    user_id = int(f.stem.split("_")[1])
                except Exception:
                    pass
                break
        except Exception:
            continue
    if not pending_file:
        raise RuntimeError("State not found or expired, start login again")
    pending = json.loads(pending_file.read_text())
    provider = _pending_provider(pending_file, provider)
    cfg = PROVIDERS[provider]
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": cfg["client_id"],
        "redirect_uri": pending["redirect_uri"],
    }
    if cfg.get("use_pkce") and pending.get("verifier"):
        data["code_verifier"] = pending["verifier"]
    if cfg.get("client_secret"):
        data["client_secret"] = cfg["client_secret"]
    headers = {"Accept": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(cfg["token_url"], data=data, headers=headers)
        if "application/json" in r.headers.get("content-type", ""):
            d = r.json()
        else:
            parsed = parse_qs(r.text)
            d = {k: v[0] for k, v in parsed.items()}
    if "error" in d:
        raise RuntimeError(f"Token exchange failed: {d}")
    token_data = {
        "provider": provider,
        "access_token": d.get("access_token"),
        "refresh_token": d.get("refresh_token"),
        "token_type": d.get("token_type", "Bearer"),
        "expires_at": time.time() + int(d.get("expires_in", 3600)) if d.get("expires_in") else 0,
        "scope": d.get("scope", ""),
        "id_token": d.get("id_token"),
        "account_id": _account_id_from_tokens(d.get("access_token"), d.get("id_token")),
        "user_id": user_id,
        "updated": time.time(),
    }
    all_tokens = _load_all()
    all_tokens[f"{user_id}:{provider}"] = token_data
    all_tokens[f"{user_id}:default"] = provider
    _save_all(all_tokens)
    pending_file.unlink(missing_ok=True)
    return user_id, provider


async def exchange_code(state, code, client_id=""):
    """Finish a login by (state, code) alone — used by oauth_callback.py and main.py's /oauth/callback.
    Routes to whichever provider actually started this login (pending_* browser flow, codex manual
    flow, or codex dynamic sign-in). Returns (user_id, provider)."""
    for f in DATA_DIR.glob("codex_dynamic_*.json"):
        try:
            if json.loads(f.read_text()).get("state") == state:
                user_id = int(f.stem.split("_")[2])
                pasted = f"{CODEX_DYNAMIC_REDIRECT_URI}?code={code}&state={state}&client_id={client_id}"
                await exchange_codex_dynamic(user_id, pasted)
                return user_id, "codex"
        except Exception:
            continue
    for f in DATA_DIR.glob("pending_*.json"):
        try:
            if json.loads(f.read_text()).get("state") == state:
                return await handle_callback(_pending_provider(f, ""), code, state)
        except Exception:
            continue
    for f in DATA_DIR.glob("codex_*.json"):
        try:
            if json.loads(f.read_text()).get("state") == state:
                user_id = int(f.stem.split("_")[1])
                await exchange_codex_manual(user_id, code)
                return user_id, "codex"
        except Exception:
            continue
    raise RuntimeError("State not found or expired, start login again")

async def _exchange_copilot_token(github_token):
    """GitHub OAuth token -> short-lived Copilot token (the one api.githubcopilot.com accepts)."""
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get("https://api.github.com/copilot_internal/v2/token", headers={
            "Authorization": f"token {github_token}", "Accept": "application/json",
            "Editor-Version": "vscode/1.0.0", "Copilot-Integration-Id": "vscode-chat",
            "X-GitHub-Api-Version": "2025-04-01",
        })
        try:
            d = r.json()
        except Exception:
            return None
    return d if isinstance(d, dict) and d.get("token") else None


async def refresh_token(user_id, provider):
    all_tokens = _load_all()
    tok = all_tokens.get(f"{user_id}:{provider}")
    if not tok:
        return None
    if tok.get("flow") == "dynamic" and tok.get("refresh_token") and tok.get("client_id"):
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(CODEX_DYNAMIC_TOKEN_URL, data={
                "grant_type": "refresh_token", "client_id": tok["client_id"],
                "refresh_token": tok["refresh_token"], "resource": CODEX_DYNAMIC_RESOURCE,
            }, headers={"Accept": "application/json", "User-Agent": "codex_cli_rs/0.0.0 (Linux; x86_64)",
                        "originator": "codex_cli_rs"})
            try:
                d = r.json()
            except Exception:
                return None
        if not d.get("access_token"):
            return None
        tok["access_token"] = d["access_token"]
        tok["refresh_token"] = d.get("refresh_token", tok["refresh_token"])
        tok["id_token"] = d.get("id_token", tok.get("id_token"))
        tok["account_id"] = _account_id_from_tokens(d["access_token"], d.get("id_token") or "") or tok.get("account_id", "")
        tok["expires_at"] = time.time() + int(d.get("expires_in", 3600))
        tok["updated"] = time.time()
        all_tokens[f"{user_id}:{provider}"] = tok
        _save_all(all_tokens)
        return tok
    if provider == "github" and tok.get("github_token"):
        # Copilot tokens last ~30 min; mint a fresh one from the long-lived GitHub token.
        fresh = await _exchange_copilot_token(tok["github_token"])
        if not fresh:
            return None
        tok["access_token"] = fresh["token"]
        tok["expires_at"] = float(fresh.get("expires_at") or time.time() + 1800)
        tok["updated"] = time.time()
        all_tokens[f"{user_id}:{provider}"] = tok
        _save_all(all_tokens)
        return tok
    if not tok.get("refresh_token"):
        return None
    cfg = PROVIDERS[provider]
    data = {
        "grant_type": "refresh_token",
        "refresh_token": tok["refresh_token"],
        "client_id": cfg["client_id"],
    }
    if cfg.get("client_secret"):
        data["client_secret"] = cfg["client_secret"]
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(cfg["token_url"], data=data, headers={"Accept": "application/json",
                        "User-Agent": "codex_cli_rs/0.0.0 (Linux; x86_64)", "originator": "codex_cli_rs"})
        try:
            d = r.json()
        except Exception:
            return None
    if "access_token" not in d:
        return None
    tok["access_token"] = d["access_token"]
    tok["refresh_token"] = d.get("refresh_token", tok["refresh_token"])
    tok["expires_at"] = time.time() + int(d.get("expires_in", 3600))
    tok["updated"] = time.time()
    all_tokens[f"{user_id}:{provider}"] = tok
    _save_all(all_tokens)
    return tok

async def get_valid_token(user_id, provider=None):
    provider = provider or get_default_provider(user_id)
    if not provider:
        return None
    all_tokens = _load_all()
    tok = all_tokens.get(f"{user_id}:{provider}")
    if not tok:
        return None
    if tok.get("expires_at") and tok["expires_at"] < time.time() + 60:
        refreshed = await refresh_token(user_id, provider)
        if refreshed:
            return refreshed
    return tok

async def list_models_for_provider(user_id, provider):
    tok = await get_valid_token(user_id, provider)
    if not tok:
        return []
    cfg = PROVIDERS[provider]
    headers = {"Authorization": f"Bearer {tok['access_token']}", "Accept": "application/json"}
    models_url = CODEX_DYNAMIC_RESOURCE + "/models" if tok.get("flow") == "dynamic" else cfg["models_url"]
    if provider == "codex" and tok.get("flow") != "dynamic":
        # The Codex backend wants the account header (and answers models only with a client version).
        if tok.get("account_id"):
            headers["ChatGPT-Account-Id"] = tok["account_id"]
        headers["originator"] = "codex_cli_rs"
    async with httpx.AsyncClient(timeout=30) as c:
        try:
            r = await c.get(models_url, headers=headers)
            if r.status_code >= 400 and tok.get("flow") != "dynamic":
                r = await c.get(f"{cfg['api_base']}/models", headers=headers)
            d = r.json()
            models = []
            if isinstance(d, dict):
                data = d.get("data") or d.get("models") or []
                for m in data:
                    if isinstance(m, dict):
                        models.append(m.get("id") or m.get("name") or str(m))
                    else:
                        models.append(str(m))
            elif isinstance(d, list):
                for m in d:
                    models.append(m.get("id") if isinstance(m, dict) else str(m))
            if models:
                return models[:50]
            return ["default (connected)"]
        except Exception as e:
            print(f"list models {provider} failed: {e}")
            return ["default (connected)"]

async def start_codex_manual(user_id):
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)
    (DATA_DIR / f"codex_{user_id}.json").write_text(json.dumps({
        "verifier": verifier,
        "state": state,
        "created": time.time(),
    }))
    params = {
        "client_id": PROVIDERS["codex"]["client_id"],
        "response_type": "code",
        "redirect_uri": "http://localhost:1455/auth/callback",
        "scope": PROVIDERS["codex"]["scope"],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "originator": "codex_cli_rs",
    }
    return f"{PROVIDERS['codex']['auth_url']}?{urlencode(params)}"

def _codex_device_headers():
    # Muse's default auth client sends this UA + originator header on deviceauth calls.
    return {"Content-Type": "application/json", "User-Agent": "codex_cli_rs/0.0.0 (Linux; x86_64)",
            "originator": "codex_cli_rs"}


async def _exchange_code_for_tokens(user_id, code, verifier, redirect_uri, client_id=None,
                                    token_url=None, extra_fields=None, save_extra=None):
    """Shared token exchange for the browser (paste), device, and dynamic sign-in flows."""
    data = {
        "grant_type": "authorization_code",
        "code": code.strip(),
        "client_id": client_id or PROVIDERS["codex"]["client_id"],
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    if extra_fields:
        data.update(extra_fields)
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            token_url or PROVIDERS["codex"]["token_url"],
            data=data,
            # Muse/OpenCode send a structured product UA (+ originator); the default
            # python-httpx UA gets the exchange rejected as invalid_grant by the accounts endpoint.
            headers={"Accept": "application/json", "User-Agent": "codex_cli_rs/0.0.0 (Linux; x86_64)",
                     "originator": "codex_cli_rs"},
        )
        try:
            d = r.json()
        except Exception:
            raise RuntimeError(f"Codex exchange failed: HTTP {r.status_code} {r.text[:200]}")
        if "error" in d:
            print(f"Codex token exchange rejected: HTTP {r.status_code} error={d.get('error')} "
                  f"url={token_url or PROVIDERS['codex']['token_url']}")
            hint = ""
            if d.get("error") == "invalid_grant" and (token_url or "") == CODEX_DYNAMIC_TOKEN_URL:
                # Dynamic 'Sign in with ChatGPT' codes are bound to the host/browser session that
                # authorized them (OpenCode-local token sharing): a server bot pasting them in from
                # another IP/host always gets invalid_grant. Say so instead of leaving a raw dict.
                hint = (" — this was a dynamic 'Sign in with ChatGPT' code, which can only be redeemed "
                        "by the same machine that authorized it, not by this server bot. Start again via "
                        "/login -> Codex -> 'Device code' or 'Browser login (legacy)', and paste/send "
                        "that new callback/code instead.")
            raise RuntimeError(f"Codex exchange failed: {d}{hint}")
    token_data = {
        "provider": "codex",
        "access_token": d.get("access_token"),
        "refresh_token": d.get("refresh_token"),
        "token_type": d.get("token_type", "Bearer"),
        "expires_at": time.time() + int(d.get("expires_in", 3600)),
        "scope": d.get("scope", ""),
        "id_token": d.get("id_token"),
        "account_id": _account_id_from_tokens(d.get("access_token"), d.get("id_token")),
        "user_id": user_id,
        "updated": time.time(),
    }
    if save_extra:
        token_data.update(save_extra)
    all_tokens = _load_all()
    all_tokens[f"{user_id}:codex"] = token_data
    all_tokens[f"{user_id}:default"] = "codex"
    _save_all(all_tokens)
    return token_data


async def exchange_codex_manual(user_id, code):
    f = DATA_DIR / f"codex_{user_id}.json"
    if not f.exists():
        raise RuntimeError("No Codex login started, tap Codex in /login first")
    saved = json.loads(f.read_text())
    token_data = await _exchange_code_for_tokens(
        user_id, code, saved["verifier"], "http://localhost:1455/auth/callback")
    f.unlink(missing_ok=True)
    return token_data


def _dynamic_pending_file(user_id):
    return DATA_DIR / f"codex_dynamic_{user_id}.json"


async def start_codex_dynamic(user_id):
    """NEW 'Sign in with ChatGPT' flow: authorize with client_id=dynamic_agent_client; OpenAI registers
    a user-owned client and returns its issued id in the callback (which the user pastes back)."""
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    _dynamic_pending_file(user_id).write_text(json.dumps({
        "verifier": verifier, "state": state, "nonce": secrets.token_urlsafe(24),
        "host_id": f"urn:uuid:{uuid.uuid4()}", "created": time.time(),
    }))
    params = {
        "client_id": CODEX_DYNAMIC_CLIENT_ID, "agent_name_hint": "J-Rock",
        "ext_agent_host_id": json.loads(_dynamic_pending_file(user_id).read_text())["host_id"],
        "response_type": "code", "redirect_uri": CODEX_DYNAMIC_REDIRECT_URI,
        "scope": CODEX_DYNAMIC_SCOPE, "resource": CODEX_DYNAMIC_RESOURCE,
        "state": state, "nonce": json.loads(_dynamic_pending_file(user_id).read_text())["nonce"],
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    return f"{CODEX_DYNAMIC_AUTH_URL}?{urlencode(params)}"


async def exchange_codex_dynamic(user_id, pasted):
    """Finish dynamic sign-in from a pasted callback URL (preferred) or bare code (needs client_id in URL)."""
    f = _dynamic_pending_file(user_id)
    if not f.exists():
        raise RuntimeError("No ChatGPT sign-in started, tap Codex in /login first")
    saved = json.loads(f.read_text())
    text = (pasted or "").strip()
    code, issued = "", ""
    if "code=" in text:
        q = parse_qs(urlparse(text).query)
        if q.get("error"):
            raise RuntimeError(f"Sign-in failed: {(q.get('error_description') or q['error'])[0]}")
        code = (q.get("code") or [""])[0]
        issued = (q.get("client_id") or [""])[0]
        if q.get("state") and saved.get("state") and q["state"][0] != saved["state"]:
            raise RuntimeError("State mismatch — paste the redirect URL from THIS sign-in attempt (start again with /login -> Codex).")
    else:
        code = text.split()[0] if text.split() else ""
    if not code:
        raise RuntimeError("Paste the FULL redirect URL from the address bar (it contains code + client_id).")
    if not issued:
        raise RuntimeError("This callback has no client_id — paste the FULL redirect URL, not just the code.")
    token_data = await _exchange_code_for_tokens(
        user_id, code, saved["verifier"], CODEX_DYNAMIC_REDIRECT_URI,
        client_id=issued, token_url=CODEX_DYNAMIC_TOKEN_URL,
        extra_fields={"resource": CODEX_DYNAMIC_RESOURCE},
        save_extra={"flow": "dynamic", "client_id": issued})
    f.unlink(missing_ok=True)
    return token_data


async def exchange_codex_paste(user_id, pasted):
    """Dispatch a pasted Codex callback by its SHAPE, not by which pending file happens to exist:
    dynamic callbacks carry client_id=oaiapp_...; legacy callbacks don't. (A stale dynamic pending
    must never hijack a legacy paste — that burns both codes with invalid_grant.)"""
    text = (pasted or "").strip()
    has_client_id = "client_id=" in text
    dynamic_pending = _dynamic_pending_file(user_id).exists()
    manual_pending = (DATA_DIR / f"codex_{user_id}.json").exists()
    if has_client_id and dynamic_pending:
        return await exchange_codex_dynamic(user_id, text)
    if manual_pending:
        if "code=" in text:
            q = parse_qs(urlparse(text).query)
            if q.get("code"):
                text = q["code"][0]
        return await exchange_codex_manual(user_id, text)
    if dynamic_pending:
        return await exchange_codex_dynamic(user_id, text)
    if "code=" in text:
        q = parse_qs(urlparse(text).query)
        if q.get("code"):
            text = q["code"][0]
    return await exchange_codex_manual(user_id, text)


def _device_interval(raw) -> float:
    try:
        return max(1.0, float(str(raw or 5)))
    except (TypeError, ValueError):
        return 5.0


async def start_codex_device(user_id):
    """Codex DEVICE flow (same as Muse --device-auth / OpenCode headless): no redirect_uri at all,
    so OpenAI's invalid_authorize_client cannot happen. Returns (verification_url, user_code)."""
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post("https://auth.openai.com/api/accounts/deviceauth/usercode",
                         json={"client_id": PROVIDERS["codex"]["client_id"]},
                         headers=_codex_device_headers())
    try:
        d = r.json()
    except Exception:
        d = {}
    if r.status_code != 200 or not isinstance(d, dict) or not d.get("device_auth_id"):
        raise RuntimeError(f"Codex device login could not start (HTTP {r.status_code}): {str(d or r.text)[:220]}")
    (DATA_DIR / f"codex_device_{user_id}.json").write_text(json.dumps({
        "device_auth_id": d["device_auth_id"], "user_code": d.get("user_code") or d.get("usercode", ""),
        "interval": _device_interval(d.get("interval")), "created": time.time(),
    }))
    return "https://auth.openai.com/codex/device", (d.get("user_code") or d.get("usercode", ""))


async def poll_codex_device(user_id):
    """One poll attempt: {'pending': True} while waiting, token_data when approved, raises when expired/denied."""
    f = DATA_DIR / f"codex_device_{user_id}.json"
    if not f.exists():
        raise RuntimeError("No Codex device login started — tap Codex in /login first")
    saved = json.loads(f.read_text())
    if saved.get("created") and time.time() - float(saved["created"]) > 900:
        f.unlink(missing_ok=True)
        raise RuntimeError("Codex device code expired (15 min) — tap Codex in /login again")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post("https://auth.openai.com/api/accounts/deviceauth/token",
                         json={"device_auth_id": saved["device_auth_id"], "user_code": saved.get("user_code", "")},
                         headers=_codex_device_headers())
    if r.status_code in (403, 404):
        return {"pending": True, "interval": _device_interval(saved.get("interval"))}
    if r.status_code != 200:
        raise RuntimeError(f"Codex device login failed (HTTP {r.status_code}): {r.text[:200]}")
    try:
        d = r.json()
    except Exception:
        d = {}
    if not isinstance(d, dict) or not d.get("authorization_code") or not d.get("code_verifier"):
        raise RuntimeError(f"Codex device login returned no code: {str(d)[:220]}")
    token_data = await _exchange_code_for_tokens(
        user_id, d["authorization_code"], d["code_verifier"], "https://auth.openai.com/deviceauth/callback")
    f.unlink(missing_ok=True)
    return token_data


# ---------------------------------------------------------------- GitHub Copilot device flow (built-in client id)
async def start_github_device(user_id):
    """Start Copilot login: returns (verification_uri, user_code). No client id/secret in .env needed."""
    cfg = PROVIDERS["github"]
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(cfg["device_url"], data={"client_id": cfg["client_id"], "scope": cfg["scope"]},
                         headers={"Accept": "application/json"})
        try:
            d = r.json()
        except Exception:
            d = {k: v[0] for k, v in parse_qs(r.text).items()}
    if not isinstance(d, dict) or not d.get("device_code"):
        raise RuntimeError(f"GitHub device login could not start: {d}")
    (DATA_DIR / f"github_{user_id}.json").write_text(json.dumps({
        "device_code": d["device_code"], "user_code": d.get("user_code", ""),
        "interval": float(d.get("interval") or 5), "created": time.time(),
        "expires_at": time.time() + float(d.get("expires_in") or 900),
    }))
    return d.get("verification_uri") or "https://github.com/login/device", d.get("user_code", "")


async def poll_github_device(user_id):
    """One poll attempt. Returns token_data when approved, {'pending': True} while waiting,
    and raises with a human message when expired/denied."""
    f = DATA_DIR / f"github_{user_id}.json"
    if not f.exists():
        raise RuntimeError("No GitHub Copilot login started — tap GitHub in /login first")
    saved = json.loads(f.read_text())
    if saved.get("expires_at") and saved["expires_at"] < time.time():
        f.unlink(missing_ok=True)
        raise RuntimeError("GitHub code expired — tap GitHub in /login again for a new one")
    cfg = PROVIDERS["github"]
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(cfg["token_url"], data={
            "client_id": cfg["client_id"], "device_code": saved["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        }, headers={"Accept": "application/json"})
        try:
            d = r.json()
        except Exception:
            d = {k: v[0] for k, v in parse_qs(r.text).items()}
    if not isinstance(d, dict) or not d.get("access_token"):
        err = str((d or {}).get("error") or "")
        if err in ("authorization_pending", "slow_down"):
            return {"pending": True, "interval": float(saved.get("interval") or 5)}
        if err in ("expired_token", "access_denied"):
            f.unlink(missing_ok=True)
            raise RuntimeError("GitHub login expired or was denied — tap GitHub in /login again")
        raise RuntimeError(f"GitHub device login failed: {d}")
    github_token = d["access_token"]
    copilot = await _exchange_copilot_token(github_token)
    if not copilot:
        raise RuntimeError("GitHub approved, but the Copilot token exchange failed (is Copilot enabled on this account?)")
    token_data = {
        "provider": "github",
        "access_token": copilot["token"],            # what api.githubcopilot.com actually accepts
        "github_token": github_token,                # long-lived; re-exchanged on expiry (refresh_token)
        "refresh_token": None,
        "token_type": "Bearer",
        "expires_at": float(copilot.get("expires_at") or time.time() + 1800),
        "scope": d.get("scope", ""),
        "id_token": None,
        "user_id": user_id,
        "updated": time.time(),
    }
    all_tokens = _load_all()
    all_tokens[f"{user_id}:github"] = token_data
    all_tokens[f"{user_id}:default"] = "github"
    _save_all(all_tokens)
    f.unlink(missing_ok=True)
    return token_data
