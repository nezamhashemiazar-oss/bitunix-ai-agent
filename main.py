import os
import asyncio
import json
import signal
import time
from urllib.parse import parse_qs, urlparse
from aiohttp import web
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters
import oauth_gateway as oauth
import telegram_oauth

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
PORT = int(os.getenv("PORT", "8000"))

# ---------------------------------------------------------------------------
# ONE Telegram bot, ONE process.
#
# Historically this repo had two entrypoints sharing the same bot token:
#   * python main.py            — standalone OAuth gateway (/login menu only)
#   * python -m bitunix_agent   — the full agent (chat, trading, settings)
# Railway ran main.py, so the agent never answered in Telegram ("it won't
# answer anything except /login"), and running both just made them fight
# over getUpdates. This file now IS the merged entrypoint: the standalone
# /login OAuth menu + web callbacks (incl. the Kilo CIMD route) stay exactly
# as they were, AND plain messages / agent commands go to the full agent.
# Tokens logged in via /login (oauth_gateway store) are synced into the
# agent's connection store before each chat reply (see
# _sync_gateway_tokens_to_agent), so a Codex/GitHub/OpenCode/Kilo login via
# the menu becomes the agent's brain without logging in twice.
# ---------------------------------------------------------------------------

_agent = None
_agent_started = False
_agent_error = ""
_agent_init_task = None
_tg_app = None
_tg_ready = False
_allowed_cache: set[str] = set()
_pending_owner_note: str | None = None


def _env_allowed() -> set[str]:
    return {x.strip() for x in (os.getenv("TELEGRAM_ALLOWED_USER_IDS", "") or "").split(",") if x.strip()}


async def _init_agent():
    global _agent, _agent_started, _agent_error
    try:
        from bitunix_agent.config import Settings
        from bitunix_agent.extensions.store import apply_overrides
        from bitunix_agent.agent.core import Agent
        settings = Settings() if apply_overrides() else None
        if settings is None:
            from bitunix_agent.config import settings as settings
        agent = Agent(settings)
        _agent = agent
        _agent_error = ""
        try:
            agent.add_notifier(_notify_agent)
        except Exception:
            pass
        if not _agent_started:
            _agent_started = True
            try:
                # Bounded: a slow/hung WS subscribe must never block the web server,
                # Telegram polling, or /login (that made the merged deploy unhealthy).
                await asyncio.wait_for(agent.start(), timeout=45)
            except asyncio.TimeoutError:
                print("Agent start (WS/monitor/MCP) timed out after 45s, chat still available.")
            except Exception as e:  # chat/LLM does not need the market WS or MCP to answer
                print(f"Agent start (WS/monitor/MCP) partial failure, chat still available: {e}")
        return agent
    except Exception as e:  # noqa: BLE001 - /login must keep working even if the agent cannot start
        _agent_error = f"{type(e).__name__}: {e}"
        print(f"Agent failed to start ({_agent_error}). /login OAuth menu still works; "
              "cause is usually DB_PATH/DATABASE_URL or LLM settings — see python -m bitunix_agent --check.")
        return None


async def _ensure_agent():
    """Create + start the full agent once, shared across concurrent callers (one init
    task, shielded so a single chat caller timing out cannot cancel it for everyone)."""
    global _agent_init_task
    if _agent is not None:
        return _agent
    if _agent_init_task is None or _agent_init_task.done():
        _agent_init_task = asyncio.create_task(_init_agent())
    try:
        await asyncio.shield(_agent_init_task)
    except Exception:
        pass
    return _agent


async def _notify_agent(chat_id: str, text: str):
    if not _tg_ready or _tg_app is None or not str(chat_id).startswith("tg:"):
        return
    for i in range(0, len(text), 4000):
        try:
            await _tg_app.bot.send_message(chat_id=int(chat_id[3:]), text=text[i:i + 4000])
        except Exception as e:
            print(f"telegram notify failed: {e}")


