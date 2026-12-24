"""`hongterm-mcp`: a stdio MCP server for AI clients that start their servers as a command.

It holds no terminal session. Every tool call is forwarded to the running HongTerm application,
which applies the permissions and shows the activity as usual.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, cast

import httpx2
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, Implementation

from hongterm.core.models import HongTermError
from hongterm.mcp_server.service import HOST, PATH
from hongterm.mcp_server.tools import ToolContext, ToolServer, error_result
from hongterm.storage.secrets import MCP_TOKEN, SecretStore
from hongterm.storage.settings import SettingsStore

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 3.0
_READ_TIMEOUT = 60.0  # the application sends a keep-alive every 15 s during long calls

_NOT_RUNNING = (
    "HongTerm is not reachable. Ask the user to start HongTerm and to check that "
    "the MCP server is enabled there and shows no error, then try again."
)
_NO_TOKEN = (
    "HongTerm's access token cannot be read from Windows Credential Manager. "
    "Ask the user to restart HongTerm."
)
_BAD_TOKEN = "HongTerm refused the stored access token. Ask the user to restart HongTerm."
_LOST = (
    "The connection to HongTerm ended during the call. The input may already have been sent: "
    "check with list_sessions and get_recent_output before repeating it."
)


class Bridge(ToolServer):
    """Lists the same tools as the application, but runs none of them itself."""

    def __init__(self, port: Callable[[], int], token: Callable[[], str | None]) -> None:
        # Tools use their context only when they run, and call_tool never runs them here.
        super().__init__(cast(ToolContext, None))
        self._port = port
        self._token = token

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult:
        # Read for every call, so that a new port, a rotated token or a restart needs no action.
        try:
            port, token = await asyncio.to_thread(lambda: (self._port(), self._token()))
        except HongTermError as exc:
            return error_result(exc.code, exc.message)
        if not await _listening(port):
            return error_result("NOT_RUNNING", _NOT_RUNNING)
        if not token:
            return error_result("UNAUTHORIZED", _NO_TOKEN)
        statuses: list[int] = []
        sent = False

        async def note_status(response: httpx2.Response) -> None:
            statuses.append(response.status_code)

        http = httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx2.Timeout(_READ_TIMEOUT, connect=_CONNECT_TIMEOUT),
            event_hooks={"response": [note_status]},
            trust_env=False,  # a system proxy must never see the token
        )
        try:
            async with http:
                transport = streamable_http_client(f"http://{HOST}:{port}{PATH}", http_client=http)
                async with Client(
                    transport, client_info=_caller(context), validate_tool_results=False
                ) as client:
                    sent = True
                    return await client.call_tool(name, arguments)
        except Exception:
            if 401 in statuses:
                return error_result("UNAUTHORIZED", _BAD_TOKEN)
            logger.warning("Call to HongTerm failed", exc_info=True)  # on stderr
            if not sent:  # not HongTerm, or it is just shutting down
                return error_result("NOT_RUNNING", _NOT_RUNNING)
            return error_result("CONNECTION_LOST", _LOST)


def _caller(context: Context[Any, Any] | None) -> Implementation:
    """The AI client's own name, so that HongTerm shows who is really connected."""
    params = context.request_context.session.client_params if context else None
    return params.client_info if params else Implementation(name="hongterm-mcp", version="")


async def _listening(port: int) -> bool:
    try:
        async with asyncio.timeout(_CONNECT_TIMEOUT):
            _, writer = await asyncio.open_connection(HOST, port)
    except OSError:  # includes TimeoutError
        return False
    writer.close()
    return True


def main() -> None:
    secrets = SecretStore()
    bridge = Bridge(
        port=lambda: SettingsStore().peek().mcp_port,
        token=lambda: secrets.get(MCP_TOKEN),
    )
    try:
        asyncio.run(bridge.run_stdio_async())
    except KeyboardInterrupt:
        pass
