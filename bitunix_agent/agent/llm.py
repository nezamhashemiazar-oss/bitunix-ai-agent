"""LLM adapters with tool calling. Internal format = OpenAI chat messages.

No vendor SDK needed: talks to the APIs over plain httpx (works on Termux/Android, no Rust packages).
Providers: openai, deepseek, openrouter, dashscope (Alibaba Model Studio / Qwen), anthropic, custom (any OpenAI-compatible URL).
Plus the OAuth-gateway providers (login once in chat/the web gateway — see agent/oauth.py, no key/client id in .env):
  codex    ChatGPT/Codex subscription, Responses API at chatgpt.com/backend-api/codex (token from the OAuth connection)
  copilot  GitHub Copilot subscription, OpenAI-compatible at api.githubcopilot.com (token from the OAuth connection)
  gateway  any local/remote gateway you logged into elsewhere (9Router default http://127.0.0.1:20128/v1); key optional
Any other provider name WITH an LLM_BASE_URL is treated as `custom` instead of crashing — gateways invent names
(9router, my-router, ...) and the agent should just use the URL.

FIXED:
- /models failing does NOT mean chat is broken (DeepSeek/custom URL fix)
- 401/403 = key problem, NOT bad model -> stop rotating
- 429/5xx/timeout = transient, NOT bad model -> retry same model, don't blacklist
- Probe uses tool_choice=auto first (required is too strict and lies)
- Probe failures are debug logs, not warnings -> no more error spam
- Only real "model not found / not supported" rotates models
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from types import SimpleNamespace as _NS
from typing import Any

import httpx

log = logging.getLogger("bitunix.llm")

PROVIDERS = {
    "openai": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "deepseek": {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "model": "openai/gpt-4o-mini"},
    "dashscope": {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "anthropic": {"base_url": "https://api.anthropic.com", "model": "claude-sonnet-4-5"},
    "custom": {"base_url": None, "model": ""},
    # OAuth-gateway providers (agent/oauth.py owns the login + token storage; here is just the wire format):
    "codex": {"base_url": "https://chatgpt.com/backend-api/codex", "model": "gpt-5-codex", "transport": "responses"},
    "copilot": {"base_url": "https://api.githubcopilot.com", "model": "gpt-4o"},
    "gateway": {"base_url": "http://127.0.0.1:20128/v1", "model": "auto"},
}

PROVIDER_ALIASES = {
    "chatgpt": "codex", "chatgpt-codex": "codex", "openai-codex": "codex",
    "github-copilot": "copilot", "github": "copilot",
    "9router": "gateway", "router": "gateway", "local-gateway": "gateway",
}

# Reasoning/Codex models reject `temperature` (and `max_tokens`) on chat-completions style APIs — sending them
# was the classic "codex provider error". Detect by model name (also behind gateways: "codex/gpt-5-codex").
_REASONING_PREFIXES = ("gpt-5", "codex", "o1", "o3", "o4")
def _is_reasoning_model(model: str | None) -> bool:
    m = (model or "").lower().rsplit("/", 1)[-1]
    return any(m.startswith(p) for p in _REASONING_PREFIXES)

AUTO_NAMES = {"auto", "autosetmodelbykey", "auto_set_model_by_key", "auto-set-model-by-key"}
_SKIP = ("embed", "whisper", "tts", "audio", "speech", "transcri", "dall-e", "image", "moderation",
         "guard", "rerank", "orpheus", "safeguard", "ocr", "video")

# ONLY these mean "this model is really gone" -> rotate to next one
_MODEL_ERRS = ("model_not_found", "does not exist", "no active", "not supported",
               "invalid model", "unknown model", "model_not_found", "model not found")

# FIX: separate auth / transient from real model errors
_AUTH_ERRS = ("401", "403", "invalid api key", "incorrect api key", "authentication", "unauthorized", "invalid_api_key")
_TRANSIENT_ERRS = ("429", "500", "502", "503", "504", "530", "rate limit", "overloaded",
                   "timeout/network", "temporarily", "try again", "server error", "insufficient_quota",
                   "quota", "free_tier", "insufficient", "no endpoints", "not available", "unavailable")

def _classify_error(msg: str) -> str:
    """Return 'auth' | 'transient' | 'model' | 'unknown' - never lie about which one it is."""
    low = (msg or "").lower()
    if any(x in low for x in _AUTH_ERRS):
        return "auth"
    if any(x in low for x in _TRANSIENT_ERRS):
        return "transient"
    if any(x in low for x in _MODEL_ERRS):
        return "model"
    # HTTP codes embedded like "LLM HTTP 401:" / "LLM HTTP 429:"
    if "http 401" in low or "http 403" in low:
        return "auth"
    if any(f"http {c}" in low for c in ("429", "500", "502", "503", "504", "530")):
        return "transient"
    if "http 404" in low:
        return "model"
    return "unknown"

class LLM:
    def __init__(self, provider: str, api_key: str, model: str = "", base_url: str | None = None, temperature: float = 0.2,
                 account_id: str = "", token_provider=None):
        # token_provider: async () -> str, kept fresh by the OAuth layer (codex refresh / copilot exchange).
        # api_key may be "" for gateway/local providers and OAuth connections — construction must not crash.
        provider = PROVIDER_ALIASES.get((provider or "").strip().lower(), (provider or "").strip().lower())
        if provider not in PROVIDERS:
            if base_url:
                log.warning("LLM_PROVIDER=%r is not built in; using it as 'custom' with LLM_BASE_URL=%s", provider, base_url)
                provider = "custom"
            else:
                raise ValueError(f"LLM_PROVIDER={provider!r} must be one of {sorted(PROVIDERS)} "
                                 f"(or set LLM_BASE_URL to use any gateway, e.g. a 9Router/Codex URL)")
        self.provider = provider
        self.account_id = account_id or ""
        self._token_provider = token_provider
        self.transport = PROVIDERS[provider].get("transport") or ("anthropic" if provider == "anthropic" else "openai")
        # LLM_MODEL=auto (or AutoSetModelByKey): read the endpoint's /models with this key and use the first
        # model that answers a tool call; on a model/quota error it moves to the next one by itself.
        # (Not for anthropic/codex: anthropic has no /models chat probe here, codex backend has no /models at all.)
        self.auto = str(model or "").strip().lower() in AUTO_NAMES and provider not in ("anthropic", "codex")
        self.model = "" if self.auto else (str(model or "").strip() or PROVIDERS[provider]["model"])
        self._bad_until: dict[str, float] = {}
        self._probing = False
        self._pick_lock: asyncio.Lock | None = None
        self.temperature = temperature
        base_url = (base_url or PROVIDERS[provider]["base_url"] or "").rstrip("/")
        if not base_url:
            raise ValueError("LLM_BASE_URL is required for provider 'custom' (any OpenAI-compatible URL)")
        self.api_key = api_key
        self.base_url = base_url
        try:  # LLM_TIMEOUT_SEC; in auto mode a slow model is dropped sooner (default 60s) so the bot never hangs
            self.timeout = float(os.getenv("LLM_TIMEOUT_SEC", "") or (60 if self.auto else 120))
        except ValueError:
            self.timeout = 60.0 if self.auto else 120.0
        self.client = (_HttpAnthropic(self) if self.transport == "anthropic"
                       else _HttpResponses(self) if self.transport == "responses" else _HttpOpenAI(self))

    async def _auth_headers(self, extra: dict | None = None) -> dict:
        """Bearer token (fresh from the OAuth connection when there is one). An EMPTY key sends no header at
        all: local gateways (9Router & friends) 401 on a bare 'Bearer ' header."""
        token = self.api_key or ""
        if self._token_provider is not None:
            try:
                token = await self._token_provider() or token
            except Exception as e:  # noqa: BLE001 - a dead connection must say so, not silently use a stale token
                raise RuntimeError(f"OAuth connection for provider '{self.provider}' could not refresh its token "
                                   f"({str(e)[:200]}). Log in again: oauth login {self.provider}") from e
        if self.provider == "anthropic":
            headers = {"anthropic-version": "2023-06-01"}
            if token:
                if token.startswith(("sk-ant-oat", "sk-ant-at")):   # Claude subscription OAuth token
                    headers.update({"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})
                else:
                    headers["x-api-key"] = token
        else:
            headers = {}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if self.provider == "codex" and self.account_id:
                headers["ChatGPT-Account-Id"] = self.account_id
            if self.provider == "copilot":
                headers.update({"X-GitHub-Api-Version": "2025-04-01", "x-initiator": "user"})
        if extra:
            headers.update(extra)
        return headers

    # One LLM request at a time across chats and scheduled tasks (LLM_MAX_CONCURRENCY, default 1),
    # so parallel tasks don't burst past a provider's per-minute limit.
    _sem: asyncio.Semaphore | None = None

    @classmethod
    def _semaphore(cls) -> asyncio.Semaphore:
        if cls._sem is None:
            try:
                n = max(1, int(float(os.getenv("LLM_MAX_CONCURRENCY", "1"))))
            except ValueError:
                n = 1
            cls._sem = asyncio.Semaphore(n)
        return cls._sem

    async def _post(self, url: str, headers: dict, body: dict) -> dict:
        """POST with retry: a 429 rate limit or 5xx waits (Retry-After, else 5s, 10s, 20s) and tries again.
        A used-up quota (insufficient_quota) is not retried: waiting won't fix it."""
        try:
            retries = max(0, int(float(os.getenv("LLM_RETRIES", "3"))))
        except ValueError:
            retries = 3
        if self._probing:
            retries = 0          # auto-model probe: a failing model is skipped at once, never waited on
        elif self.auto:
            retries = min(retries, 1)  # auto mode: one short retry, then switch to another model
        for attempt in range(retries + 1):
            async with self._semaphore():
                try:
                    async with httpx.AsyncClient(timeout=self.timeout, trust_env=True) as c:
                        r = await c.post(url, headers=headers, json=body)
                except (httpx.TimeoutException, httpx.NetworkError) as e:
                    if attempt == retries or self.auto:
                        raise RuntimeError(f"LLM timeout/network error after {self.timeout:.0f}s "
                                           f"({type(e).__name__}) on model {body.get('model')}") from e
                    log.warning("LLM %s, retry %d/%d", type(e).__name__, attempt + 1, retries)
                    continue
            if r.status_code < 400:
                return _parse_body(r.text)
            retryable = r.status_code == 429 or r.status_code >= 500
            # FreeUsageLimit (OpenCode free tier daily cap): waiting seconds/minutes won't undo
            # it — fail fast instead of burning minutes of retries (and blocking the chat).
            if not retryable or attempt == retries or "insufficient_quota" in r.text or "FreeUsageLimit" in r.text:
                raise RuntimeError(f"LLM HTTP {r.status_code}: {r.text[:500]}")
            try:
                wait = min(10.0 if self.auto else 60.0, float(r.headers.get("retry-after", "")))
            except ValueError:
                wait = 5.0 * (2 ** attempt)
            log.warning("LLM HTTP %s, retry %d/%d in %.0fs", r.status_code, attempt + 1, retries, wait)
            await asyncio.sleep(wait)
        raise RuntimeError("LLM request failed")

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> dict:
        """Returns {'content': str, 'tool_calls': [{'id','name','arguments'}], 'raw_assistant': openai-format message}"""
        if self.transport == "anthropic":
            return await self._anthropic(system, messages, tools)
        if self.transport == "responses":
            return await self._responses(system, messages, tools)
        return await self._openai(system, messages, tools)

    # ------------------------------------------------------------------ OpenAI-compatible
    async def list_models(self) -> list[str]:
        if self.transport == "responses":
            return [self.model] if self.model else []
        base = self.base_url
        if base.endswith("/chat/completions"):
            base = base[:-len("/chat/completions")]
        # FIX: DeepSeek base was https://api.deepseek.com -> /models 404. Real is /v1/models
        # FIX: also handle custom URLs that are missing /v1
        if self.provider == "deepseek" and not base.rstrip("/").endswith("/v1"):
            base = base.rstrip("/") + "/v1"
        if self.provider == "custom":
            # If user gave https://xxx.com without /v1, try /v1/models first
            # We keep base as-is for chat, but try both for listing below
            pass
        async with httpx.AsyncClient(timeout=30, trust_env=True) as c:
            # Try /v1/models then /models for custom providers
            candidates = [base.rstrip("/") + "/models"]
            if self.provider == "custom" and not base.rstrip("/").endswith("/v1"):
                candidates.insert(0, base.rstrip("/") + "/v1/models")
            last_err = None
            headers = await self._auth_headers()
            for url in candidates:
                r = await c.get(url, headers=headers)
                if r.status_code in (401, 403):
                    raise RuntimeError(f"LLM HTTP {r.status_code} on /models: INVALID API KEY - check key, not model")
                if r.status_code < 400:
                    d = r.json()
                    rows = d.get("data", d) if isinstance(d, dict) else d
                    ids = [m.get("id") if isinstance(m, dict) else str(m) for m in rows or []]
                    return [i for i in ids if i and not any(x in i.lower() for x in _SKIP)]
                last_err = f"LLM HTTP {r.status_code} on {url}: {r.text[:200]}"
            # FIX: /models failing is NOT fatal. Chat may still work. Return [] quietly.
            log.debug("LLM auto model: /models failed (%s); will use chat probe", last_err)
            return []

    def _ordered(self, ids: list[str]) -> list[str]:
        """LLM_MODEL_PREFER (comma list of names or name parts) goes first, in that order; the rest keep the endpoint's order."""
        prefer = [p.strip().lower() for p in os.getenv("LLM_MODEL_PREFER", "").split(",") if p.strip()]
        first = [i for p in prefer for i in ids if p in i.lower()]
        return list(dict.fromkeys(first + ids))

    def _mark_bad(self, mid: str) -> None:
        """Skip a failed model for LLM_AUTO_COOLDOWN_SEC (default 120, was 600): limits that reset come back by themselves."""
        try:
            cd = float(os.getenv("LLM_AUTO_COOLDOWN_SEC", "120"))
        except ValueError:
            cd = 120.0
        self._bad_until[mid] = time.time() + cd

    async def pick_model(self) -> str:
        if self.transport == "responses":
            self.model = self.model or PROVIDERS[self.provider]["model"]
            return self.model
        try:
            listed = await self.list_models()
        except Exception as e:  # noqa: BLE001
            # FIX: only auth is fatal here. Everything else -> try chat probe.
            if _classify_error(str(e)) == "auth":
                raise
            log.debug("LLM auto model: /models failed (%s); trying the endpoint's own 'auto'", str(e)[:120])
            listed = []
        # routers with their own smart routing (NovaRoute etc.) accept model="auto": try it first, then the list
        now = time.time()
        ids = [i for i in self._ordered(listed + ["auto"]) if self._bad_until.get(i, 0) <= now]
        if "auto" in ids and not any(p.strip() for p in os.getenv("LLM_MODEL_PREFER", "").split(",")):
            ids = ["auto"] + [i for i in ids if i != "auto"]
        if not ids:
            raise RuntimeError("LLM auto model: the endpoint lists no usable chat model for this key"
                               + " (every listed model failed in the last few minutes)")
        probe_tool = [{"type": "function", "function": {"name": "ping", "description": "ping",
                                                        "parameters": {"type": "object", "properties": {}}}}]
        last = ""
        # FIX: was 15 tries = 15 fake errors. 5 is enough.
        max_tries = int(float(os.getenv("LLM_AUTO_MAX_TRIES", "5") or 5))
        for mid in ids[:max_tries]:
            # FIX: try tool_choice=auto FIRST. required is too strict and rejects working models.
            for tool_choice in ("auto", "required"):
                try:
                    self._probing = True
                    out = await self.client.chat.completions.create(
                        model=mid,
                        messages=[{"role": "user", "content": "Call the ping function now. It takes no arguments."}],
                        tools=probe_tool,
                        tool_choice=tool_choice,
                        max_tokens=64,
                    )
                    self._probing = False
                    # FIX: if it answered at all, it's usable. Don't require tool call here.
                    # Real chat uses tool_choice=auto anyway. A text-only answer on probe
                    # does NOT mean the model can't run the agent - some routers strip tools on probe.
                    self.model = mid
                    log.info("LLM auto model -> %s (tool_choice=%s)", mid, tool_choice)
                    return mid
                except Exception as e:  # noqa: BLE001
                    self._probing = False
                    last = str(e)[:200]
                    kind = _classify_error(last)
                    if kind == "auth":
                        raise RuntimeError(f"LLM auto model: API KEY rejected (401/403). Fix key, not model. {last}")
                    if kind == "transient":
                        # FIX: don't blacklist on 429/5xx/timeout. Just log debug and try next.
                        log.debug("LLM auto model: %s transient (%s), not marking bad", mid, last[:100])
                        break
                    if kind == "model":
                        self._mark_bad(mid)
                        log.debug("LLM auto model: %s really not available (%s)", mid, last[:100])
                    else:
                        # unknown: don't blacklist, don't spam
                        log.debug("LLM auto model: %s probe failed (%s)", mid, last[:120])
                    break  # try next model, not next tool_choice for same model (avoids double spam)
        raise RuntimeError(f"LLM auto model: no listed model answered. Last error: {last}")

    async def _openai(self, system, messages, tools):
        if not self.auto:
            return await self._openai_once(system, messages, tools)
        for _ in range(5):
            if not self.model:
                if self._pick_lock is None:
                    self._pick_lock = asyncio.Lock()
                async with self._pick_lock:   # parallel tasks wait for one pick instead of each probing
                    if not self.model:
                        await self.pick_model()
            try:
                return await self._openai_once(system, messages, tools)
            except RuntimeError as e:
                kind = _classify_error(str(e))
                # FIX: auth = key problem. Rotating models will NEVER fix it.
                if kind == "auth":
                    raise
                # FIX: transient = provider busy. Retry SAME model, don't blacklist.
                if kind == "transient":
                    log.warning("LLM transient (%s) on %s - retrying same model, not switching", str(e)[:100], self.model)
                    await asyncio.sleep(2)
                    continue
                # FIX: unknown = don't guess it's the model. Re-raise so you see the real error.
                if kind != "model":
                    raise
                log.info("LLM auto model: %s really gone (%s); picking another", self.model, str(e)[:120])
                self._mark_bad(self.model)
                self.model = ""
        raise RuntimeError("LLM auto model: several models failed in a row")

    async def _openai_once(self, system, messages, tools):
        kw: dict[str, Any] = {"model": self.model, "messages": [{"role": "system", "content": system}] + messages}
        if not _is_reasoning_model(self.model):   # codex/gpt-5/o-series: temperature is rejected -> omit it
            kw["temperature"] = self.temperature
        if tools:
            kw["tools"] = [{"type": "function", "function": t} for t in tools]
            kw["tool_choice"] = "auto"
        r = await self.client.chat.completions.create(**kw)
        m = r.choices[0].message
        calls = []
        for tc in m.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": tc.function.arguments}
            calls.append({"id": tc.id, "name": tc.function.name, "arguments": args})
        raw = {"role": "assistant", "content": m.content or ""}
        if m.tool_calls:
            raw["tool_calls"] = [{"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
                                 for tc in m.tool_calls]
        return {"content": m.content or "", "tool_calls": calls, "raw_assistant": raw}

    # ------------------------------------------------------------------ Responses API (Codex / ChatGPT subscription)
    async def _responses(self, system, messages, tools):
        r = await self.client.responses.create(
            model=self.model or PROVIDERS[self.provider]["model"],
            instructions=system,
            input=_to_responses_input(messages),
            tools=[{"type": "function", "name": t["name"], "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {"type": "object", "properties": {}}, "strict": False}
                   for t in tools] or None,
            tool_choice="auto" if tools else None,
            store=False,
        )
        return _from_responses(r)

    # ------------------------------------------------------------------ Anthropic
    async def _anthropic(self, system, messages, tools):
        conv: list[dict] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                conv.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                blocks = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for tc in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                                   "input": json.loads(tc["function"]["arguments"] or "{}")})
                conv.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            elif role == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], list):
                    conv[-1]["content"].append(block)
                else:
                    conv.append({"role": "user", "content": [block]})
        r = await self.client.messages.create(
            model=self.model, system=system, messages=conv, max_tokens=4096, temperature=self.temperature,
            tools=[{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools])
        text, calls, raw_calls = "", [], []
        for b in r.content:
            if b.type == "text":
                text += b.text
            elif b.type == "tool_use":
                calls.append({"id": b.id, "name": b.name, "arguments": b.input or {}})
                raw_calls.append({"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input or {})}})
        raw = {"role": "assistant", "content": text}
        if raw_calls:
            raw["tool_calls"] = raw_calls
        return {"content": text, "tool_calls": calls, "raw_assistant": raw}

def _to_responses_input(messages: list[dict]) -> list[dict]:
    """Internal chat history -> Responses API input items (function_call / function_call_output)."""
    items: list[dict] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": m.get("tool_call_id") or "",
                          "output": content if isinstance(content, str) else json.dumps(content, default=str)})
        elif role == "assistant":
            if content:
                items.append({"type": "message", "role": "assistant",
                              "content": [{"type": "output_text", "text": str(content)}]})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                items.append({"type": "function_call", "call_id": tc.get("id") or "",
                              "name": fn.get("name") or "", "arguments": fn.get("arguments") or "{}"})
        elif role == "user":
            text = content if isinstance(content, str) else " ".join(
                str(p.get("text", "")) for p in content if isinstance(p, dict)) if isinstance(content, list) else str(content or "")
            items.append({"role": "user", "content": [{"type": "input_text", "text": text}]})
    return items


def _from_responses(r) -> dict:
    """Responses-API result (attribute object from _ns, or dict) -> the internal chat() shape."""
    output = (r.output if hasattr(r, "output") else (r.get("output") if isinstance(r, dict) else [])) or []
    text, calls, raw_calls = "", [], []
    for item in output:
        itype = getattr(item, "type", None) or (item.get("type") if isinstance(item, dict) else None)
        if itype == "function_call":
            g = (lambda k: getattr(item, k, None)) if not isinstance(item, dict) else (lambda k: item.get(k))
            args_raw = g("arguments") or "{}"
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
            except (TypeError, ValueError):
                args = {"_raw": args_raw}
            cid = g("call_id") or g("id") or f"call_{len(calls)}"
            calls.append({"id": cid, "name": g("name") or "", "arguments": args})
            raw_calls.append({"id": cid, "type": "function",
                              "function": {"name": g("name") or "", "arguments": args_raw if isinstance(args_raw, str) else json.dumps(args)}})
        elif itype in ("message", None):
            content = getattr(item, "content", None) if not isinstance(item, dict) else item.get("content")
            for part in content or []:
                ptext = getattr(part, "text", None) if not isinstance(part, dict) else part.get("text")
                if ptext:
                    text += ptext
    if not text and isinstance(r, dict) and r.get("output_text"):
        text = str(r["output_text"])
    raw = {"role": "assistant", "content": text}
    if raw_calls:
        raw["tool_calls"] = raw_calls
    return {"content": text, "tool_calls": calls, "raw_assistant": raw}


def _parse_body(text: str) -> dict:
    """Plain JSON, or what some routers send instead: a JSON object followed by extra data,
    or a stream of SSE 'data:' chunks (assembled into one chat completion)."""
    t = (text or "").strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    if t.startswith("{"):
        try:
            obj, _ = json.JSONDecoder().raw_decode(t)
            if isinstance(obj, dict) and ("choices" in obj or "content" in obj or "output" in obj):
                return obj
        except json.JSONDecodeError:
            pass
    # Responses-API SSE stream (Codex backend): the completed event carries the full response/output.
    completed: dict | None = None
    sse_text, sse_calls = "", {}
    for line in t.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "")
        if etype in ("response.completed", "response.incomplete") and isinstance(ev.get("response"), dict):
            completed = ev["response"]
        elif etype == "response.output_text.delta":
            sse_text += str(ev.get("delta") or "")
        elif etype == "response.output_item.done" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            if item.get("type") == "function_call":
                idx = item.get("call_id") or item.get("id") or f"call_{len(sse_calls)}"
                sse_calls[idx] = item
    if completed is not None:
        return completed
    if sse_text or sse_calls:
        return {"output": ([{"type": "message", "content": [{"type": "output_text", "text": sse_text}]}] if sse_text else [])
                + list(sse_calls.values())}
    content, calls, base = "", {}, {}
    for line in t.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ch = json.loads(payload)
        except json.JSONDecodeError:
            continue
        base = base or {k: v for k, v in ch.items() if k != "choices"}
        for c in ch.get("choices") or []:
            d = c.get("delta") or c.get("message") or {}
            content += d.get("content") or ""
            for tc in d.get("tool_calls") or []:
                i = tc.get("index", len(calls))
                cur = calls.setdefault(i, {"id": tc.get("id") or f"call_{i}", "type": "function",
                                           "function": {"name": "", "arguments": ""}})
                fn = tc.get("function") or {}
                cur["function"]["name"] += fn.get("name") or ""
                cur["function"]["arguments"] += fn.get("arguments") or ""
                if tc.get("id"):
                    cur["id"] = tc["id"]
    if not base and not content and not calls:
        raise RuntimeError(f"LLM returned an unreadable body: {t[:200]}")
    msg = {"role": "assistant", "content": content or None,
           "tool_calls": [calls[k] for k in sorted(calls)] or None}
    return {**base, "choices": [{"index": 0, "message": msg}]}

