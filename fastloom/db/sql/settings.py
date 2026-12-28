from pydantic import BaseModel, ClickHouseDsn, Field, PostgresDsn

from fastloom.types import Str


class PostgresSettings(BaseModel):
    POSTGRES_DSN: Str[PostgresDsn]
    POSTGRES_POOL_SIZE: int = Field(default=5, ge=1)
    POSTGRES_MAX_OVERFLOW: int = Field(default=10, ge=0)
    POSTGRES_POOL_TIMEOUT: int = Field(default=30, ge=1)
    POSTGRES_POOL_RECYCLE: int = Field(default=1800, ge=1)
    POSTGRES_POOL_PRE_PING: bool = True


class ClickHouseSettings(BaseModel):
    CLICKHOUSE_DSN: Str[ClickHouseDsn]
    CLICKHOUSE_POOL_SIZE: int = Field(default=5, ge=1)
    CLICKHOUSE_MAX_OVERFLOW: int = Field(default=10, ge=0)
    CLICKHOUSE_POOL_TIMEOUT: int = Field(default=30, ge=1)
    CLICKHOUSE_POOL_RECYCLE: int = Field(default=1800, ge=1)
    CLICKHOUSE_POOL_PRE_PING: bool = True
