from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from fastloom.flags.depends import require_feature
from fastloom.flags.lifehooks import UnleashHandler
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
