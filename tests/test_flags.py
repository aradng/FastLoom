from typing import Annotated, Literal
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError

from fastloom.flags.depends import require_feature
from fastloom.flags.lifehooks import UnleashHandler
from fastloom.flags.schema import BaseFlags, Flag, GlobalFlag
from fastloom.flags.settings import UnleashMode, UnleashSettings
from fastloom.tenant import Tenant


@pytest.fixture(autouse=True)
def _clean_unleash(monkeypatch: pytest.MonkeyPatch):
    for var in ("UNLEASH_URL", "UNLEASH_API_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    with UnleashHandler.unbound():
        yield


def test_unleash_settings_validation_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNLEASH_URL", "")
    monkeypatch.setenv("UNLEASH_API_TOKEN", "")
    disabled = UnleashSettings(UNLEASH_ENABLED=False)
    assert disabled.UNLEASH_URL is None
    assert disabled.UNLEASH_API_TOKEN is None

    with pytest.raises(ValidationError, match="UNLEASH_URL"):
        UnleashSettings(UNLEASH_ENABLED=True)

    monkeypatch.delenv("UNLEASH_URL")
    monkeypatch.delenv("UNLEASH_API_TOKEN")
    valid = UnleashSettings(
        UNLEASH_URL="https://flags.example.com/api",
        UNLEASH_API_TOKEN="tok-secret",
    )
    assert "tok-secret" not in repr(valid)

    with pytest.raises(ValidationError, match="polling"):
        UnleashSettings(
            UNLEASH_URL="https://flags.example.com/api",
            UNLEASH_MODE=UnleashMode.STREAMING,
            UNLEASH_PROJECT_NAME="proj",
        )


def test_unleash_handler_disabled_unbound_and_missing_extra() -> None:
    assert UnleashHandler.is_enabled("feat", default=True) is True
    assert UnleashHandler.get_variant("feat") == {
        "name": "disabled",
        "enabled": False,
    }

    UnleashHandler(UnleashSettings(UNLEASH_ENABLED=False))
    assert UnleashHandler.enabled is False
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


async def test_unleash_handler_lifespan_context_and_require_feature() -> None:
    settings = UnleashSettings(
        UNLEASH_URL="https://flags.example.com/api",
        UNLEASH_API_TOKEN="tok",
        UNLEASH_PROJECT_NAME="core",
    )
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        client = mock_cls.return_value
        client.is_enabled.return_value = True
        client.get_variant.return_value = {"name": "v1", "enabled": True}

        async with UnleashHandler.lifespan(settings, app_name="svc"):
            assert UnleashHandler.enabled is True
            assert mock_cls.call_args.kwargs["app_name"] == "svc"
            assert mock_cls.call_args.kwargs["api_key"] == "tok"
            client.initialize_client.assert_called_once()

            tok = Tenant.set("acme")
            try:
                assert (
                    UnleashHandler.is_enabled(
                        "beta",
                        context={"properties": {"tier": "pro"}, "env": "prod"},
                    )
                    is True
                )
            finally:
                Tenant.reset(tok)

            ctx = client.is_enabled.call_args.args[1]
            assert ctx == {
                "env": "prod",
                "properties": {"tenant": "acme", "tier": "pro"},
            }
            assert UnleashHandler.get_variant("beta") == {
                "name": "v1",
                "enabled": True,
            }
            require_feature("beta")()

            client.is_enabled.return_value = False
            with pytest.raises(HTTPException) as exc_info:
                require_feature("beta", status_code=403, detail="nope")()
            assert exc_info.value.status_code == 403
            assert exc_info.value.detail == "nope"

        client.destroy.assert_called_once()
        assert UnleashHandler._self is None


def test_unleash_handler_init_failure_does_not_bind() -> None:
    settings = UnleashSettings(
        UNLEASH_URL="https://flags.example.com/api",
        UNLEASH_MODE=UnleashMode.STREAMING,
    )
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        mock_cls.return_value.initialize_client.side_effect = RuntimeError(
            "boom"
        )
        with pytest.raises(RuntimeError, match="boom"):
            UnleashHandler(settings)
        assert UnleashHandler._self is None


class _Quota(BaseModel):
    max_items: int = Field(default=5, ge=1)
    allow_export: bool = False


class _SampleFlags(BaseFlags):
    MAINTENANCE: GlobalFlag[bool] = GlobalFlag(default=False)
    DEFAULT_TTL: GlobalFlag[int] = GlobalFlag(default=300)
    NEW_ENGINE: Flag[bool] = Flag("new-engine-v2", default=False)
    MAX_ITEMS: Flag[Annotated[int, Field(ge=1, le=500)]] = Flag(default=5)
    TIER: Flag[Literal["free", "pro"]] = Flag(default="free")
    TAGS: Flag[list[str]] = Flag(default=[])
    QUOTA: Flag[_Quota] = Flag(default=_Quota())


_Flags = _SampleFlags()


def test_base_flags_naming_registry_and_invalid_default() -> None:
    assert _SampleFlags.MAINTENANCE.name == "maintenance"
    assert _SampleFlags.NEW_ENGINE.name == "new-engine-v2"
    assert _SampleFlags.MAX_ITEMS.name == "max-items"
    assert set(_SampleFlags.all_flags()) == {
        "MAINTENANCE",
        "DEFAULT_TTL",
        "NEW_ENGINE",
        "MAX_ITEMS",
        "TIER",
        "TAGS",
        "QUOTA",
    }
    with pytest.raises(ValidationError):

        class _BadDefault(BaseFlags):
            BAD: Flag[Annotated[int, Field(ge=1)]] = Flag(default=0)


def test_typed_flags_payloads_global_isolation_and_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = UnleashSettings(UNLEASH_URL="https://flags.example.com/api")
    with patch("fastloom.flags.lifehooks.UnleashClient") as mock_cls:
        client = mock_cls.return_value
        UnleashHandler(settings)

        tok = Tenant.set("acme")
        try:
            client.is_enabled.return_value = True
            assert _Flags.MAINTENANCE is True
            assert client.is_enabled.call_args.args == ("maintenance", {})

            assert _Flags.NEW_ENGINE is True
            assert client.is_enabled.call_args.args == (
                "new-engine-v2",
                {"properties": {"tenant": "acme"}},
            )

            client.get_variant.return_value = {
                "name": "high",
                "enabled": True,
                "payload": {"type": "number", "value": "50"},
            }
            assert _Flags.MAX_ITEMS == 50

            client.get_variant.return_value = {
                "name": "bad",
                "enabled": True,
                "payload": {"type": "number", "value": "9999"},
            }
            with caplog.at_level("WARNING"):
                assert _Flags.MAX_ITEMS == 5
            assert "Invalid Unleash payload" in caplog.text

            client.get_variant.return_value = {
                "name": "pro",
                "enabled": True,
            }
            assert _Flags.TIER == "pro"

            client.get_variant.return_value = {
                "name": "csv-v",
                "enabled": True,
                "payload": {"type": "csv", "value": " alpha , beta , "},
            }
            assert _Flags.TAGS == ["alpha", "beta"]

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
                "name": "disabled",
                "enabled": False,
            }
            assert _Flags.MAX_ITEMS == 5

            _SampleFlags.MAX_ITEMS.get(
                user_id="u1",
                org_id="o1",
                org_name="OrgOne",
                tenant="beta",
                properties={"plan": "enterprise"},
            )
            assert client.get_variant.call_args.args == (
                "max-items",
                {
                    "userId": "u1",
                    "properties": {
                        "tenant": "beta",
                        "plan": "enterprise",
                        "organization": "o1",
                        "organizationName": "OrgOne",
                    },
                },
            )
        finally:
            Tenant.reset(tok)


