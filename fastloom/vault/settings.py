from typing import Annotated, Any, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    FilePath,
    HttpUrl,
    model_validator,
)

from fastloom.settings.utils import (
    EnvBackend,
    EnvDefault,
    pydantic_env_or_default,
)
from fastloom.types import Str


def _empty_to_none(value: Any) -> Any:
    if value == "":
        return None
    return value


type OptionalEnv[T] = Annotated[
    T | None,
    BeforeValidator(_empty_to_none),
    BeforeValidator(pydantic_env_or_default),
]


class VaultSettings(BaseModel):
    VAULT_ADDR: OptionalEnv[Str[HttpUrl]] = EnvDefault(None)
    VAULT_TOKEN: OptionalEnv[str] = EnvDefault(None)
    VAULT_TOKEN_FILE: OptionalEnv[FilePath] = EnvDefault(None)
    VAULT_ROLE_ID: OptionalEnv[str] = EnvDefault(None)
    VAULT_SECRET_ID: OptionalEnv[str] = EnvDefault(None)
    VAULT_APPROLE_MOUNT: str = Field(default="approle", min_length=1)
    VAULT_NAMESPACE: OptionalEnv[str] = EnvDefault(None)
    VAULT_KV_MOUNT: str = Field(default="secret", min_length=1)
    VAULT_SECRET_PATH: OptionalEnv[str] = EnvDefault(None)
    VAULT_DB_MOUNT: str = Field(default="database", min_length=1)
    VAULT_VERIFY: EnvBackend[bool | FilePath] = EnvDefault(True)

    @model_validator(mode="after")
    def _validate_approle(self) -> Self:
        if self.VAULT_SECRET_ID is not None and self.VAULT_ROLE_ID is None:
            raise ValueError(
                "VAULT_SECRET_ID requires VAULT_ROLE_ID to be set"
            )
        return self
