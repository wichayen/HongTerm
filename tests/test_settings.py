from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hongterm.core.models import HongTermError
from hongterm.storage import settings as module
from hongterm.storage.settings import Settings, SettingsStore, app_dir


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "home" / "settings.json"


def write(path: Path, content: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding="utf-8")


def backups(path: Path) -> list[Path]:
    return list(path.parent.glob("settings.json.corrupt-*"))


def test_app_dir_follows_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("HONGTERM_HOME", raising=False)
    assert app_dir() == tmp_path / "HongTerm"
    monkeypatch.setenv("HONGTERM_HOME", str(tmp_path / "x"))
    assert app_dir() == tmp_path / "x"
    assert SettingsStore().path == tmp_path / "x" / "settings.json"


def test_missing_file_gives_defaults_and_creates_nothing(path: Path) -> None:
    assert SettingsStore(path).load() == Settings()
    assert not path.parent.exists()


def test_round_trip_leaves_no_temporary_file(path: Path) -> None:
    original = Settings(
        mcp_port=9000, font_family="ฟอนต์", last_serial={"port": "COM3"}, profiles=[{"name": "บอร์ด"}]
    )
    SettingsStore(path).save(original)
    assert SettingsStore(path).load() == original
    assert [p.name for p in path.parent.iterdir()] == ["settings.json"]


def test_file_edited_with_bom_is_accepted(path: Path) -> None:
    path.parent.mkdir()
    path.write_bytes(b"\xef\xbb\xbf" + b'{"font_size": 20}')
    assert SettingsStore(path).load().font_size == 20


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", "", "[" * 200_000])
def test_corrupt_file_is_backed_up(path: Path, content: str) -> None:
    write(path, content)
    assert SettingsStore(path).load() == Settings()
    assert not path.exists()
    assert [b.read_text(encoding="utf-8") for b in backups(path)] == [content]


def test_wrong_values_cost_only_their_field(path: Path) -> None:
    write(
        path,
        {
            "mcp_enabled": "yes",
            "mcp_port": True,
            "default_ai_mode": "ROOT",
            "font_size": -1,
            "scrollback": 1.5,
            "enter_sends": ["CR"],
            "last_serial": [],
            "profiles": ["junk", {"name": "ok"}],
            "log_dir": None,
            "font_family": "Mono",
        },
    )
    assert SettingsStore(path).load() == Settings(font_family="Mono", profiles=[{"name": "ok"}])


def test_terminal_options(path: Path) -> None:
    settings = Settings(auto_reconnect=True, rx_newline="LF_TO_CRLF", local_echo=True, backspace_sends="BS")
    SettingsStore(path).save(settings)
    assert SettingsStore(path).load() == settings
    write(path, {"auto_reconnect": 1, "rx_newline": "LF", "local_echo": "no", "backspace_sends": "\b"})
    loaded = SettingsStore(path).load()
    assert loaded == Settings()
    assert (loaded.auto_reconnect, loaded.rx_newline) == (False, "AS_IS")
    assert (loaded.local_echo, loaded.backspace_sends) == (False, "DEL")


def test_old_file_without_version_loads(path: Path) -> None:
    write(path, {"font_size": 14})
    assert SettingsStore(path).load() == Settings(font_size=14)


def test_newer_file_keeps_unknown_keys_and_version(path: Path) -> None:
    write(path, {"version": 7, "font_size": 14, "future": {"a": 1}})
    store = SettingsStore(path)
    loaded = store.load()
    loaded.font_size = 15
    store.save(loaded)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["version"], saved["future"], saved["font_size"]) == (7, {"a": 1}, 15)


def test_secrets_never_reach_the_file_but_flags_do(path: Path) -> None:
    profile = {
        "name": "b", "password": "hunter2", "Passphrase": "hunter2",
        "nested": {"api_token": "hunter2"}, "save_password": True, "key_path": "k",
    }
    settings = Settings(profiles=[profile], last_serial={"password": "hunter2"})
    SettingsStore(path).save(settings)
    assert "hunter2" not in path.read_text(encoding="utf-8")
    expected = {"name": "b", "nested": {}, "save_password": True, "key_path": "k"}
    assert SettingsStore(path).load().profiles == [expected]
    assert settings.profiles[0]["password"] == "hunter2"  # the caller's object is untouched


def test_failed_replace_keeps_old_file(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SettingsStore(path)
    store.save(Settings(font_size=20))

    def refuse(*_: object) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(module, "_REPLACE_DELAY", 0)
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(HongTermError) as caught:
        store.save(Settings(font_size=30))
    assert caught.value.code == "INTERNAL"
    monkeypatch.undo()
    assert store.load().font_size == 20
    assert [p.name for p in path.parent.iterdir()] == ["settings.json"]


def test_short_lock_is_retried(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = os.replace, []

    def flaky(source: str, target: str) -> None:
        calls.append(source)
        if len(calls) < 3:
            raise PermissionError("locked")
        real(source, target)

    monkeypatch.setattr(module, "_REPLACE_DELAY", 0)
    monkeypatch.setattr(os, "replace", flaky)
    SettingsStore(path).save(Settings(font_size=30))
    assert SettingsStore(path).load().font_size == 30


def test_unserialisable_value_is_reported_and_keeps_old_file(path: Path) -> None:
    store = SettingsStore(path)
    store.save(Settings(font_size=20))
    with pytest.raises(HongTermError) as caught:
        store.save(Settings(last_serial={"x": object()}))
    assert caught.value.code == "INVALID_ARGUMENT"
    assert store.load().font_size == 20


def test_unreadable_file_is_preserved_on_save(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(path, {"font_size": 33})
    store = SettingsStore(path)

    def refuse(_: Path) -> bytes:
        raise PermissionError("locked")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", refuse)
        assert store.load() == Settings()
    store.save(Settings())
    assert [json.loads(b.read_text())["font_size"] for b in backups(path)] == [33]
    store.save(Settings())
    assert len(backups(path)) == 1


def test_unwritable_directory_is_reported(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(HongTermError):
        SettingsStore(blocker / "settings.json").save(Settings())


def test_peek_never_changes_an_unusable_file_and_never_guesses(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"mcp_port": 9999,}', encoding="utf-8")
    with pytest.raises(HongTermError):
        SettingsStore(path).peek()
    assert [item.name for item in tmp_path.iterdir()] == ["settings.json"]


def test_peek_waits_until_the_file_is_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"mcp_port": 9999}', encoding="utf-8")
    read, refused = Path.read_bytes, [PermissionError(), PermissionError()]

    def busy_at_first(self: Path) -> bytes:
        if refused:
            raise refused.pop()
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", busy_at_first)
    assert SettingsStore(path).peek().mcp_port == 9999


def test_peek_without_a_file_gives_defaults(tmp_path: Path) -> None:
    assert SettingsStore(tmp_path / "settings.json").peek() == Settings()
