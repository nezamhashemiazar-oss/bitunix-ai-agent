import os, asyncio
from urllib.parse import parse_qs, urlparse
from aiohttp import web
from telegram import Update
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
import oauth_gateway as oauth
from telegram_oauth import login_menu, on_oauth_button, on_logout, codex_code_handler

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
PORT = int(os.getenv("PORT", "8000"))

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Hi! Do /login to connect Codex / GitHub / Opencode / Kilo / Kiro / Hermes with OAuth.\n\nFor Codex on Railway: /login -> Codex -> login -> copy code -> /codex CODE")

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
    # Figure provider from pending files - try each provider's pending
    # handle_callback finds pending by state
    for provider in oauth.PROVIDERS:
        if provider == "codex":
            continue  # Codex uses manual /codex, not callback
        try:
            user_id, prov = await oauth.handle_callback(provider, code, state)
            return web.Response(text=f"✅ Logged in to {prov}! Go back to Telegram and do /login -> My Models", status=200)
        except Exception as e:
            # Try next provider, only fail if none matched
            last_err = e
            continue
    return web.Response(text=f"❌ Login failed: {last_err}", status=400)

async def run_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/oauth/callback", oauth_callback)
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
    # Delete any webhook - polling mode for Railway
    tg_app = Application.builder().token(TOKEN).build()
    tg_app.add_handler(CommandHandler("start", start_cmd))
    tg_app.add_handler(CommandHandler("login", login_menu))
    tg_app.add_handler(CommandHandler("codex", codex_code_handler))
    tg_app.add_handler(CallbackQueryHandler(on_oauth_button, pattern=r"^oauth_(login|models|back|refresh|pick_model|logout_menu)"))
    tg_app.add_handler(CallbackQueryHandler(on_logout, pattern=r"^oauth_logout:"))
    await tg_app.initialize()
    await tg_app.bot.delete_webhook(drop_pending_updates=True)
    await tg_app.start()
    print("Bot started polling...")
    web_task = asyncio.create_task(run_web())
    await tg_app.updater.start_polling(drop_pending_updates=False)
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    finally:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()

if __name__ == "__main__":
    asyncio.run(main())
