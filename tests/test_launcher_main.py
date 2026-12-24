from unittest.mock import MagicMock, Mock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

import fastloom.launcher.main as launcher_main
from fastloom.healthcheck.handler import init_healthcheck
from fastloom.launcher.schemas import App
from fastloom.launcher.settings import LauncherSettings
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import FastAPISettings
from fastloom.signals.kafka.settings import KafkaSettings
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.settings import Configs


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
    service_app = Mock(additional_instruments=[], otel_sampling=None)
    monitoring = MagicMock()
    monitor = monitoring.return_value.__enter__.return_value
    monitor.fastapi_telemetry.return_value = None

    mocks = {
        "Configs": configs,
        "get_settings_cls": Mock(),
        "get_tenant_cls": Mock(),
        "get_app": Mock(return_value=service_app),
        "setup_brokers": Mock(),
        "RabbitSubscriber": Mock(router=APIRouter()),
        "KafkaSubscriber": Mock(router=APIRouter()),
        "InitMonitoring": monitoring,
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


def test_routes_mount_under_prefix_and_internal_routes_stay_bare():
    configs = Configs.__new__(Configs)
    configs.general = FastAPISettings(PROJECT_NAME="demo")
    Configs.bind(configs)

    public = APIRouter()
    internal = APIRouter()

    @public.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "yes"}

    @internal.get("/secret")
    async def secret() -> dict[str, str]:
        return {"internal": "yes"}

    app = FastAPI()
    service = App(
        routes=[(public, "", "Public")],
        internal_routes=[(internal, "", "Internal")],
    )
    try:
        service.load_routes(app)
        init_healthcheck(app, [], prefix="/api/demo")
    finally:
        Configs.unbind()

    client = TestClient(app)
    assert client.get("/api/demo/ping").status_code == 200
    assert client.get("/ping").status_code == 404
    assert client.get("/secret").status_code == 200
    assert client.get("/api/demo/secret").status_code == 404
    assert client.get("/healthcheck").status_code == 200
    assert client.get("/api/demo/healthcheck").status_code == 200
