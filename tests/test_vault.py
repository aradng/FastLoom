import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from hvac.exceptions import Forbidden, InvalidRequest
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.util import greenlet_spawn

from fastloom.credentials import (
    _FACTORIES,
    CredentialProvider,
    register_credential_factory,
    resolve_credentials,
)
from fastloom.db.sql.manager import PGManager, SQLAlchemyManager
from fastloom.db.sql.settings import PostgresSettings
from fastloom.settings.general import BaseGeneralSettings
from fastloom.tenant.settings import Configs
from fastloom.tenant.utils import load_settings
from fastloom.test.fixtures.settings import tc_context
from fastloom.vault.db import VaultDatabaseLease
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
    VaultRef,
    VaultRoleConfig,
)
from fastloom.vault.settings import VaultSettings
from fastloom.vault.utils import resolve_vault_refs
from tests.vault_helpers import FakeCredentialProvider, dyn_creds

_VAULT_ENV_VARS = (
    "VAULT_ADDR",
    "VAULT_TOKEN",
    "VAULT_TOKEN_FILE",
    "VAULT_ROLE_ID",
    "VAULT_SECRET_ID",
    "VAULT_NAMESPACE",
    "VAULT_SECRET_PATH",
    "VAULT_VERIFY",
)


@pytest.fixture(autouse=True)
def _clean_singletons(monkeypatch: pytest.MonkeyPatch):
    for var in _VAULT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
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
        "vault://app/prod#a#b",
        "vault://#key",
        "vault:///#key",
        "vault://a//b#key",
        "vault://../sys/health#key",
        "vault://app/./prod#key",
        "vault://app/prod?mount=../sys#key",
        "vault://app/prod?#key",
        "vault://app/prod?path=other#key",
        "vault://app/prod?key=other#key",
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


def test_vault_ref_direct_construction_enforces_validators() -> None:
    with pytest.raises(ValidationError):
        VaultRef(path="a//b", key="k")
    with pytest.raises(ValidationError):
        VaultRef(path="../sys", key="k")
    with pytest.raises(ValidationError):
        VaultRef(path="app/prod", key="k", mount="../sys")
    with pytest.raises(ValidationError):
        VaultRef.model_validate({"path": "app/prod", "key": "k", "extra": 1})


def test_vault_settings_validation_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in _VAULT_ENV_VARS:
        monkeypatch.setenv(var, "")
    settings = VaultSettings()
    assert settings.VAULT_ADDR is None
    assert settings.VAULT_TOKEN is None
    assert settings.VAULT_TOKEN_FILE is None
    assert settings.VAULT_ROLE_ID is None
    assert settings.VAULT_SECRET_ID is None
    assert settings.VAULT_NAMESPACE is None
    assert settings.VAULT_SECRET_PATH is None
    assert settings.VAULT_VERIFY is True

    for var in _VAULT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    ca_bundle = tmp_path / "ca.pem"
    ca_bundle.write_text("cert")
    token_file = tmp_path / "token"
    token_file.write_text("tok")

    assert ca_bundle == VaultSettings(VAULT_VERIFY=ca_bundle).VAULT_VERIFY
    assert VaultSettings(VAULT_VERIFY=False).VAULT_VERIFY is False
    assert VaultSettings(VAULT_ROLE_ID="role-only").VAULT_ROLE_ID == (
        "role-only"
    )
    tok_settings = VaultSettings(VAULT_TOKEN="  s.secret  ")
    assert tok_settings.VAULT_TOKEN == "s.secret"
    assert "s.secret" not in repr(tok_settings)
    approle_settings = VaultSettings(
        VAULT_ROLE_ID="r1", VAULT_SECRET_ID="sec-1"
    )
    assert "sec-1" not in repr(approle_settings)

    with pytest.raises(ValidationError):
        VaultSettings(VAULT_SECRET_ID="sec-only")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_TOKEN="   ")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_TOKEN="t", VAULT_TOKEN_FILE=token_file)
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_TOKEN="t", VAULT_ROLE_ID="r")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_TOKEN_FILE=token_file, VAULT_ROLE_ID="r")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_VERIFY=tmp_path / "missing.pem")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_KV_MOUNT="")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_DB_MOUNT="")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_RABBIT_MOUNT="")
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_RABBIT_MOUNT="../sys")
    assert VaultSettings(VAULT_RABBIT_MOUNT="/rmq/").VAULT_RABBIT_MOUNT == (
        "rmq"
    )
    with pytest.raises(ValidationError):
        VaultSettings(VAULT_APPROLE_MOUNT="")


