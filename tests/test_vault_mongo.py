from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pymongo
import pytest
from beanie import Document
from hvac.exceptions import InvalidRequest
from pydantic import ValidationError
from pymongo.monitoring import (
    CommandFailedEvent,
    CommandStartedEvent,
    CommandSucceededEvent,
)

from fastloom.db.healthcheck import (
    MongoConnectionError,
    check_mongo_connection,
)
from fastloom.db.lifehooks import (
    _AuthFailureListener,
    close_db,
    destroy_db,
    get_active_mongo_client,
    get_mongo_client,
    init_db,
)
from fastloom.db.settings import MongoSettings
from fastloom.db.transactions import MongoTransactionManager, with_transaction
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import VaultRoleConfig
from fastloom.vault.settings import VaultSettings
from tests.vault_helpers import (
    FakeCredentialProvider,
    clear_vault_env,
    dyn_creds,
)


class _SampleDoc(Document):
    name: str

    class Settings:
        name = "sample_docs"


def _fake_mongo_client(label: str) -> MagicMock:
    client = MagicMock(name=f"mongo_client_{label}")
    client.label = label
    client.close = AsyncMock()
    client.admin.command = AsyncMock(
        return_value={
            "ok": 1,
            "authInfo": {"authenticatedUsers": [{"user": "u", "db": "admin"}]},
        }
    )
    client.drop_database = AsyncMock()
    db = MagicMock(name=f"mongo_db_{label}")
    db.label = label
    db.drop_collection = AsyncMock()
    db.__getitem__.side_effect = lambda name: SimpleNamespace(
        db=label, name=name
    )
    client.__getitem__.return_value = db
    session = MagicMock()
    session.in_transaction = True
    session.start_transaction = AsyncMock()
    session.commit_transaction = AsyncMock()
    session.abort_transaction = AsyncMock()
    session.end_session = AsyncMock()
    client.start_session.return_value = session
    return client


def _failed_event(failure: dict[str, Any]) -> CommandFailedEvent:
    return CommandFailedEvent(
        duration=timedelta(milliseconds=1),
        failure=failure,
        command_name="find",
        request_id=1,
        connection_id=("127.0.0.1", 27017),
        operation_id=1,
    )


@pytest.fixture(autouse=True)
async def _clean_state(monkeypatch: pytest.MonkeyPatch):
    clear_vault_env(monkeypatch)
    with VaultHandler.unbound():
        try:
            yield
        finally:
            await close_db()


def test_mongo_settings_vault_validation() -> None:
    shorthand = MongoSettings.model_validate(
        {
            "MONGO_URI": "mongodb://mongo:27017/?authSource=admin",
            "MONGO_DATABASE": "app",
            "MONGO_VAULT": " mongo-role ",
        }
    )
    assert VaultRoleConfig(role="mongo-role") == shorthand.MONGO_VAULT

    static_cfg = MongoSettings.model_validate(
        {
            "MONGO_URI": "mongodb://mongo:27017/?authSource=admin",
            "MONGO_DATABASE": "app",
            "MONGO_VAULT": {
                "role": "mongo-static",
                "static": True,
                "mount": "/db-mongo/",
            },
        }
    )
    assert (
        VaultRoleConfig(role="mongo-static", static=True, mount="db-mongo")
        == static_cfg.MONGO_VAULT
    )

    for bad in ("", {"mount": "../sys"}):
        with pytest.raises(ValidationError):
            MongoSettings.model_validate(
                {
                    "MONGO_URI": "mongodb://mongo:27017/?authSource=admin",
                    "MONGO_DATABASE": "app",
                    "MONGO_VAULT": bad,
                }
            )


async def test_get_mongo_client_applies_credentials_and_listeners() -> None:
    listener = _AuthFailureListener(
        FakeCredentialProvider(), ("mu1", "mp1"), lambda: False
    )
    client = await get_mongo_client(
        "mongodb://old:pw@127.0.0.1:27017/?authSource=admin",
        username="mu1",
        password="mp1",
        event_listeners=[listener],
    )
    try:
        creds = client.options.pool_options._credentials
        assert creds is not None
        assert creds.username == "mu1"
        assert creds.password == "mp1"
        assert creds.source == "admin"
        assert listener in client.options.event_listeners
    finally:
        await client.close()


