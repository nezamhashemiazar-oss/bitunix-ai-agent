"""Auto selection must not repeatedly spend requests on known-unusable models."""
import asyncio
import json
import math
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from bitunix_agent.agent import llm as llm_mod
from bitunix_agent.agent.llm import LLM
from tests.test_llm_auto_model import _answered, _patch, PROBE_MAX_TOKENS


def _chat(llm):
    return asyncio.run(llm.chat("s", [{"role": "user", "content": "q"}], []))


def test_no_invented_auto_and_sticky_verified_model(monkeypatch):
    calls = []

    def h(req):
        calls.append(req.url.path if req.method == "GET" else json.loads(req.content)["model"])
        if req.method == "GET":
            assert req.headers["authorization"] == "Bearer k"
            return httpx.Response(200, json={"data": [{"id": "good"}]})
        return _answered(json.loads(req.content)["model"], req)

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    _chat(l)
    assert asyncio.run(l.pick_model()) == "good"
    _chat(l)
    assert calls == ["/v1/models", "good", "good", "good"]


@pytest.mark.parametrize("metadata", [
    {"active": False}, {"available": False}, {"accessible": False}, {"enabled": "false"},
    {"supports_tools": False}, {"status": "rate_limited"}, {"active_credentials": 0},
    {"active_credentials": "0"}, {"available": "0"},
    {"available_credentials": []}, {"supported_parameters": ["temperature"]},
    {"quota": {"remaining": 0}}, {"rate_limit": {"remaining_requests": "0"}},
    {"rate_limits": {"remaining_tokens": 0}}, {"balance": "0"},
])
def test_unavailable_metadata_skipped_without_a_post(monkeypatch, metadata):
    calls = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "bad", **metadata}, {"id": "good"}]})
        m = json.loads(req.content)["model"]
        calls.append(m)
        return _answered(m, req)

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    _chat(l)
    assert calls == ["good", "good"]


def test_zero_balance_does_not_exclude_free_model(monkeypatch):
    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "free", "balance": 0,
                                                      "pricing": {"prompt": "0", "completion": "0"}}]})
        return _answered("free", req)

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    assert "free" in _chat(l)["content"]


@pytest.mark.parametrize("status", [401, 402, 429, 503])
def test_discovery_failure_never_posts_and_is_cached(monkeypatch, status):
    calls = []

    def h(req):
        calls.append(req.method)
        return httpx.Response(status, text="discovery blocked", headers={"retry-after": "120"})

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    for _ in range(2):
        with pytest.raises(RuntimeError, match=f"LLM HTTP {status} on /models"):
            _chat(l)
    assert calls == ["GET"]
    assert l._models_until - time.time() > 118


def test_empty_catalog_never_guesses_auto(monkeypatch):
    calls = []

    def h(req):
        calls.append(req.method)
        return httpx.Response(200, json={"data": []})

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    with pytest.raises(RuntimeError, match="no usable chat model"):
        _chat(l)
    assert calls == ["GET"]


def test_missing_credentials_stay_disabled_and_discovery_is_reused(monkeypatch):
    calls = []
    state = {"good_dead": False}

    def h(req):
        if req.method == "GET":
            calls.append("GET")
            return httpx.Response(200, json={"data": [{"id": "no-key"}, {"id": "good"}, {"id": "other"}]})
        m = json.loads(req.content)["model"]
        calls.append(m)
        if m == "no-key":
            return httpx.Response(404, text="No active credentials for this model")
        if m == "good" and state["good_dead"]:
            return httpx.Response(429, text="rate limit")
        return _answered(m, req)

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    _chat(l)
    state["good_dead"] = True
    assert "other" in _chat(l)["content"]
    assert calls.count("no-key") == 1 and calls.count("GET") == 1
    assert math.isinf(l._bad_until["no-key"])


@pytest.mark.parametrize("status,body", [
    (429, "insufficient_quota"), (429, "free_tier_quota_exceeded"),
    (402, "insufficient balance"), (402, ""), (400, "billing credits exhausted"),
    (503, "upstream [429]: exceeded your current quota"),
])
def test_quota_is_not_short_rate_limit(monkeypatch, status, body):
    calls = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "spent"}, {"id": "good"}]})
        m = json.loads(req.content)["model"]
        calls.append(m)
        return httpx.Response(status, text=body) if m == "spent" else _answered(m, req)

    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_RETRIES", "3")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    _chat(l)
    assert calls.count("spent") == 1
    assert l._bad_until["spent"] - time.time() > 3598


@pytest.mark.parametrize("date_header", [False, True])
def test_real_request_rate_limit_is_not_retried_and_respects_retry_after(monkeypatch, date_header):
    calls = []
    delay = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=180), usegmt=True) if date_header else "180"

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "limited"}, {"id": "good"}]})
        p = json.loads(req.content)
        calls.append((p["model"], p.get("max_tokens") == PROBE_MAX_TOKENS))
        if p["model"] == "limited" and p.get("max_tokens") != PROBE_MAX_TOKENS:
            return httpx.Response(429, text="rate limit", headers={"retry-after": delay})
        return _answered(p["model"], req)

    async def no_sleep(*args):
        raise AssertionError("auto mode must not sleep on a failed model")

    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_RETRIES", "3")
    monkeypatch.setattr(llm_mod.asyncio, "sleep", no_sleep)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    assert "good" in _chat(l)["content"]
    assert calls.count(("limited", False)) == 1
    assert l._bad_until["limited"] - time.time() > 177