def test_postgres_and_db_cred_schemas() -> None:
    dsn = "postgresql+asyncpg://localhost:5432/app"
    for bad in (
        "",
        "   ",
        {"role": "pg-role", "mount": "../sys"},
        {"static": True},
    ):
        with pytest.raises(ValidationError):
            PostgresSettings.model_validate(
                {"POSTGRES_DSN": dsn, "POSTGRES_VAULT": bad}
            )
    shorthand = PostgresSettings.model_validate(
        {"POSTGRES_DSN": dsn, "POSTGRES_VAULT": " pg-role "}
    )
    assert VaultRoleConfig(role="pg-role") == shorthand.POSTGRES_VAULT
    valid = PostgresSettings.model_validate(
        {
            "POSTGRES_DSN": dsn,
            "POSTGRES_VAULT": {
                "role": " pg-static ",
                "static": True,
                "mount": "/db-pg/",
            },
        }
    )
    assert (
        VaultRoleConfig(role="pg-static", static=True, mount="db-pg")
        == valid.POSTGRES_VAULT
    )

    dyn = DatabaseCredentials.model_validate(
        {
            "data": {"username": "u", "password": "secret-pw"},
            "lease_id": "l1",
            "lease_duration": 60,
            "renewable": True,
        }
    )
    assert "secret-pw" not in repr(dyn)
    with pytest.raises(ValidationError):
        DatabaseCredentials.model_validate(
            {
                "data": {"username": "u", "password": "p"},
                "lease_id": "l1",
                "lease_duration": 0,
                "renewable": True,
            }
        )
    with pytest.raises(ValidationError):
        StaticDatabaseCredentials.model_validate(
            {
                "data": {
                    "username": "u",
                    "password": "p",
                    "rotation_period": 0,
                    "ttl": 10,
                }
            }
        )


def test_vault_handler_disabled_and_unbound_methods() -> None:
    VaultHandler(VaultSettings())
    assert VaultHandler.enabled is False
    for call in (
        lambda: VaultHandler.read_secret("app/prod"),
        lambda: VaultHandler.get_database_credentials("r"),
        lambda: VaultHandler.get_static_database_credentials("r"),
        lambda: VaultHandler.renew_lease("l1"),
        lambda: VaultHandler.is_lease_valid("l1"),
        lambda: VaultHandler.revoke_lease("l1"),
    ):
        with pytest.raises(RuntimeError, match="Vault is not enabled"):
            call()


def test_vault_handler_auth_modes_and_reauth(tmp_path: Path) -> None:
    with (
        patch("fastloom.vault.lifehooks.HVAC_INSTALLED", False),
        pytest.raises(RuntimeError, match="fastloom\\[vault\\]"),
    ):
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
    assert VaultHandler._self is None

    ca_bundle = tmp_path / "ca.pem"
    ca_bundle.write_text("cert")
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_NAMESPACE="ns1",
                VAULT_VERIFY=ca_bundle,
                VAULT_TIMEOUT=3.5,
            )
        )
        assert VaultHandler.enabled is True
        assert mock_cls.call_args.kwargs == {
            "url": "http://vault-proxy:8200/",
            "token": "",
            "namespace": "ns1",
            "verify": str(ca_bundle),
            "timeout": 3.5,
        }
        client.auth.token.lookup_self.assert_called_once()

    VaultHandler.unbind()
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_TOKEN="s.direct",
                VAULT_VERIFY=False,
            )
        )
        assert mock_cls.call_args.kwargs["token"] == "s.direct"
        assert mock_cls.call_args.kwargs["verify"] is False

    VaultHandler.unbind()
    empty_token_file = tmp_path / "empty_token"
    empty_token_file.write_text("  \n")
    with pytest.raises(ValueError, match="empty"):
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_TOKEN_FILE=empty_token_file,
            )
        )
    assert VaultHandler._self is None

    token_file = tmp_path / "token"
    token_file.write_text("  s.v1 \n")
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.token = "s.v1"
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_TOKEN_FILE=token_file,
            )
        )
        assert mock_cls.call_args.kwargs["token"] == "s.v1"

        token_file.write_text("s.v2\n")
        st = token_file.stat()
        os.utime(token_file, (st.st_atime, st.st_mtime + 2.0))
        client.secrets.kv.v2.read_secret_version.return_value = {
            "data": {"data": {"a": 1}}
        }
        assert VaultHandler.read_secret("app/prod") == {"a": 1}
        assert client.token == "s.v2"

        def fail_then_rotate(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            if client.token == "s.v2":
                token_file.write_text("s.v3\n")
                raise Forbidden("expired")
            return {"data": {"data": {"a": 2}}}

        client.secrets.kv.v2.read_secret_version.side_effect = fail_then_rotate
        assert VaultHandler.read_secret("app/prod") == {"a": 2}
        assert client.token == "s.v3"

    VaultHandler.unbind()
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_ROLE_ID="rid",
                VAULT_SECRET_ID="sid",
                VAULT_APPROLE_MOUNT="custom-approle",
            )
        )
        client.auth.approle.login.assert_called_once_with(
            role_id="rid",
            secret_id="sid",
            mount_point="custom-approle",
        )
        client.sys.renew_lease.side_effect = [
            Forbidden("expired"),
            {"lease_id": "l1", "lease_duration": 300, "renewable": True},
        ]
        lease = VaultHandler.renew_lease("l1", increment=300)
        assert lease.lease_duration == 300
        assert client.auth.approle.login.call_count == 2


def test_vault_handler_fail_fast_does_not_bind_half_state() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        mock_cls.return_value.auth.token.lookup_self.side_effect = Forbidden(
            "denied"
        )
        with pytest.raises(Forbidden):
            VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        assert VaultHandler._self is None
        assert VaultHandler.enabled is False


