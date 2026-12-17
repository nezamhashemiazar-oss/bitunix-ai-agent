import asyncio
import json

import httpx

from bitunix_agent.agent import llm as llm_mod
from bitunix_agent.agent.llm import LLM

PROBE_MAX_TOKENS = 512   # matches llm._PROBE_MAX_TOKENS


def _patch(monkeypatch, handler):
    real = httpx.AsyncClient

    class C(real):
        def __init__(self, *a, **k):
            k.pop("trust_env", None)
            super().__init__(*a, transport=httpx.MockTransport(handler), **k)
    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", C)
    monkeypatch.setenv("LLM_RETRIES", "0")


def _ok(model):
    return httpx.Response(200, json={"choices": [{"message": {"content": f"hi from {model}"}}]})


def _text_only(model):
    """A chat-only model: answers in prose and silently ignores the tools parameter.

    Selecting one of these as the agent's brain is how the bot ended up inventing an
    account balance: no tool ever ran, so the model filled the gap.
    """
    return httpx.Response(200, json={"choices": [{"message": {"content": f"I cannot call tools ({model})"}}]})


def _tool_call(model):
    return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "p1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]}}]})


def _answered(model, req):
    """Tool-capable model: it calls the probe tool, and answers normally on a real request."""
    if json.loads(req.content).get("max_tokens") == PROBE_MAX_TOKENS:
        return _tool_call(model)
    return _ok(model)


def test_auto_picks_first_working_model(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "text-embedding-3"}, {"id": "dead"}, {"id": "good"}, {"id": "other"}]})
        m = json.loads(req.content)["model"]
        return _answered(m, req) if m in ("good", "other") else httpx.Response(404, json={"error": {"code": "model_not_found"}})
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "AutoSetModelByKey", "https://x.test/v1")
    assert l.auto and l.model == ""
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "good" and "good" in r["content"]


def test_auto_rejects_a_model_that_ignores_tools(monkeypatch):
    """The probe used to accept any 200, so a chat-only model became the agent's brain."""
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "chatty"}, {"id": "tooly"}]})
        payload = json.loads(req.content)
        m = payload["model"]
        if payload.get("max_tokens") == PROBE_MAX_TOKENS:
            assert payload.get("tool_choice") == "required"
            assert "call the ping function" in payload["messages"][-1]["content"].lower()
            return _tool_call(m) if m == "tooly" else _text_only(m)
        return _ok(m)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "tooly", f"a model that ignores tools was selected: {l.model!r}"


def test_auto_raises_when_no_model_can_call_tools(monkeypatch):
    """With no tool-capable model the agent must fail loudly, not answer without data."""
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "chatty"}, {"id": "chatty2"}]})
        return _text_only(json.loads(req.content)["model"])
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    try:
        asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
        raise AssertionError("expected a hard error, got an answer")
    except AssertionError:
        raise
    except Exception as e:
        assert "no listed model" in str(e).lower() or "tool call" in str(e).lower(), str(e)[:200]
    assert l.model == ""


def test_auto_switches_when_model_runs_out(monkeypatch):
    state = {"good_dead": False}

    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "good"}, {"id": "other"}]})
        m = json.loads(req.content)["model"]
        if m == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if m == "good" and state["good_dead"]:
            return httpx.Response(402, json={"error": {"code": "free_tier_quota_exceeded"}})
        return _answered(m, req)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "good"
    state["good_dead"] = True
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "other" and "other" in r["content"]


def test_prefer_order(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b-flash"}]})
        return _answered(json.loads(req.content)["model"], req)
    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_MODEL_PREFER", "flash")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "b-flash"


def test_fixed_model_unchanged():
    l = LLM("custom", "k", "agnes-3.0-flash", "https://x.test/v1")
    assert not l.auto and l.model == "agnes-3.0-flash"


def test_router_auto_used_only_when_advertised(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "auto"}, {"id": "x"}]})
        return _answered(json.loads(req.content)["model"], req)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "auto"


def test_parse_extra_data_and_sse():
    from bitunix_agent.agent.llm import _parse_body
    d = _parse_body('{"choices":[{"message":{"content":"hi"}}]}{"usage":{}}')
    assert d["choices"][0]["message"]["content"] == "hi"
    sse = ('data: {"id":"1","choices":[{"delta":{"content":"he"}}]}\n\n'
           'data: {"id":"1","choices":[{"delta":{"content":"llo","tool_calls":[{"index":0,"id":"c1","function":{"name":"ping","arguments":"{}"}}]}}]}\n\n'
           'data: [DONE]\n')
    m = _parse_body(sse)["choices"][0]["message"]
    assert m["content"] == "hello" and m["tool_calls"][0]["function"]["name"] == "ping"


def test_probe_never_waits_on_5xx(monkeypatch):
    import time
    calls = []

    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "dead"}, {"id": "good"}]})
        m = json.loads(req.content)["model"]
        calls.append(m)
        if m == "good":
            return _answered(m, req)
        return httpx.Response(503, headers={"retry-after": "60"}, json={"error": {"message": "upstream 404"}})
    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_RETRIES", "3")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    t = time.time()
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "good" and time.time() - t < 3
    assert calls.count("dead") == 1 and calls.count("auto") == 0


def test_auto_switches_on_timeout(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "slow"}, {"id": "fast"}]})
        m = json.loads(req.content)["model"]
        if m == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if m == "slow" and json.loads(req.content).get("max_tokens") != PROBE_MAX_TOKENS:   # passes the probe, hangs on real work
            raise httpx.ReadTimeout("slow")
        return _answered(m, req)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "fast" and "fast" in r["content"]


def test_auto_switches_on_too_large_and_comes_back_soon(monkeypatch):
    """A router's 503 wrapping an upstream 413 (request bigger than the model's tokens-per-minute) used to
    fail the reply. Now the next model answers, and the first one is only skipped for a minute."""
    import time

    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "small"}, {"id": "big"}]})
        m = json.loads(req.content)["model"]
        if m == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if m == "small" and json.loads(req.content).get("max_tokens") != PROBE_MAX_TOKENS:
            return httpx.Response(503, json={"error": {"message": "[groq/small] [413]: Request too large ... tokens per minute (TPM)"}})
        return _answered(m, req)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "big" and "big" in r["content"]
    assert l._bad_until["small"] - time.time() <= 61


def test_auto_switches_on_plain_400(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "picky"}, {"id": "fine"}]})
        m = json.loads(req.content)["model"]
        if m == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if m == "picky" and json.loads(req.content).get("max_tokens") != PROBE_MAX_TOKENS:
            return httpx.Response(400, json={"error": {"message": "tool schema rejected"}})
        return _answered(m, req)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "fine" and "fine" in r["content"]


def test_probe_retries_plain_when_required_is_rejected(monkeypatch):
    """Some endpoints 400 on tool_choice="required" but call tools fine: that model must not be marked broken."""
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "strictless"}]})
        p = json.loads(req.content)
        if p["model"] == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if p.get("tool_choice") == "required":
            return httpx.Response(400, json={"error": {"message": "tool_choice required is not supported"}})
        if p.get("tools") and p.get("tool_choice") == "auto" and "ping" in json.dumps(p["tools"]):
            return _tool_call(p["model"])
        return _ok(p["model"])
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "strictless"


def test_probe_leaves_room_for_reasoning_models():
    from bitunix_agent.agent.llm import _PROBE_MAX_TOKENS
    assert _PROBE_MAX_TOKENS >= 256