def test_invalid_account_key_stops_rotation_and_future_attempts(monkeypatch):
    calls = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b"}]})
        calls.append(json.loads(req.content)["model"])
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="invalid_api_key"):
            _chat(l)
    assert calls == ["a"]


def test_exact_allowlist_does_not_invent_unadvertised_models(monkeypatch):
    calls = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "paid"}, {"id": "free"}, {"id": "free-extra"}]})
        m = json.loads(req.content)["model"]
        calls.append(m)
        return _answered(m, req)

    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_MODEL_ALLOW", "free,unlisted")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    _chat(l)
    assert calls == ["free", "free"]


def test_probe_budget_shared_across_real_request_failovers(monkeypatch):
    probes = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": str(i)} for i in range(10)]})
        p = json.loads(req.content)
        if p.get("max_tokens") == PROBE_MAX_TOKENS:
            probes.append(p["model"])
            if p["model"] in ("0", "2"):
                return _answered(p["model"], req)
        return httpx.Response(503, text="unavailable")

    _patch(monkeypatch, h)
    monkeypatch.setenv("LLM_AUTO_MAX_TRIES", "3")
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    with pytest.raises(RuntimeError):
        _chat(l)
    assert probes == ["0", "1", "2"]


def test_cache_refresh_and_key_isolation(monkeypatch):
    calls = []

    def h(req):
        key = req.headers["authorization"]
        if req.method == "GET":
            calls.append(key)
            return httpx.Response(200, json={"data": [{"id": key[-1]}]})
        return _answered(json.loads(req.content)["model"], req)

    _patch(monkeypatch, h)
    a = LLM("custom", "a", "auto", "https://x.test/v1")
    b = LLM("custom", "b", "auto", "https://x.test/v1")
    _chat(a)
    _chat(b)
    assert a.model == "a" and b.model == "b"
    a.model = ""
    a._models_until = 0
    _chat(a)
    assert calls == ["Bearer a", "Bearer b", "Bearer a"]


def test_parallel_chats_share_one_selection(monkeypatch):
    calls = []

    def h(req):
        if req.method == "GET":
            calls.append("GET")
            return httpx.Response(200, json={"data": [{"id": "good"}]})
        p = json.loads(req.content)
        calls.append("probe" if p.get("max_tokens") == PROBE_MAX_TOKENS else "chat")
        return _answered(p["model"], req)

    _patch(monkeypatch, h)
    monkeypatch.setattr(LLM, "_sem", None)
    l = LLM("custom", "k", "auto", "https://x.test/v1")

    async def run():
        return await asyncio.gather(*(l.chat("s", [], []) for _ in range(3)))

    assert len(asyncio.run(run())) == 3
    assert calls.count("GET") == 1 and calls.count("probe") == 1 and calls.count("chat") == 3


def test_probe_uses_short_timeout(monkeypatch):
    timeouts = []
    real = httpx.AsyncClient

    class C(real):
        def __init__(self, *args, **kw):
            timeouts.append(kw["timeout"])
            kw.pop("trust_env", None)
            super().__init__(*args, transport=httpx.MockTransport(lambda r: _answered("good", r)), **kw)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", C)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    asyncio.run(l._probe("good", []))
    assert timeouts == [15.0]


@pytest.mark.parametrize("value", ["bad", "nan", "inf", "-1", "0"])
def test_invalid_cooldown_cannot_disable_failure_memory(monkeypatch, value):
    monkeypatch.setenv("LLM_AUTO_SHORT_COOLDOWN_SEC", value)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    l._mark_bad("limited", "LLM HTTP 429: rate limit")
    assert l._bad_until["limited"] - time.time() > 58


def test_upstream_auth_failure_does_not_disable_the_account_key(monkeypatch):
    calls = []

    def h(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "upstream-bad"}, {"id": "good"}]})
        m = json.loads(req.content)["model"]
        calls.append(m)
        if m == "upstream-bad":
            return httpx.Response(503, text='upstream [401]: {"code":"invalid_api_key"}')
        return _answered(m, req)

    _patch(monkeypatch, h)
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    assert "good" in _chat(l)["content"]
    assert calls.count("upstream-bad") == 1 and l._key_failure is None
    assert math.isinf(l._bad_until["upstream-bad"])


def test_concurrent_old_failure_cannot_clear_new_healthy_selection(monkeypatch):
    l = LLM("custom", "k", "auto", "https://x.test/v1")
    l.model = "old"
    probes = []
    old_calls = 0

    async def models():
        return ["old", "new"]

    async def probe(mid, tools):
        probes.append(mid)
        return llm_mod._ns({"choices": [{"message": {"tool_calls": [{"id": "ping"}]}}]})

    async def run():
        second_started = asyncio.Event()
        new_selected = asyncio.Event()

        async def once(system, messages, tools, *, model=None):
            nonlocal old_calls
            if model == "old":
                old_calls += 1
                if old_calls == 1:
                    await second_started.wait()
                else:
                    second_started.set()
                    await new_selected.wait()
                raise RuntimeError("LLM HTTP 429: rate limit")
            assert model == "new"
            new_selected.set()
            return {"content": "new"}

        monkeypatch.setattr(l, "_openai_once", once)
        return await asyncio.gather(l.chat("s", [], []), l.chat("s", [], []))

    monkeypatch.setattr(l, "list_models", models)
    monkeypatch.setattr(l, "_probe", probe)
    assert asyncio.run(run()) == [{"content": "new"}, {"content": "new"}]
    assert l.model == "new" and probes == ["new"]
    assert "new" not in l._bad_until
