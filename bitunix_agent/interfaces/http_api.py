"""HTTP + WebSocket API for your Android app (or anything else). Bearer-token protected.

POST /v1/chat                 {"chat_id": "android-1", "message": "long BTC 50 USDT 10x"} -> {"reply": "..."}
GET  /v1/overview             account, positions, orders, TP/SL, risk
GET  /v1/market/{symbol}      market snapshot
GET  /v1/analysis/{symbol}?interval=1h
POST /v1/tools/{tool_name}    call any agent tool directly with JSON args (same confirmation rules)
GET  /v1/tools                list tools with JSON schemas
POST /v1/confirm/{id}         confirm a pending action
GET  /v1/alerts | /v1/tasks | /v1/journal
WS   /v1/stream?token=...     live push: notifications, order/position/tpsl/balance events, tickers
GET  /health                  status (no token)
GET  /v1/models               OpenAI-compatible: lists the "j-rock" model
POST /v1/chat/completions     OpenAI-compatible chat: any app that takes an OpenAI base URL + key
                              (e.g. Agent Trader) can use J-Rock as its brain. Key = API_TOKEN.

OAuth gateway (no client id / API key in .env needed — built-in public OAuth clients, see agent/oauth.py):
GET  /gateway                 web page: Login with Telegram + Add Connection (Codex / Copilot / gateway)
GET  /auth/telegram/callback Telegram Login Widget return (verifies with the bot token, first user = owner)
GET  /v1/auth/telegram/config  {enabled, bot_username} for the login button
GET  POST /v1/connections     list / add a connection (codex & copilot start an OAuth login; gateway connects at once)
POST /v1/connections/codex/complete   finish Codex login with the pasted redirect URL/code
POST /v1/connections/copilot/poll     poll the Copilot device login
POST /v1/connections/{id}/activate    make a connection the brain
DELETE /v1/connections/{id}           remove a connection

Built on Starlette only (pure Python, no pydantic/Rust), so it installs on Termux/Android.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..agent import oauth as oauth_mod
from ..agent.tools import ToolContext

log = logging.getLogger("bitunix.api")


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(json.loads(json.dumps(data, default=str)), status_code=status)


async def _body(req: Request) -> dict:
    raw = await req.body()
    if not raw:
        return {}
    try:
        d = json.loads(raw)
    except ValueError:
        return {"message": raw.decode("utf-8", "replace")}
    return d if isinstance(d, dict) else {"value": d}


def _local(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


_GATEWAY_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>J-Rock OAuth Gateway</title>
<style>body{font-family:system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;line-height:1.45}
.card{border:1px solid #ccc;border-radius:10px;padding:14px;margin:14px 0}button{padding:8px 14px;border-radius:8px;cursor:pointer}
input,textarea{width:100%;box-sizing:border-box;padding:8px;margin:6px 0}code{background:#eee;padding:2px 6px;border-radius:6px}
.msg{white-space:pre-wrap;background:#f6f6f6;border-radius:8px;padding:10px;margin:10px 0}.err{background:#ffecec}</style></head>
<body><h1>J-Rock OAuth Gateway</h1>
<p>Log in once with Telegram, then add a brain connection — <b>no client id or API key in .env</b>
(the public Codex/Copilot OAuth clients are built in, like any gateway's “Add Connection”).</p>
<div id="status" class="msg">…</div>
<div class="card"><h3>1. Login with Telegram</h3><div id="tg-slot">Loading…</div>
<p>The first Telegram user to log in becomes the owner (same claim as messaging the bot).</p></div>
<div class="card"><h3>2a. Codex / ChatGPT subscription</h3>
<button id="codex-start">Login with ChatGPT (Codex)</button>
<div id="codex-dev-box" hidden><p>Open <a id="codex-dev-url" target="_blank" rel="noopener">auth.openai.com/codex/device</a>, sign in and enter code <code id="codex-dev-code"></code></p>
<button id="codex-poll">I've entered the code — Connect</button></div>
<div id="codex-box" hidden><p><a id="codex-url" target="_blank" rel="noopener">open the ChatGPT login link</a></p>
<p>After login your browser lands on a localhost page that may not load — copy the <b>full URL</b> from the address bar and paste it here:</p>
<textarea id="codex-paste" rows="3" placeholder="http://localhost:1455/auth/callback?code=...&amp;state=..."></textarea>
<button id="codex-done">Finish Codex login</button></div>
<p><button id="codex-browser-btn">Device code login instead</button></p></div>
<div class="card"><h3>2b. GitHub Copilot subscription</h3>
<button id="copilot-start">Login with GitHub Copilot</button>
<div id="copilot-box" hidden><p>Open <a id="copilot-url" target="_blank" rel="noopener">github.com/login/device</a> and enter code <code id="copilot-code"></code></p>
<button id="copilot-poll">I approved it — finish</button></div></div>
<div class="card"><h3>2c. Local/remote gateway (9Router, etc.)</h3>
<input id="gw-base" placeholder="Base URL, e.g. http://127.0.0.1:20128/v1">
<input id="gw-key" placeholder="API key (optional — leave empty if your gateway needs none)">
<input id="gw-model" placeholder="Model (optional, default auto)">
<button id="gw-add">Add Connection</button></div>
<div class="card"><h3>Connections</h3><div id="conns">loading…</div></div>
<script>
const $=id=>document.getElementById(id), show=(t,err)=>{const e=$('status');e.textContent=t;e.className='msg'+(err?' err':'');};
async function api(path,opts={}){const r=await fetch(path,{credentials:'same-origin',headers:{'Content-Type':'application/json'},...opts});
  const d=await r.json().catch(()=>({})); if(!r.ok) throw new Error(d.detail||d.error||('HTTP '+r.status)); return d;}
async function refresh(){try{const d=await api('/v1/connections');show('Logged in. Connections below — the ACTIVE one is the brain.');
  $('conns').innerHTML=d.connections.map(c=>`<div>- <b>${c.provider}</b> ${c.label} · token ${c.token_hint} · model ${c.model||'-'} ${c.id===d.active_id?'<b>← ACTIVE</b>':''}
  <button data-act="activate" data-id="${c.id}">Activate</button> <button data-act="delete" data-id="${c.id}">Delete</button></div>`).join('')||'none yet';}
  catch(e){show('Not logged in yet: '+e.message+' — use the Telegram button above (first user becomes owner).',1);$('conns').textContent='—';}}
$('conns').addEventListener('click',async e=>{const b=e.target.closest('button[data-act]');if(!b)return;
  await api('/v1/connections/'+b.dataset.id+(b.dataset.act==='activate'?'/activate':''),{method:b.dataset.act==='activate'?'POST':'DELETE'});refresh();});
fetch('/v1/auth/telegram/config').then(r=>r.json()).then(c=>{
  if(!c.enabled){$('tg-slot').textContent='Telegram bot token is not set yet (TELEGRAM_BOT_TOKEN).';return;}
  if(!c.bot_username){$('tg-slot').textContent='Bot username unknown yet — send /gateway to the bot in Telegram, or message it once.';return;}
  const s=document.createElement('script');s.src='https://telegram.org/js/telegram-widget.js?22';
  s.setAttribute('data-telegram-login',c.bot_username);s.setAttribute('data-size','large');
  s.setAttribute('data-auth-url',location.origin+'/auth/telegram/callback');s.setAttribute('data-request-access','write');
  $('tg-slot').replaceWith(s);}).catch(()=>{$('tg-slot').textContent='Telegram login unavailable.';});
let deviceCode='';
$('codex-start').onclick=async()=>{try{const d=await api('/v1/connections',{method:'POST',body:JSON.stringify({provider:'codex'})});
  if(d.user_code){$('codex-dev-url').href=d.verification_uri;$('codex-dev-code').textContent=d.user_code;$('codex-dev-box').hidden=false;
    show('Codex device: open the link, enter the code, then press Connect.');}
  else{$('codex-url').href=d.auth_url;$('codex-box').hidden=false;show('Codex: open the sign-in link, sign in, then paste the FULL callback URL below.');}}catch(e){show(e.message,1);}};
$('codex-poll').onclick=async()=>{try{const d=await api('/v1/connections/codex/device/poll',{method:'POST',body:'{}'});
  show(d.pending?'Still waiting for approval on auth.openai.com/codex/device — enter the code, then press Connect again.':(d.detail||'Codex connected.'));if(!d.pending)refresh();}catch(e){show(e.message,1);}};
$('codex-browser-btn').onclick=async()=>{try{const d=await api('/v1/connections',{method:'POST',body:JSON.stringify({provider:'codex',flow:'device'})});
  if(d.user_code){$('codex-dev-url').href=d.verification_uri;$('codex-dev-code').textContent=d.user_code;$('codex-dev-box').hidden=false;show('Codex device: enter the code, then press Connect.');}
  else{$('codex-url').href=d.auth_url;$('codex-box').hidden=false;show('Device login unavailable — sign-in link above instead.');}}catch(e){show(e.message,1);}};
$('codex-done').onclick=async()=>{try{const d=await api('/v1/connections/codex/complete',{method:'POST',body:JSON.stringify({redirect_url:$('codex-paste').value.trim()})});
  show(d.detail||'Codex connected.');refresh();}catch(e){show(e.message,1);}};
$('copilot-start').onclick=async()=>{try{const d=await api('/v1/connections',{method:'POST',body:JSON.stringify({provider:'copilot'})});
  deviceCode=d.device_code;$('copilot-url').href=d.verification_uri;$('copilot-code').textContent=d.user_code;$('copilot-box').hidden=false;
  show('Copilot: enter the code on GitHub, then press finish.');}catch(e){show(e.message,1);}};
$('copilot-poll').onclick=async()=>{try{const d=await api('/v1/connections/copilot/poll',{method:'POST',body:JSON.stringify({device_code:deviceCode})});
  show(d.pending?'Still waiting for GitHub approval — approve, then press again.':(d.detail||'Copilot connected.'));if(!d.pending)refresh();}catch(e){show(e.message,1);}};
$('gw-add').onclick=async()=>{try{const d=await api('/v1/connections',{method:'POST',body:JSON.stringify({provider:'gateway',base_url:$('gw-base').value.trim(),api_key:$('gw-key').value.trim(),model:$('gw-model').value.trim()})});
  show(d.detail||'Gateway connected.');refresh();}catch(e){show(e.message,1);}};
refresh();
</script></body></html>"""


