import asyncio
from collections.abc import Generator
from typing import Annotated, Any, Literal, cast
from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, StrictInt, ValidationError
from UnleashClient.config import (
    MetricsOptions,
    PollingOptions,
    StreamingOptions,
)

from fastloom.auth import Claims
from fastloom.auth.schemas import OrganizationAttributes, UserClaims
from fastloom.flags.lifehooks import UnleashHandler, unleash_lifespan
from fastloom.flags.schemas import (
    BaseFlags,
    Flag,
    GlobalFlag,
    UnleashVariant,
)
from fastloom.flags.settings import UnleashMode, UnleashSettings
from fastloom.settings.base import ProjectSettings
from fastloom.settings.general import BaseGeneralSettings
from fastloom.tenant import Tenant
from fastloom.tenant.settings import Configs
from fastloom.test.fixtures.settings import tc_context

type _BoolAlias = bool


class _Quota(BaseModel):
    max_items: int = Field(default=5, ge=1)
    allow_export: bool = False


class _SampleFlags(BaseFlags):
    MAINTENANCE: GlobalFlag[bool] = GlobalFlag(default=False)
    DEFAULT_TTL: GlobalFlag[int] = GlobalFlag(default=300)
    NEW_ENGINE: Flag[bool] = Flag("new-engine-v2", default=False)
    ALWAYS_ON: Flag[_BoolAlias] = Flag(default=True)
    ANNOTATED_BOOL: Flag[Annotated[bool, "meta"]] = Flag(default=False)
    MAX_ITEMS: Flag[Annotated[int, Field(ge=1, le=500)]] = Flag(default=5)
    STRICT_LIMIT: Flag[StrictInt] = Flag(default=10)
    TIER: Flag[Literal["free", "pro"]] = Flag(default="free")
    LABEL: Flag[str] = Flag(default="basic")
    TAGS: Flag[list[str]] = Flag(default=[])
    QUOTA: Flag[_Quota] = Flag(default_factory=_Quota)


_Flags = _SampleFlags()


def _make_claims(*, with_org_and_roles: bool = True) -> UserClaims:
    return UserClaims.model_validate(
        {
            "iss": "https://iam.example.com/realms/acme",
            "sub": str(UUID("11111111-1111-1111-1111-111111111111")),
            "preferred_username": "alice",
            "name": "Alice",
            "given_name": "Alice",
            "family_name": "Smith",
            "email": "alice@example.com",
            "email_verified": True,
            "scope": "openid profile",
            "roles": ["ADMIN", "USER"] if with_org_and_roles else [],
            "organizations": (
                {
                    "Acme Corp": OrganizationAttributes(
                        id=UUID("22222222-2222-2222-2222-222222222222")
                    )
                }
                if with_org_and_roles
                else {}
            ),
        }
    )


