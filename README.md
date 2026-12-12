# Bitunix AI Futures Agent

An AI trading agent wired into your Bitunix futures account. Talk to it on **Telegram**, **Slack**, the **terminal**, or from your own **Android app** over HTTP/WebSocket.

Built straight from the official Bitunix futures docs (snapshot of all 50 pages in `docs_snapshot/`):

| Area | Covered |
|---|---|
| REST endpoints | **35 / 35** (TP/SL 7, Account 7, Market 7, Position 3, Trade 11) |
| Request params | every one, with type, requirement, enums and conditional rules |
| Response fields | every one (documented in the spec, normalized where the live API differs) |
| WebSocket | ping, login, subscribe, unsubscribe + all 10 channels (depth, tickers, ticker, price, kline ×30, trade, balance, position, order, tpsl) |
| Error codes | all 79, each with a fix hint the agent uses to correct itself |
| Changelog | 2026-10-27 kline `startTime` removal, 2026-10-15 `MARK_PRICE` klines, 2026-10-08 open-time semantics, 2026-06-15 WS 5 msg/s limit |

`PARAMETERS.md` lists every endpoint, parameter, enum, rule, response field and push field. `tests/test_spec_vs_docs.py` fails if a single one is missing or differs from the docs.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                                    # fill in keys
pytest                                                  # 111 tests, offline + live public API
python -m bitunix_agent --check                         # verifies keys, signature, permissions
python -m bitunix_agent --cli                           # chat in the terminal
python -m bitunix_agent                                 # Telegram + Slack + HTTP API together
```

Docker: `docker compose up -d --build`

**Android / Termux:** `bash install_termux.sh`. Every dependency is pure Python (Starlette instead of FastAPI, plain-HTTP LLM calls), so nothing needs Rust or a C compiler. Slack is optional (`requirements-slack.txt`). Run with `termux-wake-lock` so Android doesn't kill it.

**Start with `DRY_RUN=true`.** Every order is validated and built exactly as it would be sent, but nothing reaches Bitunix. Say "turn dry run off" (or set `DRY_RUN=false`) when you are happy.

## What you can say

- `long BTC with 100 USDT margin at 20x, SL 58500, TP 63000`
- `short ETH risking 1% of my balance, stop at 3420`
- `ladder 5 limit buys on SOL between 150 and 140, total 2000 USDT`
- `close half my BTC long` · `close everything` · `reverse my ETH position`
- `move my stop to breakeven` · `trail my BTC stop 1.5% after 64000`
- `analyze BTC on 15m, 1h, 4h, 1d and give me a plan`
- `top gainers with volume over 10M` · `most negative funding right now`
- `alert me if ETH mark drops below 3000` · `every hour check my positions and report`
- `what's my win rate this month?` · `show the raw history of TP/SL orders`
- Persian works too: `یک لانگ بیت‌کوین با ۵۰ دلار و لوریج ۱۰ باز کن`

## How it thinks

```
chat (Telegram/Slack/Android/CLI)
   └─ Agent (LLM tool loop, memory per chat, "never say I can't" policy)
        ├─ 35 api_* tools  ← generated from the official spec (every parameter + enum)
        ├─ smart tools     ← open/close/TP-SL/trailing/ladder/sizing/analysis/scanners/alerts/schedules
        ├─ ToolExecutor    ← confirmations, journal, error → hint → retry
        └─ TradingEngine   ← HEDGE vs ONE_WAY, rounding, leverage, chunking, TP/SL checks, risk rails
             ├─ BitunixREST  (validation → exact signing → rate limits → safe retries → normalization)
             └─ BitunixWS    (login, ping, 5 msg/s throttle, 300-channel sharding, reconnect, live state)
```

### Never "I can't"
Every failure comes back to the model as a structured error with the official message and a concrete fix (`hint`). The system prompt forbids "I can't"; the agent fixes parameters, switches tools, reads `api_docs`, or offers the closest alternative. Guard-rail violations return an **adjusted plan** (e.g. "20x instead of 50x", "qty 0.012 to keep risk at 1%"), never a flat refusal. If the user explicitly overrides, the agent can pass `skip_risk=true`.

### Safety you control
- `CONFIRM_TRADES=always|never|above` — the agent shows a ticket and waits for "yes" (`confirm_action`).
- Kill switch, max leverage, max notional, max risk per trade, daily loss limit, stop-loss requirement, symbol allow list.
- Every exchange action is journaled in SQLite (`trade_journal` tool, `/v1/journal`).
- The brain must be able to call tools. `LLM_MODEL=auto` only accepts a model that answers with a real `tool_calls` response and skips chat-only ones; with no tool-capable model the agent refuses instead of inventing balances, positions or prices.
- Telegram/Slack allow lists by user id; HTTP API protected by a bearer token.
- POST requests are never blindly re-sent after a network error; every order carries a clientId so state can be checked.

