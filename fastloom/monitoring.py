from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, MutableMapping, Sequence
from enum import Enum, member
from os import getenv
from typing import TYPE_CHECKING, Any, cast

import jwt
import logfire
from opentelemetry import trace
from opentelemetry.context import attach, detach, set_value
from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
    OTLPMetricExporter,
)
from opentelemetry.instrumentation.utils import _SUPPRESS_INSTRUMENTATION_KEY
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.trace import Span
from pydantic import AnyHttpUrl, BaseModel
from sentry_sdk import init as sentry_init
from sentry_sdk.integrations.logging import LoggingIntegration

from fastloom.cache.settings import RedisSettings
from fastloom.db.settings import MongoSettings
from fastloom.extras import (
    ASYNCPG_INSTALLED,
    CELERY_INSTALLED,
    FASTMCP_INSTALLED,
    OPENAI_INSTALLED,
    PYDANTIC_AI_INSTALLED,
    REQUESTS_INSTALLED,
)
from fastloom.observability.settings import ObservabilitySettings, OtelConfig
from fastloom.settings.base import FastAPISettings
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.protocols import TenantMonitoringSchema

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sentry_sdk.types import Event, Hint
    from starlette.types import ASGIApp, Receive, Scope, Send


def drop_mcp_client_errors(event: Event, hint: Hint) -> Event | None:
    if event.get("logger") != "fastmcp.server.server":
        return event
    exc_info = hint.get("exc_info")
    if exc_info is None:
        return event

    from httpx2 import HTTPStatusError

    logged = exc_info[1]
    if logged is None:
        return event
    for exc in (logged, logged.__cause__):
        if isinstance(exc, HTTPStatusError):
            code = exc.response.status_code
            return None if 400 <= code < 500 else event
    return event


def init_sentry(dsn: AnyHttpUrl | str | None, environment: str):
    integrations: list[Any] = [
        LoggingIntegration(
            level=None,
            event_level=logging.ERROR,
            breadcrumb_level=logging.INFO,
        )
    ]
    before_send = None
    if PYDANTIC_AI_INSTALLED:
        from sentry_sdk.integrations.pydantic_ai import PydanticAIIntegration

        integrations.append(PydanticAIIntegration())

    if FASTMCP_INSTALLED:
        # NOTE: rely on sentry_sdk's auto-enabling for MCPIntegration so older
        # mcp versions (e.g. mcp 1.x with sentry-sdk 3.x) are skipped instead
        # of crashing startup with DidNotEnable.
        before_send = drop_mcp_client_errors
    if dsn is None:
        return
    if isinstance(dsn, AnyHttpUrl):
        dsn = str(dsn)

    sentry_init(
        dsn=dsn,
        traces_sample_rate=1.0,
        profile_session_sample_rate=1.0,
        profile_lifecycle="trace",
        environment=environment,
        integrations=integrations,
        before_send=before_send,
    )


def get_metrics_reader() -> PeriodicExportingMetricReader:
    return PeriodicExportingMetricReader(OTLPMetricExporter())


def _get_authorization_header(scopes: MutableMapping[str, Any]) -> str | None:
    headers: dict[str, str] = {
        key.lower().decode("latin-1"): value.decode("latin-1")
        for key, value in scopes["headers"]
    }
    if "authorization" not in headers:
        return None
    return headers["authorization"]


def _set_user_attributes_to_span(span: Span, token: str):
    try:
        payload: dict[str, Any] = jwt.decode(
            token, options={"verify_signature": False}
        )
        attrs = {
            "username": payload["name"],
            "user_id": payload["sub"],
            "tenant": payload["owner"],
        }
    except (jwt.PyJWTError, KeyError):
        return
    span.set_attributes(attrs)


class SuppressOtelForPathsMiddleware:
    def __init__(
        self, app: ASGIApp, patterns: tuple[re.Pattern | str, ...]
    ) -> None:
        self.app = app
        self.patterns = tuple(re.compile(p) for p in patterns)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        if not any(pattern.search(scope["path"]) for pattern in self.patterns):
            await self.app(scope, receive, send)
            return

        token = attach(set_value(_SUPPRESS_INSTRUMENTATION_KEY, True))
        try:
            await self.app(scope, receive, send)
        finally:
            detach(token)


def instrument_fastapi(app: FastAPI, settings: FastAPISettings | None = None):
    from fastapi.responses import PlainTextResponse
    from fastapi.security.utils import get_authorization_scheme_param
    from starlette.exceptions import HTTPException as StarletteHTTPException

    def _server_request_hook(span: Span, scope: dict[str, Any]) -> None:
        if (
            span
            and span.is_recording()
            and (auth_header := _get_authorization_header(scope)) is not None
        ):
            scheme, param = get_authorization_scheme_param(auth_header)
            if scheme.lower() == "bearer":
                _set_user_attributes_to_span(span, param)

    excluded_urls: list[str] | None = None
    if settings is not None and settings.EXCLUDED_ENDPOINTS:
        app.add_middleware(
            SuppressOtelForPathsMiddleware,
            patterns=settings.EXCLUDED_ENDPOINTS,
        )
        excluded_urls = [
            p.pattern if isinstance(p, re.Pattern) else p
            for p in settings.EXCLUDED_ENDPOINTS
        ]

    logfire.instrument_fastapi(
        app,
        server_request_hook=_server_request_hook,
        excluded_urls=excluded_urls,
    )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request, exc: StarletteHTTPException):
        current_span = trace.get_current_span()
        if current_span is not None and current_span.is_recording():
            current_span.set_attributes(
                {
                    "http.status_text": str(exc.detail),
                    "otel.status_description": (
                        f"{exc.status_code} / {str(exc.detail)}"
                    ),
                    "otel.status_code": "ERROR",
                }
            )
        return PlainTextResponse(
            json.dumps({"detail": str(exc.detail)}),
            status_code=exc.status_code,
        )