async def _telegram_bot_username(agent, cache: dict) -> str:
    """Bot username for the Login Widget: settings/env if set, else getMe with the bot token (cached 10 min)."""
    known = (getattr(agent.settings, "telegram_bot_username", "") or "").strip()
    if known:
        return known.lstrip("@")
    if cache.get("name") and time.time() - cache.get("at", 0) < 600:
        return cache["name"]
    token = getattr(agent.settings, "telegram_token", "") or ""
    if not token:
        return ""
    proxy = os.getenv("TELEGRAM_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or None
    try:
        async with httpx.AsyncClient(timeout=6, trust_env=True, proxy=proxy) as c:
            r = await c.get(f"https://api.telegram.org/bot{token}/getMe")
        name = str((r.json() or {}).get("result", {}).get("username") or "")
    except Exception:  # noqa: BLE001
        return cache.get("name", "")
    if name:
        cache.update(at=time.time(), name=name)
    return name


def build_app(agent) -> Starlette:
    tg_cache: dict = {"at": 0.0, "name": ""}
    clients: set[WebSocket] = set()

    def _api_token() -> str:
        # Read fresh every request: a Telegram web login can create the token at runtime (no restart/.env).
        return getattr(agent.settings, "api_token", "") or ""

    def _authorized(req) -> bool:
        token = _api_token()
        if token:
            return req.headers.get("authorization", "") == f"Bearer {token}" or req.cookies.get("jr_api_token", "") == token
        return _local(req.client.host if getattr(req, "client", None) else "")

    async def broadcast(payload: dict):
        if not clients:
            return
        msg = json.dumps(payload, default=str)
        for ws in list(clients):
            try:
                await ws.send_text(msg)
            except Exception:
                clients.discard(ws)

    async def push(chat_id: str, text: str):
        await broadcast({"type": "notification", "chat_id": chat_id, "text": text})
    agent.add_notifier(push)

    async def on_ws_event(evt: dict):
        await broadcast({"type": "event", **evt})
    for ch in ("order", "position", "tpsl", "balance", "ticker", "price"):
        agent.ws.on(ch, on_ws_event)

    def guarded(fn):
        async def handler(req: Request):
            token = _api_token()
            if token and not _authorized(req):
                return _json({"detail": "bad token"}, 401)
            if not token and not _local(req.client.host if req.client else ""):
                # The API can run code (run_shell etc.), so without API_TOKEN it only answers this device.
                return _json({"detail": "API_TOKEN is not set: remote access is off. Log in with Telegram at /gateway "
                                        "(first user becomes owner, token created for you), or set it in chat: set API_TOKEN=a-long-secret"}, 401)
            try:
                return _json(await fn(req))
            except Exception as e:  # never a bare 500: return the reason so the app can show it
                log.exception("api error")
                return _json({"ok": False, "error": type(e).__name__, "detail": str(e)}, 500)
        return handler

    def chat_id_of(req: Request, default: str = "android") -> str:
        return req.query_params.get("chat_id", default)

    async def oa_models(req: Request):
        return {"object": "list", "data": [{"id": "j-rock", "object": "model", "owned_by": "j-rock"}]}

    async def oa_chat(req: Request):
        """OpenAI chat-completions shape. J-Rock keeps its own memory per chat, so only the newest user
        message is passed on; the caller's system prompt and history are ignored."""
        import time
        import uuid
        b = await _body(req)
        msgs = b.get("messages") or []
        text = ""
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, list):  # content parts
                    c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
                text = str(c or "").strip()
                break
        cid = "app:" + str(b.get("user") or req.headers.get("x-chat-id") or "openai")
        reply = await agent.chat(cid, text) if text else ""
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion", "created": int(time.time()),
            "model": b.get("model") or "j-rock",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def health(req: Request):
        from ..storage.backend import STATUS
        db = {"backend": STATUS["backend"]} if not STATUS["error"] else {"backend": STATUS["backend"], "error": STATUS["error"]}
        oauth_info = {"telegram_login": bool(getattr(agent.settings, "telegram_token", "")), "connections": []}
        if getattr(agent, "oauth", None) is not None:
            try:
                oauth_info["connections"] = [oauth_mod.public_connection(c) for c in agent.oauth.list()]
            except Exception:  # noqa: BLE001
                pass
        tg = getattr(agent, "telegram", None)
        telegram_info = dict(getattr(tg, "status", {}) or {}) if getattr(agent.settings, "telegram_token", "") else {"enabled": False}
        return _json({"ok": True, "dry_run": agent.rest.dry_run, "ws": agent.ws.status(), "keys": agent.settings.has_keys,
                      "db": db, "oauth": oauth_info, "telegram": telegram_info})

    async def telegram_webhook(req: Request):
        """Fed by Telegram when the conflict takeover registered our webhook (see
        TelegramInterface._switch_to_webhook). Secret header checked; 200 otherwise
        (Telegram retries non-200 forever)."""
        tg = getattr(agent, "telegram", None)
        if tg is None or not getattr(tg, "webhook_active", False):
            return _json({"ok": True, "detail": "webhook not active"})
        if req.headers.get("x-telegram-bot-api-secret-token") != getattr(tg, "webhook_secret", ""):
            return _json({"ok": False, "error": "bad_secret"}, status=401)
        try:
            payload = await req.json()
        except Exception:  # noqa: BLE001
            return _json({"ok": True, "detail": "bad json"})
        ok = await tg.feed_update(payload)
        return _json({"ok": bool(ok)})

    async def chat(req: Request):
        b = await _body(req)
        if not b.get("message"):
            return {"ok": False, "error": "missing_field", "detail": "send {\"chat_id\": \"android\", \"message\": \"...\"}"}
        cid_raw = str(b.get("chat_id") or "android")
        cid = f"app:{cid_raw}"
        agent.db.register_chat(cid, "app", cid_raw)
        return {"chat_id": cid_raw, "reply": await agent.chat(cid, b["message"])}

    async def overview(req):
        return await agent.engine.overview()

    async def market(req):
        return await agent.engine.market_snapshot(req.path_params["symbol"])

    async def analysis(req):
        return await agent.engine.technical_analysis(req.path_params["symbol"], req.query_params.get("interval", "1h"))

    async def tools(req):
        return [dict(t.schema(), mutating=t.mutating) for t in agent.tools.values()]

    async def call_tool(req):
        ctx = ToolContext(chat_id=f"app:{chat_id_of(req)}", services=agent.services)
        return await agent.executor.execute(req.path_params["name"], await _body(req), ctx)

    async def confirm(req):
        ctx = ToolContext(chat_id=f"app:{chat_id_of(req)}", services=agent.services)
        return await agent.executor.execute("confirm_action", {"confirmation_id": req.path_params["cid"]}, ctx)

    async def alerts(req):
        return agent.db.alerts()

    async def tasks(req):
        return agent.db.tasks()

    async def journal(req):
        try:
            limit = int(req.query_params.get("limit", 50))
        except ValueError:
            limit = 50
        return agent.db.journal_rows(limit)

    # ------------------------------------------------------------------ OAuth gateway (Telegram login + connections)
    def _oauth_store():
        store = getattr(agent, "oauth", None)
        if store is None:
            raise RuntimeError("OAuth connection store unavailable (database error at startup)")
        return store

    async def gateway_page(req: Request):
        return HTMLResponse(_GATEWAY_HTML)

    async def telegram_config(req: Request):
        return _json({"enabled": bool(getattr(agent.settings, "telegram_token", "")),
                      "bot_username": await _telegram_bot_username(agent, tg_cache)})

    async def telegram_callback(req: Request):
        params = dict(req.query_params)
        user = oauth_mod.verify_telegram_login(params, getattr(agent.settings, "telegram_token", "") or "")
        if not user or not user.get("id"):
            return _json({"ok": False, "detail": "Telegram login verification failed (bad hash or expired link). "
                                                  "Use the Login with Telegram button on /gateway."}, 401)
        uid = str(user["id"])
        claimed = oauth_mod.first_telegram_owner(list(getattr(agent.settings, "telegram_allowed_users", []) or []), uid)
        if claimed and hasattr(agent, "store"):
            agent.store.set("TELEGRAM_ALLOWED_USER_IDS", uid)
            try:
                agent.reload_settings("TELEGRAM_ALLOWED_USER_IDS")
            except Exception:  # noqa: BLE001
                agent.settings.telegram_allowed_users = [uid]
        token = _api_token()
        if not token and hasattr(agent, "store"):
            token = secrets.token_urlsafe(32)
            agent.store.set("API_TOKEN", token)
            try:
                agent.reload_settings("API_TOKEN")
            except Exception:  # noqa: BLE001
                agent.settings.api_token = token
            token = _api_token() or token
        resp = RedirectResponse("/gateway?telegram=ok" + ("&owner=1" if claimed else ""), status_code=303)
        if token:
            resp.set_cookie("jr_api_token", token, httponly=True, samesite="lax", path="/", max_age=30 * 24 * 3600)
        return resp

    async def connections_list(req: Request):
        store = _oauth_store()
        return {"connections": [oauth_mod.public_connection(c) for c in store.list()],
                "active_id": getattr(agent.settings, "oauth_connection_id", "") or os.getenv("OAUTH_CONNECTION_ID", "")}

    async def connections_create(req: Request):
        b = await _body(req)
        store = _oauth_store()
        prov = oauth_mod.normalize_provider(b.get("provider") or b.get("type") or "")
        if prov == "codex":
            flow = str(b.get("flow") or "").lower()
            if flow == "browser":
                return {"ok": True, **await oauth_mod.start_codex_login(store)}
            if flow == "device":
                try:
                    return {"ok": True, **await oauth_mod.start_codex_device(store)}
                except Exception as e:  # device endpoint unreachable: fall back to legacy browser (server-redeemable)
                    return {"ok": True, "device_error": str(e)[:200], **await oauth_mod.start_codex_login(store)}
            if flow == "dynamic":
                # Same-host/local deployments only: a server cannot redeem dynamic codes (invalid_grant).
                return {"ok": True, **await oauth_mod.start_codex_dynamic(store)}
            # Default: legacy browser flow (static Muse client, redeemed server-side at /oauth/token).
            return {"ok": True, **await oauth_mod.start_codex_login(store)}
        if prov == "copilot":
            return {"ok": True, **await oauth_mod.start_copilot_login(store)}
        if prov in ("gateway", "custom", ""):
            conn = oauth_mod.add_gateway_connection(store, str(b.get("base_url") or ""), str(b.get("api_key") or ""),
                                                    str(b.get("model") or ""), str(b.get("name") or ""))
            return {"ok": True, "connection": oauth_mod.public_connection(conn),
                    "detail": agent.activate_connection(conn)}
        raise ValueError(f"unknown provider {prov!r}: use codex, copilot or gateway")

    async def codex_complete(req: Request):
        b = await _body(req)
        conn = await oauth_mod.complete_codex_paste(
            _oauth_store(), code=str(b.get("code") or "") or None,
            redirect_url=str(b.get("redirect_url") or b.get("url") or "") or None, state=str(b.get("state") or "") or None)
        return {"ok": True, "connection": oauth_mod.public_connection(conn), "detail": agent.activate_connection(conn)}

    async def codex_device_poll(req: Request):
        res = await oauth_mod.complete_codex_device(_oauth_store())
        if res.get("pending"):
            return {"ok": True, "pending": True, "provider": "codex", "interval": res.get("interval", 5)}
        return {"ok": True, "connection": oauth_mod.public_connection(res), "detail": agent.activate_connection(res)}

    async def copilot_poll(req: Request):
        b = await _body(req)
        res = await oauth_mod.poll_copilot_login(_oauth_store(), str(b.get("device_code") or "") or None)
        if res.get("pending"):
            return {"ok": True, "pending": True, "provider": "copilot", "interval": res.get("interval", 5)}
        return {"ok": True, "connection": oauth_mod.public_connection(res), "detail": agent.activate_connection(res)}

    async def connection_activate(req: Request):
        conn = _oauth_store().get(req.path_params["cid"])
        if not conn:
            return {"ok": False, "error": "not_found", "detail": "no such connection"}
        return {"ok": True, "connection": oauth_mod.public_connection(conn), "detail": agent.activate_connection(conn)}

    async def connection_delete(req: Request):
        return {"ok": True, "detail": agent.disconnect_connection(req.path_params["cid"])}

    async def stream(ws: WebSocket):
        token = _api_token()
        ws_token = ws.query_params.get("token", "") or ws.cookies.get("jr_api_token", "")
        if (token and ws_token != token) or (not token and not _local(ws.client.host if ws.client else "")):
            await ws.close(code=4401)
            return
        await ws.accept()
        clients.add(ws)
        try:
            while True:
                msg = await ws.receive_text()  # the app can also chat over the socket
                try:
                    data = json.loads(msg)
                except ValueError:
                    data = {"message": msg}
                if isinstance(data, dict) and data.get("message"):
                    cid = f"app:{data.get('chat_id', 'android')}"
                    reply = await agent.chat(cid, data["message"])
                    await ws.send_text(json.dumps({"type": "reply", "chat_id": cid, "text": reply}))
        except WebSocketDisconnect:
            pass
        finally:
            clients.discard(ws)

    routes = [
        Route("/", health),
        Route("/telegram/webhook", telegram_webhook, methods=["POST"]),
        Route("/health", health),
        Route("/gateway", gateway_page),
        Route("/auth/telegram/callback", telegram_callback),
        Route("/v1/auth/telegram/config", telegram_config),
        Route("/v1/connections", guarded(connections_list)),
        Route("/v1/connections", guarded(connections_create), methods=["POST"]),
        Route("/v1/connections/codex/complete", guarded(codex_complete), methods=["POST"]),
        Route("/v1/connections/codex/device/poll", guarded(codex_device_poll), methods=["POST"]),
        Route("/v1/connections/copilot/poll", guarded(copilot_poll), methods=["POST"]),
        Route("/v1/connections/{cid}/activate", guarded(connection_activate), methods=["POST"]),
        Route("/v1/connections/{cid}", guarded(connection_delete), methods=["DELETE"]),
        Route("/v1/chat", guarded(chat), methods=["POST"]),
        Route("/v1/models", guarded(oa_models)),
        Route("/v1/chat/completions", guarded(oa_chat), methods=["POST"]),
        Route("/v1/overview", guarded(overview)),
        Route("/v1/market/{symbol}", guarded(market)),
        Route("/v1/analysis/{symbol}", guarded(analysis)),
        Route("/v1/tools", guarded(tools)),
        Route("/v1/tools/{name}", guarded(call_tool), methods=["POST"]),
        Route("/v1/confirm/{cid}", guarded(confirm), methods=["POST"]),
        Route("/v1/alerts", guarded(alerts)),
        Route("/v1/tasks", guarded(tasks)),
        Route("/v1/journal", guarded(journal)),
        WebSocketRoute("/v1/stream", stream),
    ]
    return Starlette(routes=routes)
