import httpx
from starlette.testclient import TestClient

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.exchange.spec_generated import SPEC
from bitunix_agent.interfaces.http_api import build_app
from tests.fake_exchange import FakeExchange


def _rpc(c, url, method, params=None, rid=1, headers=None):
    return c.post(url, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, headers=headers or {})


def test_mcp_server_full_flow(monkeypatch):
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    fx = FakeExchange("HEDGE")
    a = Agent(Settings(db_path=":memory:", api_token="tok", dry_run=False, confirm_trades="always",
                       bitunix_api_key="K", bitunix_secret_key="S", llm_api_key=""))
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    with TestClient(build_app(a)) as c:
        assert _rpc(c, "/mcp/wrong", "ping").status_code == 401
        assert _rpc(c, "/mcp", "ping").status_code == 401
        init = _rpc(c, "/mcp/tok", "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
        assert init.json()["result"]["protocolVersion"] == "2025-06-18"
        assert init.headers.get("mcp-session-id")
        assert c.post("/mcp/tok", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
        tools = _rpc(c, "/mcp", "tools/list", headers={"Authorization": "Bearer tok"}).json()["result"]["tools"]
        names = {t["name"] for t in tools}
        assert {f"api_{k}" for k in SPEC} <= names  # every official REST endpoint
        assert {"live_subscribe", "live_snapshot", "live_account_state", "confirm_action", "open_position"} <= names
        assert all(t["inputSchema"]["type"] == "object" for t in tools)
        snap = _rpc(c, "/mcp/tok", "tools/call", {"name": "market_snapshot", "arguments": {"symbol": "BTCUSDT"}}).json()["result"]
        assert snap["isError"] is False and snap["structuredContent"]["last"] == "60000"
        pend = _rpc(c, "/mcp/tok", "tools/call", {"name": "open_position", "arguments": {"symbol": "BTC", "side": "LONG", "qty": 0.01}}).json()["result"]
        cid = pend["structuredContent"]["confirmation_id"]
        done = _rpc(c, "/mcp/tok", "tools/call", {"name": "confirm_action", "arguments": {"confirmation_id": cid}}).json()["result"]
        assert done["structuredContent"]["ok"] is True
        assert _rpc(c, "/mcp/tok", "tools/call", {"name": "nope"}).json()["error"]["code"] == -32602
        assert _rpc(c, "/mcp/tok", "foo/bar").json()["error"]["code"] == -32601
        assert c.get("/mcp/tok").status_code == 405
        batch = c.post("/mcp/tok", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}]).json()
        assert batch == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_mcp_prefers_mcp_token(monkeypatch):
    monkeypatch.setenv("MCP_TOKEN", "m1")
    a = Agent(Settings(db_path=":memory:", api_token="tok", llm_api_key=""))
    with TestClient(build_app(a)) as c:
        assert _rpc(c, "/mcp/tok", "ping").status_code == 401
        assert _rpc(c, "/mcp/m1", "ping").json()["result"] == {}
