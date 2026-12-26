"""Telegram interface (python-telegram-bot v21+). Only whitelisted user ids can talk to the agent."""
from __future__ import annotations

import asyncio
import time
import logging
import os

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Update, WebAppInfo
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from ..agent.core import COMMANDS
from .webapp import public_url

log = logging.getLogger("bitunix.telegram")

HELP = ("Talk to me in plain language, e.g.\n"
        "• long BTC 100 USDT margin 10x, SL 2%, TP 4%\n"
        "• analyze ETH on 4h\n• close half my SOL\n• alert me if BTC hits 70000\n"
        "• every hour, scan funding and tell me extremes\n\n"
        "Tap the ≡ menu button (bottom left) for every command — they answer from live state, no guessing:\n"
        "/status /positions /scanner /tasks /risk /margin /be /trailing /stop /resume /help")


def chunks(text: str, n: int = 4000):
    for i in range(0, len(text), n):
        yield text[i:i + n]


class TelegramInterface:
    def __init__(self, agent, token: str, allowed: list[str], proxy: str | None = None, api_url: str | None = None):
        self.agent = agent
        self.allowed = set(allowed)
        self.ready = False
        self._task: asyncio.Task | None = None
        b = Application.builder().token(token).connect_timeout(20).read_timeout(30).write_timeout(30).pool_timeout(20)
        b = b.get_updates_connect_timeout(20).get_updates_read_timeout(40)
        # Telegram is filtered in some countries: route it through a proxy (http://, https:// or socks5://)
        proxy = proxy or os.getenv("TELEGRAM_PROXY") or os.getenv("ALL_PROXY") or os.getenv("all_proxy") \
            or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
        if proxy:
            b = b.proxy(proxy).get_updates_proxy(proxy)
        # ...or through a Telegram API mirror (e.g. your own Cloudflare Worker): TELEGRAM_API_URL=https://my-mirror.example
        api_url = (api_url or os.getenv("TELEGRAM_API_URL") or "").rstrip("/")
        if api_url:
            b = b.base_url(f"{api_url}/bot").base_file_url(f"{api_url}/file/bot")
        self.proxy, self.api_url = proxy, api_url
        self.app = b.build()
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("help", self.start))
        self.app.add_handler(CommandHandler("id", self.show_id))
        self.app.add_handler(CommandHandler("app", self.open_app))
        self.app.add_handler(CommandHandler("status", self.cmd("/status")))
        self.app.add_handler(CommandHandler("positions", self.cmd("/positions")))
        self.app.add_handler(CommandHandler("kill", self.cmd("/kill")))
        self.app.add_handler(CommandHandler("dryrun", self.dryrun))
        self.app.add_handler(CommandHandler("reset", self.cmd("/reset")))
        for c in ("set", "settings", "restart"):
            self.app.add_handler(CommandHandler(c, self.on_text))
        # every other menu command goes through the agent's deterministic _local_command handling
        handled = {"start", "help", "app", "id", "status", "positions", "kill", "dryrun", "reset", "set", "settings", "restart"}
        for name, _desc in COMMANDS:
            if name not in handled:
                self.app.add_handler(CommandHandler(name, self.on_text))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        agent.add_notifier(self.notify)

    def ok(self, update: Update) -> bool:
        uid = str(update.effective_user.id)
        allowed = set(self.agent.settings.telegram_allowed_users) or self.allowed
        if not allowed:
            # No allow-list yet: the first person who talks to the bot becomes its owner (saved; no .env needed).
            self.agent.store.set("TELEGRAM_ALLOWED_USER_IDS", uid)
            self.agent.reload_settings("TELEGRAM_ALLOWED_USER_IDS")
            self.allowed = {uid}
            self._new_owner = uid
            return True
        if uid not in allowed:
            log.warning("blocked telegram user %s", uid)
            return False
        return True

    async def start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.ok(update):
            await update.message.reply_text(f"Not authorized. Your id: {update.effective_user.id}")
            return
        self.agent.db.register_chat(f"tg:{update.effective_chat.id}", "telegram", str(update.effective_chat.id))
        await update.message.reply_text(f"{self.agent.settings.agent_name} online.\n\n{HELP}")

    async def open_app(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self.ok(update):
            return
        url = public_url()
        if not url:
            await update.message.reply_text(
                "The web app needs a public https address. On Railway: Settings > Networking > Generate Domain "
                "(then restart), or set WEBAPP_URL=https://your-domain/app.")
            return
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📈 Open web app", web_app=WebAppInfo(url=url))]])
        await update.message.reply_text(f"Live chart, positions, orders and signals.\nIn a browser: {url}", reply_markup=kb)

    async def show_id(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        await update.message.reply_text(f"Your Telegram user ID is {uid}\nPut it in .env as TELEGRAM_ALLOWED_USER_IDS={uid}")

    def cmd(self, prompt: str):
        async def h(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
            await self._run(update, prompt)
        return h

    async def dryrun(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        arg = (ctx.args[0].lower() if ctx.args else "")
        await self._run(update, f"/dryrun {arg}".strip())

    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await self._run(update, update.message.text)

    async def _run(self, update: Update, text: str):
        if not self.ok(update):
            return
        chat_id = f"tg:{update.effective_chat.id}"
        self.agent.db.register_chat(chat_id, "telegram", str(update.effective_chat.id))
        await update.effective_chat.send_action(ChatAction.TYPING)

        async def progress(_names):
            await update.effective_chat.send_action(ChatAction.TYPING)
        reply = await self.agent.chat(chat_id, text, progress)
        if getattr(self, "_new_owner", None):
            reply = f"You're my owner now (Telegram id {self._new_owner}). Only you can use me.\n\n" + reply
            self._new_owner = None
        for part in chunks(reply):
            await update.message.reply_text(part)

    async def notify(self, chat_id: str, text: str):
        if not chat_id.startswith("tg:") or not self.ready:
            return
        for part in chunks(text):
            try:
                await self.app.bot.send_message(chat_id=int(chat_id[3:]), text=part)
            except Exception as e:
                log.warning("telegram notify failed: %s", e)

    def _poll_error(self, e: Exception):
        """Polling errors are retried by the library; print a short, useful line instead of a traceback."""
        now = time.time()
        if now - getattr(self, "_last_poll_err", 0) < 60:
            return
        self._last_poll_err = now
        if type(e).__name__ == "Conflict":
            print("Telegram: this bot token is running in TWO places (e.g. Railway and Termux). "
                  "Only one can receive messages. Stop the other copy, or give each its own bot token.")
        else:
            print(f"Telegram: connection hiccup ({type(e).__name__}). Retrying automatically.")

    async def _connect_forever(self):
        delay = 5
        while not self.ready:
            try:
                await self.app.initialize()
                await self.app.start()
                await self.app.updater.start_polling(drop_pending_updates=True, error_callback=self._poll_error)
                try:
                    await self.app.bot.set_my_commands([BotCommand(n, d) for n, d in COMMANDS])
                except Exception as e:  # noqa: BLE001 - the menu is a nicety; polling must not die for it
                    log.warning("set_my_commands failed: %s", e)
                url = public_url()
                if url and (os.getenv("WEBAPP_MENU_BUTTON") or "").lower() in ("1", "on", "true", "yes"):
                    # opt-in: the bottom-left menu button opens the Mini App (replaces the ≡ command list button)
                    try:
                        await self.app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="App", web_app=WebAppInfo(url=url)))
                    except Exception as e:  # noqa: BLE001
                        log.warning("set_chat_menu_button failed: %s", e)
                self.ready = True
                me = self.app.bot.username
                print(f"Telegram: connected as @{me}")
                log.info("telegram polling as @%s", me)
            except Exception as e:
                name = type(e).__name__
                if name == "InvalidToken":
                    print("Telegram: TELEGRAM_BOT_TOKEN is wrong (check it with @BotFather). Other interfaces keep running.")
                    return
                print(f"Telegram: can't reach api.telegram.org ({name}: {e}). Retrying in {delay}s. "
                      "If Telegram is filtered on your network, set TELEGRAM_PROXY=socks5://127.0.0.1:10808 "
                      "(your VPN app's local proxy) or TELEGRAM_API_URL in .env.")
                try:
                    await self.app.shutdown()
                except Exception:
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)

    async def run(self):
        """Never blocks or crashes the agent: connects in the background and keeps retrying."""
        self._task = asyncio.create_task(self._connect_forever())

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
        if not self.ready:
            return
        for step in (self.app.updater.stop, self.app.stop, self.app.shutdown):
            try:
                await step()
            except Exception:
                pass
