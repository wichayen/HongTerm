"""Shared data types. Every other module depends on this one; it depends on nothing."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Source(StrEnum):
    HUMAN = "HUMAN"
    AI = "AI"
    DEVICE = "DEVICE"
    SYSTEM = "SYSTEM"


class Direction(StrEnum):
    TX = "TX"
    RX = "RX"
    EVENT = "EVENT"


class SessionState(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DISCONNECTING = "DISCONNECTING"
    CONNECTION_LOST = "CONNECTION_LOST"


class AiMode(StrEnum):
    """What AI may do in one session. Reading is always allowed."""

    READ_ONLY = "READ_ONLY"
    ASK = "ASK"
    AUTO = "AUTO"


class AiState(StrEnum):
    DISCONNECTED = "DISCONNECTED"  # no MCP request seen recently
    IDLE = "IDLE"
    APPROVAL = "APPROVAL"  # waiting for the human to allow an action
    SENDING = "SENDING"
    WAITING = "WAITING"  # waiting for the device
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class EchoSpan:
    """data[start:end] of an RX event is the device echoing input from `source`."""

    start: int
    end: int
    source: Source


@dataclass(frozen=True, slots=True)
class Event:
    seq: int  # per session, starts at 1, no gaps when published
    timestamp: float  # time.time()
    session_id: str
    source: Source
    direction: Direction
    data: bytes = b""  # raw TX/RX bytes; empty for EVENT and for sensitive TX
    message: str = ""  # human-readable text for EVENT and for sensitive TX
    spans: tuple[EchoSpan, ...] = ()  # RX only
    sensitive: bool = False  # TX typed at a password prompt; `data` was removed
    error: bool = False  # EVENT describing a failure


@dataclass(frozen=True, slots=True)
class ReadResult:
    events: tuple[Event, ...]
    next_seq: int  # pass back as the cursor to continue
    dropped: int  # events lost to the bounded buffer before events[0]


@dataclass(slots=True)
class SerialConfig:
    port: str  # "COM3", or any pyserial URL such as "socket://127.0.0.1:7000"
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"  # N E O M S
    stopbits: float = 1
    flow: str = "none"  # none | rtscts | xonxoff


@dataclass(slots=True)
class SshConfig:
    host: str
    username: str
    port: int = 22
    key_path: str = ""
    # Never logged, never saved in the settings file, never returned over MCP.
    password: str = field(default="", repr=False)
    passphrase: str = field(default="", repr=False)


@dataclass(slots=True)
class TelnetConfig:
    host: str
    port: int = 23


@dataclass(slots=True)
class DemoConfig:
    """In-process simulated Linux board."""

    require_login: bool = False


ConnectionConfig = SerialConfig | SshConfig | TelnetConfig | DemoConfig


def endpoint_key(config: ConnectionConfig) -> str:
    """Identity of the physical endpoint, used to refuse duplicate serial connections."""
    match config:
        case SerialConfig():
            port = config.port
            if port.startswith("\\\\.\\"):
                port = port[4:]
            return f"serial:{port.upper()}"
        case SshConfig():
            return f"ssh:{config.username}@{config.host.lower()}:{config.port}"
        case TelnetConfig():
            return f"telnet:{config.host.lower()}:{config.port}"
        case DemoConfig():
            return "demo"


def describe(config: ConnectionConfig) -> str:
    """Short label without secrets."""
    match config:
        case SerialConfig():
            return f"{config.port} {config.baudrate}"
        case SshConfig():
            return f"{config.username}@{config.host}:{config.port}"
        case TelnetConfig():
            return f"telnet {config.host}:{config.port}"
        case DemoConfig():
            return "Demo board"


class HongTermError(Exception):
    """Expected failure. `code` is stable and is returned to AI clients."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Codes: NOT_FOUND, NOT_CONNECTED, ALREADY_OPEN, CONNECT_FAILED, READ_ONLY, DENIED,
# APPROVAL_TIMEOUT, HUMAN_BUSY, AI_STOPPED, AI_BUSY, WRITE_FAILED, INVALID_ARGUMENT,
# HOST_KEY_REJECTED, INTERNAL