## Doc vs live-API differences handled for you
Verified against the live API on 2026-11-26:
- `get_funding_rate` returns an object (doc example shows a list) and the rate in **percent** units; history returns plain fractions.
- `get_kline` returns newest-first with string times → normalized to oldest-first integer ms.
- `defaultMarginMode` comes back as `"1"`/`"2"`.
- TP/SL stop types: table says `MARK_PRICE`/`LAST_PRICE`, some examples say `MARK`/`LAST` → both accepted, full names sent.
- `cancel_orders` table lists `orderId/clientId` at top level; they belong inside `orderList` items.
- `cancel_all_orders` returns `orderId` while the table says `id` → both keys provided.
- WS `unsubscribe` example uses `channel`, table uses `ch` → both sent.
- HEDGE close follows the official table (close long = `BUY`+`CLOSE`+`positionId`); ONE_WAY close uses the opposite side + `reduceOnly`. If Bitunix rejects the shape with a parameter error, the engine retries with the other documented form (a rejected request executes nothing).

## When Bitunix updates the docs
```bash
python tools/fetch_docs.py     # re-download all 50 pages
python tools/gen_spec.py       # rebuild spec + typed methods
python tools/gen_parameters_md.py
pytest                         # tells you exactly which field changed
```
New endpoints are reachable immediately through the `raw_request` tool.

## Interfaces

**Telegram**: create a bot with @BotFather, set `TELEGRAM_BOT_TOKEN`, send `/start` once to see your user id, put it in `TELEGRAM_ALLOWED_USER_IDS`, restart. Commands: `/status /positions /kill /dryrun on|off /reset`.

**Slack**: create an app, enable Socket Mode (app token `xapp-…` with `connections:write`), bot scopes `app_mentions:read chat:write im:history im:read im:write`, subscribe to `app_mention` and `message.im`, install, set both tokens.

**Android**: see `ANDROID.md`. The server exposes `/v1/chat`, `/v1/tools/{name}`, `/v1/confirm/{id}`, `/v1/stream` (live pushes) and status at `/health`.

**Any OpenAI-compatible app (e.g. Agent Trader)**: J-Rock also speaks the OpenAI API, so any app that takes a
"Base URL + API key" can use J-Rock as its brain:

| Field in the app | Value |
|---|---|
| Base URL | `https://your-domain` (e.g. your Railway domain, no port) |
| API key | your `API_TOKEN` |
| Model | `j-rock` |

Endpoints: `GET /v1/models`, `POST /v1/chat/completions`. J-Rock keeps its own memory, so only the newest user message is used.

## Files
```
bitunix_agent/
  exchange/   spec_generated.py (from docs) · endpoints_generated.py (35 typed methods) · rest.py · ws.py · ws_spec.py
              signing.py · validation.py · errors.py · constants.py · symbols.py · rate_limit.py
  engine/     trading.py · risk.py · indicators.py · monitor.py
  agent/      core.py · tools.py · llm.py
  interfaces/ telegram_bot.py · slack_bot.py · http_api.py
  storage/    db.py
docs_snapshot/  official pages as text + parsed tables
tools/          fetch_docs.py · gen_spec.py · gen_parameters_md.py
tests/          spec-vs-docs, signing, every endpoint request, validation, engine, agent loop, LLM adapters, HTTP API, live public
```

Trading futures with leverage can lose more than you expect quickly. The analysis tools give opinions from data, not guarantees.


## J-Rock as a full agent (everything from chat, no .env needed)

Talk to it in Telegram or Slack:

| You say | It does |
|---|---|
| `set LLM_PROVIDER=deepseek` then `set LLM_API_KEY=sk-...` | sets its brain (works even before it has an LLM) |
| `oauth login codex`, then paste the localhost redirect back (`oauth codex <url>`) — or `oauth login codex device` → `oauth codex done` | ChatGPT/Codex subscription brain — built-in OAuth client, **no client id/key in .env** |
| `oauth login copilot` → `oauth copilot done` | GitHub Copilot subscription brain (device flow, no client id in .env) |
| `oauth gateway add http://127.0.0.1:20128/v1` | any gateway you already logged into (9Router etc.); key optional |
| `/gateway` in Telegram, or open `https://your-domain/gateway` | web OAuth gateway: **Login with Telegram** + Add Connection buttons (same connections) |
| `set BITUNIX_API_KEY=...`, `set DRY_RUN=false`, `settings`, `restart` | any setting, stored in data/agent.db |
| "learn this skill: ..." / "install the skill at <url>" | saves a markdown skill, follows it when relevant |
| "add the MCP server https://host/mcp with token X" / "add MCP: npx -y @modelcontextprotocol/server-filesystem /sdcard" | connects it, its tools become J-Rock's tools |
| "make a tool that ..." | writes a Python tool, loads it, tests it |
| "review your code", "fix the bug in X", "clone github.com/me/app and fix its tests" | reads, edits, runs tests, commits and pushes |

