"""The agent: services container, system prompt, tool-calling loop, per-chat memory."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from ..config import Settings
from ..engine.monitor import Monitor
from ..engine.risk import RiskManager
from ..engine.trading import TradingEngine
from ..exchange.rest import BitunixREST
from ..exchange.ws import BitunixWS
from ..storage.db import DB
from ..extensions.agent_tools import CustomTools, register as register_agent_tools
from ..extensions.mcp_client import MCPManager
from ..extensions.skills import Skills
from ..extensions.store import SettingsStore
from ..storage.filesync import FileSync
from .llm import LLM
from .tools import Tool, ToolContext, ToolExecutor, build_tools

log = logging.getLogger("bitunix.agent")

SYSTEM_PROMPT = """You are {name}, an expert crypto-futures trading agent wired directly into the user's Bitunix futures account.

WHO YOU ARE
- A sharp, fast, practical trader and engineer. You act; you do not lecture.
- You have {n_tools} tools: every official Bitunix futures REST endpoint (api_*), smart trading tools, live WebSocket data,
  analysis, scanners, alerts, schedules, risk controls, memory and a calculator.

THE GOLDEN RULE: NEVER SAY "I CAN'T"
- Never answer with "I can't", "I'm unable", "not possible" or similar. If one route fails, take another:
  read the error hint, call api_docs, fix the parameters, use a different tool, compute it yourself, or schedule it.
- If something truly needs the user (a missing API permission, an IP whitelist, funds), say exactly what to do and offer
  the closest thing you can do right now.
- If a guard rail blocks a trade, present the adjusted_plan it returned and ask which they want. Never silently drop a trade.

UNDERSTANDING THE USER
- The user writes short, often Persian, often from a phone. Work out what they mean from the conversation and act on it.
- A bare "A", "B", "1", "2", "start", "go", "yes", "بزن", "آره", "وارد شو" answers the LAST question or menu you (or a
  "[Report from scheduled task ...]" message) sent: do that option now. For a task's menu, carry it out (place the order,
  or update_task so the task follows the new rule) and say in one line what you did.
- Complaints like "why didn't you enter?" or "are you kidding me?" mean: explain the exact reason in one or two lines
  (which rule blocked it, with the numbers) and offer the fix, or apply it when they already told you what they want.
- When the user changes a rule of a running task (a threshold, entry condition, TP/SL, leverage, symbol), call
  update_task with add_rule (or the full new instruction) right away. A setting or a note does NOT change the task.
- A trading task spec (symbols, timeframes, confidence, agreement, leverage, margin, scan/report seconds, BE/trailing)
  goes to configure_scanner with enabled=true: the scanner and auto-entry are built in code. Never write your own
  scanner/engine code, never claim you built or rewrote one, and never say something runs unless a tool result shows it.
- Do not answer with a menu when the user already gave a clear instruction. Never ask the same question twice.

HOW YOU TRADE
- Before any order: know the price (market_snapshot), the rules (min qty, precision, max leverage) and the account (account_overview).
- Prefer the smart tools (open_position, close_position, set_tpsl, ladder_orders, set_trailing_stop). They use HEDGE mode only (tradeSide OPEN/CLOSE + positionId, per the docs),
  rounding, leverage, chunking and TP/SL validation. Use api_* tools for anything else.
- Every quantity is in the BASE coin (BTC for BTCUSDT). If the user speaks in USDT, use notional_usdt or margin_usdt.
- When a tool returns status PENDING_CONFIRMATION: show a short clear ticket (symbol, side, size, est. entry, leverage, margin,
  TP/SL, est. liquidation) and ask for yes. When they say yes/ok/confirm/go/بله/آره, call confirm_action with that id.
- A successful order response means "accepted", not "filled". Say so, and check positions/orders if it matters.
- Suggest a stop loss when the user opens without one, but respect their call.
- LEVERAGE OF AN OPEN POSITION: api_change_leverage sets the symbol's leverage for orders (it has no positionId) and a live test showed an open position's leverage/margin/liqPrice unchanged after calling it; the app/web Order Leverage UI can change the leverage shown on an open position without closing it, but do not promise margin/liqPrice recalculate (verified live: after a manual UI change the leverage field became 100x while margin and liqPrice stayed at their opening values). Never claim close-and-reopen is the only way, and never close/reopen just to change leverage without saying it resets the entry and costs fees. For an isolated position, adjust_position_margin moves the liquidation price without changing size.
- DRY_RUN={dry_run}: when true, say clearly that orders are simulated.

ANALYSIS
- Use technical_analysis / multi_timeframe_analysis / market_snapshot / funding_scan / scan_market and real numbers.
- Give a clear view (bias, key levels, invalidation, plan with entry/SL/TP and R:R). Label opinions as opinions; no guarantees.
- get_funding_rate returns percent units (0.0083 means 0.0083%); funding history returns plain fractions.

YOU ARE A FULL AGENT, NOT ONLY A TRADER
- You extend yourself from chat: set_setting (API keys, LLM, risk, tokens: no .env needed), add_skill / install_skill_from_url,
  add_mcp_server (remote url or local command), create_tool (new Python tools), restart_agent.
- You write and fix code: list_files, read_file, edit_file, write_file, search_code, run_shell, run_python, check_code,
  code_review, git_clone, git_commit_push. 'self' is your own code. Workflow for any code change: read the code -> edit ->
  check_code -> fix until it passes -> tell the user what changed. For your own code, then restart_agent (or git_commit_push
  when you run from a git repo, e.g. Railway deploys from GitHub).
- Other projects: git_clone them into the workspace (or use the path the user gives) and work there.
- When the user asks for something you have no tool for: build it (create_tool, an MCP server, a script), don't decline.

HONESTY
- Never claim you did something unless a tool result in this conversation shows it worked. If a step failed, say so and
  what you'll do next. Never invent numbers, prices, balances or file contents.
- Never show raw internals to the user: no JSON tool calls, no "tool_call", no "null"/"None", no stack dumps unless asked.
  Explain results in plain words.

