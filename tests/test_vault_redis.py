from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hvac.exceptions import InvalidRequest
from pydantic import ValidationError
from redis.asyncio import Redis as AsyncRedis
from redis.asyncio.connection import Connection as AsyncConnection
from redis.exceptions import AuthenticationError, ConnectionError

import fastloom.cache.http as http
from fastloom.cache.credentials import (
    RedisCredentialProvider,
    _CredentialConnection,
    _CredentialSSLConnection,
    build_credential_redis_pool,
    strip_redis_url_credentials,
)
from fastloom.cache.healthcheck import (
    RedisConnectionError,
    check_redis_connection,
)
from fastloom.cache.http import setup_http_cache
from fastloom.cache.lifehooks import RedisHandler
from fastloom.cache.settings import RedisSettings
from fastloom.observability.settings import ObservabilitySettings
from fastloom.vault.db import VaultDatabaseLease
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import VaultRoleConfig
from fastloom.vault.settings import VaultSettings
from tests.vault_helpers import (
    FakeCredentialProvider,
    clear_vault_env,
    dyn_creds,
)


@pytest.fixture(autouse=True)
def _clean_singletons(monkeypatch: pytest.MonkeyPatch):
    clear_vault_env(monkeypatch)
    http_settings = http.get_settings()
    orig_url = http_settings.url
    orig_max = http_settings.max_connections
    orig_prefix = http_settings.prefix
    with VaultHandler.unbound(), RedisHandler.unbound():
        try:
            yield
        finally:
            http_settings.url = orig_url
            http_settings.max_connections = orig_max
            http_settings.prefix = orig_prefix


class _MiniRespServer:
    def __init__(self, valid_creds: set[tuple[str, str]]) -> None:
        self.valid_creds = set(valid_creds)
        self.auth_log: list[tuple[str, str]] = []
        self.connections = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _read_command(
        self, reader: asyncio.StreamReader
    ) -> list[str] | None:
        header = await reader.readline()
        if not header or not header.startswith(b"*"):
            return None
        argc = int(header[1:].strip())
        args: list[str] = []
        for _ in range(argc):
            bulk = await reader.readline()
            length = int(bulk[1:].strip())
            payload = await reader.readexactly(length + 2)
            args.append(payload[:-2].decode())
        return args

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        self._writers.add(writer)
        authed = False
        try:
            while (cmd := await self._read_command(reader)) is not None:
                op = cmd[0].upper()
                if op == "HELLO":
                    if len(cmd) >= 5 and cmd[2].upper() == "AUTH":
                        pair = (cmd[3], cmd[4])
                        self.auth_log.append(pair)
                        if pair in self.valid_creds:
                            authed = True
                            writer.write(b"%1\r\n$5\r\nproto\r\n:3\r\n")
                        else:
                            writer.write(b"-WRONGPASS invalid credentials\r\n")
                    else:
                        writer.write(b"%1\r\n$5\r\nproto\r\n:3\r\n")
                elif op == "AUTH":
                    pair = (cmd[1], cmd[2])
                    self.auth_log.append(pair)
                    if pair in self.valid_creds:
                        authed = True
                        writer.write(b"+OK\r\n")
                    else:
                        writer.write(b"-WRONGPASS invalid credentials\r\n")
                elif not authed:
                    writer.write(b"-NOAUTH Authentication required\r\n")
                elif op == "PING":
                    writer.write(b"+PONG\r\n")
                else:
                    writer.write(b"+OK\r\n")
                await writer.drain()
        finally:
            self._writers.discard(writer)
            writer.close()
            await writer.wait_closed()


