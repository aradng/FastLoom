from pydantic import BaseModel, Field, PostgresDsn

from fastloom.types import Str
from fastloom.vault.schemas import VaultRoleConfig


class PostgresSettings(BaseModel):
    POSTGRES_DSN: Str[PostgresDsn]
    POSTGRES_POOL_SIZE: int = Field(default=5, ge=1)
    POSTGRES_MAX_OVERFLOW: int = Field(default=10, ge=0)
    POSTGRES_POOL_TIMEOUT: int = Field(default=30, ge=1)
    POSTGRES_POOL_RECYCLE: int = Field(default=1800, ge=1)
    POSTGRES_POOL_PRE_PING: bool = True
    POSTGRES_VAULT: VaultRoleConfig | None = None
