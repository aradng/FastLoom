from datetime import date
from typing import Annotated
from unittest.mock import MagicMock, Mock

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from freezegun import freeze_time
from granian.constants import HTTPModes, Interfaces, Loops
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

import fastloom.launcher.main as launcher_main
from fastloom.launcher.schemas import App
from fastloom.launcher.settings import LauncherSettings
from fastloom.mcp.lifehooks import get_mcp, get_mcp_asgi
from fastloom.mcp.settings import MCPSettings
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import FastAPISettings
from fastloom.signals.kafka.settings import KafkaSettings
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.settings import Configs


class _LauncherTestSettings(
    ObservabilitySettings, RabbitmqSettings, KafkaSettings, FastAPISettings
): ...


class _FullLauncherSettings(
    ObservabilitySettings, LauncherSettings, FastAPISettings, MCPSettings
): ...


@pytest.fixture(autouse=True)
def _clean_singletons():
    with Configs.unbound():
        get_mcp.cache_clear()
        get_mcp_asgi.cache_clear()
        try:
            yield
        finally:
            get_mcp.cache_clear()
            get_mcp_asgi.cache_clear()


def _bind_settings(settings: BaseModel) -> None:
    configs = Configs.__new__(Configs)
    configs.general = settings
    Configs.bind(configs)


def _sub_app(label: str) -> Starlette:
    async def index(_request):
        return JSONResponse({"mount": label})

    return Starlette(routes=[Route("/", index)])


def _build_launcher_app(
    monkeypatch: pytest.MonkeyPatch,
    settings: _FullLauncherSettings,
    service_app: App,
) -> FastAPI:
    def _fake_configs(_settings_cls, _tenant_cls):
        _bind_settings(settings)
        tenant_schema = MagicMock()
        tenant_schema.get_schema.return_value = {"type": "object"}
        Configs.self.tenant_schema = tenant_schema

    monkeypatch.setattr(launcher_main, "get_settings_cls", Mock())
    monkeypatch.setattr(launcher_main, "get_tenant_cls", Mock())
    monkeypatch.setattr(launcher_main, "get_app", lambda: service_app)
    monkeypatch.setattr(launcher_main, "setup_brokers", Mock())
    monkeypatch.setattr(
        launcher_main,
        "Configs",
        type(
            "_CfgProxy",
            (),
            {
                "__new__": lambda cls, *a, **kw: _fake_configs(*a, **kw),
                "__class_getitem__": lambda cls, _item: Configs,
                "cache_enabled": False,
            },
        ),
    )
    return launcher_main.app.__wrapped__()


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
    granian_cls = MagicMock()
    monkeypatch.setattr(launcher_main, "Configs", configs)
    monkeypatch.setattr(launcher_main, "get_settings_cls", Mock())
    monkeypatch.setattr(launcher_main, "get_tenant_cls", Mock())
    monkeypatch.setattr(launcher_main, "Granian", granian_cls)

    launcher_main.main()

    assert granian_cls.call_args.kwargs["address"] == host
    granian_cls.return_value.serve.assert_called_once_with()


@pytest.mark.parametrize(
    ("debug", "respawn_setting", "expected_respawn"),
    [
        (False, True, True),
        (False, False, False),
        (True, True, False),
    ],
)
def test_main_configures_granian_defaults_and_respawn(
    monkeypatch,
    debug: bool,
    respawn_setting: bool,
    expected_respawn: bool,
):
    monkeypatch.delenv("APP_HOST", raising=False)
    configs = MagicMock()
    configs.__getitem__.return_value.general = LauncherSettings(
        DEBUG=debug,
        WORKERS=8,
        HTTP_MODE="1",
        BACKLOG=4096,
        BACKPRESSURE=2048,
        ACCESS_LOG=False,
        RESPAWN_FAILED_WORKERS=respawn_setting,
    )
    granian_cls = MagicMock()
    monkeypatch.setattr(launcher_main, "Configs", configs)
    monkeypatch.setattr(launcher_main, "get_settings_cls", Mock())
    monkeypatch.setattr(launcher_main, "get_tenant_cls", Mock())
    monkeypatch.setattr(launcher_main, "Granian", granian_cls)
    monkeypatch.setattr(launcher_main.sys, "platform", "linux")

    launcher_main.main()

    assert granian_cls.call_args.kwargs == {
        "target": "fastloom.launcher.main:app",
        "address": "0.0.0.0",
        "port": 8000,
        "interface": Interfaces.ASGI,
        "workers": 8,
        "loop": Loops.uvloop,
        "http": HTTPModes.http1,
        "backlog": 4096,
        "backpressure": 2048,
        "log_access": False,
        "respawn_failed_workers": expected_respawn,
        "reload": debug,
        "factory": True,
    }
    granian_cls.return_value.serve.assert_called_once_with()