async def test_flags_di_guard_and_override() -> None:
    app = FastAPI()

    @app.get(
        "/items",
        dependencies=[Depends(_SampleFlags.NEW_ENGINE.require())],
    )
    async def list_items(
        max_items: Annotated[int, Depends(_SampleFlags.MAX_ITEMS.dep)],
    ) -> dict[str, int]:
        return {"max_items": max_items}

    @_SampleFlags.NEW_ENGINE.guard(status_code=403, detail="blocked")
    async def guarded_async() -> str:
        return "ok-async"

    @_SampleFlags.NEW_ENGINE.guard(status_code=403, detail="blocked")
    def guarded_sync() -> str:
        return "ok-sync"

    test_client = TestClient(app)
    assert test_client.get("/items").status_code == 404
    with pytest.raises(HTTPException) as exc_info:
        await guarded_async()
    assert exc_info.value.status_code == 403
    with pytest.raises(HTTPException):
        guarded_sync()

    with (
        _SampleFlags.NEW_ENGINE.override(True),
        _SampleFlags.MAX_ITEMS.override(77),
    ):
        resp = test_client.get("/items")
        assert resp.status_code == 200
        assert resp.json() == {"max_items": 77}
        assert await guarded_async() == "ok-async"
        assert guarded_sync() == "ok-sync"

    assert _Flags.NEW_ENGINE is False
    assert _Flags.MAX_ITEMS == 5
    with (
        pytest.raises(ValidationError),
        _SampleFlags.MAX_ITEMS.override(0),
    ):
        pass
