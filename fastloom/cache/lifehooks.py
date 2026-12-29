from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

from starlette.types import Lifespan

from fastloom.cache.base import BaseCache, rewrite_cache_meta
from fastloom.cache.settings import RedisSettings
from fastloom.credentials import CredentialProvider, resolve_credentials
from fastloom.extras import (
    AREDIS_OM_INSTALLED,
    REDIS_FASTAPI_INSTALLED,
    REDIS_INSTALLED,
)
from fastloom.meta import BoundSingleton

if TYPE_CHECKING or AREDIS_OM_INSTALLED:
    from aredis_om import Migrator, get_redis_connection

if TYPE_CHECKING or REDIS_INSTALLED:
    from redis import Redis as SyncRedis
    from redis.asyncio import Redis
    from redis.exceptions import AuthenticationError, ConnectionError

    from fastloom.cache.credentials import (
        RedisCredentialProvider,
        build_credential_redis_pool,
        strip_redis_url_credentials,
    )

if TYPE_CHECKING or REDIS_FASTAPI_INSTALLED:
    from redis_fastapi import CacheBackend


class RedisHandler(BoundSingleton):
    enabled: bool = False
    redis: Redis
    redis_bytes: Redis
    cache_backend: CacheBackend
    _credentials: CredentialProvider | None
    _owns_credentials: bool

    def __init__(
        self,
        settings: RedisSettings,
        *,
        credentials: CredentialProvider | None = None,
    ) -> None:
        self.enabled = False
        self._credentials = None
        self._owns_credentials = False
        if not AREDIS_OM_INSTALLED:
            super().__init__()
            return
        url = settings.REDIS_URL
        owns = credentials is None and settings.REDIS_VAULT is not None
        provider = (
            credentials
            if credentials is not None
            else resolve_credentials(
                settings.REDIS_VAULT, refresh_on_valid_lease=True
            )
        )
        self._credentials = provider
        self._owns_credentials = owns

        try:
            if provider is not None:
                self.redis = Redis(
                    connection_pool=build_credential_redis_pool(
                        url,
                        provider,
                        decode_responses=True,
                        max_connections=settings.REDIS_MAX_CONNECTIONS,
                        health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                    )
                )
                self.redis_bytes = Redis(
                    connection_pool=build_credential_redis_pool(
                        url,
                        provider,
                        decode_responses=False,
                        max_connections=settings.REDIS_MAX_CONNECTIONS,
                        health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL,
                    )
                )
                probe_url = strip_redis_url_credentials(url)
                redis_provider: RedisCredentialProvider | None = (
                    RedisCredentialProvider(provider)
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
                probe_url = url
                redis_provider = None

            with SyncRedis.from_url(
                probe_url,
                credential_provider=redis_provider,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            ) as probe:
                try:
                    self.enabled = probe.ping()
                except AuthenticationError:
                    raise
                except ConnectionError:
                    pass
                finally:
                    probe.connection_pool.disconnect()

            if REDIS_FASTAPI_INSTALLED:
                self.cache_backend = CacheBackend(self.redis)
        except BaseException:
            if owns and provider is not None:
                provider.close_sync()
                self._credentials = None
                self._owns_credentials = False
            raise
        super().__init__()

    @classmethod
    def is_initialized(cls) -> bool:
        return cls._self is not None and AREDIS_OM_INSTALLED

    @classmethod
    def ensure_initialized(
        cls,
        settings: RedisSettings,
        *,
        credentials: CredentialProvider | None = None,
    ) -> RedisHandler:
        if cls._self is not None:
            if (
                credentials is not None
                and cls._self._credentials is not credentials
            ):
                raise RuntimeError(
                    "RedisHandler is already initialized with different "
                    "credentials; call close() before re-initializing"
                )
            return cls._self
        handler = cls(settings, credentials=credentials)
        if cls.is_initialized():
            rewrite_cache_meta(BaseCache, database=handler.redis)
        return handler

    @classmethod
    async def close(cls) -> None:
        instance = cls._self
        if instance is None:
            return
        provider = instance._credentials
        owns = instance._owns_credentials
        instance._credentials = None
        instance._owns_credentials = False
        try:
            if AREDIS_OM_INSTALLED:
                with suppress(Exception):
                    await instance.redis.aclose()
                    await instance.redis.connection_pool.aclose()
                with suppress(Exception):
                    await instance.redis_bytes.aclose()
                    await instance.redis_bytes.connection_pool.aclose()
        finally:
            if cls._self is instance:
                cls.unbind()
            if owns and provider is not None:
                await provider.close()

    @classmethod
    def app_lifespan(
        cls,
        settings: RedisSettings,
        *,
        credentials: CredentialProvider | None = None,
    ) -> Lifespan[Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            handler = cls.ensure_initialized(settings, credentials=credentials)
            if handler.enabled and AREDIS_OM_INSTALLED:
                await Migrator().run()
            try:
                yield
            finally:
                await cls.close()

        return _lifespan
