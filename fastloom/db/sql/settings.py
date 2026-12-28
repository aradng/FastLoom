from typing import Self

from pydantic import BaseModel, Field, PostgresDsn, model_validator

from fastloom.types import Str


class PostgresSettings(BaseModel):
    POSTGRES_DSN: Str[PostgresDsn]
    POSTGRES_POOL_SIZE: int = Field(default=5, ge=1)
    POSTGRES_MAX_OVERFLOW: int = Field(default=10, ge=0)
    POSTGRES_POOL_TIMEOUT: int = Field(default=30, ge=1)
    POSTGRES_POOL_RECYCLE: int = Field(default=1800, ge=1)
    POSTGRES_POOL_PRE_PING: bool = True
    POSTGRES_VAULT_ROLE: str | None = Field(default=None, min_length=1)
    POSTGRES_VAULT_STATIC: bool = False

    @model_validator(mode="after")
    def _validate_vault_static(self) -> Self:
        if self.POSTGRES_VAULT_STATIC and self.POSTGRES_VAULT_ROLE is None:
            raise ValueError(
                "POSTGRES_VAULT_STATIC requires POSTGRES_VAULT_ROLE to be set"
            )
        return self
