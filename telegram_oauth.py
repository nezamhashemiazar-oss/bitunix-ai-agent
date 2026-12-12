import os
from urllib.parse import urlparse, parse_qs
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
import oauth_gateway as oauth

# Public-domain callback — for GitHub (own OAuth app) and the generic providers ONLY.
# Codex NEVER uses this: its app is registered only for http://localhost:1455/auth/callback, and the
# Codex branches in on_oauth_button return before the generic path that uses this constant.
PUBLIC_CALLBACK_URI = os.getenv("OAUTH_REDIRECT_URI", "https://trad.jrockmachine.dpdns.org/oauth/callback")

GLASS_HEADER = (
    "╭─────────────────╮\n"
    "│  ✦  OAUTH LOGIN  ✦  │\n"
    "╰─────────────────╯\n\n"
    "Choose a provider — no API key needed.\n"
    "Your token is encrypted and stored in Neon.\n\n"
    "🟢 = logged in  ⚪ = not logged in"
)

async def login_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    logged = oauth.list_logged_in(user_id)
    default = oauth.get_default_provider(user_id)
    keyboard = []
    for pid, cfg in oauth.PROVIDERS.items():
        dot = "🟢" if pid in logged else "⚪"
        star = " ⭐ DEFAULT" if pid == default else ""
        keyboard.append([
            InlineKeyboardButton(f"{dot} {cfg['emoji']} {cfg['name']}{star}", callback_data=f"oauth_login:{pid}")
        ])
    keyboard.append([
        InlineKeyboardButton("📋 My Models", callback_data="oauth_models"),
        InlineKeyboardButton("🚪 Logout", callback_data="oauth_logout_menu"),
    ])
    keyboard.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="oauth_refresh"),
    ])
    reply_markup = InlineKeyboardMarkup(keyboard)
    text = GLASS_HEADER
    if default:
        text += f"\n\n⭐ Default provider: **{oauth.PROVIDERS[default]['name']}**"
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        except Exception:
            await update.callback_query.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")
    else:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

async def _edit(q, text, reply_markup=None):
    """Edit a callback message; if Markdown parsing chokes on a model name (underscores etc.), retry plain."""
    try:
        await q.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
    except Exception:
        await q.edit_message_text(text, reply_markup=reply_markup)


async def codex_code_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not context.args:
        await update.message.reply_text(
            "Usage: /codex PASTE_THE_FULL_REDIRECT_URL\n"
            "Paste the FULL callback URL from the address bar (…/auth/callback?code=...&state=...). "
            "Start it with /login -> Codex -> Browser login (legacy) — just the code also works there. "
            "Old dynamic 'Sign in with ChatGPT' callbacks cannot be redeemed by this server "
            "(they fail invalid_grant) — use Device code or Browser login instead.")
        return
    pasted = " ".join(context.args).strip()
    try:
        # Dispatches itself: dynamic sign-in pending -> dynamic exchange (needs the FULL url incl.
        # client_id), otherwise legacy manual exchange (bare code also works there).
        await oauth.exchange_codex_paste(user_id, pasted)
        await update.message.reply_text("✅ Logged in to Codex!\n\nNow do /login -> My Models")
    except Exception as e:
        await update.message.reply_text(f"❌ {e}")

MODELS_PAGE_SIZE = 20


