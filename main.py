import os
import asyncio
import signal
from urllib.parse import parse_qs, urlparse
from aiohttp import web
from telegram import Update
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
import oauth_gateway as oauth
from telegram_oauth import login_menu, on_oauth_button, on_logout, codex_code_handler

# Standalone OAuth gateway bot (/login menu only) — NOT the deployed entrypoint.
# Production/Railway runs `python -m bitunix_agent` (see Procfile/railway.json): the full
# agent owns Telegram chat there. Run this file only as an alternative gateway dashboard,
# and never alongside the agent with the same bot token (they would fight over updates).
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
PORT = int(os.getenv("PORT", "8000"))

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Hi! Do /login to connect Codex / GitHub / OpenCode Console / Kilo / Hermes.")

async def kilo_client_metadata(request):
    # Kilo OAuth 2.1 CIMD: Kilo fetches this exact URL (the client_id) before any login flow.
    # Must stay reachable at the bot's public domain — without it Kilo refuses device/browser login.
    return web.json_response(oauth.kilo_client_metadata())

async def health(request):
    return web.json_response({"ok": True, "providers": list(oauth.PROVIDERS.keys())})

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

async def main():
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN missing!")
        return
    tg_app = Application.builder().token(TOKEN).build()
    tg_app.add_handler(CommandHandler("start", start_cmd))
    tg_app.add_handler(CommandHandler("login", login_menu))
    tg_app.add_handler(CommandHandler("codex", codex_code_handler))
    tg_app.add_handler(CallbackQueryHandler(on_oauth_button, pattern=r"^oauth_(login|models|models_page|back|refresh|pick_model|github_done|codex_done|opencode_done|kilo_done|hermes_done|codex_device|codex_browser|logout_menu)"))
    tg_app.add_handler(CallbackQueryHandler(on_logout, pattern=r"^oauth_logout:"))
    await tg_app.initialize()
    await tg_app.bot.delete_webhook(drop_pending_updates=True)
    await tg_app.start()
    print("Bot started polling...")
    web_task = asyncio.create_task(run_web())
    # Durable /login tokens first (Neon read-back) — bounded, local file is the fallback cache.
    try:
        await asyncio.wait_for(oauth.bootstrap_tokens_from_neon(), timeout=15)
    except Exception as e:
        print(f"OAuth bootstrap from Neon failed/timed out ({e}); using local token file.")
    await tg_app.updater.start_polling(drop_pending_updates=False)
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
        try:
            await oauth._flush_pending_saves()
        except Exception:
            pass
        web_task.cancel()
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()

if __name__ == "__main__":
    asyncio.run(main())
