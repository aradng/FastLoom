from pydantic import BaseModel, Field, PostgresDsn

from fastloom.types import Str


class PostgresSettings(BaseModel):
    POSTGRES_DSN: Str[PostgresDsn]
    POOL_SIZE: int = Field(default=5, ge=1)
    MAX_OVERFLOW: int = Field(default=10, ge=0)
    POOL_TIMEOUT: int = Field(default=30, ge=1)
    POOL_RECYCLE: int = Field(default=1800, ge=1)
    POOL_PRE_PING: bool = True