The first person who messages the bot (or logs in at `/gateway` with Telegram) becomes its owner (allow-list saved automatically).
The HTTP API refuses remote requests until you `set API_TOKEN=...` because it can run code — or log in with
Telegram at `/gateway` once and a token is created and stored for you (no .env editing).
OAuth brains (`LLM_PROVIDER=codex|copilot|gateway`) need **no client id in .env**: the public Codex/Copilot OAuth
clients are built in, exactly like a gateway dashboard's "Add Connection". `CODEX_CLIENT_ID` /
`GITHUB_COPILOT_CLIENT_ID` exist only as optional overrides — retired or wrong-case values left in env
(the old `...hrengo` / uppercase-`CKXa` Codex ids, the VS Code Copilot app id whose device endpoint 404s)
are detected and ignored in favour of the built-ins. (The standalone top-level gateway bot in
`main.py`/`oauth_gateway.py`/`telegram_oauth.py` shares the same built-ins; its `/login` menu offers Codex,
GitHub Copilot, OpenCode Console, Kilo Gateway and Hermes (Nous Research) — all device-flow — plus Kiro
marked unavailable (it has no third-party OAuth outside its own apps). `OAUTH_ENCRYPTION_KEY` should be set on
ephemeral hosts. With `DATABASE_URL` set, standalone tokens also persist in Neon (`oauth_tokens` table)
and are loaded back at startup, so `/login` logins survive redeploys — provided `OAUTH_ENCRYPTION_KEY`
is pinned (otherwise the Neon copies are encrypted with a per-boot file key and become undecryptable).
Kilo additionally needs this bot reachable at its public domain: Kilo fetches the OAuth
client metadata document from `<OAUTH_REDIRECT_URI origin>/oauth/client.json` (served by `main.py`) during
login, so that origin must actually route to the bot.) Deployment runs the agent only
(`python -m bitunix_agent`, per `Procfile`/`railway.json`): Telegram chat, `/gateway` web login and the
`oauth login …` chat commands all come from the agent itself. `main.py` remains in the repo as an
alternative standalone gateway dashboard — do not run it alongside the agent with the same bot token
(they would fight over updates).
On Railway, set `DATABASE_URL` (Neon/Postgres) or attach a Volume at `/app/data` so settings, skills and MCP servers
survive redeploys, and `set GITHUB_TOKEN=...` so J-Rock can push its own fixes (Railway then redeploys).


## Railway: variables to set

| Variable | Needed | What to put |
|---|---|---|
| `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL` (+ `LLM_BASE_URL` for `custom`) | yes | the brain. It must be able to emit `tool_calls` — `LLM_MODEL=auto` probes the gateway and skips chat-only models |
| `BITUNIX_API_KEY`, `BITUNIX_SECRET_KEY` | for trading | Bitunix API keys (Futures permission) |
| `DRY_RUN` | yes | `true` = simulate, `false` = real orders |
| `TELEGRAM_BOT_TOKEN` | for Telegram | from @BotFather. Only ONE copy of the bot may run (stop Termux if Railway runs it) |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | for Slack | `xoxb-...` and `xapp-...` |
| `API_TOKEN` | yes when you have a domain | long random secret, protects the API |
| `API_HOST` | no | leave empty or `0.0.0.0`, never your domain |
| `DATABASE_URL` | recommended | Neon/Postgres URL: memory, settings, skills and MCP survive redeploys |
| `GITHUB_TOKEN` | for self-coding | classic token with `repo` scope, so J-Rock can push its own fixes |
| `OAUTH_REDIRECT_URI` | standalone bot + Kilo | `https://your-domain/oauth/callback` — its origin must reach the standalone bot (Kilo fetches `<origin>/oauth/client.json` at login); a schemeless value is normalized to `https://` |
| `OAUTH_ENCRYPTION_KEY` | standalone bot tokens | set on ephemeral hosts (Railway without a volume) or stored gateway tokens are lost on redeploy |
| `TELEGRAM_PROXY`, `SLACK_PROXY`, `BITUNIX_PROXY`, `TELEGRAM_API_URL` | no | leave empty on Railway (they're for Iran/Termux) |

Domain: Railway > Settings > Networking > Custom domain, target port `8080`. Check `https://your-domain/health`:
it shows the WebSocket state, whether keys are set and which database is in use (`db.backend`).

Without `DATABASE_URL`, attach a Volume at `/app/data` instead, or everything set from chat is lost on redeploy.
