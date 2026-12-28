from typing import Any
from urllib.parse import parse_qsl

from pydantic import BaseModel, ConfigDict, Field, model_validator


class VaultRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    key: str = Field(min_length=1)
    mount: str | None = Field(default=None, min_length=1)
    version: int | None = Field(default=None, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _from_uri(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if not value.startswith("vault://"):
            raise ValueError(
                f"Invalid Vault reference {value!r}; "
                "expected vault://<path>#<key>"
            )
        rest = value.removeprefix("vault://")
        path_and_query, sep, key = rest.partition("#")
        if not sep or not key or "#" in key:
            raise ValueError(
                f"Invalid Vault reference {value!r}; "
                "expected vault://<path>#<key>"
            )
        path_raw, qsep, query_str = path_and_query.partition("?")
        if "@" in path_raw or ":" in path_raw:
            raise ValueError(
                f"Invalid Vault reference {value!r}; "
                "authority components are not allowed"
            )
        path = path_raw.strip("/")
        if not path or any(segment == "" for segment in path.split("/")):
            raise ValueError(
                f"Invalid Vault reference {value!r}; "
                "expected non-empty path segments"
            )
        params: dict[str, str] = {}
        if qsep:
            for k, v in parse_qsl(query_str, keep_blank_values=True):
                if k in params:
                    raise ValueError(
                        f"Duplicate query parameter {k!r} in {value!r}"
                    )
                params[k] = v
        return params | {"path": path, "key": key}


class BaseDatabaseCredentials(BaseModel):
    username: str
    password: str


class VaultLease(BaseModel):
    lease_id: str
    lease_duration: int = Field(ge=0)
    renewable: bool


class DatabaseCredentials(BaseDatabaseCredentials, VaultLease):
    def next_sleep(self) -> float:
        return max(int(self.lease_duration * 0.7), 5)


class StaticDatabaseCredentials(BaseDatabaseCredentials):
    rotation_period: int = Field(ge=0)
    ttl: int = Field(ge=0)

    def next_sleep(self) -> float:
        return max(min(self.ttl + 2, 3600), 5)
