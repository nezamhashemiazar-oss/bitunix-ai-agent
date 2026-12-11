from __future__ import annotations
import os, json, time, secrets, hashlib, base64, asyncio
from pathlib import Path
from urllib.parse import urlencode, urlparse, parse_qs
import httpx
from cryptography.fernet import Fernet

DATA_DIR = Path(os.getenv("DATA_DIR", "oauth_data"))
DATA_DIR.mkdir(exist_ok=True)

# Encryption
FERNET_KEY = os.getenv("OAUTH_ENCRYPTION_KEY", "")
if FERNET_KEY:
    try:
        fernet = Fernet(FERNET_KEY.encode() if isinstance(FERNET_KEY, str) else FERNET_KEY)
    except Exception:
        fernet = Fernet(Fernet.generate_key())
else:
    fernet = Fernet(Fernet.generate_key())

# Neon - optional, falls back to file
DATABASE_URL = os.getenv("DATABASE_URL", "")
_pg_pool = None

async def _pg():
    global _pg_pool
    if _pg_pool is None and DATABASE_URL:
        try:
            import asyncpg
            _pg_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)
            async with _pg_pool.acquire() as c:
                await c.execute("""
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated TIMESTAMPTZ DEFAULT NOW()
                )""")
        except Exception as e:
            print(f"Neon failed, using file: {e}")
            _pg_pool = False
    return _pg_pool if _pg_pool else None

def _enc(d: dict) -> str:
    return fernet.encrypt(json.dumps(d).encode()).decode()

def _dec(s: str) -> dict:
    try:
        return json.loads(fernet.decrypt(s.encode()).decode())
    except Exception:
        try:
            return json.loads(s)
        except Exception:
            return {}

def _load_all_file() -> dict:
    f = DATA_DIR / "tokens.json"
    if not f.exists():
        return {}
    try:
        raw = json.loads(f.read_text())
        out = {}
        for k, v in raw.items():
            if isinstance(v, str):
                out[k] = _dec(v)
            else:
                out[k] = v
        return out
    except Exception:
        return {}

def _save_all_file(all_tokens: dict):
    f = DATA_DIR / "tokens.json"
    enc = {k: _enc(v) if isinstance(v, dict) else v for k, v in all_tokens.items()}
    # default / default_model are strings, keep as-is
    out = {}
    for k, v in all_tokens.items():
        if k.endswith(":default") or k.endswith(":default_model"):
            out[k] = v
        else:
            out[k] = _enc(v) if isinstance(v, dict) else v
    f.write_text(json.dumps(out))

# Sync wrappers for telegram handlers (file-based, Neon sync via async in main if needed)
def _load_all() -> dict:
    return _load_all_file()

def _save_all(all_tokens: dict):
    _save_all_file(all_tokens)
    # Also try Neon async in background if available
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.create_task(_save_neon(all_tokens))
    except Exception:
        pass

async def _save_neon(all_tokens: dict):
    pool = await _pg()
    if not pool:
        return
    try:
        async with pool.acquire() as c:
            for k, v in all_tokens.items():
                val = v if isinstance(v, str) else _enc(v)
                await c.execute("INSERT INTO oauth_tokens(key, value) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=$2, updated=NOW()", k, val)
    except Exception as e:
        print(f"Neon save failed: {e}")

async def _load_neon() -> dict:
    pool = await _pg()
    if not pool:
        return {}
    try:
        async with pool.acquire() as c:
            rows = await c.execute("SELECT key, value FROM oauth_tokens")
            # asyncpg fetch
            rows = await c.fetch("SELECT key, value FROM oauth_tokens")
            out = {}
            for r in rows:
                k, v = r["key"], r["value"]
                if k.endswith(":default") or k.endswith(":default_model"):
                    out[k] = v
                else:
                    out[k] = _dec(v)
            return out
    except Exception:
        return {}

# Providers - OAuth ONLY, no OpenRouter
PROVIDERS = {
    "codex": {"name": "Codex (ChatGPT)", "emoji": "🌀", "auth_url": "https://auth.openai.com/oauth/authorize", "token_url": "https://auth.openai.com/oauth/token", "client_id": os.getenv("CODEX_CLIENT_ID", "app_EMoamEEZ73f0CKXaXp7hrann"), "scope": "openid profile email offline_access", "audience": "https://api.openai.com/v1", "api_base": "https://chatgpt.com/backend-api/codex", "models_url": "https://chatgpt.com/backend-api/codex/models", "use_pkce": True},
    "github": {"name": "GitHub", "emoji": "🐙",
