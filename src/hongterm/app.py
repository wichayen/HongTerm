"""Application entry point and the one place where all parts are put together."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# QtWebEngine must be loaded before the QApplication is created.
from PySide6.QtWebEngineCore import QWebEngineProfile
from PySide6.QtWidgets import QApplication

from hongterm.connections.base import HostKeyPrompt
from hongterm.connections.factory import ConnectionFactory, list_serial_ports, make_factory
from hongterm.core.manager import SessionManager
from hongterm.core.models import AiMode, DemoConfig
from hongterm.core.runtime import CoreRuntime
from hongterm.mcp_server.service import McpService
from hongterm.storage.secrets import SecretStore
from hongterm.storage.session_log import LogController
from hongterm.storage.settings import SettingsStore, app_dir
from hongterm.ui.controller import Controller, HostKeyBroker, PortLister
from hongterm.ui.main_window import MainWindow
from hongterm.ui.terminal_view import create_profile
from hongterm.ui.version import app_version

_LOG_BYTES = 1_000_000


@dataclass
class HongTermApp:
    """The running parts. `shutdown` may be called more than once."""

    runtime: CoreRuntime
    manager: SessionManager
    service: McpService
    controller: Controller
    window: MainWindow
    profile: QWebEngineProfile

    def shutdown(self) -> None:
        self.controller.shutdown()


def build_app(
    *,
    home: Path | None = None,
    secrets: SecretStore | None = None,
    make_connections: Callable[[HostKeyPrompt, Path], ConnectionFactory] = make_factory,
    list_ports: PortLister = list_serial_ports,
) -> HongTermApp:
    """Create and start everything except the event loop. Needs a QApplication."""
    home = home or app_dir()
    store = SettingsStore(home / "settings.json")
    settings = store.load()
    secrets = secrets or SecretStore()
    logs = LogController(settings)
    host_keys = HostKeyBroker()
    manager = SessionManager(
        make_connections(host_keys.ask, home / "known_hosts"),
        max_events=settings.max_events,
        default_ai_mode=AiMode(settings.default_ai_mode),
    )
    service = McpService(manager, settings, secrets, logs)
    runtime = CoreRuntime()
    controller = Controller(
        runtime=runtime,
        manager=manager,
        service=service,
        settings=settings,
        store=store,
        secrets=secrets,
        logs=logs,
        list_ports=list_ports,
        host_keys=host_keys,
    )
    profile = create_profile(QApplication.instance())
    window = MainWindow(controller, profile)
    app = HongTermApp(runtime, manager, service, controller, window, profile)
    window.closing.connect(app.shutdown)
    runtime.start()
    controller.start()
    return app


def _parse_arguments(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="hongterm", description="Terminal shared with an AI agent")
    parser.add_argument("--demo", action="store_true", help="open the simulated board at start")
    parser.add_argument("--version", action="version", version=f"HongTerm {app_version()}")
    return parser.parse_args(arguments)


def _set_up_logging(home: Path) -> None:
    """Diagnostics of the program itself; there is no console when started by a shortcut."""
    try:
        home.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            home / "hongterm.log", maxBytes=_LOG_BYTES, backupCount=1, encoding="utf-8"
        )
    except OSError:
        handler = logging.NullHandler()
    logging.basicConfig(
        level=logging.WARNING,
        handlers=[handler],
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("hongterm").setLevel(logging.INFO)
    sys.excepthook = _report_exception


def _report_exception(*error: Any) -> None:
    logging.critical("Unhandled exception", exc_info=error)
    sys.__excepthook__(*error)


def main(arguments: list[str] | None = None) -> int:
    options = _parse_arguments(sys.argv[1:] if arguments is None else arguments)
    qt_app = QApplication(sys.argv[:1])
    qt_app.setApplicationName("HongTerm")
    _set_up_logging(app_dir())
    app = build_app()
    try:
        app.window.show()
        if options.demo:
            app.window.open_config(DemoConfig())
        return qt_app.exec()
    finally:
        app.shutdown()


if __name__ == "__main__":
    sys.exit(main())
