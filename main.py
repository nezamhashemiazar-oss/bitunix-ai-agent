import sys, pathlib
print("=== START main.py ===", flush=True)
print("CWD:", pathlib.Path.cwd(), flush=True)
print("ROOT FILES:", sorted([p.name for p in pathlib.Path(".").glob("*.py")]), flush=True)
print("AGENT FILES:", sorted([p.name for p in pathlib.Path("bitunix_agent").glob("*.py")]) if pathlib.Path("bitunix_agent").exists() else "no bitunix_agent folder", flush=True)

import os, threading
from dotenv import load_dotenv
load_dotenv()
from telegram.ext import Application, CommandHandler, CallbackQueryHandler
import telegram_oauth, oauth_gateway as oauth
from bitunix_agent.agent.llm import LLM
import uvicorn

def run_callback():
    import oauth_callback
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(oauth_callback.app, host="0.0.0.0", port=port)

async def make_llm_for_user(user_id: int):
    tok = await oauth.get_valid_token(user_id)
    if not tok: raise RuntimeError("Not logged in. Send /login in Telegram.")
    provider = oauth.get_default_provider(user_id)
    model = oauth._load_all().get(f"{user_id}:default_model", "")
    base_map = {"codex": "https://chatgpt.com/backend-api/codex", "github": "https://models.github.ai/inference", "kilo": oauth.PROVIDERS["kilo"]["api_base"], "kiro": oauth.PROVIDERS["kiro"]["api_base"], "hermes": oauth.PROVIDERS["hermes"]["api_base"]}
    return LLM(provider="custom", api_key=tok["access_token"], model=model or "auto", base_url=base_map[provider])

async def start(update, context):
    await update.message.reply_text("Hi! Send /login to connect Codex / GitHub / Kilo / Kiro / Hermes with OAuth, then just chat.")

def main():
    threading.Thread(target=run_callback, daemon=True).start()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("login", telegram_oauth.login_menu))
    app.add_handler(CallbackQueryHandler(telegram_oauth.on_oauth_button, pattern=r"^oauth_(login|models|back|refresh|pick_model|logout_menu|codex_check)"))
    app.add_handler(CallbackQueryHandler(telegram_oauth.on_logout, pattern=r"^oauth_logout:"))
    print("Bot running. Send /login in Telegram.")
    app.run_polling()

if __name__ == "__main__":
    main()
