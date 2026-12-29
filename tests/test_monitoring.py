from unittest.mock import Mock

import httpx2
import logfire
import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient
from opentelemetry.context import get_value
from opentelemetry.instrumentation.utils import _SUPPRESS_INSTRUMENTATION_KEY
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from sentry_sdk.types import Event, Hint

from fastloom.monitoring import (
    Instruments,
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


def test_instrument_brokers_invokes_inferred_enum_members(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(
        "fastloom.monitoring.infer_broker_instruments",
        lambda _settings: [Instruments.RABBIT],
    )
    monkeypatch.setattr(
        Instruments.RABBIT,
        "_value_",
        lambda: called.append("rabbit"),
    )

    instrument_brokers(_observability_settings(OTEL_ENABLED=1))

    assert called == ["rabbit"]


def _mcp_event(status: int | None, *, logger: str = "fastmcp.server.server"):
    if status is None:
        exc: BaseException = RuntimeError("fastmcp fell over")
    else:
        request = httpx2.Request("GET", "http://localhost/thing")
        response = httpx2.Response(status, request=request)
        try:
            try:
                response.raise_for_status()
            except httpx2.HTTPStatusError as e:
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
    event: Event = {"logger": "fastmcp.server.server"}

    assert drop_mcp_client_errors(event, {}) is event


def test_drop_mcp_client_errors_ignores_a_merely_contextual_client_error():
    request = httpx2.Request("GET", "http://localhost/thing")
    response = httpx2.Response(404, request=request)
    try:
        try:
            response.raise_for_status()
        except httpx2.HTTPStatusError:
            # deliberately unchained: __cause__ stays None, __context__ is set
            raise RuntimeError("a real bug while handling it")  # noqa: B904
    except RuntimeError as e:
        exc = e

    assert exc.__cause__ is None
    assert isinstance(exc.__context__, httpx2.HTTPStatusError)

    event: Event = {"logger": "fastmcp.server.server"}
    hint: Hint = {"exc_info": (type(exc), exc, exc.__traceback__)}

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

    event: Event = {"logger": "fastmcp.server.server"}
    hint: Hint = {"exc_info": (type(a), a, a.__traceback__)}

    assert drop_mcp_client_errors(event, hint) is event


def test_init_sentry_skips_incompatible_mcp_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sentry_sdk
    from sentry_sdk.integrations import DidNotEnable
    from sentry_sdk.integrations.mcp import MCPIntegration

    import fastloom.monitoring as monitoring

    def _reject_old_mcp() -> None:
        raise DidNotEnable("Integration only supports mcp 2.0 or newer.")

    monkeypatch.setattr(monitoring, "FASTMCP_INSTALLED", True)
    monkeypatch.setattr(
        MCPIntegration, "setup_once", staticmethod(_reject_old_mcp)
    )

    try:
        monitoring.init_sentry("http://key@localhost:9999/1", "test")
        client = sentry_sdk.get_client()
        assert client.options["before_send"] is drop_mcp_client_errors
        assert "mcp" not in client.integrations
    finally:
        sentry_sdk.init()


def test_instruments_are_enum_members() -> None:
    assert Instruments.RABBIT in Instruments
    assert all(callable(instrument.value) for instrument in Instruments)


def test_logfire_instrument_fastapi_tags_user_and_excludes_paths() -> None:
    exporter = InMemorySpanExporter()
    logfire.configure(
        send_to_logfire=False,
        console=False,
        additional_span_processors=[SimpleSpanProcessor(exporter)],
    )
    settings = FastAPISettings(PROJECT_NAME="demo")

    app = FastAPI()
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
        and s.attributes.get("http.route") == "/ws"
    ]
    assert ws_spans


async def test_excluded_path_detaches_suppression_on_error() -> None:
    exporter = InMemorySpanExporter()
    logfire.configure(
        send_to_logfire=False,
        console=False,
        additional_span_processors=[SimpleSpanProcessor(exporter)],
    )
    settings = FastAPISettings(
        PROJECT_NAME="demo",
        EXCLUDED_ENDPOINTS=(r"/excluded-fail",),
    )

    app = FastAPI()

    @app.get("/excluded-fail")
    async def excluded_fail() -> None:
        raise RuntimeError("boom")

    instrument_fastapi(app, settings)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app, raise_app_exceptions=True),
        base_url="http://testserver",
    ) as client:
        with pytest.raises(RuntimeError, match="boom"):
            await client.get("/excluded-fail")

    assert not get_value(_SUPPRESS_INSTRUMENTATION_KEY)
    assert exporter.get_finished_spans() == ()