def test_read_secret_uncached_cached_deepcopy_and_key_isolation() -> None:
    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.kv.v2.read_secret_version.side_effect = [
            {"data": {"data": {"nested": {"k": "v1"}}}},
            {"data": {"data": {"nested": {"k": "v2"}}}},
            {"data": {"data": {"nested": {"k": "cached"}}}},
            {"data": {"data": {"nested": {"k": "other-mount"}}}},
            {"data": {"data": {"nested": {"k": "v3"}}}},
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200", VAULT_KV_MOUNT="kv"
            )
        )
        assert VaultHandler.read_secret("app/prod")["nested"]["k"] == "v1"
        assert VaultHandler.read_secret("app/prod")["nested"]["k"] == "v2"
        assert client.secrets.kv.v2.read_secret_version.call_count == 2

        first = VaultHandler.read_secret("app/prod", cached=True)
        first["nested"]["k"] = "mutated"
        second = VaultHandler.read_secret("app/prod", cached=True)
        assert second == {"nested": {"k": "cached"}}
        assert client.secrets.kv.v2.read_secret_version.call_count == 3

        assert (
            VaultHandler.read_secret(
                "app/prod", mount_point="other", cached=True
            )["nested"]["k"]
            == "other-mount"
        )
        assert (
            VaultHandler.read_secret("app/prod", version=3, cached=True)[
                "nested"
            ]["k"]
            == "v3"
        )
        assert client.secrets.kv.v2.read_secret_version.call_count == 5
        assert (
            client.secrets.kv.v2.read_secret_version.call_args.kwargs[
                "raise_on_deleted_version"
            ]
            is True
        )


async def test_resolve_vault_refs_precedence_and_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Svc(BaseGeneralSettings, VaultSettings):
        VAULT_KV_MOUNT: str = "kv2"
        SHARED: str
        API_KEY: str
        BULK_LITERAL: str
        NESTED: dict[str, Any]

    class TenantCfg(BaseModel):
        SHARED: str = "schema-default"
        TENANT_SECRET: str = "default"

    yaml_path = tmp_path / "tenants.yaml"
    yaml_path.write_text(
        "default:\n"
        "  PROJECT_NAME: svc\n"
        "  ENVIRONMENT: prod\n"
        "  VAULT_ADDR: http://vault-proxy:8200\n"
        "  VAULT_SECRET_PATH: svc/prod\n"
        "  SHARED: from-default\n"
        "  API_KEY: vault://Shared/Llm?mount=extra&version=2#openai\n"
        "  NESTED:\n"
        "    list:\n"
        "      - vault://Shared/Llm#anthropic\n"
        "    count: 42\n"
        "acme:\n"
        "  SHARED: from-tenant\n"
        "  TENANT_SECRET: vault://Tenants/Acme#secret\n"
        "beta:\n"
        "  TENANT_SECRET: vault://Tenants/Acme#secret\n"
    )
    monkeypatch.chdir(tmp_path)

    reads: list[tuple[str, str, int | None]] = []

    def fake_read(
        path: str,
        version: int | None = None,
        mount_point: str = "secret",
        raise_on_deleted_version: bool = True,
    ) -> dict[str, Any]:
        reads.append((mount_point, path, version))
        if path == "svc/prod":
            return {
                "data": {
                    "data": {
                        "SHARED": "from-bulk",
                        "BULK_LITERAL": "vault://not-a-ref",
                    }
                }
            }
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
        assert VaultHandler.settings.VAULT_KV_MOUNT == "kv2"
        assert cfg.general.SHARED == "from-bulk"
        assert cfg.general.API_KEY == "sk-o"
        assert cfg.general.NESTED == {"list": ["sk-a"], "count": 42}
        assert cfg.general.BULK_LITERAL == "vault://not-a-ref"
        assert (await cfg.get("acme")).SHARED == "from-tenant"
        assert (await cfg.get("beta")).SHARED == "from-bulk"
        assert cfg.tenant_schema.config_default["SHARED"] == "from-bulk"
        assert ("kv2", "svc/prod", None) in reads
        assert ("extra", "Shared/Llm", 2) in reads
        assert ("kv2", "Shared/Llm", None) in reads
        assert reads.count(("kv2", "Tenants/Acme", None)) == 1

        with pytest.raises(KeyError, match="missing"):
            resolve_vault_refs("vault://Shared/Llm#missing")
        assert resolve_vault_refs(123) == 123

        with (
            patch(
                "fastloom.test.fixtures.settings.get_settings_cls",
                return_value=BaseGeneralSettings,
            ),
            patch(
                "fastloom.test.fixtures.settings.get_tenant_cls",
                return_value=BaseModel,
            ),
        ):
            with tc_context(
                BaseGeneralSettings(PROJECT_NAME="t", ENVIRONMENT="local")
            ):
                assert VaultHandler._self is None
            assert VaultHandler.enabled is True
            with (
                pytest.raises(RuntimeError, match="inner"),
                tc_context(
                    BaseGeneralSettings(PROJECT_NAME="t", ENVIRONMENT="local")
                ),
            ):
                assert VaultHandler._self is None
                raise RuntimeError("inner")
            assert VaultHandler.enabled is True

    VaultHandler.unbind()
    with pytest.raises(RuntimeError, match="VAULT_ADDR"):
        resolve_vault_refs("vault://Shared/Llm#openai")

    empty_default_yaml = tmp_path / "empty_default.yaml"
    empty_default_yaml.write_text("default:\n")
    loaded = load_settings(
        VaultSettings,
        config_stream=empty_default_yaml,
        defaults_only=True,
        resolve_vault=False,
    )
    assert loaded["default"].VAULT_ADDR is None


