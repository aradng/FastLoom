from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import parse_qsl

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from fastloom.credentials import (
    CredentialProvider,
    register_credential_factory,
)

_RESERVED_QUERY_KEYS = frozenset({"path", "key"})


def _normalize_vault_path(value: str, field_name: str) -> str:
    if "@" in value or ":" in value:
        raise ValueError(
            f"Invalid Vault {field_name} {value!r}; "
            "authority components are not allowed"
        )
    normalized = value.strip("/")
    segments = normalized.split("/")
    if not normalized or any(seg in {"", ".", ".."} for seg in segments):
        raise ValueError(
            f"Invalid Vault {field_name} {value!r}; "
            "expected clean non-empty path segments"
        )
    return normalized


def _validate_vault_mount(value: str) -> str:
    return _normalize_vault_path(value, "mount")


VaultRole = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]
VaultMount = Annotated[str, AfterValidator(_validate_vault_mount)]


class DynamicVaultRoleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: VaultRole
    mount: VaultMount | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_role_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            return {"role": value}
        return value


class VaultRoleConfig(DynamicVaultRoleConfig):
    static: bool = False


class VaultRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    key: str = Field(min_length=1)
    mount: str | None = Field(default=None, min_length=1)
    version: int | None = Field(default=None, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _from_uri(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if not value.startswith("vault://"):
            raise ValueError(
                f"Invalid Vault reference {value!r}; "
                "expected vault://<path>#<key>"
            )
        path_and_query, sep, key = value.removeprefix("vault://").partition(
            "#"
        )
        if not sep or not key or "#" in key:
            raise ValueError(
                f"Invalid Vault reference {value!r}; "
                "expected vault://<path>#<key>"
            )
        path_raw, qsep, query_str = path_and_query.partition("?")
        if qsep and not query_str:
            raise ValueError(
                f"Invalid Vault reference {value!r}; empty query string"
            )
        params: dict[str, str] = {}
        for k, v in parse_qsl(query_str, keep_blank_values=True):
            if k in _RESERVED_QUERY_KEYS:
                raise ValueError(
                    f"Reserved query parameter {k!r} in {value!r}"
                )
            if k in params:
                raise ValueError(
                    f"Duplicate query parameter {k!r} in {value!r}"
                )
            params[k] = v
        return params | {"path": path_raw, "key": key}

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return _normalize_vault_path(value, "path")

    @field_validator("mount")
    @classmethod
    def _validate_mount(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_vault_path(value, "mount")


class BaseDatabaseCredentials(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1, repr=False)


class VaultLease(BaseModel):
    lease_id: str = Field(min_length=1)
    lease_duration: int = Field(ge=0)
    renewable: bool


class DatabaseCredentials(BaseDatabaseCredentials, VaultLease):
    lease_duration: int = Field(gt=0)

    @model_validator(mode="before")
    @classmethod
    def _unwrap_data(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and isinstance(
            value.get("data"), Mapping
        ):
            return {**value, **value["data"]}
        return value


class StaticDatabaseCredentials(BaseDatabaseCredentials):
    rotation_period: int = Field(ge=1)
    ttl: int = Field(ge=0)

    @model_validator(mode="before")
    @classmethod
    def _unwrap_data(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and isinstance(
            value.get("data"), Mapping
        ):
            return dict(value["data"])
        return value


def _build_vault_lease(
    config: DynamicVaultRoleConfig, **kwargs: Any
) -> CredentialProvider:
    from fastloom.vault.db import VaultDatabaseLease

    return VaultDatabaseLease(config, **kwargs)


register_credential_factory(DynamicVaultRoleConfig, _build_vault_lease)