def _caller_allowed(update: Update) -> bool:
    """Mirror TelegramInterface.ok(): an explicit allow-list wins; with none, the first
    user to talk becomes the owner (claimed in the agent store). Without an agent
    instance yet, fall back to the env allow-list (empty = legacy open /login)."""
    global _pending_owner_note
    try:
        uid = str(update.effective_user.id)
    except Exception:
        return False
    if _agent is not None:
        allowed = set(getattr(_agent.settings, "telegram_allowed_users", []) or []) | _allowed_cache
        if not allowed:
            try:
                _agent.store.set("TELEGRAM_ALLOWED_USER_IDS", uid)
                _agent.reload_settings("TELEGRAM_ALLOWED_USER_IDS")
            except Exception:
                pass
            _allowed_cache.add(uid)
            _pending_owner_note = uid
            return True
        return uid in allowed
    allowed = _env_allowed() | _allowed_cache
    return uid in allowed if allowed else True


def _chunks(text: str, n: int = 4000):
    for i in range(0, len(text), n):
        yield text[i:i + n]


_sync_lock = asyncio.Lock()


async def _sync_gateway_tokens_to_agent(agent, user_id, force_default: bool = False) -> None:
    # Serialized: concurrent updates (chat + model picker) must never refresh
    # rotating-refresh-token providers (Kilo) at the same time.
    async with _sync_lock:
        return await _sync_gateway_tokens_to_agent_locked(agent, user_id, force_default)


