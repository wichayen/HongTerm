"""Secrets in the operating system's credential store, with an in-memory fallback.

Nothing here writes a secret to a file, a log or an error message.
"""

from __future__ import annotations

import logging
import secrets
import threading
from typing import Protocol

from hongterm.core.models import HongTermError

logger = logging.getLogger(__name__)

MCP_TOKEN = "mcp-token"
_SERVICE_PREFIX = "HongTerm/"
_TOKEN_BYTES = 32
# Third-party keyring backends may store plaintext files, so only these are accepted.
_TRUSTED_BACKENDS = frozenset(
    f"keyring.backends.{name}" for name in ("Windows", "macOS", "SecretService", "libsecret", "kwallet")
)


class KeyringLike(Protocol):
    """The part of `keyring.backend.KeyringBackend` used here."""

    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> None: ...


class _BackendError(Exception):
    pass


def _system_backend() -> KeyringLike | None:
    try:
        # Imported late: loading keyring scans the installed packages for plugins.
        from keyring.backend import get_all_keyring

        trusted = [ring for ring in get_all_keyring() if type(ring).__module__ in _TRUSTED_BACKENDS]
        return max(trusted, key=lambda ring: ring.priority, default=None)
    except Exception as exc:  # backends fail in platform-specific ways
        logger.warning("The system credential store is unavailable (%s)", type(exc).__name__)
        return None


class SecretStore:
    """Named secrets. Thread-safe. Calls may block briefly on the operating system.

    Names: "mcp-token", "ssh:<profile>:password", "ssh:<profile>:passphrase".
    """

    def __init__(self) -> None:
        self._setup(_system_backend())

    @classmethod
    def with_backend(cls, backend: KeyringLike | None) -> SecretStore:
        """Use the given backend; None keeps everything in memory (also meant for tests)."""
        store = cls.__new__(cls)
        store._setup(backend)
        return store

    def _setup(self, backend: KeyringLike | None) -> None:
        self._backend = backend
        self._memory: dict[str, str] = {}  # secrets the backend did not accept
        self._known_token = ""  # last MCP token read or written; used while the backend fails
        self._temporary_token = ""  # used while the backend fails and no token is known
        self._lock = threading.RLock()

    @property
    def persistent(self) -> bool:
        """False when at least one secret will be lost at exit."""
        with self._lock:
            return self._backend is not None and not self._memory and not self._temporary_token

    def get(self, name: str) -> str | None:
        with self._lock:
            try:
                return self._read(name)
            except _BackendError:
                return None

    def set(self, name: str, value: str) -> None:
        """Store a secret. An empty value deletes it."""
        if not value:
            self.delete(name)
            return
        with self._lock:
            # Deleting first is required: the Windows backend otherwise keeps a copy of the
            # previous secret, and a failed write would bring the old one back at next start.
            self._discard_stored(name)
            if self._write(name, value):
                self._memory.pop(name, None)
            else:
                self._memory[name] = value

    def delete(self, name: str) -> None:
        """Remove a secret; a missing one is fine. Raise when it is still stored afterwards."""
        with self._lock:
            self._memory.pop(name, None)
            if not self._discard_stored(name):
                raise HongTermError("INTERNAL", f"Cannot delete the stored secret {name!r}")

    def mcp_token(self) -> str:
        with self._lock:
            try:
                token = self._read(MCP_TOKEN)
            except _BackendError:
                # A token may exist but be unreadable right now. Do not overwrite it.
                if not self._known_token and not self._temporary_token:
                    self._temporary_token = secrets.token_urlsafe(_TOKEN_BYTES)
                return self._known_token or self._temporary_token
            if not token:
                return self.rotate_mcp_token()
            self._known_token, self._temporary_token = token, ""
            return token

    def rotate_mcp_token(self) -> str:
        with self._lock:
            token = secrets.token_urlsafe(_TOKEN_BYTES)
            self.set(MCP_TOKEN, token)
            self._known_token, self._temporary_token = token, ""
            return token

    # One service per secret: the Windows backend shuffles entries that share a service name.

    def _read(self, name: str) -> str | None:
        if name in self._memory:
            return self._memory[name]
        if self._backend is None:
            return None
        try:
            return self._backend.get_password(_SERVICE_PREFIX + name, name) or None
        except Exception as exc:
            self._warn("read", name, exc)
            raise _BackendError from None

    def _write(self, name: str, value: str) -> bool:
        if self._backend is None:
            return False
        try:
            self._backend.set_password(_SERVICE_PREFIX + name, name, value)
        except Exception as exc:
            self._warn("store", name, exc)
            return False
        return True

    def _discard_stored(self, name: str) -> bool:
        """Return whether the backend no longer holds the secret."""
        if self._backend is None:
            return True
        service = _SERVICE_PREFIX + name
        try:
            if self._backend.get_password(service, name) is None:
                return True
            self._backend.delete_password(service, name)
        except Exception as exc:
            self._warn("delete", name, exc)
            return False
        return True

    @staticmethod
    def _warn(action: str, name: str, exc: Exception) -> None:
        # Only the type: a backend message could quote the value.
        logger.warning("Credential store: cannot %s %r (%s)", action, name, type(exc).__name__)
