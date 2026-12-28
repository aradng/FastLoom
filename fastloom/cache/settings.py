from typing import Self

from pydantic import (
    BaseModel,
    Field,
    RedisDsn,
    model_validator,
)

from fastloom.types import Str
from fastloom.vault.schemas import VaultMount, VaultRole


class RedisSettings(BaseModel):
    REDIS_URL: Str[RedisDsn] = Field(
        "redis://localhost:6379/0", validate_default=True
    )
    REDIS_MAX_CONNECTIONS: int = Field(default=2000, ge=1)
    REDIS_HEALTH_CHECK_INTERVAL: int = Field(default=30, ge=0)
    REDIS_VAULT_ROLE: VaultRole | None = None
    REDIS_VAULT_STATIC: bool = False
    REDIS_VAULT_MOUNT: VaultMount | None = None

    @model_validator(mode="after")
    def _validate_vault_settings(self) -> Self:
        if self.REDIS_VAULT_ROLE is None:
            if self.REDIS_VAULT_STATIC:
                raise ValueError(
                    "REDIS_VAULT_STATIC requires REDIS_VAULT_ROLE to be set"
                )
            if self.REDIS_VAULT_MOUNT is not None:
                raise ValueError(
                    "REDIS_VAULT_MOUNT requires REDIS_VAULT_ROLE to be set"
                )
        return self
