import warnings
from datetime import date
from unittest.mock import MagicMock, Mock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from freezegun import freeze_time
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

import fastloom.launcher.main as launcher_main
from fastloom.healthcheck.handler import init_healthcheck
from fastloom.launcher.schemas import App
from fastloom.launcher.settings import LauncherSettings
from fastloom.mcp.lifehooks import get_mcp, get_mcp_asgi
from fastloom.mcp.settings import MCPSettings
from fastloom.observability.settings import ObservabilitySettings
from fastloom.settings.base import FastAPISettings
from fastloom.signals.kafka.depends import get_kafka_router
from fastloom.signals.kafka.settings import KafkaSettings, KafkaSubscriptable
from fastloom.signals.rabbit.depends import (
    RabbitSubscriptable,
    get_rabbit_router,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.tenant.handler import init_settings_endpoints
from fastloom.tenant.settings import Configs


class _LauncherTestSettings(
    ObservabilitySettings, RabbitmqSettings, KafkaSettings, FastAPISettings
): ...


class _FullLauncherSettings(
    ObservabilitySettings, LauncherSettings, FastAPISettings, MCPSettings
): ...


@pytest.fixture(autouse=True)
def _clean_singletons():
    Configs.unbind()
    get_mcp.cache_clear()
    get_mcp_asgi.cache_clear()
    yield
    Configs.unbind()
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
    _bind_settings(FastAPISettings(PROJECT_NAME="demo"))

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
        routes=[(public, "/v1", "Public")],
        internal_routes=[(internal, "/priv", "Internal")],
    )
    service.load_routes(app)
    service.load_healthchecks(app)

    client = TestClient(app)
    assert client.get("/api/demo/v1/ping").status_code == 200
    assert client.get("/v1/ping").status_code == 404
    assert client.get("/priv/secret").status_code == 200
    assert client.get("/api/demo/priv/secret").status_code == 404
    assert client.get("/healthcheck").status_code == 200
    assert client.get("/api/demo/healthcheck").status_code == 200

    openapi_paths = set(app.openapi()["paths"])
    assert "/api/demo/v1/ping" in openapi_paths
    assert "/api/demo/healthcheck" in openapi_paths
    assert "/priv/secret" not in openapi_paths
    assert "/healthcheck" not in openapi_paths


def test_init_healthcheck_empty_prefix_registers_once_in_schema():
    app = FastAPI()
    init_healthcheck(app, [], prefix="")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        paths = set(app.openapi()["paths"])
    assert paths == {"/healthcheck"}
    assert not caught


@pytest.mark.parametrize("field", ["routes", "internal_routes"])
def test_load_routes_rejects_prefix_without_leading_slash(field: str):
    _bind_settings(FastAPISettings(PROJECT_NAME="demo"))
    router = APIRouter()
    service = App(**{field: [(router, "v1", "Bad")]})
    with pytest.raises(ValueError, match="start with '/'"):
        service.load_routes(FastAPI())


def test_load_mounts_prefixes_names_and_validates():
    _bind_settings(FastAPISettings(PROJECT_NAME="demo"))
    app = FastAPI()
    service = App(
        mounts=[
            ("/static", _sub_app("static")),
            ("/api/demo/pre", _sub_app("pre"), "prefixed"),
            ("/api/demo-extra", _sub_app("sibling")),
            ("/api/demo", _sub_app("exact")),
        ]
    )
    service.load_mounts(app)

    mounts = {r.path: r for r in app.routes if isinstance(r, Mount)}
    assert set(mounts) == {
        "/api/demo/static",
        "/api/demo/pre",
        "/api/demo/api/demo-extra",
        "/api/demo",
    }
    assert mounts["/api/demo/pre"].name == "prefixed"
    assert mounts["/api/demo/static"].name is None

    client = TestClient(app)
    assert client.get("/api/demo/static/").json() == {"mount": "static"}
    assert client.get("/api/demo/pre/").json() == {"mount": "pre"}
    assert client.get("/api/demo/api/demo-extra/").json() == {
        "mount": "sibling"
    }

    with pytest.raises(ValueError, match="start with '/'"):
        App(mounts=[("static", _sub_app("bad"))]).load_mounts(FastAPI())


