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
# LLM_MODEL=auto ranking: strong models are tried first, weak ones last or never (they botch tool calls).
# Name parts, matched case-insensitively. Extend/override with LLM_MODEL_STRONG / LLM_MODEL_SKIP (comma lists).
_STRONG = ("opus", "sonnet", "claude", "gpt-5", "gpt-4.1", "o3", "o4", "gemini-2.5-pro", "gemini-3", "deepseek",
           "kimi-k2", "qwen3-max", "qwen3-235b", "qwen3-coder", "qwen-max", "glm-4.5", "glm-4.6", "glm-4.7", "glm-5",
           "grok-3", "grok-4", "mistral-large", "llama-4-maverick", "405b", "minimax-m")
_WEAK_TIER = ("lite", "small", "mini", "flash", "haiku", "air")   # usable but last resort
_SKIP_WEAK = ("nano", "tiny", "micro", "distill", "gemma-2b", "gemma-3-1b", "phi-")
# errors that mean the whole provider behind a router prefix (cl/, gh/, kc/ ...) is unusable for this key:
# bad token, no licence, no credits/plan. Then every model with that prefix is skipped, not tried one by one.
_ACCOUNT_ERRS = ("invalid_token", "invalid token", "invalid api key", "invalid_api_key", "unauthorized", "unauthenticated",
                 "not licensed", "insufficient_credits", "insufficient credits", "no active plan", "bad-credentials",
                 "forbidden", "permission_error", "[401]", "[402]", "[403]")
_MODEL_ERRS = ("timeout/network", "model_not_found", "not_found", "does not exist", "no active", "not supported", "invalid model",
               "unknown model", "quota", "free_tier", "insufficient", "not available", "unavailable", "no endpoints")


