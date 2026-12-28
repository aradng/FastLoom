from typing import Annotated, Any, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    FilePath,
    HttpUrl,
    model_validator,
)

from fastloom.settings.utils import EnvBackend, EnvDefault, OptionalEnv
from fastloom.types import Str
from fastloom.vault.schemas import VaultMount


def _empty_to_true(value: Any) -> Any:
    if value == "":
        return True
    return value


def _strip_non_blank(value: str) -> str:
    stripped = value.strip()
    if stripped == "":
        raise ValueError("Vault token must not be blank")
    return stripped


class VaultSettings(BaseModel):
    VAULT_ADDR: OptionalEnv[Str[HttpUrl]] = EnvDefault(None)
    VAULT_TOKEN: OptionalEnv[
        Annotated[str, AfterValidator(_strip_non_blank)]
    ] = EnvDefault(None, repr=False)
    VAULT_TOKEN_FILE: OptionalEnv[FilePath] = EnvDefault(None)
    VAULT_ROLE_ID: OptionalEnv[str] = EnvDefault(None)
    VAULT_SECRET_ID: OptionalEnv[str] = EnvDefault(None, repr=False)
    VAULT_APPROLE_MOUNT: str = Field(default="approle", min_length=1)
    VAULT_NAMESPACE: OptionalEnv[str] = EnvDefault(None)
    VAULT_KV_MOUNT: str = Field(default="secret", min_length=1)
    VAULT_SECRET_PATH: OptionalEnv[str] = EnvDefault(None)
    VAULT_DB_MOUNT: str = Field(default="database", min_length=1)
    VAULT_RABBIT_MOUNT: VaultMount = "rabbitmq"
    VAULT_DB_ROTATE_RATIO: float = Field(default=0.5, gt=0, lt=1)
    VAULT_DB_FAILURE_BACKOFF: float = Field(default=30.0, gt=0)
    VAULT_DB_STATIC_REFRESH_MARGIN: float = Field(default=5.0, ge=0)
    VAULT_VERIFY: EnvBackend[
        Annotated[bool | FilePath, BeforeValidator(_empty_to_true)]
    ] = EnvDefault(True)
    VAULT_TIMEOUT: float = Field(default=5.0, gt=0)

    @model_validator(mode="after")
    def _validate_auth(self) -> Self:
        if self.VAULT_SECRET_ID is not None and self.VAULT_ROLE_ID is None:
            raise ValueError(
                "VAULT_SECRET_ID requires VAULT_ROLE_ID to be set"
            )
        configured = [
            name
            for name, val in (
                ("VAULT_TOKEN", self.VAULT_TOKEN),
                ("VAULT_TOKEN_FILE", self.VAULT_TOKEN_FILE),
                ("VAULT_ROLE_ID", self.VAULT_ROLE_ID),
            )
            if val is not None
        ]
        if len(configured) > 1:
            raise ValueError(
                "Conflicting Vault auth settings: "
                f"{', '.join(configured)} cannot be set together"
            )
        return self