@pytest.mark.parametrize(
    ("public_prefix", "expected_schema_paths", "prefixed_status"),
    [
        (None, set(), 404),
        (
            "/api/demo",
            {
                "/api/demo/tenant_schema",
                "/api/demo/tenant_settings",
                "/api/demo/reload",
            },
            200,
        ),
        ("", {"/tenant_schema", "/tenant_settings", "/reload"}, 404),
    ],
)
def test_system_endpoints_public_prefix_and_schema(
    public_prefix: str | None,
    expected_schema_paths: set[str],
    prefixed_status: int,
):
    configs = MagicMock()
    configs.tenant_schema.get_schema.return_value = {"type": "object"}
    app = FastAPI()
    init_settings_endpoints(app, configs, public_prefix=public_prefix)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        schema_paths = set(app.openapi()["paths"])
    assert schema_paths == expected_schema_paths
    assert not caught

    client = TestClient(app)
    assert client.get("/tenant_schema").status_code == 200
    assert client.get("/api/demo/tenant_schema").status_code == prefixed_status


def _build_launcher_app(
    monkeypatch: pytest.MonkeyPatch,
    settings: _FullLauncherSettings,
    service_app: App,
) -> FastAPI:
    def _fake_configs(_settings_cls, _tenant_cls):
        _bind_settings(settings)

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

    if docs_enabled:
        assert built.docs_url == "/api/demo/docs"
        assert built.redoc_url == "/api/demo/redoc"
        assert built.openapi_url == "/api/demo/openapi.json"
        assert (
            built.swagger_ui_oauth2_redirect_url
            == "/api/demo/docs/oauth2-redirect"
        )
        client = TestClient(built)
        assert client.get("/api/demo/openapi.json").status_code == 200
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404
    else:
        assert built.docs_url is None
        assert built.redoc_url is None
        assert built.openapi_url is None
        assert built.swagger_ui_oauth2_redirect_url is None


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

    asyncapi = APIRouter()

    @asyncapi.get("/api/demo/rabbitapi")
    async def rabbitapi() -> dict[str, bool]:
        return {"docs": True}

    built.include_router(asyncapi)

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

    openapi_paths = set(built.openapi()["paths"])
    assert "/api/demo/ping" in openapi_paths
    assert "/secret" not in openapi_paths
    assert "/tenant_settings" not in openapi_paths
    assert "/reload" not in openapi_paths


def test_asyncapi_schema_url_prefixes_only_for_project_settings():
    kafka_proj = get_kafka_router(
        KafkaSubscriptable(
            ENVIRONMENT="test", PROJECT_NAME="demo", KAFKA_URI="localhost:9092"
        ),
        allow_auto_create_topics=True,
        acks=1,
        enable_idempotence=False,
    )
    kafka_bare = get_kafka_router(
        KafkaSettings(KAFKA_URI="localhost:9092"),
        allow_auto_create_topics=True,
        acks=1,
        enable_idempotence=False,
    )
    rabbit_proj = get_rabbit_router(
        RabbitSubscriptable(
            ENVIRONMENT="test",
            PROJECT_NAME="demo",
            RABBIT_URI="amqp://guest:guest@localhost:5672/",
        )
    )
    rabbit_bare = get_rabbit_router(
        RabbitmqSettings(RABBIT_URI="amqp://guest:guest@localhost:5672/")
    )

    assert kafka_proj.docs_router is not None
    assert kafka_bare.docs_router is not None
    assert rabbit_proj.docs_router is not None
    assert rabbit_bare.docs_router is not None
    assert "/api/demo/kafkaapi" in {
        r.path for r in kafka_proj.docs_router.routes
    }
    assert "/kafkaapi" in {r.path for r in kafka_bare.docs_router.routes}
    assert "/api/demo/rabbitapi" in {
        r.path for r in rabbit_proj.docs_router.routes
    }
    assert "/rabbitapi" in {r.path for r in rabbit_bare.docs_router.routes}
