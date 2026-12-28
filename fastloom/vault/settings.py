from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, Field, HttpUrl, ValidationInfo

from fastloom.settings.utils import EnvBackend, EnvDefault
from fastloom.types import Str

_UNSET: Any = object()


class VaultSettings(BaseModel):
    VAULT_ADDR: EnvBackend[Str[HttpUrl] | None] = EnvDefault(None)
    VAULT_TOKEN: EnvBackend[str | None] = EnvDefault(None)
    VAULT_TOKEN_FILE: EnvBackend[Path | None] = EnvDefault(None)
    VAULT_ROLE_ID: EnvBackend[str | None] = EnvDefault(None)
    VAULT_SECRET_ID: EnvBackend[str | None] = EnvDefault(None)
    VAULT_APPROLE_MOUNT: str = "approle"
    VAULT_NAMESPACE: EnvBackend[str | None] = EnvDefault(None)
    VAULT_KV_MOUNT: str = "secret"
    VAULT_SECRET_PATH: EnvBackend[str | None] = EnvDefault(None)
    VAULT_DB_MOUNT: str = "database"
    VAULT_VERIFY: bool = True


def VaultSecret(
    path: str | None = None,
    *,
    key: str | None = None,
    mount_point: str | None = None,
    version: int | None = None,
) -> BeforeValidator:
    def _validate(v: Any, info: ValidationInfo) -> Any:
        from fastloom.vault.lifehooks import VaultHandler

        field_name = info.field_name
        secret_key = key if key is not None else field_name
        if VaultHandler.enabled and secret_key is not None:
            secret_path = (
                path
                if path is not None
                else VaultHandler.settings.VAULT_SECRET_PATH
            )
            if secret_path is not None:
                data = VaultHandler.read_secret_cached(
                    secret_path, mount_point=mount_point, version=version
                )
                if secret_key in data:
                    return data[secret_key]
        if v is _UNSET:
            raise ValueError(f"{field_name} must be set in Vault or config")
        return v

    return BeforeValidator(_validate)


type VaultBackend[T] = Annotated[T, VaultSecret()]


def VaultDefault[T](default: T = _UNSET) -> Any:
    return Field(default=default, validate_default=True)
