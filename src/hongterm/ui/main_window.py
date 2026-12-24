"""The main window: session tabs, monitor, MCP panel, approval bar and status bar."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QWheelEvent
from PySide6.QtWebEngineCore import QWebEngineProfile
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDockWidget,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from hongterm.core.manager import ApprovalRequest
from hongterm.core.models import (
    AiMode,
    AiState,
    ConnectionConfig,
    DemoConfig,
    SerialConfig,
    SessionState,
    Source,
    TelnetConfig,
    endpoint_key,
)
from hongterm.core.session import Session
from hongterm.ui.approval_bar import ApprovalBar
from hongterm.ui.compose_box import ComposeBox
from hongterm.ui.connect_dialog import ConnectDialog, ConnectRequest, SerialSettingsDialog
from hongterm.ui.controller import Controller, HostKeyRequest
from hongterm.ui.host_key_dialog import HostKeyDialog
from hongterm.ui.mcp_panel import McpPanel
from hongterm.ui.monitor_view import MonitorModel, MonitorView
from hongterm.ui.search_bar import SearchBar
from hongterm.ui.settings_dialog import AI_MODE_LABELS, SettingsDialog
from hongterm.ui.terminal_view import TerminalView
from hongterm.ui.version import app_version

TERMINAL_POLL_MS = 16
MONITOR_POLL_MS = 100
LOG_POLL_MS = 250
_MESSAGE_MS = 6000
_START_LOG, _STOP_LOG = "Start log", "Stop log"

_STATE_LABELS = {
    SessionState.DISCONNECTED: "Disconnected",
    SessionState.CONNECTING: "Connecting...",
    SessionState.CONNECTED: "Connected",
    SessionState.DISCONNECTING: "Disconnecting...",
    SessionState.CONNECTION_LOST: "Connection lost",
}
_AI_LABELS = {
    AiState.DISCONNECTED: "AI: not connected",
    AiState.IDLE: "AI: idle",
    AiState.APPROVAL: "AI: waiting for approval",
    AiState.SENDING: "AI: sending",
    AiState.WAITING: "AI: waiting for the device",
    AiState.ERROR: "AI: error",
}
_STOP_STYLE = (
    "QPushButton { background: #c62828; color: white; font-weight: bold; padding: 4px 14px; }"
)
_RESUME_STYLE = (
    "QPushButton { background: #2e7d32; color: white; font-weight: bold; padding: 4px 14px; }"
)


class _ModeBox(QComboBox):
    """Changes only by choosing from its list, never by a stray key or the mouse wheel."""

    def __init__(self) -> None:
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()


class SessionTab:
    """What the window keeps for one session."""

    def __init__(self, session: Session, terminal: TerminalView, monitor: MonitorModel) -> None:
        self.session = session
        self.terminal = terminal
        self.monitor = monitor
        self.was_connected = session.state is SessionState.CONNECTED
        self.removed = False  # the core no longer has it; only the scrollback is left

    @property
    def title(self) -> str:
        name = self.session.name
        if self.session.opened_by is Source.AI:
            name += " [opened by AI]"
        if self.session.state is SessionState.CONNECTED and not self.removed:
            return name
        return f"{name} ({_STATE_LABELS[self.session.state].lower()})"


class MainWindow(QMainWindow):
    closing = Signal()

    def __init__(self, controller: Controller, profile: QWebEngineProfile) -> None:
        super().__init__()
        self._controller = controller
        self._profile = profile
        self._tabs: dict[str, SessionTab] = {}
        self._host_key_dialogs: list[HostKeyDialog] = []
        self._closed = False
        self.setWindowTitle("HongTerm")
        self.resize(1000, 700)
        self._build_central()
        self._build_docks()
        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self._build_ai_controls()
        self._build_status_bar()
        self._connect_controller()
        self._terminal_timer = self._start_timer(TERMINAL_POLL_MS, self._poll_terminals)
        self._monitor_timer = self._start_timer(MONITOR_POLL_MS, self._poll_monitor)
        # The AI can start and stop a log too, and a log can end by itself.
        self._log_timer = self._start_timer(LOG_POLL_MS, lambda: self._refresh_log(self.current))
        self._refresh()

    # -- construction ------------------------------------------------------------------

    def _build_central(self) -> None:
        self.approval_bar = ApprovalBar()
        self.tabs = QTabWidget(documentMode=True, tabsClosable=True, movable=True)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.tabs.tabCloseRequested.connect(self._close_tab_at)
        self.search_bar = SearchBar()
        self.search_bar.find.connect(self._find)
        self.search_bar.closed.connect(self._end_search)
        self.compose_box = ComposeBox()
        self.compose_box.submitted.connect(self._send_composed)
        self.compose_box.hide()
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.approval_bar)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.search_bar)
        layout.addWidget(self.compose_box)
        self.setCentralWidget(central)

    def _build_docks(self) -> None:
        settings = self._controller.settings
        self.monitor = MonitorView()
        self.monitor.hex_box.setChecked(settings.monitor_hex)
        self.monitor.failed.connect(self.show_error)
        self.monitor_dock = self._dock(
            "Monitor", self.monitor, Qt.DockWidgetArea.BottomDockWidgetArea
        )
        self.monitor_dock.setVisible(settings.monitor_visible)
        self.mcp_panel = McpPanel(self._controller)
        self.mcp_dock = self._dock(
            "MCP server", self.mcp_panel, Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.mcp_dock.hide()

    def _dock(self, title: str, widget: QWidget, area: Qt.DockWidgetArea) -> QDockWidget:
        dock = QDockWidget(title, self)
        dock.setObjectName(title)
        dock.setWidget(widget)
        self.addDockWidget(area, dock)
        return dock

    def _action(self, text: str, slot: Callable[[], object], shortcut: str = "") -> QAction:
        action = QAction(text, self)
        action.triggered.connect(lambda: slot())
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        return action

    def _build_actions(self) -> None:
        # Only Ctrl+Shift shortcuts, and no menu mnemonics: Ctrl and Alt keys belong to the device.
        self.new_action = self._action("New connection...", self.open_connect_dialog, "Ctrl+Shift+N")
        self.demo_action = self._action("Open demo board", self.open_demo)
        self.disconnect_action = self._action("Disconnect", self._disconnect)
        self.reconnect_action = self._action("Reconnect", self._reconnect, "Ctrl+Shift+R")
        self.close_action = self._action("Close session", self._close_current, "Ctrl+Shift+W")
        self.log_action = self._action(_START_LOG, self._toggle_log)
        self.exit_action = self._action("Exit", self.close)
        # The terminal page handles these two keys itself; the text only shows them.
        self.copy_action = self._action("Copy\tCtrl+Shift+C", self._copy)
        self.paste_action = self._action("Paste\tCtrl+Shift+V", self._paste)
        self.select_all_action = self._action("Select all", self._select_all)
        self.find_action = self._action("Find...", self.search_bar.open_bar, "Ctrl+Shift+F")
        self.clear_action = self._action("Clear terminal", self._clear, "Ctrl+Shift+K")
        self.reset_action = self._action("Reset terminal", self._reset_terminal)
        self.reset_action.setToolTip("Leave full-screen mode and restore the character set")
        self.serial_action = self._action("Serial settings...", self.open_serial_settings)
        self.break_action = self._action("Send BREAK", self._send_break)
        self.reset_line_action = self._action("Input line is empty", self._reset_line)
        self.settings_action = self._action("Settings...", self.open_settings)
        self.stop_ai_action = self._action("Stop AI", self._controller.stop_ai, "Ctrl+Shift+S")
        # Also while a dialog has the focus.
        self.stop_ai_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self.resume_ai_action = self._action("Resume AI", self._controller.resume_ai)
        self.about_action = self._action("About HongTerm", self._show_about)
        self.compose_action = QAction("Compose box", self, checkable=True)
        self.compose_action.toggled.connect(self._show_compose)
        self._session_actions = (
            self.close_action, self.log_action, self.copy_action, self.paste_action,
            self.select_all_action, self.find_action, self.clear_action, self.reset_action,
        )  # fmt: skip

    def _build_menus(self) -> None:
        separator = None
        self._menu("File", (
            self.new_action, self.demo_action, separator,
            self.disconnect_action, self.reconnect_action, self.close_action, separator,
            self.log_action, separator, self.exit_action,
        ))  # fmt: skip
        self._menu("Edit", (
            self.copy_action, self.paste_action, self.select_all_action, separator,
            self.find_action, self.clear_action, self.reset_action,
        ))  # fmt: skip
        self._menu("View", (
            self.monitor_dock.toggleViewAction(), self.mcp_dock.toggleViewAction(),
            self.compose_action,
        ))  # fmt: skip
        self._menu("Control", (self.serial_action, self.break_action, self.reset_line_action))
        self._menu("AI", (self.stop_ai_action, self.resume_ai_action))
        self._menu("Setup", (self.settings_action,))
        self._menu("Help", (self.about_action,))

    def _menu(self, title: str, actions: tuple[QAction | None, ...]) -> QMenu:
        menu = self.menuBar().addMenu(title)
        for action in actions:
            if action is None:
                menu.addSeparator()
            else:
                menu.addAction(action)
        return menu

    def _build_toolbar(self) -> None:
        bar = QToolBar("Toolbar", self)
        bar.setObjectName("Toolbar")
        bar.setMovable(False)
        self.addToolBar(bar)
        for action in (
            self.new_action, self.disconnect_action, self.reconnect_action,
            self.log_action, self.clear_action, self.find_action,
        ):  # fmt: skip
            bar.addAction(action)

    def _build_ai_controls(self) -> None:
        self.ai_mode_box = _ModeBox()
        for mode, label in AI_MODE_LABELS.items():
            self.ai_mode_box.addItem(label, mode.value)
        self.ai_mode_box.activated.connect(self._change_ai_mode)
        self.stop_button = QPushButton()
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_button.clicked.connect(self._toggle_ai)
        controls = QWidget(self)  # setCornerWidget() alone does not keep it alive
        layout = QHBoxLayout(controls)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.addWidget(QLabel("AI in this session:"))
        layout.addWidget(self.ai_mode_box)
        layout.addWidget(self.stop_button)
        # Not in the toolbar, which hides buttons when the window is narrow.
        self.menuBar().setCornerWidget(controls)
        self._show_ai_stopped(self._controller.ai_stopped)

    def _build_status_bar(self) -> None:
        bar = self.statusBar()
        self.connection_label = QLabel()
        self.connection_label.setTextFormat(Qt.TextFormat.PlainText)
        self.pending_button = QPushButton("Unfinished input: AI waits. Click if the line is empty")
        self.pending_button.setFlat(True)
        self.pending_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pending_button.clicked.connect(self._reset_line)
        self.mcp_label = QLabel()
        self.ai_label = QLabel(_AI_LABELS[AiState.DISCONNECTED])
        self.ai_label.setTextFormat(Qt.TextFormat.PlainText)
        for widget in (self.connection_label, self.pending_button, self.mcp_label, self.ai_label):
            bar.addPermanentWidget(widget)

    def _connect_controller(self) -> None:
        controller = self._controller
        controller.session_added.connect(self._add_session)
        controller.session_removed.connect(self._on_session_removed)
        controller.session_changed.connect(self._on_session_changed)
        controller.link_starting.connect(self._on_link_starting)
        controller.approval_requested.connect(self._on_approval)
        controller.approval_done.connect(self.approval_bar.remove)
        self.approval_bar.answered.connect(controller.resolve_approval)
        controller.ai_activity.connect(self._show_ai_activity)
        controller.ai_stopped_changed.connect(self._show_ai_stopped)
        controller.mcp_changed.connect(self._show_mcp)
        controller.settings_changed.connect(self._apply_settings)
        controller.log_changed.connect(lambda _: self._refresh())
        controller.failed.connect(self.show_message)
        controller.host_keys.requested.connect(self._ask_host_key)
        controller.host_keys.finished.connect(self._dismiss_host_key)
        self._show_mcp()

    def _start_timer(self, interval: int, action: Callable[[], None]) -> QTimer:
        timer = QTimer(self, interval=interval)
        timer.timeout.connect(action)
        timer.start()
        return timer

    # -- sessions ----------------------------------------------------------------------

    @property
    def current(self) -> SessionTab | None:
        widget = self.tabs.currentWidget()
        return next((tab for tab in self._tabs.values() if tab.terminal is widget), None)

    def _add_session(self, session: Session) -> None:
        terminal = TerminalView(self._profile, session.stream)
        tab = SessionTab(session, terminal, MonitorModel(parent=self))
        terminal.typed.connect(partial(self._send, tab))
        terminal.replied.connect(partial(self._send_reply, tab))
        terminal.resized.connect(partial(self._resize_session, tab))
        terminal.searched.connect(self.search_bar.show_result)
        self._tabs[session.id] = tab
        self._apply_options(terminal)
        if session.opened_by is Source.AI:
            # The user may be typing in another session: nothing may move under their fingers.
            self.tabs.blockSignals(True)  # the first tab always becomes the current one
            self.tabs.addTab(terminal, tab.title)
            self.tabs.blockSignals(False)
            self.show_message(f"AI opened {session.name} in a new tab")
            self._refresh()
        else:
            self.tabs.setCurrentIndex(self.tabs.addTab(terminal, tab.title))
            terminal.focus_terminal()

    def _on_link_starting(self, session: Session, position: int) -> None:
        # A dead program may have left the terminal in full-screen mode.
        if position and (tab := self._tabs.get(session.id)):
            tab.terminal.reset_terminal(position)

    def _on_session_changed(self, session: Session) -> None:
        tab = self._tabs.get(session.id)
        if tab is None:
            return
        connected = session.state is SessionState.CONNECTED
        tab.was_connected |= connected
        tab.terminal.set_link_up(connected or session.state is SessionState.CONNECTING)
        self.tabs.setTabText(self.tabs.indexOf(tab.terminal), tab.title)
        self._refresh()

    def _on_session_removed(self, session_id: str) -> None:
        tab = self._tabs.get(session_id)
        if tab is None:
            return
        tab.removed = True
        if tab.was_connected:
            # Closed by an AI client: keep the scrollback until the user closes the tab.
            tab.terminal.set_link_up(False)
            self.tabs.setTabText(self.tabs.indexOf(tab.terminal), tab.title)
            self._refresh()
        else:
            self._drop_tab(tab)

    def _drop_tab(self, tab: SessionTab) -> None:
        if self._tabs.pop(tab.session.id, None) is None:
            return
        self.tabs.removeTab(self.tabs.indexOf(tab.terminal))
        tab.terminal.deleteLater()
        self._refresh()
        tab.monitor.deleteLater()

    def _close_tab_at(self, index: int) -> None:
        widget = self.tabs.widget(index)
        tab = next((tab for tab in self._tabs.values() if tab.terminal is widget), None)
        if tab is not None:
            self._drop_tab(tab)
            if not tab.removed:
                self._controller.close_session(tab.session.id)

    def _close_current(self) -> None:
        self._close_tab_at(self.tabs.currentIndex())

    def _on_tab_changed(self) -> None:
        self._refresh()
        if tab := self.current:
            tab.terminal.focus_terminal()

    def open_config(self, config: ConnectionConfig, name: str = "", saved_profile: str = "") -> None:
        if isinstance(config, SerialConfig) and (tab := self._tab_using(config)):
            self.tabs.setCurrentWidget(tab.terminal)
            self.show_error(
                f"{config.port} is already open in this tab. "
                'Use "Serial settings..." in the Control menu to change its settings.'
            )
            return
        self._controller.open_session(
            config, name, saved_profile=saved_profile, on_error=self.show_error
        )

    def _tab_using(self, config: SerialConfig) -> SessionTab | None:
        in_use = (SessionState.CONNECTING, SessionState.CONNECTED, SessionState.DISCONNECTING)
        for tab in self._tabs.values():
            session = tab.session
            if session.state in in_use and endpoint_key(session.config) == endpoint_key(config):
                return tab
        return None

    def open_demo(self) -> None:
        self.open_config(DemoConfig())

    def open_connect_dialog(self) -> None:
        if not self._raise_open(ConnectDialog):
            dialog = ConnectDialog(self._controller, self)
            dialog.requested.connect(self._on_connect_requested)
            dialog.show()

    def _raise_open(self, kind: type[QDialog]) -> bool:
        """Dialogs are not modal, so that Stop AI and approvals stay usable; show each once."""
        for dialog in self.findChildren(kind):
            if dialog.isVisible():
                dialog.raise_()
                dialog.activateWindow()
                return True
        return False

    def _on_connect_requested(self, request: ConnectRequest) -> None:
        self.open_config(request.config, request.name, request.saved_profile)

    # -- commands for the current session ----------------------------------------------

    def _send(self, tab: SessionTab, data: bytes) -> None:
        if tab.session.state is SessionState.CONNECTED and not tab.removed:
            self._controller.send(tab.session, data)

    def _send_reply(self, tab: SessionTab, data: bytes) -> None:
        if tab.session.state is SessionState.CONNECTED and not tab.removed:
            self._controller.send_reply(tab.session, data)

    def _resize_session(self, tab: SessionTab, cols: int, rows: int) -> None:
        if not tab.removed:
            self._controller.resize(tab.session, cols, rows)

    def _send_composed(self, text: str) -> None:
        if tab := self.current:
            self._send(tab, text.replace("\n", "\r").encode() + b"\r")

    def _with_session(self, action: Callable[[Session], object]) -> None:
        if (tab := self.current) and not tab.removed:
            action(tab.session)

    def _with_terminal(self, action: Callable[[TerminalView], object]) -> None:
        if tab := self.current:
            action(tab.terminal)

    def _disconnect(self) -> None:
        self._with_session(self._controller.disconnect_session)

    def _reconnect(self) -> None:
        self._with_session(self._controller.reconnect_session)

    def open_serial_settings(self) -> None:
        if not self._raise_open(SerialSettingsDialog):
            self._with_session(self._ask_serial_settings)

    def _ask_serial_settings(self, session: Session) -> None:
        if isinstance(session.config, SerialConfig):
            dialog = SerialSettingsDialog(session.config, self)
            dialog.requested.connect(
                lambda config: self._controller.update_serial(session, config, self.show_error)
            )
            dialog.show()

    def _send_break(self) -> None:
        self._with_session(self._controller.send_break)

    def _reset_line(self) -> None:
        self._with_session(self._controller.reset_human_line)

    def _toggle_log(self) -> None:
        self._with_session(self._toggle_session_log)

    def _toggle_session_log(self, session: Session) -> None:
        # What the button says counts, not a change the AI made a moment ago.
        if self.log_action.text() == _STOP_LOG:
            self._controller.stop_log(session)
        else:
            self._controller.start_log(session)

    def _copy(self) -> None:
        self._with_terminal(TerminalView.copy)

    def _paste(self) -> None:
        self._with_terminal(TerminalView.request_paste)

    def _select_all(self) -> None:
        self._with_terminal(TerminalView.select_all)

    def _clear(self) -> None:
        self._with_terminal(TerminalView.clear)

    def _reset_terminal(self) -> None:
        self._with_terminal(TerminalView.reset_terminal)

    def _find(self, text: str, backwards: bool) -> None:
        self._with_terminal(lambda terminal: terminal.find(text, backwards=backwards))

    def _end_search(self) -> None:
        self._with_terminal(TerminalView.end_search)
        self._with_terminal(TerminalView.focus_terminal)

    def _show_compose(self, visible: bool) -> None:
        self.compose_box.setVisible(visible)
        if visible:
            self.compose_box.editor.setFocus()

    # -- AI ----------------------------------------------------------------------------

    def _change_ai_mode(self) -> None:
        mode = AiMode(self.ai_mode_box.currentData())
        self._with_session(lambda session: self._controller.set_ai_mode(session, mode))
        self._with_terminal(TerminalView.focus_terminal)

    def _toggle_ai(self) -> None:
        if self._controller.ai_stopped:
            self._controller.resume_ai()
        else:
            self._controller.stop_ai()

    def _show_ai_stopped(self, stopped: bool) -> None:
        self.stop_button.setText("Resume AI" if stopped else "Stop AI")
        self.stop_button.setStyleSheet(_RESUME_STYLE if stopped else _STOP_STYLE)
        self.stop_button.setToolTip(
            "AI cannot send anything in any session. Click to allow it again."
            if stopped
            else "Stop AI in every session at once"
        )
        self.stop_ai_action.setEnabled(not stopped)
        self.resume_ai_action.setEnabled(stopped)

    def _show_ai_activity(self, state: AiState, detail: str) -> None:
        self.ai_label.setText(_AI_LABELS[state] + (f" ({detail[:60]})" if detail else ""))

    def _on_approval(self, request: ApprovalRequest) -> None:
        self.approval_bar.add(request)
        # Only flashes the taskbar button. Activating the window would send what the user types
        # in one of our dialogs, perhaps a password, to the terminal.
        QApplication.alert(self)

    # -- host keys ---------------------------------------------------------------------

    @Slot(object)
    def _ask_host_key(self, request: HostKeyRequest) -> None:
        dialog = HostKeyDialog(request, self)
        self._host_key_dialogs.append(dialog)
        dialog.finished.connect(lambda: self._host_key_dialogs.remove(dialog))
        dialog.show()

    @Slot(object)
    def _dismiss_host_key(self, request: HostKeyRequest) -> None:
        """The connection gave up waiting."""
        for dialog in list(self._host_key_dialogs):
            if dialog.request is request:
                dialog.reject()

    # -- display -----------------------------------------------------------------------

    def _poll_terminals(self) -> None:
        for tab in self._tabs.values():
            tab.terminal.poll()

    def _poll_monitor(self) -> None:
        if self.monitor_dock.isVisible():
            self.monitor.poll()

    def _refresh(self) -> None:
        """Update everything that depends on the current session."""
        tab = self.current
        self.monitor.show_session(tab.monitor if tab else None, tab.session.stream if tab else None)
        for action in self._session_actions:
            action.setEnabled(tab is not None)
        live = tab is not None and not tab.removed
        state = tab.session.state if tab else SessionState.DISCONNECTED
        connected = live and state is SessionState.CONNECTED
        retrying = live and self._controller.is_reconnecting(tab.session.id)
        self.disconnect_action.setEnabled(
            connected or retrying or (live and state is SessionState.CONNECTING)
        )
        self.reconnect_action.setEnabled(live and state is not SessionState.CONNECTING)
        serial = live and isinstance(tab.session.config, SerialConfig)
        self.break_action.setEnabled(connected and serial)
        self.serial_action.setEnabled(serial and state is not SessionState.CONNECTING)
        self.compose_box.setEnabled(connected)
        self.ai_mode_box.setEnabled(live)
        pending = connected and tab.session.human_line_pending
        self.pending_button.setVisible(pending)
        self.reset_line_action.setEnabled(pending)
        self._refresh_log(tab)
        if tab is None:
            self.connection_label.setText("No session")
            return
        text = "Closed" if tab.removed else _STATE_LABELS[state]
        if retrying:
            text += ", reconnecting automatically"
        warning = " (not encrypted)" if isinstance(tab.session.config, TelnetConfig) else ""
        self.connection_label.setText(f"{tab.session.name}: {text}{warning}")
        self.ai_mode_box.setCurrentIndex(self.ai_mode_box.findData(tab.session.ai_mode.value))

    def _refresh_log(self, tab: SessionTab | None) -> None:
        active = bool(tab and self._controller.log_info(tab.session.id)["active"])
        self.log_action.setText(_STOP_LOG if active else _START_LOG)
        self.log_action.setEnabled(tab is not None and not tab.removed)

    def _show_mcp(self) -> None:
        controller = self._controller
        if controller.mcp_error:
            self.mcp_label.setText("MCP: error")
        else:
            self.mcp_label.setText("MCP: on" if controller.mcp_running else "MCP: off")
        self.mcp_label.setToolTip(controller.mcp_error or controller.mcp_url)

    def _apply_options(self, terminal: TerminalView) -> None:
        settings = self._controller.settings
        terminal.set_options(
            font_family=settings.font_family,
            font_size=settings.font_size,
            scrollback=settings.scrollback,
            rx_newline=settings.rx_newline,
            local_echo=settings.local_echo,
            backspace_sends=settings.backspace_sends,
        )

    def _apply_settings(self) -> None:
        for tab in self._tabs.values():
            self._apply_options(tab.terminal)

    def open_settings(self) -> None:
        if self._raise_open(SettingsDialog):
            return
        dialog = SettingsDialog(self._controller.settings, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.accepted.connect(lambda: self._controller.update_settings(**dialog.values()))
        dialog.show()

    def show_message(self, text: str) -> None:
        self.statusBar().showMessage(text, _MESSAGE_MS)

    def show_error(self, text: str) -> None:
        self._show_box(QMessageBox.Icon.Warning, "HongTerm", text)

    def _show_about(self) -> None:
        text = f"HongTerm {app_version()}\nA terminal shared by you and your AI agent."
        self._show_box(QMessageBox.Icon.Information, "About HongTerm", text)

    def _show_box(self, icon: QMessageBox.Icon, title: str, text: str) -> None:
        box = QMessageBox(icon, title, text, QMessageBox.StandardButton.Ok, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setWindowModality(Qt.WindowModality.NonModal)  # Stop AI must stay usable
        box.show()

    # -- closing -----------------------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._closed:
            self._closed = True
            self._terminal_timer.stop()
            self._monitor_timer.stop()
            self._log_timer.stop()
            self._save_view()
            for dialog in self.findChildren(QDialog):
                if dialog.isVisible():  # a finished one may still wait for its deletion
                    dialog.reject()
            self.mcp_panel.clear_copied_token()
            self.hide()  # the core may need a moment; do not show a frozen window
            self.closing.emit()
            for tab in list(self._tabs.values()):
                self._drop_tab(tab)
        super().closeEvent(event)

    def _save_view(self) -> None:
        settings = self._controller.settings
        settings.monitor_visible = not self.monitor_dock.isHidden()
        settings.monitor_hex = self.monitor.hex_box.isChecked()
        self._controller.save_settings()