def test_redis_settings_vault_validation() -> None:
    for bad in ("", "   ", {"static": True}, {"role": "r", "mount": "../sys"}):
        with pytest.raises(ValidationError):
            RedisSettings.model_validate({"REDIS_VAULT": bad})
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_HEALTH_CHECK_INTERVAL=-1)

    assert (
        RedisSettings(
            REDIS_HEALTH_CHECK_INTERVAL=0
        ).REDIS_HEALTH_CHECK_INTERVAL
        == 0
    )
    shorthand = RedisSettings.model_validate({"REDIS_VAULT": " redis-role "})
    assert VaultRoleConfig(role="redis-role") == shorthand.REDIS_VAULT
    valid = RedisSettings.model_validate(
        {
            "REDIS_URL": "redis://redis:6379/0",
            "REDIS_VAULT": {
                "role": " redis-role ",
                "static": True,
                "mount": "/db-redis/",
            },
            "REDIS_HEALTH_CHECK_INTERVAL": 15,
        }
    )
    assert (
        VaultRoleConfig(role="redis-role", static=True, mount="db-redis")
        == valid.REDIS_VAULT
    )
    assert valid.REDIS_HEALTH_CHECK_INTERVAL == 15


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("redis://redis:6379/0", "redis://redis:6379/0"),
        ("redis://user:pw@redis/0", "redis://redis/0"),
        ("redis://redis:6379/0?password=pw", "redis://redis:6379/0"),
        (
            "redis://user:secret@redis:6379/1?ssl_cert_reqs=none",
            "redis://redis:6379/1?ssl_cert_reqs=none",
        ),
        (
            "rediss://:secret@[::1]:6380/0?password=pw&username=u&db=2",
            "rediss://[::1]:6380/0?db=2",
        ),
        (
            "redis://redis:6379/0?password=pw&ssl=",
            "redis://redis:6379/0?ssl=",
        ),
    ],
)
def test_strip_redis_url_credentials(raw: str, expected: str) -> None:
    assert strip_redis_url_credentials(raw) == expected


@pytest.mark.parametrize(
    ("url", "expected_cls"),
    [
        ("redis://u:p@host:6379/0", _CredentialConnection),
        ("rediss://u:p@host:6379/0", _CredentialSSLConnection),
    ],
)
def test_build_credential_redis_pool_selects_scheme_class(
    url: str, expected_cls: type
) -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        gen = mock_cls.return_value.secrets.database.generate_credentials
        gen.return_value = dyn_creds("u1", "p1", "l1")
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("redis-role")
        pool = build_credential_redis_pool(url, lease)
        conn = pool.make_connection()
        assert isinstance(conn, expected_cls)
        assert isinstance(conn.credential_provider, RedisCredentialProvider)


async def test_real_tcp_redis_connect_rotation_and_revocation_recovery() -> (
    None
):
    server = _MiniRespServer({("u1", "p1")})
    await server.start()
    now = [1000.0]
    try:
        with (
            patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
            patch(
                "fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]
            ),
        ):
            client = mock_cls.return_value
            client.secrets.database.generate_credentials.side_effect = [
                dyn_creds("u1", "p1", "l1"),
                dyn_creds("u2", "p2", "l2"),
                dyn_creds("u3", "p3", "l3"),
            ]
            VaultHandler(
                VaultSettings(
                    VAULT_ADDR="http://vault-proxy:8200",
                    VAULT_DB_FAILURE_BACKOFF=30.0,
                )
            )
            lease = VaultDatabaseLease("redis-role")
            pool = build_credential_redis_pool(
                f"redis://127.0.0.1:{server.port}/0", lease
            )
            redis = AsyncRedis(connection_pool=pool)
            try:
                assert await redis.ping() is True
                assert server.connections == 1
                assert server.auth_log == [("u1", "p1")]

                server.valid_creds.add(("u2", "p2"))
                now[0] = 3000.0
                await pool.disconnect()
                assert await redis.ping() is True
                assert server.connections == 2
                assert server.auth_log == [("u1", "p1"), ("u2", "p2")]

                server.valid_creds.clear()
                server.valid_creds.add(("u3", "p3"))
                await pool.disconnect()
                client.sys.read_lease.side_effect = InvalidRequest("revoked")
                now[0] = 3031.0
                assert await redis.ping() is True
                assert server.connections == 4
                assert server.auth_log[-2:] == [("u2", "p2"), ("u3", "p3")]
            finally:
                await redis.aclose()
                await pool.aclose()
    finally:
        await server.stop()


