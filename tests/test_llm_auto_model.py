import asyncio

import httpx

from bitunix_agent.agent import llm as llm_mod
from bitunix_agent.agent.llm import LLM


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


def test_auto_picks_first_working_model(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "text-embedding-3"}, {"id": "dead"}, {"id": "good"}, {"id": "other"}]})
        import json
        m = json.loads(req.content)["model"]
        return _ok(m) if m in ("good", "other") else httpx.Response(404, json={"error": {"code": "model_not_found"}})
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "AutoSetModelByKey", "https://x.test/v1")
    assert l.auto and l.model == ""
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "good" and "good" in r["content"]


def test_auto_switches_when_model_runs_out(monkeypatch):
    state = {"good_dead": False}

    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "good"}, {"id": "other"}]})
        import json
        m = json.loads(req.content)["model"]
        if m == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if m == "good" and state["good_dead"]:
            return httpx.Response(402, json={"error": {"code": "free_tier_quota_exceeded"}})
        return _ok(m)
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
        import json
        return _ok(json.loads(req.content)["model"])
    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_MODEL_PREFER", "flash")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "b-flash"


def test_fixed_model_unchanged():
    l = LLM("custom", "k", "agnes-3.0-flash", "https://x.test/v1")
    assert not l.auto and l.model == "agnes-3.0-flash"


def test_router_auto_used_when_accepted(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "x"}]})
        import json
        return _ok(json.loads(req.content)["model"])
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
        import json
        m = json.loads(req.content)["model"]
        calls.append(m)
        if m == "good":
            return _ok(m)
        return httpx.Response(503, headers={"retry-after": "60"}, json={"error": {"message": "upstream 404"}})
    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_RETRIES", "3")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    t = time.time()
    asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "good" and time.time() - t < 3
    assert calls.count("dead") == 1 and calls.count("auto") == 1


def test_auto_switches_on_timeout(monkeypatch):
    def h(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "slow"}, {"id": "fast"}]})
        import json
        m = json.loads(req.content)["model"]
        if m == "auto":
            return httpx.Response(404, json={"error": {"code": "model_not_found"}})
        if m == "slow" and json.loads(req.content).get("max_tokens") != 5:   # passes the probe, hangs on real work
            raise httpx.ReadTimeout("slow")
        return _ok(m)
    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    r = asyncio.run(l.chat("s", [{"role": "user", "content": "q"}], []))
    assert l.model == "fast" and "fast" in r["content"]
