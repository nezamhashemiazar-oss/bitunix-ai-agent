"""Web app (Telegram Mini App + plain browser): live chart, positions, orders, signals, journal.

Same page in both places:
  * inside Telegram (Mini App) it signs in with Telegram's initData, checked against TELEGRAM_BOT_TOKEN
    and TELEGRAM_ALLOWED_USER_IDS -> a short-lived session token. No API_TOKEN needed.
  * in a browser it signs in with API_TOKEN (pasted once, or /app?token=...).

Routes (added to the HTTP API app):
  GET  /app                      the single-file web app (no secrets in it)
  POST /v1/webapp/auth           {"initData": "..."} -> {"token", "user", "exp"}
  GET  /v1/webapp/config         agent name, dry-run, watch symbols, symbols with positions
  GET/PUT /v1/webapp/drawings/{symbol}  chart drawings (trend/ray/hline/zone/fib/long-short) the agent can read
  GET  /v1/webapp/scanner        scanner status and last signals (same text as /scanner)
  GET  /v1/klines/{symbol}       ?interval=15m&limit=600 closed candles, oldest first (REST, paged by 200)
  WS   /v1/market?symbol=&interval=&token=   live relay of Bitunix public kline + depth_book15 + ticker
       (its own Bitunix socket per viewer, so the agent's own kline subscriptions are never switched)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..exchange.constants import INTERVAL_MS, ws_kline_channel
from ..exchange.symbols import normalize_symbol

log = logging.getLogger("bitunix.webapp")

PAGE = Path(__file__).with_name("webapp_static") / "index.html"
OT_ENGINE = PAGE.with_name("opentick-engine.js")  # OpenTick browser engine (MIT, @RitOnchain): indicators
SESSION_TTL = 7 * 24 * 3600
INIT_DATA_MAX_AGE = 24 * 3600
WEBAPP_CHAT_ID = "webapp"
KLINE_PAGE = 200  # Bitunix REST maximum per call
KLINE_MAX = 1500


# ------------------------------------------------------------------ auth helpers
def _secret(settings) -> bytes:
    base = settings.api_token or settings.telegram_token
    return hashlib.sha256(("webapp-session:" + base).encode()).digest() if base else b""


def make_session(settings, uid: str, now: float | None = None) -> str:
    exp = int((now or time.time()) + SESSION_TTL)
    body = f"wa1.{uid}.{exp}"
    sig = hmac.new(_secret(settings), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def check_session(settings, token: str, now: float | None = None) -> str | None:
    """Telegram user id for a valid, unexpired session token from an allowed user, else None."""
    secret = _secret(settings)
    if not secret or not token or not token.startswith("wa1."):
        return None
    try:
        _, uid, exp, sig = token.split(".")
        exp_i = int(exp)
    except ValueError:
        return None
    want = hmac.new(secret, f"wa1.{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig) or exp_i < (now or time.time()):
        return None
    allowed = set(settings.telegram_allowed_users)
    if uid != "api" and uid not in allowed:
        return None
    return uid


def check_init_data(init_data: str, bot_token: str, allowed: list[str], now: float | None = None) -> dict | None:
    """Telegram Mini App initData check (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)."""
    if not init_data or not bot_token:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    got = pairs.pop("hash", "")
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    want = hmac.new(key, dcs.encode(), hashlib.sha256).hexdigest()
    if not got or not hmac.compare_digest(want, got):
        return None
    try:
        if (now or time.time()) - int(pairs.get("auth_date", "0")) > INIT_DATA_MAX_AGE:
            return None
        user = json.loads(pairs.get("user") or "{}")
    except ValueError:
        return None
    uid = str(user.get("id", ""))
    if not uid or uid not in set(allowed):
        return None
    return user


def public_url() -> str:
    """https URL the Mini App is served from: WEBAPP_URL, else Railway's public domain."""
    u = (os.getenv("WEBAPP_URL") or "").strip().rstrip("/")
    if u:
        return u if u.endswith("/app") else u + "/app"
    dom = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    return f"https://{dom}/app" if dom else ""