async def _sync_gateway_tokens_to_agent_locked(agent, user_id, force_default: bool = False) -> None:
    """Mirror standalone-/login tokens (oauth_gateway store) into the agent's connection
    store, refreshing via the gateway logic first, then activate the gateway-default
    provider — unless the active brain is an agent-native connection the user picked
    in chat (those are marked by the absence of synced_from_gateway and never stolen)."""
    store = getattr(agent, "oauth", None)
    if store is None:
        return
    user_id = int(user_id)
    gw_all = oauth._load_all()
    gw_default = oauth.get_default_provider(user_id)
    gw_model = gw_all.get(f"{user_id}:default_model")
    synced: dict[str, dict] = {}
    plan = {
        # gateway provider -> (agent provider, fixed conn id or None=latest of that provider)
        "codex": ("codex", None),
        "github": ("copilot", None),
        "opencode": ("gateway", "standalone-opencode"),
        "kilo": ("gateway", "standalone-kilo"),
        "hermes": ("gateway", "standalone-hermes"),
    }
    for gw_prov, (agent_prov, fixed_id) in plan.items():
        try:
            tok = await oauth.get_valid_token(user_id, gw_prov)
        except Exception as e:
            print(f"gateway token sync {gw_prov} failed: {e}")
            continue
        if not tok or not tok.get("access_token"):
            continue
        existing = store.get(fixed_id) if fixed_id else store.latest(agent_prov)
        if existing and existing.get("access_token") not in (None, "", tok["access_token"]):
            # A DIFFERENT token for the same provider means the user just logged in again
            # (e.g. a fresh device code after a 401): drop the old connection's token so the
            # rejected one is not kept forever (save() only updates by id). Fixed-id
            # connections (opencode/kilo/hermes) keep their id and get the new token.
            try:
                store.delete(existing["id"])
            except Exception:
                pass
            existing = None
        is_default = gw_default == gw_prov
        model = (existing or {}).get("model") or (gw_model if is_default and gw_model else "")
        if force_default and is_default and gw_model:
            model = gw_model   # explicit menu pick wins over the connection's stored model
        extra: dict = {"synced_from_gateway": gw_prov}
        if gw_prov == "codex":
            base_url = ("https://api.openai.com/v1" if tok.get("flow") == "dynamic"
                        else "https://chatgpt.com/backend-api/codex")
            model = model or "gpt-5-codex"
            if tok.get("flow"):
                extra["flow"] = tok["flow"]
            if tok.get("client_id"):
                extra["client_id"] = tok["client_id"]
            conn = {"provider": "codex", "access_token": tok["access_token"],
                    "refresh_token": tok.get("refresh_token") or "",
                    "expires_at": float(tok.get("expires_at") or 0),
                    "account_id": tok.get("account_id") or "",
                    "email": tok.get("email") or (existing or {}).get("email") or "",
                    "base_url": base_url, "model": model, "extra": extra}
        elif gw_prov == "github":
            if tok.get("github_token"):
                extra["github_token"] = tok["github_token"]
            if tok.get("direct"):
                extra["direct_github_token"] = True
            model = model or "gpt-4o"
            conn = {"provider": "copilot", "access_token": tok["access_token"], "refresh_token": "",
                    "expires_at": float(tok.get("expires_at") or 0),
                    "account_id": tok.get("account_id") or "",
                    "email": tok.get("email") or (existing or {}).get("email") or "",
                    "base_url": tok.get("api_base") or oauth.PROVIDERS["github"]["api_base"],
                    "model": model, "extra": extra}
        elif gw_prov == "opencode":
            model = model or "big-pickle"
            if tok.get("org_id"):
                extra["org_id"] = tok["org_id"]
            conn = {"provider": "gateway", "access_token": tok["access_token"],
                    "refresh_token": tok.get("refresh_token") or "",
                    "expires_at": float(tok.get("expires_at") or 0),
                    "account_id": tok.get("account_id") or "",
                    "email": tok.get("email") or "",
                    "base_url": oauth.PROVIDERS["opencode"]["api_base"],
                    "model": model, "extra": extra}
        elif gw_prov == "hermes":
            model = model or oauth.HERMES_DEFAULT_MODEL
            if tok.get("agent_key_id"):
                extra["agent_key_id"] = tok["agent_key_id"]
            conn = {"provider": "gateway", "access_token": tok["access_token"],
                    "refresh_token": tok.get("refresh_token") or "",
                    "expires_at": float(tok.get("expires_at") or 0),
                    "account_id": "", "email": "",
                    "base_url": oauth.PROVIDERS["hermes"]["api_base"],
                    "model": model, "extra": extra}
        else:  # kilo
            model = model or "kilo-auto/free"
            if tok.get("client_id"):
                extra["client_id"] = tok["client_id"]
            conn = {"provider": "gateway", "access_token": tok["access_token"],
                    "refresh_token": tok.get("refresh_token") or "",
                    "expires_at": float(tok.get("expires_at") or 0),
                    "account_id": "", "email": "",
                    "base_url": oauth.PROVIDERS["kilo"]["api_base"],
                    "model": model, "extra": extra}
        if existing and existing.get("id"):
            conn["id"] = existing["id"]
        elif fixed_id:
            conn["id"] = fixed_id
        try:
            synced[gw_prov] = store.save(conn)
        except Exception as e:
            print(f"gateway token sync {gw_prov} save failed: {e}")

    # Reverse-fill (agent-native codex/copilot logins -> gateway store) only where the
    # gateway has nothing, so the /login menu status reflects chat logins too.
    try:
        gw_all = oauth._load_all()
        changed = False
        for agent_prov, gw_prov in (("codex", "codex"), ("copilot", "github")):
            if f"{user_id}:{gw_prov}" in gw_all:
                continue
            conn = store.latest(agent_prov)
            if not conn or not conn.get("access_token"):
                continue
            try:
                extra = json.loads(conn.get("extra") or "{}")
                if not isinstance(extra, dict):
                    extra = {}
            except Exception:
                extra = {}
            gw_tok = {"provider": gw_prov, "access_token": conn["access_token"],
                      "refresh_token": conn.get("refresh_token") or None,
                      "token_type": "Bearer", "expires_at": float(conn.get("expires_at") or 0),
                      "scope": "", "id_token": None, "account_id": conn.get("account_id") or "",
                      "email": conn.get("email") or "", "user_id": user_id, "updated": time.time()}
            if gw_prov == "codex":
                if extra.get("flow"):
                    gw_tok["flow"] = extra["flow"]
                if extra.get("client_id"):
                    gw_tok["client_id"] = extra["client_id"]
            else:
                if extra.get("github_token"):
                    gw_tok["github_token"] = extra["github_token"]
                if extra.get("direct_github_token"):
                    gw_tok["direct"] = True
                    gw_tok["api_base"] = conn.get("base_url") or ""
            gw_all[f"{user_id}:{gw_prov}"] = gw_tok
            if not gw_all.get(f"{user_id}:default"):
                gw_all[f"{user_id}:default"] = gw_prov
            changed = True
        if changed:
            oauth._save_all(gw_all)
    except Exception as e:
        print(f"agent->gateway token sync failed: {e}")

    target = synced.get(gw_default) if gw_default else None
    if not target:
        return
    try:
        active_id = agent.settings.oauth_connection_id or os.getenv("OAUTH_CONNECTION_ID", "")
        active = store.get(active_id) if active_id else (
            agent._active_oauth_connection() if hasattr(agent, "_active_oauth_connection") else None)
        # Marker = the connection id that was active at the previous sync. It lets a NEW
        # /login default take over (user just logged that provider in via the menu) without
        # stealing the brain from a connection the user activated in agent chat since.
        kv = getattr(agent, "store", None)
        marker = None
        try:
            marker = kv.get("GATEWAY_SYNC_ACTIVE_ID") if kv else None
        except Exception:
            marker = None

        def _remember(cid):
            try:
                if kv and cid:
                    kv.set("GATEWAY_SYNC_ACTIVE_ID", cid)
            except Exception:
                pass

        if active and active.get("id") == target["id"]:
            _remember(target["id"])
            return
        if active is None:
            agent.activate_connection(target)
            _remember(target["id"])
            return
        active_synced = False
        try:
            aextra = json.loads(active.get("extra") or "{}")
            active_synced = isinstance(aextra, dict) and bool(aextra.get("synced_from_gateway"))
        except Exception:
            active_synced = False
        if force_default or active_synced or (marker and active.get("id") == marker):
            # Brain was put there by an earlier sync (or by pre-marker syncs) and nobody
            # changed it in chat since — a new /login default should take over now.
            agent.activate_connection(target)
            _remember(target["id"])
        else:
            # Agent-native brain (e.g. user's own 9Router gateway): adopt it as the marker
            # so a LATER /login default change can still take over, but don't steal now.
            _remember(active.get("id"))
    except Exception as e:
        print(f"gateway token sync activation failed: {e}")


