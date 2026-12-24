"""User settings, stored as JSON without any secret."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from hongterm.core.models import AiMode, HongTermError

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
_VERSION_KEY = "version"
_SECRET_WORDS = ("password", "passphrase", "secret", "token")
_REPLACE_ATTEMPTS = 5
_REPLACE_DELAY = 0.05


@dataclass
class Settings:
    mcp_enabled: bool = True
    mcp_port: int = 8765
    default_ai_mode: str = "ASK"
    font_family: str = "Consolas"
    font_size: int = 12
    scrollback: int = 10000
    max_events: int = 20000
    log_dir: str = ""  # empty = <app_dir>/logs
    auto_log: bool = False
    log_raw: bool = False
    monitor_visible: bool = True
    monitor_hex: bool = False
    enter_sends: str = "CR"  # CR | LF | CRLF
    backspace_sends: str = "DEL"  # DEL | BS
    rx_newline: str = "AS_IS"  # AS_IS | LF_TO_CRLF | CR_TO_CRLF
    local_echo: bool = False
    auto_reconnect: bool = False
    last_serial: dict[str, Any] = field(default_factory=dict)
    profiles: list[dict[str, Any]] = field(default_factory=list)  # never contain secrets


def app_dir() -> Path:
    """Per-user data directory. Not created here."""
    if home := os.environ.get("HONGTERM_HOME"):
        return Path(home)
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "HongTerm"


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_text(value: object) -> bool:
    return isinstance(value, str)


def _int_between(low: int, high: int) -> Callable[[object], bool]:
    # type() rather than isinstance(): bool is a subclass of int.
    return lambda value: type(value) is int and low <= value <= high


def _one_of(*allowed: str) -> Callable[[object], bool]:
    return lambda value: isinstance(value, str) and value in allowed


_VALIDATORS: dict[str, Callable[[object], bool]] = {
    "mcp_enabled": _is_bool,
    "mcp_port": _int_between(1, 65535),
    "default_ai_mode": _one_of(*(mode.value for mode in AiMode)),
    "font_family": lambda value: isinstance(value, str) and bool(value.strip()),
    "font_size": _int_between(6, 72),
    "scrollback": _int_between(0, 1_000_000),
    "max_events": _int_between(100, 1_000_000),
    "log_dir": _is_text,
    "auto_log": _is_bool,
    "log_raw": _is_bool,
    "monitor_visible": _is_bool,
    "monitor_hex": _is_bool,
    "enter_sends": _one_of("CR", "LF", "CRLF"),
    "backspace_sends": _one_of("DEL", "BS"),
    "rx_newline": _one_of("AS_IS", "LF_TO_CRLF", "CR_TO_CRLF"),
    "local_echo": _is_bool,
    "auto_reconnect": _is_bool,
    "last_serial": lambda value: isinstance(value, dict),
    "profiles": lambda value: isinstance(value, list),
}


def _without_secrets(value: Any) -> Any:
    """Copy of `value` without secret-looking entries. Flags such as `save_password: true` stay."""
    if isinstance(value, dict):
        return {
            key: _without_secrets(item)
            for key, item in value.items()
            if isinstance(item, bool) or not _names_secret(key)
        }
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    return value


def _names_secret(key: object) -> bool:
    return any(word in str(key).lower() for word in _SECRET_WORDS)


def _settings_from(raw: dict[str, Any]) -> Settings:
    """Keep every valid field; a bad value costs only that field, not the whole file."""
    settings = Settings()
    for name, is_valid in _VALIDATORS.items():
        if name not in raw:
            continue
        if is_valid(raw[name]):
            setattr(settings, name, raw[name])
        else:
            logger.warning("Setting %r has an invalid value; using the default", name)
    settings.last_serial = _without_secrets(settings.last_serial)
    settings.profiles = [_without_secrets(p) for p in settings.profiles if isinstance(p, dict)]
    return settings


_PEEK_ATTEMPTS = 5
_PEEK_DELAY = 0.05


class SettingsStore:
    """Loads and saves one settings file. Thread-safe."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else app_dir() / "settings.json"
        self._lock = threading.Lock()
        self._version = FORMAT_VERSION
        self._unknown: dict[str, Any] = {}  # written by a newer version; kept on save
        self._unread = False  # the file exists but could not be read; do not destroy it

    def load(self) -> Settings:
        """Never raises: an unusable file gives defaults."""
        with self._lock:
            self._version, self._unknown, self._unread = FORMAT_VERSION, {}, False
            try:
                content = self.path.read_bytes()
            except FileNotFoundError:
                return Settings()
            except OSError as exc:
                logger.warning("Cannot read %s (%s); using defaults", self.path, exc)
                self._unread = True
                return Settings()
            try:
                raw = json.loads(content.decode("utf-8-sig"))
                if not isinstance(raw, dict):
                    raise ValueError("top level is not an object")
            except (ValueError, RecursionError) as exc:
                logger.warning("%s is corrupt (%s); using defaults", self.path, type(exc).__name__)
                self._unread = not self._back_up()
                return Settings()
            self._remember_format(raw)
            return _settings_from(raw)

    def peek(self) -> Settings:
        """For another process: read only, and raise instead of guessing defaults."""
        for attempt in range(_PEEK_ATTEMPTS):
            if attempt:
                time.sleep(_PEEK_DELAY)
            try:
                raw = json.loads(self.path.read_bytes().decode("utf-8-sig"))
            except FileNotFoundError:
                return Settings()
            except (OSError, ValueError, RecursionError):
                continue  # Windows refuses for a moment while the file is being replaced
            if isinstance(raw, dict):
                return _settings_from(raw)
        raise HongTermError("INTERNAL", f"Cannot read the settings in {self.path}")

    def save(self, settings: Settings) -> None:
        """Replace the file atomically, or raise HongTermError and leave the old file intact."""
        with self._lock:
            data = {**self._unknown, **asdict(settings), _VERSION_KEY: self._version}
            try:
                text = json.dumps(_without_secrets(data), indent=2, ensure_ascii=False)
                content = text.encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise HongTermError(
                    "INVALID_ARGUMENT", f"Settings cannot be stored as JSON: {type(exc).__name__}"
                ) from exc
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self._unread and self.path.exists() and not self._back_up():
                    raise OSError("the existing file cannot be read or backed up")
                self._write_atomic(content)
            except OSError as exc:
                raise HongTermError("INTERNAL", f"Cannot save settings: {exc}") from exc
            self._unread = False

    def _remember_format(self, raw: dict[str, Any]) -> None:
        known = {item.name for item in fields(Settings)} | {_VERSION_KEY}
        self._unknown = {key: value for key, value in raw.items() if key not in known}
        version = raw.get(_VERSION_KEY)
        if type(version) is int and version > FORMAT_VERSION:
            logger.warning("%s was written by a newer version of HongTerm", self.path)
            self._version = version

    def _back_up(self) -> bool:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}-{time.time_ns() % 10**9:09d}")
        try:
            os.replace(self.path, target)
        except OSError as exc:
            logger.warning("Cannot back up %s: %s", self.path, exc)
            return False
        logger.warning("The unusable settings file was kept as %s", target)
        return True

    def _write_atomic(self, content: bytes) -> None:
        handle, temp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            _replace(temp_name, self.path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise


def _replace(source: str, target: Path) -> None:
    """os.replace, retried because Windows refuses while a virus scanner has the target open."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_DELAY)