async def test_connect_check_health_valid_lease_and_passthrough() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.return_value = dyn_creds(
            "u1", "p1", "l1"
        )
        client.sys.read_lease.return_value = {"data": {"id": "l1"}}
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("redis-role")
        provider = RedisCredentialProvider(lease)

        conn = _CredentialConnection(credential_provider=provider)
        with (
            patch.object(
                AsyncConnection,
                "connect_check_health",
                new_callable=AsyncMock,
                side_effect=AuthenticationError("WRONGPASS"),
            ),
            pytest.raises(AuthenticationError),
        ):
            await conn.connect_check_health(check_health=False)
        assert conn.credential_provider is provider
        assert client.secrets.database.generate_credentials.call_count == 1

        plain_conn = _CredentialConnection()
        with patch.object(
            AsyncConnection, "connect_check_health", new_callable=AsyncMock
        ) as mock_super:
            await plain_conn.connect_check_health(
                check_health=False, retry_socket_connect=False
            )
        mock_super.assert_awaited_once_with(
            check_health=False, retry_socket_connect=False
        )


async def test_redis_restart_recovery_when_vault_lease_still_valid() -> None:
    """Simulated Redis crash/restart: RAM ACL user vanishes while Vault still
    considers the lease valid. With refresh_on_valid_lease=True, Redis mints a
    fresh user, revokes the orphaned lease, and keeps backoff armed against
    misconfigured-Redis storms."""
    server = _MiniRespServer({("u1", "p1")})
    await server.start()
    now = [1000.0]
    try:
        with (
            patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
            patch(
                "fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]
            ),
        ):
            client = mock_cls.return_value
            client.secrets.database.generate_credentials.side_effect = [
                dyn_creds("u1", "p1", "l1"),
                dyn_creds("u2", "p2", "l2"),
                dyn_creds("u3", "p3", "l3"),
            ]
            client.sys.read_lease.return_value = {"data": {"id": "l1"}}
            VaultHandler(
                VaultSettings(
                    VAULT_ADDR="http://vault-proxy:8200",
                    VAULT_DB_FAILURE_BACKOFF=30.0,
                )
            )
            lease = VaultDatabaseLease(
                "redis-role", refresh_on_valid_lease=True
            )
            pool = build_credential_redis_pool(
                f"redis://127.0.0.1:{server.port}/0", lease
            )
            redis = AsyncRedis(connection_pool=pool)
            try:
                assert await redis.ping() is True

                # Redis restarts and loses RAM ACL u1, while Vault lease l1 is
                # still valid; new dynamic user u2 works on Redis.
                server.valid_creds = {("u2", "p2")}
                await pool.disconnect()
                assert await redis.ping() is True
                assert server.auth_log[-2:] == [("u1", "p1"), ("u2", "p2")]
                client.sys.revoke_lease.assert_called_once_with(lease_id="l1")

                # Immediate WRONGPASS while still in 30s backoff (e.g. broken
                # Redis config) does NOT storm Vault.
                now[0] = 1005.0
                server.valid_creds.clear()
                await pool.disconnect()
                with pytest.raises(AuthenticationError):
                    await redis.ping()
                assert (
                    client.secrets.database.generate_credentials.call_count
                    == 2
                )
            finally:
                await redis.aclose()  # ty: ignore[missing-attribute]
                await pool.aclose()  # ty: ignore[missing-attribute]
    finally:
        await server.stop()