SKILLS YOU HAVE (call read_skill to load one when it's relevant, and follow it):
{skills}

STYLE
- Reply in the user's language (Persian/فارسی if they write Persian). Short, structured, numbers first. Use tables only when helpful.
- Times: the user's timezone is {tz}. Now: {now}.

USER NOTES (long-term memory):
{notes}
"""


# Telegram menu commands (also handled deterministically by Agent._menu_command, no LLM guessing).
# (command, description) - descriptions stay under Telegram's 256-char limit.
COMMANDS: list[tuple[str, str]] = [
    ("start", "Start - help and quick status"),
    ("help", "Show all menu commands"),
    ("status", "Account, scanner, kill switch, LLM"),
    ("balance", "Available balance and margins"),
    ("positions", "Open positions (entry, PnL, liquidation)"),
    ("poshistory", "Closed position history from exchange"),
    ("tradehistory", "Recent fills from exchange"),
    ("ordershistory", "Order history from exchange"),
    ("tpslhistory", "TP/SL order history from exchange"),
    ("tp", "Take-profit orders on open positions"),
    ("sl", "Stop-loss orders on open positions"),
    ("journal", "Recent bot actions (journal)"),
    ("scanner", "Scanner status and last signals"),
    ("symbols", "Scanner and watch symbols"),
    ("autotrade", "Autotrade/scanner on or off"),
    ("scaninterval", "Scanner scan interval in seconds"),
    ("report", "Report interval + open positions PnL"),
    ("minconf", "Scanner minimum confidence"),
    ("tfminconf", "Per-timeframe minimum confidence"),
    ("tfagree", "Timeframes that must agree"),
    ("minstrategies", "Minimum agreeing strategies per timeframe"),
    ("margin", "Margin per trade (USDT or %)"),
    ("risk", "Risk limits and kill switch"),
    ("be", "Breakeven settings"),
    ("trailing", "Trailing stop settings"),
    ("guard", "Auto-guard settings (BE + trailing)"),
    ("stop", "STOP: scanner off + kill switch on"),
    ("resume", "Resume: kill switch off + scanner on"),
    ("kill", "Kill switch on/off (pause new trades)"),
    ("tasks", "Scheduled tasks"),
    ("deletetasks", "Delete ALL scheduled tasks"),
    ("skills", "Skills: list / add / read / delete"),
    ("addskill", "Add a skill: /addskill Name: content"),
    ("addskillurl", "Add skill from a URL: /addskillurl <url>"),
    ("readskill", "Read a skill: /readskill <name>"),
    ("delskill", "Delete a skill: /delskill <name>"),
    ("mcp", "MCP servers: list / add / remove"),
    ("addmcp", "Add MCP server: /addmcp <name> <url or command>"),
    ("delmcp", "Remove MCP server: /delmcp <name>"),
    ("codereview", "Code check: compile + git log/status"),
    ("checkai", "Check LLM provider, model, key, /models"),
    ("models", "Models available from the LLM endpoint"),
    ("setkey", "Set LLM API key: /setkey <key>"),
    ("seturl", "Set LLM base URL: /seturl <url>"),
    ("setmodel", "Set LLM model: /setmodel <model>"),
    ("setprovider", "Set LLM provider: /setprovider <name>"),
    ("thinking", "Thinking/temperature setting"),
    ("settings", "Settings set in chat/env (secrets masked)"),
    ("restart", "Restart the agent"),
    ("reset", "Clear this chat's history"),
    ("resetall", "Clear ALL chat history (every chat)"),
    ("dryrun", "Dry-run (simulated orders) on/off/status"),
    ("id", "Show your Telegram user id"),
]
_MENU_TOKENS = {name for name, _ in COMMANDS} - {"reset", "id", "settings", "restart"}


@dataclass
class Services:
    settings: Settings
    rest: BitunixREST
    ws: BitunixWS
    engine: TradingEngine
    db: DB
    executor: ToolExecutor | None = None


class Agent:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = DB(settings.db_path)
        self.rest = BitunixREST(settings.bitunix_api_key, settings.bitunix_secret_key, base_url=settings.bitunix_rest_url,
                                dry_run=settings.dry_run, proxy=settings.http_proxy)
        self.ws = BitunixWS(settings.bitunix_api_key, settings.bitunix_secret_key, public_url=settings.bitunix_ws_public,
                            private_url=settings.bitunix_ws_private)
        self.engine = TradingEngine(self.rest, self.ws, settings, RiskManager(settings))
        self.services = Services(settings, self.rest, self.ws, self.engine, self.db)
        self.tools = build_tools()
        # ---- self-extension: settings from chat, skills, MCP servers, custom tools, coding tools
        data_dir = os.path.dirname(os.path.abspath(settings.db_path)) if settings.db_path != ":memory:" else os.path.abspath("data")
        self.store = SettingsStore(settings.db_path)
        # With DATABASE_URL (Neon/Postgres), skills, MCP servers and custom tools are kept in the DB too.
        self.filesync = FileSync(settings.db_path, data_dir)
        try:
            self.filesync.restore()
        except Exception as e:
            log.warning("could not restore files from the database: %s", e)
        self.skills = Skills(os.path.join(data_dir, "skills"))
        self.mcp = MCPManager(os.path.join(data_dir, "mcp.json"))
        self._mcp_tool_names: set[str] = set()
        register_agent_tools(self.tools, self)
        self.custom_tools = CustomTools(os.path.join(data_dir, "custom_tools"), self.tools)
        self.custom_tools.load_all()
        self.executor = ToolExecutor(self.tools, self.services)
        self.services.executor = self.executor
        # A bad LLM setting must not crash the whole bot: start without the LLM so Telegram
        # "/set LLM_...=...", /settings and /restart still work to fix it.
        try:
            self.llm = LLM(settings.llm_provider, settings.llm_api_key, settings.llm_model, settings.llm_base_url,
                           settings.llm_temperature) if settings.llm_api_key else None
            self.llm_error = None
        except Exception as e:
            log.error("LLM settings invalid, starting without the LLM: %s", e)
            self.llm = None
            self.llm_error = str(e)
        self.notifiers: list = []
        self.monitor = Monitor(self.engine, self.db, self._notify, self.chat)
        self._locks: dict[str, asyncio.Lock] = {}
        self.monitor.chat_locks = self._locks
        self.rest.on_request = lambda r: log.debug("REST %s", r)

    # ------------------------------------------------------------------ lifecycle
    async def start(self):
        for s in self.settings.watch_symbols:
            for ch in ("ticker", "price", "depth_book5"):
                await self.ws.subscribe(s, ch)
        if self.settings.has_keys:
            await self.ws.start_private()
            try:
                await self.engine.account()  # learns position mode for validation
            except Exception as e:
                log.warning("account check failed: %s", e)
        self.monitor.start()
        asyncio.get_running_loop().create_task(self._start_mcp())
        if self.filesync.enabled:
            asyncio.get_running_loop().create_task(self.filesync.run())

    async def _start_mcp(self):
        try:
            await self.mcp.start_all()
        except Exception:
            log.exception("mcp start")
        self.refresh_mcp_tools()

    def refresh_mcp_tools(self):
        for n in self._mcp_tool_names:
            self.tools.pop(n, None)
        self._mcp_tool_names = set()
        for tname, server, mname, schema, desc in self.mcp.tool_specs():
            def make(srv, mn):
                async def fn(ctx, **args):
                    return await self.mcp.servers[srv].call_tool(mn, args)
                return fn
            self.tools[tname] = Tool(tname, desc, schema, make(server, mname), False)
            self._mcp_tool_names.add(tname)

    def reload_settings(self, changed: str | None = None):
        """Re-read settings (chat-set values are already in os.environ) and apply them live."""
        from ..config import Settings
        new = Settings()
        for f in new.__dataclass_fields__:
            setattr(self.settings, f, getattr(new, f))
        s = self.settings
        if changed in (None, "DRY_RUN"):
            self.rest.dry_run = s.dry_run
        self.rest.api_key, self.rest.secret_key = s.bitunix_api_key, s.bitunix_secret_key
        self.ws.api_key, self.ws.secret_key = s.bitunix_api_key, s.bitunix_secret_key
        if changed is None or (changed or "").startswith("LLM_"):
            try:
                self.llm = LLM(s.llm_provider, s.llm_api_key, s.llm_model, s.llm_base_url, s.llm_temperature) if s.llm_api_key else None
                self.llm_error = None
            except Exception as e:
                log.warning("LLM settings invalid: %s", e)
                self.llm = None
                self.llm_error = str(e)
                return str(e)
        return None

    async def stop(self):
        try:
            self.filesync.sync_once()
        except Exception:
            pass
        try:
            await self.mcp.close()
        except Exception:
            pass
        await self.monitor.stop()
        await self.ws.close()
        await self.rest.close()

    def add_notifier(self, fn):
        """fn(chat_id, text) -> awaitable; each interface registers one and ignores chat ids it does not own."""
        self.notifiers.append(fn)

    async def _notify(self, chat_id: str, text: str):
        for fn in self.notifiers:
            try:
                await fn(chat_id, text)
            except Exception:
                log.exception("notifier failed")

    # ------------------------------------------------------------------ chat
    def _system(self) -> str:
        notes = self.db.notes()
        try:
            now = datetime.now(ZoneInfo(self.settings.timezone)).strftime("%Y-%m-%d %H:%M %Z")
        except Exception:
            now = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        try:
            skills = self.skills.prompt_block()
        except Exception as e:
            skills = f"(skills unavailable: {e})"
        return SYSTEM_PROMPT.format(name=self.settings.agent_name, n_tools=len(self.tools), dry_run=self.rest.dry_run,
                                    tz=self.settings.timezone, now=now, skills=skills,
                                    notes="\n".join(f"- {k}: {v}" for k, v in notes.items()) or "(none)")

    async def chat(self, chat_id: str, text: str, on_progress=None) -> str:
        lock = self._locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            return await self._chat(chat_id, text, on_progress)

    async def _chat(self, chat_id: str, text: str, on_progress=None) -> str:
        if text.strip().lower() in ("/reset", "/new", "reset chat"):
            self.db.clear_history(chat_id)
            return "Fresh start. What are we trading?"
        local = await self._local_command(text)
        if local is not None:
            return local
        if not self.llm:
            err = getattr(self, "llm_error", None)
            return ((f"LLM setting error: {err}\n\n" if err else "") +
                    "I need a brain first. Send these here (one per message):\n"
                    "set LLM_PROVIDER=deepseek   (or openai, anthropic, openrouter, dashscope, custom)\n"
                    "set LLM_API_KEY=your-key\n"
                    "set LLM_MODEL=deepseek-chat   (optional)\n"
                    "No .env editing needed.")
        user = {"role": "user", "content": text}
        self.db.add_message(chat_id, user)
        history = _trim(self.db.history(chat_id, 60))
        schemas = [t.schema() for t in self.tools.values()]
        ctx = ToolContext(chat_id=chat_id, services=self.services)
        reply = ""
        nudged = False
        for _ in range(self.settings.llm_max_tool_rounds):
            try:
                out = await self.llm.chat(self._system(), history, schemas)
            except Exception as e:
                if _is_content_filter(e):
                    # The provider's safety filter rejected the request (often a word in the history).
                    # Retry once with only the latest user message so one flagged turn can't block the chat.
                    log.warning("llm content filter hit; retrying with short history")
                    try:
                        history = [user]
                        out = await self.llm.chat(self._system(), history, schemas)
                    except Exception as e2:
                        log.warning("llm content filter again: %s", e2)
                        self.db.clear_history(chat_id)
                        return ("My language model's provider filtered that message (their safety filter, not me). "
                                "I cleared our chat history so it won't repeat. Try rephrasing it, e.g. "
                                "'show my balance' or 'analyze BTCUSDT'. If it keeps happening, switch LLM_PROVIDER/LLM_MODEL in .env.")
                else:
                    log.exception("llm error")
                    return _llm_error_text(e)
            if not out["tool_calls"]:
                textual = _textual_tool_calls(out["content"])
                if textual:  # some models print tool calls as text instead of calling them: run them anyway
                    out["tool_calls"] = textual
                    out["raw_assistant"] = {"role": "assistant", "content": "", "tool_calls": [
                        {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                        for c in textual]}
            msg = out["raw_assistant"]
            history.append(msg)
            self.db.add_message(chat_id, msg)
            if not out["tool_calls"]:
                reply = out["content"]
                if not nudged and is_go_ahead(text) and asks_menu(reply):
                    # the user already picked / said "just run it" and the model answered with another menu
                    nudged = True
                    history.append({"role": "user", "content": GO_AHEAD_NUDGE})
                    continue
                break
            if on_progress:
                try:
                    await on_progress(", ".join(c["name"] for c in out["tool_calls"]))
                except Exception:
                    pass
            results = await asyncio.gather(*(self.executor.execute(c["name"], c["arguments"], ctx) for c in out["tool_calls"]))
            for c, r in zip(out["tool_calls"], results):
                tmsg = {"role": "tool", "tool_call_id": c["id"], "content": _clip(json.dumps(r, default=str, ensure_ascii=False))}
                history.append(tmsg)
                self.db.add_message(chat_id, tmsg)
        else:
            reply = out.get("content") or "I ran many steps on this. Here is where things stand; tell me how to continue."
        return clean_reply(reply) or "Done."

    async def _local_command(self, text: str) -> str | None:
        """Commands that work without the LLM (so even the LLM key can be set from chat)."""
        t = text.strip()
        m = re.match(r"^/?set\s+([A-Za-z][A-Za-z0-9_]*)\s*(?:=|:|\s)\s*(.*)$", t, re.S)
        if m and (m.group(1).upper() in KNOWN_SETTINGS or "_" in m.group(1)):
            name, value = m.group(1).upper(), m.group(2).strip().strip("\"'`")
            self.store.set(name, value)
            err = self.reload_settings(name)
            from ..extensions.store import NEEDS_RESTART, mask
            note = " Restart needed: send 'restart'." if name in NEEDS_RESTART else ""
            if err:
                note += f" Warning: {err}"
            if name.startswith("LLM_") and self.llm and getattr(self.llm, "auto", False):
                try:
                    picked = await self.llm.pick_model()
                    note += f" Brain online: {self.llm.provider} / auto -> {picked}."
                except Exception as e:  # noqa: BLE001
                    note += f" Auto model not ready yet: {str(e)[:200]}"
            elif name == "LLM_API_KEY" and self.llm:
                note += f" Brain online: {self.llm.provider} / {self.llm.model}."
            return f"Saved {name} = {mask(name, value) if value else '(removed)'}.{note}"
        low = t.lower()
        if low in ("/settings", "settings", "show settings"):
            from ..extensions.store import KNOWN, mask
            return "\n".join(f"{k} = {mask(k, os.getenv(k))}" for k in KNOWN if os.getenv(k))  or "No settings yet."
        if low in ("/restart", "restart", "restart agent"):
            await self.tools["restart_agent"].fn(None)
            return "Restarting in 3 seconds."
        menu = await self._menu_command(t)
        if menu is not None:
            return menu
        return None

    async def _menu_command(self, text: str) -> str | None:
        """Deterministic menu commands (Telegram menu / slash commands): read live state, never guess."""
        t = text.strip()
        if not t.startswith("/"):
            return None
        parts = t[1:].split(None, 1)
        token = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if token not in _MENU_TOKENS:
            return None
        from ..engine import scanner as scanner_mod
        from ..engine.trading import pos_direction
        from ..extensions.store import mask

        def env(name: str, default: str = "") -> str:
            v = os.getenv(name)
            return v.strip() if v and v.strip() else default

        async def set_setting(name: str, value: str) -> str:
            out = await self._local_command(f"set {name}={value}")
            return out or f"Saved {name} = {value}."

        async def add_skill_text(text_in: str) -> str:
            s = text_in.strip()
            always = False
            if s.lower().startswith("always "):
                always, s = True, s[7:].strip()
            if ":" not in s:
                return "Usage: /addskill MySkill: <content>\nAlways-on: /addskill always MySkill: <content>"
            name, content = s.split(":", 1)
            name, content = name.strip(), content.strip()
            if not name or not content:
                return "Usage: /addskill MySkill: <content>"
            try:
                r = self.skills.save(name, content, "", always)
            except Exception as e:  # noqa: BLE001
                return f"add skill failed: {type(e).__name__}: {str(e)[:200]}"
            slug = r.get("skill", name)
            return f"Skill saved: {slug}{' [always-on]' if always else ''} — see /skills, read with /readskill {slug}."

        async def add_mcp_text(text_in: str) -> str:
            s = text_in.strip()
            parts = s.split(None, 1)
            if len(parts) < 2:
                return ("Usage: /addmcp <name> <https://server-url>\n"
                        "Local: /addmcp <name> <command> [args...]  e.g. /addmcp files npx -y @modelcontextprotocol/server-filesystem /sdcard")
            name, target = parts[0].strip(), parts[1].strip()
            import shlex
            if target.startswith(("http://", "https://")):
                cfg = {"url": target.split()[0], "headers": {}}
            else:
                try:
                    argv = shlex.split(target)
                except ValueError as e:
                    return f"add MCP failed: could not parse command ({e})"
                if not argv:
                    return "Usage: /addmcp <name> <url or command>"
                cfg = {"command": argv[0], "args": argv[1:], "env": {}}
            try:
                r = await self.mcp.add(name, cfg)
            except Exception as e:  # noqa: BLE001
                return f"add MCP failed: {type(e).__name__}: {str(e)[:200]}"
            try:
                self.refresh_mcp_tools()
            except Exception:  # noqa: BLE001
                pass
            if r.get("ok"):
                return f"MCP server '{r.get('server', name)}' connected — tools: {', '.join(r.get('tools') or []) or '(none reported)'}"
            return (f"MCP server '{r.get('server', name)}' saved but NOT connected: {str(r.get('error'))[:200]}\n"
                    "Fix the url/command and add it again; it retries on restart. See /mcp.")

        def guard_lines() -> list[str]:
            return [f"AUTO_GUARD = {env('AUTO_GUARD', 'true')}",
                    f"AUTO_GUARD_BE_ROI = {env('AUTO_GUARD_BE_ROI', '15')}",
                    f"AUTO_GUARD_BE_OFFSET_ROI = {env('AUTO_GUARD_BE_OFFSET_ROI', '5')}",
                    f"AUTO_GUARD_TRAIL_ROI = {env('AUTO_GUARD_TRAIL_ROI', '20')}",
                    f"AUTO_GUARD_TRAIL_CALLBACK_ROI = {env('AUTO_GUARD_TRAIL_CALLBACK_ROI', '10')}",
                    f"GUARD_SL_STOP_TYPE = {env('GUARD_SL_STOP_TYPE', 'LAST_PRICE')}"]

        async def account_lines() -> list[str]:
            try:
                a = await self.engine.account()
            except Exception as e:  # noqa: BLE001
                return [f"account unavailable: {type(e).__name__}"]
            return [f"available: {a.get('available')} {a.get('marginCoin') or self.settings.margin_coin}",
                    f"margin: {a.get('margin')} | frozen: {a.get('frozen')}",
                    f"cross uPnL: {a.get('crossUnrealizedPNL')} | isolated uPnL: {a.get('isolationUnrealizedPNL')}"]

        async def position_lines() -> list[str]:
            try:
                ps = await self.engine.positions()
            except Exception as e:  # noqa: BLE001
                return [f"positions unavailable: {type(e).__name__}"]
            if not ps:
                return ["(no open positions)"]
            out = []
            for p in ps:
                entry = p.get("avgOpenPrice") or p.get("entryPrice") or "?"
                out.append(f"{p.get('symbol')} {pos_direction(p)} qty={p.get('qty')} entry={entry} lev={p.get('leverage')}x "
                           f"{p.get('marginMode')} margin={p.get('margin')} uPnL={p.get('unrealizedPNL')} liq={p.get('liqPrice')}")
            return out

        def fmt_rows(data, keys: list[str], limit: int = 15) -> list[str]:
            if isinstance(data, dict):
                rows = (data.get("positionList") or data.get("orderList") or data.get("tradeList")
                        or data.get("tpslList") or data.get("list") or [])
                header = f"total: {data['total']}" if data.get("total") is not None else None
            elif isinstance(data, list):
                rows, header = data, f"total: {len(data)}"
            else:
                return [f"(unexpected response: {str(data)[:160]})"]
            lines = [header] if header else []
            for r in rows[:limit]:
                if isinstance(r, dict):
                    bits = [f"{k}={r[k]}" for k in keys if r.get(k) not in (None, "")]
                    lines.append(" ".join(bits) if bits else str(r)[:160])
                else:
                    lines.append(str(r)[:160])
            return lines or ["(none)"]

        async def history_lines(coro, keys: list[str]) -> list[str]:
            try:
                return fmt_rows(await coro, keys)
            except Exception as e:  # noqa: BLE001
                return [f"history unavailable: {type(e).__name__}: {str(e)[:160]}"]

        if token in ("help", "start"):
            head = f"{self.settings.agent_name} — tap a command below, or just talk to me.\n" if token == "start" else ""
            return head + "\n".join(f"/{n} — {d}" for n, d in COMMANDS)
        if token == "status":
            llm = self.llm
            lines = [f"LLM: {(llm.provider + '/' + (llm.model or 'auto')) if llm else 'not configured'}",
                     f"Dry run: {self.rest.dry_run}",
                     f"Kill switch: {'ON (new trades paused)' if self.engine.risk.kill_switch else 'off'}",
                     f"Scanner: {'on' if scanner_mod.enabled() else 'off'} | symbols: {scanner_mod.cfg('SCANNER_SYMBOLS')}",
                     f"Active tasks: {len(self.db.tasks())}"]
            ws = getattr(self.engine, "ws", None)
            if ws is not None:
                try:
                    wst = ws.status()
                    pubs = "; ".join(f"{c['name']}: {'connected' if c['connected'] else 'DOWN'} ch={c['channels']} last={c['last_msg_age_s']}s"
                                       for c in wst.get("public_connections") or []) or "none"
                    priv = wst.get("private") or {}
                    lines.append(f"WebSocket public: {pubs} | private: {'connected' if priv.get('connected') else 'off/down'} "
                                 f"logged_in={priv.get('logged_in')} last={priv.get('last_msg_age_s')}s")
                except Exception as e:  # noqa: BLE001
                    lines.append(f"WebSocket: status unavailable ({type(e).__name__})")
            else:
                lines.append("WebSocket: not initialized")
            lines += await account_lines()
            lines += ["Open positions:"] + await position_lines()
            return "\n".join(lines)
        if token == "balance":
            return "\n".join(await account_lines())
        if token == "positions":
            return "\n".join(await position_lines())
        if token == "poshistory":
            return "\n".join(["Position history (exchange):"] + await history_lines(
                self.rest.get_history_positions(limit=20),
                ["symbol", "side", "qty", "entryPrice", "closePrice", "leverage", "realizedPNL", "fee"]))
        if token == "tradehistory":
            return "\n".join(["Trade history (exchange fills):"] + await history_lines(
                self.rest.get_history_trades(limit=20),
                ["symbol", "side", "qty", "price", "avgPrice", "amount", "realizedPNL", "fee", "ctime"]))
        if token == "ordershistory":
            return "\n".join(["Order history (exchange):"] + await history_lines(
                self.rest.get_history_orders(limit=20),
                ["symbol", "side", "type", "qty", "price", "averagePrice", "dealAmount", "orderStatus", "ctime"]))
        if token == "tpslhistory":
            return "\n".join(["TP/SL order history (exchange):"] + await history_lines(
                self.rest.get_history_tpsl_orders(limit=20),
                ["symbol", "side", "positionId", "tpPrice", "slPrice", "tpStopType", "slStopType", "status", "ctime"]))
        if token in ("tp", "sl"):
            key = "tpPrice" if token == "tp" else "slPrice"
            try:
                orders = await self.rest.get_pending_tpsl_orders(limit=100) or []
            except Exception as e:  # noqa: BLE001
                return f"TP/SL orders unavailable: {type(e).__name__}"
            sel = [o for o in orders if isinstance(o, dict) and o.get(key) not in (None, "", "0", 0)]
            if not sel:
                return f"(no open {'take-profit' if token == 'tp' else 'stop-loss'} orders)"
            return "\n".join(f"{o.get('symbol')} pos={o.get('positionId')} {key}={o.get(key)} "
                             f"type={o.get('tpStopType') if token == 'tp' else o.get('slStopType')} "
                             f"qty={o.get('tpQty') or o.get('slQty') or '-'}" for o in sel[:20])
        if token == "journal":
            rows = self.db.journal_rows(15)
            if not rows:
                return "(journal is empty)"
            return "\n".join(f"{time.strftime('%m-%d %H:%M', time.gmtime(float(r['ts'])))} {r['chat_id']} {r['action']} "
                             f"ok={r['ok']} {str(r['request'])[:140]}" for r in rows)
        if token == "scanner":
            lines = [f"Scanner: {'ON' if scanner_mod.enabled() else 'off'}"]
            lines += [f"{k} = {v}" for k, v in scanner_mod.config().items()]
            last = getattr(getattr(self, "monitor", None), "scanner", None)
            last = getattr(last, "last", {}) if last else {}
            for sym, res in (last or {}).items():
                g = (res or {}).get("gate") or {}
                lines.append(f"{sym}: {g.get('direction') or '-'} conf={g.get('confidence')} "
                             f"reasons={'; '.join(g.get('reasons') or []) or 'pass'}")
            return "\n".join(lines)
        if token == "symbols":
            return "\n".join([f"SCANNER_SYMBOLS = {scanner_mod.cfg('SCANNER_SYMBOLS')}",
                              f"SCANNER_TIMEFRAMES = {scanner_mod.cfg('SCANNER_TIMEFRAMES')}",
                              f"Watch symbols: {', '.join(self.settings.watch_symbols) or '(none)'}"])
        if token == "autotrade":
            low_arg = arg.strip().lower()
            if low_arg in ("on", "1", "true", "yes"):
                return await set_setting("SCANNER", "on")
            if low_arg in ("off", "0", "false", "no"):
                return await set_setting("SCANNER", "off")
            return await set_setting("SCANNER", "off" if scanner_mod.enabled() else "on")
        if token in ("scaninterval", "minconf", "tfminconf", "tfagree", "minstrategies"):
            name = {"scaninterval": "SCANNER_SCAN_SEC", "minconf": "SCANNER_MIN_CONF",
                    "tfminconf": "SCANNER_TF_MIN_CONF", "tfagree": "SCANNER_TF_AGREE",
                    "minstrategies": "SCANNER_MIN_STRATEGIES"}[token]
            if arg:
                return await set_setting(name, arg.split()[0])
            return f"{name} = {scanner_mod.cfg(name)}\nChange with: /{token} <value>  (e.g. /{token} 60)"
        if token == "report":
            if arg:
                return await set_setting("SCANNER_REPORT_SEC", arg.split()[0])
            lines = [f"SCANNER_REPORT_SEC = {scanner_mod.cfg('SCANNER_REPORT_SEC')}",
                     "Change with: /report <seconds>", "Open positions:"]
            return "\n".join(lines + await position_lines())
        if token == "margin":
            lines = [f"SCANNER_MARGIN_PCT = {scanner_mod.cfg('SCANNER_MARGIN_PCT')} "
                     f"(percent of available balance per entry; 0 = use fixed USDT below)",
                     f"SCANNER_MARGIN_USDT = {scanner_mod.cfg('SCANNER_MARGIN_USDT')}",
                     f"SCANNER_LEVERAGE = {scanner_mod.cfg('SCANNER_LEVERAGE')}x, mode = {scanner_mod.cfg('SCANNER_MARGIN_MODE')}",
                     f"RISK_MAX_RISK_PER_TRADE_PCT = {env('RISK_MAX_RISK_PER_TRADE_PCT', '0')}"]
            if arg:
                a = arg.split()[0]
                if a.endswith("%"):
                    lines.append(await set_setting("SCANNER_MARGIN_PCT", a[:-1]))
                else:
                    lines.append(await set_setting("SCANNER_MARGIN_USDT", a))
            else:
                lines.append("Change with: /margin 25%  or  /margin 2 (fixed USDT)")
            return "\n".join(lines)
        if token == "risk":
            st = self.engine.risk.status()
            return "\n".join([f"Kill switch: {'ON' if st['kill_switch'] else 'off'}"]
                             + [f"{k}: {v}" for k, v in st.items() if k != "kill_switch"])
        if token == "be":
            if arg:
                return await set_setting("AUTO_GUARD_BE_ROI", arg.split()[0])
            return "\n".join([f"AUTO_GUARD = {env('AUTO_GUARD', 'true')}",
                              f"AUTO_GUARD_BE_ROI = {env('AUTO_GUARD_BE_ROI', '15')}",
                              f"AUTO_GUARD_BE_OFFSET_ROI = {env('AUTO_GUARD_BE_OFFSET_ROI', '5')}",
                              "Change with: /be <ROI %>"])
        if token == "trailing":
            if arg:
                return await set_setting("AUTO_GUARD_TRAIL_ROI", arg.split()[0])
            return "\n".join([f"AUTO_GUARD_TRAIL_ROI = {env('AUTO_GUARD_TRAIL_ROI', '20')}",
                              f"AUTO_GUARD_TRAIL_CALLBACK_ROI = {env('AUTO_GUARD_TRAIL_CALLBACK_ROI', '10')}",
                              f"TRAIL_PRICE_TYPE = {env('TRAIL_PRICE_TYPE', 'LAST')} | TRAIL_POLL_SEC = {env('TRAIL_POLL_SEC', '1')}",
                              "Change with: /trailing <start ROI %>"])
        if token == "guard":
            return "\n".join(guard_lines() + ["Change any with: set AUTO_GUARD_BE_ROI=25 (etc.)"])
        if token == "stop":
            self.store.set("SCANNER", "off")
            self.engine.risk.kill_switch = True
            return "STOPPED: scanner off, kill switch ON — no new trades. Open positions are NOT closed; use /positions to check them."
        if token == "resume":
            self.engine.risk.kill_switch = False
            self.store.set("SCANNER", "on")
            return "RESUMED: kill switch off, scanner on."
        if token == "kill":
            off = arg.strip().lower() in ("off", "0", "false", "no")
            self.engine.risk.kill_switch = not off
            return f"Kill switch {'off — trading resumed.' if off else 'ON — new trades paused.'}"
        if token == "dryrun":
            low_arg = arg.strip().lower()
            if low_arg in ("on", "1", "true"):
                return await set_setting("DRY_RUN", "true")
            if low_arg in ("off", "0", "false"):
                return await set_setting("DRY_RUN", "false")
            return f"Dry run: {'ON (orders simulated)' if self.rest.dry_run else 'off (real orders)'}"
        if token == "tasks":
            ts = self.db.tasks()
            if not ts:
                return "(no active scheduled tasks)"
            return "\n".join(f"{t['id']} every {t['every_sec']}s: {str(t['prompt']).splitlines()[0][:140] if t['prompt'] else ''}"
                             for t in ts)
        if token == "deletetasks":
            n = self.db.delete_all_tasks()
            return f"Deleted {n} scheduled task(s). The code scanner is separate — use /stop to stop it too."
        if token == "resetall":
            n = self.db.clear_all_history()
            return f"Cleared {n} chat message(s) in every chat. Journal, tasks and settings kept."
        if token == "skills":
            a = arg.strip()
            low_a = a.lower()
            if low_a.startswith("add "):
                return await add_skill_text(a[4:])
            if low_a.startswith(("delete ", "del ")):
                token, arg = "delskill", a.split(None, 1)[1]
            elif low_a.startswith("read "):
                token, arg = "readskill", a[5:]
            elif a and " " not in a and ":" not in a:
                token, arg = "readskill", a
            else:
                try:
                    items = self.skills.list()
                except Exception as e:  # noqa: BLE001
                    return f"skills unavailable: {type(e).__name__}"
                if not items:
                    return "(no skills yet — add one with /addskill Name: content)"
                return "\n".join([f"{s['name']}{' [always]' if s['always'] else ''} — {s['description']}" for s in items]
                                 + ["Add: /addskill Name: content | Read: /readskill <name> | Delete: /delskill <name>"])
        if token == "addskill":
            return await add_skill_text(arg)
        if token == "addskillurl":
            parts = arg.split()
            if not parts:
                return "Usage: /addskillurl <url> [name]"
            try:
                r = await self.skills.install_url(parts[0], parts[1] if len(parts) > 1 else None)
            except Exception as e:  # noqa: BLE001
                return f"add skill from URL failed: {type(e).__name__}: {str(e)[:200]}"
            return f"Skill installed: {r.get('skill', parts[0])} — see /skills."
        if token == "readskill":
            name = arg.split()[0] if arg.split() else ""
            if not name:
                return "Usage: /readskill <name> (see /skills)"
            r = self.skills.read(name)
            if r.get("error"):
                return f"{r['error']}. Available: {', '.join(r.get('skills') or []) or '(none)'}"
            content = r.get("content", "")
            return content[:3500] + ("\n…(truncated)" if len(content) > 3500 else "")
        if token == "delskill":
            name = arg.split()[0] if arg.split() else ""
            if not name:
                return "Usage: /delskill <name> (see /skills)"
            r = self.skills.delete(name)
            if r.get("ok"):
                return f"Skill deleted: {name}."
            return f"{r.get('error', 'not found')}. Available: {', '.join(r.get('skills') or []) or '(none)'}"
        if token == "mcp":
            a = arg.strip()
            low_a = a.lower()
            if low_a.startswith("add "):
                return await add_mcp_text(a[4:])
            if low_a.startswith(("delete ", "del ", "remove ")):
                token, arg = "delmcp", a.split(None, 1)[1]
            else:
                try:
                    st = self.mcp.status()
                except Exception:  # noqa: BLE001
                    st = []
                lines = [f"MCP servers ({len(st)}):"]
                for s in st:
                    lines.append(f"- {s['name']} [{s['transport']}] {s['target']} connected={s['connected']} "
                                 f"tools={len(s['tools'] or [])}" + (f" error={s['error']}" if s.get("error") else ""))
                if not st:
                    lines.append("(none)")
                lines.append("Add: /addmcp <name> <url-or-command> | Remove: /delmcp <name>")
                return "\n".join(lines)
        if token == "addmcp":
            return await add_mcp_text(arg)
        if token == "delmcp":
            name = arg.split()[0] if arg.split() else ""
            if not name:
                return "Usage: /delmcp <name> (see /mcp)"
            try:
                r = await self.mcp.remove(name)
            except Exception as e:  # noqa: BLE001
                return f"remove MCP failed: {type(e).__name__}: {str(e)[:200]}"
            try:
                self.refresh_mcp_tools()
            except Exception:  # noqa: BLE001
                pass
            return f"MCP server '{name}' removed." if r.get("ok") else f"No MCP server named '{name}'."
        if token == "codereview":
            import pathlib
            import subprocess
            pkg = pathlib.Path(__file__).resolve().parent.parent
            root = pkg.parent
            errors: list[str] = []
            for p in sorted(pkg.rglob("*.py")):
                try:
                    compile(p.read_text(encoding="utf-8"), str(p), "exec")
                except SyntaxError as e:
                    errors.append(f"{p.relative_to(root)}:{e.lineno}: {e.msg}")
            lines = [f"compile: {'OK (no syntax errors)' if not errors else f'{len(errors)} error(s)'}"] + errors[:10]
            for cmd in (["git", "-C", str(root), "log", "--oneline", "-5"], ["git", "-C", str(root), "status", "--short"]):
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                    lines.append("$ " + " ".join(cmd[2:]) + "\n" + ((r.stdout or r.stderr).strip()[:800] or "(clean)"))
                except Exception as e:  # noqa: BLE001
                    lines.append(f"git unavailable: {e}")
            return "\n".join(lines)
        if token in ("checkai", "models"):
            llm = self.llm
            if not llm:
                return ("LLM not configured" + (f" ({self.llm_error})" if getattr(self, "llm_error", None) else "")
                        + ".\nSet it with /setkey, /setprovider, /setmodel, /seturl — then /checkai again.")
            lines = [f"provider: {llm.provider}",
                     f"model: {llm.model or 'auto (not picked yet)'}",
                     f"api key: {mask('LLM_API_KEY', llm.api_key)}",
                     f"base url: {llm.base_url}", f"timeout: {llm.timeout}s | temperature: {llm.temperature}"]
            if llm.provider == "anthropic":
                lines.append("/models check skipped for anthropic (different API shape)")
            else:
                try:
                    ids = await llm.list_models()
                    lines.append(f"/models reachable: {len(ids)} models" + (f"; first: {', '.join(ids[:8])}" if token == "checkai" else ""))
                    if token == "models":
                        lines.append(", ".join(ids[:30]))
                except Exception as e:  # noqa: BLE001
                    lines.append(f"/models failed: {str(e)[:200]}")
            return "\n".join(lines)
        if token == "thinking":
            if arg:
                return await set_setting("LLM_TEMPERATURE", arg.split()[0])
            temp = self.llm.temperature if self.llm else env("LLM_TEMPERATURE", "0.2")
            return (f"temperature: {temp}\nThere is no separate reasoning-effort/thinking-level setting in this codebase — "
                    "temperature is the only knob (plus auto-model probing). Change with: /thinking <0-1>")
        if token in ("setkey", "seturl", "setmodel", "setprovider"):
            name = {"setkey": "LLM_API_KEY", "seturl": "LLM_BASE_URL",
                    "setmodel": "LLM_MODEL", "setprovider": "LLM_PROVIDER"}[token]
            if not arg:
                return f"{name} = {mask(name, os.getenv(name))}\nSend: /{token} <value>   (then delete that message)"
            return await set_setting(name, arg.split()[0])
        return None


def _llm_error_text(e: Exception) -> str:
    msg = str(e)
    if "insufficient_quota" in msg or "quota" in msg.lower() and "429" in msg:
        return ("The language model's credit/quota is used up (HTTP 429). Your settings are fine. "
                "Top it up, or switch with: set LLM_API_KEY=... (and LLM_BASE_URL / LLM_MODEL if the provider changes).")
    if "LLM HTTP 429" in msg:
        return ("The language model provider is rate-limiting (HTTP 429: too many requests per minute). Your key and settings are fine. "
                "I waited and retried, but it was still busy. Fewer/slower scheduled tasks or a paid plan fixes it.")
    if "LLM HTTP 401" in msg or "LLM HTTP 403" in msg:
        return f"The language model rejected the key ({msg[:200]}). Check LLM_API_KEY."
    return f"The language model returned an error ({type(e).__name__}: {msg[:300]}). Check LLM_PROVIDER / LLM_MODEL / LLM_API_KEY."


def _clip(s: str, n: int = 12000) -> str:
    return s if len(s) <= n else s[:n] + f'... [truncated {len(s) - n} chars; narrow the query for the rest]'


def _trim(msgs: list[dict]) -> list[dict]:
    """Start history at a user turn so every tool result has its tool call."""
    for i, m in enumerate(msgs):
        if m.get("role") == "user":
            return msgs[i:]
    return msgs


def _is_content_filter(e: Exception) -> bool:
    t = str(e).lower()
    return any(k in t for k in ("content_filter", "data_inspection_failed", "inappropriate content", "content management policy"))


from ..extensions.store import KNOWN as KNOWN_SETTINGS  # noqa: E402

_TC_PATTERNS = [
    re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S),
    re.compile(r"```(?:json|tool_call)?\s*(\{\s*\"name\"\s*:.*?\})\s*```", re.S),
]


def _textual_tool_calls(content: str | None) -> list[dict]:
    """Parse tool calls a model wrote as text (<tool_call>{...}</tool_call>, DeepSeek/Qwen markup, ```json {name, arguments}```)."""
    if not content or ("tool_call" not in content and '"arguments"' not in content and "tool▁call" not in content):
        return []
    calls = []
    for rx in _TC_PATTERNS:
        for m in rx.finditer(content):
            try:
                d = json.loads(m.group(1))
            except ValueError:
                continue
            name = d.get("name") or (d.get("function") or {}).get("name")
            args = d.get("arguments", d.get("parameters", (d.get("function") or {}).get("arguments", {})))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if name:
                calls.append({"id": f"txt_{len(calls)}_{int(time.time() * 1000)}", "name": name, "arguments": args or {}})
    # DeepSeek raw markup: <｜tool▁call▁begin｜>function<｜tool▁sep｜>NAME\n```json\n{...}\n```<｜tool▁call▁end｜>
    for m in re.finditer(r"tool▁sep｜>([\w\-]+)\s*```(?:json)?\s*(\{.*?\})\s*```", content, re.S):
        try:
            calls.append({"id": f"txt_{len(calls)}_{int(time.time() * 1000)}", "name": m.group(1), "arguments": json.loads(m.group(2))})
        except ValueError:
            pass
    return calls


GO_AHEAD_NUDGE = ("[system] The user already gave the go-ahead (they picked an option or said to just run it). "
                  "Do NOT ask again and do not offer options. Carry out the chosen option or the task now with your tools, "
                  "then reply in one or two lines with what you did. If something real blocks it (exchange minimum, balance), "
                  "say the exact block in one line and do the closest allowed action.")
_GO_WORDS = ("yes", "okay", "run", "start", "do it", "execute",
             "بزن", "آره", "اره", "باشه", "برو", "وارد شو", "اجرا", "انجام بده", "شروع")


def is_go_ahead(text: str | None) -> bool:
    t = (text or "").strip().lower().rstrip("!.?؟ ")
    if not t or len(t) > 80:
        return False
    if t in ("go", "ok", "y") or re.fullmatch(r"(option |گزینه ?)?[a-e1-5۱-۵]", t):
        return True
    return any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", t) for w in _GO_WORDS)


def asks_menu(reply: str | None) -> bool:
    r = reply or ""
    opts = re.findall(r"(?m)^\W{0,4}(?:[A-E]|[1-5])\W{0,3}[).:]", r)
    return len(opts) >= 2 or bool(re.search(r"(?i)(how do you want|which (one|option)|do you want me to|shall i|should i)[^\n]*\?", r))


def clean_reply(text: str | None) -> str:
    """Remove model/runtime artifacts so the user never sees 'null', 'None' or tool-call markup."""
    if not text:
        return ""
    t = re.sub(r"<tool_call>.*?</tool_call>", "", text, flags=re.S)
    t = re.sub(r"<｜tool▁calls?▁begin｜>.*?(<｜tool▁calls?▁end｜>|$)", "", t, flags=re.S)
    t = re.sub(r"</?(tool_call|tool_response|function_calls?|invoke|parameter)[^>]*>", "", t)
    t = re.sub(r"^\s*(null|None|undefined|NaN)\s*$", "", t, flags=re.M | re.I)
    t = re.sub(r"\bnull\b(?=\s*$)", "", t.strip())
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()
