import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import lru_cache
from logging import Logger
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI
from fastapi._form_limits import _FormLimits
from fastapi.routing import iter_route_contexts
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from fastloom.cache.http import setup_http_cache
from fastloom.cache.settings import RedisSettings
from fastloom.extras import HTTPX_INSTALLED
from fastloom.i18n.depends import get_language
from fastloom.launcher.settings import LauncherSettings
from fastloom.launcher.utils import (
    combine_lifespans,
    get_app,
    get_settings_cls,
    get_tenant_cls,
    setup_brokers,
)
from fastloom.logging.lifehooks import setup_logging
from fastloom.logging.settings import LoggingSettings
from fastloom.mcp.lifehooks import get_mcp_asgi, mcp_lifespan
from fastloom.mcp.settings import MCPSettings
from fastloom.monitoring import InitMonitoring, build_fastapi_telemetry
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import (
    FastAPISettings,
    FormLimitsConfig,
)
from fastloom.signals.kafka.depends import KafkaSubscriber
from fastloom.signals.kafka.settings import KafkaSettings, KafkaSubscriptable
from fastloom.signals.lifehooks import init_streams
from fastloom.signals.rabbit.depends import (
    RabbitSubscriber,
    RabbitSubscriptable,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.settings import ConfigAlias as Configs

logger: Logger = logging.getLogger(__name__)


class RootPathMiddleware:
    def __init__(self, app: ASGIApp, root_path: str) -> None:
        self.app = app
        self.root_path = root_path

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] in ("http", "websocket") and not scope.get(
            "root_path"
        ):
            scope["root_path"] = self.root_path
        await self.app(scope, receive, send)


def _build_form_limits(config: FormLimitsConfig | None) -> _FormLimits | None:
    if config is None:
        return None
    limits: _FormLimits = {}
    if config.max_fields is not None:
        limits["max_fields"] = config.max_fields
    if config.max_files is not None:
        limits["max_files"] = config.max_files
    if config.max_part_size is not None:
        limits["max_part_size"] = config.max_part_size
    return limits


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[dict[str, Any], None]:
    service_app = get_app()
    await service_app.load()
    init_streams(service_app.stream_models)

    if Configs.cache_enabled:
        from aredis_om import Migrator

        await Migrator().run()

    async with AsyncExitStack() as stack:
        state: dict[str, Any] = {}
        if HTTPX_INSTALLED:
            import httpx

            state["iam_client"] = await stack.enter_async_context(
                httpx.AsyncClient()
            )
        yield state


@lru_cache
def app():
    Configs(get_settings_cls(), get_tenant_cls())
    if isinstance(Configs[LoggingSettings].general, LoggingSettings):
        setup_logging(Configs[LoggingSettings].general)
    setup_brokers()
    service_app = get_app()
    lifespans = [lifespan]
    if isinstance(Configs[MCPSettings].general, MCPSettings):
        lifespans.append(mcp_lifespan)
    fastapi_settings = Configs[FastAPISettings].general
    obs_settings = Configs[ObservabilitySettings].general

    with InitMonitoring(
        obs_settings,
        instruments=service_app.additional_instruments,
        otel_sampling=service_app.otel_sampling,
    ) as monitor:
        app = FastAPI(
            lifespan=combine_lifespans(
                *(lifespans + [service_app.lifespan_fn])
            ),
            title=fastapi_settings.PROJECT_NAME,
            dependencies=[Depends(get_language), *service_app.dependencies],
            telemetry=build_fastapi_telemetry(
                fastapi_settings,
                enabled=bool(int(obs_settings.OTEL_ENABLED)),
            ),
            max_body_size=fastapi_settings.MAX_BODY_SIZE,
            form_limits=_build_form_limits(fastapi_settings.FORM_LIMITS),
            swagger_ui_init_oauth={
                "additionalQueryStringParams": {"browser": "false"},
            },
            **(
                {}
                if fastapi_settings.DOCS_ENABLED
                else {
                    "docs_url": None,
                    "redoc_url": None,
                    "openapi_url": None,
                }
            ),
        )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        setup_http_cache(app, Configs[RedisSettings].general)
        service_app.load_exception_handlers(app)
        service_app.load_healthchecks(app)
        service_app.load_system_endpoints(app)

        service_app.load_routes(app)
        service_app.load_mounts(app)
        if (
            isinstance(Configs[MCPSettings].general, MCPSettings)
            and Configs[MCPSettings].general.MCP_ENABLED
        ):
            app.mount("/", get_mcp_asgi())
        if isinstance(Configs[RabbitSubscriptable].general, RabbitmqSettings):
            app.include_router(RabbitSubscriber.router)
        if isinstance(Configs[KafkaSubscriptable].general, KafkaSettings):
            app.include_router(KafkaSubscriber.router)
        if fastapi_settings.API_PREFIX:
            app.add_middleware(
                RootPathMiddleware, root_path=fastapi_settings.API_PREFIX
            )
        monitor.instrument(app, fastapi_settings)
        # NOTE: FastAPI instrumentation has to be after
        # all middlewares and routes are loaded
        for _ in iter_route_contexts(app.routes):
            pass
    return app


def main():
    Configs(get_settings_cls(), get_tenant_cls())
    launcher_settings = Configs[LauncherSettings].general
    uvicorn.run(
        app=f"{__name__}:app",
        host=launcher_settings.APP_HOST,
        port=launcher_settings.APP_PORT,
        reload=launcher_settings.DEBUG,
        workers=launcher_settings.WORKERS,
        factory=True,
    )