def instrument_logging(settings):
    class AttributedLogfireLoggingHandler(logfire.LogfireLoggingHandler):
        def fill_attributes(self, record: logging.LogRecord):
            record.SERVICE_NAME = settings.PROJECT_NAME
            record.HOST_NAME = settings.ENVIRONMENT
            return super().fill_attributes(record)

    logger = logging.getLogger()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    logfire_handler = AttributedLogfireLoggingHandler()
    logfire_handler.setFormatter(formatter)
    logger.addHandler(logfire_handler)


def instrument_metrics():
    logfire.instrument_system_metrics(base="basic")


def instrument_httpx():
    logfire.instrument_httpx()


def instrument_requests():
    logfire.instrument_requests()


def instrument_redis():
    logfire.instrument_redis(capture_statement=True)


def instrument_celery():
    logfire.instrument_celery()


def instrument_rabbit():
    from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor

    AioPikaInstrumentor().instrument(
        tracer_provider=trace.get_tracer_provider()
    )


def instrument_mongodb():
    from fastloom.db.monitoring import response_hook

    logfire.instrument_pymongo(
        capture_statement=True,
        response_hook=response_hook,
    )


def instrument_openai(client: Any | None = None):
    logfire.instrument_openai(client)


def instrument_pydantic():
    logfire.instrument_pydantic()


def instrument_pydantic_ai():
    logfire.instrument_pydantic_ai()


def instrument_asyncpg():
    logfire.instrument_asyncpg()


class Instruments(Enum):
    REDIS = member(instrument_redis)
    CELERY = member(instrument_celery)
    RABBIT = member(instrument_rabbit)
    HTTPX = member(instrument_httpx)
    REQUESTS = member(instrument_requests)
    METRICS = member(instrument_metrics)
    MONGODB = member(instrument_mongodb)
    ASYNCPG = member(instrument_asyncpg)
    PYDANTIC = member(instrument_pydantic)
    PYDANTIC_AI = member(instrument_pydantic_ai)
    OPENAI = member(instrument_openai)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return cast(Callable[..., Any], self.value)(*args, **kwargs)


type Instrument = Instruments | Callable[[], Any]


def instrument_otel(
    settings: TenantMonitoringSchema,
    only: Sequence[Instrument] = (),
    sampling: logfire.SamplingOptions | None = None,
):
    logfire.configure(
        send_to_logfire="if-token-present",
        service_name=settings.PROJECT_NAME,
        environment=settings.ENVIRONMENT,
        distributed_tracing=True,
        sampling=sampling,
        console=False,
        metrics=logfire.MetricsOptions(
            additional_readers=[get_metrics_reader()]
        )
        if getenv("OTEL_EXPORTER_OTLP_ENDPOINT") is not None
        else None,
    )

    instrument_logging(settings)
    for instrument in only:
        instrument()


def infer_broker_instruments(settings: BaseModel) -> list[Instruments]:
    instruments: list[Instruments] = []
    if isinstance(settings, RabbitmqSettings):
        instruments.append(Instruments.RABBIT)
    return instruments


def infer_instruments[T: BaseModel](settings: T) -> list[Instruments]:
    instruments: list[Instruments] = [Instruments.HTTPX]
    if isinstance(settings, RedisSettings):
        instruments.append(Instruments.REDIS)
    if isinstance(settings, MongoSettings):
        instruments.append(Instruments.MONGODB)
    if isinstance(settings, ObservabilitySettings) and settings.METRICS:
        instruments.append(Instruments.METRICS)
    if REQUESTS_INSTALLED:
        instruments.append(Instruments.REQUESTS)
    if CELERY_INSTALLED:
        instruments.append(Instruments.CELERY)
    if ASYNCPG_INSTALLED:
        instruments.append(Instruments.ASYNCPG)
    if PYDANTIC_AI_INSTALLED:
        instruments.append(Instruments.PYDANTIC_AI)
    elif OPENAI_INSTALLED:
        instruments.append(Instruments.OPENAI)
    return instruments


def instrument_brokers(settings: ObservabilitySettings) -> None:
    if not settings.OTEL_ENABLED:
        return
    for instrument in infer_broker_instruments(settings):
        instrument()


def setup_otel_config(settings: ObservabilitySettings):
    otel_config = OtelConfig.model_validate(
        settings.model_dump(), extra="ignore"
    )
    for field_name, value in otel_config:
        if value is not None:
            os.environ[field_name] = str(value)


class InitMonitoring:
    def __init__(
        self,
        settings: ObservabilitySettings,
        instruments: Sequence[Instrument] = (),
        otel_sampling: logfire.SamplingOptions | None = None,
    ):
        self.settings = settings
        self.instruments = instruments
        self.otel_sampling = otel_sampling
        setup_otel_config(settings)

    def __enter__(self):
        if int(self.settings.SENTRY_ENABLED):
            init_sentry(self.settings.SENTRY_DSN, self.settings.ENVIRONMENT)

        if int(self.settings.OTEL_ENABLED):
            instrument_otel(
                self.settings,
                only=[*self.instruments, *infer_instruments(self.settings)],
                sampling=self.otel_sampling,
            )

        return self

    def __exit__(self, exc_type, exc_val, exc_tb): ...

    def instrument(
        self, app: FastAPI, settings: FastAPISettings | None = None
    ):
        if app is not None and int(self.settings.OTEL_ENABLED):
            instrument_fastapi(app, settings)
