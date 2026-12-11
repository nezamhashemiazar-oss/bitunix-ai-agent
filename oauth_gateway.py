from __future__ import annotations
import os
import json
import time
import secrets
import hashlib
import base64
import asyncio
from pathlib import Path
from urllib.parse import urlencode, parse_qs
import httpx
from cryptography.fernet import Fernet

DATA_DIR = Path(os.getenv("DATA_DIR", "oauth_data"))
DATA_DIR.mkdir(exist_ok=True)

FERNET_KEY = os.getenv("OAUTH_ENCRYPTION_KEY", "")
if FERNET_KEY:
    try:
        fernet = Fernet(FERNET_KEY.encode())
    except Exception:
        fernet = Fernet(Fernet.generate_key())
else:
    fernet = Fernet(Fernet.generate_key())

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
    return fernet.encrypt(json.dumps(d).encode()).decode()

def _dec(s):
    try:
        return json.loads(fernet.decrypt(s.encode()).decode())
    except Exception:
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
        loop = asyncio.get_event_loop()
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

PROVIDERS = {
    "codex": {
        "name": "Codex (ChatGPT)",
        "emoji": "🌀",
        "auth_url": "https://auth.openai.com/oauth/authorize",
        "token_url": "https://auth.openai.com/oauth/token",
        "client_id": os.getenv("CODEX_CLIENT_ID", "app_EMoamEEZ73f0CKXaXp7hrann"),
        "scope": "openid profile email offline_access",
        "audience": "https://api.openai.com/v1",
        "api_base": "https://chatgpt.com/backend-api/codex",
        "models_url": "https://chatgpt.com/backend-api/codex/models",
        "use_pkce": True,
    },
    "github": {
        "name": "GitHub",
        "emoji": "🐙",
        "auth_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "client_id": os.getenv("GITHUB_CLIENT_ID", ""),
        "client_secret": os.getenv("GITHUB_CLIENT_SECRET", ""),
        "scope": "read:user user:email repo",
        "api_base": "https://models.github.ai/inference",
        "models_url": "https://models.github.ai/catalog/models",
        "use_pkce": False,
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
        params["audience"] = cfg["audience"]
        params["id_token_add_organizations"] = "true"
    if provider == "github":
        params["allow_signup"] = "true"
    return f"{cfg['auth_url']}?{urlencode(params)}", state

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
        "user_id": user_id,
        "updated": time.time(),
    }
    all_tokens = _load_all()
    all_tokens[f"{user_id}:{provider}"] = token_data
    all_tokens[f"{user_id}:default"] = provider
    _save_all(all_tokens)
    pending_file.unlink(missing_ok=True)
    return user_id, provider

async def refresh_token(user_id, provider):
    all_tokens = _load_all()
    tok = all_tokens.get(f"{user_id}:{provider}")
    if not tok or not tok.get("refresh_token"):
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
        r = await c.post(cfg["token_url"], data=data, headers={"Accept": "application/json"})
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
    async with httpx.AsyncClient(timeout=30) as c:
        try:
            r = await c.get(cfg["models_url"], headers=headers)
            if r.status_code >= 400:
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
        "audience": PROVIDERS["codex"]["audience"],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "id_token_add_organizations": "true",
    }
    return f"{PROVIDERS['codex']['auth_url']}?{urlencode(params)}"

async def exchange_codex_manual(user_id, code):
    f = DATA_DIR / f"codex_{user_id}.json"
    if not f.exists():
        raise RuntimeError("No Codex login started, tap Codex in /login first")
    saved = json.loads(f.read_text())
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            PROVIDERS["codex"]["token_url"],
            data={
                "grant_type": "authorization_code",
                "code": code.strip(),
                "client_id": PROVIDERS["codex"]["client_id"],
                "redirect_uri": "http://localhost:1455/auth/callback",
                "code_verifier": saved["verifier"],
            },
            headers={"Accept": "application/json"},
        )
        d = r.json()
        if "error" in d:
            raise RuntimeError(f"Codex exchange failed: {d}")
    token_data = {
        "provider": "codex",
        "access_token": d.get("access_token"),
        "refresh_token": d.get("refresh_token"),
        "token_type": d.get("token_type", "Bearer"),
        "expires_at": time.time() + int(d.get("expires_in", 3600)),
        "scope": d.get("scope", ""),
        "id_token": d.get("id_token"),
        "user_id": user_id,
        "updated": time.time(),
    }
    all_tokens = _load_all()
    all_tokens[f"{user_id}:codex"] = token_data
    all_tokens[f"{user_id}:default"] = "codex"
    _save_all(all_tokens)
    f.unlink(missing_ok=True)
    return token_data