@pytest.fixture(autouse=True)
def _clean_unleash(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    for var in ("UNLEASH_URL", "UNLEASH_API_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    with Configs.unbound(), UnleashHandler.unbound():
        yield


def test_unleash_settings_validation_env_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNLEASH_URL", "")
    monkeypatch.setenv("UNLEASH_API_TOKEN", "")
    disabled = UnleashSettings(UNLEASH_ENABLED=False)
    assert disabled.UNLEASH_URL is None
    assert disabled.UNLEASH_API_TOKEN is None

    with pytest.raises(ValidationError, match="UNLEASH_URL"):
        UnleashSettings(UNLEASH_ENABLED=True)

    monkeypatch.setenv("UNLEASH_URL", "https://flags.example.com/api")
    monkeypatch.setenv("UNLEASH_API_TOKEN", "  tok-secret  ")
    from_env = UnleashSettings()
    assert from_env.UNLEASH_URL == "https://flags.example.com/api"
    assert from_env.UNLEASH_API_TOKEN == "tok-secret"
    assert "tok-secret" not in repr(from_env)

    monkeypatch.delenv("UNLEASH_URL")
    monkeypatch.delenv("UNLEASH_API_TOKEN")
    for kwargs in (
        {"UNLEASH_URL": "not-a-url"},
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_API_TOKEN": "   ",
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_API_TOKEN": "tok\ninjected",
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_APP_NAME": "  ",
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_PROJECT_NAME": "proj\rbad",
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_REFRESH_INTERVAL": 0,
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_METRICS_INTERVAL": -1,
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_MODE": "invalid",
        },
        {
            "UNLEASH_URL": "https://flags.example.com/api",
            "UNLEASH_MODE": UnleashMode.STREAMING,
            "UNLEASH_PROJECT_NAME": "proj",
        },
    ):
        with pytest.raises(ValidationError):
            UnleashSettings.model_validate(kwargs)


def test_unleash_handler_disabled_unbound_and_missing_extra() -> None:
    assert UnleashHandler.is_enabled("feat", default=True) is True
    assert _Flags.ALWAYS_ON is True
    assert UnleashHandler.get_variant("feat") == UnleashVariant()

    UnleashHandler.close()
    assert UnleashHandler._self is None

    UnleashHandler(UnleashSettings(UNLEASH_ENABLED=False))
    assert UnleashHandler.enabled is False
    assert _Flags.ALWAYS_ON is True
    UnleashHandler.close()
    assert UnleashHandler._self is None

    with (
        patch("fastloom.flags.lifehooks.UNLEASH_INSTALLED", False),
        pytest.raises(RuntimeError, match="fastloom\\[unleash\\]"),
    ):
        UnleashHandler(
            UnleashSettings(UNLEASH_URL="https://flags.example.com/api")
        )
    assert UnleashHandler._self is None


def test_unleash_client_options_app_name_precedence_and_init_cleanup() -> None:
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        polling = UnleashSettings(
            UNLEASH_URL="https://flags.example.com/api",
            UNLEASH_API_TOKEN="tok",
            UNLEASH_APP_NAME="explicit-app",
            UNLEASH_REFRESH_INTERVAL=30,
            UNLEASH_METRICS_INTERVAL=120,
            UNLEASH_METRICS_DISABLED=True,
            UNLEASH_PROJECT_NAME="core",
        )
        UnleashHandler(polling, app_name="fallback-app")
        kw = mock_cls.call_args.kwargs
        assert kw["url"] == "https://flags.example.com/api"
        assert kw["app_name"] == "explicit-app"
        assert kw["api_key"] == "tok"
        assert isinstance(kw["mode"], PollingOptions)
        assert kw["mode"].interval == 30
        assert kw["mode"].project_name == "core"
        assert isinstance(kw["metrics"], MetricsOptions)
        assert kw["metrics"].interval == 120
        assert kw["metrics"].disabled is True
        UnleashHandler.close()

        streaming = UnleashSettings(
            UNLEASH_URL="https://flags.example.com/api",
            UNLEASH_MODE=UnleashMode.STREAMING,
        )
        UnleashHandler(streaming, app_name="from-project")
        assert mock_cls.call_args.kwargs["app_name"] == "from-project"
        assert isinstance(mock_cls.call_args.kwargs["mode"], StreamingOptions)
        UnleashHandler.close()

        UnleashHandler(streaming)
        assert mock_cls.call_args.kwargs["app_name"] == "fastloom"
        UnleashHandler.close()

        mock_cls.return_value.destroy.reset_mock()
        mock_cls.return_value.initialize_client.side_effect = RuntimeError(
            "init boom"
        )
        with pytest.raises(RuntimeError, match="init boom"):
            UnleashHandler(streaming)
        mock_cls.return_value.destroy.assert_called_once()
        assert UnleashHandler._self is None


def test_unleash_context_claims_tenant_and_fallback_function() -> None:
    settings = UnleashSettings(UNLEASH_URL="https://flags.example.com/api")
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        client = mock_cls.return_value
        client.is_enabled.return_value = True
        UnleashHandler(settings)

        claims_tok = Claims.set(_make_claims(with_org_and_roles=True))
        tenant_tok = Tenant.set("acme")
        try:
            assert UnleashHandler.is_enabled("feat", default=True) is True
            assert client.is_enabled.call_args.args == (
                "feat",
                {
                    "userId": "11111111-1111-1111-1111-111111111111",
                    "properties": {
                        "email": "alice@example.com",
                        "roles": "ADMIN,USER",
                        "organization": "22222222-2222-2222-2222-222222222222",
                        "organizationName": "Acme Corp",
                        "tenant": "acme",
                    },
                },
            )
            fb = client.is_enabled.call_args.kwargs["fallback_function"]
            assert fb("feat", {}) is True
        finally:
            Tenant.reset(tenant_tok)
            Claims.reset(claims_tok)

        claims_tok2 = Claims.set(_make_claims(with_org_and_roles=False))
        try:
            UnleashHandler.is_enabled("feat", default=False)
            assert client.is_enabled.call_args.args == (
                "feat",
                {
                    "userId": "11111111-1111-1111-1111-111111111111",
                    "properties": {"email": "alice@example.com"},
                },
            )
            assert (
                client.is_enabled.call_args.kwargs["fallback_function"](
                    "feat", {}
                )
                is False
            )

            UnleashHandler.is_enabled("feat", context={"properties": None})
            with pytest.raises(TypeError, match="mapping"):
                UnleashHandler.is_enabled(
                    "feat", context={"properties": "bad"}
                )
        finally:
            Claims.reset(claims_tok2)

        UnleashHandler.close()


async def test_unleash_lifespans_teardown_and_tc_context() -> None:
    settings = UnleashSettings(UNLEASH_URL="https://flags.example.com/api")
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        client = mock_cls.return_value

        with pytest.raises(RuntimeError, match="boom"):
            async with UnleashHandler.lifespan(settings):
                assert UnleashHandler.enabled is True
                raise RuntimeError("boom")
        client.destroy.assert_called_once()
        assert UnleashHandler._self is None

        client.destroy.reset_mock()
        client.destroy.side_effect = RuntimeError("destroy boom")
        UnleashHandler(settings)
        with pytest.raises(RuntimeError, match="destroy boom"):
            UnleashHandler.close()
        assert UnleashHandler._self is None
        client.destroy.side_effect = None

        app = FastAPI(
            lifespan=UnleashHandler.app_lifespan(settings, app_name="worker")
        )
        with TestClient(app):
            assert UnleashHandler.enabled is True
            assert mock_cls.call_args.kwargs["app_name"] == "worker"
        assert UnleashHandler._self is None

        class _SvcWithProject(ProjectSettings, UnleashSettings): ...

        cfg = Configs.__new__(Configs)
        cfg.general = _SvcWithProject(
            PROJECT_NAME="my-svc",
            UNLEASH_URL="https://flags.example.com/api",
        )
        Configs.bind(cfg)
        async with unleash_lifespan(FastAPI()):
            assert mock_cls.call_args.kwargs["app_name"] == "my-svc"
        assert UnleashHandler._self is None

        cfg2 = Configs.__new__(Configs)
        cfg2.general = settings
        Configs.bind(cfg2)
        async with unleash_lifespan(FastAPI()):
            assert mock_cls.call_args.kwargs["app_name"] == "fastloom"
            with (
                patch(
                    "fastloom.test.fixtures.settings.get_settings_cls",
                    return_value=BaseGeneralSettings,
                ),
                patch(
                    "fastloom.test.fixtures.settings.get_tenant_cls",
                    return_value=BaseModel,
                ),
                tc_context(
                    BaseGeneralSettings(PROJECT_NAME="t", ENVIRONMENT="local")
                ),
            ):
                assert UnleashHandler._self is None
            assert UnleashHandler.enabled is True
        assert UnleashHandler._self is None


def test_base_flags_schema_invariants_inheritance_and_readonly() -> None:
    assert _SampleFlags.MAINTENANCE.name == "maintenance"
    assert _SampleFlags.NEW_ENGINE.name == "new-engine-v2"
    assert _SampleFlags.MAX_ITEMS.default == 5
    assert set(_SampleFlags.all_flags()) == {
        "MAINTENANCE",
        "DEFAULT_TTL",
        "NEW_ENGINE",
        "ALWAYS_ON",
        "ANNOTATED_BOOL",
        "MAX_ITEMS",
        "STRICT_LIMIT",
        "TIER",
        "LABEL",
        "TAGS",
        "QUOTA",
    }

    with pytest.raises(AttributeError, match="read-only"):
        _Flags.NEW_ENGINE = True  # ty: ignore[invalid-assignment]

    with pytest.raises(ValueError, match="blank"):
        Flag("  ", default=False)
    with pytest.raises(ValueError, match="exactly one"):
        Flag(default=False, default_factory=lambda: False)
    with pytest.raises(RuntimeError, match="no name"):
        Flag(default=False).get()

    with pytest.raises(ValidationError):

        class _BadDefault(BaseFlags):
            BAD: Flag[Annotated[int, Field(ge=1)]] = Flag(default=0)

    with pytest.raises(TypeError, match="must be annotated"):

        class _Unannotated(BaseFlags):
            BAD = Flag(default=1)

    with pytest.raises(ValueError, match="Duplicate"):

        class _DuplicateKey(BaseFlags):
            A: Flag[bool] = Flag("same", default=False)
            B: Flag[bool] = Flag("same", default=False)

    shared = Flag("shared", default=False)

    class _First(BaseFlags):
        A: Flag[bool] = shared

    with pytest.raises(ValueError, match="already bound"):

        class _Second(BaseFlags):
            B: Flag[bool] = shared

    class _FlagsA(BaseFlags):
        ONE: Flag[bool] = Flag(default=False)

    class _FlagsB(BaseFlags):
        TWO: Flag[int] = Flag(default=2)

    class _Combined(_FlagsA, _FlagsB):
        THREE: Flag[str] = Flag(default="x")

    assert set(_Combined.all_flags()) == {"ONE", "TWO", "THREE"}
    assert set(_FlagsA.all_flags()) == {"ONE"}

    tags_a = _Flags.TAGS
    tags_a.append("mutated")
    assert _Flags.TAGS == []

    quota_a = _Flags.QUOTA
    quota_a.max_items = 999
    assert _Quota(max_items=5, allow_export=False) == _Flags.QUOTA


def test_typed_flags_payloads_global_and_explicit_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = UnleashSettings(UNLEASH_URL="https://flags.example.com/api")
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        client = mock_cls.return_value
        UnleashHandler(settings)

        claims_tok = Claims.set(_make_claims(with_org_and_roles=True))
        tenant_tok = Tenant.set("acme")
        try:
            client.is_enabled.return_value = True
            assert _Flags.MAINTENANCE is True
            assert client.is_enabled.call_args.args == ("maintenance", {})

            client.get_variant.return_value = {
                "name": "ttl",
                "enabled": True,
                "payload": {"type": "number", "value": "600"},
            }
            assert _Flags.DEFAULT_TTL == 600
            assert client.get_variant.call_args.args == ("default-ttl", {})

            with pytest.raises(TypeError):
                cast(Any, _SampleFlags.MAINTENANCE).get(user_id="u1")

            assert _Flags.ANNOTATED_BOOL is True
            assert _Flags.NEW_ENGINE is True
            assert (
                client.is_enabled.call_args.args[1]["properties"]["tenant"]
                == "acme"
            )

            client.get_variant.return_value = {
                "name": "strict",
                "enabled": True,
                "payload": {"type": "number", "value": "42"},
            }
            assert _Flags.STRICT_LIMIT == 42

            client.get_variant.return_value = {
                "name": "label-v",
                "enabled": True,
                "payload": {"type": "string", "value": "enterprise"},
            }
            assert _Flags.LABEL == "enterprise"

            client.get_variant.return_value = {
                "name": "pro",
                "enabled": True,
            }
            assert _Flags.TIER == "pro"

            client.get_variant.return_value = {
                "name": "disabled",
                "enabled": True,
            }
            assert _Flags.TIER == "free"

            client.get_variant.return_value = {
                "name": "csv-v",
                "enabled": True,
                "payload": {"type": "csv", "value": ' alpha , "b,c" , '},
            }
            assert _Flags.TAGS == ["alpha", "b,c"]

            client.get_variant.return_value = {
                "name": "json-v",
                "enabled": True,
                "payload": {
                    "type": "json",
                    "value": '{"max_items": 42, "allow_export": true}',
                },
            }
            assert _Quota(max_items=42, allow_export=True) == _Flags.QUOTA

            client.get_variant.return_value = {
                "name": "bad",
                "enabled": True,
                "payload": {"type": "json", "value": "{not-json"},
            }
            with caplog.at_level("ERROR"):
                assert _Quota(max_items=5, allow_export=False) == _Flags.QUOTA
            assert "Invalid Unleash payload" in caplog.text

            client.get_variant.return_value = {
                "name": "high",
                "enabled": True,
                "payload": {"type": "number", "value": "88"},
            }
            res = _SampleFlags.MAX_ITEMS.get(
                user_id="user-b",
                org_id="org-b",
                org_name="OrgB",
                tenant="beta",
                properties={"plan": "enterprise"},
            )
            assert res == 88
            assert client.get_variant.call_args.args == (
                "max-items",
                {
                    "userId": "user-b",
                    "properties": {
                        "plan": "enterprise",
                        "organization": "org-b",
                        "organizationName": "OrgB",
                        "tenant": "beta",
                    },
                },
            )
        finally:
            Tenant.reset(tenant_tok)
            Claims.reset(claims_tok)
        UnleashHandler.close()


async def test_flags_di_guard_override_isolation_and_non_bool_errors() -> None:
    app = FastAPI()
    type MaxItems = Annotated[int, _SampleFlags.MAX_ITEMS.dep]

    @app.get("/items", dependencies=[_SampleFlags.NEW_ENGINE.required])
    async def list_items(max_items: MaxItems) -> dict[str, int]:
        return {"max_items": max_items}

    @app.get(
        "/custom",
        dependencies=[
            _SampleFlags.NEW_ENGINE.require(status_code=403, detail="beta")
        ],
    )
    async def custom_items() -> dict[str, str]:
        return {"ok": "yes"}

    @_SampleFlags.NEW_ENGINE.guard(status_code=403, detail="blocked")
    async def guarded_async(x: int, *, y: str) -> str:
        return f"{x}:{y}"

    @_SampleFlags.NEW_ENGINE.guard(status_code=403, detail="blocked")
    def guarded_sync(x: int) -> int:
        return x * 2

    assert guarded_async.__name__ == "guarded_async"
    assert guarded_sync.__name__ == "guarded_sync"

    with pytest.raises(TypeError, match="not boolean"):
        cast(Any, _SampleFlags.MAX_ITEMS).require()
    with pytest.raises(TypeError, match="not boolean"):
        cast(Any, _SampleFlags.MAX_ITEMS).guard()

    test_client = TestClient(app)
    assert test_client.get("/items").status_code == 404
    custom_denied = test_client.get("/custom")
    assert custom_denied.status_code == 403
    assert custom_denied.json() == {"detail": "beta"}

    with pytest.raises(HTTPException) as exc_info:
        await guarded_async(1, y="a")
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "blocked"
    with pytest.raises(HTTPException) as sync_exc:
        guarded_sync(3)
    assert sync_exc.value.status_code == 403
    assert sync_exc.value.detail == "blocked"

    with (
        _SampleFlags.NEW_ENGINE.override(True),
        _SampleFlags.MAX_ITEMS.override(77),
        _SampleFlags.ALWAYS_ON.override(False),
    ):
        assert test_client.get("/items").json() == {"max_items": 77}
        assert test_client.get("/custom").status_code == 200
        assert await guarded_async(2, y="ok") == "2:ok"
        assert guarded_sync(4) == 8
        assert _Flags.ALWAYS_ON is False
        with _SampleFlags.MAX_ITEMS.override(99):
            assert _Flags.MAX_ITEMS == 99
        assert _Flags.MAX_ITEMS == 77

    assert _Flags.NEW_ENGINE is False
    assert _Flags.MAX_ITEMS == 5
    assert _Flags.ALWAYS_ON is True

    with (
        pytest.raises(RuntimeError, match="abort"),
        _SampleFlags.MAX_ITEMS.override(88),
    ):
        assert _Flags.MAX_ITEMS == 88
        raise RuntimeError("abort")
    assert _Flags.MAX_ITEMS == 5

    with (
        pytest.raises(ValidationError),
        _SampleFlags.MAX_ITEMS.override(0),
    ):
        pass

    async def _worker(val: int) -> int:
        with _SampleFlags.MAX_ITEMS.override(val):
            await asyncio.sleep(0.01)
            return _Flags.MAX_ITEMS

    assert await asyncio.gather(_worker(11), _worker(22), _worker(33)) == [
        11,
        22,
        33,
    ]