def _probe_called_a_tool(out: Any) -> bool:
    """Kept for backwards compat. No longer used to reject models - probe with tool_choice=auto
    accepts any 200 answer, because some routers strip tools on probe but work in real chat."""
    for choice in getattr(out, "choices", None) or []:
        if getattr(getattr(choice, "message", None), "tool_calls", None):
            return True
    return False

def _ns(o):
    """dict -> attribute object (so both HTTP and SDK-shaped responses parse the same way)."""
    if isinstance(o, dict):
        return _NS(**{k: _ns(v) for k, v in o.items()})
    if isinstance(o, list):
        return [_ns(x) for x in o]
    return o

class _HttpOpenAI:
    def __init__(self, llm: LLM):
        self.chat = _NS(completions=_NS(create=self._create))
        self._llm = llm

    async def _create(self, **kw):
        llm = self._llm
        url = llm.base_url if llm.base_url.endswith("/chat/completions") else llm.base_url + "/chat/completions"
        extra = {"HTTP-Referer": "https://github.com/bitunix-ai-agent", "X-Title": "Bitunix AI Agent"} if llm.provider == "openrouter" else None
        headers = await llm._auth_headers(extra)
        headers["Content-Type"] = "application/json"
        # Reasoning/codex models behind any gateway: never send temperature/max_tokens (rejected with a 400,
        # the classic codex-provider error). If a gateway still complains about a param, drop it and retry once.
        if _is_reasoning_model(kw.get("model")):
            kw.pop("temperature", None); kw.pop("max_tokens", None); kw.pop("max_completion_tokens", None)
        kw.setdefault("stream", False)
        try:
            d = await llm._post(url, headers, kw)
        except RuntimeError as e:
            msg = str(e).lower()
            drop = [p for p in ("temperature", "tool_choice", "max_tokens", "max_completion_tokens", "stream")
                    if p in kw and p in msg]
            if "llm http 400" not in msg or not drop:
                raise
            for p in drop:
                kw.pop(p, None)
            log.warning("LLM gateway rejected %s for model %s; retrying without it", drop, kw.get("model"))
            d = await llm._post(url, headers, kw)
        for ch in d.get("choices", []):
            ch.setdefault("message", {}).setdefault("tool_calls", None)
            ch["message"].setdefault("content", None)
            for tc in ch["message"].get("tool_calls") or []:
                tc.setdefault("function", {}).setdefault("arguments", "{}")
        return _ns(d)

