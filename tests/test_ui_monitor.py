"""Monitor rows and table model, without a window."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QAbstractItemModelTester, QTest
from PySide6.QtWidgets import QApplication

from hongterm.core.event_stream import EventStream
from hongterm.core.models import Direction, EchoSpan, Event, Source
from hongterm.ui.monitor_rows import MAX_ROW_BYTES, Row, RowBuilder
from hongterm.ui.monitor_view import MonitorModel, MonitorView

TX, RX = Direction.TX, Direction.RX


@pytest.fixture(scope="module")
def qt_app() -> Iterator[QCoreApplication]:
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def stream() -> EventStream:
    return EventStream("s1")


def build(*events: tuple[Source, Direction, bytes]) -> list[tuple[str, bytes]]:
    builder, rows = RowBuilder(), {}
    for source, direction, data in events:
        for row in builder.feed(Event(1, 0.0, "s", source, direction, data)):
            rows[row.number] = row
    return [(f"{row.source} {row.direction}", bytes(row.data)) for row in rows.values()]


def texts(model: MonitorModel) -> list[str]:
    return [str(model.data(model.index(row, 3))) for row in range(model.rowCount())]


def test_keys_and_their_echo_become_two_rows() -> None:
    human, device = Source.HUMAN, Source.DEVICE
    rows = build(
        (human, TX, b"l"), (device, RX, b"l"),
        (human, TX, b"s"), (device, RX, b"s"),
        (human, TX, b"\r"), (device, RX, b"\r\nfile\r\n# "),
        (human, TX, b"x"),
    )  # fmt: skip
    assert rows == [
        ("HUMAN TX", b"ls\r"),
        ("DEVICE RX", b"ls\r\n"),
        ("DEVICE RX", b"file\r\n"),
        ("DEVICE RX", b"# "),
        ("HUMAN TX", b"x"),
    ]


def timed(*events: tuple[float, Direction, bytes, bool]) -> list[tuple[float, bytes]]:
    """Rows as (time, data) from events as (time, direction, data, is echo)."""
    builder, rows = RowBuilder(), {}
    for at, direction, data, echo in events:
        source = Source.HUMAN if direction is TX else Source.DEVICE
        spans = (EchoSpan(0, len(data), Source.HUMAN),) if echo else ()
        for row in builder.feed(Event(1, at, "s", source, direction, data, spans=spans)):
            rows[row.number] = row
    return [(row.timestamp, bytes(row.data)) for row in rows.values()]


@pytest.mark.parametrize("period", [0.2, 1.0, 60.0])
def test_messages_without_newlines_stay_separate(period: float) -> None:
    exchange = [
        event
        for number in range(3)
        for event in (
            (number * period, TX, b"\x01", False),
            (number * period + 0.01, RX, b"\x02", False),
        )
    ]
    assert timed(*exchange) == [(at, data) for at, _, data, _ in exchange]


def test_late_output_after_a_prompt_has_its_own_time() -> None:
    assert timed((0, RX, b"# ", False), (600, RX, b"panic", False)) == [(0, b"# "), (600, b"panic")]


def test_slow_typing_with_echo_stays_in_two_rows() -> None:
    rows = timed(
        (0.0, RX, b"# ", False), (0.05, TX, b"l", False), (0.06, RX, b"l", True),
        (0.5, TX, b"s", False), (0.51, RX, b"s", True),
    )  # fmt: skip
    assert rows == [(0.0, b"# ls"), (0.05, b"ls")]


def test_slow_typing_without_echo_stays_in_one_row() -> None:
    assert timed((0.0, TX, b"l", False), (0.5, TX, b"s", False)) == [(0.0, b"ls")]


def test_another_source_starts_a_new_row() -> None:
    rows = build((Source.HUMAN, TX, b"a"), (Source.AI, TX, b"id\r"), (Source.HUMAN, TX, b"b"))
    assert rows == [("HUMAN TX", b"a"), ("AI TX", b"id\r"), ("HUMAN TX", b"b")]


def test_no_byte_is_lost_and_rows_are_bounded() -> None:
    data = bytes(range(256)) * 20
    rows = build((Source.DEVICE, RX, data), (Source.DEVICE, RX, data))
    assert b"".join(content for _, content in rows) == data * 2
    assert max(len(content) for _, content in rows) <= MAX_ROW_BYTES


def test_hidden_input_shows_only_the_message(stream: EventStream) -> None:
    stream.publish(Source.HUMAN, TX, b"secret\r", message="[hidden input]", sensitive=True)
    model = MonitorModel()
    model.pull(stream)
    assert texts(model) == ["[hidden input]"]
    model.set_hex(True)
    assert texts(model) == ["[hidden input]"]


def test_control_characters_stay_visible_and_on_one_line() -> None:
    row = Row(0, 0.0, Source.DEVICE, RX, bytearray(b"\x1b[31mA\xff\n"))
    assert row.text() == "\\x1b[31mA\\xff\\n"
    assert row.hex() == "1B 5B 33 31 6D 41 FF 0A"


def test_model_is_consistent_and_bounded(qt_app: QCoreApplication, stream: EventStream) -> None:
    model = MonitorModel(max_rows=5)
    tester = QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)
    for number in range(12):
        stream.publish(Source.DEVICE, RX, b"line %d" % number)
        model.pull(stream)
        stream.publish(Source.DEVICE, RX, b"!\n")
        model.pull(stream)
    assert texts(model) == [f"line {number}!\\n" for number in range(7, 12)]
    stream.publish(Source.DEVICE, RX, b"".join(b"%d\n" % number for number in range(40)))
    model.pull(stream)
    assert texts(model) == [f"{number}\\n" for number in range(35, 40)]
    model.clear()
    stream.publish(Source.DEVICE, RX, b"after\n")
    model.pull(stream)
    assert texts(model) == ["after\\n"]
    del tester


def test_lost_events_are_reported() -> None:
    stream = EventStream("s1", max_events=2)
    for _ in range(5):
        stream.publish(Source.DEVICE, RX, b"x\n")
    model = MonitorModel()
    model.pull(stream)
    assert texts(model)[0] == "3 events lost (buffer full)"


def test_view_filters_pauses_and_exports(
    qt_app: QCoreApplication, stream: EventStream, tmp_path: Path
) -> None:
    view, model = MonitorView(), MonitorModel()
    view.show_session(model, stream)
    stream.publish(Source.HUMAN, TX, b"ls\r")
    stream.publish(Source.DEVICE, RX, b"ls\r\n")
    view.poll()
    assert view.table.model().rowCount() == 2

    view.source_box.setCurrentIndex(view.source_box.findData("HUMAN"))
    assert view.table.model().rowCount() == 1

    view.pause_button.setChecked(True)
    stream.publish(Source.HUMAN, TX, b"id\r")
    view.poll()
    assert view.table.model().rowCount() == 1
    view.pause_button.setChecked(False)
    view.poll()
    assert view.table.model().rowCount() == 2

    view.hex_box.setChecked(True)
    view.export_to(tmp_path / "out.txt")
    lines = (tmp_path / "out.txt").read_text(encoding="utf-8").splitlines()
    assert [line.split(" | ")[1:] for line in lines] == [
        ["HUMAN ", "TX   ", "6C 73 0D"],
        ["HUMAN ", "TX   ", "69 64 0D"],
    ]


def test_copy_takes_all_selected_rows(qt_app: QCoreApplication, stream: EventStream) -> None:
    view = MonitorView()
    view.show_session(MonitorModel(), stream)
    for source, data in ((Source.HUMAN, b"a\r"), (Source.DEVICE, b"b\n"), (Source.HUMAN, b"c\r")):
        stream.publish(source, RX if source is Source.DEVICE else TX, data)
    view.poll()
    view.source_box.setCurrentIndex(view.source_box.findData("HUMAN"))
    view.table.selectAll()
    QTest.keyClick(view.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    lines = QGuiApplication.clipboard().text().splitlines()
    assert [line.split(" | ")[1:] for line in lines] == [
        ["HUMAN ", "TX   ", "a\\r"],
        ["HUMAN ", "TX   ", "c\\r"],
    ]


def test_failed_export_is_reported(
    qt_app: QCoreApplication, stream: EventStream, tmp_path: Path
) -> None:
    view, errors = MonitorView(), []
    view.failed.connect(errors.append)
    view.show_session(MonitorModel(), stream)
    view.export_to(tmp_path / "missing" / "out.txt")
    assert len(errors) == 1


def test_switching_sessions_shows_the_other_history(
    qt_app: QCoreApplication, stream: EventStream
) -> None:
    other = EventStream("s2")
    other.publish(Source.DEVICE, RX, b"other\n")
    stream.publish(Source.DEVICE, RX, b"first\n")
    view, first, second = MonitorView(), MonitorModel(), MonitorModel()
    view.show_session(first, stream)
    view.show_session(second, other)
    assert (texts(first), texts(second)) == (["first\\n"], ["other\\n"])
    view.show_session(None, None)
    assert view.table.model().rowCount() == 0
