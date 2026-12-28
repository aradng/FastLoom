from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hvac.exceptions import InvalidRequest
from pydantic import ValidationError
from redis import ConnectionPool as SyncConnectionPool
from redis import Redis as SyncRedis
from redis.asyncio import ConnectionPool as AsyncConnectionPool
from redis.asyncio import Redis as AsyncRedis
from redis.asyncio.connection import Connection as AsyncConnection
from redis.connection import Connection as SyncConnection
from redis.event import (
    AfterConnectionReleasedEvent,
    AsyncAfterConnectionReleasedEvent,
)
from redis.exceptions import AuthenticationError, ConnectionError

import fastloom.cache.http as http
import fastloom.launcher.main as launcher_main
from fastloom.cache.healthcheck import (
    RedisConnectionError,
    check_redis_connection,
)
from fastloom.cache.http import setup_http_cache
from fastloom.cache.lifehooks import RedisHandler
from fastloom.cache.settings import RedisSettings
from fastloom.launcher.schemas import App
from fastloom.observability.settings import ObservabilitySettings
from fastloom.vault.db import VaultDatabaseLease
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.redis import (
    VaultRedisCredentialProvider,
    _VaultAsyncConnection,
    _VaultAsyncReAuthListener,
    _VaultAsyncSSLConnection,
    _VaultAsyncUnixConnection,
    _VaultSyncConnection,
    _VaultSyncReAuthListener,
    _VaultSyncSSLConnection,
    _VaultSyncUnixConnection,
    build_vault_redis_kwargs,
    strip_redis_url_credentials,
)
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
)


def _dyn_creds(
    username: str, password: str, lease_id: str, ttl: int = 3600
) -> dict[str, object]:
    return {
        "data": {"username": username, "password": password},
        "lease_id": lease_id,
        "lease_duration": ttl,
        "renewable": True,
    }


@pytest.fixture(autouse=True)
def _clean_singletons(monkeypatch: pytest.MonkeyPatch):
    for var in _VAULT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    http_settings = http.get_settings()
    orig_url = http_settings.url
    orig_max = http_settings.max_connections
    orig_prefix = http_settings.prefix
    with VaultHandler.unbound(), RedisHandler.unbound():
        try:
            yield
        finally:
            RedisHandler.close_sync()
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
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]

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
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_VAULT_STATIC=True)
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_VAULT_MOUNT="db-redis")
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_VAULT_ROLE="")
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_VAULT_ROLE="   ")
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_VAULT_ROLE="r", REDIS_VAULT_MOUNT="")
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_VAULT_ROLE="r", REDIS_VAULT_MOUNT="../sys")
    with pytest.raises(ValidationError):
        RedisSettings(REDIS_HEALTH_CHECK_INTERVAL=-1)

    assert (
        RedisSettings(
            REDIS_HEALTH_CHECK_INTERVAL=0
        ).REDIS_HEALTH_CHECK_INTERVAL
        == 0
    )
    valid = RedisSettings(
        REDIS_URL="redis://redis:6379/0",
        REDIS_VAULT_ROLE=" redis-role ",
        REDIS_VAULT_STATIC=True,
        REDIS_VAULT_MOUNT="/db-redis/",
        REDIS_HEALTH_CHECK_INTERVAL=15,
    )
    assert valid.REDIS_VAULT_ROLE == "redis-role"
    assert valid.REDIS_VAULT_STATIC is True
    assert valid.REDIS_VAULT_MOUNT == "db-redis"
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
            "unix:///tmp/redis.sock?password=pw&db=0",
            "unix:///tmp/redis.sock?db=0",
        ),
        (
            "UNIX:///tmp/redis.sock?password=pw#frag",
            "unix:///tmp/redis.sock#frag",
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
    ("url", "async_", "expected_cls", "expected_url"),
    [
        (
            "redis://u:p@host:6379/0",
            True,
            _VaultAsyncConnection,
            "redis://host:6379/0",
        ),
        (
            "rediss://u:p@host:6379/0",
            True,
            _VaultAsyncSSLConnection,
            "rediss://host:6379/0",
        ),
        (
            "unix:///tmp/redis.sock?password=p",
            True,
            _VaultAsyncUnixConnection,
            "unix:///tmp/redis.sock",
        ),
        (
            "redis://u:p@host:6379/0",
            False,
            _VaultSyncConnection,
            "redis://host:6379/0",
        ),
        (
            "rediss://u:p@host:6379/0",
            False,
            _VaultSyncSSLConnection,
            "rediss://host:6379/0",
        ),
        (
            "unix:///tmp/redis.sock?password=p",
            False,
            _VaultSyncUnixConnection,
            "unix:///tmp/redis.sock",
        ),
    ],
)
def test_build_vault_redis_kwargs_selects_scheme_classes(
    url: str, async_: bool, expected_cls: type, expected_url: str
) -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        gen = mock_cls.return_value.secrets.database.generate_credentials
        gen.return_value = _dyn_creds("u1", "p1", "l1")
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("redis-role")
        clean_url, kwargs = build_vault_redis_kwargs(url, lease, async_=async_)
        assert clean_url == expected_url
        assert kwargs["connection_class"] is expected_cls
        assert isinstance(
            kwargs["credential_provider"], VaultRedisCredentialProvider
        )
        if async_:
            client = AsyncRedis(
                connection_pool=AsyncConnectionPool.from_url(
                    clean_url, **kwargs
                )
            )
        else:
            client = SyncRedis(
                connection_pool=SyncConnectionPool.from_url(
                    clean_url, **kwargs
                )
            )
        conn = client.connection_pool.make_connection()
        assert isinstance(conn, expected_cls)


