"""Telegram interface (python-telegram-bot v21+). Only whitelisted user ids can talk to the agent."""
from __future__ import annotations

import asyncio
import secrets
import time
import logging
import os

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger("bitunix.telegram")

HELP = ("Talk to me in plain language, e.g.\n"
        "• long BTC 100 USDT margin 10x, SL 2%, TP 4%\n"
        "• analyze ETH on 4h\n• close half my SOL\n• alert me if BTC hits 70000\n"
        "• every hour, scan funding and tell me extremes\n\n"
        "/status  account overview\n/positions  open positions\n/dryrun on|off\n/kill  pause new trades\n/reset  new conversation\n"
        "/gateway  web login with Telegram + Add Connection (Codex/Copilot/gateway brains, no client id in .env)\n"
        "oauth login codex   connect a ChatGPT/Codex subscription right here (no key/client id needed)")


def chunks(text: str, n: int = 4000):
    for i in range(0, len(text), n):
        yield text[i:i + n]


class TelegramInterface:
    def __init__(self, agent, token: str, allowed: list[str], proxy: str | None = None, api_url: str | None = None):
        self.agent = agent
        self.allowed = set(allowed)
        self.ready = False
        self._new_owner: str | None = None      # telegram id just claimed as owner (first-ever user), told once in _run/start
        self._last_poll_err = 0.0
        self._task: asyncio.Task | None = None
        # Exposed at GET / (health) so "bot is silent" can be diagnosed from outside without logs.
        self.status: dict = {"ready": False, "username": "", "last_error": "", "last_error_at": 0.0,
                             "conflict": False, "allowed_users": len(self.allowed), "proxy": "", "api_url": "",
                             "mode": "polling"}
        # Another copy polling the same bot token keeps stealing updates (Conflict) and the bot
        # looks dead. If that persists, take over deterministically via webhook on our public URL.
        self.webhook_path = "/telegram/webhook"
        self.webhook_secret = secrets.token_urlsafe(32)
        self.webhook_active = False
        self._conflicts: list[float] = []
        self._switching = False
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
        self.status.update(proxy=proxy or "", api_url=api_url or "")
        self.app = b.build()
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("help", self.start))
        self.app.add_handler(CommandHandler("id", self.show_id))
        self.app.add_handler(CommandHandler("status", self.cmd("Give me a short account overview: balance, positions with PnL, open orders.")))
        self.app.add_handler(CommandHandler("positions", self.cmd("List my open positions with entry, mark, PnL, liq price and TP/SL.")))
        self.app.add_handler(CommandHandler("kill", self.cmd("Turn the kill switch ON (pause new positions) and show risk status.")))
        self.app.add_handler(CommandHandler("dryrun", self.dryrun))
        self.app.add_handler(CommandHandler("reset", self.cmd("/reset")))
        self.app.add_handler(CommandHandler("gateway", self.gateway_link))
        self.app.add_handler(CommandHandler("login", self.gateway_link))
        for c in ("set", "settings", "restart", "oauth"):
            self.app.add_handler(CommandHandler(c, self.on_text))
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
        owner_note = ""
        if getattr(self, "_new_owner", None):
            owner_note = f"You're my owner now (Telegram id {self._new_owner}) — saved automatically, no .env needed. Only you can use me.\n\n"
            self._new_owner = None
        await update.message.reply_text(f"{self.agent.settings.agent_name} online.\n\n{owner_note}{HELP}")

    async def show_id(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        await update.message.reply_text(
            f"Your Telegram user ID is {uid}\n"
            "No .env needed: the first person who messages me (or logs in at /gateway with Telegram) becomes my owner automatically.")

    def _gateway_url(self) -> str:
        s = self.agent.settings
        url = (getattr(s, "public_url", "") or os.getenv("PUBLIC_URL") or "").strip().rstrip("/")
        if not url and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
            url = f"https://{os.getenv('RAILWAY_PUBLIC_DOMAIN')}"
        return f"{url}/gateway" if url else ""

    async def gateway_link(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        """Telegram OAuth = the Login Widget on the web gateway: the same Telegram account, verified with this
        bot's token — no Telegram client_id/secret to create or paste into .env."""
        if not self.ok(update):
            await update.message.reply_text(f"Not authorized. Your id: {update.effective_user.id}")
            return
        url = self._gateway_url()
        if url:
            await update.message.reply_text(
                f"Web gateway (login with Telegram + Add Connection buttons for Codex/Copilot/gateway — no client ids in .env):\n{url}\n\n"
                "Or stay here: 'oauth login codex' / 'oauth login copilot' / 'oauth gateway add <base_url>'.")
        else:
            await update.message.reply_text(
                "The web gateway runs on this agent's HTTP API (API_HOST/API_PORT). To get a Telegram-login link, "
                "set PUBLIC_URL=https://your-domain (Railway: your public domain works automatically) and restart.\n"
                "Meanwhile, right here: 'oauth login codex', 'oauth login copilot', or 'oauth gateway add <base_url>'.")

    def cmd(self, prompt: str):
        async def h(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
            await self._run(update, prompt)
        return h

    async def dryrun(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        arg = (ctx.args[0].lower() if ctx.args else "")
        await self._run(update, f"Set dry run {'on' if arg in ('on', '1', 'true') else 'off' if arg in ('off', '0', 'false') else 'status'} and tell me the state.")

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
        name = type(e).__name__
        is_conflict = name == "Conflict" or "conflict" in str(e).lower() or "terminated by other" in str(e).lower()
        self.status.update(last_error=f"{name}: {str(e)[:200]}", last_error_at=now, conflict=is_conflict)
        if is_conflict and not self.webhook_active:
            self._conflicts = [t for t in self._conflicts if now - t < 120] + [now]
            if len(self._conflicts) >= 3 and not self._switching:
                try:
                    asyncio.get_running_loop().create_task(self._switch_to_webhook())
                except RuntimeError:
                    pass
        if now - getattr(self, "_last_poll_err", 0) < 60:
            return
        self._last_poll_err = now
        if type(e).__name__ == "Conflict":
            print("Telegram: this bot token is running in TWO places (e.g. Railway and Termux). "
                  "Only one can receive messages. Stop the other copy, or give each its own bot token.")
        else:
            print(f"Telegram: connection hiccup ({type(e).__name__}). Retrying automatically.")

    def _public_base(self) -> str:
        """This deployment's public origin for the webhook (Railway domain first-class)."""
        for raw in (os.getenv("PUBLIC_URL", ""),
                    (f"https://{os.getenv('RAILWAY_PUBLIC_DOMAIN')}" if os.getenv("RAILWAY_PUBLIC_DOMAIN") else ""),
                    os.getenv("OAUTH_REDIRECT_URI", "")):
            u = (raw or "").strip().rstrip("/")
            if u.endswith("/oauth/callback"):
                u = u[: -len("/oauth/callback")].rstrip("/")
            if u and not u.startswith(("http://", "https://")):
                u = "https://" + u
            if u:
                return u
        return ""

    async def _switch_to_webhook(self):
        """Conflict takeover: stop polling, register OUR public URL as the webhook. Telegram then
        delivers updates here; any other poller gets 409 and can no longer steal them."""
        if self._switching or self.webhook_active:
            return
        base = self._public_base()
        if not base:
            log.warning("telegram conflict but no public URL to switch to webhook")
            return
        self._switching = True
        try:
            try:
                await self.app.updater.stop()
            except Exception:
                pass
            await self.app.bot.set_webhook(
                f"{base}{self.webhook_path}", secret_token=self.webhook_secret,
                drop_pending_updates=True)
            self.webhook_active = True
            self.status.update(mode="webhook", conflict=False, last_error="", ready=True,
                               webhook_url=f"{base}{self.webhook_path}")
            print(f"Telegram: another copy kept polling this token (Conflict) -> switched to webhook "
                  f"{base}{self.webhook_path}. Stop the other copy when you can.")
        except Exception as e:
            log.warning("webhook takeover failed: %s", e)
            self.status.update(last_error=f"webhook takeover failed: {str(e)[:200]}")
        finally:
            self._switching = False

    async def feed_update(self, payload: dict) -> bool:
        """Hand one webhook update to the Application's queue (the HTTP API route calls this)."""
        if not self.webhook_active:
            return False
        try:
            update = Update.de_json(payload, self.app.bot)
        except Exception:
            return False
        if update is None:
            return False
        await self.app.update_queue.put(update)
        return True

    async def _connect_forever(self):
        delay = 5
        while not self.ready:
            try:
                await self.app.initialize()
                await self.app.start()
                # A webhook left by a previous run (or a takeover) blocks getUpdates with 409.
                try:
                    await self.app.bot.delete_webhook(drop_pending_updates=True)
                except Exception:
                    pass
                await self.app.updater.start_polling(drop_pending_updates=True, error_callback=self._poll_error)
                self.ready = True
                me = self.app.bot.username
                self.status.update(ready=True, username=me or "", last_error="")
                print(f"Telegram: connected as @{me}")
                log.info("telegram polling as @%s", me)
            except Exception as e:
                name = type(e).__name__
                self.status.update(ready=False, last_error=f"{name}: {str(e)[:200]}", last_error_at=time.time())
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
        self.status.update(ready=False)
        if self._task and not self._task.done():
            self._task.cancel()
        if not self.ready:
            return
        for step in (self.app.updater.stop, self.app.stop, self.app.shutdown):
            try:
                await step()
            except Exception:
                pass
