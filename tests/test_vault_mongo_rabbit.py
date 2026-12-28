from __future__ import annotations

import os
import signal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aio_pika.connection as aio_pika_conn
import pymongo
import pytest
from aio_pika.exceptions import (
    AuthenticationError,
    ProbableAuthenticationError,
)
from beanie import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hvac.exceptions import InvalidRequest
from pydantic import ValidationError
from yarl import URL

from fastloom.credentials import resolve_credentials
from fastloom.db.healthcheck import check_mongo_connection
from fastloom.db.manager import MongoManager, _AuthFailureListener
from fastloom.db.settings import MongoSettings
from fastloom.db.transactions import MongoTransactionManager, with_transaction
from fastloom.launcher.settings import LauncherSettings
from fastloom.launcher.utils import reload_app, reload_marker_path
from fastloom.signals.rabbit.depends import (
    RabbitSubscriber,
    RabbitSubscriptable,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.vault.db import VaultDatabaseLease
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import VaultRoleConfig
from fastloom.vault.settings import VaultSettings

_VAULT_ENV_VARS = (
    "VAULT_ADDR",
    "VAULT_TOKEN",
    "VAULT_TOKEN_FILE",
    "VAULT_ROLE_ID",
    "VAULT_SECRET_ID",
    "VAULT_NAMESPACE",
    "VAULT_SECRET_PATH",
    "VAULT_VERIFY",
    "VAULT_DB_MOUNT",
    "VAULT_RABBIT_MOUNT",
    "FASTLOOM_GRANIAN_PID",
    "FASTLOOM_RELOAD_GEN",
)


class _SampleDoc(Document):
    name: str

    class Settings:
        name = "sample_docs"


def _dyn_creds(
    username: str, password: str, lease_id: str, ttl: int = 3600
) -> dict[str, object]:
    return {
        "data": {"username": username, "password": password},
        "lease_id": lease_id,
        "lease_duration": ttl,
        "renewable": True,
    }


def _fake_mongo_client(label: str) -> MagicMock:
    client = MagicMock(name=f"mongo_client_{label}")
    client.label = label
    client.close = AsyncMock()
    client.admin.command = AsyncMock(return_value={"ok": 1})
    db = MagicMock(name=f"mongo_db_{label}")
    db.label = label
    db.__getitem__.side_effect = lambda name: SimpleNamespace(
        db=label, name=name
    )
    client.__getitem__.return_value = db
    session = MagicMock()
    session.start_transaction = AsyncMock()
    session.commit_transaction = AsyncMock()
    session.abort_transaction = AsyncMock()
    session.end_session = AsyncMock()
    client.start_session.return_value = session
    return client


@pytest.fixture(autouse=True)
async def _clean_singletons(monkeypatch: pytest.MonkeyPatch):
    for var in _VAULT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    RabbitSubscriber._topology_connection = None
    RabbitSubscriber._topology_channel = None
    with (
        VaultHandler.unbound(),
        MongoManager.unbound(),
        RabbitSubscriber.unbound(),
    ):
        try:
            yield
        finally:
            await MongoManager.close()
            RabbitSubscriber._topology_connection = None
            RabbitSubscriber._topology_channel = None


def test_mongo_rabbit_launcher_settings_and_credential_registry() -> None:
    mongo_shorthand = MongoSettings.model_validate(
        {
            "MONGO_URI": "mongodb://mongo:27017/?authSource=admin",
            "MONGO_DATABASE": "app",
            "MONGO_VAULT": " mongo-role ",
        }
    )
    assert VaultRoleConfig(role="mongo-role") == mongo_shorthand.MONGO_VAULT

    launcher = LauncherSettings(
        WORKERS_LIFETIME=1800, RESPAWN_INTERVAL=5.0, WORKERS_KILL_TIMEOUT=15
    )
    assert launcher.WORKERS_LIFETIME == 1800
    assert launcher.RESPAWN_INTERVAL == 5.0
    assert launcher.WORKERS_KILL_TIMEOUT == 15
    with pytest.raises(ValidationError):
        LauncherSettings(WORKERS_LIFETIME=59)
    with pytest.raises(ValidationError):
        LauncherSettings(RESPAWN_INTERVAL=-1.0)
    with pytest.raises(ValidationError):
        LauncherSettings(WORKERS_KILL_TIMEOUT=0)

    rabbit_shorthand = RabbitmqSettings.model_validate(
        {
            "RABBIT_URI": "amqp://rabbitmq:5672/",
            "RABBIT_VAULT": {"role": "rabbit-role", "mount": "/rmq/"},
        }
    )
    assert (
        VaultRoleConfig(role="rabbit-role", mount="rmq")
        == rabbit_shorthand.RABBIT_VAULT
    )
    with pytest.raises(ValidationError, match="dynamic"):
        RabbitmqSettings.model_validate(
            {
                "RABBIT_URI": "amqp://rabbitmq:5672/",
                "RABBIT_VAULT": {"role": "rabbit-role", "static": True},
            }
        )

    assert resolve_credentials(None) is None
    with pytest.raises(TypeError, match="No credential provider registered"):
        resolve_credentials(object())


def test_reload_app_gating_and_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    ppid = os.getppid()
    try:
        with patch("fastloom.launcher.utils.os.kill") as mock_kill:
            assert reload_app() is False
            mock_kill.assert_not_called()

            monkeypatch.setenv("FASTLOOM_GRANIAN_PID", "not-a-pid")
            assert reload_app() is False
            mock_kill.assert_not_called()

            monkeypatch.setenv("FASTLOOM_GRANIAN_PID", str(ppid + 999))
            assert reload_app() is False
            mock_kill.assert_not_called()

            monkeypatch.setenv("FASTLOOM_GRANIAN_PID", str(ppid))
            monkeypatch.setenv("FASTLOOM_RELOAD_GEN", "0")
            assert reload_app() is True
            mock_kill.assert_called_once_with(ppid, signal.SIGHUP)

            # Second worker in the same generation is deduplicated atomically
            assert reload_app() is False
            mock_kill.assert_called_once_with(ppid, signal.SIGHUP)

            # Next generation can trigger reload again
            monkeypatch.setenv("FASTLOOM_RELOAD_GEN", "1")
            assert reload_app() is True
            assert mock_kill.call_count == 2
    finally:
        for gen in ("0", "1"):
            reload_marker_path(ppid, gen).unlink(missing_ok=True)


async def test_mongo_manager_vault_lifecycle_reuse_and_sighup_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    created: list[tuple[str, str | None, str | None, list[Any]]] = []
    client1 = _fake_mongo_client("c1")

    async def fake_get_client(
        mongo_uri: str,
        *,
        username: str | None = None,
        password: str | None = None,
        event_listeners: list[Any] | None = None,
    ) -> MagicMock:
        created.append((mongo_uri, username, password, event_listeners or []))
        return client1

    monkeypatch.setattr(
        "fastloom.db.manager.get_mongo_client", fake_get_client
    )
    init_mock = AsyncMock()
    monkeypatch.setattr("fastloom.db.manager.init_beanie", init_mock)

    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        vault_client = mock_cls.return_value
        vault_client.secrets.database.generate_credentials.side_effect = [
            _dyn_creds("mu1", "mp1", "ml1"),
            _dyn_creds("mu2", "mp2", "ml2"),
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=30.0,
            )
        )
        settings = MongoSettings(
            MONGO_URI="mongodb://mongo:27017/?authSource=admin",
            MONGO_DATABASE="app",
            MONGO_VAULT=VaultRoleConfig(role="mongo-role"),
        )
        reload_hook = MagicMock(return_value=True)

        async with MongoManager.lifespan(
            settings, [_SampleDoc], on_auth_failure=reload_hook
        ) as mgr:
            assert created[0][1:3] == ("mu1", "mp1")
            init_mock.assert_awaited_once()

            await check_mongo_connection(settings.MONGO_URI)
            client1.admin.command.assert_awaited_once_with("ping")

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

            listener = created[0][3][0]
            assert isinstance(listener, _AuthFailureListener)
            listener.started(MagicMock())
            assert mgr._recovery_task is None

            none_failed = MagicMock()
            none_failed.failure = None
            listener.failed(none_failed)
            vault_client.sys.read_lease.assert_not_called()

            # Valid lease: unrelated permission error (code 13) must not reload
            vault_client.sys.read_lease.return_value = {"data": {"id": "ml1"}}
            perm_err = MagicMock()
            perm_err.failure = {"code": 13, "errmsg": "not authorized"}
            listener.failed(perm_err)
            assert mgr._recovery_task is not None
            assert await mgr._recovery_task is False
            reload_hook.assert_not_called()

            # Revoked lease: triggers one-shot SIGHUP reload
            now[0] = 1031.0
            vault_client.sys.read_lease.side_effect = InvalidRequest("revoked")
            auth_err = MagicMock()
            auth_err.failure = {"code": 18, "errmsg": "auth failed"}
            listener.failed(auth_err)
            assert mgr._recovery_task is not None
            assert await mgr._recovery_task is True
            reload_hook.assert_called_once_with()

            # Subsequent failures are suppressed once reload is triggered
            listener.failed(auth_err)
            reload_hook.assert_called_once_with()

        assert MongoManager.is_initialized() is False
        client1.close.assert_awaited_once()
        assert [
            c.kwargs["lease_id"]
            for c in vault_client.sys.revoke_lease.call_args_list
        ] == ["ml2"]


