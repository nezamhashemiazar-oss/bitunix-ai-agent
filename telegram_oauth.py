import os
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
import oauth_gateway as oauth

REDIRECT_URI = os.getenv("OAUTH_REDIRECT_URI", "https://bot.yourdomain.com/oauth/callback")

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
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
    else:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="Markdown")

async def on_oauth_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = q.from_user.id
    data = q.data

    # --- Refresh ---
    if data == "oauth_refresh":
        await login_menu(update, context)
        return

    # --- Codex Device Flow Check ---
    if data == "oauth_codex_check":
        try:
            tok = await oauth.poll_codex_device(user_id)
            if tok is None:
                await q.answer("Still waiting... approve in browser first", show_alert=True)
                return
            await q.edit_message_text(
                "✅ Logged in to **Codex**!\n\nNow tap **My Models** to pick GPT-5 / GPT-6 / Luna.",
                parse_mode="Markdown"
            )
        except Exception as e:
            await q.edit_message_text(f"❌ {e}\n\nStart again with /login")
        return

    # --- My Models ---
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

    # --- Pick Model ---
    if data.startswith("oauth_pick_model:"):
        model = data.split(":", 1)[1]
        all_tokens = oauth._load_all()
        all_tokens[f"{user_id}:default_model"] = model
        oauth._save_all(all_tokens)
        await q.edit_message_text(
            f"✅ Default model set to:\n`{model}`\n\nSaved in Neon - survives redeploys.",
            parse_mode="Markdown"
        )
        return

    # --- Login ---
    if data.startswith("oauth_login:"):
        provider = data.split(":", 1)[1]

        # CODEX ON RAILWAY: Device Flow, no redirect_uri - fixes invalid_authorize_client
        if provider == "codex":
            try:
                dev = await oauth.start_codex_device(user_id)
                verify_url = dev.get("verification_uri_complete") or dev.get("verification_uri") or "https://auth.openai.com/activate"
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"🔐 Open Codex Login - Code: {dev['user_code']}", url=verify_url)],
                    [InlineKeyboardButton("✅ I Approved - Check Login", callback_data="oauth_codex_check")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="oauth_back")],
                ])
                await q.edit_message_text(
                    f"**Codex Login (Railway)**\n\n"
                    f"1. Tap the button below\n"
                    f"2. Login with ChatGPT\n"
                    f"3. Enter code if asked: `{dev['user_code']}`\n"
                    f"4. Come back here and tap **✅ I Approved**\n\n"
                    f"No redirect, works on Railway + custom domain.",
                    reply_markup=kb,
                    parse_mode="Markdown"
                )
            except Exception as e:
                await q.edit_message_text(f"❌ Codex login failed to start: {e}")
            return

        # ALL OTHER PROVIDERS: normal redirect flow with your custom domain
        # GitHub / Opencode / Kilo / Kiro / Hermes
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

    # --- Back ---
    if data == "oauth_back":
        await login_menu(update, context)
        return

    # --- Logout Menu ---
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
    provider = q.data.split(":", 1)[1]
    oauth.logout(q.from_user.id, provider)
    await q.answer(f"Logged out from {provider}")
    await login_menu(update, context)
