"""Connects the GUI thread to the core thread. Widgets talk only to this class."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import shiboken6
from PySide6.QtCore import QObject, Qt, Signal, Slot

from hongterm.core.manager import ApprovalRequest, SessionManager
from hongterm.core.models import (
    AiMode,
    AiState,
    ConnectionConfig,
    HongTermError,
    SerialConfig,
    SessionState,
    SshConfig,
)
from hongterm.core.runtime import CoreRuntime
from hongterm.core.session import Session
from hongterm.mcp_server.service import McpService
from hongterm.storage.secrets import SecretStore
from hongterm.storage.session_log import LogController
from hongterm.storage.settings import Settings, SettingsStore
from hongterm.ui.auto_reconnect import AutoReconnect

logger = logging.getLogger(__name__)

HOST_KEY_TIMEOUT = 120.0
_ENTER = {"CR": b"\r", "LF": b"\n", "CRLF": b"\r\n"}

type PortLister = Callable[[], list[tuple[str, str]]]
type ErrorHandler = Callable[[str], object]


@dataclass(frozen=True)
class HostKeyRequest:
    host: str
    port: int
    key_type: str
    fingerprint: str
    changed: bool
    _answer: concurrent.futures.Future[bool] = field(
        default_factory=concurrent.futures.Future, repr=False
    )

    def answer(self, accept: bool) -> None:
        """Thread-safe. Only the first answer counts."""
        with contextlib.suppress(concurrent.futures.InvalidStateError):
            self._answer.set_result(accept)


class HostKeyBroker(QObject):
    """Lets the core ask the user about an SSH host key. No answer means rejected."""

    requested = Signal(object)  # HostKeyRequest
    finished = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pending: list[HostKeyRequest] = []
        self._closed = False

    async def ask(self, host: str, port: int, key_type: str, fingerprint: str, changed: bool) -> bool:
        """The `HostKeyPrompt` given to the connections. Runs on the core loop."""
        request = HostKeyRequest(host, port, key_type, fingerprint, changed)
        self._pending.append(request)
        if self._closed:
            request.answer(False)
        else:
            self.requested.emit(request)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(request._answer), HOST_KEY_TIMEOUT)
        except TimeoutError:
            return False
        finally:
            self._pending.remove(request)
            if not self._closed:
                self.finished.emit(request)

    def close(self) -> None:
        """Reject open and future questions, so that shutdown never waits for the user."""
        self._closed = True
        for request in list(self._pending):
            request.answer(False)


class Controller(QObject):
    """GUI-side API of the core. Every signal is emitted on the GUI thread."""

    session_added = Signal(object)  # Session
    session_removed = Signal(str)
    session_changed = Signal(object)  # Session: state, AI mode, pending line or automatic reconnect
    link_starting = Signal(object, int)  # Session; its stream position before the new connection
    approval_requested = Signal(object)  # ApprovalRequest
    approval_done = Signal(str)
    ai_activity = Signal(object, str)  # AiState, detail
    ai_stopped_changed = Signal(bool)
    mcp_changed = Signal()
    settings_changed = Signal()
    log_changed = Signal(str)  # session id
    failed = Signal(str)

    _posted = Signal(object)  # a callable, from any thread

    def __init__(
        self,
        *,
        runtime: CoreRuntime,
        manager: SessionManager,
        service: McpService,
        settings: Settings,
        store: SettingsStore,
        secrets: SecretStore,
        logs: LogController,
        list_ports: PortLister,
        host_keys: HostKeyBroker,
    ) -> None:
        super().__init__()
        self._runtime = runtime
        self._manager = manager
        self._service = service
        self.settings = settings
        self._store = store
        self._secrets = secrets
        self._logs = logs
        self._list_ports = list_ports
        self.host_keys = host_keys
        self._auto_reconnect = AutoReconnect(
            manager, settings, lambda: self._list_ports(), self._post_changed
        )
        self.ai_stopped = False
        self.mcp_error = ""
        self._approvals: set[str] = set()
        self._remove_listener: Callable[[], None] | None = None
        self._closed = False
        self._posted.connect(self._run_posted, Qt.ConnectionType.QueuedConnection)

    # -- life cycle --------------------------------------------------------------------

    def start(self) -> None:
        self._remove_listener = self._manager.add_listener(self._on_core)
        if self.settings.mcp_enabled:
            self.start_mcp()

    def shutdown(self, timeout: float = 8.0) -> None:
        """Stop everything, within a bounded time. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        self.host_keys.close()
        try:
            self._runtime.submit(self._close_core()).result(timeout)
        except concurrent.futures.TimeoutError:
            logger.error("The core did not close in %.0f s; stopping it anyway", timeout)
        except Exception:
            logger.exception("Closing the core failed")
        self._runtime.stop()
        self._logs.stop_all()

    async def _close_core(self) -> None:
        if self._remove_listener:
            self._remove_listener()
        self._auto_reconnect.stop_all()
        results = await asyncio.gather(
            self._service.stop(), self._manager.close_all(), return_exceptions=True
        )
        for error in results:
            if isinstance(error, Exception):
                logger.error("Error while closing", exc_info=error)

    # -- thread crossing ---------------------------------------------------------------

    def run[T](
        self,
        coro: Coroutine[Any, Any, T],
        *,
        on_ok: Callable[[T], object] | None = None,
        on_error: ErrorHandler | None = None,
        context: QObject | None = None,
    ) -> None:
        """Run on the core loop; call back on the GUI thread, unless `context` was deleted."""
        if self._closed:
            coro.close()
            return
        future = self._runtime.submit(coro)
        future.add_done_callback(
            lambda done: self._post(partial(self._finish, done, on_ok, on_error, context))
        )

    def _finish(
        self,
        future: concurrent.futures.Future[Any],
        on_ok: Callable[[Any], object] | None,
        on_error: ErrorHandler | None,
        context: QObject | None,
    ) -> None:
        if future.cancelled() or (context is not None and not shiboken6.isValid(context)):
            return
        error = future.exception()
        if error is None:
            if on_ok:
                on_ok(future.result())
            return
        if isinstance(error, HongTermError):
            message = error.message
        else:
            logger.error("Unexpected error in the core", exc_info=error)
            message = f"Unexpected error: {type(error).__name__}"
        (on_error or self.failed.emit)(message)

    def _post(self, action: Callable[[], object]) -> None:
        if not self._closed:
            self._posted.emit(action)

    @Slot(object)
    def _run_posted(self, action: Callable[[], object]) -> None:
        if not self._closed:
            action()

    def _on_core(self, kind: str, payload: Any) -> None:
        """Manager listener, on the core thread."""
        match kind:
            case "session_added":
                self._prepare_session(payload)
                self._post(partial(self.session_added.emit, payload))
            case "session_removed":
                self._auto_reconnect.stop(payload)
                self._logs.stop(payload)
                self._post(partial(self.session_removed.emit, payload))
            case "session_state":
                self._auto_reconnect.on_state(payload)
                if payload.state is SessionState.CONNECTING:
                    position = payload.stream.last_seq
                    self._post(partial(self.link_starting.emit, payload, position))
                self._post_changed(payload)
            case "disconnect_requested":
                self._auto_reconnect.stop(payload.id)
                self._post_changed(payload)  # the state may be "disconnected" already
            case "ai_mode" | "human_line":
                self._post_changed(payload)
            case "approval":
                self._post(partial(self._on_approval, payload))
            case "approval_done":
                self._post(partial(self._on_approval_done, payload))
            case "ai_activity":
                state, detail = payload
                self._post(partial(self.ai_activity.emit, AiState(state), detail))

    def _post_changed(self, session: Session) -> None:
        self._post(partial(self.session_changed.emit, session))

    def _prepare_session(self, session: Session) -> None:
        # Here rather than on the GUI thread, so that the log contains the first bytes.
        if self.ai_stopped:
            session.stop_ai()
        if self.settings.auto_log:
            try:
                self._logs.start(session)
            except HongTermError as exc:
                self._post(partial(self.failed.emit, exc.message))

    # -- sessions ----------------------------------------------------------------------

    def open_session(
        self,
        config: ConnectionConfig,
        name: str = "",
        *,
        saved_profile: str = "",
        on_error: ErrorHandler | None = None,
    ) -> None:
        """`saved_profile` names the profile whose stored password may be used."""
        self.run(self._open(config, name, saved_profile), on_error=on_error)

    async def _open(self, config: ConnectionConfig, name: str, saved_profile: str) -> Session:
        if saved_profile and isinstance(config, SshConfig):
            names = secret_names(saved_profile)
            password, passphrase = await asyncio.to_thread(
                lambda: [self._secrets.get(secret) or "" for secret in names]
            )
            config.password = config.password or password
            config.passphrase = config.passphrase or passphrase
        return await self._manager.open(config, name=name)

    def close_session(self, session_id: str) -> None:
        self.run(self._manager.close(session_id))

    def disconnect_session(self, session: Session) -> None:
        self.run(session.disconnect())

    def reconnect_session(self, session: Session) -> None:
        self.run(self._reconnect(session))

    async def _reconnect(self, session: Session) -> None:
        self._auto_reconnect.stop(session.id)
        await self._manager.reconnect(session.id)

    def is_reconnecting(self, session_id: str) -> bool:
        """Whether a lost session is being reopened automatically."""
        return self._auto_reconnect.active(session_id)

    def update_serial(
        self, session: Session, config: SerialConfig, on_error: ErrorHandler | None = None
    ) -> None:
        self.run(session.update_serial(config), on_error=on_error)

    def send_break(self, session: Session) -> None:
        self.run(session.send_break(), on_error=self._break_failed)

    def _break_failed(self, message: str) -> None:
        self.failed.emit(f"Cannot send BREAK: {message}")

    def send(self, session: Session, data: bytes) -> None:
        """Send what the user typed. The device echoes it; nothing is printed here."""
        self.run(session.send_human(data.replace(b"\r", _ENTER[self.settings.enter_sends])))

    def send_reply(self, session: Session, data: bytes) -> None:
        """Send what the terminal itself answers to a query of the device."""
        self.run(session.send_terminal_reply(data))

    def resize(self, session: Session, cols: int, rows: int) -> None:
        self.run(session.resize(cols, rows))

    def reset_human_line(self, session: Session) -> None:
        self._runtime.call(session.reset_human_line)

    # -- AI control --------------------------------------------------------------------

    def set_ai_mode(self, session: Session, mode: AiMode) -> None:
        self._runtime.call(session.set_ai_mode, mode)

    def stop_ai(self) -> None:
        """Stop AI in every session, including those opened later, until `resume_ai`."""
        self._set_ai_stopped(True)
        for session in self._manager.sessions():
            self._runtime.call(session.stop_ai)
        for request_id in list(self._approvals):
            self.resolve_approval(request_id, False)

    def resume_ai(self) -> None:
        self._set_ai_stopped(False)
        for session in self._manager.sessions():
            self._runtime.call(session.resume_ai)

    def _set_ai_stopped(self, stopped: bool) -> None:
        self.ai_stopped = stopped
        self.ai_stopped_changed.emit(stopped)

    def resolve_approval(self, request_id: str, allow: bool) -> None:
        self._runtime.call(self._manager.resolve_approval, request_id, allow)

    def _on_approval(self, request: ApprovalRequest) -> None:
        if self.ai_stopped:  # a request without a session is not covered by Session.stop_ai
            self.resolve_approval(request.id, False)
            return
        self._approvals.add(request.id)
        self.approval_requested.emit(request)

    def _on_approval_done(self, request_id: str) -> None:
        self._approvals.discard(request_id)
        self.approval_done.emit(request_id)

    # -- MCP ---------------------------------------------------------------------------

    @property
    def mcp_running(self) -> bool:
        return self._service.running

    @property
    def mcp_url(self) -> str:
        return self._service.url

    def mcp_clients(self) -> list[str]:
        return self._service.clients()

    def start_mcp(self) -> None:
        self._change_mcp(self._service.start())

    def configure_mcp(self, *, enabled: bool, port: int) -> None:
        self.settings.mcp_enabled, self.settings.mcp_port = enabled, port
        self.save_settings()
        self._change_mcp(self._restart_mcp(enabled))

    async def _restart_mcp(self, enabled: bool) -> None:
        await self._service.stop()
        if enabled:
            await self._service.start()

    def _change_mcp(self, coro: Coroutine[Any, Any, None]) -> None:
        self.run(coro, on_ok=lambda _: self._mcp_result(""), on_error=self._mcp_result)

    def _mcp_result(self, error: str) -> None:
        self.mcp_error = error
        self.mcp_changed.emit()

    def fetch_token(self, on_ok: Callable[[str], object], *, rotate: bool = False) -> None:
        action = self._secrets.rotate_mcp_token if rotate else self._secrets.mcp_token
        self.run(asyncio.to_thread(action), on_ok=on_ok)

    # -- settings, profiles, logs ------------------------------------------------------

    def save_settings(self) -> None:
        try:
            self._store.save(self.settings)
        except HongTermError as exc:
            self.failed.emit(exc.message)

    def update_settings(self, **values: object) -> None:
        for name, value in values.items():
            setattr(self.settings, name, value)
        self.save_settings()
        self.settings_changed.emit()

    def find_profile(self, name: str) -> dict[str, Any] | None:
        return next((p for p in self.settings.profiles if p.get("name") == name), None)

    def save_profile(self, profile: dict[str, Any]) -> None:
        others = [p for p in self.settings.profiles if p.get("name") != profile["name"]]
        self.settings.profiles = sorted([*others, profile], key=lambda p: str(p.get("name")).lower())
        self.save_settings()

    def delete_profile(self, name: str) -> None:
        self.settings.profiles = [p for p in self.settings.profiles if p.get("name") != name]
        self.save_settings()
        self.store_secrets(name, "", "")

    def store_secrets(self, profile: str, password: str | None, passphrase: str | None) -> None:
        """Keep the secrets of an SSH profile in the credential store.

        An empty value deletes the stored one; None leaves it as it is.
        """

        def store() -> None:
            for name, value in zip(secret_names(profile), (password, passphrase), strict=True):
                if value is not None:
                    self._secrets.set(name, value)

        self.run(asyncio.to_thread(store))

    def list_ports(
        self, on_ok: Callable[[list[tuple[str, str]]], object], context: QObject
    ) -> None:
        self.run(asyncio.to_thread(self._list_ports), on_ok=on_ok, context=context)

    def log_info(self, session_id: str) -> dict[str, Any]:
        return self._logs.info(session_id)

    def start_log(self, session: Session) -> None:
        self.run(
            asyncio.to_thread(self._logs.start, session),
            on_ok=lambda _: self.log_changed.emit(session.id),
        )

    def stop_log(self, session: Session) -> None:
        self._logs.stop(session.id)
        self.log_changed.emit(session.id)


def secret_names(profile: str) -> tuple[str, str]:
    return f"ssh:{profile}:password", f"ssh:{profile}:passphrase"