async def test_mongo_manager_di_and_init_rollback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    c1 = _fake_mongo_client("c1")
    c2 = _fake_mongo_client("c2")
    queue = [c1, c2]

    async def fake_get_client(*_a: Any, **_kw: Any) -> MagicMock:
        return queue.pop(0)

    monkeypatch.setattr(
        "fastloom.db.manager.get_mongo_client", fake_get_client
    )

    custom_provider = MagicMock()
    custom_provider.get_credentials.return_value = ("du1", "dp1")
    custom_provider.get_credentials_async = AsyncMock(
        return_value=("du1", "dp1")
    )
    custom_provider.on_auth_error = AsyncMock(
        side_effect=RuntimeError("provider boom")
    )
    custom_provider.close_sync = MagicMock()
    custom_provider.close = AsyncMock()

    plain_settings = MongoSettings(
        MONGO_URI="mongodb://mongo:27017/?authSource=admin",
        MONGO_DATABASE="app",
    )

    async with MongoManager.lifespan(
        plain_settings, credentials=custom_provider
    ) as mgr:
        with caplog.at_level("WARNING"):
            assert await mgr._handle_auth_failure() is False
        assert "credential verification failed" in caplog.text

    c1.close.assert_awaited_once()
    custom_provider.close.assert_not_awaited()

    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        vault_client = mock_cls.return_value
        vault_client.secrets.database.generate_credentials.return_value = (
            _dyn_creds("mu3", "mp3", "ml3")
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        vault_settings = MongoSettings(
            MONGO_URI="mongodb://mongo:27017/?authSource=admin",
            MONGO_DATABASE="app",
            MONGO_VAULT=VaultRoleConfig(role="mongo-role"),
        )
        monkeypatch.setattr(
            "fastloom.db.manager.init_beanie",
            AsyncMock(side_effect=RuntimeError("init boom")),
        )
        with pytest.raises(RuntimeError, match="init boom"):
            await MongoManager.start(vault_settings, [_SampleDoc])
        assert MongoManager.is_initialized() is False
        c2.close.assert_awaited_once()
        vault_client.sys.revoke_lease.assert_called_once_with(lease_id="ml3")


async def test_mongo_transaction_manager_cleanup_on_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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


async def test_rabbit_vault_lazy_lease_reconnect_topology_and_lifespan() -> (
    None
):
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        vault_client = mock_cls.return_value
        vault_client.secrets.rabbitmq.generate_credentials.side_effect = [
            _dyn_creds("ru1", "rp1", "rl1"),
            _dyn_creds("ru2", "rp2", "rl2"),
            _dyn_creds("ru3", "rp3", "rl3"),
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=30.0,
            )
        )

        rabbit_settings = RabbitSubscriptable(
            ENVIRONMENT="test",
            PROJECT_NAME="demo",
            RABBIT_URI="amqp://rabbitmq:5672/",
            RABBIT_VAULT=VaultRoleConfig(role="rmq-role", mount="rmq-custom"),
        )
        subscriber = RabbitSubscriber(rabbit_settings)
        vault_client.secrets.rabbitmq.generate_credentials.assert_not_called()
        conn_cls = subscriber._connection_class
        assert conn_cls is not None
        assert (
            subscriber.router.broker._connection_kwargs["connection_class"]
            is conn_cls
        )

        conn = conn_cls(URL("amqp://rabbitmq:5672/"))
        seen_urls: list[tuple[str | None, str | None]] = []

        async def fake_connect(self: Any, _timeout: Any = None) -> None:
            seen_urls.append((self.url.user, self.url.password))
            if len(seen_urls) == 2:
                raise ProbableAuthenticationError("ACCESS_REFUSED")
            if len(seen_urls) == 4:
                raise AuthenticationError("still bad")

        with patch.object(aio_pika_conn.Connection, "connect", fake_connect):
            await conn._RobustConnection__connect_transport()
            assert seen_urls == [("ru1", "rp1")]
            assert (
                vault_client.secrets.rabbitmq.generate_credentials.call_args.kwargs[
                    "mount_point"
                ]
                == "rmq-custom"
            )

            now[0] = 1031.0
            vault_client.sys.read_lease.side_effect = InvalidRequest("revoked")
            await conn._RobustConnection__connect_transport()
            assert seen_urls == [
                ("ru1", "rp1"),
                ("ru1", "rp1"),
                ("ru2", "rp2"),
            ]

            vault_client.sys.read_lease.side_effect = None
            vault_client.sys.read_lease.return_value = {"data": {"id": "rl2"}}
            now[0] = 1062.0
            with pytest.raises(AuthenticationError, match="still bad"):
                await conn._RobustConnection__connect_transport()

        fake_topo_conn = MagicMock()
        fake_topo_conn.is_closed = False
        fake_topo_conn.close = AsyncMock()
        fake_topo_ch = MagicMock()
        fake_topo_ch.is_closed = False
        fake_topo_ch.close = AsyncMock()
        fake_topo_conn.channel = AsyncMock(return_value=fake_topo_ch)

        with patch(
            "aio_pika.connect_robust", new_callable=AsyncMock
        ) as mock_cr:
            mock_cr.return_value = fake_topo_conn
            ch = await RabbitSubscriber._get_topology_channel()
            assert ch is fake_topo_ch
            assert mock_cr.call_args.kwargs["connection_class"] is conn_cls

        with (
            patch.object(
                subscriber.router.broker, "start", new_callable=AsyncMock
            ),
            patch.object(
                subscriber.router.broker, "stop", new_callable=AsyncMock
            ) as mock_stop,
        ):
            app = FastAPI()
            app.include_router(subscriber.router)
            with TestClient(app):
                vault_client.sys.revoke_lease.assert_not_called()
            mock_stop.assert_awaited_once()
            fake_topo_ch.close.assert_awaited_once()
            fake_topo_conn.close.assert_awaited_once()
            vault_client.sys.revoke_lease.assert_called_once_with(
                lease_id="rl2"
            )

        with pytest.raises(ValueError, match="only support dynamic"):
            VaultDatabaseLease(
                VaultRoleConfig(role="rmq-role", static=True),
                engine="rabbitmq",
            )

        custom_provider = MagicMock()
        custom_provider.get_credentials.return_value = ("cu", "cp")
        custom_provider.get_credentials_async = AsyncMock(
            return_value=("cu", "cp")
        )
        custom_provider.on_auth_error = AsyncMock(return_value=None)
        custom_provider.close_sync = MagicMock()
        custom_provider.close = AsyncMock()
        plain_rabbit = RabbitSubscriptable(
            ENVIRONMENT="test",
            PROJECT_NAME="demo",
            RABBIT_URI="amqp://rabbitmq:5672/",
        )
        di_sub = RabbitSubscriber(plain_rabbit, credentials=custom_provider)
        await di_sub.close_resources()
        custom_provider.close.assert_not_awaited()
