from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient
from opentelemetry.context import get_value
from opentelemetry.instrumentation.utils import _SUPPRESS_INSTRUMENTATION_KEY
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from fastloom.monitoring import (
    InitMonitoring,
    Instruments,
    build_fastapi_telemetry,
    drop_mcp_client_errors,
    infer_broker_instruments,
    infer_instruments,
    instrument_brokers,
    instrument_fastapi,
)
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import FastAPISettings
from fastloom.signals.kafka.settings import KafkaSettings
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.test.utils import generate_token, token_to_header


class _HybridSettings(
    ObservabilitySettings, RabbitmqSettings, KafkaSettings
): ...


def _hybrid_settings(**overrides) -> _HybridSettings:
    return _HybridSettings(
        ENVIRONMENT="test",
        PROJECT_NAME="fastloom_test",
        RABBIT_URI="amqp://guest:guest@localhost:5672/",
        KAFKA_URI="localhost:9092",
        **overrides,
    )


def _observability_settings(**overrides) -> ObservabilitySettings:
    return ObservabilitySettings(
        ENVIRONMENT="test", PROJECT_NAME="fastloom_test", **overrides
    )


def test_infer_broker_instruments_detects_rabbit_only_of_the_two():
    assert infer_broker_instruments(_hybrid_settings()) == [Instruments.RABBIT]


def test_kafka_is_traced_by_faststream_not_the_otel_instrumentor():
    settings = KafkaSettings(KAFKA_URI="broker:9092")
    assert infer_broker_instruments(settings) == []


def test_infer_broker_instruments_rabbit_only():
    settings = RabbitmqSettings(
        RABBIT_URI="amqp://guest:guest@localhost:5672/"
    )
    assert infer_broker_instruments(settings) == [Instruments.RABBIT]


def test_infer_broker_instruments_empty_without_broker_settings():
    assert infer_broker_instruments(_observability_settings()) == []


def test_infer_instruments_no_longer_includes_broker_instruments():
    # moved to infer_broker_instruments/instrument_brokers — see
    # docs/signals.md#ordering
    instruments = infer_instruments(_hybrid_settings())
    assert Instruments.RABBIT not in instruments
    assert not hasattr(Instruments, "KAFKA")


def test_instrument_brokers_noop_when_otel_disabled(monkeypatch):
    mocked_infer = Mock()
    monkeypatch.setattr(
        "fastloom.monitoring.infer_broker_instruments", mocked_infer
    )

    instrument_brokers(_observability_settings(OTEL_ENABLED=0))

    mocked_infer.assert_not_called()


def _mcp_event(status: int | None, *, logger: str = "fastmcp.server.server"):
    import httpx

    if status is None:
        exc: BaseException = RuntimeError("fastmcp fell over")
    else:
        request = httpx.Request("GET", "http://localhost/thing")
        response = httpx.Response(status, request=request)
        try:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as e:
                raise ValueError(f"HTTP error {status}") from e
        except ValueError as e:
            exc = e
    return (
        {"logger": logger},
        {"exc_info": (type(exc), exc, exc.__traceback__)},
    )


@pytest.mark.parametrize("status", [400, 403, 404, 409, 422, 499])
def test_drop_mcp_client_errors_discards_client_errors(status):
    event, hint = _mcp_event(status)

    assert drop_mcp_client_errors(event, hint) is None


@pytest.mark.parametrize("status", [500, 502, 503])
def test_drop_mcp_client_errors_keeps_server_errors(status):
    event, hint = _mcp_event(status)

    assert drop_mcp_client_errors(event, hint) is event


def test_drop_mcp_client_errors_keeps_non_http_failures():
    event, hint = _mcp_event(None)

    assert drop_mcp_client_errors(event, hint) is event


def test_drop_mcp_client_errors_ignores_other_loggers():
    event, hint = _mcp_event(404, logger="assistant.repo.chart")

    assert drop_mcp_client_errors(event, hint) is event


def test_drop_mcp_client_errors_keeps_events_without_exceptions():
    event = {"logger": "fastmcp.server.server"}

    assert drop_mcp_client_errors(event, {}) is event


def test_drop_mcp_client_errors_ignores_a_merely_contextual_client_error():
    import httpx

    request = httpx.Request("GET", "http://localhost/thing")
    response = httpx.Response(404, request=request)
    try:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            # deliberately unchained: __cause__ stays None, __context__ is set
            raise RuntimeError("a real bug while handling it")  # noqa: B904
    except RuntimeError as e:
        exc = e

    assert exc.__cause__ is None
    assert isinstance(exc.__context__, httpx.HTTPStatusError)

    event = {"logger": "fastmcp.server.server"}
    hint = {"exc_info": (type(exc), exc, exc.__traceback__)}

    assert drop_mcp_client_errors(event, hint) is event


def test_drop_mcp_client_errors_survives_a_cyclic_cause_chain():
    a, b = ValueError("a"), TypeError("b")
    try:
        try:
            raise a from b
        except ValueError:
            raise b from a
    except TypeError:
        pass

    assert a.__cause__ is b and b.__cause__ is a

    event = {"logger": "fastmcp.server.server"}
    hint = {"exc_info": (type(a), a, a.__traceback__)}

    assert drop_mcp_client_errors(event, hint) is event


def test_instruments_are_enum_members() -> None:
    assert Instruments.RABBIT in Instruments
    assert all(callable(instrument.value) for instrument in Instruments)