async def _show_models_page(q, context, user_id, page):
    """One page of the model picker. The full list (chat-capable entries from the provider's
    /models endpoint for this token) lives in user_data; provider catalogues run to hundreds
    (OpenCode 84 chat of 118 total, Nous 412, Kilo 465) — previously silently cut to 20."""
    models = context.user_data.get("oauth_models") or []
    default = oauth.get_default_provider(user_id)
    if not models or not default:
        await _edit(q, "Session expired — tap **My Models** again.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")]]))
        return
    pages = max(1, (len(models) + MODELS_PAGE_SIZE - 1) // MODELS_PAGE_SIZE)
    page = min(max(0, int(page)), pages - 1)
    context.user_data["oauth_models_page"] = page
    start = page * MODELS_PAGE_SIZE
    shown = models[start:start + MODELS_PAGE_SIZE]
    kb = []
    for i, m in enumerate(shown):
        # callback_data is limited to 64 bytes by Telegram: send the INDEX, not the (long) model name.
        kb.append([InlineKeyboardButton(f"🤖 {m}"[:60], callback_data=f"oauth_pick_model:{start + i}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"oauth_models_page:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"oauth_models_page:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")])
    text = (f"✦ Models for **{default}** (page {page + 1}/{pages}, {len(models)} chat models):\n\n"
            + "\n".join(f"• `{m}`" for m in shown))
    await _edit(q, text, reply_markup=InlineKeyboardMarkup(kb))


async def on_oauth_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = q.from_user.id
    data = q.data
    if data == "oauth_refresh":
        await login_menu(update, context)
        return
    if data == "oauth_models":
        default = oauth.get_default_provider(user_id)
        if not default:
            await q.edit_message_text("Not logged in yet. Do /login first.")
            return
        models = await oauth.list_models_for_provider(user_id, default)
        if not models:
            await q.edit_message_text(f"Logged in to {default}, but could not list models.")
            return
        context.user_data["oauth_models"] = models
        await _show_models_page(q, context, user_id, 0)
        return
    if data.startswith("oauth_models_page:"):
        try:
            page = int(data.split(":", 1)[1])
        except Exception:
            page = 0
        await _show_models_page(q, context, user_id, page)
        return
    if data.startswith("oauth_pick_model:"):
        payload = data.split(":", 1)[1]
        models = context.user_data.get("oauth_models") or []
        try:
            model = models[int(payload)]
        except Exception:
            model = payload   # old-style button carrying the name itself
        all_tokens = oauth._load_all()
        all_tokens[f"{user_id}:default_model"] = model
        oauth._save_all(all_tokens)
        # Apply right away to the running agent too (otherwise it takes effect only
        # on the NEXT message, when the gateway->agent sync runs before the chat).
        applied = ""
        try:
            import main as _main
            agent = _main._agent
            if agent is not None:
                applied = " (applied to the running agent)"
                await _main._sync_gateway_tokens_to_agent(agent, user_id, force_default=True)
        except Exception:
            pass
        await _edit(q, f"✅ Default model set to:\n`{model}`{applied}")
        return
    if data == "oauth_github_done":
        try:
            res = await oauth.poll_github_device(user_id)
        except Exception as e:
            await _edit(q, f"❌ {e}")
            return
        if isinstance(res, dict) and res.get("pending"):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ I've approved it — Connect", callback_data="oauth_github_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q, "⏳ Still waiting for approval on GitHub. Approve the code, then tap Connect again.",
                        reply_markup=kb)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 My Models", callback_data="oauth_models")],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q, "✅ Logged in to GitHub Copilot!\n\nNow pick your default model:", reply_markup=kb)
        return
    if data == "oauth_hermes_done":
        try:
            res = await oauth.poll_hermes_device(user_id)
        except Exception as e:
            await _edit(q, f"❌ {e}")
            return
        if isinstance(res, dict) and res.get("pending"):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ I've connected Hermes — Connect", callback_data="oauth_hermes_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q, "⏳ Still waiting for the Hermes connection on the Nous Portal. "
                           "Approve it there, then tap Connect again.", reply_markup=kb)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 My Models", callback_data="oauth_models")],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q, "✅ Logged in to Hermes (Nous Research)!\n\nNow pick your default model:", reply_markup=kb)
        return
    if data == "oauth_kilo_done":
        try:
            res = await oauth.poll_kilo_device(user_id)
        except Exception as e:
            await _edit(q, f"❌ {e}")
            return
        if isinstance(res, dict) and res.get("pending"):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ I've entered the code — Connect", callback_data="oauth_kilo_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q, "⏳ Still waiting for approval on Kilo. Enter the code there, then tap Connect again.",
                        reply_markup=kb)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 My Models", callback_data="oauth_models")],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q, "✅ Logged in to Kilo Gateway!\n\nNow pick your default model:", reply_markup=kb)
        return
    if data == "oauth_opencode_done":
        try:
            res = await oauth.poll_opencode_device(user_id)
        except Exception as e:
            await _edit(q, f"❌ {e}")
            return
        if isinstance(res, dict) and res.get("pending"):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ I've entered the code — Connect", callback_data="oauth_opencode_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q, "⏳ Still waiting for approval on opencode.ai/console/device. "
                           "Enter the code there, then tap Connect again.", reply_markup=kb)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 My Models", callback_data="oauth_models")],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q, "✅ Logged in to OpenCode Console!\n\nNow pick your default model:", reply_markup=kb)
        return
    if data == "oauth_codex_done":
        try:
            res = await oauth.poll_codex_device(user_id)
        except Exception as e:
            await _edit(q, f"❌ {e}")
            return
        if isinstance(res, dict) and res.get("pending"):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ I've entered the code — Connect", callback_data="oauth_codex_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q, "⏳ Still waiting for approval on auth.openai.com/codex/device. "
                           "Enter the code there, then tap Connect again.", reply_markup=kb)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 My Models", callback_data="oauth_models")],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q, "✅ Logged in to Codex!\n\nNow pick your default model:", reply_markup=kb)
        return
    if data == "oauth_codex_browser":
        try:
            url = await oauth.start_codex_manual(user_id)
        except Exception as e:
            await _edit(q, f"❌ Codex browser login failed to start: {e}")
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔐 Open Codex Login", url=url)],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q,
                    "**Codex Browser Login (copy/paste)**\n\n"
                    "1. Tap **🔐 Open Codex Login** and sign in with ChatGPT\n"
                    "2. Browser lands on `http://localhost:1455/auth/callback?...` and may not load — **that's normal**\n"
                    "3. Copy the FULL URL from the address bar and send it here:\n"
                    "`/codex <pasted-url>`  (or just the code)",
                    reply_markup=kb)
        return
    if data == "oauth_codex_device":
        try:
            verify_url, user_code = await oauth.start_codex_device(user_id)
        except Exception as e:
            await _edit(q, f"❌ Codex device login could not start: {e}")
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔐 Open auth.openai.com/codex/device", url=verify_url)],
            [InlineKeyboardButton("✅ I've entered the code — Connect", callback_data="oauth_codex_done")],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await _edit(q,
                    "**Codex Login (device code)**\n\n"
                    "1. Tap **🔐 Open auth.openai.com/codex/device**\n"
                    f"2. Sign in and enter this code: `{user_code}`\n"
                    "3. Tap **✅ I've entered the code — Connect** below",
                    reply_markup=kb)
        return
    if data.startswith("oauth_login:"):
        provider = data.split(":", 1)[1]
        if provider == "codex":
            # Do NOT offer the dynamic 'Sign in with ChatGPT' flow here: its codes are bound to the
            # host/browser session that authorized them (OpenCode-local token sharing), so this server
            # bot can never redeem them — every such paste fails `invalid_grant` (seen live, 3x).
            # The two server-viable flows below both use the static Muse client and exchange
            # server-side: device code (no paste at all) and legacy browser (paste the callback).
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("⌨️ Device code (recommended)", callback_data="oauth_codex_device")],
                [InlineKeyboardButton("🌐 Browser login (paste callback)", callback_data="oauth_codex_browser")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q,
                        "**Log in to Codex (ChatGPT)**\n\n"
                        "Pick a way that works with this bot running on a server:\n\n"
                        "⌨️ **Device code** — tap below, sign in, and enter the short code shown. "
                        "Nothing long to copy.\n\n"
                        "🌐 **Browser login** — sign in in Chrome (not the Telegram in-app browser), "
                        "then copy the FULL `localhost:1455/auth/callback?...` URL from the address bar "
                        "and send it here as `/codex <pasted-url>`.\n\n"
                        "⚠️ Old 'Sign in with ChatGPT' links no longer work here: their codes can only "
                        "be redeemed by the same machine that authorized them, so pasting one only "
                        "returns `invalid_grant`. If you already have such a code, throw it away and "
                        "start again with one of the two options above.",
                        reply_markup=kb)
            return
        if provider == "kiro":
            # No dead-domain browser trips: Kiro has no third-party OAuth login (see PROVIDERS notes).
            reason = oauth.PROVIDERS[provider].get("unavailable_reason") or f"{oauth.PROVIDERS[provider]['name']} login is unavailable."
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q,
                        f"**{oauth.PROVIDERS[provider]['name']} — not available here**\n\n{reason}",
                        reply_markup=kb)
            return
        if provider == "hermes":
            # Hermes (Nous Research) = DEVICE flow at the Nous Portal (client hermes-cli):
            # user opens the manage-subscription page, taps Connect Hermes for the shown code,
            # bot polls and mints an inference agent key server-side.
            try:
                verify_url, user_code = await oauth.start_hermes_device(user_id)
            except Exception as e:
                await _edit(q, f"❌ Hermes device login could not start: {e}")
                return
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔐 Open Nous Portal — Connect Hermes", url=verify_url)],
                [InlineKeyboardButton("✅ I've connected Hermes — Connect", callback_data="oauth_hermes_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q,
                        "**Hermes (Nous Research) Login (device code)**\n\n"
                        "1. Tap **🔐 Open Nous Portal — Connect Hermes** and sign in to Nous\n"
                        f"2. Check it shows this code: `{user_code}` — then tap **Connect Hermes** there\n"
                        "3. Tap **✅ I've connected Hermes — Connect** below",
                        reply_markup=kb)
            return
        if provider == "kilo":
            # Kilo Gateway = DEVICE flow (OAuth 2.1 CIMD client hosted at /oauth/client.json on this
            # bot's public domain). The type-the-code page is used, not verification_uri_complete
            # (that link always requires a passkey step-up per Kilo docs).
            try:
                verify_url, user_code = await oauth.start_kilo_device(user_id)
            except Exception as e:
                await _edit(q, f"❌ Kilo device login could not start: {e}")
                return
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔐 Open Kilo device page", url=verify_url)],
                [InlineKeyboardButton("✅ I've entered the code — Connect", callback_data="oauth_kilo_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q,
                        "**Kilo Gateway Login (device code)**\n\n"
                        "1. Tap **🔐 Open Kilo device page**, sign in to Kilo and approve\n"
                        f"2. Enter this code: `{user_code}`\n"
                        "3. Tap **✅ I've entered the code — Connect** below",
                        reply_markup=kb)
            return
        if provider == "opencode":
            # OpenCode Console = DEVICE flow (opencode-cli client). There is no
            # opencode.ai/oauth/authorize page (404) — never send users to the generic browser flow.
            try:
                verify_url, user_code = await oauth.start_opencode_device(user_id)
            except Exception as e:
                await _edit(q, f"❌ OpenCode device login could not start: {e}")
                return
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔐 Open opencode.ai device page", url=verify_url)],
                [InlineKeyboardButton("✅ I've entered the code — Connect", callback_data="oauth_opencode_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q,
                        "**OpenCode Console Login (device code)**\n\n"
                        "1. Tap **🔐 Open opencode.ai device page** and sign in to OpenCode Console\n"
                        f"2. Enter this code: `{user_code}`\n"
                        "3. Tap **✅ I've entered the code — Connect** below",
                        reply_markup=kb)
            return
        if provider == "github":
            if oauth.PROVIDERS["github"].get("own_app"):
                # User's OWN GitHub OAuth app (GITHUB_CLIENT_ID/SECRET in .env): browser flow back to
                # OUR public domain callback — that registration is theirs, so the domain is correct.
                url, _state = oauth.start_login(user_id, provider, PUBLIC_CALLBACK_URI)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔐 Login with GitHub", url=url)],
                    [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
                ])
                await q.edit_message_text(
                    "Click below to login with **GitHub** (returns to this bot's domain callback).",
                    reply_markup=kb, parse_mode="Markdown")
                return
            # Default: Copilot DEVICE flow with the built-in public client id — no GITHUB_CLIENT_ID/SECRET in .env.
            try:
                verify_url, user_code = await oauth.start_github_device(user_id)
            except Exception as e:
                await q.edit_message_text(f"❌ GitHub Copilot login failed to start: {e}")
                return
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔐 Open GitHub to approve", url=verify_url)],
                [InlineKeyboardButton("✅ I've approved it — Connect", callback_data="oauth_github_done")],
                [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
            ])
            await _edit(q,
                        "**GitHub Copilot Login (device flow — no client id in .env)**\n\n"
                        "1. Tap **🔐 Open GitHub to approve**\n"
                        f"2. Enter this code: `{user_code}`\n"
                        "3. Tap **✅ I've approved it — Connect** below",
                        reply_markup=kb)
            return
        url, state = oauth.start_login(user_id, provider, PUBLIC_CALLBACK_URI)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🔐 Login with {oauth.PROVIDERS[provider]['name']}", url=url)],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await q.edit_message_text(
            f"Click below to login with **{oauth.PROVIDERS[provider]['name']}**.",
            reply_markup=kb,
            parse_mode="Markdown",
        )
        return
    if data == "oauth_back":
        await login_menu(update, context)
        return
    if data == "oauth_logout_menu":
        logged = oauth.list_logged_in(user_id)
        if not logged:
            await q.edit_message_text("Nothing to logout.")
            return
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"Logout {oauth.PROVIDERS[p]['name']}", callback_data=f"oauth_logout:{p}")] for p in logged]
            + [[InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")]]
        )
        await q.edit_message_text("Choose provider to logout:", reply_markup=kb)
        return

async def on_logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    provider = q.data.split(":", 1)[1]
    oauth.logout(q.from_user.id, provider)
    await login_menu(update, context)
