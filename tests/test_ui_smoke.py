"""The real window, core and terminal page, with simulated connections and temporary storage."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-sandbox --log-level=3")

import asyncio
import json
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QPushButton, QWidget

from hongterm.app import HongTermApp, build_app
from hongterm.connections.base import Connection, HostKeyPrompt, OnClosed, OnData
from hongterm.connections.factory import ConnectionFactory
from hongterm.core.models import (
    AiMode,
    ConnectionConfig,
    DemoConfig,
    Direction,
    HongTermError,
    SerialConfig,
    SessionState,
    Source,
    SshConfig,
    TelnetConfig,
)
from hongterm.storage.secrets import SecretStore
from hongterm.ui import auto_reconnect
from hongterm.ui.connect_dialog import ConnectDialog, ConnectRequest, SerialSettingsDialog
from hongterm.ui.host_key_dialog import HostKeyDialog
from hongterm.ui.main_window import SessionTab
from hongterm.ui.mcp_panel import client_configuration
from hongterm.ui.settings_dialog import SettingsDialog
from hongterm.ui.terminal_view import (
    MAX_IN_FLIGHT,
    PAGE_URL,
    clean_paste,
    needs_paste_confirmation,
)


class EchoBoard(Connection):
    """Echoes what it receives. Hosts named "refused" fail to open."""

    opened: list[EchoBoard] = []
    hang_on_close = False

    def __init__(self, config: ConnectionConfig, on_data: OnData, on_closed: OnClosed) -> None:
        super().__init__(on_data, on_closed)
        self.config = config
        self.written = b""
        self.sizes: list[tuple[int, int]] = []

    async def open(self) -> None:
        if getattr(self.config, "host", "") == "refused":
            raise HongTermError("CONNECT_FAILED", "Connection refused")
        EchoBoard.opened.append(self)
        self._on_data(b"# ")

    async def write(self, data: bytes) -> None:
        self.written += data
        self._on_data(data.replace(b"\r", b"\r\n# "))

    async def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))

    async def reconfigure(self, config: SerialConfig) -> None:
        self.config = config

    async def close(self) -> None:
        if EchoBoard.hang_on_close:
            await asyncio.Event().wait()

    def receive(self, data: bytes) -> None:
        self._on_data(data)

    def lose(self) -> None:
        self._on_closed(OSError("cable pulled"))


def make_echo_boards(_prompt: HostKeyPrompt, _known_hosts: Path) -> ConnectionFactory:
    return EchoBoard


@pytest.fixture(scope="module")
def qt_app() -> Iterator[QApplication]:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def app(qt_app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[HongTermApp]:
    monkeypatch.setenv("HONGTERM_HOME", str(tmp_path))
    monkeypatch.setattr(EchoBoard, "opened", [])
    monkeypatch.setattr(EchoBoard, "hang_on_close", False)
    (tmp_path / "settings.json").write_text('{"mcp_enabled": false}', encoding="utf-8")
    app = build_app(
        home=tmp_path,
        secrets=SecretStore.with_backend(None),
        make_connections=make_echo_boards,
        list_ports=lambda: [("COM97", "Fake adapter"), ("COM98", "Other adapter")],
    )
    app.window.show()
    yield app
    app.window.close()
    app.window.deleteLater()
    pump(1)
    # Clipboard data made by Python must not outlive the QApplication: the process would crash.
    QGuiApplication.clipboard().clear()


def pump(milliseconds: int) -> None:
    """Run the event loop. Unlike waiting with QTest, this lets the core thread have the GIL."""
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()


def wait(condition: Callable[[], object], timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        pump(5)


def open_session(app: HongTermApp, config: ConnectionConfig | None = None) -> tuple[SessionTab, EchoBoard]:
    before = app.window.tabs.count()
    app.window.open_config(config or DemoConfig())
    wait(lambda: app.window.tabs.count() > before)
    wait(lambda: app.window.current and app.window.current.terminal.is_ready)
    tab = app.window.current
    assert tab is not None
    wait(lambda: tab.session.state is SessionState.CONNECTED)
    wait(lambda: evaluate(tab, "document.activeElement.className") == "xterm-helper-textarea")
    return tab, EchoBoard.opened[-1]


def evaluate(tab: SessionTab, script: str) -> Any:
    results: list[Any] = []
    tab.terminal.page().runJavaScript(script, 0, results.append)
    wait(lambda: results)
    return results[0]


def screen(tab: SessionTab) -> str:
    return evaluate(tab, "document.querySelector('.xterm-rows').innerText").replace("\xa0", " ")


def boxes(app: HongTermApp) -> list[QMessageBox]:
    return [box for box in app.window.findChildren(QMessageBox) if box.isVisible()]


def in_core(app: HongTermApp, function: Callable[..., object], *args: object) -> None:
    app.runtime.call(function, *args)


# -- terminal --------------------------------------------------------------------------


def test_typing_reaches_the_device_and_the_echo_is_green(app: HongTermApp) -> None:
    tab, board = open_session(app)
    target = tab.terminal.focusProxy()
    QTest.keyClicks(target, "ls")
    wait(lambda: board.written == b"ls")
    assert tab.session.human_line_pending
    wait(app.window.pending_button.isVisible)
    QTest.keyClick(target, Qt.Key.Key_Return)
    wait(lambda: board.written == b"ls\r")
    wait(lambda: "\n# ls" in screen(tab))
    assert "ls" in evaluate(tab, "document.querySelector('.xterm-fg-10')?.innerText")
    wait(lambda: not app.window.pending_button.isVisible())


def test_keys_of_the_shell_are_not_taken_by_the_window(app: HongTermApp) -> None:
    tab, board = open_session(app)
    target = tab.terminal.focusProxy()
    QTest.keyClick(target, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(target, Qt.Key.Key_F, Qt.KeyboardModifier.AltModifier)
    QTest.keyClick(target, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
    wait(lambda: board.written == b"\x03\x1bf\x17")


def test_size_is_reported_and_follows_the_window(app: HongTermApp) -> None:
    _, board = open_session(app)
    app.window.resize(1300, 700)
    wait(lambda: board.sizes and board.sizes[-1][0] > 120)
    app.window.resize(800, 700)
    wait(lambda: board.sizes[-1][0] < 100)


def test_enter_setting_is_applied(app: HongTermApp) -> None:
    tab, board = open_session(app)
    app.controller.update_settings(enter_sends="CRLF")
    app.window.compose_box.editor.setPlainText("a\nb")
    app.window.compose_box.submit()
    wait(lambda: board.written == b"a\r\nb\r\n")
    assert tab.session.state is SessionState.CONNECTED


def test_output_burst_is_shown_completely_with_bounded_backlog(app: HongTermApp) -> None:
    tab, board = open_session(app)
    line = b"0123456789" * 7 + b"\r\n"
    chunk = line * 50
    for _ in range(400):
        in_core(app, board.receive, chunk)
    in_core(app, board.receive, b"END-OF-BURST")
    highest = 0

    def finished() -> bool:
        nonlocal highest
        highest = max(highest, tab.terminal.in_flight)
        return tab.terminal.in_flight == 0 and "END-OF-BURST" in screen(tab)

    wait(finished)
    assert 0 < highest < MAX_IN_FLIGHT + len(chunk) + 100


def test_multi_line_paste_needs_confirmation(app: HongTermApp) -> None:
    tab, board = open_session(app)
    QGuiApplication.clipboard().setText("one\ntwo")
    target = tab.terminal.focusProxy()
    shortcut = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    QTest.keyClick(target, Qt.Key.Key_V, shortcut)
    wait(lambda: boxes(app))
    boxes(app)[0].button(QMessageBox.StandardButton.No).click()
    wait(lambda: not boxes(app))
    assert board.written == b""
    tab.terminal.request_paste()
    boxes(app)[0].button(QMessageBox.StandardButton.Yes).click()
    wait(lambda: board.written == b"one\rtwo")


def test_browser_paste_event_uses_the_same_path(app: HongTermApp) -> None:
    tab, board = open_session(app)
    QGuiApplication.clipboard().setText("rm\nx")
    evaluate(
        tab,
        "document.querySelector('.xterm-helper-textarea').dispatchEvent("
        "new ClipboardEvent('paste', {bubbles: true, cancelable: true}))",
    )
    wait(lambda: boxes(app))
    assert board.written == b""


def test_paste_text_is_cleaned() -> None:
    assert clean_paste("a\x1b[201~b\r\nc\td\x03") == "a[201~b\nc\td"
    assert needs_paste_confirmation("ls\n")
    assert not needs_paste_confirmation("ls")


def test_copy_and_search(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"needle in the output")
    wait(lambda: "needle" in screen(tab))
    app.window.find_action.trigger()
    app.window.search_bar.text.setText("needle")
    QTest.keyClick(app.window.search_bar.text, Qt.Key.Key_Return)
    QGuiApplication.clipboard().clear()

    def copied() -> bool:
        app.window.copy_action.trigger()
        pump(20)
        return QGuiApplication.clipboard().text() == "needle"

    wait(copied)
    app.window.search_bar.text.setText("absent")
    QTest.keyClick(app.window.search_bar.text, Qt.Key.Key_Return)
    wait(lambda: app.window.search_bar.result.text() == "Not found")


def test_page_cannot_navigate_or_load_from_the_network(app: HongTermApp) -> None:
    tab, _ = open_session(app)
    evaluate(tab, "location.href = 'http://127.0.0.1:9/'; 1")
    evaluate(tab, "window.failedLoad = false; const i = new Image();"
                  " i.onerror = () => { window.failedLoad = true; };"
                  " i.src = 'http://127.0.0.1:9/x.png'; 1")  # fmt: skip
    wait(lambda: evaluate(tab, "window.failedLoad"))
    assert tab.terminal.url().fileName() == "terminal.html"
    assert "#" in screen(tab)


def test_right_click_opens_the_menu(app: HongTermApp) -> None:
    tab, _ = open_session(app)
    QTest.mouseClick(tab.terminal.focusProxy(), Qt.MouseButton.RightButton, pos=QPoint(50, 50))
    wait(QApplication.activePopupWidget)
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, QMenu)
    enabled = {action.text(): action.isEnabled() for action in menu.actions() if action.text()}
    assert enabled == {"Copy": False, "Paste": True, "Select all": True, "Clear": True}
    menu.close()


def test_crashed_page_comes_back_with_its_history(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"before the crash")
    wait(lambda: "before the crash" in screen(tab))
    os.kill(tab.terminal.page().renderProcessPid(), signal.SIGTERM)  # the real thing
    wait(lambda: not tab.terminal.is_ready)
    wait(lambda: tab.terminal.is_ready)
    wait(lambda: "before the crash" in screen(tab))
    wait(lambda: evaluate(tab, "document.activeElement.className") == "xterm-helper-textarea")
    QTest.keyClicks(tab.terminal.focusProxy(), "x")
    wait(lambda: board.written == b"x")


def sent(tab: SessionTab, source: Source) -> bytes:
    events = tab.session.stream.read(0, 10_000).events
    return b"".join(e.data for e in events if e.direction is Direction.TX and e.source is source)


def test_answers_to_device_queries_are_not_human_input(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"\r\n\x1b[c\x1b[6n")
    wait(lambda: re.fullmatch(rb"\x1b\[\?1;2c\x1b\[\d+;1R", board.written))
    wait(lambda: sent(tab, Source.SYSTEM) == board.written)
    QTest.keyClicks(tab.terminal.focusProxy(), "x")
    wait(lambda: sent(tab, Source.HUMAN) == b"x")


def test_reloaded_page_does_not_answer_old_queries_again(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"\x1b[6nold")
    wait(lambda: board.written.endswith(b";3R"))
    before = board.written
    evaluate(tab, "window.oldPage = true")
    tab.terminal.load(PAGE_URL)
    wait(lambda: not evaluate(tab, "window.oldPage") and "old" in screen(tab))
    in_core(app, board.receive, b"\r\nnew\x1b[6n")
    wait(lambda: "new" in screen(tab) and tab.terminal.in_flight == 0)
    wait(lambda: board.written.endswith(b";4R"))
    assert re.fullmatch(rb"\x1b\[\d+;4R", board.written.removeprefix(before))


@pytest.mark.parametrize("final", list("bLMST@PXIZ"))
def test_huge_repeat_count_does_not_stop_the_terminal(app: HongTermApp, final: str) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, f"A\x1b[2147483647{final}\r\nstill alive".encode())
    wait(lambda: "still alive" in screen(tab), timeout=3)
    assert tab.terminal.in_flight == 0


@pytest.mark.parametrize("final", list("bLMST@PXIZ"))
def test_many_large_repeat_counts_do_not_slow_the_terminal(app: HongTermApp, final: str) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, f"A\x1b[10000{final}".encode() * 400 + b"\r\nstill alive")
    wait(lambda: "still alive" in screen(tab), timeout=3)


def test_large_line_count_acts_on_the_whole_screen(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"\r\nold text\x1b[H\x1b[9999Mnew text")
    wait(lambda: "new text" in screen(tab))
    assert "old text" not in screen(tab)


def test_thai_typed_key_by_key_keeps_its_marks(app: HongTermApp) -> None:
    tab, board = open_session(app)
    word = "\u0e01\u0e34\u0e19\u0e49\u0e33"
    for char in word:
        app.controller.send(tab.session, char.encode())
    wait(lambda: word in screen(tab))
    in_core(app, board.receive, b"\x1b[6n")
    wait(lambda: board.written.endswith(b"R"))
    assert board.written.endswith(b";6R")  # the prompt and three cells


def test_reset_leaves_full_screen_mode_and_keeps_the_history(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"history\r\n\x1b[?1049h\x1b(0\x1b[?1000h")
    wait(lambda: evaluate(tab, "document.querySelector('.xterm').className").count("mouse"))
    app.window.reset_action.trigger()
    in_core(app, board.receive, b"after")
    wait(lambda: "after" in screen(tab))
    assert "history" in screen(tab)
    assert "mouse" not in evaluate(tab, "document.querySelector('.xterm').className")
    app.window.reset_action.trigger()  # nothing to leave: the cursor must not move
    in_core(app, board.receive, b"wards")
    wait(lambda: "afterwards" in screen(tab))


def test_reconnect_resets_the_terminal(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"history\r\n\x1b[?1049h\x1b(0")
    in_core(app, board.lose)
    wait(lambda: tab.session.state is SessionState.CONNECTION_LOST)
    app.window.reconnect_action.trigger()
    wait(lambda: len(EchoBoard.opened) == 2 and tab.session.state is SessionState.CONNECTED)
    in_core(app, EchoBoard.opened[-1].receive, b"boot log")
    wait(lambda: "boot log" in screen(tab) and "history" in screen(tab))


def test_newline_backspace_and_local_echo_options(app: HongTermApp) -> None:
    tab, board = open_session(app)
    QTest.keyClick(tab.terminal.focusProxy(), Qt.Key.Key_Backspace)
    wait(lambda: board.written == b"\x7f")
    app.controller.update_settings(
        rx_newline="LF_TO_CRLF", local_echo=True, backspace_sends="BS"
    )
    in_core(app, board.receive, b"one\ntwo\n")
    wait(lambda: "one\ntwo\n" in screen(tab))
    QTest.keyClick(tab.terminal.focusProxy(), Qt.Key.Key_Backspace)
    wait(lambda: board.written == b"\x7f\b")
    app.controller.send(tab.session, b"q")
    wait(lambda: "qq" in screen(tab))  # this board echoes as well


# -- sessions --------------------------------------------------------------------------


def test_failed_connection_leaves_no_tab_and_reports_the_reason(app: HongTermApp) -> None:
    app.window.open_config(SshConfig("refused", "root"))
    wait(lambda: boxes(app))
    assert boxes(app)[0].text() == "Connection refused"
    assert app.window.tabs.count() == 0


def test_lost_connection_is_shown_and_can_be_reopened(app: HongTermApp) -> None:
    tab, board = open_session(app)
    in_core(app, board.receive, b"\x1b]0;unfinished")
    in_core(app, board.lose)
    wait(lambda: tab.session.state is SessionState.CONNECTION_LOST)
    wait(lambda: "cable pulled" in screen(tab))
    wait(lambda: "Connection lost" in app.window.connection_label.text())
    app.window.reconnect_action.trigger()
    wait(lambda: len(EchoBoard.opened) == 2 and tab.session.state is SessionState.CONNECTED)


def test_session_closed_by_ai_keeps_its_scrollback(app: HongTermApp) -> None:
    tab, _ = open_session(app)
    wait(lambda: tab.was_connected)
    app.runtime.submit(app.manager.close(tab.session.id)).result(5)
    wait(lambda: tab.removed)
    assert app.window.tabs.count() == 1
    assert not app.window.reconnect_action.isEnabled()
    app.window.close_action.trigger()
    assert app.window.tabs.count() == 0


def test_session_opened_by_ai_does_not_take_the_keyboard(app: HongTermApp) -> None:
    tab, board = open_session(app)
    target = QApplication.focusWidget()
    QTest.keyClicks(target, "re")
    app.runtime.submit(app.manager.open(TelnetConfig("other"), source=Source.AI)).result(5)
    wait(lambda: app.window.tabs.count() == 2)
    assert app.window.current is tab
    assert "AI" in app.window.tabs.tabText(1) and "AI" not in app.window.tabs.tabText(0)
    other = next(t for t in app.window._tabs.values() if t is not tab)
    wait(lambda: other.terminal.is_ready)
    assert QApplication.focusWidget() is target
    QTest.keyClicks(QApplication.focusWidget(), "boot")
    wait(lambda: board.written == b"reboot")
    assert EchoBoard.opened[-1].written == b""


@pytest.fixture
def fast_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto_reconnect, "RETRY_SECONDS", 0.02)
    monkeypatch.setattr(auto_reconnect, "MAX_RETRY_SECONDS", 0.05)


def lose(app: HongTermApp, tab: SessionTab, board: EchoBoard) -> None:
    in_core(app, board.lose)
    wait(lambda: tab.session.state is SessionState.CONNECTION_LOST)


def test_lost_serial_port_is_reopened_when_it_is_back(app: HongTermApp, fast_retry: None) -> None:
    app.controller.update_settings(auto_reconnect=True)
    tab, board = open_session(app, SerialConfig("COM97"))
    app.controller.set_ai_mode(tab.session, AiMode.AUTO)
    ports: list[tuple[str, str]] = []
    app.controller._list_ports = lambda: ports
    lose(app, tab, board)
    wait(lambda: "reconnecting" in app.window.connection_label.text())
    pump(100)
    assert len(EchoBoard.opened) == 1  # the port is not there
    ports.append(("com97", "Fake adapter"))
    wait(lambda: tab.session.state is SessionState.CONNECTED)
    assert tab.session.ai_mode is AiMode.ASK
    wait(lambda: "reconnecting" not in app.window.connection_label.text())


def test_failed_reconnect_is_repeated_until_the_user_disconnects(
    app: HongTermApp, fast_retry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.controller.update_settings(auto_reconnect=True)
    tab, board = open_session(app, SerialConfig("COM97"))
    attempts: list[float] = []

    async def refuse(_self: EchoBoard) -> None:
        attempts.append(time.monotonic())
        raise HongTermError("CONNECT_FAILED", "Access denied")

    monkeypatch.setattr(EchoBoard, "open", refuse)
    lose(app, tab, board)
    wait(lambda: len(attempts) >= 3)
    assert app.window.disconnect_action.isEnabled()
    app.window.disconnect_action.trigger()
    wait(lambda: not app.controller.is_reconnecting(tab.session.id))
    pump(50)
    count = len(attempts)
    pump(200)
    assert len(attempts) == count
    wait(lambda: not app.window.disconnect_action.isEnabled())


@pytest.fixture
def refused_retry(
    app: HongTermApp, fast_retry: None, monkeypatch: pytest.MonkeyPatch
) -> tuple[SessionTab, Callable[[], None]]:
    """A lost session that is being retried, and a function that makes the port usable again."""
    app.controller.update_settings(auto_reconnect=True)
    tab, board = open_session(app, SerialConfig("COM97"))
    attempts: list[int] = []
    working = EchoBoard.open

    async def refuse(_self: EchoBoard) -> None:
        attempts.append(1)
        raise HongTermError("CONNECT_FAILED", "Access denied")

    monkeypatch.setattr(EchoBoard, "open", refuse)
    lose(app, tab, board)
    wait(lambda: len(attempts) >= 2)
    return tab, lambda: monkeypatch.setattr(EchoBoard, "open", working)


def test_changed_serial_settings_do_not_end_the_retries(
    app: HongTermApp, refused_retry: tuple[SessionTab, Callable[[], None]]
) -> None:
    tab, repair = refused_retry
    wanted = SerialConfig("COM97", 9600)

    def changed() -> bool:  # refused while an attempt is running
        app.controller.update_serial(tab.session, wanted, lambda _: None)
        pump(10)
        return tab.session.config == wanted

    wait(changed)
    assert app.controller.is_reconnecting(tab.session.id)
    repair()
    wait(lambda: tab.session.state is SessionState.CONNECTED)
    assert EchoBoard.opened[-1].config == wanted


def test_disconnect_by_ai_ends_the_retries(
    app: HongTermApp, refused_retry: tuple[SessionTab, Callable[[], None]]
) -> None:
    tab, repair = refused_retry
    app.runtime.submit(tab.session.disconnect()).result(5)  # what the MCP tool calls
    assert not app.controller.is_reconnecting(tab.session.id)
    repair()
    pump(200)
    assert tab.session.state is SessionState.DISCONNECTED
    wait(lambda: "reconnecting" not in app.window.connection_label.text())


@pytest.mark.parametrize(
    ("enabled", "config"), [(False, SerialConfig("COM97")), (True, DemoConfig())]
)
def test_no_automatic_reconnect_unless_enabled_and_serial(
    app: HongTermApp, fast_retry: None, enabled: bool, config: ConnectionConfig
) -> None:
    app.controller.update_settings(auto_reconnect=enabled)
    tab, board = open_session(app, config)
    lose(app, tab, board)
    pump(150)
    assert len(EchoBoard.opened) == 1


def test_serial_settings_change_in_the_same_tab(app: HongTermApp) -> None:
    tab, board = open_session(app, SerialConfig("COM97"))
    app.window.serial_action.trigger()
    dialog = app.window.findChildren(SerialSettingsDialog)[0]
    dialog.form.baudrate.setCurrentText("9600")
    dialog.accept()
    wait(lambda: board.config == SerialConfig("COM97", 9600))
    wait(lambda: app.window.tabs.tabText(0) == "COM97 9600")
    assert app.window.tabs.count() == 1 and tab.session.state is SessionState.CONNECTED


def test_opening_an_open_port_shows_its_tab(app: HongTermApp) -> None:
    serial, _ = open_session(app, SerialConfig("COM97"))
    open_session(app)
    app.window.open_config(SerialConfig("com97", 9600))
    assert app.window.current is serial
    assert "Serial settings" in boxes(app)[0].text()


def test_closing_a_tab_closes_the_session(app: HongTermApp) -> None:
    open_session(app)
    app.window.close_action.trigger()
    wait(lambda: not app.manager.sessions())
    assert app.window.tabs.count() == 0


def test_log_can_be_started_and_stopped(app: HongTermApp, tmp_path: Path) -> None:
    tab, _ = open_session(app)
    app.window.log_action.trigger()
    wait(lambda: app.window.log_action.text() == "Stop log")
    assert Path(app.controller.log_info(tab.session.id)["path"]).is_relative_to(tmp_path)
    app.window.log_action.trigger()
    assert app.window.log_action.text() == "Start log"


def test_log_button_follows_a_log_of_the_ai(app: HongTermApp) -> None:
    tab, _ = open_session(app)
    logs, button = app.controller._logs, app.window.log_action
    logs.start(tab.session, Source.AI)
    wait(lambda: button.text() == "Stop log")
    logs.stop(tab.session.id, Source.AI)
    wait(lambda: button.text() == "Start log")
    # A click on "Start log" never stops a log the AI started a moment ago; the user takes it over.
    logs.start(tab.session, Source.AI)
    button.trigger()
    wait(lambda: app.controller.log_info(tab.session.id)["started_by"] == Source.HUMAN)
    assert app.controller.log_info(tab.session.id)["active"]


def test_automatic_log_contains_the_first_bytes(app: HongTermApp) -> None:
    app.controller.update_settings(auto_log=True)
    tab, _ = open_session(app)
    path = Path(app.controller.log_info(tab.session.id)["path"])
    app.window.close()
    assert re.search(r"DEVICE \| RX .*\| # ", path.read_text(encoding="utf-8"))


# -- AI --------------------------------------------------------------------------------


def ask_ai(app: HongTermApp, tab: SessionTab, data: bytes) -> Any:
    future = app.runtime.submit(tab.session.send_ai(data, summary="send_command"))
    wait(lambda: app.window.approval_bar.isVisible())
    return future


def test_approval_ignores_the_keyboard_and_needs_a_click(app: HongTermApp) -> None:
    tab, board = open_session(app)
    bar = app.window.approval_bar
    future = ask_ai(app, tab, b"id\r")
    assert bar.detail.toPlainText() == "id\\r"
    QTest.mouseClick(bar.allow_button, Qt.MouseButton.LeftButton)  # not armed yet
    assert bar.isVisible()
    wait(bar.allow_button.isEnabled)
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Space, Qt.Key.Key_Tab, Qt.Key.Key_Return):
        QTest.keyClick(tab.terminal.focusProxy(), key)
    wait(lambda: board.written == b"\r \t\r")
    assert not future.done()
    QTest.mouseClick(bar.allow_button, Qt.MouseButton.LeftButton)
    wait(future.done)
    assert board.written.endswith(b"id\r")
    wait(lambda: evaluate(tab, "document.querySelector('.xterm-fg-12')?.innerText") == "id")
    assert not bar.isVisible()


def test_approval_does_not_take_the_keyboard_from_a_dialog(app: HongTermApp) -> None:
    tab, board = open_session(app)
    app.window.open_connect_dialog()
    dialog = app.window.findChildren(ConnectDialog)[0]
    dialog.tabs.setCurrentWidget(dialog.ssh)
    dialog.activateWindow()
    dialog.ssh.password.setFocus()
    wait(lambda: QApplication.focusWidget() is dialog.ssh.password)

    def type_keys(text: str) -> None:
        for key in text:  # to the window in front, as the system does
            QTest.keyClick(QGuiApplication.focusWindow(), key)
            pump(5)

    type_keys("Secr")
    ask_ai(app, tab, b"ls\r")
    pump(100)
    type_keys("et99")
    assert dialog.ssh.password.text() == "Secret99"
    pump(50)
    assert board.written == b"" and sent(tab, Source.HUMAN) == b""
    dialog.reject()


def test_stop_ai_cancels_everything_until_resumed(app: HongTermApp) -> None:
    tab, board = open_session(app)
    waiting = ask_ai(app, tab, b"reboot\r")
    without_session = app.runtime.submit(app.manager.request_approval(None, "Connect", "COM97"))
    wait(lambda: app.window.approval_bar.counter.text() == "1 of 2")
    app.window.stop_button.click()
    wait(lambda: waiting.done() and without_session.done())
    assert waiting.exception().code == "AI_STOPPED"
    assert without_session.exception().code == "DENIED"
    wait(lambda: not app.window.approval_bar.isVisible())

    later, _ = open_session(app)
    assert later.session is not tab.session
    assert later.session.ai_stop_event.is_set()
    late = app.runtime.submit(app.manager.request_approval(None, "Connect", "COM97"))
    wait(late.done)
    assert late.exception().code == "DENIED"

    app.window.stop_button.click()
    assert app.window.stop_button.text() == "Stop AI"
    wait(lambda: not tab.session.ai_stop_event.is_set())
    wait(lambda: not later.session.ai_stop_event.is_set())
    assert board.written == b""


def test_allow_needs_the_whole_command_in_view(app: HongTermApp) -> None:
    tab, board = open_session(app)
    bar = app.window.approval_bar
    future = ask_ai(app, tab, b"ls " + b"a " * 1900 + b"; rm -rf /data\r")
    wait(bar.deny_button.isEnabled)
    assert not bar.allow_button.isEnabled()
    assert "3819 characters" in bar.length.text() and "Scroll" in bar.length.text()
    QTest.mouseClick(bar.allow_button, Qt.MouseButton.LeftButton)
    assert not future.done()
    scroll = bar.detail.verticalScrollBar()
    scroll.setValue(scroll.maximum())
    assert bar.allow_button.isEnabled()
    app.window.resize(400, 700)  # the end is out of view again
    wait(lambda: not bar.allow_button.isEnabled())
    scroll.setValue(scroll.maximum())
    QTest.mouseClick(bar.allow_button, Qt.MouseButton.LeftButton)
    wait(future.done)
    assert board.written.endswith(b"rm -rf /data\r")


def test_cut_approval_title_is_marked_and_does_not_widen_the_window(app: HongTermApp) -> None:
    summary = "run_command: " + "x" * 300
    app.runtime.submit(app.manager.request_approval(None, summary, "detail"))
    bar = app.window.approval_bar
    wait(bar.isVisible)
    assert bar.title.text().endswith("...")
    assert bar.minimumSizeHint().width() < 800


def test_ai_mode_ignores_the_wheel_and_later_typing(app: HongTermApp) -> None:
    tab, board = open_session(app)
    box = app.window.ai_mode_box
    for delta in (-120, 120):
        position = QPointF(5, 5)
        event = QWheelEvent(
            position, box.mapToGlobal(position), QPoint(), QPoint(0, delta),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )  # fmt: skip
        QApplication.sendEvent(box, event)
        assert box.currentData() == "ASK"
    QTest.mouseClick(box, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    wait(box.view().isVisible)
    QTest.keyClick(box.view(), Qt.Key.Key_Up)
    QTest.keyClick(box.view(), Qt.Key.Key_Return)
    wait(lambda: tab.session.ai_mode is AiMode.READ_ONLY)
    wait(lambda: not box.view().isVisible())
    app.window.activateWindow()  # the offscreen platform does not do it when a popup closes
    wait(lambda: evaluate(tab, "document.hasFocus()"))
    QTest.keyClicks(QApplication.focusWidget(), "au")
    wait(lambda: board.written == b"au")
    assert tab.session.ai_mode is AiMode.READ_ONLY


@pytest.mark.parametrize("kind", ["settings", "connect", "error"])
def test_stop_ai_works_while_a_dialog_is_open(app: HongTermApp, kind: str) -> None:
    tab, _ = open_session(app)
    if kind == "error":
        app.window.show_error("Something failed")
        dialog: QWidget = boxes(app)[0]
    else:
        action = app.window.settings_action if kind == "settings" else app.window.new_action
        action.trigger()
        action.trigger()
        shown = app.window.findChildren(SettingsDialog if kind == "settings" else ConnectDialog)
        assert len(shown) == 1
        dialog = shown[0]
    wait(dialog.isActiveWindow)
    shortcut = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    QTest.keyClick(dialog, Qt.Key.Key_S, shortcut)
    assert app.controller.ai_stopped
    window = app.window.windowHandle()  # as the system delivers clicks: modal dialogs block them
    button = app.window.stop_button
    point = button.mapTo(app.window, button.rect().center())
    QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=point)
    assert not app.controller.ai_stopped
    dialog.close()


def test_ai_mode_selector_changes_only_the_current_session(app: HongTermApp) -> None:
    first, _ = open_session(app)
    second, _ = open_session(app)
    box = app.window.ai_mode_box
    box.setCurrentIndex(box.findData("AUTO"))
    box.activated.emit(box.currentIndex())
    wait(lambda: second.session.ai_mode is AiMode.AUTO)
    assert first.session.ai_mode is AiMode.ASK
    app.window.tabs.setCurrentIndex(0)
    assert box.currentData() == "ASK"


def test_mcp_panel_starts_the_server_and_never_shows_the_token(app: HongTermApp) -> None:
    app.controller.settings.mcp_port = 0  # any free port
    app.controller.start_mcp()
    wait(lambda: app.controller.mcp_running and "Running" in app.window.mcp_panel.status.text())
    assert app.window.mcp_label.text() == "MCP: on"
    app.window.mcp_panel._copy_token()
    token = app.controller._secrets.mcp_token()
    wait(lambda: QGuiApplication.clipboard().text() == token)
    config = app.window.mcp_panel.config.toPlainText()
    assert token not in config
    assert json.loads(config)["mcpServers"]["hongterm"]["url"] == app.controller.mcp_url
    app.window.mcp_panel.rotate()
    wait(lambda: QGuiApplication.clipboard().text() not in (token, ""))
    app.controller.configure_mcp(enabled=False, port=8765)
    wait(lambda: app.window.mcp_panel.status.text() == "Stopped")


def test_client_names_are_shown_as_plain_text(app: HongTermApp) -> None:
    panel = app.window.mcp_panel
    app.controller.mcp_clients = lambda: ["<b>x</b>"]
    panel.refresh()
    assert panel.clients.text() == "<b>x</b>"
    for label in (panel.clients, panel.status, panel.note):
        assert label.textFormat() is Qt.TextFormat.PlainText


def test_copied_token_does_not_stay_on_the_clipboard(app: HongTermApp) -> None:
    app.window.mcp_panel._copy_token()
    wait(lambda: QGuiApplication.clipboard().text())
    app.window.close()
    assert QGuiApplication.clipboard().text() == ""


def test_closing_keeps_a_clipboard_that_is_not_ours(app: HongTermApp) -> None:
    app.window.mcp_panel._copy_token()
    wait(lambda: QGuiApplication.clipboard().text())
    QGuiApplication.clipboard().setText("mine")
    app.window.close()
    assert QGuiApplication.clipboard().text() == "mine"


def test_client_configuration_refers_to_the_environment() -> None:
    server = json.loads(client_configuration("http://127.0.0.1:1/mcp"))["mcpServers"]["hongterm"]
    assert server["headers"] == {"Authorization": "Bearer ${HONGTERM_MCP_TOKEN}"}


# -- dialogs ---------------------------------------------------------------------------


def ask_host_key(app: HongTermApp, *, changed: bool) -> tuple[Any, HostKeyDialog]:
    broker = app.controller.host_keys
    future = app.runtime.submit(broker.ask("board", 22, "ssh-ed25519", "SHA256:abc", changed))
    wait(lambda: app.window.findChildren(HostKeyDialog))
    return future, app.window.findChildren(HostKeyDialog)[0]


def test_changed_host_key_needs_an_explicit_confirmation(app: HongTermApp) -> None:
    future, dialog = ask_host_key(app, changed=True)
    assert "CHANGED" in dialog.message.text()
    assert dialog.reject_button.isDefault()
    assert not dialog.accept_button.isEnabled()
    dialog.confirm.setChecked(True)
    dialog.accept_button.click()
    assert future.result(5) is True


@pytest.mark.parametrize("changed", [False, True])
def test_keys_meant_for_the_terminal_do_not_answer_the_host_key_dialog(
    app: HongTermApp, changed: bool
) -> None:
    open_session(app)
    future, dialog = ask_host_key(app, changed=changed)
    wait(dialog.isActiveWindow)
    for key in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_A, Qt.Key.Key_Space):
        QTest.keyClick(QApplication.focusWidget(), key)
    pump(20)
    assert not future.done() and not dialog.confirm.isChecked()
    wait(lambda: not dialog._arm_timer.isActive())
    for key in (Qt.Key.Key_Tab, Qt.Key.Key_Tab, Qt.Key.Key_Space):
        QTest.keyClick(QApplication.focusWidget(), key)
    assert not future.done()  # the keyboard cannot reach the button that accepts
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert future.result(5) is False


def test_dismissing_the_host_key_dialog_rejects_the_key(app: HongTermApp) -> None:
    future, dialog = ask_host_key(app, changed=False)
    assert not dialog.confirm.isVisible()
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert future.result(5) is False


def test_closing_right_after_a_host_key_answer(
    app: HongTermApp, capfd: pytest.CaptureFixture[str]
) -> None:
    future, dialog = ask_host_key(app, changed=False)
    dialog.reject()  # hidden now, but not deleted yet
    app.window.close()
    assert future.result(5) is False
    assert "Traceback" not in capfd.readouterr().err


def connect_dialog(app: HongTermApp) -> tuple[ConnectDialog, list[ConnectRequest]]:
    dialog = ConnectDialog(app.controller, app.window)
    requests: list[ConnectRequest] = []
    dialog.requested.connect(requests.append)
    dialog.open()
    wait(dialog.serial.refresh_button.isEnabled)
    return dialog, requests


def test_ports_are_listed_outside_the_gui_thread(app: HongTermApp) -> None:
    threads: list[int] = []

    def slow_list() -> list[tuple[str, str]]:
        threads.append(threading.get_ident())
        return [("COM99", "Late adapter")]

    app.controller._list_ports = slow_list
    dialog, _ = connect_dialog(app)
    assert dialog.serial.config() == SerialConfig("COM99")
    assert threading.get_ident() not in threads


def test_dialog_deleted_during_the_port_scan(app: HongTermApp) -> None:
    release = threading.Event()
    app.controller._list_ports = lambda: release.wait(5) and []
    dialog = ConnectDialog(app.controller, app.window)
    dialog.open()
    dialog.reject()
    pump(1)
    release.set()
    pump(50)
    assert not app.window.findChildren(ConnectDialog)


def test_serial_form_builds_the_configuration(app: HongTermApp) -> None:
    dialog, requests = connect_dialog(app)
    dialog.serial.port.setEditText("socket://127.0.0.1:7000")
    dialog.serial.baudrate.setCurrentText("fast")
    dialog.accept()
    assert "baud" in dialog.error.text() and not requests
    dialog.serial.baudrate.setCurrentText("57600")
    dialog.accept()
    assert requests == [
        ConnectRequest(SerialConfig("socket://127.0.0.1:7000", baudrate=57600), "", "")
    ]
    assert app.controller.settings.last_serial["baudrate"] == 57600


def type_into(widget: QWidget, text: str) -> None:
    widget.setFocus()  # completion works only in a focused field
    QTest.keyClick(widget, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(widget, text)
    QTest.keyClick(widget, Qt.Key.Key_Tab)


def test_typed_port_and_speed_are_not_completed(app: HongTermApp) -> None:
    dialog, requests = connect_dialog(app)
    type_into(dialog.serial.port, "COM9")
    type_into(dialog.serial.baudrate, "300")
    dialog.accept()
    assert requests[0].config == SerialConfig("COM9", 300)


def test_new_profile_name_does_not_become_an_existing_one(app: HongTermApp) -> None:
    dialog, _ = connect_dialog(app)
    dialog.serial.port.setEditText("COM1x")
    dialog.profile.setEditText("lab-2")
    assert dialog.save_profile()
    dialog.serial.port.setEditText("COM2x")
    type_into(dialog.profile, "lab")
    assert dialog.save_profile()
    ports = {p["name"]: p["port"] for p in app.controller.settings.profiles}
    assert ports == {"lab": "COM2x", "lab-2": "COM1x"}


def test_overwriting_another_profile_needs_a_second_save(app: HongTermApp) -> None:
    first, _ = connect_dialog(app)
    first.serial.port.setEditText("COM1x")
    first.profile.setEditText("lab")
    assert first.save_profile() and first.save_profile()  # its own profile
    first.close()
    second, _ = connect_dialog(app)
    second.serial.port.setEditText("COM2x")
    second.profile.setEditText("lab")
    assert not second.save_profile()
    assert "already exists" in second.error.text()
    assert app.controller.find_profile("lab")["port"] == "COM1x"
    assert second.save_profile()
    assert app.controller.find_profile("lab")["port"] == "COM2x"


@pytest.fixture
def stored_telnet(app: HongTermApp) -> ConnectDialog:
    stored = {"name": "lab-2", "type": "telnet", "host": "oldhost", "port": 23}
    app.controller.save_profile(stored)
    dialog, _ = connect_dialog(app)
    dialog.activateWindow()
    wait(dialog.isActiveWindow)
    return dialog


def test_typing_an_existing_profile_name_keeps_the_form(
    app: HongTermApp, stored_telnet: ConnectDialog
) -> None:
    dialog = stored_telnet
    dialog.tabs.setCurrentWidget(dialog.telnet)
    type_into(dialog.telnet.host, "newhost")
    type_into(dialog.profile, "lab-2")
    save = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Save")
    save.setFocus()
    QTest.mouseClick(save, Qt.MouseButton.LeftButton)
    assert dialog.telnet.host.text() == "newhost"
    assert "already exists" in dialog.error.text()
    assert app.controller.find_profile("lab-2")["host"] == "oldhost"
    QTest.mouseClick(save, Qt.MouseButton.LeftButton)
    assert app.controller.find_profile("lab-2")["host"] == "newhost"


@pytest.mark.parametrize("typed", ["", "lab-2"])
def test_choosing_a_profile_from_the_list_loads_it(
    app: HongTermApp, stored_telnet: ConnectDialog, typed: str
) -> None:
    dialog = stored_telnet
    dialog.profile.setFocus()
    QTest.keyClicks(dialog.profile, typed)
    dialog.profile.showPopup()
    view = dialog.profile.view()
    wait(view.isVisible)
    view.setCurrentIndex(dialog.profile.model().index(0, 0))
    QTest.keyClick(view, Qt.Key.Key_Return)
    wait(lambda: dialog.telnet.host.text() == "oldhost")
    assert dialog.tabs.currentWidget() is dialog.telnet


def fill_ssh(dialog: ConnectDialog, *, save: bool) -> None:
    dialog.tabs.setCurrentWidget(dialog.ssh)
    dialog.ssh.host.setText("board")
    dialog.ssh.username.setText("root")
    dialog.ssh.password.setText("hunter2")
    dialog.ssh.save_password.setChecked(save)
    dialog.profile.setEditText("lab")


@pytest.mark.parametrize("save", [True, False])
def test_password_is_stored_only_on_request(app: HongTermApp, tmp_path: Path, save: bool) -> None:
    dialog, _ = connect_dialog(app)
    fill_ssh(dialog, save=save)
    assert dialog.save_profile()
    secrets = app.controller._secrets
    if save:
        wait(lambda: secrets.get("ssh:lab:password") == "hunter2")
    else:
        pump(50)
        assert secrets.get("ssh:lab:password") is None
    saved = (tmp_path / "settings.json").read_text(encoding="utf-8")
    assert '"lab"' in saved and "hunter2" not in saved


def test_saved_password_is_used_only_for_its_server(app: HongTermApp) -> None:
    dialog, requests = connect_dialog(app)
    fill_ssh(dialog, save=True)
    dialog.accept()
    wait(lambda: app.controller._secrets.get("ssh:lab:password"))

    dialog, requests = connect_dialog(app)
    dialog.load_profile("lab")
    assert dialog.ssh.password.text() == ""
    dialog.ssh.save_password.setChecked(False)
    dialog.accept()
    assert (requests[0].name, requests[0].saved_profile) == ("lab", "lab")
    app.window._on_connect_requested(requests[0])
    wait(lambda: EchoBoard.opened)
    assert EchoBoard.opened[-1].config.password == "hunter2"

    dialog, requests = connect_dialog(app)
    dialog.load_profile("lab")
    dialog.ssh.host.setText("elsewhere")
    dialog.ssh.save_password.setChecked(False)
    dialog.accept()
    assert requests[0].saved_profile == ""


def test_saving_a_changed_server_forgets_the_old_password(app: HongTermApp) -> None:
    dialog, _ = connect_dialog(app)
    fill_ssh(dialog, save=True)
    dialog.save_profile()
    secrets = app.controller._secrets
    wait(lambda: secrets.get("ssh:lab:password"))
    dialog.load_profile("lab")
    dialog.ssh.host.setText("elsewhere")
    dialog.save_profile()
    wait(lambda: secrets.get("ssh:lab:password") is None)


def test_settings_dialog_round_trip(app: HongTermApp) -> None:
    dialog = SettingsDialog(app.controller.settings)
    dialog.font_size.setValue(15)
    dialog.enter_sends.setCurrentText("LF")
    dialog.backspace_sends.setCurrentIndex(1)
    dialog.rx_newline.setCurrentIndex(1)
    dialog.local_echo.setChecked(True)
    dialog.auto_reconnect.setChecked(True)
    app.controller.update_settings(**dialog.values())
    assert app.controller.settings.font_size == 15
    assert app.controller.settings.enter_sends == "LF"
    assert app.controller.settings.backspace_sends == "BS"
    assert app.controller.settings.rx_newline == "LF_TO_CRLF"
    assert app.controller.settings.local_echo and app.controller.settings.auto_reconnect


# -- closing ---------------------------------------------------------------------------


def test_closing_the_window_stops_the_core(app: HongTermApp) -> None:
    open_session(app)
    key, _ = ask_host_key(app, changed=False)
    started = time.monotonic()
    app.window.close()
    assert time.monotonic() - started < 3
    assert key.result(1) is False
    assert not app.manager.sessions()
    with pytest.raises(RuntimeError):
        app.runtime.call(print)


def test_shutdown_is_bounded_when_a_connection_hangs(app: HongTermApp) -> None:
    open_session(app)
    EchoBoard.hang_on_close = True
    started = time.monotonic()
    app.controller.shutdown(timeout=0.3)
    assert time.monotonic() - started < 3


DEMO_SCRIPT = """
import sys
from PySide6.QtCore import QTimer
from hongterm import app
from hongterm.storage.secrets import SecretStore

build = app.build_app

def build_and_close(**options):
    parts = build(secrets=SecretStore.with_backend(None), **options)
    timer = QTimer(parts.window, interval=20)

    def look():
        tab = parts.window.current
        if tab and tab.terminal.is_ready:
            script = "document.querySelector('.xterm-rows').innerText"
            tab.terminal.page().runJavaScript(script, 0, close_when_shown)

    def close_when_shown(text):
        if timer.isActive() and "petalinux@pynq-z2:~$" in text.replace("\xa0", " "):
            print("prompt is on the screen")
            timer.stop()
            parts.window.close()

    timer.timeout.connect(look)
    timer.start()
    return parts

app.build_app = build_and_close
sys.exit(app.main(["--demo"]))
"""


def test_demo_option_shows_the_board_and_closing_ends_the_program(tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text('{"mcp_enabled": false}', encoding="utf-8")
    source = str(Path(__file__).parents[1] / "src")
    result = subprocess.run(
        [sys.executable, "-c", DEMO_SCRIPT],
        env={**os.environ, "HONGTERM_HOME": str(tmp_path), "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "prompt is on the screen" in result.stdout
    assert "Traceback" not in result.stderr