def test_configs_vault_failure_leaves_singleton_unbound(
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
        patch("fastloom.vault.lifehooks.HVAC_INSTALLED", False),
        pytest.raises(RuntimeError, match="fastloom\\[vault\\]"),
    ):
        Configs(Svc, BaseModel)
    assert Configs._self is None


async def test_vault_database_lease_dynamic_overlap_and_backoff(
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
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=15.0,
            )
        )

        lease = VaultDatabaseLease("pg-role", pool_recycle=1800)
        assert lease.get_cached_credentials() == ("u1", "p1")
        assert lease.get_credentials() == ("u1", "p1")
        assert client.secrets.database.generate_credentials.call_count == 1

        now[0] = 4599.0
        assert lease.get_cached_credentials() == ("u1", "p1")

        now[0] = 4600.0
        assert lease.get_cached_credentials() is None
        client.secrets.database.generate_credentials.side_effect = (
            RuntimeError("vault hiccup")
        )
        with caplog.at_level("WARNING"):
            assert lease.get_credentials() == ("u1", "p1")
        assert "reusing active credentials" in caplog.text

        now[0] = 4614.0
        assert lease.get_cached_credentials() == ("u1", "p1")
        assert client.secrets.database.generate_credentials.call_count == 2

        now[0] = 4615.0
        client.secrets.database.generate_credentials.side_effect = None
        client.secrets.database.generate_credentials.return_value = {
            "data": {"username": "u2", "password": "p2"},
            "lease_id": "l2",
            "lease_duration": 7200,
            "renewable": True,
        }
        assert lease.get_credentials() == ("u2", "p2")

        def slow_fail(*_args: Any, **_kwargs: Any) -> Any:
            now[0] = 20000.0
            raise RuntimeError("vault timed out")

        now[0] = 11800.0
        client.secrets.database.generate_credentials.side_effect = slow_fail
        with pytest.raises(RuntimeError, match="vault timed out"):
            lease.get_credentials()

        now[0] = 5000.0
        revoked: list[str] = []
        client.sys.revoke_lease.side_effect = lambda lease_id: revoked.append(
            lease_id
        )
        await lease.revoke()
        assert revoked == ["l1", "l2"]


async def test_vault_database_lease_intermediate_short_ttl_and_revoke_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            {
                "data": {"username": "mid1", "password": "p1"},
                "lease_id": "lm1",
                "lease_duration": 3000,
                "renewable": True,
            },
            {
                "data": {"username": "mid2", "password": "p2"},
                "lease_id": "lm2",
                "lease_duration": 3000,
                "renewable": True,
            },
            {
                "data": {"username": "short1", "password": "p1"},
                "lease_id": "ls1",
                "lease_duration": 1800,
                "renewable": True,
            },
            {
                "data": {"username": "short2", "password": "p2"},
                "lease_id": "ls2",
                "lease_duration": 1800,
                "renewable": True,
            },
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

        mid = VaultDatabaseLease("pg-mid", pool_recycle=1800)
        now[0] = 2199.0
        assert mid.get_credentials() == ("mid1", "p1")
        now[0] = 2200.0
        assert mid.get_credentials() == ("mid2", "p2")

        now[0] = 1000.0
        with caplog.at_level("WARNING"):
            short = VaultDatabaseLease("pg-short", pool_recycle=1800)
        assert "incompatible" in caplog.text
        now[0] = 1899.0
        assert short.get_credentials() == ("short1", "p1")
        now[0] = 1900.0
        assert short.get_credentials() == ("short2", "p2")

        client.sys.revoke_lease.side_effect = RuntimeError("revoke boom")
        with caplog.at_level("WARNING"):
            await short.revoke()
        assert "revocation failed" in caplog.text


async def test_vault_database_lease_static_and_concurrency() -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.get_static_credentials.return_value = {
            "data": {
                "username": "static_u",
                "password": "sp1",
                "rotation_period": 86400,
                "ttl": 100,
            }
        }
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_STATIC_REFRESH_MARGIN=10.0,
            )
        )

        static_lease = VaultDatabaseLease(
            VaultRoleConfig(role="pg-static", static=True, mount="db-custom")
        )
        assert (
            client.secrets.database.get_static_credentials.call_args.kwargs[
                "mount_point"
            ]
            == "db-custom"
        )
        now[0] = 1089.0
        assert static_lease.get_credentials() == ("static_u", "sp1")
        assert client.secrets.database.get_static_credentials.call_count == 1

        now[0] = 1091.0
        client.secrets.database.get_static_credentials.side_effect = (
            RuntimeError("hiccup")
        )
        assert static_lease.get_credentials() == ("static_u", "sp1")

        now[0] = 1100.0
        client.secrets.database.get_static_credentials.side_effect = None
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
        client.sys.revoke_lease.assert_not_called()

        client.secrets.database.generate_credentials.side_effect = [
            {
                "data": {"username": "c1", "password": "p1"},
                "lease_id": "lc1",
                "lease_duration": 100,
                "renewable": True,
            },
            {
                "data": {"username": "c2", "password": "p2"},
                "lease_id": "lc2",
                "lease_duration": 100,
                "renewable": True,
            },
        ]
        now[0] = 1000.0
        conc = VaultDatabaseLease("pg-conc")
        now[0] = 1060.0
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(lambda _: conc.get_credentials(), range(4))
            )
        assert results == [("c2", "p2")] * 4
        assert client.secrets.database.generate_credentials.call_count == 2


