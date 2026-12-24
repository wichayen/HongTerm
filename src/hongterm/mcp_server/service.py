"""Runs the MCP server on 127.0.0.1 inside the core event loop."""

from __future__ import annotations

import asyncio
import hmac
import logging
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import uvicorn
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hongterm.connections.factory import list_serial_ports
from hongterm.core.models import HongTermError
from hongterm.mcp_server.tools import (
    CLIENT_GONE,
    AiActivity,
    ProfileFactory,
    ToolContext,
    ToolServer,
    config_from_profile,
)

if TYPE_CHECKING:
    from hongterm.core.manager import SessionManager
    from hongterm.storage.secrets import SecretStore
    from hongterm.storage.session_log import LogController
    from hongterm.storage.settings import Settings

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
PATH = "/mcp"
_CLIENT_WINDOW = 300.0  # seconds a client counts as recently active
_MAX_CLIENTS = 20
_MAX_MCP_SESSIONS = 50
_GRACE = 1  # seconds for open requests at shutdown
_STOP_TIMEOUT = 5.0


class BearerAuth:
    """ASGI middleware: 401 unless the request carries exactly the right bearer token."""

    def __init__(self, app: ASGIApp, secrets: SecretStore) -> None:
        self._app = app
        self._secrets = secrets

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return  # the server is configured for plain HTTP only
        if await self._authorized(scope):
            await self._app(scope, receive, send)
            return
        response = PlainTextResponse("Unauthorized", 401, {"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)

    async def _authorized(self, scope: Scope) -> bool:
        values = [value for name, value in scope["headers"] if name == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, given = values[0].partition(b" ")
        # Read for every request, so that rotating the token takes effect at once.
        # In a thread, because the credential store may block.
        token = await asyncio.to_thread(self._secrets.mcp_token)
        return scheme.lower() == b"bearer" and hmac.compare_digest(given.strip(), token.encode())


class _RequestGate:
    """ASGI middleware that lets running calls finish before the MCP sessions are ended.

    It also tells the tools, through CLIENT_GONE in the scope, when the client closes the connection.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._closed = False
        self._calls = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._closed:
            await PlainTextResponse("Shutting down", 503)(scope, receive, send)
            return
        if scope["method"] != "POST":  # a GET is an event stream that stays open
            await self._app(scope, receive, send)
            return
        gone = scope[CLIENT_GONE] = asyncio.Event()

        async def watched_receive() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                gone.set()
            return message

        self._calls += 1
        self._idle.clear()
        try:
            await self._app(scope, watched_receive, send)
        finally:
            self._calls -= 1
            if not self._calls:
                self._idle.set()

    async def close(self) -> None:
        self._closed = True
        await asyncio.wait({idle := asyncio.ensure_future(self._idle.wait())}, timeout=_GRACE)
        idle.cancel()


class _HttpServer(uvicorn.Server):
    """uvicorn without signal handlers; `ready` is set once it accepts connections."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self.ready.set()

    def drop_connections(self) -> None:
        """Close what is still open after the graceful shutdown, so the port is free again."""
        for connection in list(self.server_state.connections):
            if transport := getattr(connection, "transport", None):
                transport.abort()


class McpService:
    def __init__(
        self,
        manager: SessionManager,
        settings: Settings,
        secrets: SecretStore,
        log_controller: LogController,
        connection_factory_profiles: ProfileFactory | None = None,
    ) -> None:
        """`connection_factory_profiles` turns a saved profile into a config without secrets."""
        self._manager = manager
        self._settings = settings
        self._secrets = secrets
        self._logs = log_controller
        self._profile_factory = connection_factory_profiles or config_from_profile
        self._lock = asyncio.Lock()
        self._clients: dict[str, float] = {}
        self._port: int | None = None
        self._server: _HttpServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._context: ToolContext | None = None
        self._gate: _RequestGate | None = None
        self._end_sessions = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def url(self) -> str:
        port = self._port if self.running and self._port else self._settings.mcp_port
        return f"http://{HOST}:{port}{PATH}"

    def clients(self) -> list[str]:
        oldest = time.monotonic() - _CLIENT_WINDOW
        return sorted(name for name, seen in list(self._clients.items()) if seen >= oldest)

    async def start(self) -> None:
        """Start serving; does nothing when already running."""
        async with self._lock:
            if self.running:
                return
            await asyncio.to_thread(self._secrets.mcp_token)  # create it before the first request
            listener = _bind(self._settings.mcp_port)
            try:
                await self._launch(listener)
            except BaseException:
                await self._shut_down()
                listener.close()
                raise

    async def stop(self) -> None:
        """Stop serving and end waiting tool calls. Terminal sessions are not touched."""
        async with self._lock:
            await self._shut_down()

    async def _launch(self, listener: socket.socket) -> None:
        self._port = listener.getsockname()[1]
        self._context = ToolContext(
            manager=self._manager,
            settings=self._settings,
            secrets=self._secrets,
            logs=self._logs,
            activity=AiActivity(self._manager.set_ai_activity),
            list_ports=list_serial_ports,
            profile_factory=self._profile_factory,
        )
        # The SDK's session manager runs only once, so every start needs a new server.
        mcp = ToolServer(self._context, middleware=[self._note_client])
        app = mcp.streamable_http_app(
            streamable_http_path=PATH,
            max_sessions=_MAX_MCP_SESSIONS,
            transport_security=_allowed_origins(self._port),
        )
        self._gate = _RequestGate(app)
        self._end_sessions = asyncio.Event()
        self._server = _HttpServer(
            uvicorn.Config(
                BearerAuth(self._gate, self._secrets),
                lifespan="off",  # a failing lifespan would end in sys.exit(); see _serve
                ws="none",
                log_config=None,
                access_log=False,
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=_GRACE,
            )
        )
        self._task = asyncio.create_task(
            _serve(mcp, self._server, listener, self._end_sessions), name="mcp-server"
        )
        ready = asyncio.ensure_future(self._server.ready.wait())
        try:
            await asyncio.wait({self._task, ready}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
        if self._task.done():
            cause = None if self._task.cancelled() else self._task.exception()
            raise HongTermError("INTERNAL", "The MCP server could not start.") from cause
        self._task.add_done_callback(_log_failure)
        logger.info("MCP server listening on %s", self.url)

    async def _shut_down(self) -> None:
        if self._context:
            self._context.stopping.set()  # waiting calls answer with an error instead of hanging
        if self._gate and self.running:
            await self._gate.close()
        if self._task and self._server:
            self._server.should_exit = True
            self._end_sessions.set()
            _, pending = await asyncio.wait({self._task}, timeout=_STOP_TIMEOUT)
            if pending:
                logger.warning("The MCP server did not stop in time and is cancelled")
                self._task.cancel()
                await asyncio.wait({self._task}, timeout=_STOP_TIMEOUT)
            self._server.drop_connections()
        if self._context:
            self._context.activity.close()
        self._clients.clear()
        self._task = self._server = self._gate = self._context = self._port = None

    async def _note_client(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if self._context:
            self._context.activity.touch()
        try:
            return await call_next(ctx)
        finally:
            # After the call: `initialize` is what makes the name known.
            self._remember_client(ctx)

    def _remember_client(self, ctx: ServerRequestContext[Any, Any]) -> None:
        params = ctx.session.client_params
        raw = params.client_info.name if params else _announced_name(ctx)
        name = "".join(char for char in raw if char.isprintable())[:80] or "unknown"
        self._clients.pop(name, None)
        self._clients[name] = time.monotonic()
        while len(self._clients) > _MAX_CLIENTS:
            del self._clients[next(iter(self._clients))]


def _announced_name(ctx: ServerRequestContext[Any, Any]) -> str:
    info = (ctx.params or {}).get("clientInfo")
    return str(info.get("name", "")) if isinstance(info, dict) else ""


async def _serve(
    mcp: ToolServer, server: _HttpServer, listener: socket.socket, end_sessions: asyncio.Event
) -> None:
    ending = asyncio.create_task(end_sessions.wait())
    serving: asyncio.Task[None] | None = None
    try:
        async with mcp.session_manager.run():
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            await asyncio.wait({serving, ending}, return_when=asyncio.FIRST_COMPLETED)
        # Leaving the block closed the clients' event streams, which uvicorn would wait for.
        await serving
    finally:
        tasks = [task for task in (ending, serving) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _log_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (error := task.exception()):
        logger.error("The MCP server stopped unexpectedly", exc_info=error)


def _bind(port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            # Otherwise another program could bind the same port and receive the token.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
        listener.listen(100)
    except (OSError, OverflowError) as exc:
        listener.close()
        raise HongTermError(
            "CONNECT_FAILED",
            f"The MCP server cannot use port {port}: it is in use or not permitted. "
            "Close the other program or choose another port in the settings.",
        ) from exc
    listener.setblocking(False)
    return listener


def _allowed_origins(port: int) -> TransportSecuritySettings:
    hosts = [f"{HOST}:{port}", f"localhost:{port}"]
    return TransportSecuritySettings(
        allowed_hosts=hosts, allowed_origins=[f"http://{host}" for host in hosts]
    )