async def _agent_run(update: Update, text: str):
    """Plain chat / agent commands ("set …", "/oauth …", questions) -> the full agent."""
    global _pending_owner_note
    agent = await _ensure_agent()
    if agent is None:
        await update.message.reply_text(
            f"Agent failed to start ({_agent_error}).\n"
            "/login (OAuth providers) still works. Fix the agent startup error "
            "(DB_PATH/DATABASE_URL/LLM settings) — `python -m bitunix_agent --check` shows it.")
        return
    if not _caller_allowed(update):
        return
    chat_id = f"tg:{update.effective_chat.id}"
    try:
        agent.db.register_chat(chat_id, "telegram", str(update.effective_chat.id))
    except Exception:
        pass
    try:
        await update.effective_chat.send_action(ChatAction.TYPING)
    except Exception:
        pass
    try:
        await _sync_gateway_tokens_to_agent(agent, update.effective_user.id)
    except Exception as e:
        print(f"gateway token sync before chat failed: {e}")

    async def progress(_names):
        try:
            await update.effective_chat.send_action(ChatAction.TYPING)
        except Exception:
            pass

    try:
        reply = await agent.chat(chat_id, text, progress)
    except Exception as e:
        print(f"agent chat failed: {e}")
        reply = f"Agent error: {e}"
    if _pending_owner_note and str(update.effective_user.id) == _pending_owner_note:
        reply = f"You're my owner now (Telegram id {_pending_owner_note}). Only you can use me.\n\n" + reply
        _pending_owner_note = None
    for part in _chunks(reply or "Done."):
        await update.message.reply_text(part)