async def test_pg_manager_plain_static_and_fail_fast() -> None:
    plain = PostgresSettings(
        POSTGRES_DSN="postgresql+asyncpg://user:pw@localhost:5432/app"
    )
    async with PGManager.lifespan(plain) as mgr:
        assert mgr._credentials is None

    dyn_settings = PostgresSettings(
        POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
        POSTGRES_VAULT=VaultRoleConfig(role="pg-role"),
    )
    with pytest.raises(RuntimeError, match="Vault is not enabled"):
        PGManager(dyn_settings)
    assert PGManager._self is None

    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = Forbidden(
            "denied"
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        with pytest.raises(Forbidden):
            PGManager(dyn_settings)
        assert PGManager._self is None

        client.secrets.database.get_static_credentials.return_value = {
            "data": {
                "username": "st_u",
                "password": "st_p",
                "rotation_period": 86400,
                "ttl": 100,
            }
        }
        static_settings = PostgresSettings(
            POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
            POSTGRES_VAULT=VaultRoleConfig(role="pg-static", static=True),
        )
        async with PGManager.lifespan(static_settings) as mgr:
            cparams: dict[str, str] = {}
            fake_conn = object()
            with patch.object(
                mgr.engine.sync_engine.dialect,
                "connect",
                return_value=fake_conn,
            ) as mock_connect:
                conn = await greenlet_spawn(
                    next(
                        iter(
                            cast(
                                Any, mgr.engine.sync_engine.dialect.dispatch
                            ).do_connect
                        )
                    ),
                    mgr.engine.sync_engine.dialect,
                    MagicMock(),
                    (),
                    cparams,
                )
            assert conn is fake_conn
            assert cparams == {"user": "st_u", "password": "st_p"}
            mock_connect.assert_called_once_with(user="st_u", password="st_p")
        client.sys.revoke_lease.assert_not_called()


async def test_pg_manager_lifespan_teardown_and_dispose_error() -> None:
    settings = PostgresSettings(
        POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
        POSTGRES_VAULT=VaultRoleConfig(role="pg-role"),
        POSTGRES_POOL_RECYCLE=900,
    )
    events: list[str] = []
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            {
                "data": {"username": "dyn_u1", "password": "dyn_p1"},
                "lease_id": "lease-1",
                "lease_duration": 7200,
                "renewable": True,
            },
            {
                "data": {"username": "dyn_u2", "password": "dyn_p2"},
                "lease_id": "lease-2",
                "lease_duration": 7200,
                "renewable": True,
            },
            {
                "data": {"username": "dyn_u3", "password": "dyn_p3"},
                "lease_id": "lease-3",
                "lease_duration": 7200,
                "renewable": True,
            },
        ]
        client.sys.revoke_lease.side_effect = lambda lease_id: events.append(
            f"revoke:{lease_id}"
        )
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

        real_dispose = AsyncEngine.dispose

        async def tracked_dispose(
            self: AsyncEngine, close: bool = True
        ) -> None:
            events.append(f"dispose:{close}")
            await real_dispose(self, close=close)

        with patch.object(AsyncEngine, "dispose", tracked_dispose):
            async with PGManager.lifespan(settings) as mgr:
                cparams: dict[str, str] = {}
                with patch.object(
                    mgr.engine.sync_engine.dialect,
                    "connect",
                    return_value=object(),
                ):
                    await greenlet_spawn(
                        cast(
                            Any, mgr.engine.sync_engine.dialect.dispatch
                        ).do_connect,
                        mgr.engine.sync_engine.dialect,
                        MagicMock(),
                        (),
                        cparams,
                    )
                    assert cparams == {"user": "dyn_u1", "password": "dyn_p1"}

                    now[0] = 5000.0
                    cparams2: dict[str, str] = {}
                    await greenlet_spawn(
                        cast(
                            Any, mgr.engine.sync_engine.dialect.dispatch
                        ).do_connect,
                        mgr.engine.sync_engine.dialect,
                        MagicMock(),
                        (),
                        cparams2,
                    )
                    assert cparams2 == {"user": "dyn_u2", "password": "dyn_p2"}

        assert PGManager._self is None
        assert events == [
            "dispose:True",
            "revoke:lease-1",
            "revoke:lease-2",
        ]

        events.clear()
        now[0] = 1000.0

        async def failing_dispose(
            self: AsyncEngine, close: bool = True
        ) -> None:
            events.append("dispose:fail")
            raise RuntimeError("dispose boom")

        with (
            patch.object(AsyncEngine, "dispose", failing_dispose),
            pytest.raises(RuntimeError, match="dispose boom"),
        ):
            async with PGManager.lifespan(settings):
                pass
        assert PGManager._self is None
        assert events == ["dispose:fail", "revoke:lease-3"]


