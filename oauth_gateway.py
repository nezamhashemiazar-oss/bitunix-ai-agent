"""OAuth Gateway - Neon (Postgres) + Custom Domain. Pure-Python only, no cryptography."""
from __future__ import annotations
import base64, hashlib, hmac, json, os, secrets, time, urllib.parse
from pathlib import Path
from urllib.parse import urlparse
import httpx

DATABASE_URL = os.getenv("DATABASE_URL", "")
DATA_DIR = Path(os.getenv("OAUTH_DATA_DIR", "data/oauth"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
TOKENS_FILE = DATA_DIR / "tokens.enc.json"
USE_DB = bool(DATABASE_URL)

def _get_key() -> bytes:
    key = os.getenv("OAUTH_ENCRYPTION_KEY")
    if not key:
        key_file = DATA_DIR / ".key"
        if key_file.exists():
            key = key_file.read_text().strip()
        else:
            key = secrets.token_urlsafe(32)
            key_file.write_text(key)
            print(f"[OAuth] Generated key, saved to {key_file} - BACK IT UP")
    return hashlib.pbkdf2_hmac("sha256", key.encode(), b"bitunix-oauth-v1", 100_000, dklen=32)

def _xor_stream(data: bytes, key: bytes, nonce: bytes) -> bytes:
    out = bytearray(); counter = 0
    while len(out) < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        out.extend(block); counter += 1
    return bytes(b ^ out[i] for i, b in enumerate(data))

def _encrypt(plain: str) -> str:
    key = _get_key(); nonce = secrets.token_bytes(16)
    cipher = _xor_stream(plain.encode(), key, nonce)
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + tag + cipher).decode()

def _decrypt(token: str) -> str:
    if not token: return ""
    key = _get_key(); raw = base64.urlsafe_b64decode(token.encode())
    nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
    if not hmac.compare_digest(tag, hmac.new(key, nonce + cipher, hashlib.sha256).digest()):
        raise ValueError("Wrong OAUTH_ENCRYPTION_KEY")
    return _xor_stream(cipher, key, nonce).decode()

def _db_conn():
    import pg8000
    u = urlparse(DATABASE_URL)
    return pg8000.connect(host=u.hostname, port=u.port or 5432, user=u.username, password=u.password, database=u.path.lstrip("/"), ssl_context=True)

def _db_init():
    if not USE_DB: return
    try:
        conn = _db_conn(); cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS oauth_tokens (user_id BIGINT NOT NULL, provider TEXT NOT NULL, access_token TEXT, refresh_token TEXT, token_type TEXT DEFAULT 'Bearer', expires_at DOUBLE PRECISION, scope TEXT, id_token TEXT, updated DOUBLE PRECISION, PRIMARY KEY (user_id, provider))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS oauth_meta (user_id BIGINT NOT NULL, key TEXT NOT NULL, value TEXT, PRIMARY KEY (user_id, key))""")
        conn.commit(); conn.close()
    except Exception as e:
        print(f"[OAuth] DB init failed: {e}")
_db_init()

def _load_all() -> dict:
    if USE_DB:
        try:
            conn = _db_conn(); cur = conn.cursor()
            cur.execute("SELECT user_id, provider, access_token, refresh_token, token_type, expires_at, scope, id_token, updated FROM oauth_tokens")
            out = {}
            for uid, prov, at, rt, tt, exp, sc, idt, upd in cur.fetchall():
                out[f"{uid}:{prov}"] = {"provider": prov, "access_token": _decrypt(at) if at else "", "refresh_token": _decrypt(rt) if rt else "", "token_type": tt, "expires_at": exp or 0, "scope": sc or "", "id_token": idt, "user_id": uid, "updated": upd or 0}
            cur.execute("SELECT user_id, key, value FROM oauth_meta")
            for uid, k, v in cur.fetchall():
                out[f"{uid}:{k}"] = v
            conn.close(); return out
        except Exception as e:
            print(f"[OAuth] DB load failed: {e}"); return {}
    if not TOKENS_FILE.exists(): return {}
    try:
        return json.loads(_decrypt(TOKENS_FILE.read_text().strip()))
    except Exception:
        return {}

def _save_all(data: dict):
    if USE_DB:
        try:
            conn = _db_conn(); cur = conn.cursor()
            for k, v in data.items():
                if ":" not in k: continue
                uid_str, rest = k.split(":", 1); uid = int(uid_str)
                if rest == "default":
                    cur.execute("INSERT INTO oauth_meta (user_id, key, value) VALUES (%s,'default',%s) ON CONFLICT (user_id,key) DO UPDATE SET value=EXCLUDED.value", (uid, v))
                elif rest == "default_model":
                    cur.execute("INSERT INTO oauth_meta (user_id, key, value) VALUES (%s,'default_model',%s) ON CONFLICT (user_id,key) DO UPDATE SET value=EXCLUDED.value", (uid, v))
                elif isinstance(v, dict) and "access_token" in v:
                    cur.execute("""INSERT INTO oauth_tokens (user_id, provider, access_token, refresh_token, token_type, expires_at, scope, id_token, updated) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (user_id, provider) DO UPDATE SET access_token=EXCLUDED.access_token, refresh_token=EXCLUDED.refresh_token, token_type=EXCLUDED.token_type, expires_at=EXCLUDED.expires_at, scope=EXCLUDED.scope, id_token=EXCLUDED.id_token, updated=EXCLUDED.updated""", (uid, v["provider"], _encrypt(v.get("access_token") or ""), _encrypt(v.get("refresh_token") or ""), v.get("token_type","Bearer"), v.get("expires_at",0), v.get("scope",""), v.get("id_token"), v.get("updated", time.time())))
            conn.commit(); conn.close()
        except Exception as e:
            print(f"[OAuth] DB save failed: {e}")
        return
    TOKENS_FILE.write_text(_encrypt(json.dumps(data)))

PROVIDERS = {
    "codex": {"name": "Codex (ChatGPT)", "emoji": "🌀", "auth_url": "https://auth.openai.com/oauth/authorize", "token_url": "https://auth.openai.com/oauth/token", "client_id": os.getenv("CODEX_CLIENT_ID", "app_EMoamEEZ73f0CKXaXp7hrann"), "scope": "openid profile email offline_access", "audience": "https://api.openai.com/v1", "api_base": "https://chatgpt.com/backend-api/codex", "models_url": "https://chatgpt.com/backend-api/codex/models", "use_pkce": True},
    "github": {"name": "GitHub", "emoji": "🐙", "auth_url": "https://github.com/login/oauth/authorize", "token_url": "https://github.com/login/oauth/access_token", "client_id": os.getenv("GITHUB_CLIENT_ID", ""), "client_secret": os.getenv("GITHUB_CLIENT_SECRET", ""), "scope": "read:user user:email repo", "api_base": "https://models.github.ai/inference", "models_url": "https://models.github.ai/catalog/models", "use_pkce": False},
    "kilo": {"name": "Kilo Code", "emoji": "⚡", "auth_url": os.getenv("KILO_AUTH_URL", "https://app.kilocodelabs.com/oauth/authorize"), "token_url": os.getenv("KILO_TOKEN_URL", "https://app.kilocodelabs.com/oauth/token"), "client_id": os.getenv("KILO_CLIENT_ID", ""), "client_secret": os.getenv("KILO_CLIENT_SECRET", ""), "scope": "openid profile email offline_access", "api_base": os.getenv("KILO_API_BASE", "https://api.kilo.ai/v1"), "models_url": os.getenv("KILO_MODELS_URL", "https://api.kilo.ai/v1/models"), "use_pkce": True},
    "kiro": {"name": "Kiro (AWS)", "emoji": "🧠", "auth_url": os.getenv("KIRO_AUTH_URL", "https://auth.kiro.dev/oauth/authorize"), "token_url": os.getenv("KIRO_TOKEN_URL", "https://auth.kiro.dev/oauth/token"), "client_id": os.getenv("KIRO_CLIENT_ID", ""), "client_secret": os.getenv("KIRO_CLIENT_SECRET", ""), "scope": "openid profile email offline_access", "api_base": os.getenv("KIRO_API_BASE", "https://api.kiro.dev/v1"), "models_url": os.getenv("KIRO_MODELS_URL", "https://api.kiro.dev/v1/models"), "use_pkce": True},
    "hermes": {"name": "Hermes", "emoji": "🪽", "auth_url": os.getenv("HERMES_AUTH_URL", "https://auth.hermes.ai/oauth/authorize"), "token_url": os.getenv("HERMES_TOKEN_URL", "https://auth.hermes.ai/oauth/token"), "client_id": os.getenv("HERMES_CLIENT_ID", ""), "client_secret": os.getenv("HERMES_CLIENT_SECRET", ""), "scope": "openid profile email offline_access", "api_base": os.getenv("HERMES_API_BASE", "https://api.hermes.ai/v1"), "models_url": os.getenv("HERMES_MODELS_URL", "https://api.hermes.ai/v1/models"), "use_pkce": True},
    "opencode": {"name": "Opencode Console", "emoji": "🖥️", "auth_url": os.getenv("OPENCODE_AUTH_URL", "https://opencode.ai/oauth/authorize"), "token_url": os.getenv("OPENCODE_TOKEN_URL", "https://opencode.ai/oauth/token"), "client_id": os.getenv("OPENCODE_CLIENT_ID", ""), "client_secret": os.getenv("OPENCODE_CLIENT_SECRET", ""), "scope": "openid profile email offline_access", "api_base": os.getenv("OPENCODE_API_BASE", "https://opencode.ai/api/v1"), "models_url": os.getenv("OPENCODE_MODELS_URL", "https://opencode.ai/api/v1/models"), "use_pkce": True},
}

def _pkce():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge

def start_login(user_id: int, provider: str, redirect_uri: str) -> tuple[str, str]:
    cfg = PROVIDERS[provider]; state = secrets.token_urlsafe(32)
    verifier, challenge = _pkce() if cfg["use_pkce"] else ("", "")
    (DATA_DIR / f"pending_{state}.json").write_text(json.dumps({"user_id": user_id, "provider": provider, "verifier": verifier, "created": time.time(), "redirect_uri": redirect_uri}))
    params = {"client_id": cfg["client_id"], "redirect_uri": redirect_uri, "response_type": "code", "scope": cfg["scope"], "state": state}
    if cfg.get("audience"): params["audience"] = cfg["audience"]
    if cfg["use_pkce"]: params["code_challenge"] = challenge; params["code_challenge_method"] = "S256"
    return cfg["auth_url"] + "?" + urllib.parse.urlencode(params), state
async def start_codex_device(user_id: int) -> dict:
    """Codex Device Flow - works on Railway / custom domain, no redirect_uri needed."""
    import httpx
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post("https://auth.openai.com/oauth/device/code", data={
            "client_id": PROVIDERS["codex"]["client_id"],
            "scope": PROVIDERS["codex"]["scope"],
            "audience": PROVIDERS["codex"]["audience"],
        })
        if r.status_code >= 400:
            raise RuntimeError(f"Codex device start failed: {r.text[:300]}")
        d = r.json()
        # Save pending device code
        (DATA_DIR / f"device_{user_id}.json").write_text(json.dumps({
            "device_code": d["device_code"],
            "user_code": d["user_code"],
            "verification_uri": d.get("verification_uri_complete") or d.get("verification_uri"),
            "expires": time.time() + d.get("expires_in", 900),
            "interval": d.get("interval", 5),
        }))
        return d

async def poll_codex_device(user_id: int) -> dict | None:
    """Poll until user approves. Returns token_data or None if still waiting."""
    import httpx
    f = DATA_DIR / f"device_{user_id}.json"
    if not f.exists():
        return None
    pending = json.loads(f.read_text())
    if time.time() > pending["expires"]:
        f.unlink(missing_ok=True)
        raise RuntimeError("Codex login expired, start again with /login")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post("https://auth.openai.com/oauth/token", data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": pending["device_code"],
            "client_id": PROVIDERS["codex"]["client_id"],
        }, headers={"Accept": "application/json"})
        d = r.json()
        if "error" in d:
            if d["error"] in ("authorization_pending", "slow_down"):
                return None  # still waiting, not an error
            raise RuntimeError(f"Codex device error: {d}")
        # Success - save like normal OAuth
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

async def exchange_code(state: str, code: str) -> dict:
    pending_file = DATA_DIR / f"pending_{state}.json"
    if not pending_file.exists(): raise ValueError("Login session expired, start again with /login")
    pending = json.loads(pending_file.read_text()); pending_file.unlink(missing_ok=True)
    provider = pending["provider"]; cfg = PROVIDERS[provider]
    data = {"grant_type": "authorization_code", "client_id": cfg["client_id"], "code": code, "redirect_uri": pending["redirect_uri"]}
    if cfg.get("client_secret"): data["client_secret"] = cfg["client_secret"]
    if pending.get("verifier"): data["code_verifier"] = pending["verifier"]
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(cfg["token_url"], data=data, headers={"Accept": "application/json"})
        if r.status_code >= 400: raise RuntimeError(f"OAuth exchange failed {r.status_code}: {r.text[:500]}")
        tok = r.json()
    token_data = {"provider": provider, "access_token": tok.get("access_token"), "refresh_token": tok.get("refresh_token"), "token_type": tok.get("token_type", "Bearer"), "expires_at": time.time() + int(tok.get("expires_in", 3600)), "scope": tok.get("scope", ""), "id_token": tok.get("id_token"), "user_id": pending["user_id"], "updated": time.time()}
    all_tokens = _load_all(); all_tokens[f"{pending['user_id']}:{provider}"] = token_data; all_tokens[f"{pending['user_id']}:default"] = provider; _save_all(all_tokens)
    return token_data

async def refresh_token(user_id: int, provider: str) -> dict | None:
    all_tokens = _load_all(); t = all_tokens.get(f"{user_id}:{provider}")
    if not t or not t.get("refresh_token"): return None
    cfg = PROVIDERS[provider]
    data = {"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cfg["client_id"]}
    if cfg.get("client_secret"): data["client_secret"] = cfg["client_secret"]
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(cfg["token_url"], data=data, headers={"Accept": "application/json"})
        if r.status_code >= 400: return None
        tok = r.json()
    t["access_token"] = tok.get("access_token", t["access_token"]); t["refresh_token"] = tok.get("refresh_token", t["refresh_token"]); t["expires_at"] = time.time() + int(tok.get("expires_in", 3600)); t["updated"] = time.time()
    all_tokens[f"{user_id}:{provider}"] = t; _save_all(all_tokens); return t

async def get_valid_token(user_id: int, provider: str | None = None) -> dict | None:
    all_tokens = _load_all()
    if not provider:
        provider = all_tokens.get(f"{user_id}:default")
        if not provider: return None
    t = all_tokens.get(f"{user_id}:{provider}")
    if not t: return None
    if t["expires_at"] - time.time() < 300:
        refreshed = await refresh_token(user_id, provider)
        if refreshed: return refreshed
        if t["expires_at"] > time.time(): return t
        return None
    return t

def get_default_provider(user_id: int) -> str | None: return _load_all().get(f"{user_id}:default")
def list_logged_in(user_id: int) -> list[str]:
    all_tokens = _load_all(); return [k.split(":",1)[1] for k in all_tokens if k.startswith(f"{user_id}:") and not k.endswith(":default") and not k.endswith(":default_model") and isinstance(all_tokens[k], dict)]
def logout(user_id: int, provider: str | None = None):
    all_tokens = _load_all()
    if provider:
        all_tokens.pop(f"{user_id}:{provider}", None)
        if all_tokens.get(f"{user_id}:default") == provider: all_tokens.pop(f"{user_id}:default", None)
    else:
        for k in list(all_tokens.keys()):
            if k.startswith(f"{user_id}:"): all_tokens.pop(k, None)
    _save_all(all_tokens)
    if USE_DB and provider:
        try:
            conn = _db_conn(); cur = conn.cursor(); cur.execute("DELETE FROM oauth_tokens WHERE user_id=%s AND provider=%s", (user_id, provider)); conn.commit(); conn.close()
        except Exception: pass

async def list_models_for_provider(user_id: int, provider: str) -> list[str]:
    tok = await get_valid_token(user_id, provider)
    if not tok: return []
    cfg = PROVIDERS[provider]; url = cfg.get("models_url")
    if not url: return []
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    if provider == "github": headers = {"Authorization": f"Bearer {tok['access_token']}", "Accept": "application/vnd.github+json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers=headers)
        if r.status_code >= 400: return []
        d = r.json(); rows = d.get("data", d) if isinstance(d, dict) else d
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "name" in rows[0]: return [x["name"] for x in rows]
        return [x.get("id") if isinstance(x, dict) else str(x) for x in rows or []]