def test_build_fastapi_telemetry_options() -> None:
    assert build_fastapi_telemetry(enabled=False) == {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "auto_configure": False,
    }
    assert build_fastapi_telemetry() == {"auto_configure": False}
    assert build_fastapi_telemetry(
        FastAPISettings(PROJECT_NAME="demo", EXCLUDED_ENDPOINTS=())
    ) == {"auto_configure": False}

    disabled_monitor = InitMonitoring(_observability_settings(OTEL_ENABLED=0))
    assert disabled_monitor.fastapi_telemetry()["tracing"] is False
    enabled_monitor = InitMonitoring(_observability_settings(OTEL_ENABLED=1))
    enabled_cfg = enabled_monitor.fastapi_telemetry(
        FastAPISettings(PROJECT_NAME="demo")
    )
    assert enabled_cfg["auto_configure"] is False
    assert "meter_provider" not in enabled_cfg
    assert callable(enabled_cfg["exclude"])


def test_native_fastapi_telemetry_tags_user_and_excludes_paths() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    settings = FastAPISettings(PROJECT_NAME="demo")
    telemetry = build_fastapi_telemetry(settings)
    telemetry["tracer_provider"] = provider

    app = FastAPI(telemetry=telemetry)
    suppressed: list[bool] = []

    @app.get("/items")
    async def items() -> dict[str, str]:
        suppressed.append(bool(get_value(_SUPPRESS_INSTRUMENTATION_KEY)))
        return {"ok": "yes"}

    @app.get("/healthcheck")
    async def healthcheck() -> dict[str, str]:
        suppressed.append(bool(get_value(_SUPPRESS_INSTRUMENTATION_KEY)))
        return {"status": "ok"}

    @app.get("/api/demo/healthcheck")
    async def prefixed_healthcheck() -> dict[str, str]:
        suppressed.append(bool(get_value(_SUPPRESS_INSTRUMENTATION_KEY)))
        return {"status": "ok"}

    @app.get("/boom")
    async def boom() -> None:
        raise HTTPException(status_code=418, detail="teapot")

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("ok")
        await ws.close()

    instrument_fastapi(app, settings)
    token = generate_token('{"name": "Alice", "sub": "u-1", "owner": "acme"}')
    incomplete_token = generate_token('{"name": "Bob", "sub": "u-2"}')

    with TestClient(app) as client:
        assert (
            client.get("/items", headers=token_to_header(token)).status_code
            == 200
        )
        assert client.get("/healthcheck").status_code == 200
        assert client.get("/api/demo/healthcheck").status_code == 200
        boom_res = client.get("/boom")
        assert boom_res.status_code == 418
        assert boom_res.json() == {"detail": "teapot"}
        with client.websocket_connect(
            "/ws", headers=token_to_header(token)
        ) as ws:
            assert ws.receive_text() == "ok"

        for bad_headers in (
            {},
            {"Authorization": "Basic dXNlcjpwYXNz"},
            {"Authorization": "Bearer not-a-jwt"},
            token_to_header(incomplete_token),
        ):
            assert client.get("/items", headers=bad_headers).status_code == 200

    assert suppressed == [False, True, True, False, False, False, False]
    http_spans = [
        s
        for s in exporter.get_finished_spans()
        if s.attributes and "http.route" in s.attributes
    ]
    routes = {
        s.attributes["http.route"]: s for s in http_spans if s.attributes
    }
    assert "/healthcheck" not in routes
    assert "/api/demo/healthcheck" not in routes
    assert routes["/boom"].attributes["http.status_text"] == "teapot"
    assert routes["/boom"].attributes["otel.status_code"] == "ERROR"

    items_spans = [
        s
        for s in http_spans
        if s.attributes and s.attributes["http.route"] == "/items"
    ]
    assert items_spans[0].attributes["username"] == "Alice"
    assert items_spans[0].attributes["user_id"] == "u-1"
    assert items_spans[0].attributes["tenant"] == "acme"
    for span in items_spans[1:]:
        assert "username" not in span.attributes
        assert "tenant" not in span.attributes

    ws_spans = [
        s
        for s in exporter.get_finished_spans()
        if s.attributes
        and s.attributes.get("username") == "Alice"
        and s.attributes.get("http.route") != "/items"
    ]
    assert ws_spans


async def test_excluded_path_detaches_and_leaves_caller_span() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    settings = FastAPISettings(
        PROJECT_NAME="demo",
        EXCLUDED_ENDPOINTS=(r"/healthcheck", r"/excluded-fail"),
    )
    telemetry = build_fastapi_telemetry(settings)
    telemetry["tracer_provider"] = provider

    app = FastAPI(telemetry=telemetry)

    @app.get("/healthcheck")
    async def healthcheck() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/excluded-fail")
    async def excluded_fail() -> None:
        raise RuntimeError("boom")

    instrument_fastapi(app, settings)
    token = generate_token('{"name": "Alice", "sub": "u-1", "owner": "acme"}')
    tracer = provider.get_tracer(__name__)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
        base_url="http://testserver",
    ) as client:
        with tracer.start_as_current_span("caller-span"):
            res = await client.get(
                "/healthcheck", headers=token_to_header(token)
            )
            assert res.status_code == 200

        with pytest.raises(RuntimeError, match="boom"):
            await client.get("/excluded-fail")

    assert not get_value(_SUPPRESS_INSTRUMENTATION_KEY)
    caller_spans = [
        s for s in exporter.get_finished_spans() if s.name == "caller-span"
    ]
    assert len(caller_spans) == 1
    assert "username" not in (caller_spans[0].attributes or {})
    assert "user_id" not in (caller_spans[0].attributes or {})
    assert "tenant" not in (caller_spans[0].attributes or {})