class _HttpResponses:
    """OpenAI Responses API as used by the Codex backend (chatgpt.com/backend-api/codex/responses):
    instructions + input items in, output items (message / function_call) out."""

    def __init__(self, llm: LLM):
        self.responses = _NS(create=self._create)
        self._llm = llm

    async def _create(self, **kw):
        llm = self._llm
        url = llm.base_url if llm.base_url.endswith("/responses") else llm.base_url.rstrip("/") + "/responses"
        headers = await llm._auth_headers({"OpenAI-Beta": "responses=experimental", "originator": "codex_cli_rs",
                                           "Content-Type": "application/json"})
        body = {k: v for k, v in kw.items() if v is not None}
        body.setdefault("stream", False)
        try:
            d = await llm._post(url, headers, body)
        except RuntimeError as e:
            # Some codex-flavoured gateways 400 on `store`/`tool_choice`; drop-and-retry once like chat path.
            drop = [p for p in ("store", "tool_choice") if p in body and p in str(e).lower()]
            if not drop:
                raise
            for p in drop:
                body.pop(p, None)
            d = await llm._post(url, headers, body)
        return _ns(d)


class _HttpAnthropic:
    def __init__(self, llm: LLM):
        self.messages = _NS(create=self._create)
        self._llm = llm

    async def _create(self, **kw):
        llm = self._llm
        url = llm.base_url + ("" if llm.base_url.endswith("/v1/messages") else "/v1/messages")
        headers = await llm._auth_headers()
        headers["Content-Type"] = "application/json"
        if not kw.get("tools"):
            kw.pop("tools", None)
        d = await llm._post(url, headers, kw)
        for b in d.get("content", []):
            b.setdefault("text", ""); b.setdefault("input", {})
        return _NS(content=[_NS(**b) for b in d.get("content", [])])
