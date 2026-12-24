from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Callable, MutableMapping, Sequence
from enum import Enum, member
from os import getenv
from typing import TYPE_CHECKING, Any

import logfire
from jose.exceptions import JWTError
from jose.jwt import get_unverified_claims
from opentelemetry import metrics, trace
from opentelemetry.context import attach, detach, get_value, set_value
from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
    OTLPMetricExporter,
)
from opentelemetry.instrumentation.utils import _SUPPRESS_INSTRUMENTATION_KEY
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.trace import Span
from pydantic import AnyHttpUrl, BaseModel
from sentry_sdk import init as sentry_init

from fastloom.cache.settings import RedisSettings
from fastloom.db.settings import MongoSettings
from fastloom.extras import (
    FASTMCP_INSTALLED,
    PYDANTIC_AI_INSTALLED,
)
from fastloom.observability.settings import ObservabilitySettings, OtelConfig
from fastloom.settings.base import FastAPISettings
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.protocols import TenantMonitoringSchema

if TYPE_CHECKING:
    with contextlib.suppress(ImportError):
        from fastapi import FastAPI
        from fastapi.security.utils import get_authorization_scheme_param
        from fastapi.telemetry import TelemetryConfig
        from starlette.types import ASGIApp, Receive, Scope, Send

if not TYPE_CHECKING:
    try:
        from fastapi import FastAPI
        from fastapi.security.utils import get_authorization_scheme_param
    except ImportError:
        from typing import Any as FastAPI


def drop_mcp_client_errors(
    event: dict[str, Any], hint: dict[str, Any]
) -> dict[str, Any] | None:
    if event.get("logger") != "fastmcp.server.server":
        return event
    exc_info = hint.get("exc_info")
    if exc_info is None:
        return event

    from httpx import HTTPStatusError

    logged: BaseException = exc_info[1]
    for exc in (logged, logged.__cause__):
        if isinstance(exc, HTTPStatusError):
            code = exc.response.status_code
            return None if 400 <= code < 500 else event
    return event


def init_sentry(dsn: AnyHttpUrl | str | None, environment: str):
    integrations = []
    before_send = None
    if PYDANTIC_AI_INSTALLED:
        from sentry_sdk.integrations.pydantic_ai import PydanticAIIntegration

        integrations.append(PydanticAIIntegration())

    if FASTMCP_INSTALLED:
        from sentry_sdk.integrations.mcp import MCPIntegration

        integrations.append(MCPIntegration())
        before_send = drop_mcp_client_errors
    if dsn is None:
        return
    if isinstance(dsn, AnyHttpUrl):
        dsn = str(dsn)

    sentry_init(
        dsn=dsn,
        # Set traces_sample_rate to 1.0 to capture 100%
        # of transactions for performance monitoring.
        enable_tracing=True,
        traces_sample_rate=1.0,
        profiles_sample_rate=1.0,
        profile_session_sample_rate=1.0,
        profile_lifecycle="trace",
        environment=environment,
        send_default_pii=True,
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
        payload: dict[str, Any] = get_unverified_claims(token)
        attrs = {
            "username": payload["name"],
            "user_id": payload["sub"],
            "tenant": payload["owner"],
        }
    except (JWTError, KeyError):
        return
    span.set_attributes(attrs)


def _scope_matcher(
    patterns: tuple[re.Pattern | str, ...],
) -> Callable[[MutableMapping[str, Any]], bool]:
    compiled = tuple(re.compile(p) for p in patterns)

    def _matches(scope: MutableMapping[str, Any]) -> bool:
        if scope["type"] not in ("http", "websocket"):
            return False
        return any(pattern.search(scope["path"]) for pattern in compiled)

    return _matches


class SuppressOtelForPathsMiddleware:
    def __init__(
        self, app: ASGIApp, patterns: tuple[re.Pattern | str, ...]
    ) -> None:
        self.app = app
        self._matches = _scope_matcher(patterns)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if not self._matches(scope):
            await self.app(scope, receive, send)
            return

        token = attach(set_value(_SUPPRESS_INSTRUMENTATION_KEY, True))
        try:
            await self.app(scope, receive, send)
        finally:
            detach(token)


class UserSpanAttributesMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] not in ("http", "websocket") or get_value(
            _SUPPRESS_INSTRUMENTATION_KEY
        ):
            await self.app(scope, receive, send)
            return

        span = trace.get_current_span()
        if (
            span.is_recording()
            and (auth_header := _get_authorization_header(scope)) is not None
        ):
            scheme, param = get_authorization_scheme_param(auth_header)
            if scheme.lower() == "bearer":
                _set_user_attributes_to_span(span, param)
        await self.app(scope, receive, send)