async def test_vault_database_lease_refresh_if_invalid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            {
                "data": {"username": "u1", "password": "p1"},
                "lease_id": "l1",
                "lease_duration": 7200,
                "renewable": True,
            },
            {
                "data": {"username": "u2", "password": "p2"},
                "lease_id": "l2",
                "lease_duration": 7200,
                "renewable": True,
            },
            {
                "data": {"username": "u3", "password": "p3"},
                "lease_id": "l3",
                "lease_duration": 7200,
                "renewable": True,
            },
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=30.0,
            )
        )
        lease = VaultDatabaseLease("pg-role")

        # Lease still valid in Vault (200) -> does NOT mint new creds
        client.sys.read_lease.return_value = {
            "data": {"id": "l1", "ttl": 7000}
        }
        assert VaultHandler.is_lease_valid("l1") is True
        assert lease.refresh_if_invalid("u1", "p1") is None
        assert client.secrets.database.generate_credentials.call_count == 1

        # Inside cooldown -> skips Vault lookup altogether
        now[0] = 1010.0
        assert lease.refresh_if_invalid("u1", "p1") is None
        assert client.sys.read_lease.call_count == 2

        # After cooldown, Vault reports invalid lease -> rotates u1 -> u2
        now[0] = 1031.0
        client.sys.read_lease.side_effect = InvalidRequest("invalid lease")
        assert lease.refresh_if_invalid("u1", "p1") == ("u2", "p2")
        # Stale (u1, p1) caller reuses already-rotated (u2, p2) via CAS
        assert lease.refresh_if_invalid("u1", "p1") == ("u2", "p2")
        assert client.secrets.database.generate_credentials.call_count == 2

        # Immediate consecutive revocation of the newly minted lease (within
        # VAULT_DB_FAILURE_BACKOFF) must NOT be blocked by the prior attempt.
        now[0] = 1032.0
        assert lease.refresh_if_invalid("u2", "p2") == ("u3", "p3")
        assert client.secrets.database.generate_credentials.call_count == 3

        # Vault lookup failure (e.g. network/403) logs warning & arms backoff
        now[0] = 1033.0
        client.sys.read_lease.side_effect = RuntimeError("vault unreachable")
        with caplog.at_level("WARNING"):
            assert lease.refresh_if_invalid("u3", "p3") is None
        assert "verification/refresh failed" in caplog.text
        # Inside backoff after failed lookup -> skips Vault lookup altogether
        now[0] = 1040.0
        calls_before = client.sys.read_lease.call_count
        assert lease.refresh_if_invalid("u3", "p3") is None
        assert client.sys.read_lease.call_count == calls_before
        assert client.secrets.database.generate_credentials.call_count == 3

        # Revoked l1/l2 dropped from _prior_leases; only active l3 is revoked
        revoked: list[str] = []
        client.sys.revoke_lease.side_effect = lambda lease_id: revoked.append(
            lease_id
        )
        await lease.revoke()
        assert revoked == ["l3"]


def test_vault_database_lease_static_refresh_if_invalid() -> None:
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.get_static_credentials.side_effect = [
            {
                "data": {
                    "username": "su",
                    "password": "sp1",
                    "rotation_period": 86400,
                    "ttl": 3600,
                }
            },
            {
                "data": {
                    "username": "su",
                    "password": "sp1",
                    "rotation_period": 86400,
                    "ttl": 3500,
                }
            },
            {
                "data": {
                    "username": "su",
                    "password": "sp2",
                    "rotation_period": 86400,
                    "ttl": 86400,
                }
            },
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=10.0,
            )
        )
        lease = VaultDatabaseLease(
            VaultRoleConfig(role="pg-static", static=True)
        )
        assert lease.refresh_if_invalid("su", "sp1") is None
        now[0] = 1011.0
        assert lease.refresh_if_invalid("su", "sp1") == ("su", "sp2")
        client.sys.read_lease.assert_not_called()


async def test_pg_manager_retries_once_when_vault_lease_revoked() -> None:
    settings = PostgresSettings(
        POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
        POSTGRES_VAULT=VaultRoleConfig(role="pg-role"),
    )
    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            {
                "data": {"username": "u1", "password": "p1"},
                "lease_id": "l1",
                "lease_duration": 7200,
                "renewable": True,
            },
            {
                "data": {"username": "u2", "password": "p2"},
                "lease_id": "l2",
                "lease_duration": 7200,
                "renewable": True,
            },
        ]
        VaultHandler(
            VaultSettings(
                VAULT_ADDR="http://vault-proxy:8200",
                VAULT_DB_FAILURE_BACKOFF=30.0,
            )
        )
        async with PGManager.lifespan(settings) as mgr:
            do_connect_fn = next(
                iter(
                    cast(
                        Any, mgr.engine.sync_engine.dialect.dispatch
                    ).do_connect
                )
            )
            # 1) DB outage while Vault lease is valid -> re-raises, no mint
            client.sys.read_lease.return_value = {"data": {"id": "l1"}}
            with (
                patch.object(
                    mgr.engine.sync_engine.dialect,
                    "connect",
                    side_effect=TimeoutError("network timeout"),
                ),
                pytest.raises(TimeoutError, match="network timeout"),
            ):
                await greenlet_spawn(
                    do_connect_fn,
                    mgr.engine.sync_engine.dialect,
                    MagicMock(),
                    (),
                    {},
                )
            assert client.secrets.database.generate_credentials.call_count == 1

            # 2) Revoked lease after cooldown -> rotates u1 -> u2 and succeeds
            now[0] = 1031.0
            client.sys.read_lease.side_effect = InvalidRequest("invalid lease")
            live_conn = object()
            with patch.object(
                mgr.engine.sync_engine.dialect,
                "connect",
                side_effect=[RuntimeError("any driver error"), live_conn],
            ) as mock_connect:
                cparams: dict[str, str] = {}
                got = await greenlet_spawn(
                    do_connect_fn,
                    mgr.engine.sync_engine.dialect,
                    MagicMock(),
                    (),
                    cparams,
                )
            assert got is live_conn
            assert cparams == {"user": "u2", "password": "p2"}
            assert mock_connect.call_count == 2

            # 3) DB outage while newly rotated l2 is valid -> arms cooldown,
            #    no mint, and subsequent error inside cooldown skips Vault
            client.sys.read_lease.side_effect = None
            client.sys.read_lease.return_value = {"data": {"id": "l2"}}
            with (
                patch.object(
                    mgr.engine.sync_engine.dialect,
                    "connect",
                    side_effect=RuntimeError("still broken"),
                ),
                pytest.raises(RuntimeError, match="still broken"),
            ):
                await greenlet_spawn(
                    do_connect_fn,
                    mgr.engine.sync_engine.dialect,
                    MagicMock(),
                    (),
                    {},
                )
            read_calls_after_arm = client.sys.read_lease.call_count
            with (
                patch.object(
                    mgr.engine.sync_engine.dialect,
                    "connect",
                    side_effect=RuntimeError("still broken"),
                ),
                pytest.raises(RuntimeError, match="still broken"),
            ):
                await greenlet_spawn(
                    do_connect_fn,
                    mgr.engine.sync_engine.dialect,
                    MagicMock(),
                    (),
                    {},
                )
            assert client.sys.read_lease.call_count == read_calls_after_arm
            assert client.secrets.database.generate_credentials.call_count == 2


