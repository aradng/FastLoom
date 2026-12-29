from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aio_pika.connection as aio_pika_conn
import pytest
from aio_pika.exceptions import (
    AMQPConnectionError,
    AuthenticationError,
    ProbableAuthenticationError,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hvac.exceptions import Forbidden, InvalidRequest
from pydantic import ValidationError
from yarl import URL

from fastloom.signals.rabbit.depends import (
    RabbitSubscriber,
    RabbitSubscriptable,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.vault.db import VaultDatabaseLease, VaultSecretsEngine
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import DynamicVaultRoleConfig, VaultRoleConfig
from fastloom.vault.settings import VaultSettings
from tests.vault_helpers import (
    FakeCredentialProvider,
    clear_vault_env,
    dyn_creds,
)


@pytest.fixture(autouse=True)
def _clean_singletons(monkeypatch: pytest.MonkeyPatch):
    clear_vault_env(monkeypatch)
    RabbitSubscriber._topology_connection = None
    RabbitSubscriber._topology_channel = None
    with VaultHandler.unbound(), RabbitSubscriber.unbound():
        try:
            yield
        finally:
            RabbitSubscriber._topology_connection = None
            RabbitSubscriber._topology_channel = None


def test_rabbit_vault_settings_validation() -> None:
    shorthand = RabbitmqSettings.model_validate(
        {
            "RABBIT_URI": "amqp://rabbitmq:5672/",
            "RABBIT_VAULT": "  rabbit-role  ",
        }
    )
    assert DynamicVaultRoleConfig(role="rabbit-role") == shorthand.RABBIT_VAULT

    mapping = RabbitmqSettings.model_validate(
        {
            "RABBIT_URI": "amqp://rabbitmq:5672/",
            "RABBIT_VAULT": {"role": "rabbit-role", "mount": "/rmq/"},
        }
    )
    assert (
        DynamicVaultRoleConfig(role="rabbit-role", mount="rmq")
        == mapping.RABBIT_VAULT
    )

    with pytest.raises(ValidationError):
        RabbitmqSettings.model_validate(
            {
                "RABBIT_URI": "amqp://rabbitmq:5672/",
                "RABBIT_VAULT": {"role": "rabbit-role", "static": True},
            }
        )

    with pytest.raises(ValidationError):
        RabbitmqSettings.model_validate(
            {
                "RABBIT_URI": "amqp://rabbitmq:5672/",
                "RABBIT_VAULT": "   ",
            }
        )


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
            dyn_creds("r:u@1", "p/1?#", "rl1"),
            dyn_creds("ru2", "rp2", "rl2"),
            dyn_creds("ru3", "rp3", "rl3"),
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
            RABBIT_URI="amqp://rabbitmq:5672/custom%2Fvhost",
            RABBIT_VAULT=DynamicVaultRoleConfig(role="rmq-role"),
        )
        subscriber = RabbitSubscriber(rabbit_settings)
        vault_client.secrets.rabbitmq.generate_credentials.assert_not_called()
        conn_cls = subscriber._connection_class
        assert conn_cls is not None
        assert (
            subscriber.router.broker._connection_kwargs["connection_class"]
            is conn_cls
        )

        # Concurrent first-time resolution mints only one Vault lease
        p1, p2 = await asyncio.gather(
            subscriber._get_credentials(),
            subscriber._get_credentials(),
        )
        assert p1 is p2
        assert (
            vault_client.secrets.rabbitmq.generate_credentials.call_count == 1
        )
        assert (
            vault_client.secrets.rabbitmq.generate_credentials.call_args.kwargs[
                "mount_point"
            ]
            == "rabbitmq"
        )

        conn = conn_cls(URL("amqp://rabbitmq:5672/custom%2Fvhost"))
        seen_urls: list[tuple[str | None, str | None, str]] = []

        async def fake_connect(self: Any, _timeout: Any = None) -> None:
            seen_urls.append(
                (self.url.user, self.url.password, self.url.raw_path)
            )
            if len(seen_urls) == 2:
                raise ProbableAuthenticationError("ACCESS_REFUSED")
            if len(seen_urls) == 4:
                raise AuthenticationError("still bad")

        with patch.object(aio_pika_conn.Connection, "connect", fake_connect):
            await conn._RobustConnection__connect_transport()
            assert seen_urls == [("r:u@1", "p/1?#", "/custom%2Fvhost")]

            now[0] = 1031.0
            vault_client.sys.read_lease.side_effect = InvalidRequest("revoked")
            await conn._RobustConnection__connect_transport()
            assert seen_urls == [
                ("r:u@1", "p/1?#", "/custom%2Fvhost"),
                ("r:u@1", "p/1?#", "/custom%2Fvhost"),
                ("ru2", "rp2", "/custom%2Fvhost"),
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

        order: list[str] = []

        async def record_stop() -> None:
            order.append("broker_stop")

        def record_revoke(**kwargs: Any) -> None:
            order.append(f"revoke:{kwargs['lease_id']}")

        vault_client.sys.revoke_lease.side_effect = record_revoke

        with (
            patch.object(
                subscriber.router.broker, "start", new_callable=AsyncMock
            ) as mock_start,
            patch.object(
                subscriber.router.broker, "stop", side_effect=record_stop
            ),
        ):
            app = FastAPI()
            app.include_router(subscriber.router)
            with TestClient(app):
                assert order == []
            assert mock_start.await_count == 1
            assert order == ["broker_stop", "revoke:rl2"]
            fake_topo_ch.close.assert_awaited_once()
            fake_topo_conn.close.assert_awaited_once()

            # Second lifespan cycle restarts broker (no FastStream skip) and
            # resets _closed + loop-bound locks across TestClient event loops
            with TestClient(app):
                assert mock_start.await_count == 2
                fresh = await subscriber._get_credentials()
                assert fresh.get_credentials() == ("ru3", "rp3")
            assert order == [
                "broker_stop",
                "revoke:rl2",
                "broker_stop",
                "revoke:rl3",
            ]

        with pytest.raises(ValueError, match="only support dynamic"):
            VaultDatabaseLease(
                VaultRoleConfig(role="rmq-role", static=True),
                engine=VaultSecretsEngine.RABBITMQ,
            )

        with pytest.raises(ValueError):
            VaultDatabaseLease("rmq-role", engine="invalid-engine")


async def test_rabbit_robust_connection_fails_fast_on_vault_errors() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        vault_client = mock_cls.return_value
        vault_client.secrets.rabbitmq.generate_credentials.side_effect = (
            Forbidden("permission denied")
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        subscriber = RabbitSubscriber(
            RabbitSubscriptable(
                ENVIRONMENT="test",
                PROJECT_NAME="demo",
                RABBIT_URI="amqp://rabbitmq:5672/",
                RABBIT_VAULT=DynamicVaultRoleConfig(
                    role="rmq-role", mount="rmq-custom"
                ),
            )
        )
        conn_cls = subscriber._connection_class
        assert conn_cls is not None
        conn = conn_cls(URL("amqp://rabbitmq:5672/"), fail_fast=True)
        with pytest.raises(AMQPConnectionError) as exc_info:
            await asyncio.wait_for(conn.connect(), timeout=2.0)
        assert isinstance(exc_info.value.__cause__, Forbidden)
        assert (
            vault_client.secrets.rabbitmq.generate_credentials.call_args.kwargs[
                "mount_point"
            ]
            == "rmq-custom"
        )

    with VaultHandler.unbound(), RabbitSubscriber.unbound():
        VaultHandler(VaultSettings())
        subscriber = RabbitSubscriber(
            RabbitSubscriptable(
                ENVIRONMENT="test",
                PROJECT_NAME="demo",
                RABBIT_URI="amqp://rabbitmq:5672/",
                RABBIT_VAULT=DynamicVaultRoleConfig(role="rmq-role"),
            )
        )
        conn_cls = subscriber._connection_class
        assert conn_cls is not None
        conn = conn_cls(URL("amqp://rabbitmq:5672/"), fail_fast=True)
        with pytest.raises(RuntimeError, match="Vault is not enabled"):
            await asyncio.wait_for(conn.connect(), timeout=2.0)


async def test_rabbit_shutdown_race_and_close_error_suppression(
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = threading.Event()
    release = threading.Event()
    minted = FakeCredentialProvider(("ru1", "rp1"))

    def slow_resolve(config: Any, **kwargs: Any) -> FakeCredentialProvider:
        started.set()
        release.wait(timeout=5.0)
        return minted

    subscriber = RabbitSubscriber(
        RabbitSubscriptable(
            ENVIRONMENT="test",
            PROJECT_NAME="demo",
            RABBIT_URI="amqp://rabbitmq:5672/",
            RABBIT_VAULT=DynamicVaultRoleConfig(role="rmq-role"),
        )
    )

    with patch(
        "fastloom.signals.rabbit.depends.resolve_credentials",
        side_effect=slow_resolve,
    ):
        get_task = asyncio.create_task(subscriber._get_credentials())
        await asyncio.to_thread(started.wait, 5.0)
        close_task = asyncio.create_task(subscriber.close_resources())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(AMQPConnectionError, match="closed"):
            await get_task
        await close_task
    assert minted.close_calls == 1
    assert subscriber._credentials is None

    # close_resources logs and suppresses provider.close() failures
    failing = FakeCredentialProvider(("ru2", "rp2"))
    failing.close = AsyncMock(side_effect=RuntimeError("revoke boom"))  # type: ignore[method-assign]
    subscriber._closed = False
    subscriber._credentials = failing
    subscriber._owns_credentials = True
    with caplog.at_level("WARNING"):
        await subscriber.close_resources()
    assert "Failed to close RabbitMQ credential provider" in caplog.text
    assert subscriber._credentials is None


async def test_rabbit_di_credentials_override_vault_and_not_owned() -> None:
    custom = FakeCredentialProvider(
        ("cu", "cp"),
        refreshed=[("cu2", "cp2")],
    )
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        subscriber = RabbitSubscriber(
            RabbitSubscriptable(
                ENVIRONMENT="test",
                PROJECT_NAME="demo",
                RABBIT_URI="amqp://rabbitmq:5672/",
                RABBIT_VAULT=DynamicVaultRoleConfig(role="ignored-role"),
            ),
            credentials=custom,
        )
        conn_cls = subscriber._connection_class
        assert conn_cls is not None
        conn: Any = conn_cls(URL("amqp://rabbitmq:5672/"))
        seen: list[tuple[str | None, str | None]] = []

        async def fake_connect(self: Any, _timeout: Any = None) -> None:
            seen.append((self.url.user, self.url.password))
            if len(seen) == 1:
                raise AuthenticationError("expired")

        with patch.object(aio_pika_conn.Connection, "connect", fake_connect):
            await conn._RobustConnection__connect_transport()

        assert seen == [("cu", "cp"), ("cu2", "cp2")]
        assert custom.auth_errors == [("cu", "cp")]
        mock_cls.return_value.secrets.rabbitmq.generate_credentials.assert_not_called()

        await subscriber.close_resources()
        assert custom.close_calls == 0


def test_rabbit_locks_survive_cross_loop_contention() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        gen = mock_cls.return_value.secrets.rabbitmq.generate_credentials
        gen.side_effect = [
            dyn_creds("u1", "p1", "l1"),
            dyn_creds("u2", "p2", "l2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        subscriber = RabbitSubscriber(
            RabbitSubscriptable(
                ENVIRONMENT="test",
                PROJECT_NAME="demo",
                RABBIT_URI="amqp://rabbitmq:5672/",
                RABBIT_VAULT=DynamicVaultRoleConfig(role="rmq-role"),
            )
        )

        async def _contend_and_close() -> tuple[str, str]:
            subscriber._closed = False
            p1, p2 = await asyncio.gather(
                subscriber._get_credentials(),
                subscriber._get_credentials(),
            )
            assert p1 is p2
            creds = p1.get_credentials()
            await subscriber.close_resources()
            return creds

        assert asyncio.run(_contend_and_close()) == ("u1", "p1")
        assert asyncio.run(_contend_and_close()) == ("u2", "p2")
