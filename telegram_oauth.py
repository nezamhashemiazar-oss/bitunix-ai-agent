import os
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
import oauth_gateway as oauth

REDIRECT_URI = os.getenv("OAUTH_REDIRECT_URI", "https://trad.jrockmachine.dpdns.org/oauth/callback")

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

async def codex_code_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not context.args:
        await update.message.reply_text("Usage: /codex PASTE_CODE_HERE\n\nCopy code=... from localhost URL after login.\nExample: /codex AbC123xyz")
        return
    code = context.args[0].strip()
    # If user pasted full URL, extract code=
    if "code=" in code:
        from urllib.parse import urlparse, parse_qs
        try:
            q = parse_qs(urlparse(code).query)
            if "code" in q:
                code = q["code"][0]
        except Exception:
            pass
    try:
        await oauth.exchange_codex_manual(user_id, code)
        await update.message.reply_text("✅ Logged in to Codex!\n\nNow do /login -> My Models to pick GPT-5 / GPT-6 / Luna.")
    except Exception as e:
        await update.message.reply_text(f"❌ {e}\n\nMake sure you did /login -> Codex first, and pasted ONLY the code (not full URL).")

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
            await q.edit_message_text(f"Logged in to {default}, but could not list models. Try again.")
            return
        kb = []
        for m in models[:20]:
            kb.append([InlineKeyboardButton(f"🤖 {m}", callback_data=f"oauth_pick_model:{m}")])
        kb.append([InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")])
        await q.edit_message_text(
            f"✦ Models for **{default}** — tap to set as default:\n\n" + "\n".join(f"• `{m}`" for m in models[:20]),
            reply_markup=InlineKeyboardMarkup(kb),
            parse_mode="Markdown"
        )
        return

    if data.startswith("oauth_pick_model:"):
        model = data.split(":", 1)[1]
        all_tokens = oauth._load_all()
        all_tokens[f"{user_id}:default_model"] = model
        oauth._save_all(all_tokens)
        await q.edit_message_text(f"✅ Default model set to:\n`{model}`\n\nSaved - survives redeploys.", parse_mode="Markdown")
        return

    if data.startswith("oauth_login:"):
        provider = data.split(":", 1)[1]
        # CODEX - Manual PKCE copy/paste, no device flow, no custom redirect
        if provider == "codex":
            try:
                url = await oauth.start_codex_manual(user_id)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔐 Open Codex Login", url=url)],
                    [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
                ])
                await q.edit_message_text(
                    "**Codex Login (Railway - Copy/Paste)**\n\n"
                    "1. Tap **🔐 Open Codex Login**\n"
                    "2. Login with ChatGPT\n"
                    "3. Browser will try to open `localhost:1455` and fail - **that's normal**\n"
                    "4. Copy the `code=...` from the URL bar\n"
                    "   Example: `http://localhost:1455/auth/callback?code=AbC123...&state=...`\n"
                    "   Copy ONLY the part after `code=` and before `&`\n"
                    "5. Send it here like this:\n"
                    "`/codex AbC123...`\n\n"
                    "Bot will exchange it and save your token.",
                    reply_markup=kb,
                    parse_mode="Markdown"
                )
            except Exception as e:
                await q.edit_message_text(f"❌ Codex login failed to start: {e}")
            return
        # ALL OTHER PROVIDERS - normal redirect with your Railway domain
        url, state = oauth.start_login(user_id, provider, REDIRECT_URI)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🔐 Login with {oauth.PROVIDERS[provider]['name']}", url=url)],
            [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
        ])
        await q.edit_message_text(
            f"Click below to login with **{oauth.PROVIDERS[provider]['name']}**.\n\n"
            "After you approve, you'll be redirected back and your token will be saved.\n"
            "Then come back here and tap **My Models**.",
            reply_markup=kb,
            parse_mode="Markdown"
        )
        return

    if data == "oauth_back":
        await login_menu(update, context)
        return

    if data == "oauth_logout_menu":
        logged = oauth.list_logged_in(user_id)
        if not logged:
            await q.edit_message_text("Nothing to logout, you're not logged in.")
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
    await q.answer(f"Logged out from {provider}")
    await login_menu(update, context)