def build_fastapi_telemetry(
    settings: FastAPISettings | None = None, *, enabled: bool = True
) -> TelemetryConfig:
    if not enabled:
        return {
            "tracing": False,
            "metrics": False,
            "logs": False,
            "auto_configure": False,
        }

    telemetry: TelemetryConfig = {
        "auto_configure": False,
    }
    if settings is not None and settings.EXCLUDED_ENDPOINTS:
        telemetry["exclude"] = _scope_matcher(settings.EXCLUDED_ENDPOINTS)
    return telemetry


def instrument_fastapi(app: FastAPI, settings: FastAPISettings | None = None):
    from fastapi.responses import PlainTextResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException

    app.add_middleware(UserSpanAttributesMiddleware)
    if settings is not None and settings.EXCLUDED_ENDPOINTS:
        app.add_middleware(
            SuppressOtelForPathsMiddleware,
            patterns=settings.EXCLUDED_ENDPOINTS,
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
    logfire.instrument_httpx(tracer_provider=trace.get_tracer_provider())


def instrument_requests():
    logfire.instrument_requests(tracer_provider=trace.get_tracer_provider())


def instrument_redis():
    logfire.instrument_redis(
        capture_statement=True, tracer_provider=trace.get_tracer_provider()
    )


def instrument_celery():
    logfire.instrument_celery(
        tracer_provider=trace.get_tracer_provider(),
        meter_provider=metrics.get_meter_provider(),
    )


def instrument_rabbit():
    from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor

    AioPikaInstrumentor().instrument(
        tracer_provider=trace.get_tracer_provider()
    )


def instrument_mongodb():
    from fastloom.db.monitoring import response_hook

    logfire.instrument_pymongo(
        tracer_provider=trace.get_tracer_provider(),
        capture_statement=True,
        response_hook=response_hook,
    )


def instrument_openai(client: Any | None = None):
    from openai import AsyncOpenAI, OpenAI

    if client is not None and not isinstance(client, (OpenAI, AsyncOpenAI)):
        raise ValueError("client must be an instance of OpenAI or AsyncOpenAI")

    logfire.instrument_openai(client)


def instrument_pydantic():
    logfire.instrument_pydantic()


def instrument_pydantic_ai():
    logfire.instrument_pydantic_ai()


class Instruments(Enum):
    REDIS = member(instrument_redis)
    CELERY = member(instrument_celery)
    RABBIT = member(instrument_rabbit)
    HTTPX = member(instrument_httpx)
    REQUESTS = member(instrument_requests)
    METRICS = member(instrument_metrics)
    MONGODB = member(instrument_mongodb)
    PYDANTIC = member(instrument_pydantic)
    PYDANTIC_AI = member(instrument_pydantic_ai)
    OPENAI = member(instrument_openai)


def instrument_otel(
    settings: TenantMonitoringSchema,
    only: Sequence[Instruments] = (),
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
    for item in only:
        instrument: Instruments
        args: Sequence[Any] | None = None
        if isinstance(item, Sequence):
            instrument, args = item
        else:
            instrument = item
        func: Callable = (
            instrument if callable(instrument) else instrument.value
        )
        func(*args) if args is not None else func()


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
    if PYDANTIC_AI_INSTALLED:
        instruments.append(Instruments.PYDANTIC_AI)
    return instruments


def instrument_brokers(settings: ObservabilitySettings) -> None:
    if not settings.OTEL_ENABLED:
        return
    for instrument in infer_broker_instruments(settings):
        instrument()  # type: ignore[operator]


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
        instruments: Sequence[Instruments] = (),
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
                only=self.instruments + infer_instruments(self.settings),
                sampling=self.otel_sampling,
            )

        return self

    def __exit__(self, exc_type, exc_val, exc_tb): ...

    def fastapi_telemetry(
        self, settings: FastAPISettings | None = None
    ) -> TelemetryConfig:
        return build_fastapi_telemetry(
            settings, enabled=bool(self.settings.OTEL_ENABLED)
        )

    def instrument(
        self, app: FastAPI, settings: FastAPISettings | None = None
    ):
        if app is not None and int(self.settings.OTEL_ENABLED):
            instrument_fastapi(app, settings)
