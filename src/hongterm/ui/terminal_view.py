"""The terminal emulator: xterm.js in a locked-down web page."""

from __future__ import annotations

import base64
import json
import logging
import re
from bisect import insort
from functools import cache
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QCursor, QGuiApplication
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineSettings,
    QWebEngineUrlRequestInfo,
    QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QMenu, QMessageBox, QWidget

from hongterm.core.event_stream import EventStream
from hongterm.core.models import ReadResult
from hongterm.storage.session_log import escape_text
from hongterm.ui.render import TerminalRenderer

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
PAGE_URL = QUrl.fromLocalFile(str(WEB_DIR / "terminal.html"))
MAX_IN_FLIGHT = 256 * 1024  # bytes handed to xterm.js and not yet processed by it
_READ_LIMIT = 256
_PREVIEW_CHARS = 2000
_PASTE_BOX = "paste"
# An ESC in pasted text could end bracketed paste early and run what follows.
_UNSAFE_IN_PASTE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def clean_paste(text: str) -> str:
    return _UNSAFE_IN_PASTE.sub("", text.replace("\r\n", "\n"))


def needs_paste_confirmation(text: str) -> bool:
    return "\n" in text or "\r" in text


class _LocalOnly(QWebEngineUrlRequestInterceptor):
    """Blocks everything except the files of the terminal page."""

    def interceptRequest(self, info: QWebEngineUrlRequestInfo) -> None:
        url = info.requestUrl()
        allowed = url.isLocalFile() and Path(url.toLocalFile()).is_relative_to(WEB_DIR)
        info.block(not allowed)


class _TerminalPage(QWebEnginePage):
    def acceptNavigationRequest(
        self, url: QUrl | str, _type: QWebEnginePage.NavigationType, _is_main: bool
    ) -> bool:
        return QUrl(url) == PAGE_URL

    def javaScriptConsoleMessage(
        self, level: QWebEnginePage.JavaScriptConsoleMessageLevel, message: str, line: int, source: str
    ) -> None:
        logger.warning("Terminal page %s:%d: %s", QUrl(source).fileName(), line, message)


@cache
def _channel_script() -> str:
    file = QFile(":/qtwebchannel/qwebchannel.js")
    if not file.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("qwebchannel.js is missing from the Qt installation")
    return bytes(file.readAll().data()).decode()


def create_profile(parent: QObject) -> QWebEngineProfile:
    """An off-the-record profile without network access. It must outlive every terminal."""
    profile = QWebEngineProfile(parent)
    profile.setUrlRequestInterceptor(_LocalOnly(profile))
    script = QWebEngineScript()
    script.setName("qwebchannel")
    script.setSourceCode(_channel_script())
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    profile.scripts().insert(script)
    settings = profile.settings()
    for attribute in (
        QWebEngineSettings.WebAttribute.LocalStorageEnabled,
        QWebEngineSettings.WebAttribute.PluginsEnabled,
        QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows,
        QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard,
        QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
    ):
        settings.setAttribute(attribute, False)
    return profile


class _Bridge(QObject):
    """The object seen by the page. Bytes travel as base64."""

    # Python -> page
    write = Signal(str, int)
    command = Signal(str, str)
    configure = Signal(str)
    # page -> Python
    page_ready = Signal(int, int)
    page_written = Signal(int)
    page_input = Signal(bytes)
    page_reply = Signal(bytes)  # xterm.js answers a query of the device
    page_resized = Signal(int, int)
    page_copied = Signal(str)
    page_paste = Signal()
    page_menu = Signal(bool)
    page_searched = Signal(bool)

    @Slot(int, int)
    def ready(self, cols: int, rows: int) -> None:
        self.page_ready.emit(cols, rows)

    @Slot(int)
    def written(self, size: int) -> None:
        self.page_written.emit(size)

    @Slot(str)
    def input(self, data: str) -> None:
        self.page_input.emit(base64.b64decode(data))

    @Slot(str)
    def reply(self, data: str) -> None:
        self.page_reply.emit(base64.b64decode(data))

    @Slot(int, int)
    def resized(self, cols: int, rows: int) -> None:
        self.page_resized.emit(cols, rows)

    @Slot(str)
    def copyText(self, text: str) -> None:
        self.page_copied.emit(text)

    @Slot()
    def requestPaste(self) -> None:
        self.page_paste.emit()

    @Slot(bool)
    def openMenu(self, has_selection: bool) -> None:
        self.page_menu.emit(has_selection)

    @Slot(bool)
    def searched(self, found: bool) -> None:
        self.page_searched.emit(found)