async def test_real_tcp_async_redis_rotation_and_revocation_recovery() -> None:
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
                _dyn_creds("u1", "p1", "l1"),
                _dyn_creds("u2", "p2", "l2"),
                _dyn_creds("u3", "p3", "l3"),
            ]
            VaultHandler(
                VaultSettings(
                    VAULT_ADDR="http://vault-proxy:8200",
                    VAULT_DB_FAILURE_BACKOFF=30.0,
                )
            )
            lease = VaultDatabaseLease("redis-role")
            url, kwargs = build_vault_redis_kwargs(
                f"redis://127.0.0.1:{server.port}/0", lease, async_=True
            )
            redis = AsyncRedis(
                connection_pool=AsyncConnectionPool.from_url(url, **kwargs),
            )
            try:
                assert await redis.ping() is True
                assert server.connections == 1
                assert server.auth_log == [("u1", "p1")]

                server.valid_creds.add(("u2", "p2"))
                now[0] = 3000.0
                assert await redis.ping() is True
                assert server.connections == 1
                assert server.auth_log == [("u1", "p1"), ("u2", "p2")]

                server.valid_creds.clear()
                server.valid_creds.add(("u3", "p3"))
                await redis.connection_pool.disconnect()
                client.sys.read_lease.side_effect = InvalidRequest("revoked")
                now[0] = 3031.0
                assert await redis.ping() is True
                assert server.connections == 3
                assert server.auth_log[-2:] == [("u2", "p2"), ("u3", "p3")]
            finally:
                await redis.aclose()
                await redis.connection_pool.aclose()
    finally:
        await server.stop()


async def test_real_tcp_sync_redis_rotation_and_revocation_recovery() -> None:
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
                _dyn_creds("u1", "p1", "l1"),
                _dyn_creds("u2", "p2", "l2"),
                _dyn_creds("u3", "p3", "l3"),
            ]
            VaultHandler(
                VaultSettings(
                    VAULT_ADDR="http://vault-proxy:8200",
                    VAULT_DB_FAILURE_BACKOFF=30.0,
                )
            )
            lease = VaultDatabaseLease("redis-role")
            url, kwargs = build_vault_redis_kwargs(
                f"redis://127.0.0.1:{server.port}/0", lease, async_=False
            )
            sync_redis = SyncRedis(
                connection_pool=SyncConnectionPool.from_url(url, **kwargs)
            )
            try:
                assert await asyncio.to_thread(sync_redis.ping) is True
                assert server.connections == 1

                server.valid_creds.add(("u2", "p2"))
                now[0] = 3000.0
                assert await asyncio.to_thread(sync_redis.ping) is True
                assert server.connections == 1
                assert server.auth_log == [("u1", "p1"), ("u2", "p2")]

                server.valid_creds.clear()
                server.valid_creds.add(("u3", "p3"))
                sync_redis.connection_pool.disconnect()
                client.sys.read_lease.side_effect = InvalidRequest("revoked")
                now[0] = 3031.0
                assert await asyncio.to_thread(sync_redis.ping) is True
                assert server.connections == 3
                assert server.auth_log[-2:] == [("u2", "p2"), ("u3", "p3")]
            finally:
                sync_redis.close()
                sync_redis.connection_pool.disconnect()
    finally:
        await server.stop()


