"""LLM adapters with tool calling. Internal format = OpenAI chat messages.

No vendor SDK needed: talks to the APIs over plain httpx (works on Termux/Android, no Rust packages).
Providers: openai, deepseek, openrouter, dashscope (Alibaba Model Studio / Qwen), anthropic, custom (any OpenAI-compatible URL).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from email.utils import parsedate_to_datetime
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
_QUOTA_ERRS = ("http 402", "[402]", "insufficient", "quota_exceeded", "quota exceeded", "quota exhausted", "free_tier",
               "exceeded your current quota", "balance", "billing", "payment required", "credits",
               "daily limit", "tokens per day", "requests per day")
_PERMANENT_ERRS = ("http 404", "http 403", "http 401", "[401]", "model_not_found", "invalid model", "unknown model", "does not exist",
                   "no active", "no credentials", "access denied", "model not allowed", "ignores `tools`",
                   "without calling the probe tool")


def _seconds(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
        return value if math.isfinite(value) and value > 0 else default
    except ValueError:
        return default


def _retry_after(value: str) -> float:
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 0.0
    return max(0.0, delay) if math.isfinite(delay) else 0.0


class _HTTPError(RuntimeError):
    """Keep rate-limit timing instead of losing it in a formatted error string."""
    def __init__(self, response: httpx.Response, where: str = ""):
        self.status_code = response.status_code
        self.retry_after = _retry_after(response.headers.get("retry-after", ""))
        super().__init__(f"LLM HTTP {response.status_code}{where}: {response.text[:500]}")


def _key_error(err: Exception) -> bool:
    low = str(err).lower()
    # A router's *upstream* credentials may be missing for one model, not our whole key.
    if "no active" in low or "no credentials" in low or "upstream" in low:
        return False
    return getattr(err, "status_code", None) == 401 or any(
        x in low for x in ("invalid_api_key", "invalid api key", "incorrect api key", "api key is invalid"))


def _unavailable(row: dict) -> bool:
    """Use explicit gateway metadata only; an id-only catalog still needs one real validation."""
    for name in ("active", "enabled", "available", "accessible", "can_access", "supports_tools"):
        value = row.get(name)
        if value is False or value == 0 or (isinstance(value, str) and value.lower() in {"false", "0", "no"}):
            return True
    if str(row.get("status", "")).lower() in {
        "disabled", "inactive", "unavailable", "unauthorized", "forbidden", "rate_limited", "exhausted"}:
        return True
    params = row.get("supported_parameters")
    if isinstance(params, list) and "tools" not in params:
        return True
    for name in ("active_credentials", "available_credentials"):
        value = row.get(name)
        if isinstance(value, list) and not value:
            return True
        if value is not None:
            try:
                if float(value) <= 0:
                    return True
            except (ValueError, TypeError):
                pass
    for name in ("quota", "rate_limit", "rate_limits"):
        value = row.get(name)
        if isinstance(value, dict):
            for field in ("remaining", "remaining_requests", "remaining_tokens"):
                remaining = value.get(field)
                if remaining is not None:
                    try:
                        if float(remaining) <= 0:
                            return True
                    except (ValueError, TypeError):
                        pass
    # A zero balance does not rule out a genuinely free model.
    pricing = row.get("pricing")
    try:
        free = isinstance(pricing, dict) and all(
            pricing.get(p) is not None and float(pricing[p]) == 0 for p in ("prompt", "completion"))
        if row.get("balance") is not None and float(row["balance"]) <= 0 and not free:
            return True
    except (ValueError, TypeError):
        pass
    return False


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
        self._models_cache: list[str] | None = None
        self._models_until = 0.0
        self._discovery_error: Exception | None = None
        self._key_failure: Exception | None = None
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
        """Fixed models retry transient errors; auto mode immediately skips a failed model.
        Waiting/retrying a blocked model before switching wastes the user's time."""
        try:
            retries = max(0, int(float(os.getenv("LLM_RETRIES", "3"))))
        except ValueError:
            retries = 3
        if self._probing or self.auto:
            retries = 0          # do not retry/wait on a model we can replace
        timeout = min(self.timeout, _seconds("LLM_AUTO_PROBE_TIMEOUT_SEC", 15.0)) if self._probing else self.timeout
        for attempt in range(retries + 1):
            async with self._semaphore():
                try:
                    async with httpx.AsyncClient(timeout=timeout, trust_env=True) as c:
                        r = await c.post(url, headers=headers, json=body)
                except (httpx.TimeoutException, httpx.NetworkError) as e:
                    if attempt == retries or self.auto:
                        raise RuntimeError(f"LLM timeout/network error after {timeout:.0f}s "
                                           f"({type(e).__name__}) on model {body.get('model')}") from e
                    log.warning("LLM %s, retry %d/%d", type(e).__name__, attempt + 1, retries)
                    continue
            if r.status_code < 400:
                return _parse_body(r.text)
            retryable = r.status_code == 429 or r.status_code >= 500
            if not retryable or attempt == retries or any(x in r.text.lower() for x in _QUOTA_ERRS):
                raise _HTTPError(r)
            wait = min(60.0, _retry_after(r.headers["retry-after"])) if "retry-after" in r.headers else 5.0 * (2 ** attempt)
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
            raise _HTTPError(r, " on /models")
        d = r.json()
        rows = d.get("data", d.get("models")) if isinstance(d, dict) else d
        if not isinstance(rows, list):
            raise RuntimeError("LLM /models returned no model list; set LLM_MODEL to a known working model")
        ids = []
        for row in rows:
            if isinstance(row, dict):
                if _unavailable(row):
                    continue
                mid = row.get("id")
            else:
                mid = row
            if isinstance(mid, str) and mid and not any(x in mid.lower() for x in _SKIP):
                ids.append(mid)
        return list(dict.fromkeys(ids))

    async def _available_models(self) -> list[str]:
        """Cache discovery and failures for this LLM/key, never invent a router model."""
        if self._key_failure:
            raise self._key_failure
        if self._models_until > time.time():
            if self._discovery_error:
                raise self._discovery_error
            return self._models_cache or []
        ttl = _seconds("LLM_AUTO_MODELS_TTL_SEC", 60.0)
        try:
            self._models_cache = await self.list_models()
            self._discovery_error = None
        except Exception as e:
            self._discovery_error = e
            if _key_error(e):
                self._key_failure = e
            ttl = max(ttl, getattr(e, "retry_after", 0.0))
            raise
        finally:
            self._models_until = time.time() + ttl
        return self._models_cache

    def _ordered(self, ids: list[str]) -> list[str]:
        """LLM_MODEL_PREFER (comma list of names or name parts) goes first, in that order; the rest keep the endpoint's order."""
        prefer = [p.strip().lower() for p in os.getenv("LLM_MODEL_PREFER", "").split(",") if p.strip()]
        first = [i for p in prefer for i in ids if p in i.lower()]
        return list(dict.fromkeys(first + ids))

    def _mark_bad(self, mid: str, err: str | Exception = "") -> None:
        """Unavailable credentials stay disabled; quota is not a per-minute rate limit."""
        low = str(err).lower()
        if any(x in low for x in _PERMANENT_ERRS):
            until = math.inf       # key/model access cannot be repaired by retrying; reload settings to reset
        else:
            if any(x in low for x in _QUOTA_ERRS):
                name, default = "LLM_AUTO_QUOTA_COOLDOWN_SEC", 3600.0
            elif any(x in low for x in _SHORT_ERRS):
                name, default = "LLM_AUTO_SHORT_COOLDOWN_SEC", 60.0
            else:
                name, default = "LLM_AUTO_COOLDOWN_SEC", 600.0
            until = time.time() + max(_seconds(name, default), getattr(err, "retry_after", 0.0))
        self._bad_until[mid] = max(self._bad_until.get(mid, 0.0), until)

    async def pick_model(self, *, attempted: set[str] | None = None) -> str:
        if self._pick_lock is None:
            self._pick_lock = asyncio.Lock()
        async with self._pick_lock:
            if self._key_failure:
                raise self._key_failure
            if self.model and self._bad_until.get(self.model, 0) <= time.time():
                return self.model    # a verified working model is sticky, including explicit startup picks
            return await self._pick_model(attempted if attempted is not None else set())

    async def _pick_model(self, attempted: set[str]) -> str:
        self.model = ""
        listed = await self._available_models()
        allow = {m.strip() for m in os.getenv("LLM_MODEL_ALLOW", "").split(",") if m.strip()}
        now = time.time()
        ids = [i for i in self._ordered(listed) if (not allow or i in allow)
               and self._bad_until.get(i, 0) <= now and i not in attempted]
        if not ids:
            raise RuntimeError("LLM auto model: the endpoint lists no usable chat model for this key"
                               " (models are unavailable, excluded, or cooling down; no blind fallback)")
        probe_tool = [{"type": "function", "function": {"name": "ping", "description": "ping",
                                                        "parameters": {"type": "object", "properties": {}}}}]
        last = ""
        for mid in ids[:max(0, self._max_tries() - len(attempted))]:
            attempted.add(mid)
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
                if _key_error(e):
                    self._key_failure = e
                    raise             # an invalid account key cannot be fixed by changing models
                last = str(e)[:300]
                self._mark_bad(mid, e)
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
                low = str(e).lower()
                if (not any(x in low for x in ("http 400", "http 422"))
                        or any(x in low for x in _QUOTA_ERRS + _PERMANENT_ERRS)
                        or not any(x in low for x in ("tool_choice", "max_tokens", "max_completion_tokens"))):
                    raise
                log.info("LLM auto model: %s rejected the strict probe (%s); retrying plain", mid, str(e)[:120])
                return await self.client.chat.completions.create(model=mid, messages=msgs, tools=probe_tool,
                                                                 tool_choice="auto")
        finally:
            self._probing = False

    async def _openai(self, system, messages, tools):
        if not self.auto:
            return await self._openai_once(system, messages, tools)
        attempted: set[str] = set()
        for _ in range(self._max_tries()):
            mid = await self.pick_model(attempted=attempted)
            attempted.add(mid)
            try:
                return await self._openai_once(system, messages, tools, model=mid)
            except RuntimeError as e:
                if _key_error(e):
                    self._key_failure = e
                    raise
                low = str(e).lower()
                # Routers can wrap upstream errors in another HTTP status.
                if "llm http" not in low and not any(x in low for x in _MODEL_ERRS):
                    raise
                log.warning("LLM auto model: %s stopped working (%s); picking another", mid, str(e)[:160])
                self._mark_bad(mid, e)
                if self.model == mid:    # a concurrent failure must not erase a newly selected healthy model
                    self.model = ""
        raise RuntimeError("LLM auto model: several models failed in a row")

    async def _openai_once(self, system, messages, tools, *, model: str | None = None):
        kw: dict[str, Any] = {"model": model if model is not None else self.model, "messages": [{"role": "system", "content": system}] + messages,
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
