from typing import Self

from pydantic import BaseModel, Field, PostgresDsn, model_validator

from fastloom.types import Str
from fastloom.vault.schemas import VaultMount, VaultRole


class PostgresSettings(BaseModel):
    POSTGRES_DSN: Str[PostgresDsn]
    POSTGRES_POOL_SIZE: int = Field(default=5, ge=1)
    POSTGRES_MAX_OVERFLOW: int = Field(default=10, ge=0)
    POSTGRES_POOL_TIMEOUT: int = Field(default=30, ge=1)
    POSTGRES_POOL_RECYCLE: int = Field(default=1800, ge=1)
    POSTGRES_POOL_PRE_PING: bool = True
    POSTGRES_VAULT_ROLE: VaultRole | None = None
    POSTGRES_VAULT_STATIC: bool = False
    POSTGRES_VAULT_MOUNT: VaultMount | None = None

    @model_validator(mode="after")
    def _validate_vault_settings(self) -> Self:
        if self.POSTGRES_VAULT_ROLE is None:
            if self.POSTGRES_VAULT_STATIC:
                raise ValueError(
                    "POSTGRES_VAULT_STATIC requires POSTGRES_VAULT_ROLE "
                    "to be set"
                )
            if self.POSTGRES_VAULT_MOUNT is not None:
                raise ValueError(
                    "POSTGRES_VAULT_MOUNT requires POSTGRES_VAULT_ROLE "
                    "to be set"
                )
        return self
