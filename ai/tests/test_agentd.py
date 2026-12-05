"""agentd client (NDJSON over chunked HTTP, steering) and the per-turn MCP endpoint for our own tools."""

import asyncio
import importlib
import json
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agentd  # noqa: E402
import mcp_http  # noqa: E402


def stub_parser():
    """agentd.query parses lines with the SDK's parser; tests use a stand-in that tags the dict."""
    pkg = sys.modules.get("claude_agent_sdk") or types.ModuleType("claude_agent_sdk")
    errs = types.ModuleType("claude_agent_sdk._errors")

    class MessageParseError(Exception):
        pass
    errs.MessageParseError = MessageParseError
    internal = types.ModuleType("claude_agent_sdk._internal")
    parser = types.ModuleType("claude_agent_sdk._internal.message_parser")

    def parse_message(d):
        if d.get("type") == "weird":
            raise MessageParseError("unknown")
        return ("parsed", d["type"])
    parser.parse_message = parse_message
    sys.modules.update({"claude_agent_sdk": pkg, "claude_agent_sdk._errors": errs, "claude_agent_sdk._internal": internal,
                        "claude_agent_sdk._internal.message_parser": parser})


class FakeAgentd:
    """A loopback HTTP server answering /v1/query with chunked NDJSON and recording /input posts."""

    def __init__(self, lines, status=200):
        self.lines, self.status, self.inputs, self.queries = lines, status, [], []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        agentd.AGENTD_URL, agentd.AGENTD_TOKEN = f"http://127.0.0.1:{port}", "tok-test"
        return self

    async def __aexit__(self, *a):
        self.server.close()

    async def handle(self, r, w):
        head = (await r.readuntil(b"\r\n\r\n")).decode()
        n = int(next((l.split(":")[1] for l in head.split("\r\n") if l.lower().startswith("content-length")), "0"))
        body = json.loads(await r.readexactly(n)) if n else None
        path = head.split(" ")[1]
        assert "Authorization: Bearer tok-test" in head
        if path.endswith("/input"):
            self.inputs.append(body["text"])
            data = b'{"ok":true}'
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(data) + data)
        elif self.status != 200:
            data = b'{"error":"busy"}'
            w.write(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\n\r\n" % (self.status, len(data)) + data)
        else:
            self.queries.append(body)
            w.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            for item in self.lines:
                if callable(item):
                    await item()
                    continue
                chunk = (json.dumps(item) + "\n").encode()
                for part in (chunk[:7], chunk[7:]):  # a line split across chunks
                    w.write(b"%x\r\n" % len(part) + part + b"\r\n")
                    await w.drain()
            w.write(b"0\r\n\r\n")
        await w.drain()
        w.close()


class Client(unittest.TestCase):
    def setUp(self):
        stub_parser()
        importlib.reload(agentd)  # other test modules replace agentd.query with the fake run

    def test_query_lines_steer_and_errors(self):
        async def go():
            inbox = asyncio.Queue()
            lines = [{"type": "agentd_turn", "id": "T1"}, {"type": "system"}, {"type": "weird"},
                     lambda: inbox.put("⚡ 信号"), lambda: asyncio.sleep(0.1), {"type": "result"}, {"type": "agentd_end"}]
            async with FakeAgentd(lines) as fake:
                got = [m async for m in agentd.query("hi", {"model": "m"}, inbox)]
            self.assertEqual(got, [("parsed", "system"), ("parsed", "result")])  # unknown kinds skipped
            self.assertEqual(fake.queries[0], {"model": "m", "prompt": "hi", "steerable": True})
            self.assertEqual(fake.inputs, ["⚡ 信号"])

            async with FakeAgentd([{"type": "agentd_turn", "id": "T2"}, {"type": "agentd_error", "status": 429, "error": "所有 AI 通道都在忙"}]):
                with self.assertRaisesRegex(agentd.AgentdError, "忙"):
                    [m async for m in agentd.query("hi", {})]
            async with FakeAgentd([], status=401):
                with self.assertRaisesRegex(agentd.AgentdError, "401"):
                    [m async for m in agentd.query("hi", {})]
        asyncio.run(asyncio.wait_for(go(), 10))


class Tool:
    def __init__(self, name, schema, handler):
        self.name, self.description, self.input_schema, self.handler = name, "d", schema, handler


class McpEndpoint(unittest.TestCase):
    def test_list_call_and_retire(self):
        async def shell(args):
            return {"content": [{"type": "text", "text": "ran " + args["cmd"]}], "is_error": False}

        async def boom(args):
            raise RuntimeError("sandbox down")
        token, servers = mcp_http.open_turn({"sandbox": [Tool("shell", {"type": "object", "properties": {"cmd": {"type": "string"}}}, shell),
                                                         Tool("boom", {"x": int}, boom)]})
        self.assertTrue(servers["sandbox"]["url"].endswith(f"/mcp/{token}/sandbox"))
        tools = mcp_http._turns[token]["sandbox"]

        async def go():
            init = await mcp_http._handle(tools, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
            self.assertIsNone(await mcp_http._handle(tools, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
            lst = await mcp_http._handle(tools, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            schemas = {t["name"]: t["inputSchema"] for t in lst["result"]["tools"]}
            self.assertEqual(schemas["boom"], {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]})
            r = await mcp_http._handle(tools, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "shell", "arguments": {"cmd": "ls"}}})
            self.assertEqual(r["result"], {"content": [{"type": "text", "text": "ran ls"}], "isError": False})
            r = await mcp_http._handle(tools, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "boom", "arguments": {}}})
            self.assertTrue(r["result"]["isError"])
        asyncio.run(go())
        mcp_http.close_turn(token)
        self.assertNotIn(token, mcp_http._turns)


if __name__ == "__main__":
    unittest.main()