# ------------------------------------------------------------------ routes
def install(agent, routes: list, guarded, json_resp, body_of):
    """Add the web app routes to the HTTP API route list."""
    from starlette.routing import Route, WebSocketRoute

    async def page(req: Request):
        try:
            html = PAGE.read_text(encoding="utf-8")
        except OSError:
            return HTMLResponse("web app file missing", status_code=500)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    async def auth(req: Request):
        b = await body_of(req)
        s = agent.settings
        user = check_init_data(str(b.get("initData") or ""), s.telegram_token, s.telegram_allowed_users)
        if not user:
            return json_resp({"ok": False, "detail": "Telegram sign-in failed (not the bot's owner, or initData expired)."}, 401)
        tok = make_session(s, str(user["id"]))
        return json_resp({"ok": True, "token": tok, "user": {"id": user["id"], "name": user.get("first_name", "")},
                          "exp": int(time.time()) + SESSION_TTL})

    async def config(req: Request):
        s = agent.settings
        pos_syms: list[str] = []
        try:
            for p in await agent.engine.positions() or []:
                sym = p.get("symbol")
                if sym and sym not in pos_syms:
                    pos_syms.append(sym)
        except Exception as e:  # keys missing etc. - the chart still works
            log.debug("config positions: %s", e)
        return {"agent_name": s.agent_name, "dry_run": agent.rest.dry_run, "watch_symbols": list(s.watch_symbols),
                "position_symbols": pos_syms, "confirm_trades": s.confirm_trades, "chat_id": WEBAPP_CHAT_ID}

    async def klines(req: Request):
        symbol = normalize_symbol(req.path_params["symbol"])
        interval = req.query_params.get("interval", "15m")
        if interval not in INTERVAL_MS:
            return {"ok": False, "error": "bad_interval", "detail": f"use one of {list(INTERVAL_MS)}"}
        try:
            want = max(50, min(KLINE_MAX, int(req.query_params.get("limit", 600))))
        except ValueError:
            want = 600
        kline_type = "MARK_PRICE" if req.query_params.get("type", "").upper().startswith("MARK") else "LAST_PRICE"
        out: list[dict] = []
        end = None
        while len(out) < want:
            kw = {"symbol": symbol, "interval": interval, "limit": KLINE_PAGE, "type": kline_type}
            if end is not None:
                kw["endTime"] = end
            page_ = await agent.rest.get_kline(**kw) or []
            page_ = [c for c in page_ if isinstance(c.get("time"), int) and (end is None or c["time"] < end)]
            if not page_:
                break
            out = page_ + out
            end = page_[0]["time"]
            if len(page_) < KLINE_PAGE // 2:
                break
        seen, rows = set(), []
        for c in out[-want:]:
            if c["time"] in seen:
                continue
            seen.add(c["time"])
            rows.append({"t": c["time"], "o": float(c["open"]), "h": float(c["high"]), "l": float(c["low"]),
                         "c": float(c["close"]), "v": float(c.get("baseVol") or 0)})
        return {"symbol": symbol, "interval": interval, "ms": INTERVAL_MS[interval], "candles": rows}

    async def scanner(req: Request):
        try:
            text = await agent._local_command("/scanner")
        except Exception as e:  # noqa: BLE001
            text = f"scanner status unavailable: {e}"
        return {"text": text or ""}

    def ws_allowed(ws: WebSocket) -> bool:
        tok = ws.query_params.get("token", "")
        s = agent.settings
        if s.api_token and hmac.compare_digest(tok, s.api_token):
            return True
        if check_session(s, tok):
            return True
        host = ws.client.host if ws.client else ""
        return not s.api_token and host in ("127.0.0.1", "::1", "localhost", "testclient")

    async def market(ws: WebSocket):
        if not ws_allowed(ws):
            await ws.close(code=4401)
            return
        try:
            symbol = normalize_symbol(ws.query_params.get("symbol", "BTCUSDT"))
            ch = ws_kline_channel(ws.query_params.get("interval", "15m"), "market")
        except Exception:
            await ws.close(code=4400)
            return
        await ws.accept()
        import websockets
        stop = asyncio.Event()

        async def relay():
            backoff = 1
            while not stop.is_set():
                try:
                    kw = {"ping_interval": None, "open_timeout": 15, "close_timeout": 3, "max_size": 2**22}
                    if agent.ws.proxy is not None:
                        kw["proxy"] = agent.ws.proxy
                    async with websockets.connect(agent.settings.bitunix_ws_public, **kw) as bx:
                        await bx.send(json.dumps({"op": "subscribe", "args": [
                            {"symbol": symbol, "ch": ch}, {"symbol": symbol, "ch": "depth_book15"},
                            {"symbol": symbol, "ch": "ticker"}]}))
                        await ws.send_text(json.dumps({"type": "status", "feed": "live"}))
                        backoff = 1

                        async def pinger():
                            while True:
                                await asyncio.sleep(15)
                                await bx.send(json.dumps({"op": "ping", "ping": int(time.time())}))
                        pt = asyncio.create_task(pinger())
                        try:
                            async for raw in bx:
                                if stop.is_set():
                                    break
                                try:
                                    msg = json.loads(raw)
                                except ValueError:
                                    continue
                                if msg.get("ch"):
                                    await ws.send_text(json.dumps({"type": "market", "ch": msg["ch"], "ts": msg.get("ts"),
                                                                   "data": msg.get("data")}))
                        finally:
                            pt.cancel()
                except (WebSocketDisconnect, RuntimeError):
                    stop.set()
                    return
                except asyncio.CancelledError:
                    return
                except Exception as e:
                    log.debug("market relay %s: %r", symbol, e)
                    try:
                        await ws.send_text(json.dumps({"type": "status", "feed": "reconnecting"}))
                    except Exception:
                        stop.set()
                        return
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 20)

        task = asyncio.create_task(relay())
        try:
            while not stop.is_set():
                await ws.receive_text()  # the page sends nothing important; this notices the close
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            stop.set()
            task.cancel()

    async def engine_js(req: Request):
        try:
            js = OT_ENGINE.read_text(encoding="utf-8")
        except OSError:
            return HTMLResponse("engine missing", status_code=404)
        return Response(js, media_type="application/javascript", headers={"Cache-Control": "public, max-age=3600"})

    async def drawings(req: Request):
        from ..engine.drawings import clean
        sym = normalize_symbol(req.path_params["symbol"])
        if req.method == "PUT":
            b = await body_of(req)
            old = {d["id"]: d for d in agent.db.drawings(sym)}
            items = clean(b.get("items"))
            for d in items:  # keep the server's "fired" mark unless the page re-armed the alert
                o = old.get(d["id"])
                if o and o.get("fired") and d.get("alert") and not b.get("rearm"):
                    d["fired"] = o["fired"]
            agent.db.set_drawings(sym, items)
            return {"ok": True, "symbol": sym, "count": len(items), "items": items}
        return {"symbol": sym, "items": agent.db.drawings(sym)}

    routes[:0] = [Route("/app", page), Route("/app/", page), Route("/app/opentick-engine.js", engine_js)]
    routes += [
        Route("/v1/webapp/auth", auth, methods=["POST"]),
        Route("/v1/webapp/config", guarded(config)),
        Route("/v1/klines/{symbol}", guarded(klines)),
        Route("/v1/webapp/scanner", guarded(scanner)),
        Route("/v1/webapp/drawings/{symbol}", guarded(drawings), methods=["GET", "PUT"]),
        WebSocketRoute("/v1/market", market),
    ]
