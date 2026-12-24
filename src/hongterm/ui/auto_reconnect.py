"""Opens a lost serial port again when it comes back. Runs on the core loop; no Qt."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from hongterm.core.manager import SessionManager
from hongterm.core.models import AiMode, HongTermError, SerialConfig, SessionState, endpoint_key
from hongterm.core.session import Session
from hongterm.storage.settings import Settings

logger = logging.getLogger(__name__)

RETRY_SECONDS = 1.0  # how often the list of ports is checked
MAX_RETRY_SECONDS = 30.0  # reached while the port is listed but cannot be opened


class AutoReconnect:
    """One retry task per lost session, until it is connected or anyone else takes over. The
    owner calls `stop` when someone asks to disconnect, which need not change the state.

    `changed` is called when retrying starts or ends. Only `active` may be used elsewhere.
    """

    def __init__(
        self,
        manager: SessionManager,
        settings: Settings,
        list_ports: Callable[[], list[tuple[str, str]]],
        changed: Callable[[Session], None],
    ) -> None:
        self._manager = manager
        self._settings = settings
        self._list_ports = list_ports
        self._changed = changed
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._connecting: set[str] = set()  # state changes caused by this class

    def active(self, session_id: str) -> bool:
        return session_id in self._tasks

    def on_state(self, session: Session) -> None:
        if session.id in self._connecting:
            return
        if session.state not in (SessionState.CONNECTION_LOST, SessionState.DISCONNECTED):
            self.stop(session.id)  # someone else connects it
        elif (
            session.state is SessionState.CONNECTION_LOST
            and self._settings.auto_reconnect
            and isinstance(session.config, SerialConfig)
            and session.id not in self._tasks
        ):
            self._tasks[session.id] = asyncio.create_task(self._run(session))

    def stop(self, session_id: str) -> None:
        if task := self._tasks.pop(session_id, None):
            task.cancel()

    def stop_all(self) -> None:
        for session_id in list(self._tasks):
            self.stop(session_id)

    async def _run(self, session: Session) -> None:
        self._changed(session)
        try:
            await self._retry(session)
        except Exception:
            logger.exception("Automatic reconnect of session %s failed", session.id)
        finally:
            if self._tasks.get(session.id) is asyncio.current_task():
                del self._tasks[session.id]
            self._changed(session)

    async def _retry(self, session: Session) -> None:
        delay = RETRY_SECONDS
        while True:
            await asyncio.sleep(delay)
            if not self._settings.auto_reconnect:
                return
            if not await self._is_listed(session):
                delay = RETRY_SECONDS
                continue
            if session.ai_mode is AiMode.AUTO:
                session.set_ai_mode(AiMode.ASK)  # the board may have restarted
            if await self._connect(session):
                return
            delay = min(delay * 2, MAX_RETRY_SECONDS)

    async def _is_listed(self, session: Session) -> bool:
        wanted = endpoint_key(session.config)
        ports = await asyncio.to_thread(self._list_ports)
        return any(endpoint_key(SerialConfig(device)) == wanted for device, _ in ports)

    async def _connect(self, session: Session) -> bool:
        """Return whether retrying is over."""
        self._connecting.add(session.id)
        try:
            await self._manager.reconnect(session.id)
        except HongTermError as exc:
            return exc.code != "CONNECT_FAILED"  # closed, or the port is used by another session
        finally:
            self._connecting.discard(session.id)
        return session.state is not SessionState.CONNECTION_LOST