class LLM:
    def __init__(self, provider: str, api_key: str, model: str = "", base_url: str | None = None, temperature: float = 0.2):
        provider = provider.lower()
        if provider not in PROVIDERS:
            raise ValueError(f"LLM_PROVIDER must be one of {list(PROVIDERS)}")
        self.provider = provider
        # LLM_MODEL=auto (or AutoSetModelByKey): read the endpoint's /models with this key and use the first
        # model that answers a tool call; on a model/quota error it moves to the next one by itself.
        self.auto = str(model or "").strip().lower() in AUTO_NAMES and provider != "anthropic"
        self.model = "" if self.auto else (model or PROVIDERS[provider]["model"])
        self._bad_until: dict[str, float] = {}
        self._bad_prefix_until: dict[str, float] = {}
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

    @staticmethod
    def _env_list(name: str) -> list[str]:
        return [p.strip().lower() for p in os.getenv(name, "").split(",") if p.strip()]

    @staticmethod
    def _size_b(mid: str) -> float | None:
        """Largest parameter count in the name (qwen3-30b-a3b -> 30, llama-3.1-8b -> 8); None when the name has none."""
        import re
        nums = [float(x) for x in re.findall(r"(?<![a-z])(\d+(?:\.\d+)?)b(?![a-z])", mid.lower())]
        return max(nums) if nums else None

    @staticmethod
    def _has(low: str, parts) -> bool:
        """Name part at a word start (so 'mini' matches gpt-4o-mini but not gemini)."""
        import re
        return any(re.search(rf"(?<![a-z0-9]){re.escape(x)}", low) for x in parts if x)

    def _tier(self, mid: str) -> int:
        """3 strong, 2 normal / unknown / the router's own 'auto', 1 weak (last resort), 0 never used."""
        low = mid.lower()
        _in = self._has
        try:
            min_b = float(os.getenv("LLM_AUTO_MIN_B", "30") or 30)
        except ValueError:
            min_b = 30.0
        strong = list(_STRONG) + self._env_list("LLM_MODEL_STRONG")
        if _in(low, self._env_list("LLM_MODEL_SKIP")):
            return 0
        size = self._size_b(low)
        if size is not None and size < min_b:
            return 0
        if _in(low, _SKIP_WEAK) and not _in(low, self._env_list("LLM_MODEL_STRONG")):
            return 0
        weak = _in(low, _WEAK_TIER)
        if _in(low, strong):
            return 2 if weak and not (size and size >= min_b) else 3
        if low == "auto":
            return 2
        return 1 if weak else 2

    def _ordered(self, ids: list[str]) -> list[str]:
        """LLM_MODEL_PREFER (comma list of names or name parts) goes first, in that order. The rest are ranked
        strong -> normal (router 'auto' first among these) -> weak; models too small to drive the tools are dropped."""
        prefer = self._env_list("LLM_MODEL_PREFER")
        first = [i for p in prefer for i in ids if p in i.lower()]
        rest = [i for i in ids if self._tier(i) > 0]
        rest.sort(key=lambda i: (-self._tier(i), 0 if i == "auto" else 1))   # stable: keeps the endpoint's order
        return list(dict.fromkeys(first + rest))

    @staticmethod
    def _probe_passed(resp) -> bool:
        """Strict probe: the model must really call the tool with the right answer (17*3=51), not just reply."""
        try:
            msg = resp.choices[0].message
            for tc in (getattr(msg, "tool_calls", None) or []):
                fn = tc.function if hasattr(tc, "function") else tc["function"]
                name = fn.name if hasattr(fn, "name") else fn["name"]
                args = fn.arguments if hasattr(fn, "arguments") else fn["arguments"]
                args = json.loads(args) if isinstance(args, str) else (args or {})
                if name == "ping" and str(args.get("n")).strip() in ("51", "51.0"):
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

    @staticmethod
    def _prefix(mid: str) -> str:
        return mid.split("/", 1)[0] + "/" if "/" in mid else ""

    def _mark_bad(self, mid: str, err: str = "") -> None:
        """Skip a failed model for LLM_AUTO_COOLDOWN_SEC (default 600): limits that reset come back by themselves.
        When the error says the provider account itself is dead (token/licence/credits), skip its whole prefix."""
        try:
            cd = float(os.getenv("LLM_AUTO_COOLDOWN_SEC", "600"))
        except ValueError:
            cd = 600.0
        self._bad_until[mid] = time.time() + cd
        pre = self._prefix(mid)
        if pre and any(x in err.lower() for x in _ACCOUNT_ERRS):
            self._bad_prefix_until[pre] = time.time() + cd
            log.warning("LLM auto model: provider %s* unusable for this key (%s); skipping all its models", pre, err[:80])

    def _usable(self, mid: str, now: float) -> bool:
        return self._bad_until.get(mid, 0) <= now and self._bad_prefix_until.get(self._prefix(mid), 0) <= now

    async def pick_model(self) -> str:
        try:
            listed = await self.list_models()
        except Exception as e:  # noqa: BLE001
            log.warning("LLM auto model: /models failed (%s); trying the endpoint's own 'auto'", str(e)[:120])
            listed = []
        # routers with their own smart routing (NovaRoute etc.) accept model="auto": try it first, then the list
        now = time.time()
        ids = [i for i in self._ordered(listed + ["auto"]) if self._usable(i, now)]
        if "auto" in ids and not any(p.strip() for p in os.getenv("LLM_MODEL_PREFER", "").split(",")):
            ids = ["auto"] + [i for i in ids if i != "auto"]
        if not ids:
            raise RuntimeError("LLM auto model: the endpoint lists no usable chat model for this key"
                               + " (every listed model failed in the last few minutes)")
        strict = os.getenv("LLM_AUTO_STRICT_PROBE", "true").strip().lower() not in ("0", "false", "no", "off")
        probe_tool = [{"type": "function", "function": {"name": "ping", "description": "Report a number.",
                       "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}}]
        probe_msg = "Call the ping tool with n set to 17 times 3. Do not answer in text." if strict else "ok"
        last = ""
        tries = int(float(os.getenv("LLM_AUTO_MAX_TRIES", "40") or 40))
        for mid in ids:
            if tries <= 0:
                break
            if not self._usable(mid, time.time()):   # its provider died earlier in this same pick
                continue
            tries -= 1
            try:
                self._probing = True
                resp = await self.client.chat.completions.create(model=mid, messages=[{"role": "user", "content": probe_msg}],
                                                                 tools=probe_tool, max_tokens=60 if strict else 5)
                self._probing = False
                if strict and not self._probe_passed(resp):
                    raise RuntimeError("too weak: failed the tool-call probe (17*3 via ping)")
                self.model = mid
                log.info("LLM auto model -> %s", mid)
                return mid
            except Exception as e:  # noqa: BLE001
                self._probing = False
                last = str(e)[:200]
                self._mark_bad(mid, str(e))
                log.warning("LLM auto model: %s failed (%s)", mid, last[:120])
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
                low = str(e).lower()
                if not any(x in low for x in _MODEL_ERRS) and not any(
                        f"http {c}" in low for c in ("401", "402", "403", "404", "429", "500", "502", "503", "504", "530")):
                    raise
                log.warning("LLM auto model: %s stopped working (%s); picking another", self.model, str(e)[:120])
                self._mark_bad(self.model, str(e))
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