def _cmd(prompt: str):
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await _agent_run(update, prompt)
    return handler


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        await update.message.reply_text(f"Not authorized. Your id: {update.effective_user.id}")
        return
    agent = await _ensure_agent()
    name = getattr(getattr(agent, "settings", None), "agent_name", "J-Rock") if agent else "J-Rock"
    owner_note = ""
    global _pending_owner_note
    if _pending_owner_note and str(update.effective_user.id) == _pending_owner_note:
        owner_note = f"You're my owner now (Telegram id {_pending_owner_note}) — saved automatically, no .env needed. Only you can use me.\n\n"
        _pending_owner_note = None
    try:
        from bitunix_agent.interfaces.telegram_bot import HELP
    except Exception:
        HELP = "Talk to me in plain language, or /login for OAuth providers."
    await update.message.reply_text(
        f"{name} online.\n\n{owner_note}{HELP}\n\n"
        "/login — OAuth providers menu (Codex / GitHub Copilot / OpenCode Console / Kilo), "
        "all device-flow. Plain messages go to the agent.")


async def show_id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Your Telegram user ID is {update.effective_user.id}\n"
        "No .env needed: the first person who messages me becomes my owner automatically.")


async def dryrun_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = (context.args[0].lower() if getattr(context, "args", None) else "")
    await _agent_run(update, f"Set dry run {'on' if arg in ('on', '1', 'true') else 'off' if arg in ('off', '0', 'false') else 'status'} and tell me the state.")


async def gateway_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        await update.message.reply_text(f"Not authorized. Your id: {update.effective_user.id}")
        return
    await update.message.reply_text(
        "The web gateway page (/gateway) is served by `python -m bitunix_agent`'s HTTP API, "
        "which is not running in this merged process. You don't need it: use /login here for the "
        "OAuth providers (Codex / GitHub Copilot / OpenCode Console / Kilo), or in chat: "
        "'oauth login codex', 'oauth login copilot', 'oauth gateway add <base_url>'.")


async def on_text_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _agent_run(update, update.message.text)


async def on_plain_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _agent_run(update, update.message.text)


async def unknown_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        return
    await update.message.reply_text(
        "Unknown command. Just talk to me in plain language, /login for OAuth providers, "
        "/status · /positions · /help for agent commands.")


async def login_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        await update.message.reply_text(f"Not authorized. Your id: {update.effective_user.id}")
        return
    await telegram_oauth.login_menu(update, context)


async def codex_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        await update.message.reply_text(f"Not authorized. Your id: {update.effective_user.id}")
        return
    await telegram_oauth.codex_code_handler(update, context)


