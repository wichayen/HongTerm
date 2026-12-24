"""Saved profiles: plain dicts in the settings file, never containing secrets."""

from __future__ import annotations

from typing import Any

from hongterm.core.models import ConnectionConfig, SerialConfig, SshConfig, TelnetConfig

_SERIAL_OPTIONS = ("baudrate", "bytesize", "parity", "stopbits", "flow")


def profile_from_config(
    name: str, config: ConnectionConfig, *, save_password: bool = False
) -> dict[str, Any]:
    """The inverse of `config_from_profile`; passwords are left out."""
    match config:
        case SerialConfig():
            options = {key: getattr(config, key) for key in _SERIAL_OPTIONS}
            return {"name": name, "type": "serial", "port": config.port, **options}
        case SshConfig():
            return {
                "name": name,
                "type": "ssh",
                "host": config.host,
                "port": config.port,
                "username": config.username,
                "key_path": config.key_path,
                "save_password": save_password,
            }
        case TelnetConfig():
            return {"name": name, "type": "telnet", "host": config.host, "port": config.port}
        case _:
            raise ValueError("The demo board cannot be saved as a profile")
