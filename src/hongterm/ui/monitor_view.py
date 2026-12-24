"""Monitor dock: who sent what, and when."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from hongterm.core.event_stream import EventStream
from hongterm.core.models import ReadResult, Source
from hongterm.ui.monitor_rows import Row, RowBuilder

MAX_ROWS = 10_000
_READ_LIMIT = 2000
_HEADERS = ("Time", "Source", "Dir", "Data")
_DATA_COLUMN = 3
_COLOURS = {
    Source.HUMAN: QColor("#1a7f37"),
    Source.AI: QColor("#0b5fc2"),
    Source.SYSTEM: QColor("#6e6e6e"),
}
_ERROR_COLOUR = QColor("#c62828")

type _Index = QModelIndex | QPersistentModelIndex


class MonitorModel(QAbstractTableModel):
    """A bounded history of rows for one session."""

    def __init__(self, max_rows: int = MAX_ROWS, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._max_rows = max_rows
        self._rows: deque[Row] = deque()
        self._builder = RowBuilder()
        self._hex = False
        self.cursor = 0

    @property
    def hex_mode(self) -> bool:
        return self._hex

    def rowCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(_HEADERS)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return _HEADERS[section]
        return None

    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid() or index.row() >= len(self._rows):
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return self._cell(row, index.column())
        if role == Qt.ItemDataRole.ForegroundRole:
            return _ERROR_COLOUR if row.error else _COLOURS.get(row.source)
        return None

    def _cell(self, row: Row, column: int) -> str:
        if column == _DATA_COLUMN:
            return row.hex() if self._hex else row.text()
        return (row.time_text(), row.source.value, row.direction.value)[column]

    def source_at(self, row: int) -> Source:
        return self._rows[row].source

    def lines(self, rows: Iterable[int]) -> str:
        """The given rows as text, as in an export."""
        return "\n".join(self._rows[row].export_line(as_hex=self._hex) for row in rows)

    def set_hex(self, enabled: bool) -> None:
        self._hex = enabled
        if self._rows:
            top = self.index(0, _DATA_COLUMN)
            self.dataChanged.emit(top, self.index(len(self._rows) - 1, _DATA_COLUMN))

    def pull(self, stream: EventStream) -> bool:
        """Take new events from the stream. Return whether anything changed."""
        result = stream.read(self.cursor, _READ_LIMIT)
        self.cursor = result.next_seq
        if not result.events and not result.dropped:
            return False
        self._apply(self._rows_from(result))
        return True

    def clear(self) -> None:
        """Forget the shown rows. The session's own history is not affected."""
        self.beginResetModel()
        self._rows.clear()
        self._builder = RowBuilder()
        self.endResetModel()

    def export(self, path: Path, source: Source | None = None) -> None:
        """Write the rows as text, in the mode being shown."""
        with path.open("w", encoding="utf-8", newline="\n") as file:
            for row in self._rows:
                if source in (None, row.source):
                    file.write(row.export_line(as_hex=self._hex) + "\n")

    def _rows_from(self, result: ReadResult) -> Iterable[Row]:
        if result.dropped:
            stamp = result.events[0].timestamp if result.events else time.time()
            yield self._builder.dropped(result.dropped, stamp)
        for event in result.events:
            yield from self._builder.feed(event)

    def _apply(self, touched: Iterable[Row]) -> None:
        known_end = self._rows[-1].number + 1 if self._rows else 0
        by_number = {row.number: row for row in touched}
        added = [row for number, row in by_number.items() if number >= known_end]
        extended = [number for number in by_number if number < known_end]
        added = added[-self._max_rows :]
        self._drop_oldest(len(self._rows) + len(added) - self._max_rows)
        self._announce_extended(extended)
        if added:
            start = len(self._rows)
            self.beginInsertRows(QModelIndex(), start, start + len(added) - 1)
            self._rows.extend(added)
            self.endInsertRows()

    def _announce_extended(self, numbers: list[int]) -> None:
        if not self._rows:
            return
        first = self._rows[0].number
        for number in numbers:
            if number >= first:
                cell = self.index(number - first, _DATA_COLUMN)
                self.dataChanged.emit(cell, cell)

    def _drop_oldest(self, count: int) -> None:
        if count <= 0:
            return
        self.beginRemoveRows(QModelIndex(), 0, count - 1)
        for _ in range(count):
            self._rows.popleft()
        self.endRemoveRows()