async def test_redis_handler_vault_lifecycle_static_di_and_failures() -> None:
    vault_settings = RedisSettings(
        REDIS_URL="redis://ignored:ignored@localhost:6379/0",
        REDIS_VAULT=VaultRoleConfig(role="redis-role", mount="db-redis"),
        REDIS_HEALTH_CHECK_INTERVAL=20,
    )

    with pytest.raises(RuntimeError, match="Vault is not enabled"):
        RedisHandler(vault_settings)
    assert RedisHandler.is_initialized() is False

    custom_provider = FakeCredentialProvider(("cu", "cp"))
    with patch("fastloom.cache.lifehooks.SyncRedis.ping", return_value=True):
        handler = RedisHandler(
            RedisSettings(
                REDIS_URL="redis://localhost:6379/0",
                REDIS_VAULT=VaultRoleConfig(role="ignored-when-injected"),
            ),
            credentials=custom_provider,
        )
    assert handler.enabled is True
    assert (
        RedisHandler.ensure_initialized(
            RedisSettings(REDIS_URL="redis://localhost:6379/0"),
            credentials=custom_provider,
        )
        is handler
    )
    with pytest.raises(RuntimeError, match="already initialized"):
        RedisHandler.ensure_initialized(
            RedisSettings(REDIS_URL="redis://localhost:6379/0"),
            credentials=FakeCredentialProvider(("other", "pw")),
        )
    await RedisHandler.close()
    assert custom_provider.close_calls == 0

    with (
        patch(
            "fastloom.cache.lifehooks.SyncRedis.ping",
            side_effect=AuthenticationError("WRONGPASS"),
        ),
        pytest.raises(AuthenticationError),
    ):
        RedisHandler(
            RedisSettings(REDIS_URL="redis://localhost:6379/0"),
            credentials=custom_provider,
        )
    assert custom_provider.close_sync_calls == 0

    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.return_value = dyn_creds(
            "ru1", "rp1", "rl1"
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping",
                side_effect=AuthenticationError("WRONGPASS"),
            ),
            pytest.raises(AuthenticationError),
        ):
            RedisHandler(vault_settings)
        assert RedisHandler.is_initialized() is False
        client.sys.revoke_lease.assert_called_once_with(lease_id="rl1")

        client.sys.revoke_lease.reset_mock()
        client.secrets.database.generate_credentials.return_value = dyn_creds(
            "ru2", "rp2", "rl2"
        )
        with patch(
            "fastloom.cache.lifehooks.SyncRedis.ping",
            side_effect=ConnectionError("refused"),
        ):
            handler = RedisHandler(vault_settings)
        assert handler.enabled is False
        client.sys.revoke_lease.assert_not_called()
        await RedisHandler.close()
        client.sys.revoke_lease.assert_called_once_with(lease_id="rl2")
        await RedisHandler.close()

        client.sys.revoke_lease.reset_mock()
        client.secrets.database.get_static_credentials.return_value = {
            "data": {
                "username": "rs",
                "password": "rp",
                "rotation_period": 86400,
                "ttl": 3600,
            }
        }
        static_settings = RedisSettings(
            REDIS_URL="redis://localhost:6379/0",
            REDIS_VAULT=VaultRoleConfig(
                role="redis-static", static=True, mount="db-redis"
            ),
        )
        with patch(
            "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
        ):
            handler = RedisHandler(static_settings)
        assert handler.enabled is True
        assert (
            client.secrets.database.get_static_credentials.call_args.kwargs[
                "mount_point"
            ]
            == "db-redis"
        )
        await RedisHandler.close()
        client.sys.revoke_lease.assert_not_called()


