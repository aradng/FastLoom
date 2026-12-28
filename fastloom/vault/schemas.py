from typing import Annotated, Self

from pydantic import AnyUrl, BaseModel, Field, TypeAdapter, UrlConstraints

VaultDsn = Annotated[
    AnyUrl, UrlConstraints(allowed_schemes=["vault"], host_required=True)
]
_VAULT_DSN_ADAPTER = TypeAdapter(VaultDsn)


class VaultRef(BaseModel):
    path: str
    key: str
    mount: str | None = None
    version: int | None = Field(default=None, ge=1)

    @classmethod
    def parse(cls, raw: str) -> Self:
        url = _VAULT_DSN_ADAPTER.validate_python(raw)
        if not url.fragment:
            raise ValueError(
                f"Invalid Vault reference {raw!r}; "
                "expected vault://<path>#<key>"
            )
        params = dict(url.query_params())
        return cls.model_validate(
            {
                "path": f"{url.host}{url.path or ''}".strip("/"),
                "key": url.fragment,
                "mount": params.get("mount"),
                "version": params.get("version"),
            }
        )


class DatabaseCredentials(BaseModel):
    username: str
    password: str
    lease_id: str
    lease_duration: int
    renewable: bool


class StaticDatabaseCredentials(BaseModel):
    username: str
    password: str
    rotation_period: int
    ttl: int
