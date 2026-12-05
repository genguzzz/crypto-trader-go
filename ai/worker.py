"""ctg AI worker: serves review / reflect / test calls for internal/aigate over a Unix socket.

Protocol: NDJSON over $CTG_RUN_DIR/ai.sock (docs/trading-design.md §5 plus the additive messages
documented in internal/aigate/worker.go). The worker connects (reconnecting with backoff), says
hello, receives the model and the agent's tool endpoints in ``config`` messages and handles up to MAX_INFLIGHT
calls concurrently. The model runs in agentd (agentd_client: the host's shared Claude runtime, which holds the
credential and sends every request through the residential proxy); while agentd is unreachable or has no
credential the worker reports itself not ready and refuses all calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from typing import Any, Awaitable, Callable

import llm
from agentd_client import client as agentd
from agentd_client import mcp as mcp_http

PROTOCOL = "1"
MAX_INFLIGHT = 3
MAX_CHATS = 2  # chat turns run long; they get their own slots so reviews are never queued behind them
MAX_LINE = 16 << 20
AGENTD_OK_INTERVAL = 60.0
AGENTD_FAIL_INTERVAL = 10.0
IDLE_TIMEOUT = 60.0  # Go pings every 15 s; silence for this long means a dead connection

log = logging.getLogger("ctg-ai")


def sdk_versions() -> tuple[str, str]:
    try:
        import claude_agent_sdk
        from claude_agent_sdk._cli_version import __cli_version__
        return getattr(claude_agent_sdk, "__version__", ""), __cli_version__
    except Exception:
        return "", ""


_KEY_RE = re.compile(r"sk-ant-[a-z0-9]+-[A-Za-z0-9_\-]{8,}")


def scrub(msg: str) -> str:
    """Anthropic keys out of an error text (defence in depth: errors may echo one)."""
    return _KEY_RE.sub("***", msg)[:1000]


# ---------- agentd health ----------


async def agentd_health() -> str:
    """The credential label agentd reports ("订阅 …7gAA"); raises unless agentd is up and has a credential."""
    h = await agentd.health()
    if not h.get("ok"):
        c = h.get("credential") or {}
        raise RuntimeError("agentd has no credential" + (f": {c['error']}" if c.get("error") else ""))
    return agentd.credential_label(h)


class AgentdGate:
    """Tracks whether agentd answers and holds a credential.

    Checked before declaring ready, every 60 s while healthy, every 10 s while failing, and right
    after any call that failed with a connection-like error.
    """

    def __init__(self, check: Callable[[], Awaitable[str]] = agentd_health,
                 ok_interval: float = AGENTD_OK_INTERVAL, fail_interval: float = AGENTD_FAIL_INTERVAL):
        self.check = check
        self.ok_interval, self.fail_interval = ok_interval, fail_interval
        self.ok = False
        self.error = "" if agentd.AGENTD_TOKEN else "AGENTD_TOKEN is not set"
        self.credential = ""
        self.on_change: Callable[[], None] | None = None
        self._wake = asyncio.Event()

    @property
    def configured(self) -> bool:
        return bool(agentd.AGENTD_TOKEN)

    @property
    def ready(self) -> bool:
        return self.configured and self.ok

    async def check_now(self) -> bool:
        if not self.configured:
            return False
        try:
            cred, ok, err = await self.check(), True, ""
        except Exception as e:  # noqa: BLE001 - any failure means not ready
            cred, ok, err = self.credential, False, str(e) or type(e).__name__
        changed = ok != self.ok or err != self.error or cred != self.credential
        self.ok, self.error, self.credential = ok, err, cred
        if changed:
            if ok:
                log.info("agentd ok (%s)", cred)
            else:
                log.error("agentd check failed: %s", err)
            if self.on_change:
                self.on_change()
        return ok

    def recheck(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        if not self.configured:
            log.error("AGENTD_TOKEN is not set: refusing all calls")
            return
        while True:
            await self.check_now()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), self.ok_interval if self.ok else self.fail_interval)
            except asyncio.TimeoutError:
                pass


# ---------- worker ----------


class Worker:
    def __init__(self, socket_path: str, gate: AgentdGate, calls: Any = llm, max_inflight: int = MAX_INFLIGHT):
        self.socket_path = socket_path
        self.gate = gate
        self.calls = calls  # module-like: review, reflect, test, chat coroutines
        self.config: dict[str, Any] = {}
        self.sem = asyncio.Semaphore(max_inflight)
        self.chat_sem = asyncio.Semaphore(MAX_CHATS)
        self.tasks: dict[str, asyncio.Task] = {}
        self.inboxes: dict[str, Any] = {}  # running chat calls: their steer inbox (agent.Inbox)
        self.writer: asyncio.StreamWriter | None = None
        self.wlock = asyncio.Lock()
        self.sdk, self.cli = sdk_versions()
        gate.on_change = self._status_changed

    # -- io --

    async def send(self, msg: dict) -> None:
        w = self.writer
        if w is None:
            return
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        async with self.wlock:
            try:
                w.write(data)
                await w.drain()
            except (ConnectionError, RuntimeError):
                pass

    def status_fields(self) -> dict[str, Any]:
        # proxyOk / proxyError keep their names for Go: they now say whether agentd (and through it the proxy) is usable
        return {"ready": self.gate.ready, "proxyOk": self.gate.ok, "proxyError": self.gate.error, "credential": self.gate.credential}

    def _status_changed(self) -> None:
        if self.writer is not None:
            asyncio.ensure_future(self.send({"type": "status", **self.status_fields()}))

    async def run_forever(self) -> None:
        backoff = 0.5
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(self.socket_path, limit=MAX_LINE)
            except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
                log.info("connect %s: %s (retry in %.1fs)", self.socket_path, e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)
                continue
            backoff = 0.5
            log.info("connected to %s", self.socket_path)
            try:
                await self.session(reader, writer)
            except Exception as e:  # noqa: BLE001 - reconnect on any session failure
                log.warning("session ended: %s", e)
            finally:
                self.writer = None
                for t in list(self.tasks.values()):
                    t.cancel()
                self.tasks.clear()
                writer.close()
            await asyncio.sleep(backoff)

    async def session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        await self.send({"type": "hello", "worker": PROTOCOL, "sdk": self.sdk, "cli": self.cli, **self.status_fields()})
        while True:
            line = await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            await self.dispatch(msg)

    # -- messages --

    async def dispatch(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "ping":
            await self.send({"type": "pong"})
        elif kind == "config":
            self.config = {"model": msg.get("model") or llm.DEFAULT_MODEL, "effort": msg.get("effort"), "agent": msg.get("agent") or {}}
            log.info("config: model %s", self.config["model"])
        elif kind == "cancel":
            t = self.tasks.pop(str(msg.get("id")), None)
            if t:
                t.cancel()
        elif kind == "steer":
            # a further message for a running chat call: answered in it, or refused so Go retries it later
            cid = str(msg.get("id") or "")
            inbox = self.inboxes.get(str(msg.get("callId") or ""))
            if cid and inbox is not None and inbox.put(str(msg.get("message") or "")):
                await self.send({"type": "result", "id": cid, "result": {"ok": True}})
            elif cid:
                await self.send({"type": "error", "id": cid, "error": "the turn is not running or is ending"})
        elif kind in ("review", "reflect", "test", "chat"):
            cid = str(msg.get("id") or "")
            if not cid:
                return
            refusal = self.refusal()
            if refusal:
                await self.send({"type": "error", "id": cid, "error": refusal})
                return
            task = asyncio.ensure_future(self.handle(kind, cid, msg))
            self.tasks[cid] = task
            task.add_done_callback(lambda _t, cid=cid: self.tasks.pop(cid, None))

    def refusal(self) -> str:
        if not self.gate.configured:
            return "AGENTD_TOKEN is not set"
        if not self.gate.ok:
            return "agentd not usable: " + (self.gate.error or "not checked yet")
        return ""

    def timeout_for(self, msg: dict, default: float) -> float:
        dl = msg.get("deadlineMs")
        if isinstance(dl, (int, float)) and dl > 0:
            return max(1.0, dl / 1000 - time.time() - 0.5)
        return default

    async def handle(self, kind: str, cid: str, msg: dict) -> None:
        config = dict(self.config)  # snapshot: a config change does not affect a running call
        timeout = self.timeout_for(msg, {"reflect": 300.0, "chat": 600.0}.get(kind, 90.0))
        try:
            out = await asyncio.wait_for(self._run(kind, msg, config), timeout)
        except asyncio.CancelledError:
            return  # Go cancelled (deadline passed) or the connection dropped; nobody waits for an answer
        except asyncio.TimeoutError:
            await self.send({"type": "error", "id": cid, "error": "timeout"})
            return
        except Exception as e:  # noqa: BLE001 - report every failure to Go
            if getattr(e, "network", False):
                self.gate.recheck()
            await self.send({"type": "error", "id": cid, "error": scrub(str(e) or type(e).__name__)})
            return
        await self.send({"id": cid, **out})

    async def _run(self, kind: str, msg: dict, config: dict) -> dict:
        if kind == "chat":
            cid = str(msg.get("id"))

            async def emit(ev: dict) -> None:
                await self.send({"type": "event", "id": cid, "event": ev})

            import agent  # lazy: agent imports llm

            inbox = agent.Inbox()
            self.inboxes[cid] = inbox
            try:
                async with self.chat_sem:
                    return {"type": "result", "result": await self.calls.chat(msg, config, emit, inbox)}
            finally:
                inbox.close()
                self.inboxes.pop(cid, None)
        async with self.sem:
            if kind == "review":
                decision, meta = await self.calls.review(msg.get("request") or {}, config)
                return {"type": "decision", "decision": decision, "meta": meta}
            if kind == "reflect":
                return {"type": "result", "result": await self.calls.reflect(msg.get("request") or {}, config)}
            return {"type": "result", "result": await self.calls.test(config)}


def prepare_environment() -> None:
    """Process-wide: no model credential or proxy in this process (agentd holds them), writable HOME."""
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        if os.environ.pop(k, None) is not None:
            log.warning("ignoring %s from the environment (the credential is agentd's)", k)
    home = os.environ.get("HOME", "")
    if home:
        try:
            os.makedirs(home, exist_ok=True)
        except OSError:
            pass
    if not home or not os.access(home, os.W_OK):
        os.environ["HOME"] = "/tmp"


async def amain() -> None:
    run_dir = os.environ.get("CTG_RUN_DIR") or os.path.join("data", "run")
    sock = os.environ.get("CTG_AI_SOCKET") or os.path.join(run_dir, "ai.sock")
    prepare_environment()
    gate = AgentdGate()
    worker = Worker(sock, gate)
    log.info("ctg-ai worker %s (sdk %s), socket %s, agentd %s, tools on %s", PROTOCOL, worker.sdk or "?", sock, agentd.AGENTD_URL,
             mcp_http.LISTEN)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, stop.set)
        except NotImplementedError:
            pass
    mcp_http.SERVER_NAME = "ctg-agent"
    tasks = [asyncio.ensure_future(gate.run()), asyncio.ensure_future(worker.run_forever()), asyncio.ensure_future(mcp_http.serve())]
    await stop.wait()
    for t in tasks:
        t.cancel()


def main() -> None:
    logging.basicConfig(level=os.environ.get("CTG_AI_LOG", "INFO"), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
