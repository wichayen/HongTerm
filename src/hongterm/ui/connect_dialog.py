"""New connection: Serial, SSH, Telnet or the demo board, with saved profiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from hongterm.core.models import (
    ConnectionConfig,
    DemoConfig,
    HongTermError,
    SerialConfig,
    SshConfig,
    TelnetConfig,
    endpoint_key,
)
from hongterm.mcp_server.tools import config_from_profile
from hongterm.ui.controller import Controller
from hongterm.ui.profiles import profile_from_config
from hongterm.ui.settings_dialog import choices, spin_box

_BAUD_RATES = (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1500000, 3000000)
_PARITY = {"None": "N", "Even": "E", "Odd": "O", "Mark": "M", "Space": "S"}
_FLOW = {"None": "none", "RTS/CTS": "rtscts", "XON/XOFF": "xonxoff"}


class InputError(Exception):
    """The form cannot be used as it is; the text is shown to the user."""


@dataclass(frozen=True)
class ConnectRequest:
    config: ConnectionConfig
    name: str
    saved_profile: str  # profile whose stored password may be used, or empty


def _editable() -> QComboBox:
    box = QComboBox(editable=True)
    box.setCompleter(None)  # it would replace "COM9" with "COM97" while the user types
    return box


class _ProfileBox(QComboBox):
    """An editable list that tells typing a name from choosing it.

    Qt emits `activated` for both: also when the focus leaves a field whose text happens to be in
    the list. Loading that profile would replace the form the user just filled in.
    """

    def __init__(self) -> None:
        super().__init__(editable=True, insertPolicy=QComboBox.InsertPolicy.NoInsert)
        self.setCompleter(None)

    @property
    def was_typed(self) -> bool:
        return self.lineEdit().isModified()

    def showPopup(self) -> None:
        self.lineEdit().setModified(False)  # what follows is a choice from the list
        super().showPopup()


def _select(box: QComboBox, value: object) -> None:
    if (index := box.findData(value)) >= 0:
        box.setCurrentIndex(index)


def _required(field: QLineEdit, label: str) -> str:
    if not (text := field.text().strip()):
        raise InputError(f"Enter the {label}.")
    return text


class SerialForm(QWidget):
    refresh_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.port = _editable()
        self.port.setMinimumContentsLength(28)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh_requested)
        self.baudrate = _editable()
        self.baudrate.addItems([str(rate) for rate in _BAUD_RATES])
        self.bytesize = choices({str(bits): bits for bits in (8, 7, 6, 5)})
        self.parity = choices(_PARITY)
        self.stopbits = choices({"1": 1, "1.5": 1.5, "2": 2})
        self.flow = choices(_FLOW)
        port_row = QHBoxLayout()
        port_row.addWidget(self.port, 1)
        port_row.addWidget(self.refresh_button)
        form = QFormLayout(self)
        form.addRow("Port:", port_row)
        form.addRow("Baud rate:", self.baudrate)
        form.addRow("Data bits:", self.bytesize)
        form.addRow("Parity:", self.parity)
        form.addRow("Stop bits:", self.stopbits)
        form.addRow("Flow control:", self.flow)
        self.load(SerialConfig(port=""))

    def set_scanning(self) -> None:
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText("Scanning...")

    def set_ports(self, ports: list[tuple[str, str]]) -> None:
        """Offer the ports found; what the user already entered stays."""
        wanted = self._port_text()
        self.port.clear()
        for device, description in ports:
            self.port.addItem(f"{device}  {description}".strip(), device)
        self._set_port(wanted or (ports[0][0] if ports else ""))
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText("Refresh")

    def _port_text(self) -> str:
        text = self.port.currentText().strip()
        index = self.port.findText(text)
        return str(self.port.itemData(index)) if index >= 0 else text

    def _set_port(self, device: str) -> None:
        index = self.port.findData(device)
        self.port.setCurrentIndex(index)
        if index < 0:
            self.port.setEditText(device)

    def load(self, config: SerialConfig) -> None:
        self._set_port(config.port)
        self.baudrate.setCurrentText(str(config.baudrate))
        _select(self.bytesize, config.bytesize)
        _select(self.parity, config.parity)
        _select(self.stopbits, config.stopbits)
        _select(self.flow, config.flow)

    def config(self) -> SerialConfig:
        if not (port := self._port_text()):
            raise InputError("Choose a serial port.")
        rate = self.baudrate.currentText().strip()
        if not (rate.isascii() and rate.isdigit() and int(rate) > 0):
            raise InputError("The baud rate must be a positive number.")
        return SerialConfig(
            port=port,
            baudrate=int(rate),
            bytesize=self.bytesize.currentData(),
            parity=self.parity.currentData(),
            stopbits=self.stopbits.currentData(),
            flow=self.flow.currentData(),
        )


class SshForm(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.host = QLineEdit()
        self.port = spin_box(1, 65535, 22)
        self.username = QLineEdit()
        self.password = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.key_path = QLineEdit()
        self.key_path.setPlaceholderText("Optional private key file")
        self.passphrase = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.save_password = QCheckBox("Save the password in Windows Credential Manager")
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_path, 1)
        key_row.addWidget(browse)
        form = QFormLayout(self)
        form.addRow("Host:", self.host)
        form.addRow("Port:", self.port)
        form.addRow("User name:", self.username)
        form.addRow("Password:", self.password)
        form.addRow("Private key:", key_row)
        form.addRow("Key passphrase:", self.passphrase)
        form.addRow("", self.save_password)

    def _browse(self) -> None:
        if name := QFileDialog.getOpenFileName(self, "Private key")[0]:
            self.key_path.setText(name)

    def load(self, config: SshConfig, *, password_saved: bool) -> None:
        self.host.setText(config.host)
        self.port.setValue(config.port)
        self.username.setText(config.username)
        self.key_path.setText(config.key_path)
        self.save_password.setChecked(password_saved)
        for field in (self.password, self.passphrase):
            field.clear()
            field.setPlaceholderText("Saved, if any" if password_saved else "")

    def config(self) -> SshConfig:
        return SshConfig(
            host=_required(self.host, "host"),
            username=_required(self.username, "user name"),
            port=self.port.value(),
            key_path=self.key_path.text().strip(),
            password=self.password.text(),
            passphrase=self.passphrase.text(),
        )


class TelnetForm(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.host = QLineEdit()
        self.port = spin_box(1, 65535, 23)
        warning = QLabel("Telnet is not encrypted. Passwords can be read on the network.")
        warning.setWordWrap(True)
        form = QFormLayout(self)
        form.addRow("Host:", self.host)
        form.addRow("Port:", self.port)
        form.addRow(warning)

    def load(self, config: TelnetConfig) -> None:
        self.host.setText(config.host)
        self.port.setValue(config.port)

    def config(self) -> TelnetConfig:
        return TelnetConfig(host=_required(self.host, "host"), port=self.port.value())


class DemoForm(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.require_login = QCheckBox("Ask for a login")
        text = QLabel("A simulated Linux board inside HongTerm. No hardware is needed.")
        text.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(text)
        layout.addWidget(self.require_login)
        layout.addStretch()

    def config(self) -> DemoConfig:
        return DemoConfig(require_login=self.require_login.isChecked())


class ConnectDialog(QDialog):
    requested = Signal(object)  # ConnectRequest

    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self.setWindowTitle("New connection")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._known_profile = ""  # loaded, saved, or confirmed to be overwritten
        self.profile = _ProfileBox()
        self.serial, self.ssh = SerialForm(), SshForm()
        self.telnet, self.demo = TelnetForm(), DemoForm()
        self.tabs = QTabWidget()
        for title, form in (
            ("Serial", self.serial),
            ("SSH", self.ssh),
            ("Telnet", self.telnet),
            ("Demo board", self.demo),
        ):
            self.tabs.addTab(form, title)
        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #c62828;")
        self._build_layout()
        self._fill_profiles("")
        self._load_last_serial()
        self.profile.activated.connect(self._on_profile_chosen)
        self.serial.refresh_requested.connect(self.refresh_ports)
        self.refresh_ports()

    def _build_layout(self) -> None:
        save, delete = QPushButton("Save"), QPushButton("Delete")
        save.clicked.connect(self.save_profile)
        delete.clicked.connect(self.delete_profile)
        profile_row = QHBoxLayout()
        profile_row.addWidget(QLabel("Profile:"))
        profile_row.addWidget(self.profile, 1)
        profile_row.addWidget(save)
        profile_row.addWidget(delete)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        connect = buttons.addButton("Connect", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(profile_row)
        layout.addWidget(self.tabs)
        layout.addWidget(self.error)
        layout.addWidget(buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)  # Enter always means Connect
        connect.setDefault(True)

    def _load_last_serial(self) -> None:
        if last := self._controller.settings.last_serial:
            try:
                self._load_config(config_from_profile({**last, "type": "serial"}), last)
            except HongTermError:
                pass  # an unusable leftover: keep the defaults

    # -- ports -------------------------------------------------------------------------

    def refresh_ports(self) -> None:
        self.serial.set_scanning()
        self._controller.list_ports(self.serial.set_ports, self)

    # -- profiles ----------------------------------------------------------------------

    def _profile_name(self) -> str:
        return self.profile.currentText().strip()

    def _fill_profiles(self, selected: str) -> None:
        self.profile.clear()
        self.profile.addItems([str(p.get("name", "")) for p in self._controller.settings.profiles])
        self.profile.setCurrentIndex(self.profile.findText(selected))
        self.profile.setEditText(selected)

    def _on_profile_chosen(self) -> None:
        if not self.profile.was_typed:
            self.load_profile(self._profile_name())

    def load_profile(self, name: str) -> None:
        profile = self._controller.find_profile(name)
        if profile is None:
            return
        self.error.clear()
        self._known_profile = name
        self.profile.setEditText(name)
        try:
            self._load_config(config_from_profile(profile), profile)
        except HongTermError as exc:
            self.error.setText(exc.message)

    def _load_config(self, config: ConnectionConfig, profile: dict[str, Any]) -> None:
        match config:
            case SerialConfig():
                self.serial.load(config)
                self.tabs.setCurrentWidget(self.serial)
            case SshConfig():
                self.ssh.load(config, password_saved=bool(profile.get("save_password")))
                self.tabs.setCurrentWidget(self.ssh)
            case TelnetConfig():
                self.telnet.load(config)
                self.tabs.setCurrentWidget(self.telnet)

    def save_profile(self) -> bool:
        self.error.clear()
        try:
            self._store_profile(self._current_config())
        except InputError as exc:
            self.error.setText(str(exc))
            return False
        return True

    def _store_profile(self, config: ConnectionConfig) -> None:
        if isinstance(config, DemoConfig):
            raise InputError("The demo board does not need a profile.")
        if not (name := self._profile_name()):
            raise InputError("Enter a profile name.")
        if name != self._known_profile and self._controller.find_profile(name):
            self._known_profile = name
            raise InputError(f"Profile {name} already exists. Do it again to overwrite it.")
        keep = isinstance(config, SshConfig) and self.ssh.save_password.isChecked()
        password: str | None = ""
        passphrase: str | None = ""
        if keep and isinstance(config, SshConfig):
            # Empty fields keep what is stored, but only for the same server and user.
            unchanged = None if self._has_saved_password(name, config) else ""
            password = config.password or unchanged
            passphrase = config.passphrase or unchanged
        self._controller.save_profile(profile_from_config(name, config, save_password=keep))
        self._controller.store_secrets(name, password, passphrase)
        self._known_profile = name
        self._fill_profiles(name)

    def _has_saved_password(self, name: str, config: ConnectionConfig) -> bool:
        profile = self._controller.find_profile(name)
        return bool(profile and profile.get("save_password") and _same_endpoint(profile, config))

    def delete_profile(self) -> None:
        if self._controller.find_profile(name := self._profile_name()):
            self._controller.delete_profile(name)
            self._fill_profiles("")

    # -- connecting --------------------------------------------------------------------

    def _current_config(self) -> ConnectionConfig:
        form = self.tabs.currentWidget()
        assert isinstance(form, SerialForm | SshForm | TelnetForm | DemoForm)
        return form.config()

    def accept(self) -> None:
        self.error.clear()
        try:
            request = self._build_request()
        except InputError as exc:
            self.error.setText(str(exc))
            return
        super().accept()
        self.requested.emit(request)

    def _build_request(self) -> ConnectRequest:
        config = self._current_config()
        if isinstance(config, SshConfig) and self.ssh.save_password.isChecked():
            self._store_profile(config)
        if isinstance(config, SerialConfig):
            self._controller.update_settings(last_serial=profile_from_config("", config))
        name = self._profile_name()
        profile = self._controller.find_profile(name)
        if profile is None or not _same_endpoint(profile, config):
            return ConnectRequest(config, "", "")
        # A stored password is never sent to another server than the one it was saved for.
        saved = name if self._has_saved_password(name, config) else ""
        return ConnectRequest(config, name, saved)


class SerialSettingsDialog(QDialog):
    """Line settings of an open serial session. The port stays the same."""

    requested = Signal(object)  # SerialConfig

    def __init__(self, config: SerialConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Serial settings of {config.port}")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.form = SerialForm()
        self.form.load(config)
        self.form.port.setEnabled(False)
        self.form.refresh_button.hide()
        self.error = QLabel()
        self.error.setStyleSheet("color: #c62828;")
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        for widget in (self.form, self.error, buttons):
            layout.addWidget(widget)

    def accept(self) -> None:
        try:
            config = self.form.config()
        except InputError as exc:
            self.error.setText(str(exc))
            return
        super().accept()
        self.requested.emit(config)


def _same_endpoint(profile: dict[str, Any], config: ConnectionConfig) -> bool:
    try:
        return endpoint_key(config_from_profile(profile)) == endpoint_key(config)
    except HongTermError:
        return False