async def test_sqlalchemy_manager_attach_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _CustomSQLSettings(BaseModel):
        DSN: str
        VAULT: VaultRoleConfig

    class _CustomSQLManager(SQLAlchemyManager[_CustomSQLSettings]):
        def get_engine(self) -> AsyncEngine:
            engine = create_async_engine(self.settings.DSN)
            self.attach_credentials(
                engine,
                self.settings.VAULT,
                user_param="username",
                password_param="secret",
            )
            self.engine = engine
            return engine

    settings = _CustomSQLSettings(
        DSN="postgresql+asyncpg://localhost:5432/analytics",
        VAULT=VaultRoleConfig(role="analytics-role", mount="db-custom"),
    )
    now = [1000.0]
    with (
        _CustomSQLManager.unbound(),
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        # Injected CredentialProvider takes precedence over settings.VAULT
        # on any SQLAlchemyManager subclass and is caller-owned on close/error.
        fake_provider = FakeCredentialProvider(
            ("di_u1", "di_p1"), refreshed=[("di_u2", "di_p2")]
        )
        async with _CustomSQLManager.lifespan(
            settings, credentials=fake_provider
        ) as di_mgr:
            di_do_connect = next(
                iter(
                    cast(
                        Any,
                        di_mgr.engine.sync_engine.dialect.dispatch,
                    ).do_connect
                )
            )
            di_cparams: dict[str, str] = {}
            fake_conn = object()
            with patch.object(
                di_mgr.engine.sync_engine.dialect,
                "connect",
                side_effect=[RuntimeError("revoked"), fake_conn],
            ):
                res = await greenlet_spawn(
                    di_do_connect,
                    di_mgr.engine.sync_engine.dialect,
                    MagicMock(),
                    (),
                    di_cparams,
                )
            assert res is fake_conn
            assert di_cparams == {"username": "di_u2", "secret": "di_p2"}
            assert fake_provider.auth_errors == [("di_u1", "di_p1")]
        assert fake_provider.close_calls == 0

        class _NoAttachManager(SQLAlchemyManager[_CustomSQLSettings]):
            def get_engine(self) -> AsyncEngine:
                self.engine = create_async_engine(self.settings.DSN)
                return self.engine

        with _NoAttachManager.unbound():
            async with _NoAttachManager.lifespan(
                settings, credentials=fake_provider
            ) as base_di_mgr:
                assert base_di_mgr._credentials is fake_provider
            assert fake_provider.close_calls == 0

        with pytest.raises(RuntimeError, match="Vault is not enabled"):
            _CustomSQLManager(settings)
        assert _CustomSQLManager._self is None

        with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
            client = mock_cls.return_value
            client.secrets.database.generate_credentials.side_effect = [
                {
                    "data": {"username": "an_u1", "password": "an_p1"},
                    "lease_id": "an-lease-1",
                    "lease_duration": 3600,
                    "renewable": True,
                },
                {
                    "data": {"username": "an_u2", "password": "an_p2"},
                    "lease_id": "an-lease-2",
                    "lease_duration": 3600,
                    "renewable": True,
                },
                {
                    "data": {"username": "an_u3", "password": "an_p3"},
                    "lease_id": "an-lease-3",
                    "lease_duration": 3600,
                    "renewable": True,
                },
            ]
            VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))

            with caplog.at_level("WARNING"):
                async with _CustomSQLManager.lifespan(settings) as mgr:
                    assert (
                        "incompatible with pool_recycle (-1s)" in caplog.text
                    )
                    assert (
                        client.secrets.database.generate_credentials.call_args.kwargs[
                            "mount_point"
                        ]
                        == "db-custom"
                    )
                    with pytest.raises(RuntimeError, match="already attached"):
                        mgr.attach_credentials(
                            mgr.engine, VaultRoleConfig(role="other-role")
                        )

                    do_connect_fn = next(
                        iter(
                            cast(
                                Any,
                                mgr.engine.sync_engine.dialect.dispatch,
                            ).do_connect
                        )
                    )
                    client.sys.read_lease.side_effect = InvalidRequest(
                        "invalid lease"
                    )
                    cparams: dict[str, str] = {}
                    fake_conn = object()
                    with patch.object(
                        mgr.engine.sync_engine.dialect,
                        "connect",
                        side_effect=[RuntimeError("auth failed"), fake_conn],
                    ):
                        got = await greenlet_spawn(
                            do_connect_fn,
                            mgr.engine.sync_engine.dialect,
                            MagicMock(),
                            (),
                            cparams,
                        )
                    assert got is fake_conn
                    assert cparams == {"username": "an_u2", "secret": "an_p2"}

            assert _CustomSQLManager._self is None
            client.sys.revoke_lease.assert_called_once_with(
                lease_id="an-lease-2"
            )

            client.sys.revoke_lease.reset_mock()
            with (
                patch.object(
                    _CustomSQLManager,
                    "instrument",
                    side_effect=RuntimeError("instrument boom"),
                ),
                pytest.raises(RuntimeError, match="instrument boom"),
            ):
                _CustomSQLManager(settings)
            assert _CustomSQLManager._self is None
            client.sys.revoke_lease.assert_called_once_with(
                lease_id="an-lease-3"
            )

            client.sys.revoke_lease.reset_mock()
            client.secrets.database.get_static_credentials.return_value = {
                "data": {
                    "username": "pg_st",
                    "password": "pw",
                    "rotation_period": 86400,
                    "ttl": 3600,
                }
            }
            pg_mount = PostgresSettings(
                POSTGRES_DSN="postgresql+asyncpg://localhost:5432/app",
                POSTGRES_VAULT=VaultRoleConfig(
                    role="pg-static", static=True, mount="db-pg"
                ),
            )
            async with PGManager.lifespan(pg_mount):
                assert (
                    client.secrets.database.get_static_credentials.call_args.kwargs[
                        "mount_point"
                    ]
                    == "db-pg"
                )
            client.sys.revoke_lease.assert_not_called()