async def test_connect_check_health_valid_lease_and_passthrough() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.return_value = _dyn_creds(
            "u1", "p1", "l1"
        )
        client.sys.read_lease.return_value = {"data": {"id": "l1"}}
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("redis-role")
        provider = VaultRedisCredentialProvider(lease)

        conn = _VaultAsyncConnection(credential_provider=provider)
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

        plain_conn = _VaultAsyncConnection()
        with patch.object(
            AsyncConnection, "connect_check_health", new_callable=AsyncMock
        ) as mock_super:
            await plain_conn.connect_check_health(
                check_health=False, retry_socket_connect=False
            )
        mock_super.assert_awaited_once_with(
            check_health=False, retry_socket_connect=False
        )

        sync_conn = _VaultSyncConnection(credential_provider=provider)
        with (
            patch.object(
                SyncConnection,
                "connect_check_health",
                side_effect=AuthenticationError("WRONGPASS"),
            ),
            pytest.raises(AuthenticationError),
        ):
            sync_conn.connect_check_health(check_health=False)
        assert sync_conn.credential_provider is provider
        assert client.secrets.database.generate_credentials.call_count == 1

        plain_sync = _VaultSyncConnection()
        with patch.object(SyncConnection, "connect_check_health") as mock_sync:
            plain_sync.connect_check_health(
                check_health=False, retry_socket_connect=False
            )
        mock_sync.assert_called_once_with(
            check_health=False, retry_socket_connect=False
        )


async def test_async_reauth_listener_edge_cases(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            _dyn_creds("u1", "p1", "l1"),
            _dyn_creds("u2", "p2", "l2"),
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=30.0,
            )
        )
        lease = VaultDatabaseLease("redis-role")
        listener = _VaultAsyncReAuthListener(lease)

        await listener.listen(object())
        await listener.listen(
            AsyncAfterConnectionReleasedEvent(AsyncConnection())
        )

        conn = _VaultAsyncConnection(
            credential_provider=VaultRedisCredentialProvider(lease)
        )
        conn_dyn = cast(Any, conn)
        conn._vault_creds = ("u1", "p1")
        conn_dyn._reader = object()
        conn_dyn._writer = object()
        conn_dyn.send_command = AsyncMock()
        conn_dyn.read_response = AsyncMock(return_value=b"OK")

        conn_dyn.mark_for_reconnect()
        await listener.listen(AsyncAfterConnectionReleasedEvent(conn))
        conn_dyn.send_command.assert_not_called()
        conn_dyn._should_reconnect = False

        conn._vault_creds = ("old", "pw")
        conn_dyn.read_response = AsyncMock(return_value=b"ERR")
        with caplog.at_level("WARNING"):
            await listener.listen(AsyncAfterConnectionReleasedEvent(conn))
        assert "re-authentication failed" in caplog.text
        assert conn_dyn.should_reconnect() is True
        client.sys.read_lease.assert_not_called()

        conn_dyn._should_reconnect = False
        client.sys.read_lease.side_effect = InvalidRequest("revoked")
        conn_dyn.read_response = AsyncMock(
            side_effect=AuthenticationError("WRONGPASS")
        )
        await listener.listen(AsyncAfterConnectionReleasedEvent(conn))
        assert conn_dyn.should_reconnect() is True
        assert lease.get_cached_credentials() == ("u2", "p2")

        conn_dyn._should_reconnect = False
        conn._vault_creds = ("old", "pw")
        conn_dyn.read_response = AsyncMock(
            side_effect=asyncio.CancelledError()
        )
        with (
            patch.object(conn, "_force_disconnect") as mock_force,
            pytest.raises(asyncio.CancelledError),
        ):
            await listener.listen(AsyncAfterConnectionReleasedEvent(conn))
        mock_force.assert_called_once()

        now[0] = 99999.0
        client.secrets.database.generate_credentials.side_effect = (
            RuntimeError("vault down")
        )
        caplog.clear()
        with caplog.at_level("WARNING"):
            await listener.listen(AsyncAfterConnectionReleasedEvent(conn))
        assert "credential refresh failed" in caplog.text


