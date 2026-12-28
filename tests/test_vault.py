from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from hvac.exceptions import Forbidden
from pydantic import BaseModel, ValidationError

from fastloom.db.sql.manager import PGManager
from fastloom.db.sql.settings import PostgresSettings
from fastloom.settings.general import BaseGeneralSettings
from fastloom.tenant.settings import Configs
from fastloom.tenant.utils import load_settings
from fastloom.vault.db import VaultDatabaseLease
from fastloom.vault.lifehooks import VaultHandler, resolve_vault_refs
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
    VaultRef,
)
from fastloom.vault.settings import VaultSettings


@pytest.fixture(autouse=True)
def _clean_singletons():
    with Configs.unbound(), VaultHandler.unbound(), PGManager.unbound():
        yield


def test_vault_ref_parses_valid_and_preserves_case() -> None:
    ref = VaultRef.model_validate("vault://MyService/Prod#ApiKey")
    assert ref == VaultRef(
        path="MyService/Prod", key="ApiKey", mount=None, version=None
    )

    ref_opts = VaultRef.model_validate(
        "vault://app/legacy/?mount=kv-legacy&version=2#token"
    )
    assert ref_opts == VaultRef(
        path="app/legacy", key="token", mount="kv-legacy", version=2
    )


@pytest.mark.parametrize(
    "raw",
    [
        "http://shared/llm#key",
        "vault://shared/llm",
        "vault://shared/llm#",
        "vault://#key",
        "vault://a//b#key",
        "vault://user:pass@app/prod#key",
        "vault://app:8200/prod#key",
        "vault://app/prod?ver=2#key",
        "vault://app/prod?mount=a&mount=b#key",
        "vault://app/prod?mount=#key",
        "vault://app/prod?version=0#key",
        "vault://app/prod?version=abc#key",
    ],
)
def test_vault_ref_rejects_invalid_uris(raw: str) -> None:
    with pytest.raises(ValidationError):
        VaultRef.model_validate(raw)


def test_vault_settings_normalizes_empty_env_and_validates_approle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "VAULT_ADDR",
        "VAULT_TOKEN",
        "VAULT_TOKEN_FILE",
        "VAULT_ROLE_ID",
        "VAULT_SECRET_ID",
        "VAULT_SECRET_PATH",
    ):
        monkeypatch.setenv(var, "")
    settings = VaultSettings()
    assert settings.VAULT_ADDR is None
    assert settings.VAULT_TOKEN is None
    assert settings.VAULT_TOKEN_FILE is None
    assert settings.VAULT_SECRET_PATH is None

    monkeypatch.delenv("VAULT_SECRET_ID")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_SECRET_ID="sec-only")


def test_postgres_settings_rejects_static_without_role() -> None:
    with pytest.raises(ValidationError):
        PostgresSettings(
            POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
            POSTGRES_VAULT_STATIC=True,
        )


def test_vault_handler_disabled_and_tokenless_proxy(tmp_path: Path) -> None:
    VaultHandler(VaultSettings())
    assert VaultHandler.enabled is False
    with pytest.raises(RuntimeError, match="Vault is not enabled"):
        VaultHandler.read_secret("app/prod")

    VaultHandler.unbind()
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        assert VaultHandler.enabled is True
        assert mock_cls.call_args.kwargs["token"] == ""
        client.auth.token.lookup_self.assert_called_once()

    token_file = tmp_path / "token"
    token_file.write_text("  \n")
    VaultHandler.unbind()
    with pytest.raises(ValueError, match="empty"):
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_TOKEN_FILE=token_file,
            )
        )
    assert VaultHandler._self is None


def test_vault_handler_fail_fast_does_not_bind_half_state() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        mock_cls.return_value.auth.token.lookup_self.side_effect = Forbidden(
            "denied"
        )
        with pytest.raises(Forbidden):
            VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        assert VaultHandler._self is None
        assert VaultHandler.enabled is False


