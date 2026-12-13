"""LLM adapters with tool calling. Internal format = OpenAI chat messages.

No vendor SDK needed: talks to the APIs over plain httpx (works on Termux/Android, no Rust packages).
Providers: openai, deepseek, openrouter, dashscope (Alibaba Model Studio / Qwen), anthropic, custom (any OpenAI-compatible URL).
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
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "model": "openai/gpt-4o-mini"},
    "dashscope": {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "anthropic": {"base_url": "https://api.anthropic.com", "model": "claude-sonnet-4-5"},
    "custom": {"base_url": None, "model": ""},
}


AUTO_NAMES = {"auto", "autosetmodelbykey", "auto_set_model_by_key", "auto-set-model-by-key"}
_SKIP = ("embed", "whisper", "tts", "audio", "speech", "transcri", "dall-e", "image", "moderation",
         "guard", "rerank", "orpheus", "safeguard", "ocr", "video")
# errors that mean "this model can't serve us" (gone, not allowed, out of quota): try the next one
_MODEL_ERRS = ("timeout/network", "model_not_found", "not_found", "does not exist", "no active", "not supported", "invalid model",
               "unknown model", "quota", "free_tier", "insufficient", "not available", "unavailable", "no endpoints",
               "too large", "context", "rate limit", "rate_limit", "tokens per minute", "unreadable body")
# errors that clear by themselves within a minute (per-minute limits, a request too big for this model's TPM):
# skip the model only briefly instead of for the full cooldown
_SHORT_ERRS = ("http 429", "[429]", "rate limit", "rate_limit", "tokens per minute", "too large", "[413]", "http 413",
               "timeout/network")
_PROBE_MAX_TOKENS = 512   # reasoning models (gpt-oss, qwen3, r1...) think first: 64 tokens was too few for the tool call


# Common names people type for LLM_PROVIDER that are really an OpenAI-compatible endpoint.
PROVIDER_ALIASES = {
    "groq": ("custom", "https://api.groq.com/openai/v1"),
    "claude": ("anthropic", None),
    "qwen": ("dashscope", None),
    "alibaba": ("dashscope", None),
    "openai-compatible": ("custom", None),
    "openai_compatible": ("custom", None),
    "compatible": ("custom", None),
}


def normalize_provider(provider: str | None, base_url: str | None) -> tuple[str, str | None]:
    """Turn whatever was typed for LLM_PROVIDER into a known provider instead of crashing the bot.

    Strips spaces/quotes and case, maps aliases (groq -> custom + Groq URL), and treats an unknown name
    as 'custom' when LLM_BASE_URL is set. Empty means openai (or custom when a base URL is set).
    Only an unknown name with no base URL is an error, because there is nowhere to send requests.
    """
    p = str(provider or "").strip().strip("'\"").strip().lower()
    url = (base_url or "").strip().strip("'\"").strip() or None
    if not p:
        return ("custom" if url else "openai"), url
    if p in PROVIDERS:
        return p, url
    if p in PROVIDER_ALIASES:
        mapped, default_url = PROVIDER_ALIASES[p]
        return mapped, url or default_url
    if url:
        log.warning("LLM_PROVIDER=%r is not a known provider; using it as 'custom' with LLM_BASE_URL", provider)
        return "custom", url
    raise ValueError(f"LLM_PROVIDER={provider!r} is not known. Use one of {list(PROVIDERS)}, "
                     "or set LLM_BASE_URL (any OpenAI-compatible URL) with LLM_PROVIDER=custom")


class LLM:
    def __init__(self, provider: str, api_key: str, model: str = "", base_url: str | None = None, temperature: float = 0.2):
        provider, base_url = normalize_provider(provider, base_url)
        self.provider = provider
        # LLM_MODEL=auto (or AutoSetModelByKey): read the endpoint's /models with this key and use the first
        # model that answers a tool call; on a model/quota error it moves to the next one by itself.
        self.auto = str(model or "").strip().lower() in AUTO_NAMES and provider != "anthropic"
        self.model = "" if self.auto else (model or PROVIDERS[provider]["model"])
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
        self.client = _HttpAnthropic(self) if provider == "anthropic" else _HttpOpenAI(self)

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
            if not retryable or attempt == retries or "insufficient_quota" in r.text:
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
        if self.provider == "anthropic":
            return await self._anthropic(system, messages, tools)
        return await self._openai(system, messages, tools)

    # ------------------------------------------------------------------ OpenAI-compatible
    async def list_models(self) -> list[str]:
        url = self.base_url[:-len("/chat/completions")] if self.base_url.endswith("/chat/completions") else self.base_url
        async with httpx.AsyncClient(timeout=30, trust_env=True) as c:
            r = await c.get(url + "/models", headers={"Authorization": f"Bearer {self.api_key}"})
        if r.status_code >= 400:
            raise RuntimeError(f"LLM HTTP {r.status_code} on /models: {r.text[:300]}")
        d = r.json()
        rows = d.get("data", d) if isinstance(d, dict) else d
        ids = [m.get("id") if isinstance(m, dict) else str(m) for m in rows or []]
        return [i for i in ids if i and not any(x in i.lower() for x in _SKIP)]

    def _ordered(self, ids: list[str]) -> list[str]:
        """LLM_MODEL_PREFER (comma list of names or name parts) goes first, in that order; the rest keep the endpoint's order."""
        prefer = [p.strip().lower() for p in os.getenv("LLM_MODEL_PREFER", "").split(",") if p.strip()]
        first = [i for p in prefer for i in ids if p in i.lower()]
        return list(dict.fromkeys(first + ids))

    def _mark_bad(self, mid: str, err: str = "") -> None:
        """Skip a failed model for LLM_AUTO_COOLDOWN_SEC (default 600). A per-minute limit or a request that was
        too big only skips it for LLM_AUTO_SHORT_COOLDOWN_SEC (default 60), so a good model isn't lost for 10 min."""
        short = any(x in (err or "").lower() for x in _SHORT_ERRS)
        name, default = ("LLM_AUTO_SHORT_COOLDOWN_SEC", 60.0) if short else ("LLM_AUTO_COOLDOWN_SEC", 600.0)
        try:
            cd = float(os.getenv(name, "") or default)
        except ValueError:
            cd = default
        self._bad_until[mid] = time.time() + cd

    async def pick_model(self) -> str:
        try:
            listed = await self.list_models()
        except Exception as e:  # noqa: BLE001
            log.warning("LLM auto model: /models failed (%s); trying the endpoint's own 'auto'", str(e)[:120])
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
        for mid in ids[:self._max_tries()]:
            try:
                out = await self._probe(mid, probe_tool)
                if not _probe_called_a_tool(out):
                    # 200 with plain text: the endpoint ignored `tools`. Such a model can chat but cannot run
                    # the agent - no tool would ever execute, so it answers data questions from imagination.
                    last = "answered without calling the probe tool (the endpoint ignores `tools`)"
                    self._mark_bad(mid, last)
                    log.warning("LLM auto model: %s %s; skipping", mid, last)
                    continue
                self.model = mid
                log.info("LLM auto model -> %s", mid)
                return mid
            except Exception as e:  # noqa: BLE001
                last = str(e)[:300]
                self._mark_bad(mid, last)
                log.warning("LLM auto model: %s failed (%s)", mid, last[:160])
        raise RuntimeError(f"LLM auto model: no listed model answered. Last error: {last}")

    def _max_tries(self) -> int:
        try:
            return max(1, int(float(os.getenv("LLM_AUTO_MAX_TRIES", "15") or 15)))
        except ValueError:
            return 15

    async def _probe(self, mid: str, probe_tool: list[dict]):
        """Ask one model to call a tool. Some endpoints reject tool_choice="required" or max_tokens with a 400
        even though the model calls tools fine - retry once in the plain form before calling the model broken."""
        self._probing = True
        try:
            msgs = [{"role": "user", "content": "Call the ping function now. It takes no arguments."}]
            try:
                return await self.client.chat.completions.create(
                    model=mid, messages=msgs, tools=probe_tool, tool_choice="required", max_tokens=_PROBE_MAX_TOKENS)
            except RuntimeError as e:
                if "http 400" not in str(e).lower() and "http 422" not in str(e).lower():
                    raise
                log.info("LLM auto model: %s rejected the strict probe (%s); retrying plain", mid, str(e)[:120])
                return await self.client.chat.completions.create(model=mid, messages=msgs, tools=probe_tool,
                                                                 tool_choice="auto")
        finally:
            self._probing = False

    async def _openai(self, system, messages, tools):
        if not self.auto:
            return await self._openai_once(system, messages, tools)
        for _ in range(self._max_tries()):
            if not self.model:
                if self._pick_lock is None:
                    self._pick_lock = asyncio.Lock()
                async with self._pick_lock:   # parallel tasks wait for one pick instead of each probing
                    if not self.model:
                        await self.pick_model()
            try:
                return await self._openai_once(system, messages, tools)
            except RuntimeError as e:
                low = str(e).lower()
                # any HTTP error from the endpoint is this model's problem (a router wraps the upstream's 413/429
                # inside its own 4xx/5xx): move to the next model instead of failing the whole request
                if "llm http" not in low and not any(x in low for x in _MODEL_ERRS):
                    raise
                log.warning("LLM auto model: %s stopped working (%s); picking another", self.model, str(e)[:160])
                self._mark_bad(self.model, low)
                self.model = ""
        raise RuntimeError("LLM auto model: several models failed in a row")

    async def _openai_once(self, system, messages, tools):
        kw: dict[str, Any] = {"model": self.model, "messages": [{"role": "system", "content": system}] + messages,
                              "temperature": self.temperature}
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
            if isinstance(obj, dict) and ("choices" in obj or "content" in obj):
                return obj
        except json.JSONDecodeError:
            pass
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
    """The auto-model probe counts only if the model actually emits a function call.

    A 200 that merely answers in text means the endpoint ignored the `tools` parameter, which makes
    it unusable as this agent's brain: the tool loop never runs and the model invents the values.
    """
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
        headers = {"Authorization": f"Bearer {llm.api_key}", "Content-Type": "application/json"}
        if llm.provider == "openrouter":
            headers.update({"HTTP-Referer": "https://github.com/bitunix-ai-agent", "X-Title": "Bitunix AI Agent"})
        kw.setdefault("stream", False)
        d = await llm._post(url, headers, kw)
        for ch in d.get("choices", []):
            ch.setdefault("message", {}).setdefault("tool_calls", None)
            ch["message"].setdefault("content", None)
            for tc in ch["message"].get("tool_calls") or []:
                tc.setdefault("function", {}).setdefault("arguments", "{}")
        return _ns(d)


class _HttpAnthropic:
    def __init__(self, llm: LLM):
        self.messages = _NS(create=self._create)
        self._llm = llm

    async def _create(self, **kw):
        llm = self._llm
        url = llm.base_url + ("" if llm.base_url.endswith("/v1/messages") else "/v1/messages")
        headers = {"x-api-key": llm.api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
        if not kw.get("tools"):
            kw.pop("tools", None)
        d = await llm._post(url, headers, kw)
        for b in d.get("content", []):
            b.setdefault("text", ""); b.setdefault("input", {})
        return _NS(content=[_NS(**b) for b in d.get("content", [])])
