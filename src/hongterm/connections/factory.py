"""Creates the connection that matches a configuration."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import assert_never

from serial.tools import list_ports

from hongterm.connections.base import Connection, HostKeyPrompt, OnClosed, OnData
from hongterm.connections.demo_conn import DemoConnection
from hongterm.connections.serial_conn import SerialConnection
from hongterm.connections.ssh_conn import SshConnection
from hongterm.connections.telnet_conn import TelnetConnection
from hongterm.core.models import (
    ConnectionConfig,
    DemoConfig,
    SerialConfig,
    SshConfig,
    TelnetConfig,
)

ConnectionFactory = Callable[[ConnectionConfig, OnData, OnClosed], Connection]


def make_factory(
    host_key_prompt: HostKeyPrompt | None, known_hosts_path: Path
) -> ConnectionFactory:
    def create(config: ConnectionConfig, on_data: OnData, on_closed: OnClosed) -> Connection:
        match config:
            case SerialConfig():
                return SerialConnection(config, on_data, on_closed)
            case SshConfig():
                return SshConnection(
                    config,
                    on_data,
                    on_closed,
                    host_key_prompt=host_key_prompt,
                    known_hosts_path=known_hosts_path,
                )
            case TelnetConfig():
                return TelnetConnection(config, on_data, on_closed)
            case DemoConfig():
                return DemoConnection(config, on_data, on_closed)
            case _:
                assert_never(config)

    return create


def list_serial_ports() -> list[tuple[str, str]]:
    """(device, description) of every port. Blocking, but never opens a port."""
    ports = [(port.device, port.description or "") for port in list_ports.comports()]
    return sorted(ports, key=lambda item: (len(item[0]), item[0]))  # COM3 before COM10