class TerminalView(QWebEngineView):
    """Shows one event stream and reports what the user types."""

    typed = Signal(bytes)
    replied = Signal(bytes)  # an automatic answer, not typed by anyone
    resized = Signal(int, int)
    searched = Signal(bool)

    def __init__(
        self, profile: QWebEngineProfile, stream: EventStream, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._profile = profile
        self._stream = stream
        self._renderer = TerminalRenderer()
        self._cursor = 0
        self._handed = self._processed = 0  # bytes given to the page, and done by it
        self._replay_end = 0  # history up to here was shown before: its queries are answered
        self._replay_bytes = 0  # how much of _handed is such history
        self._resets: list[int] = []  # positions in the stream where the terminal is reset
        self._next_reset = 0
        self._ready = False
        self._link_ended = False
        self._options: dict[str, object] = {}
        self._rx_newline, self._local_echo = "AS_IS", False
        self._bridge = _Bridge(self)
        self._connect_bridge()
        self.setAcceptDrops(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self._open_page()

    def _open_page(self) -> None:
        page = _TerminalPage(self._profile, self)
        page.setBackgroundColor(Qt.GlobalColor.black)
        channel = QWebChannel(page)
        channel.registerObject("bridge", self._bridge)
        page.setWebChannel(channel)
        page.renderProcessTerminated.connect(self._on_page_crashed)
        self.setPage(page)  # deletes the previous one
        self.load(PAGE_URL)

    def _connect_bridge(self) -> None:
        bridge = self._bridge
        bridge.page_ready.connect(self._on_ready)
        bridge.page_written.connect(self._on_written)
        bridge.page_input.connect(self.typed)
        bridge.page_reply.connect(self._on_reply)
        bridge.page_resized.connect(self.resized)
        bridge.page_copied.connect(self._on_copied)
        bridge.page_paste.connect(self.request_paste)
        bridge.page_menu.connect(self._show_menu)
        bridge.page_searched.connect(self.searched)

    @property
    def is_ready(self) -> bool:
        return self._ready

    @property
    def in_flight(self) -> int:
        return self._handed - self._processed

    def set_options(
        self,
        *,
        font_family: str,
        font_size: int,
        scrollback: int,
        rx_newline: str = "AS_IS",
        local_echo: bool = False,
        backspace_sends: str = "DEL",
    ) -> None:
        self._rx_newline, self._local_echo = rx_newline, local_echo
        self._configure_renderer()
        self._options = {
            "fontFamily": f"{json.dumps(font_family)}, monospace",
            "fontSize": round(font_size * 96 / 72),  # points to CSS pixels
            "scrollback": scrollback,
            "backspaceSends": backspace_sends,
        }
        self._send_options()

    def _configure_renderer(self) -> None:
        self._renderer.newline = self._rx_newline
        self._renderer.local_echo = self._local_echo

    def set_link_up(self, up: bool) -> None:
        self._link_ended = not up

    def reset_terminal(self, position: int | None = None) -> None:
        """Leave the modes a program set (alternate screen, character set, mouse) after the event
        `position`, by default now. The scrollback stays."""
        insort(self._resets, max(position or 0, self._cursor))

    def poll(self) -> None:
        """Pass new events to the page, but no more than it can keep up with."""
        while self._ready and self.in_flight < MAX_IN_FLIGHT:
            self._apply_resets()
            result = self._stream.read(self._cursor, self._read_limit())
            if result.events or result.dropped:
                self._show(result)
                continue
            if self._link_ended:  # nothing more will complete a half-received sequence
                self._link_ended = False
                self._write(self._renderer.abort_sequence())
            return

    def _apply_resets(self) -> None:
        while self._next_reset < len(self._resets) and self._resets[self._next_reset] <= self._cursor:
            self._next_reset += 1
            self._write(self._renderer.reset())

    def _read_limit(self) -> int:
        """Do not read past a position where something changes."""
        stops = [*self._resets[self._next_reset : self._next_reset + 1], self._replay_end]
        return min([_READ_LIMIT, *(stop - self._cursor for stop in stops if stop > self._cursor)])

    def _show(self, result: ReadResult) -> None:
        replayed = self._cursor < self._replay_end
        self._cursor = result.next_seq
        output = bytearray()
        if result.dropped:
            output += self._renderer.abort_sequence()
            output += self._renderer.notice(f"{result.dropped} events lost", error=True)
        for event in result.events:
            output += self._renderer.render(event)
            if self.in_flight + len(output) >= MAX_IN_FLIGHT:
                self._cursor = event.seq
                break
        self._write(output)
        if replayed:
            self._replay_bytes = self._handed

    def _write(self, data: bytes | bytearray) -> None:
        if data:
            self._handed += len(data)
            self._bridge.write.emit(base64.b64encode(data).decode("ascii"), len(data))

    def _send_options(self) -> None:
        if self._ready and self._options:
            self._bridge.configure.emit(json.dumps(self._options))

    def _command(self, name: str, argument: str = "") -> None:
        if self._ready:
            self._bridge.command.emit(name, argument)

    def copy(self) -> None:
        self._command("copy")

    def select_all(self) -> None:
        self._command("selectAll")

    def clear(self) -> None:
        self._command("clear")

    def find(self, text: str, *, backwards: bool = False) -> None:
        if text:
            self._command("findPrevious" if backwards else "findNext", text)

    def end_search(self) -> None:
        self._command("endSearch")

    def focus_terminal(self) -> None:
        self.setFocus()
        self._command("focus")

    @Slot()
    def request_paste(self) -> None:
        text = clean_paste(QGuiApplication.clipboard().text())
        if not text:
            return
        if needs_paste_confirmation(text):
            self._confirm_paste(text)
        else:
            self._command("paste", text)

    def _confirm_paste(self, text: str) -> None:
        if any(box.isVisible() for box in self.findChildren(QMessageBox, _PASTE_BOX)):
            return
        lines = text.count("\n") + (not text.endswith("\n"))
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "Paste",
            f"Paste {lines} line(s) into the terminal?\nEach line break acts as Enter.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        box.setObjectName(_PASTE_BOX)
        box.setTextFormat(Qt.TextFormat.PlainText)
        shown = "\n".join(escape_text(line) for line in text[:_PREVIEW_CHARS].split("\n"))
        box.setDetailedText(shown + ("\n[...]" if len(text) > _PREVIEW_CHARS else ""))
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        yes = QMessageBox.StandardButton.Yes.value
        box.finished.connect(lambda answer: answer == yes and self._command("paste", text))
        box.setWindowModality(Qt.WindowModality.NonModal)  # Stop AI must stay usable
        box.show()

    @Slot(int, int)
    def _on_ready(self, cols: int, rows: int) -> None:
        # Also reached when the page was reloaded: show the retained history again.
        self._renderer = TerminalRenderer()
        self._configure_renderer()
        self._replay_end = max(self._replay_end, self._cursor)
        self._cursor = self._next_reset = 0
        self._handed = self._processed = self._replay_bytes = 0
        self._ready = True
        self._send_options()
        self._command("focus")  # inside the page only; the window's focus does not move
        self.resized.emit(cols, rows)
        self.poll()

    @Slot(int)
    def _on_written(self, size: int) -> None:
        self._processed = min(self._handed, self._processed + size)

    @Slot(bytes)
    def _on_reply(self, data: bytes) -> None:
        if self._processed >= self._replay_bytes:
            self.replied.emit(data)

    @Slot(str)
    def _on_copied(self, text: str) -> None:
        if text:
            QGuiApplication.clipboard().setText(text)

    @Slot(bool)
    def _show_menu(self, has_selection: bool) -> None:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.addAction("Copy", self.copy).setEnabled(has_selection)
        menu.addAction("Paste", self.request_paste)
        menu.addSeparator()
        menu.addAction("Select all", self.select_all)
        menu.addAction("Clear", self.clear)
        menu.popup(QCursor.pos())

    @Slot(QWebEnginePage.RenderProcessTerminationStatus, int)
    def _on_page_crashed(
        self, status: QWebEnginePage.RenderProcessTerminationStatus, _code: int
    ) -> None:
        self._ready = False
        if status is not QWebEnginePage.RenderProcessTerminationStatus.NormalTerminationStatus:
            logger.error("The terminal page stopped (%s); opening a new one", status.name)
            # The page of a dead process cannot be reused: it loads without qwebchannel.js.
            QTimer.singleShot(0, self, self._open_page)