async def test_vault_database_lease_async_singleflight_and_revoke_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio

    now = [1000.0]
    with (
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
        patch("fastloom.vault.db.time.monotonic", side_effect=lambda: now[0]),
    ):
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            dyn_creds("u1", "p1", "l1"),
            dyn_creds("u2", "p2", "l2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("role-sf")

        now[0] = 3000.0
        results = await asyncio.gather(
            *(lease.get_credentials_async() for _ in range(10))
        )
        assert results == [("u2", "p2")] * 10
        assert client.secrets.database.generate_credentials.call_count == 2

        revoked: list[str] = []
        client.sys.revoke_lease.side_effect = lambda lease_id: revoked.append(
            lease_id
        )
        lease.revoke_sync()
        assert revoked == ["l1", "l2"]
        assert lease.get_cached_credentials() is None

        revoked.clear()
        lease.revoke_sync()
        assert revoked == []

        client.secrets.database.generate_credentials.side_effect = None
        client.secrets.database.generate_credentials.return_value = {
            "data": {"username": "u3", "password": "p3"},
            "lease_id": "l3",
            "lease_duration": 3600,
            "renewable": True,
        }
        now[0] = 1000.0
        lease2 = VaultDatabaseLease("role-err")
        client.sys.revoke_lease.side_effect = RuntimeError("vault down")
        with caplog.at_level("WARNING"):
            lease2.revoke_sync()
        assert "revocation failed" in caplog.text


async def test_credential_registry_mro_and_vault_lease_protocol() -> None:
    class _BaseCfg(BaseModel):
        name: str

    class _SubCfg(_BaseCfg):
        extra: int = 1

    class _UnregisteredCfg(BaseModel):
        pass

    seen: list[tuple[str, dict[str, Any]]] = []
    fake = FakeCredentialProvider(("ru", "rp"))

    def _factory(cfg: _BaseCfg, **kwargs: Any) -> CredentialProvider:
        seen.append((cfg.name, kwargs))
        return fake

    saved_factories = dict(_FACTORIES)
    try:
        register_credential_factory(_BaseCfg, _factory)
        assert resolve_credentials(None) is None
        assert resolve_credentials(fake) is fake
        resolved = resolve_credentials(_SubCfg(name="sub"), pool_recycle=60)
        assert resolved is fake
        assert seen == [("sub", {"pool_recycle": 60})]
        with pytest.raises(TypeError, match="No credential provider"):
            resolve_credentials(_UnregisteredCfg())
    finally:
        _FACTORIES.clear()
        _FACTORIES.update(saved_factories)

    with patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls:
        client = mock_cls.return_value
        client.secrets.database.generate_credentials.side_effect = [
            dyn_creds("u1", "p1", "l1"),
            dyn_creds("u2", "p2", "l2"),
        ]
        VaultHandler(VaultSettings(VAULT_ADDR="http://vault-proxy:8200"))
        lease = VaultDatabaseLease("role-proto")
        assert isinstance(lease, CredentialProvider)
        client.sys.read_lease.side_effect = InvalidRequest("revoked")
        assert await lease.on_auth_error("u1", "p1") == ("u2", "p2")
        await lease.close()
        client.sys.revoke_lease.assert_called_once_with(lease_id="l2")

    with VaultHandler.unbound():
        VaultHandler(VaultSettings())
        with pytest.raises(RuntimeError, match="Vault is not enabled"):
            VaultHandler.get_rabbitmq_credentials("rmq-role")