def test_public_subapp_isolates_internal_routes_and_shares_overrides(
    monkeypatch: pytest.MonkeyPatch,
):
    def get_value() -> str:
        return "real"

    public = APIRouter()
    internal = APIRouter()

    @public.get("/ping")
    async def ping(
        val: Annotated[str, Depends(get_value)],
    ) -> dict[str, str]:
        return {"val": val}

    @internal.get("/secret")
    async def secret() -> dict[str, str]:
        return {"internal": "yes"}

    settings = _FullLauncherSettings(
        ENVIRONMENT="test", PROJECT_NAME="demo", OTEL_ENABLED=0
    )
    built = _build_launcher_app(
        monkeypatch,
        settings,
        App(
            routes=[(public, "/v1", "Public")],
            internal_routes=[(internal, "/priv", "Internal")],
            mounts=[
                ("/static", _sub_app("static")),
                ("/named", _sub_app("named"), "assets"),
            ],
        ),
    )
    built.dependency_overrides[get_value] = lambda: "overridden"

    client = TestClient(built)
    assert client.get("/api/demo/v1/ping").json() == {"val": "overridden"}
    assert client.get("/v1/ping").status_code == 404
    assert client.get("/priv/secret").status_code == 200
    assert client.get("/api/demo/priv/secret").status_code == 404
    assert client.get("/healthcheck").status_code == 200
    assert client.get("/api/demo/healthcheck").status_code == 200
    assert client.get("/api/demo/static/").json() == {"mount": "static"}
    assert client.get("/api/demo/named/").json() == {"mount": "named"}

    public_mount = next(
        r
        for r in built.routes
        if isinstance(r, Mount) and r.path == "/api/demo"
    )
    assert isinstance(public_mount.app, FastAPI)
    sub_mounts = {
        r.path: r for r in public_mount.app.routes if isinstance(r, Mount)
    }
    assert sub_mounts["/named"].name == "assets"
    assert sub_mounts["/static"].name is None

    openapi = client.get("/api/demo/openapi.json").json()
    assert openapi["servers"] == [{"url": "/api/demo"}]
    assert "/v1/ping" in openapi["paths"]
    assert "/v1/ping" in built.openapi()["paths"]
    assert "/healthcheck" in openapi["paths"]
    assert "/priv/secret" not in openapi["paths"]
    assert "/tenant_settings" not in openapi["paths"]
    assert "/reload" not in openapi["paths"]


@pytest.mark.parametrize("settings_public", [False, True])
def test_system_endpoints_respect_settings_public(
    monkeypatch: pytest.MonkeyPatch, settings_public: bool
):
    settings = _FullLauncherSettings(
        ENVIRONMENT="test",
        PROJECT_NAME="demo",
        OTEL_ENABLED=0,
        SETTINGS_PUBLIC=settings_public,
    )
    built = _build_launcher_app(monkeypatch, settings, App())
    client = TestClient(built)

    assert client.get("/tenant_schema").status_code == 200
    assert client.get("/api/demo/tenant_schema").status_code == (
        200 if settings_public else 404
    )
    openapi_paths = set(client.get("/api/demo/openapi.json").json()["paths"])
    assert ("/tenant_schema" in openapi_paths) is settings_public


@pytest.mark.parametrize("docs_enabled", [True, False])
def test_docs_urls_follow_docs_enabled(
    monkeypatch: pytest.MonkeyPatch, docs_enabled: bool
):
    settings = _FullLauncherSettings(
        ENVIRONMENT="test",
        PROJECT_NAME="demo",
        DOCS_ENABLED=docs_enabled,
        OTEL_ENABLED=0,
    )
    built = _build_launcher_app(monkeypatch, settings, App())
    client = TestClient(built)

    expected = 200 if docs_enabled else 404
    assert client.get("/api/demo/docs").status_code == expected
    assert client.get("/api/demo/redoc").status_code == expected
    assert client.get("/api/demo/openapi.json").status_code == expected
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    if docs_enabled:
        assert "/api/demo/openapi.json" in client.get("/api/demo/docs").text


def test_eager_route_compilation_survives_freezegun(
    monkeypatch: pytest.MonkeyPatch,
):
    router = APIRouter()

    @router.get("/day")
    async def get_day(day: date) -> dict[str, str]:
        return {"day": day.isoformat()}

    settings = _FullLauncherSettings(
        ENVIRONMENT="test", PROJECT_NAME="demo", OTEL_ENABLED=0
    )
    built = _build_launcher_app(
        monkeypatch, settings, App(routes=[(router, "", "Dates")])
    )

    with freeze_time("2026-01-01"):
        res = TestClient(built).get(
            "/api/demo/day", params={"day": "2026-01-01"}
        )
    assert res.status_code == 200
    assert res.json() == {"day": "2026-01-01"}


def test_mcp_exact_route_preserves_asyncapi_404_and_hides_internal_routes(
    monkeypatch: pytest.MonkeyPatch,
):
    public = APIRouter()
    internal = APIRouter()

    @public.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "yes"}

    @internal.get("/secret")
    async def secret() -> dict[str, str]:
        return {"secret": "no"}

    settings = _FullLauncherSettings(
        ENVIRONMENT="test",
        PROJECT_NAME="demo",
        OTEL_ENABLED=0,
        MCP_ENABLED=True,
        MCP_OPENAPI=True,
        SETTINGS_PUBLIC=False,
    )
    built = _build_launcher_app(
        monkeypatch,
        settings,
        App(
            routes=[(public, "", "Public")],
            internal_routes=[(internal, "", "Internal")],
        ),
    )

    public_mount = next(
        r
        for r in built.routes
        if isinstance(r, Mount) and r.path == "/api/demo"
    )
    assert isinstance(public_mount.app, FastAPI)
    asyncapi = APIRouter()

    @asyncapi.get("/rabbitapi")
    async def rabbitapi() -> dict[str, bool]:
        return {"docs": True}

    public_mount.app.include_router(asyncapi)

    with TestClient(built) as client:
        assert client.get("/api/demo/ping").status_code == 200
        assert client.get("/api/demo/rabbitapi").status_code == 200

        missing = client.get("/api/demo/does-not-exist")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Not Found"}

        init_res = client.post(
            "/api/demo/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert init_res.status_code == 200
        assert client.post("/mcp").status_code == 404

        tools_res = client.post(
            "/api/demo/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert tools_res.status_code == 200
        assert "ping_ping_get" in tools_res.text
        assert "secret" not in tools_res.text
        assert "tenant_settings" not in tools_res.text
        assert "reload" not in tools_res.text
