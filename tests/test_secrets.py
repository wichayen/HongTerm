from __future__ import annotations

import logging

import pytest

from hongterm.core.models import HongTermError
from hongterm.storage import secrets as module
from hongterm.storage.secrets import MCP_TOKEN, SecretStore


class FakeKeyring:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}
        self.failing: set[str] = set()

    def _check(self, action: str, detail: str = "") -> None:
        if action in self.failing:
            raise RuntimeError(f"backend broke {detail}")

    def get_password(self, service: str, username: str) -> str | None:
        self._check("get")
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._check("set", password)
        self.data[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        self._check("delete")
        del self.data[service, username]


@pytest.fixture
def ring() -> FakeKeyring:
    return FakeKeyring()


@pytest.fixture
def store(ring: FakeKeyring) -> SecretStore:
    return SecretStore.with_backend(ring)


def test_round_trip_and_persistence(ring: FakeKeyring, store: SecretStore) -> None:
    store.set("ssh:บอร์ด:password", "p1")
    store.set("ssh:บอร์ด:passphrase", "p2")
    again = SecretStore.with_backend(ring)
    assert again.get("ssh:บอร์ด:password") == "p1"
    assert again.get("ssh:บอร์ด:passphrase") == "p2"
    assert store.persistent


def test_missing_and_repeated_delete(store: SecretStore) -> None:
    assert store.get("x") is None
    store.set("x", "1")
    store.delete("x")
    store.delete("x")
    assert store.get("x") is None


def test_empty_value_deletes(ring: FakeKeyring, store: SecretStore) -> None:
    store.set("x", "1")
    store.set("x", "")
    assert store.get("x") is None and not ring.data


def test_memory_only_store() -> None:
    store = SecretStore.with_backend(None)
    store.set("x", "1")
    assert store.get("x") == "1" and not store.persistent
    assert store.mcp_token() == store.mcp_token()
    store.delete("x")
    assert store.get("x") is None


def test_failed_write_falls_back_without_leaving_the_old_secret(
    ring: FakeKeyring, store: SecretStore, caplog: pytest.LogCaptureFixture
) -> None:
    store.set("x", "old")
    ring.failing = {"set"}
    with caplog.at_level(logging.DEBUG):
        store.set("x", "hunter2")
    assert store.get("x") == "hunter2" and not store.persistent
    assert SecretStore.with_backend(ring).get("x") is None
    assert "hunter2" not in caplog.text and caplog.records
    ring.failing = set()
    store.set("x", "new")
    assert store.persistent and SecretStore.with_backend(ring).get("x") == "new"


def test_failed_delete_is_reported(ring: FakeKeyring, store: SecretStore) -> None:
    store.set("x", "hunter2")
    ring.failing = {"delete"}
    with pytest.raises(HongTermError) as caught:
        store.delete("x")
    assert "hunter2" not in caught.value.message


def test_token_is_created_once_and_rotated(ring: FakeKeyring, store: SecretStore) -> None:
    first = store.mcp_token()
    assert len(first) >= 43
    assert store.mcp_token() == first == SecretStore.with_backend(ring).mcp_token()
    second = store.rotate_mcp_token()
    assert second != first and store.mcp_token() == second
    assert list(ring.data.values()) == [second]


def test_empty_stored_token_is_replaced(ring: FakeKeyring, store: SecretStore) -> None:
    ring.data[f"HongTerm/{MCP_TOKEN}", MCP_TOKEN] = ""
    assert store.mcp_token()


def test_unreadable_token_is_not_overwritten(ring: FakeKeyring, store: SecretStore) -> None:
    original = store.mcp_token()
    ring.failing = {"get"}
    temporary = SecretStore.with_backend(ring)
    assert temporary.get("x") is None
    token = temporary.mcp_token()
    assert token and token != original and temporary.mcp_token() == token
    ring.failing = set()
    assert store.mcp_token() == original


def test_failed_read_does_not_replace_the_token(ring: FakeKeyring, store: SecretStore) -> None:
    original = store.mcp_token()
    ring.failing = {"get"}
    assert store.mcp_token() == original
    rotated = store.rotate_mcp_token()
    assert store.mcp_token() == rotated != original
    ring.failing = set()
    assert store.mcp_token() == rotated


def test_temporary_token_ends_when_the_backend_recovers(ring: FakeKeyring, store: SecretStore) -> None:
    original = store.mcp_token()
    ring.failing = {"get"}
    restarted = SecretStore.with_backend(ring)
    assert restarted.mcp_token() != original and not restarted.persistent
    ring.failing = set()
    assert restarted.mcp_token() == original and restarted.persistent


def test_only_trusted_system_backends_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.backend

    class Plaintext(FakeKeyring):
        priority = 99

    trusted_type = type("Vault", (FakeKeyring,), {"priority": 1, "__module__": "keyring.backends.Windows"})
    trusted = trusted_type()
    monkeypatch.setattr(keyring.backend, "get_all_keyring", lambda: [Plaintext(), trusted])
    assert module._system_backend() is trusted
    monkeypatch.setattr(keyring.backend, "get_all_keyring", lambda: [Plaintext()])
    assert module._system_backend() is None


def test_broken_keyring_falls_back_to_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.backend

    def broken() -> list[object]:
        raise RuntimeError("no keyring")

    monkeypatch.setattr(keyring.backend, "get_all_keyring", broken)
    store = SecretStore()
    store.set("x", "1")
    assert store.get("x") == "1" and not store.persistent
