"""Owns all sessions and the approvals AI is waiting for. Core loop only, except sessions()."""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

from .models import (
    AiMode,
    AiState,
    ConnectionConfig,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
    describe,
    endpoint_key,
)
from .session import ConnectionFactory, Session

logger = logging.getLogger(__name__)

ManagerListener = Callable[[str, object], None]

_IN_USE = (SessionState.CONNECTING, SessionState.CONNECTED, SessionState.DISCONNECTING)


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    session_id: str
    session_name: str
    summary: str
    detail: str


class SessionManager:
    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        max_events: int = 20000,
        default_ai_mode: AiMode = AiMode.ASK,
        approval_timeout: float = 55.0,
    ) -> None:
        self._factory = connection_factory
        self._max_events = max_events
        self._default_ai_mode = AiMode(default_ai_mode)
        self._approval_timeout = approval_timeout
        self._lock = threading.Lock()  # guards _sessions and _listeners
        self._sessions: dict[str, Session] = {}
        self._listeners: list[ManagerListener] = []
        self._approvals: dict[str, tuple[ApprovalRequest, asyncio.Future[bool]]] = {}
        self._session_ids = itertools.count(1)
        self._approval_ids = itertools.count(1)

    async def open(
        self, config: ConnectionConfig, *, name: str = "", source: Source = Source.HUMAN
    ) -> Session:
        self._check_endpoint(config)
        session = Session(
            f"s{next(self._session_ids)}",
            config,
            self._factory,
            name=name,
            max_events=self._max_events,
            ai_mode=self._default_ai_mode,
            request_approval=self.request_approval,
            notify=self._notify,
            check_endpoint=self._check_session,
            opened_by=source,
        )
        logger.info("%s opens session %s: %s", source, session.id, describe(config))
        with self._lock:
            self._sessions[session.id] = session
        self._notify("session_added", session)
        try:
            await session.connect()
        except BaseException:
            self._remove(session.id)
            raise
        return session

    async def reconnect(self, session_id: str, *, config: ConnectionConfig | None = None) -> None:
        """Close and open the same endpoint again, optionally with new settings."""
        session = self.get(session_id)
        self._check_endpoint(session.config, session)  # before its settings are changed
        await session.reconnect(config)

    def _check_session(self, session: Session) -> None:
        # Runs right before connecting, so a session closed in the meantime cannot reopen a port.
        self.get(session.id)
        self._check_endpoint(session.config, session)

    def _check_endpoint(self, config: ConnectionConfig, exclude: Session | None = None) -> None:
        if not isinstance(config, SerialConfig):
            return
        key = endpoint_key(config)
        for other in self.sessions():
            if other is not exclude and other.state in _IN_USE and endpoint_key(other.config) == key:
                raise HongTermError(
                    "ALREADY_OPEN", f"{config.port} is already open in session {other.id}"
                )

    async def close(self, session_id: str) -> None:
        session = self.get(session_id)
        try:
            await session.disconnect()
        finally:
            self._remove(session_id)

    async def close_all(self) -> None:
        sessions = self.sessions()
        results = await asyncio.gather(
            *(self.close(session.id) for session in sessions), return_exceptions=True
        )
        for session, result in zip(sessions, results, strict=True):
            if isinstance(result, Exception):
                logger.error("Closing session %s failed", session.id, exc_info=result)

    def get(self, session_id: str) -> Session:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise HongTermError("NOT_FOUND", f"No session {session_id!r}")
        return session

    def sessions(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    def _remove(self, session_id: str) -> None:
        with self._lock:
            removed = self._sessions.pop(session_id, None)
        if removed is None:
            return
        for request, answer in self._approvals.values():
            if request.session_id == session_id:
                answer.cancel()
        self._notify("session_removed", session_id)

    async def request_approval(self, session: Session | None, summary: str, detail: str) -> None:
        stop = session.ai_stop_event if session is not None else asyncio.Event()
        if stop.is_set():
            raise _ai_stopped()
        with self._lock:
            attended = bool(self._listeners)
        if not attended:
            raise HongTermError("DENIED", "Nobody is available to approve this action")

        request = ApprovalRequest(
            id=f"a{next(self._approval_ids)}",
            session_id=session.id if session is not None else "",
            session_name=session.name if session is not None else "",
            summary=summary,
            detail=detail,
        )
        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        stopped = asyncio.create_task(stop.wait())
        self._approvals[request.id] = (request, answer)
        try:
            self._notify("approval", request)
            await asyncio.wait(
                {answer, stopped},
                timeout=self._approval_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stopped.cancel()
            del self._approvals[request.id]
            self._notify("approval_done", request.id)
        if stop.is_set():
            raise _ai_stopped()
        if answer.cancelled():
            raise HongTermError("NOT_FOUND", "The session was closed")
        if not answer.done():
            raise HongTermError("APPROVAL_TIMEOUT", "The user did not answer the approval request")
        if not answer.result():
            raise HongTermError("DENIED", "The user denied this action")

    def resolve_approval(self, request_id: str, allow: bool) -> None:
        """Ignores requests that are already answered, cancelled or expired."""
        _, answer = self._approvals.get(request_id, (None, None))
        if answer is not None and not answer.done():
            answer.set_result(allow)

    def set_ai_activity(self, state: AiState, detail: str = "") -> None:
        self._notify("ai_activity", (state, detail))

    def add_listener(self, cb: ManagerListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(cb)

        def remove() -> None:
            with self._lock:
                if cb in self._listeners:
                    self._listeners.remove(cb)

        return remove

    def _notify(self, kind: str, payload: object) -> None:
        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(kind, payload)
            except Exception:
                logger.exception("Manager listener failed on %s", kind)


def _ai_stopped() -> HongTermError:
    return HongTermError("AI_STOPPED", "The user stopped AI access")