class _SourceFilter(QSortFilterProxyModel):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._source: Source | None = None

    @property
    def source(self) -> Source | None:
        return self._source

    def set_source(self, source: Source | None) -> None:
        self._source = source
        self.invalidate()

    def filterAcceptsRow(self, row: int, parent: _Index) -> bool:
        model = self.sourceModel()
        return self._source is None or (
            isinstance(model, MonitorModel) and model.source_at(row) is self._source
        )


class _Table(QTableView):
    copy_requested = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_requested.emit()  # Qt itself copies only the current cell
        else:
            super().keyPressEvent(event)


class MonitorView(QWidget):
    """Table and controls. The window decides which session's model is shown."""

    hex_changed = Signal(bool)
    failed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._model: MonitorModel | None = None
        self._stream: EventStream | None = None
        self._empty = MonitorModel(parent=self)
        self._proxy = _SourceFilter(self)
        self.table = self._build_table()
        self.hex_box = QCheckBox("HEX")
        self.hex_box.toggled.connect(self._on_hex_toggled)
        self.follow_box = QCheckBox("Autoscroll")
        self.follow_box.setChecked(True)
        self.pause_button = QPushButton("Pause")
        self.pause_button.setCheckable(True)
        self.source_box = self._build_source_box()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(self._build_controls())
        layout.addWidget(self.table)

    def _build_table(self) -> QTableView:
        table = _Table()
        table.copy_requested.connect(self.copy_selection)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_menu)
        table.setModel(self._proxy)
        table.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        # Fixed heights keep large insertions cheap.
        table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        table.verticalHeader().setDefaultSectionSize(table.fontMetrics().height() + 4)
        table.horizontalHeader().setStretchLastSection(True)
        width = table.fontMetrics().horizontalAdvance
        for column, sample in enumerate(("00:00:00.000 ", "Source  ", "EVENT  ")):
            table.setColumnWidth(column, width(sample) + 12)
        return table

    def _build_source_box(self) -> QComboBox:
        box = QComboBox()
        box.addItem("All sources", None)
        for source in Source:
            box.addItem(source.value, source.value)
        box.currentIndexChanged.connect(self._on_source_changed)
        return box

    def _build_controls(self) -> QHBoxLayout:
        clear = QPushButton("Clear")
        clear.clicked.connect(self._clear)
        export = QPushButton("Export...")
        export.clicked.connect(self._ask_export)
        row = QHBoxLayout()
        row.addWidget(QLabel("Show:"))
        for widget in (self.source_box, self.hex_box, self.follow_box):
            row.addWidget(widget)
        row.addStretch()
        for widget in (self.pause_button, clear, export):
            row.addWidget(widget)
        return row

    def show_session(self, model: MonitorModel | None, stream: EventStream | None) -> None:
        if model is self._model:
            return
        self._model, self._stream = model, stream
        if model is not None:
            model.set_hex(self.hex_box.isChecked())
        self._proxy.setSourceModel(model or self._empty)
        self.poll()

    def poll(self) -> None:
        """Show new events. While paused they stay in the session's buffer."""
        if self._model is None or self._stream is None or self.pause_button.isChecked():
            return
        if self._model.pull(self._stream) and self.follow_box.isChecked():
            self.table.scrollToBottom()

    def export_to(self, path: Path) -> None:
        if self._model is None:
            return
        try:
            self._model.export(path, self._proxy.source)
        except OSError as exc:
            self.failed.emit(f"Cannot export the monitor: {exc.strerror or exc}")

    def copy_selection(self) -> None:
        if self._model is None:
            return
        selected = self.table.selectionModel().selectedRows()
        rows = sorted(self._proxy.mapToSource(index).row() for index in selected)
        if rows:
            QGuiApplication.clipboard().setText(self._model.lines(rows))

    def _show_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        copy = menu.addAction("Copy selected rows", self.copy_selection)
        copy.setEnabled(self.table.selectionModel().hasSelection())
        menu.popup(self.table.viewport().mapToGlobal(position))

    def _ask_export(self) -> None:
        name, _ = QFileDialog.getSaveFileName(
            self, "Export monitor", "monitor.txt", "Text files (*.txt);;All files (*)"
        )
        if name:
            self.export_to(Path(name))

    def _clear(self) -> None:
        if self._model is not None:
            self._model.clear()

    def _on_hex_toggled(self, enabled: bool) -> None:
        if self._model is not None:
            self._model.set_hex(enabled)
        self.hex_changed.emit(enabled)

    def _on_source_changed(self) -> None:
        value = self.source_box.currentData()
        self._proxy.set_source(Source(value) if value else None)