async def test_mongo_init_close_reuse_and_sighup_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    created: list[tuple[str, str | None, str | None, list[Any]]] = []
    client1 = _fake_mongo_client("c1")
    client2 = _fake_mongo_client("c2")
    queue = [client1, client2]

    async def fake_get_client(
        mongo_uri: str,
        *,
        username: str | None = None,
        password: str | None = None,
        event_listeners: list[Any] | None = None,
    ) -> MagicMock:
        created.append((mongo_uri, username, password, event_listeners or []))
        return queue.pop(0)

    monkeypatch.setattr(
        "fastloom.db.lifehooks.get_mongo_client", fake_get_client
    )
    init_mock = AsyncMock()
    monkeypatch.setattr("beanie.init_beanie", init_mock)

    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        vault_client = mock_cls.return_value
        vault_client.secrets.database.generate_credentials.side_effect = [
            dyn_creds("mu1", "mp1", "ml1"),
            dyn_creds("mu2", "mp2", "ml2"),
            dyn_creds("mu3", "mp3", "ml3"),
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=30.0,
            )
        )
        uri = "mongodb://mongo:27017/?authSource=admin"
        reload_hook = MagicMock(return_value=True)

        await init_db(
            "app",
            [_SampleDoc],
            uri,
            credentials=VaultRoleConfig(role="mongo-role"),
            on_auth_failure=reload_hook,
        )
        assert created[0][1:3] == ("mu1", "mp1")
        assert get_active_mongo_client(uri) is client1
        init_mock.assert_awaited_once()

        await check_mongo_connection(uri)
        client1.admin.command.assert_awaited_once_with("connectionStatus")

        # Dropped dynamic user: empty authenticatedUsers fails healthcheck
        # and triggers auth-failure recovery
        client1.admin.command.return_value = {
            "ok": 1,
            "authInfo": {"authenticatedUsers": []},
        }
        vault_client.sys.read_lease.return_value = {"data": {"id": "ml1"}}
        with pytest.raises(
            MongoConnectionError, match="no longer authenticated"
        ):
            await check_mongo_connection(uri)
        listener = created[0][3][0]
        assert isinstance(listener, _AuthFailureListener)
        assert listener._task is not None
        assert await listener._task is False
        reload_hook.assert_not_called()
        client1.admin.command.return_value = {
            "ok": 1,
            "authInfo": {
                "authenticatedUsers": [{"user": "mu1", "db": "admin"}]
            },
        }

        # destroy_db reuses active client without closing it
        await destroy_db("app", [], uri, drop_database=True)
        client1.drop_database.assert_awaited_once_with("app")
        client1.close.assert_not_awaited()

        other_client = _fake_mongo_client("other")
        other_client.__aenter__ = AsyncMock(return_value=other_client)
        other_client.__aexit__ = AsyncMock(return_value=None)
        monkeypatch.setattr(
            pymongo, "AsyncMongoClient", lambda *a, **kw: other_client
        )
        await check_mongo_connection("mongodb://other:27017")
        other_client.admin.command.assert_awaited_once_with("ping")

        async with MongoTransactionManager() as session:
            assert session is client1.start_session.return_value
        client1.close.assert_not_awaited()

        listener = created[0][3][0]
        assert isinstance(listener, _AuthFailureListener)
        listener.started(
            CommandStartedEvent(
                {"find": "x"}, "app", 1, ("127.0.0.1", 27017), 1
            )
        )
        listener.succeeded(
            CommandSucceededEvent(
                timedelta(milliseconds=1),
                {"ok": 1},
                "find",
                1,
                ("127.0.0.1", 27017),
                1,
            )
        )
        # Non-auth error code is ignored
        listener._task = None
        listener.failed(_failed_event({"ok": 0, "code": 11000}))
        assert listener._task is None

        # Valid lease: unrelated code 13 must not trigger reload
        now[0] = 1031.0
        vault_client.sys.read_lease.return_value = {"data": {"id": "ml1"}}
        listener.failed(_failed_event({"ok": 0, "code": 13}))
        assert listener._task is not None
        assert await listener._task is False
        reload_hook.assert_not_called()

        # Revoked lease: triggers one-shot reload
        now[0] = 1062.0
        vault_client.sys.read_lease.side_effect = InvalidRequest("revoked")
        listener.failed(_failed_event({"ok": 0, "code": 18}))
        assert listener._task is not None
        assert await listener._task is True
        reload_hook.assert_called_once_with()

        # Subsequent failures are suppressed once triggered
        listener.failed(_failed_event({"ok": 0, "code": 18}))
        reload_hook.assert_called_once_with()

        # Re-entrant init_db closes previous client & revokes previous lease
        await init_db(
            "app",
            [],
            uri,
            credentials=VaultRoleConfig(role="mongo-role"),
            on_auth_failure=reload_hook,
        )
        client1.close.assert_awaited_once()
        assert [
            c.kwargs["lease_id"]
            for c in vault_client.sys.revoke_lease.call_args_list
        ] == ["ml2"]

        await close_db()
        assert get_active_mongo_client() is None
        client2.close.assert_awaited_once()
        assert [
            c.kwargs["lease_id"]
            for c in vault_client.sys.revoke_lease.call_args_list
        ] == ["ml2", "ml3"]


