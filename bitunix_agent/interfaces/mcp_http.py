"""Remote MCP server (Streamable HTTP, JSON responses) exposing every J-Rock tool.

Connect any MCP client (Claude custom connector, ChatGPT connector, Hark, Cursor, ...) to:

    https://<your-domain>/mcp/<MCP_TOKEN>          token in the path (for apps that take only a URL)
    https://<your-domain>/mcp   + header  Authorization: Bearer <MCP_TOKEN>

MCP_TOKEN is a setting (`set MCP_TOKEN=...`); when it is empty, API_TOKEN is used. With neither set,
the endpoint is off. Tools = every agent tool: all official REST endpoints (api_*), the live WebSocket
tools (live_*), the smart trading tools, alerts, schedules and confirm_action. Trades follow the same
CONFIRM_TRADES rule as chat: a mutating call may return PENDING_CONFIRMATION + confirmation_id, and
the client confirms with the confirm_action tool.

Pure Starlette, no extra dependency (Termux safe).
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..agent.tools import ToolContext

log = logging.getLogger("bitunix.mcp")

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "bitunix-j-rock", "title": "J-Rock Bitunix futures", "version": "1.0.0"}
INSTRUCTIONS = (
    "Bitunix futures (HEDGE mode). api_* tools are the official REST endpoints 1:1 (parameters exactly as the "
    "Bitunix docs). live_* tools read the WebSocket channels. Trading tools may return PENDING_CONFIRMATION: "
    "show the user the summary, and after their yes call confirm_action with the confirmation_id."
)


def _token(agent) -> str:
    return (os.getenv("MCP_TOKEN") or getattr(agent.settings, "api_token", "") or os.getenv("API_TOKEN", "")).strip()


def _authorized(agent, req: Request) -> bool:
    tok = _token(agent)
    if not tok:
        return False
    given = req.path_params.get("token") or ""
    auth = req.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        given = given or auth[7:].strip()
    return bool(given) and hmac.compare_digest(given, tok)


def _tool_list(agent) -> list[dict]:
    out = []
    for t in agent.tools.values():
        schema = t.parameters if isinstance(t.parameters, dict) and t.parameters.get("type") == "object" else {"type": "object", "properties": {}}
        out.append({
            "name": t.name,
            "description": (t.description or t.name)[:1000],
            "inputSchema": schema,
            "annotations": {"readOnlyHint": not t.mutating, "destructiveHint": bool(t.mutating), "openWorldHint": True},
        })
    return out


def _err(rid, code: int, msg: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


async def _handle(agent, msg: dict, chat_id: str) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None:  # a response from the client; nothing to do
        return None
    is_note = "id" not in msg
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            ver = want if want in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            res = {"protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": _tool_list(agent)}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in agent.tools:
                return _err(rid, -32602, f"Unknown tool: {name}")
            ctx = ToolContext(chat_id=chat_id, services=agent.services)
            out = await agent.executor.execute(name, args, ctx)
            text = json.dumps(out, default=str, ensure_ascii=False)
            is_error = isinstance(out, dict) and ("error" in out or out.get("ok") is False)
            res = {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}
            if isinstance(out, dict):
                res["structuredContent"] = json.loads(json.dumps(out, default=str))
        elif method in ("resources/list", "prompts/list"):
            res = {method.split("/")[0]: []}
        elif method.startswith("notifications/"):
            return None
        else:
            return None if is_note else _err(rid, -32601, f"Method not found: {method}")
    except Exception as e:  # never a bare 500
        log.exception("mcp %s", method)
        return None if is_note else _err(rid, -32603, f"{type(e).__name__}: {e}")
    return None if is_note else {"jsonrpc": "2.0", "id": rid, "result": res}


def build_mcp_endpoint(agent):
    async def endpoint(req: Request):
        if not _authorized(agent, req):
            if not _token(agent):
                return JSONResponse({"detail": "MCP is off: set MCP_TOKEN (or API_TOKEN) first."}, status_code=401)
            return JSONResponse({"detail": "bad token"}, status_code=401)
        if req.method == "GET":  # no server-initiated stream
            return Response(status_code=405, headers={"Allow": "POST, DELETE"})
        if req.method == "DELETE":
            return Response(status_code=200)
        raw = await req.body()
        try:
            payload = json.loads(raw or b"null")
        except ValueError:
            return JSONResponse(_err(None, -32700, "Parse error"), status_code=400)
        chat_id = "mcp:" + (req.headers.get("mcp-session-id") or "default")[:40]
        if isinstance(payload, list):
            outs = [o for o in [await _handle(agent, m, chat_id) for m in payload] if o is not None]
            return JSONResponse(outs) if outs else Response(status_code=202)
        out = await _handle(agent, payload, chat_id)
        if out is None:
            return Response(status_code=202)
        headers = {}
        if isinstance(payload, dict) and payload.get("method") == "initialize":
            headers["Mcp-Session-Id"] = os.urandom(8).hex()
        return JSONResponse(json.loads(json.dumps(out, default=str)), headers=headers)
    return endpoint
