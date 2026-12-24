"""The stdio bridge: as a real child process, and in process against the real MCP service."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp_types import Implementation

from hongterm.connections.factory import make_factory
from hongterm.core.manager import SessionManager
from hongterm.core.models import AiMode, DemoConfig
from hongterm.mcp_server.bridge import Bridge
from hongterm.mcp_server.service import McpService
from hongterm.storage.secrets import SecretStore
from hongterm.storage.session_log import LogController
from hongterm.storage.settings import Settings

WAIT = 15.0


class App:
    """The parts of a running HongTerm that the bridge talks to."""

    def __init__(self, home: Path) -> None:
        self.settings = Settings(mcp_port=0, log_dir=str(home))
        self.secrets = SecretStore.with_backend(None)
        self.manager = SessionManager(make_factory(None, home / "known_hosts"))
        self.service = McpService(
            self.manager, self.settings, self.secrets, LogController(self.settings)
        )
        self.token: str | None = self.secrets.mcp_token()

    @property
    def port(self) -> int:
        return int(self.service.url.split(":")[2].split("/")[0])

    def bridge(self) -> Bridge:
        port = self.port
        return Bridge(lambda: port, lambda: self.token)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[App]:
    app = App(tmp_path)
    await app.service.start()
    yield app
    await app.service.stop()
    await app.manager.close_all()


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await asyncio.wait_for(client.call_tool(tool, arguments), WAIT)
    assert result.structured_content is not None
    return result.structured_content


async def test_a_command_runs_in_the_session_the_human_opened(app: App) -> None:
    session = await app.manager.open(DemoConfig())
    session.set_ai_mode(AiMode.AUTO)
    async with Client(app.bridge(), client_info=Implementation(name="my-agent", version="1")) as ai:
        assert [s["session_id"] for s in (await call(ai, "list_sessions"))["sessions"]] == [session.id]
        result = await call(ai, "run_command", session_id=session.id, command="whoami")
    assert (result["status"], result["output"]) == ("completed", "petalinux")
    assert app.service.clients() == ["my-agent"]


async def test_the_permission_of_the_application_applies(app: App) -> None:
    session = await app.manager.open(DemoConfig())
    session.set_ai_mode(AiMode.READ_ONLY)
    async with Client(app.bridge()) as ai:
        result = await call(ai, "send_command", session_id=session.id, text="reboot")
    assert result["error"]["code"] == "READ_ONLY"


async def test_a_rejected_token_is_reported_without_showing_it(app: App) -> None:
    app.token = "wrong-token"
    async with Client(app.bridge()) as ai:
        result = await call(ai, "list_sessions")
    assert result["error"]["code"] == "UNAUTHORIZED"
    assert "wrong-token" not in str(result)


async def test_calls_work_again_after_the_application_was_restarted(app: App) -> None:
    app.settings.mcp_port = app.port
    async with Client(app.bridge()) as ai:
        await app.service.stop()
        assert (await call(ai, "list_sessions"))["error"]["code"] == "NOT_RUNNING"
        await app.service.start()
        assert await call(ai, "list_sessions") == {"sessions": []}


async def test_another_program_on_the_port_is_not_taken_for_a_lost_call() -> None:
    async def hang_up(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, Client(Bridge(lambda: port, lambda: "secret-token")) as ai:
        result = await call(ai, "list_sessions")
    assert result["error"]["code"] == "NOT_RUNNING"
    assert "secret-token" not in str(result)


async def test_a_connection_that_breaks_during_a_call_is_a_coded_error(app: App) -> None:
    session = await app.manager.open(DemoConfig())
    async with Client(app.bridge()) as ai:
        waiting = asyncio.create_task(call(ai, "wait_for_text", session_id=session.id, text="never"))
        async with asyncio.timeout(WAIT):
            while not (app.service._server and app.service._gate and app.service._gate._calls):
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.3)  # the handshake is over and the tool is waiting
            app.service._server.drop_connections()
        assert (await waiting)["error"]["code"] == "CONNECTION_LOST"


async def test_a_missing_token_is_not_reported_as_not_running(app: App) -> None:
    app.token = None
    async with Client(app.bridge()) as ai:
        assert (await call(ai, "list_sessions"))["error"]["code"] == "UNAUTHORIZED"


async def test_a_cancelled_call_releases_the_session(app: App) -> None:
    session = await app.manager.open(DemoConfig())
    session.set_ai_mode(AiMode.AUTO)
    async with Client(app.bridge()) as ai:
        waiting = asyncio.create_task(
            ai.call_tool("wait_for_text", {"session_id": session.id, "text": "never", "timeout": 60})
        )
        await asyncio.sleep(0.3)
        waiting.cancel()
        await asyncio.wait({waiting}, timeout=WAIT)
        assert "sessions" in await call(ai, "list_sessions")


async def test_as_a_command_it_lists_the_tools_while_the_application_is_closed(tmp_path: Path) -> None:
    # The null keyring keeps the test away from the user's credential store.
    code = (
        "import hongterm.mcp_server.bridge as b, sys; from hongterm.storage.secrets import SecretStore as S;"
        "b.SecretStore = lambda: S.with_backend(None); b.main(); assert 'PySide6' not in sys.modules"
    )
    server = StdioServerParameters(
        command=sys.executable, args=["-c", code], env={"HONGTERM_HOME": str(tmp_path)}
    )
    async with asyncio.timeout(WAIT):
        async with Client(server) as ai:
            tools = {tool.name for tool in (await ai.list_tools()).tools}
            assert {"list_sessions", "run_command", "read_terminal"} <= tools
            assert (await call(ai, "list_sessions"))["error"]["code"] == "NOT_RUNNING"
