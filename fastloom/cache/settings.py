from pydantic import BaseModel, Field, RedisDsn

from fastloom.types import Str
from fastloom.vault.schemas import VaultRoleConfig


class RedisSettings(BaseModel):
    REDIS_URL: Str[RedisDsn] = Field(
        "redis://localhost:6379/0", validate_default=True
    )
    REDIS_MAX_CONNECTIONS: int = Field(default=2000, ge=1)
    REDIS_HEALTH_CHECK_INTERVAL: int = Field(default=30, ge=0)
    REDIS_VAULT: VaultRoleConfig | None = None
