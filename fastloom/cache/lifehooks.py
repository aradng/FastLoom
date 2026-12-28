from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING

from fastloom.cache.settings import RedisSettings
from fastloom.extras import (
    AREDIS_OM_INSTALLED,
    REDIS_FASTAPI_INSTALLED,
    REDIS_INSTALLED,
)
from fastloom.meta import BoundSingleton
from fastloom.vault.db import VaultDatabaseLease

if TYPE_CHECKING or AREDIS_OM_INSTALLED:
    from aredis_om import get_redis_connection

if TYPE_CHECKING or REDIS_INSTALLED:
    from redis import ConnectionPool as SyncConnectionPool
    from redis import Redis as SyncRedis
    from redis.asyncio import ConnectionPool as AsyncConnectionPool
    from redis.asyncio import Redis
    from redis.exceptions import AuthenticationError, ConnectionError

    from fastloom.vault.redis import build_vault_redis_kwargs

if TYPE_CHECKING or REDIS_FASTAPI_INSTALLED:
    from redis_fastapi import CacheBackend


class RedisHandler(BoundSingleton):
    enabled: bool = False
    redis: Redis
    redis_bytes: Redis
    sync_redis: SyncRedis
    cache_backend: CacheBackend
    _vault_lease: VaultDatabaseLease | None

    def __init__(self, settings: RedisSettings) -> None:
        self.enabled = False
        self._vault_lease = None
        if not AREDIS_OM_INSTALLED:
            super().__init__()
            return
        url = settings.REDIS_URL
        lease: VaultDatabaseLease | None = None
        if settings.REDIS_VAULT_ROLE is not None:
            lease = VaultDatabaseLease(
                settings.REDIS_VAULT_ROLE,
                static=settings.REDIS_VAULT_STATIC,
                mount_point=settings.REDIS_VAULT_MOUNT,
            )
            self._vault_lease = lease

        sync_client: SyncRedis | None = None
        try:
            if lease is not None:
                async_url, async_vault = build_vault_redis_kwargs(
                    url, lease, async_=True
                )
                bytes_url, bytes_vault = build_vault_redis_kwargs(
                    url, lease, async_=True
                )
                sync_url, sync_vault = build_vault_redis_kwargs(
                    url, lease, async_=False
                )
                self.redis = get_redis_connection(
                    url=async_url,
                    max_connections=settings.REDIS_MAX_CONNECTIONS,
                    health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                    **async_vault,
                )
                self.redis_bytes = Redis(
                    connection_pool=AsyncConnectionPool.from_url(
                        url=bytes_url,
                        decode_responses=False,
                        max_connections=settings.REDIS_MAX_CONNECTIONS,
                        health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                        **bytes_vault,
                    ),
                )
                sync_client = SyncRedis(
                    connection_pool=SyncConnectionPool.from_url(
                        url=sync_url,
                        max_connections=settings.REDIS_MAX_CONNECTIONS,
                        health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                        **sync_vault,
                    ),
                )
            else:
                self.redis = get_redis_connection(
                    url=url,
                    max_connections=settings.REDIS_MAX_CONNECTIONS,
                    health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                )
                self.redis_bytes = Redis.from_url(
                    url=url,
                    decode_responses=False,
                    max_connections=settings.REDIS_MAX_CONNECTIONS,
                    health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                )
                sync_client = SyncRedis.from_url(
                    url=url,
                    max_connections=settings.REDIS_MAX_CONNECTIONS,
                    health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                )
            self.sync_redis = sync_client
            try:
                self.enabled = self.sync_redis.ping()
            except AuthenticationError:
                raise
            except ConnectionError:
                pass
            if REDIS_FASTAPI_INSTALLED:
                self.cache_backend = CacheBackend(self.redis)
        except BaseException:
            if sync_client is not None:
                with suppress(Exception):
                    sync_client.close()
                    sync_client.connection_pool.disconnect()
            if lease is not None:
                lease.revoke_sync()
                self._vault_lease = None
            raise
        super().__init__()

    @classmethod
    def is_initialized(cls) -> bool:
        return cls._self is not None and AREDIS_OM_INSTALLED

    @classmethod
    def ensure_initialized(cls, settings: RedisSettings) -> RedisHandler:
        if cls._self is not None:
            return cls._self
        return cls(settings)

    @classmethod
    def close_sync(cls) -> None:
        instance = cls._self
        if instance is None:
            return
        lease = instance._vault_lease
        instance._vault_lease = None
        try:
            if AREDIS_OM_INSTALLED:
                with suppress(Exception):
                    instance.sync_redis.close()
                    instance.sync_redis.connection_pool.disconnect()
        finally:
            if cls._self is instance:
                cls.unbind()
            if lease is not None:
                lease.revoke_sync()

    @classmethod
    async def close(cls) -> None:
        instance = cls._self
        if instance is None:
            return
        lease = instance._vault_lease
        instance._vault_lease = None
        try:
            if AREDIS_OM_INSTALLED:
                with suppress(Exception):
                    await instance.redis.aclose()
                with suppress(Exception):
                    await instance.redis_bytes.aclose()
                    await instance.redis_bytes.connection_pool.aclose()
                with suppress(Exception):
                    instance.sync_redis.close()
                    instance.sync_redis.connection_pool.disconnect()
        finally:
            if cls._self is instance:
                cls.unbind()
            if lease is not None:
                await lease.revoke()
