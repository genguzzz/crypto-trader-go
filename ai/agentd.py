"""agentd client: the host's shared Claude Agent SDK runtime (one credential, the residential proxy, one queue
for ctg, 影库 and 书库). A call POSTs the query options to agentd's /v1/query and reads the SDK's messages back
as NDJSON; each line is parsed with the Python SDK's own parser, so callers get the same AssistantMessage /
StreamEvent / ResultMessage objects as from ``claude_agent_sdk.query``.

Environment: AGENTD_URL (default http://127.0.0.1:8795), AGENTD_TOKEN (ctg's tenant token). Plain asyncio
HTTP/1.1 on loopback: no proxy, no extra dependency.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

AGENTD_URL = os.environ.get("AGENTD_URL", "http://127.0.0.1:8795")
AGENTD_TOKEN = os.environ.get("AGENTD_TOKEN", "")


class AgentdError(Exception):
    def __init__(self, msg: str, status: int = 0):
        super().__init__(msg)
        self.status = status


def _target() -> tuple[str, int]:
    u = urlsplit(AGENTD_URL)
    return u.hostname or "127.0.0.1", u.port or 80


async def _open(method: str, path: str, body: bytes | None) -> tuple[int, dict[str, str], asyncio.StreamReader, asyncio.StreamWriter]:
    if not AGENTD_TOKEN:
        raise AgentdError("AGENTD_TOKEN is not set")
    host, port = _target()
    try:
        r, w = await asyncio.open_connection(host, port, limit=1 << 22)
    except OSError as e:
        raise AgentdError(f"agentd unreachable: {e}") from e
    head = [f"{method} {path} HTTP/1.1", f"Host: {host}:{port}", f"Authorization: Bearer {AGENTD_TOKEN}", "Connection: close"]
    if body is not None:
        head += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
    w.write(("\r\n".join(head) + "\r\n\r\n").encode() + (body or b""))
    await w.drain()
    status_line = (await r.readline()).decode("latin-1").strip()
    try:
        status = int(status_line.split(" ")[1])
    except (IndexError, ValueError) as e:
        w.close()
        raise AgentdError(f"agentd: bad response {status_line!r}") from e
    headers: dict[str, str] = {}
    while True:
        line = (await r.readline()).decode("latin-1")
        if line in ("\r\n", "\n", ""):
            break
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    return status, headers, r, w


async def _body_chunks(headers: dict[str, str], r: asyncio.StreamReader) -> AsyncIterator[bytes]:
    if headers.get("transfer-encoding", "").lower() == "chunked":
        while True:
            size_line = (await r.readline()).strip()
            if not size_line:
                return
            size = int(size_line.split(b";")[0], 16)
            if size == 0:
                await r.readline()
                return
            data = await r.readexactly(size)
            await r.readline()
            yield data
    elif "content-length" in headers:
        yield await r.readexactly(int(headers["content-length"]))
    else:
        while chunk := await r.read(65536):
            yield chunk


async def _json(method: str, path: str, payload: Any = None) -> tuple[int, Any]:
    status, headers, r, w = await _open(method, path, None if payload is None else json.dumps(payload).encode())
    try:
        raw = b"".join([c async for c in _body_chunks(headers, r)])
    finally:
        w.close()
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, {"error": raw[:200].decode("utf-8", "replace")}


async def health() -> dict:
    """agentd's status: {ok, credential: {set, kind, last4}, proxy, queue}; raises AgentdError when unreachable."""
    status, data = await _json("GET", "/v1/health")
    if status != 200:
        raise AgentdError(f"agentd health: HTTP {status} {data}", status)
    return data


def credential_label(h: dict) -> str:
    c = h.get("credential") or {}
    if not c.get("set"):
        return ""
    return f"{'订阅' if c.get('kind') == 'oauth' else 'API key'} …{c.get('last4', '')}"


async def query(prompt: str, options: dict, inbox: Any = None) -> AsyncIterator[Any]:
    """Like ``claude_agent_sdk.query``: yields the SDK's message objects. With an inbox (agent.Inbox) the turn is
    steerable: each message put into it before the first result is sent to agentd as a further user message."""
    from claude_agent_sdk._errors import MessageParseError
    from claude_agent_sdk._internal.message_parser import parse_message

    body = dict(options)
    body["prompt"] = prompt
    if inbox is not None:
        body["steerable"] = True
    status, headers, r, w = await _open("POST", "/v1/query", json.dumps(body).encode())
    forward: asyncio.Task | None = None
    try:
        if status != 200:
            raw = b"".join([c async for c in _body_chunks(headers, r)])
            try:
                msg = json.loads(raw).get("error") or raw.decode()
            except ValueError:
                msg = raw.decode("utf-8", "replace")
            raise AgentdError(f"agentd {status}: {msg}", status)
        buf = b""
        async for chunk in _body_chunks(headers, r):
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                m = json.loads(line)
                t = m.get("type")
                if t == "agentd_turn":
                    if inbox is not None:
                        forward = asyncio.ensure_future(_forward(m["id"], inbox))
                    continue
                if t == "agentd_end":
                    return
                if t == "agentd_error":
                    raise AgentdError(str(m.get("error") or "agentd error"), int(m.get("status") or 0))
                try:
                    parsed = parse_message(m)
                except MessageParseError:
                    continue  # a message kind this SDK version doesn't know
                if parsed is not None:
                    yield parsed
    finally:
        if forward is not None:
            forward.cancel()
        w.close()


async def _forward(turn_id: str, inbox: Any) -> None:
    """Steers from the inbox to agentd until the inbox closes (the turn's first result)."""
    while True:
        text = await inbox.get()
        if text is None:
            return
        try:
            await _json("POST", f"/v1/turns/{turn_id}/input", {"text": text})
        except AgentdError:
            return