def test_read_secret_caching_and_defensive_copy() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.kv.v2.read_secret_version.return_value = {
            "data": {"data": {"k": "v"}}
        }
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        first = VaultHandler.read_secret("app/prod", cached=True)
        first["k"] = "mutated"
        second = VaultHandler.read_secret("app/prod", cached=True)
        assert second == {"k": "v"}
        assert client.secrets.kv.v2.read_secret_version.call_count == 1
        assert (
            client.secrets.kv.v2.read_secret_version.call_args.kwargs[
                "raise_on_deleted_version"
            ]
            is True
        )


async def test_resolve_vault_refs_and_load_settings_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Svc(BaseGeneralSettings, VaultSettings):
        API_KEY: str
        BULK_LITERAL: str
        NESTED: list[str]

    class TenantCfg(BaseModel):
        TENANT_SECRET: str = "default"

    yaml_path = tmp_path / "tenants.yaml"
    yaml_path.write_text(
        "default:\n"
        "  PROJECT_NAME: svc\n"
        "  ENVIRONMENT: prod\n"
        "  VAULT_ADDR: http://vault-proxy:8200\n"
        "  VAULT_SECRET_PATH: svc/prod\n"
        "  API_KEY: vault://Shared/Llm#openai\n"
        "  NESTED:\n"
        "    - vault://Shared/Llm#anthropic\n"
        "acme:\n"
        "  TENANT_SECRET: vault://Tenants/Acme#secret\n"
    )
    monkeypatch.chdir(tmp_path)

    reads: list[tuple[str, str]] = []

    def fake_read(
        path: str,
        version: int | None = None,
        mount_point: str = "secret",
        raise_on_deleted_version: bool = True,
    ):
        reads.append((mount_point, path))
        if path == "svc/prod":
            return {"data": {"data": {"BULK_LITERAL": "vault://not-a-ref"}}}
        if path == "Shared/Llm":
            return {"data": {"data": {"openai": "sk-o", "anthropic": "sk-a"}}}
        if path == "Tenants/Acme":
            return {"data": {"data": {"secret": "acme-s"}}}
        raise AssertionError(path)

    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        mock_cls.return_value.secrets.kv.v2.read_secret_version.side_effect = (
            fake_read
        )
        cfg = Configs(Svc, TenantCfg)
        assert cfg.general.API_KEY == "sk-o"
        assert cfg.general.NESTED == ["sk-a"]
        assert cfg.general.BULK_LITERAL == "vault://not-a-ref"
        assert (await cfg.get("acme")).TENANT_SECRET == "acme-s"
        assert reads.count(("secret", "Shared/Llm")) == 1
        assert reads.count(("secret", "Tenants/Acme")) == 1

    VaultHandler.unbind()
    with pytest.raises(RuntimeError, match="VAULT_ADDR"):
        resolve_vault_refs("vault://Shared/Llm#openai")

    defaults_only = load_settings(
        VaultSettings,
        config_stream=yaml_path,
        defaults_only=True,
        resolve_vault=False,
    )
    assert defaults_only["default"].VAULT_SECRET_PATH == "svc/prod"


def test_configs_fails_fast_when_vault_addr_set_without_hvac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Svc(BaseGeneralSettings, VaultSettings): ...

    (tmp_path / "tenants.yaml").write_text(
        "default:\n"
        "  PROJECT_NAME: svc\n"
        "  ENVIRONMENT: prod\n"
        "  VAULT_ADDR: http://vault-proxy:8200\n"
    )
    monkeypatch.chdir(tmp_path)
    with (
        patch("fastloom.tenant.settings.HVAC_INSTALLED", False),
        pytest.raises(RuntimeError, match="fastloom\\[vault\\]"),
    ):
        Configs(Svc, BaseModel)


