import warnings
from collections.abc import AsyncIterator
from datetime import date
from typing import Annotated
from unittest.mock import MagicMock, Mock

import freezegun
import httpx
import pytest
from fastapi import APIRouter, Depends, Form, Request
from fastapi.exceptions import FastAPIDeprecationWarning
from fastapi.testclient import TestClient

import fastloom.launcher.main as launcher_main
from fastloom.launcher.schemas import App
from fastloom.launcher.settings import LauncherSettings
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import FastAPISettings, FormLimitsConfig
from fastloom.signals.kafka.settings import KafkaSettings
from fastloom.signals.rabbit.settings import RabbitmqSettings


class _LauncherTestSettings(
    ObservabilitySettings, RabbitmqSettings, KafkaSettings, FastAPISettings
): ...


def test_app_instruments_and_constructs_subscribers_before_get_app(
    monkeypatch,
):
    settings = _LauncherTestSettings(
        ENVIRONMENT="test",
        PROJECT_NAME="fastloom_test",
        RABBIT_URI="amqp://guest:guest@localhost:5672/",
        KAFKA_URI="localhost:9092",
        SENTRY_ENABLED=1,
    )
    configs = MagicMock()
    configs.__getitem__.return_value.general = settings

    manager = Mock()
    service_app = Mock(
        additional_instruments=[], otel_sampling=None, dependencies=[]
    )

    mocks = {
        "Configs": configs,
        "get_settings_cls": Mock(),
        "get_tenant_cls": Mock(),
        "get_app": Mock(return_value=service_app),
        "setup_brokers": Mock(),
        "RabbitSubscriber": Mock(router=APIRouter()),
        "KafkaSubscriber": Mock(router=APIRouter()),
        "InitMonitoring": MagicMock(),
    }
    for name, mock in mocks.items():
        manager.attach_mock(mock, name)
        monkeypatch.setattr(launcher_main, name, mock)

    launcher_main.app.__wrapped__()

    call_order = [call[0] for call in manager.mock_calls]
    positions = [
        call_order.index(name)
        for name in ("setup_brokers", "get_app", "InitMonitoring")
    ]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("env", "host"), [("127.0.0.1", "127.0.0.1"), (None, "0.0.0.0")]
)
def test_main_binds_to_the_host_from_the_environment(
    monkeypatch, env: str | None, host: str
):
    if env is None:
        monkeypatch.delenv("APP_HOST", raising=False)
    else:
        monkeypatch.setenv("APP_HOST", env)
    configs = MagicMock()
    configs.__getitem__.return_value.general = LauncherSettings()
    run = Mock()
    monkeypatch.setattr(launcher_main, "Configs", configs)
    monkeypatch.setattr(launcher_main, "get_settings_cls", Mock())
    monkeypatch.setattr(launcher_main, "get_tenant_cls", Mock())
    monkeypatch.setattr(launcher_main.uvicorn, "run", run)

    launcher_main.main()

    assert run.call_args.kwargs["host"] == host


def test_app_wires_limits_dependencies_and_lifespan_client(monkeypatch):
    settings = _LauncherTestSettings(
        ENVIRONMENT="test",
        PROJECT_NAME="fastloom_test",
        RABBIT_URI="amqp://guest:guest@localhost:5672/",
        KAFKA_URI="localhost:9092",
        MAX_BODY_SIZE=16,
        FORM_LIMITS=FormLimitsConfig(max_fields=1),
    )
    configs = MagicMock()
    configs.cache_enabled = False
    configs.__getitem__.return_value.general = settings

    events: list[str] = []

    async def lifespan_dep() -> AsyncIterator[str]:
        events.append("enter")
        yield "ready"
        events.append("exit")

    LifespanDep = Annotated[str, Depends(lifespan_dep, scope="lifespan")]
    router = APIRouter()

    @router.post("/echo")
    async def echo(body: dict[str, str]) -> dict[str, str]:
        return body

    @router.post("/form")
    async def form_endpoint(
        a: Annotated[str, Form()], b: Annotated[str | None, Form()] = None
    ) -> dict[str, str | None]:
        return {"a": a, "b": b}

    @router.get("/state")
    async def state_endpoint(request: Request) -> dict[str, bool]:
        client = request.state.iam_client
        return {
            "is_client": isinstance(client, httpx.AsyncClient),
            "open": not client.is_closed,
        }

    @router.get("/dated")
    async def dated_endpoint(day: date) -> dict[str, str]:
        return {"day": day.isoformat()}

    service_app = App(
        routes=[(router, "", "Test")],
        dependencies=[LifespanDep],
    )
    monkeypatch.setattr(launcher_main, "Configs", configs)
    monkeypatch.setattr(launcher_main, "get_settings_cls", Mock())
    monkeypatch.setattr(launcher_main, "get_tenant_cls", Mock())
    monkeypatch.setattr(
        launcher_main, "get_app", Mock(return_value=service_app)
    )
    monkeypatch.setattr(launcher_main, "setup_brokers", Mock())
    monkeypatch.setattr(
        launcher_main, "RabbitSubscriber", Mock(router=APIRouter())
    )
    monkeypatch.setattr(
        launcher_main, "KafkaSubscriber", Mock(router=APIRouter())
    )
    monkeypatch.setattr(launcher_main, "init_streams", Mock())
    monkeypatch.setattr(launcher_main, "setup_http_cache", Mock())
    monkeypatch.setattr(App, "load_system_endpoints", Mock())

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", FastAPIDeprecationWarning)
        built = launcher_main.app.__wrapped__()

    assert not [
        w for w in caught if issubclass(w.category, FastAPIDeprecationWarning)
    ]

    with TestClient(built) as client:
        assert events == ["enter"]
        assert client.get("/state").json() == {"is_client": True, "open": True}
        assert client.get("/api/fastloom_test/state").json() == {
            "is_client": True,
            "open": True,
        }
        assert client.get("/openapi.json").json()["servers"] == [
            {"url": "/api/fastloom_test"}
        ]
        assert client.post("/echo", json={"a": "1"}).status_code == 200
        assert (
            client.post(
                "/echo", json={"payload": "0123456789abcdef"}
            ).status_code
            == 413
        )
        assert (
            client.post("/form", data={"a": "1", "b": "2"}).status_code == 400
        )
        with freezegun.freeze_time("2026-03-05T12:00:00+00:00"):
            assert client.get(
                "/dated", params={"day": "2026-03-05"}
            ).json() == {"day": "2026-03-05"}

    assert events == ["enter", "exit"]