def test_sync_reauth_listener_edge_cases(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            _dyn_creds("u1", "p1", "l1"),
            _dyn_creds("u2", "p2", "l2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("redis-role")
        listener = _VaultSyncReAuthListener(lease)

        listener.listen(object())
        listener.listen(AfterConnectionReleasedEvent(SyncConnection()))

        conn = _VaultSyncConnection(
            credential_provider=VaultRedisCredentialProvider(lease)
        )
        conn_dyn = cast(Any, conn)
        conn._vault_creds = ("old", "pw")
        conn_dyn._sock = object()
        conn_dyn.send_command = MagicMock()
        conn_dyn.read_response = MagicMock(return_value=b"ERR")

        with caplog.at_level("WARNING"):
            listener.listen(AfterConnectionReleasedEvent(conn))
        assert "re-authentication failed" in caplog.text
        assert conn_dyn.should_reconnect() is True

        conn_dyn._should_reconnect = False
        client.sys.read_lease.side_effect = InvalidRequest("revoked")
        conn_dyn.read_response = MagicMock(
            side_effect=AuthenticationError("WRONGPASS")
        )
        listener.listen(AfterConnectionReleasedEvent(conn))
        assert conn_dyn.should_reconnect() is True
        assert lease.get_cached_credentials() == ("u2", "p2")

        conn_dyn._should_reconnect = False
        conn_dyn.read_response = MagicMock(side_effect=KeyboardInterrupt())
        with (
            patch.object(conn, "disconnect") as mock_disc,
            pytest.raises(KeyboardInterrupt),
        ):
            listener.listen(AfterConnectionReleasedEvent(conn))
        mock_disc.assert_called_once()

        now[0] = 99999.0
        client.secrets.database.generate_credentials.side_effect = (
            RuntimeError("vault down")
        )
        caplog.clear()
        with caplog.at_level("WARNING"):
            listener.listen(AfterConnectionReleasedEvent(conn))
        assert "credential refresh failed" in caplog.text


async def test_redis_handler_vault_lifecycle_static_and_failures() -> None:
    vault_settings = RedisSettings(
        REDIS_URL="redis://ignored:ignored@localhost:6379/0",
        REDIS_VAULT_ROLE="redis-role",
        REDIS_VAULT_MOUNT="db-redis",
        REDIS_HEALTH_CHECK_INTERVAL=20,
    )

    with pytest.raises(RuntimeError, match="Vault is not enabled"):
        RedisHandler(vault_settings)
    assert RedisHandler.is_initialized() is False

    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.return_value = _dyn_creds(
            "ru1", "rp1", "rl1"
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping",
                side_effect=AuthenticationError("WRONGPASS"),
            ),
            patch("fastloom.cache.lifehooks.SyncRedis.close") as mock_sclose,
            pytest.raises(AuthenticationError),
        ):
            RedisHandler(vault_settings)
        assert RedisHandler.is_initialized() is False
        mock_sclose.assert_called_once()
        client.sys.revoke_lease.assert_called_once_with(lease_id="rl1")

        client.sys.revoke_lease.reset_mock()
        client.secrets.database.generate_credentials.return_value = _dyn_creds(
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
            REDIS_VAULT_ROLE="redis-static",
            REDIS_VAULT_STATIC=True,
            REDIS_VAULT_MOUNT="db-redis",
        )
        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
            ),
            patch("aredis_om.Migrator.run", new_callable=AsyncMock),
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
        gen.return_value = _dyn_creds("ru1", "rp1", "rl1")
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        settings = RedisSettings(
            REDIS_URL="redis://localhost:6379/0",
            REDIS_VAULT_ROLE="redis-role",
        )
        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
            ),
            patch("aredis_om.Migrator.run", new_callable=AsyncMock),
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


def test_http_cache_vault_pool_lifespan_and_multi_cycle_reinit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            _dyn_creds("ru1", "rp1", "rl-1"),
            _dyn_creds("ru2", "rp2", "rl-2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        settings = RedisSettings(
            REDIS_URL="redis://old:pw@cache-host:6379/2",
            REDIS_VAULT_ROLE="redis-role",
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

        @asynccontextmanager
        async def _inner_lifespan(_app: FastAPI):
            try:
                yield {"custom": True}
            finally:
                await RedisHandler.close()

        app = FastAPI(lifespan=_inner_lifespan)
        setup_http_cache(app, settings)
        setup_http_cache(app, settings)
        assert http.get_settings().url == "redis://cache-host:6379/2"

        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
            ),
            patch("aredis_om.Migrator.run", new_callable=AsyncMock),
        ):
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
            assert client.sys.revoke_lease.call_count == 2


def test_launcher_lifespan_closes_and_reinitializes_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            _dyn_creds("ru1", "rp1", "rl-l1"),
            _dyn_creds("ru2", "rp2", "rl-l2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        settings = RedisSettings(
            REDIS_URL="redis://localhost:6379/0",
            REDIS_VAULT_ROLE="redis-role",
        )
        monkeypatch.setattr(launcher_main, "get_app", lambda: App())
        monkeypatch.setattr(launcher_main, "init_streams", lambda _m: None)
        launcher_configs = MagicMock()
        launcher_configs.__getitem__.return_value.general = settings
        launcher_configs.cache_enabled = False
        monkeypatch.setattr(launcher_main, "Configs", launcher_configs)

        launcher_app = FastAPI(lifespan=launcher_main.lifespan)
        with (
            patch(
                "fastloom.cache.lifehooks.SyncRedis.ping", return_value=True
            ),
            patch("aredis_om.Migrator.run", new_callable=AsyncMock),
        ):
            with TestClient(launcher_app):
                assert RedisHandler.is_initialized() is True
            assert RedisHandler.is_initialized() is False
            with TestClient(launcher_app):
                assert RedisHandler.is_initialized() is True
            assert RedisHandler.is_initialized() is False
        assert [
            c.kwargs["lease_id"]
            for c in client.sys.revoke_lease.call_args_list
        ] == [
            "rl-l1",
            "rl-l2",
        ]
