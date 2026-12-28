from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from pydantic import BaseModel

from fastloom.cache.base import BaseCache, rewrite_cache_meta
from fastloom.cache.lifehooks import RedisHandler
from fastloom.cache.settings import RedisSettings
from fastloom.extras import AREDIS_OM_INSTALLED, REDIS_FASTAPI_INSTALLED
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import ProjectSettings
from fastloom.tenant import Tenant
from fastloom.tenant.settings import Configs
from fastloom.vault.redis import strip_redis_url_credentials

if TYPE_CHECKING or REDIS_FASTAPI_INSTALLED:
    from redis_fastapi import FastAPIRedis, get_settings
    from redis_fastapi.deps import _PoolState


def scoped_eviction_group(eviction_group: str = "") -> str:
    tenant = Tenant.get(None)
    if tenant is None:
        return eviction_group
    return f"{tenant}:{eviction_group}" if eviction_group else tenant


def _attach_shared_vault_pool_lifespan(
    app: FastAPI, settings: RedisSettings
) -> None:
    # NOTE: couples to fastapi-redis-sdk<0.11.0 private _PoolState /
    # app.state._redis / _redis_lifespan to reuse RedisHandler's Vault pool
    # instead of spawning an unauthenticated SDK pool. Does not run optional
    # SDK streams/tasks/sessions lifespan hooks.
    if getattr(app.router.lifespan_context, "_redis_lifespan", False):
        return
    existing = app.router.lifespan_context

    @asynccontextmanager
    async def wrapped(inner_app: FastAPI) -> AsyncGenerator[Any, None]:
        was_initialized = RedisHandler.is_initialized()
        handler = RedisHandler.ensure_initialized(settings)
        if not was_initialized:
            rewrite_cache_meta(BaseCache, database=handler.redis)
        ps = _PoolState()
        ps.async_pool = handler.redis_bytes.connection_pool
        inner_app.state._redis = ps
        try:
            async with existing(inner_app) as state:
                yield state
        finally:
            ps.clear()
            ps.async_pool = None

    wrapped._redis_lifespan = True  # ty: ignore[missing-attribute]
    app.router.lifespan_context = wrapped


def setup_http_cache(app: FastAPI, general: BaseModel) -> None:
    if not (REDIS_FASTAPI_INSTALLED and isinstance(general, RedisSettings)):
        return
    settings = get_settings()
    settings.url = (
        strip_redis_url_credentials(general.REDIS_URL)
        if general.REDIS_VAULT_ROLE is not None
        else general.REDIS_URL
    )
    settings.max_connections = general.REDIS_MAX_CONNECTIONS
    settings.prefix = f"{Configs[ProjectSettings].general.PROJECT_NAME}:http"
    if general.REDIS_VAULT_ROLE is not None:
        if not AREDIS_OM_INSTALLED:
            raise RuntimeError(
                "REDIS_VAULT_ROLE with setup_http_cache requires "
                "fastloom[redis] (aredis_om) so RedisHandler can share its "
                "Vault-authenticated pool"
            )
        _attach_shared_vault_pool_lifespan(app, general)
        builder = FastAPIRedis(app).caching()
    else:
        builder = FastAPIRedis(app).lifespan().caching()

    observability = Configs[ObservabilitySettings].general
    if isinstance(observability, ObservabilitySettings) and int(
        observability.OTEL_ENABLED
    ):
        builder.otel()