async def test_mongo_di_cancellation_and_init_rollback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    c1 = _fake_mongo_client("c1")
    c2 = _fake_mongo_client("c2")
    c3 = _fake_mongo_client("c3")
    queue = [c1, c2, c3]
    listeners: list[_AuthFailureListener] = []

    async def fake_get_client(
        *_a: Any, event_listeners: list[Any] | None = None, **_kw: Any
    ) -> MagicMock:
        if event_listeners:
            listeners.extend(event_listeners)
        return queue.pop(0)

    monkeypatch.setattr(
        "fastloom.db.lifehooks.get_mongo_client", fake_get_client
    )

    # Provider error logs warning; callback error does not latch _triggered
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowProvider(FakeCredentialProvider):
        async def on_auth_error(
            self, failed_username: str, failed_password: str
        ):
            started.set()
            await release.wait()
            return ("du2", "dp2")

    slow_provider = _SlowProvider(("du1", "dp1"))
    await init_db(
        "app",
        [],
        "mongodb://mongo:27017/?authSource=admin",
        credentials=slow_provider,
    )
    listeners[0].failed(_failed_event({"ok": 0, "code": 18}))
    await started.wait()
    # Second failure while in-flight does not spawn a second task
    first_task = listeners[0]._task
    listeners[0].failed(_failed_event({"ok": 0, "code": 18}))
    assert listeners[0]._task is first_task
    # close_db() cancels the in-flight recovery task cleanly
    await close_db()
    assert first_task is not None and first_task.done()
    c1.close.assert_awaited_once()
    assert slow_provider.close_calls == 0

    # Rollback on init_beanie failure: DI provider is not closed
    di_provider = FakeCredentialProvider(("du1", "dp1"))
    monkeypatch.setattr(
        "beanie.init_beanie",
        AsyncMock(side_effect=RuntimeError("init boom")),
    )
    with pytest.raises(RuntimeError, match="init boom"):
        await init_db(
            "app",
            [_SampleDoc],
            "mongodb://mongo:27017/?authSource=admin",
            credentials=di_provider,
        )
    c2.close.assert_awaited_once()
    assert di_provider.close_calls == 0

    # Rollback on init_beanie failure: owned Vault lease IS revoked
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        vault_client = mock_cls.return_value
        vault_client.secrets.database.generate_credentials.return_value = (
            dyn_creds("mu3", "mp3", "ml3")
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        with pytest.raises(RuntimeError, match="init boom"):
            await init_db(
                "app",
                [_SampleDoc],
                "mongodb://mongo:27017/?authSource=admin",
                credentials=VaultRoleConfig(role="mongo-role"),
            )
        assert get_active_mongo_client() is None
        c3.close.assert_awaited_once()
        vault_client.sys.revoke_lease.assert_called_once_with(lease_id="ml3")


async def test_mongo_healthcheck_and_transaction_error_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(MongoConnectionError, match="no mongo_uri"):
        await check_mongo_connection()

    plain = _fake_mongo_client("plain")
    monkeypatch.setattr(
        "fastloom.db.lifehooks.get_mongo_client",
        AsyncMock(return_value=plain),
    )
    await init_db("app", [], "mongodb://plain:27017")
    await check_mongo_connection("mongodb://plain:27017")
    plain.admin.command.assert_awaited_once_with("ping")
    await close_db()

    with pytest.raises(RuntimeError, match="no mongo_uri"):
        async with MongoTransactionManager():
            pass

    owned = _fake_mongo_client("owned")
    owned.start_session.return_value.commit_transaction = AsyncMock(
        side_effect=RuntimeError("commit boom")
    )
    monkeypatch.setattr(
        "fastloom.db.transactions.get_mongo_client",
        AsyncMock(return_value=owned),
    )

    @with_transaction("mongodb://localhost:27017")
    async def _op(session: Any) -> Any:
        return session

    with pytest.raises(RuntimeError, match="commit boom"):
        await _op()
    owned.start_session.return_value.end_session.assert_awaited_once()
    owned.close.assert_awaited_once()

    # Already-aborted session must not mask original exception
    already_aborted = _fake_mongo_client("aborted")
    already_aborted.start_session.return_value.in_transaction = False
    monkeypatch.setattr(
        "fastloom.db.transactions.get_mongo_client",
        AsyncMock(return_value=already_aborted),
    )
    with pytest.raises(ValueError, match="caller error"):
        async with MongoTransactionManager("mongodb://localhost:27017"):
            raise ValueError("caller error")
    already_aborted.start_session.return_value.abort_transaction.assert_not_awaited()
    already_aborted.start_session.return_value.end_session.assert_awaited_once()
    already_aborted.close.assert_awaited_once()