async def oauth_button_gated(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        try:
            await update.callback_query.answer("Not authorized", show_alert=True)
        except Exception:
            pass
        return
    await telegram_oauth.on_oauth_button(update, context)


async def logout_gated(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _caller_allowed(update):
        try:
            await update.callback_query.answer("Not authorized", show_alert=True)
        except Exception:
            pass
        return
    await telegram_oauth.on_logout(update, context)


async def health(request):
    return web.json_response({"ok": True, "providers": list(oauth.PROVIDERS.keys()),
                              "agent": _agent is not None, "agent_error": _agent_error or None})

async def kilo_client_metadata(request):
    # Kilo OAuth 2.1 CIMD: Kilo fetches this exact URL (the client_id) before any login flow.
    # Must stay reachable at the bot's public domain — without it Kilo refuses device/browser login.
    return web.json_response(oauth.kilo_client_metadata())

async def oauth_callback(request):
    q = parse_qs(urlparse(str(request.url)).query)
    code = q.get("code", [None])[0]
    state = q.get("state", [None])[0]
    error = q.get("error", [None])[0]
    if error:
        return web.Response(text=f"❌ Login failed: {error}", status=400)
    if not code or not state:
        return web.Response(text="❌ Missing code/state", status=400)
    try:
        # exchange_code routes by the pending file that owns this state (the old loop tried every
        # provider with every code and could burn a single-use code on the wrong token endpoint).
        user_id, prov = await oauth.exchange_code(state, code, q.get("client_id", [""])[0])
        return web.Response(text=f"✅ Logged in to {prov}! Go back to Telegram.", status=200)
    except Exception as e:
        return web.Response(text=f"❌ Login failed: {e}", status=400)

async def run_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/oauth/callback", oauth_callback)
    app.router.add_get("/oauth/client.json", kilo_client_metadata)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"Web server on 0.0.0.0:{PORT}")
    while True:
        await asyncio.sleep(3600)


def _build_tg_app():
    """The single Telegram application: standalone OAuth (/login, /codex, buttons)
    + full agent chat. Handler order matters: the catch-all TEXT/COMMAND
    agent handlers are registered LAST so specific commands win."""
    global _tg_app
    b = (Application.builder().token(TOKEN).connect_timeout(20).read_timeout(30).write_timeout(30).pool_timeout(20)
         .concurrent_updates(True))   # a chat call retrying a 429 for minutes must not block /login behind it
    b = b.get_updates_connect_timeout(20).get_updates_read_timeout(40)
    proxy = os.getenv("TELEGRAM_PROXY") or os.getenv("ALL_PROXY") or os.getenv("all_proxy")
    if proxy:
        b = b.proxy(proxy).get_updates_proxy(proxy)
    api_url = (os.getenv("TELEGRAM_API_URL") or "").rstrip("/")
    if api_url:
        b = b.base_url(f"{api_url}/bot").base_file_url(f"{api_url}/file/bot")
    app = b.build()
    # Standalone OAuth gateway surface (unchanged behavior, now allow-list gated)
    app.add_handler(CommandHandler("login", login_cmd))
    app.add_handler(CommandHandler("codex", codex_cmd))
    app.add_handler(CallbackQueryHandler(oauth_button_gated, pattern=r"^oauth_(login|models|models_page|back|refresh|pick_model|github_done|codex_done|opencode_done|kilo_done|hermes_done|codex_device|codex_browser|logout_menu)"))
    app.add_handler(CallbackQueryHandler(logout_gated, pattern=r"^oauth_logout:"))
    # Full agent surface (mirrors TelegramInterface commands)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", start_cmd))
    app.add_handler(CommandHandler("id", show_id_cmd))
    app.add_handler(CommandHandler("status", _cmd("Give me a short account overview: balance, positions with PnL, open orders.")))
    app.add_handler(CommandHandler("positions", _cmd("List my open positions with entry, mark, PnL, liq price and TP/SL.")))
    app.add_handler(CommandHandler("kill", _cmd("Turn the kill switch ON (pause new positions) and show risk status.")))
    app.add_handler(CommandHandler("dryrun", dryrun_cmd))
    app.add_handler(CommandHandler("reset", _cmd("/reset")))
    app.add_handler(CommandHandler("gateway", gateway_cmd))
    for c in ("set", "settings", "restart", "oauth"):
        app.add_handler(CommandHandler(c, on_text_cmd))
    # Catch-alls last: plain chat text -> agent; unknown /commands -> short help hint.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_plain_text))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_cmd))
    _tg_app = app
    return app


async def main():
    global _tg_ready
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN missing!")
        return
    # Web + Telegram FIRST, agent init in the background: awaiting Agent.start()
    # (market WS subscriptions etc.) before serving anything made the merged
    # deploy hang unhealthy, so Railway kept serving the old process.
    tg_app = _build_tg_app()
    await tg_app.initialize()
    await tg_app.bot.delete_webhook(drop_pending_updates=True)
    await tg_app.start()
    web_task = asyncio.create_task(run_web())
    # Durable /login tokens first (Neon read-back) — bounded so a slow DB cannot
    # hold polling hostage; on timeout the local file cache is used as before.
    try:
        await asyncio.wait_for(oauth.bootstrap_tokens_from_neon(), timeout=15)
    except Exception as e:
        print(f"OAuth bootstrap from Neon failed/timed out ({e}); using local token file.")
    await tg_app.updater.start_polling(drop_pending_updates=False)
    _tg_ready = True
    print("Bot started polling (merged: agent chat + /login OAuth menu)...")
    asyncio.create_task(_ensure_agent())   # logs loudly on failure; chat awaits the same task
    stop = asyncio.Event()
    try:
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, stop.set)
        loop.add_signal_handler(signal.SIGINT, stop.set)
    except (NotImplementedError, RuntimeError):
        pass
    try:
        while not stop.is_set():
            await asyncio.sleep(3600)
    finally:
        _tg_ready = False
        try:
            await oauth._flush_pending_saves()
        except Exception:
            pass
        web_task.cancel()
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
        if _agent is not None:
            try:
                await _agent.stop()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