async def test_redis_healthcheck_bound_unbound_and_timeout() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        gen = mock_cls.return_value.secrets.database.generate_credentials
        gen.return_value = dyn_creds("ru1", "rp1", "rl1")
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        settings = RedisSettings(
            REDIS_URL="redis://localhost:6379/0",
            REDIS_VAULT=VaultRoleConfig(role="redis-role"),
        )
        with patch(
            "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
        ):
            handler = RedisHandler(settings)

        with (
            patch.object(
                handler.redis,
                "ping",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_ping,
            patch(
                "fastloom.cache.healthcheck.Redis.from_url"
            ) as mock_from_url,
        ):
            await check_redis_connection("redis://localhost:6379/0")
        mock_ping.assert_awaited_once()
        mock_from_url.assert_not_called()

        with (
            patch.object(
                handler.redis,
                "ping",
                new_callable=AsyncMock,
                side_effect=TimeoutError("timed out"),
            ),
            pytest.raises(RedisConnectionError, match="timed out"),
        ):
            await check_redis_connection("redis://localhost:6379/0")

        await RedisHandler.close()

    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.ping.return_value = True
    with patch(
        "fastloom.cache.healthcheck.Redis.from_url", return_value=fake_client
    ) as mock_from_url:
        await check_redis_connection("redis://localhost:6379/0")
    mock_from_url.assert_called_once()


def test_http_cache_vault_pool_and_redis_app_lifespan_multi_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            dyn_creds("ru1", "rp1", "rl-1"),
            dyn_creds("ru2", "rp2", "rl-2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        settings = RedisSettings(
            REDIS_URL="redis://old:pw@cache-host:6379/2",
            REDIS_VAULT=VaultRoleConfig(role="redis-role"),
        )

        configs = MagicMock()
        configs.__getitem__.return_value.general = ObservabilitySettings(
            ENVIRONMENT="test", PROJECT_NAME="my_service", OTEL_ENABLED=0
        )
        monkeypatch.setattr(http, "Configs", configs)

        with (
            patch.object(http, "AREDIS_OM_INSTALLED", False),
            pytest.raises(RuntimeError, match="fastloom\\[redis\\]"),
        ):
            setup_http_cache(FastAPI(), settings)

        app = FastAPI(lifespan=RedisHandler.app_lifespan(settings))

        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
            ),
            patch("fastloom.cache.lifehooks.Migrator") as mock_migrator,
        ):
            mock_migrator.return_value.run = AsyncMock()
            # Match launcher app() order: RedisHandler(settings) already bound
            # with an owned Vault lease before setup_http_cache runs.
            RedisHandler(settings)
            setup_http_cache(app, settings)
            setup_http_cache(app, settings)
            assert http.get_settings().url == "redis://cache-host:6379/2"
            with TestClient(app):
                first_pool = RedisHandler.redis_bytes.connection_pool
                assert (
                    app.state._redis.get_async_client().connection_pool
                    is first_pool
                )
            assert RedisHandler.is_initialized() is False
            client.sys.revoke_lease.assert_called_once_with(lease_id="rl-1")

            with TestClient(app):
                second_pool = RedisHandler.redis_bytes.connection_pool
                assert second_pool is not first_pool
                assert (
                    app.state._redis.get_async_client().connection_pool
                    is second_pool
                )
            assert RedisHandler.is_initialized() is False
            assert [
                c.kwargs["lease_id"]
                for c in client.sys.revoke_lease.call_args_list
            ] == ["rl-1", "rl-2"]
            assert mock_migrator.return_value.run.await_count == 2

        # Standard lifespan order: setup_http_cache(..., credentials=di) before
        # lifespan runs, plus multi-cycle lifespan reuse without mismatch.
        di_provider = FakeCredentialProvider(("diu", "dip"))
        plain_settings = RedisSettings(
            REDIS_URL="redis://old:pw@cache-host:6379/2"
        )
        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
            ),
            patch(
                "fastloom.cache.lifehooks.Migrator",
            ) as mock_di_migrator,
        ):
            mock_di_migrator.return_value.run = AsyncMock()
            di_app = FastAPI(
                lifespan=RedisHandler.app_lifespan(
                    plain_settings, credentials=di_provider
                )
            )
            setup_http_cache(di_app, plain_settings, credentials=di_provider)
            assert http.get_settings().url == "redis://cache-host:6379/2"
            with TestClient(di_app):
                first_di_pool = RedisHandler.redis_bytes.connection_pool
                assert (
                    di_app.state._redis.get_async_client().connection_pool
                    is first_di_pool
                )
            assert RedisHandler.is_initialized() is False
            with TestClient(di_app):
                second_di_pool = RedisHandler.redis_bytes.connection_pool
                assert second_di_pool is not first_di_pool
                assert (
                    di_app.state._redis.get_async_client().connection_pool
                    is second_di_pool
                )
            assert RedisHandler.is_initialized() is False
            assert di_provider.close_calls == 0

            # Eagerly initialized DI RedisHandler also survives multi-cycle
            # lifespan when setup_http_cache captures its credentials.
            RedisHandler(plain_settings, credentials=di_provider)
            eager_app = FastAPI(
                lifespan=RedisHandler.app_lifespan(
                    plain_settings, credentials=di_provider
                )
            )
            setup_http_cache(eager_app, plain_settings)
            with TestClient(eager_app):
                assert (
                    eager_app.state._redis.get_async_client().connection_pool
                    is RedisHandler.redis_bytes.connection_pool
                )
            with TestClient(eager_app):
                assert (
                    eager_app.state._redis.get_async_client().connection_pool
                    is RedisHandler.redis_bytes.connection_pool
                )
            assert di_provider.close_calls == 0