async def test_vault_database_lease_lazy_overlap_fallback_and_static(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.return_value = {
            "data": {"username": "u1", "password": "p1"},
            "lease_id": "l1",
            "lease_duration": 7200,
            "renewable": True,
        }
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

        lease = VaultDatabaseLease("pg-role", pool_recycle=1800)
        assert isinstance(lease._creds, DatabaseCredentials)
        assert lease.get_credentials() == ("u1", "p1")
        assert client.secrets.database.generate_credentials.call_count == 1

        now[0] = 4599.0
        assert lease.get_credentials() == ("u1", "p1")
        assert client.secrets.database.generate_credentials.call_count == 1

        now[0] = 4600.0
        client.secrets.database.generate_credentials.side_effect = (
            RuntimeError("vault hiccup")
        )
        assert lease.get_credentials() == ("u1", "p1")

        client.secrets.database.generate_credentials.side_effect = None
        client.secrets.database.generate_credentials.return_value = {
            "data": {"username": "u2", "password": "p2"},
            "lease_id": "l2",
            "lease_duration": 7200,
            "renewable": True,
        }
        assert lease.get_credentials() == ("u2", "p2")
        assert (lease.username, lease.password) == ("u2", "p2")

        now[0] = 20000.0
        client.secrets.database.generate_credentials.side_effect = (
            RuntimeError("vault down")
        )
        with pytest.raises(RuntimeError, match="vault down"):
            lease.get_credentials()

        await lease.revoke()
        client.sys.revoke_lease.assert_called_once_with(lease_id="l2")

        client.secrets.database.generate_credentials.side_effect = None
        client.secrets.database.generate_credentials.return_value = {
            "data": {"username": "u3", "password": "p3"},
            "lease_id": "l3",
            "lease_duration": 1800,
            "renewable": True,
        }
        with caplog.at_level("WARNING"):
            VaultDatabaseLease("pg-short", pool_recycle=1800)
        assert "too short" in caplog.text

        client.secrets.database.get_static_credentials.return_value = {
            "data": {
                "username": "static_u",
                "password": "sp1",
                "rotation_period": 86400,
                "ttl": 100,
            }
        }
        static_lease = VaultDatabaseLease("pg-static", static=True)
        assert isinstance(static_lease._creds, StaticDatabaseCredentials)
        client.secrets.database.get_static_credentials.return_value = {
            "data": {
                "username": "static_u",
                "password": "sp2",
                "rotation_period": 86400,
                "ttl": 86400,
            }
        }
        assert static_lease.get_credentials() == ("static_u", "sp2")
        await static_lease.revoke()
        assert client.sys.revoke_lease.call_count == 1


async def test_pg_manager_vault_fail_fast_and_teardown_order() -> None:
    settings = PostgresSettings(
        POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
        POSTGRES_VAULT_ROLE="pg-role",
    )
    with pytest.raises(RuntimeError, match="Vault is not enabled"):
        PGManager(settings)
    assert PGManager._self is None

    events: list[str] = []
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.return_value = {
            "data": {"username": "dyn_u", "password": "dyn_p"},
            "lease_id": "lease-order",
            "lease_duration": 7200,
            "renewable": True,
        }
        client.sys.revoke_lease.side_effect = lambda lease_id: events.append(
            f"revoke:{lease_id}"
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

        async with PGManager.lifespan(settings) as mgr:
            real_dispose = type(mgr.engine).dispose

            async def tracked_dispose(self: Any, close: bool = True) -> None:
                events.append(f"dispose:{close}")
                await real_dispose(self, close=close)

            with patch.object(type(mgr.engine), "dispose", tracked_dispose):
                assert mgr._vault_lease is not None
                cparams: dict[str, str] = {}
                cast(Any, mgr.engine.sync_engine.dialect.dispatch).do_connect(
                    mgr.engine.sync_engine.dialect, MagicMock(), (), cparams
                )
                assert cparams == {"user": "dyn_u", "password": "dyn_p"}
                await PGManager.close()

        assert PGManager._self is None
        assert events == [
            "dispose:True",
            "revoke:lease-order",
        ]
