import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import lru_cache
from logging import Logger
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.routing import iter_route_contexts
from granian import Granian
from granian.constants import Interfaces
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route

from fastloom.cache.http import setup_http_cache
from fastloom.cache.lifehooks import RedisHandler
from fastloom.cache.settings import RedisSettings
from fastloom.constants import MCP_PATH
from fastloom.db.sql.lifehooks import pg_lifespan
from fastloom.db.sql.settings import PostgresSettings
from fastloom.extras import POSTGRES_INSTALLED
from fastloom.flags.lifehooks import unleash_lifespan
from fastloom.flags.settings import UnleashSettings
from fastloom.i18n.depends import get_language
from fastloom.launcher.settings import LauncherSettings
from fastloom.launcher.utils import (
    combine_lifespans,
    configure_reload_hooks,
    get_app,
    get_settings_cls,
    get_tenant_cls,
    setup_brokers,
)
from fastloom.logging.lifehooks import setup_logging
from fastloom.logging.settings import LoggingSettings
from fastloom.mcp.lifehooks import get_mcp_asgi, mcp_lifespan
from fastloom.mcp.settings import MCPSettings
from fastloom.monitoring import InitMonitoring
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import FastAPISettings
from fastloom.signals.kafka.depends import KafkaSubscriber
from fastloom.signals.kafka.settings import KafkaSettings, KafkaSubscriptable
from fastloom.signals.lifehooks import init_streams
from fastloom.signals.rabbit.depends import (
    RabbitSubscriber,
    RabbitSubscriptable,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.settings import Configs
from fastloom.tenant.utils import DEFAULT_CONFIG_KEY, load_settings

logger: Logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    service_app = get_app()
    await service_app.load()
    init_streams(service_app.stream_models)
    try:
        yield
    finally:
        await service_app.close()


def _lifespans(service_app: Any) -> list[Any]:
    lifespans: list[Any] = [lifespan]
    if isinstance(Configs[RedisSettings].general, RedisSettings):
        lifespans.append(
            RedisHandler.app_lifespan(Configs[RedisSettings].general)
        )
    if POSTGRES_INSTALLED and isinstance(
        Configs[PostgresSettings].general, PostgresSettings
    ):
        lifespans.append(pg_lifespan)
    if isinstance(Configs[UnleashSettings].general, UnleashSettings):
        lifespans.append(unleash_lifespan)
    if isinstance(Configs[MCPSettings].general, MCPSettings):
        lifespans.append(mcp_lifespan)
    lifespans.append(service_app.lifespan_fn)
    return lifespans


@lru_cache
def app():
    Configs(get_settings_cls(), get_tenant_cls())
    if isinstance(Configs[LoggingSettings].general, LoggingSettings):
        setup_logging(Configs[LoggingSettings].general)
    setup_brokers()
    service_app = get_app()
    fastapi_settings = Configs[FastAPISettings].general

    with InitMonitoring(
        Configs[ObservabilitySettings].general,
        instruments=service_app.additional_instruments,
        otel_sampling=service_app.otel_sampling,
    ) as monitor:
        public_app = FastAPI(
            lifespan=combine_lifespans(*_lifespans(service_app)),
            title=fastapi_settings.PROJECT_NAME,
            dependencies=[Depends(get_language)],
            swagger_ui_init_oauth={
                "additionalQueryStringParams": {"browser": "false"},
            },
            openapi_url=(
                "/openapi.json" if fastapi_settings.DOCS_ENABLED else None
            ),
        )
        internal_app = FastAPI(
            dependencies=[Depends(get_language)],
            openapi_url=None,
        )

        @asynccontextmanager
        async def _outer_lifespan(_: FastAPI) -> AsyncGenerator[Any, None]:
            async with public_app.router.lifespan_context(public_app) as state:
                yield state

        app = FastAPI(
            lifespan=_outer_lifespan,
            openapi_url=None,
        )
        internal_app.dependency_overrides = public_app.dependency_overrides = (
            app.dependency_overrides
        )
        internal_app.state = public_app.state = app.state
        app.openapi = public_app.openapi
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        setup_http_cache(public_app, Configs[RedisSettings].general)
        service_app.load_exception_handlers(internal_app)
        service_app.load_exception_handlers(public_app)
        service_app.load_healthchecks(internal_app)
        service_app.load_healthchecks(public_app)
        service_app.load_system_endpoints(internal_app)
        if (
            isinstance(Configs[LauncherSettings].general, LauncherSettings)
            and Configs[LauncherSettings].general.SETTINGS_PUBLIC
        ):
            service_app.load_system_endpoints(public_app)

        service_app.load_internal_routes(internal_app)
        service_app.load_routes(public_app)
        service_app.load_mounts(public_app)
        if (
            isinstance(Configs[MCPSettings].general, MCPSettings)
            and Configs[MCPSettings].general.MCP_ENABLED
        ):
            public_app.router.routes.append(
                Route(
                    MCP_PATH,
                    endpoint=get_mcp_asgi(),
                    methods=["GET", "POST", "DELETE", "OPTIONS"],
                    include_in_schema=False,
                )
            )
        if isinstance(Configs[RabbitSubscriptable].general, RabbitmqSettings):
            public_app.include_router(RabbitSubscriber.router)
        if isinstance(Configs[KafkaSubscriptable].general, KafkaSettings):
            public_app.include_router(KafkaSubscriber.router)
        monitor.instrument(internal_app, fastapi_settings)
        monitor.instrument(public_app, fastapi_settings)
        # NOTE: FastAPI instrumentation has to be after
        # all middlewares and routes are loaded
        app.mount(fastapi_settings.API_PREFIX or "/", public_app)
        app.mount("/", internal_app)
        for _ in iter_route_contexts(public_app.routes):
            pass
        for _ in iter_route_contexts(internal_app.routes):
            pass
    return app


def _load_launcher_settings() -> LauncherSettings:
    # NOTE: load only LauncherSettings in the Granian master process — never
    # bind Configs, VaultHandler, or RedisHandler before server.serve(), or
    # forked workers (Python 3.12/3.13) inherit stale singletons and leases.
    return load_settings(
        LauncherSettings, defaults_only=True, resolve_vault=False
    )[DEFAULT_CONFIG_KEY]


def main() -> None:
    launcher_settings = _load_launcher_settings()
    if (
        launcher_settings.WORKERS_LIFETIME is not None
        and launcher_settings.DEBUG
    ):
        logger.warning(
            "WORKERS_LIFETIME is ignored by Granian when DEBUG=True "
            "(reload enabled); set DEBUG=False for rolling worker respawn"
        )
    server = Granian(
        target=f"{__name__}:app",
        address=launcher_settings.APP_HOST,
        port=launcher_settings.APP_PORT,
        interface=Interfaces.ASGI,
        workers=launcher_settings.WORKERS,
        loop=launcher_settings.LOOP,
        http=launcher_settings.HTTP_MODE,
        backlog=launcher_settings.BACKLOG,
        backpressure=launcher_settings.BACKPRESSURE,
        log_access=launcher_settings.ACCESS_LOG,
        respawn_failed_workers=(
            launcher_settings.RESPAWN_FAILED_WORKERS
            and not launcher_settings.DEBUG
        ),
        respawn_interval=launcher_settings.RESPAWN_INTERVAL,
        workers_lifetime=launcher_settings.WORKERS_LIFETIME,
        workers_kill_timeout=launcher_settings.WORKERS_KILL_TIMEOUT,
        reload=launcher_settings.DEBUG,
        factory=True,
    )
    configure_reload_hooks(server, os.getpid())
    server.serve()
