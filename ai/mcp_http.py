"""The chat agent's own tools (sandbox shell, memory, past chats) for agentd's CLI: a small MCP endpoint over
HTTP on loopback, one URL per turn and tool group, /mcp/<turn token>/<group>. A token lives as long as its turn
and maps to that turn's tool objects (built by agent.py with the turn's chat id, emit and keys), so the tools
behave as when they were in-process SDK servers.

Stateless Streamable HTTP with JSON responses: initialize, tools/list, tools/call, ping; notifications are
acknowledged. Listens on CTG_AI_MCP_LISTEN (default 127.0.0.1:8687); the worker uses host networking.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from typing import Any

log = logging.getLogger("ctg-ai.mcp")

LISTEN = os.environ.get("CTG_AI_MCP_LISTEN", "127.0.0.1:8687")
PROTOCOL = "2025-06-18"

_turns: dict[str, dict[str, list]] = {}


def base_url() -> str:
    return f"http://{LISTEN}"


def open_turn(groups: dict[str, list]) -> tuple[str, dict[str, dict]]:
    """Registers a turn's tool groups ({"sandbox": [SdkMcpTool, …]}); returns the token and agentd mcpServers."""
    token = secrets.token_urlsafe(24)
    _turns[token] = groups
    servers = {name: {"type": "http", "url": f"{base_url()}/mcp/{token}/{name}"} for name in groups}
    return token, servers


def close_turn(token: str) -> None:
    _turns.pop(token, None)


def _tool_schema(t: Any) -> dict:
    s = t.input_schema
    if isinstance(s, dict) and s.get("type") == "object":
        return s
    if isinstance(s, dict):  # the short {name: type} form
        names = {str: "string", int: "integer", float: "number", bool: "boolean"}
        return {"type": "object", "properties": {k: {"type": names.get(v, "string")} for k, v in s.items()}, "required": list(s)}
    return {"type": "object", "properties": {}}


async def _handle(tools: list, req: dict) -> dict | None:
    method, rid = req.get("method"), req.get("id")
    if rid is None:  # a notification
        return None

    def ok(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    if method == "initialize":
        v = (req.get("params") or {}).get("protocolVersion") or PROTOCOL
        return ok({"protocolVersion": v, "capabilities": {"tools": {}}, "serverInfo": {"name": "ctg-agent", "version": "1.0.0"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": t.name, "description": t.description, "inputSchema": _tool_schema(t)} for t in tools]})
    if method == "tools/call":
        p = req.get("params") or {}
        t = next((x for x in tools if x.name == p.get("name")), None)
        if t is None:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown tool {p.get('name')}"}}
        try:
            r = await t.handler(p.get("arguments") or {})
        except Exception as e:  # noqa: BLE001 — a tool failure is the model's to see, not a protocol error
            log.warning("tool %s failed: %s", t.name, e)
            return ok({"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
        return ok({"content": r.get("content") or [], "isError": bool(r.get("is_error"))})
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def app():
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def endpoint(request: Request):
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        groups = _turns.get(request.path_params["token"])
        if groups is None:
            return JSONResponse({"error": "turn is over"}, status_code=404)
        tools = groups.get(request.path_params["group"])
        if tools is None:
            return JSONResponse({"error": "no such tool group"}, status_code=404)
        if request.method != "POST":
            return Response(status_code=405, headers={"allow": "POST"})
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
        if isinstance(body, list):
            out = [r for r in [await _handle(tools, b) for b in body] if r is not None]
            return JSONResponse(out) if out else Response(status_code=202)
        r = await _handle(tools, body)
        return JSONResponse(r) if r is not None else Response(status_code=202)

    return Starlette(routes=[Route("/mcp/{token}/{group}", endpoint, methods=["GET", "POST", "DELETE"])])


async def serve() -> None:
    """Runs the endpoint until cancelled."""
    import uvicorn

    host, port = LISTEN.rsplit(":", 1)
    server = uvicorn.Server(uvicorn.Config(app(), host=host, port=int(port), log_level="warning", lifespan="off", access_log=False))
    await server.serve()
