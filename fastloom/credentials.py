from __future__ import annotations

from typing import Any, Protocol, overload, runtime_checkable

from pydantic import BaseModel

type Credentials = tuple[str, str]


@runtime_checkable
class CredentialProvider(Protocol):
    def get_credentials(self) -> Credentials: ...

    async def get_credentials_async(self) -> Credentials: ...

    async def on_auth_error(
        self, failed_username: str, failed_password: str
    ) -> Credentials | None: ...

    def close_sync(self) -> None: ...

    async def close(self) -> None: ...


class CredentialFactory[ConfigT](Protocol):
    def __call__(
        self, config: ConfigT, /, **kwargs: Any
    ) -> CredentialProvider: ...


_FACTORIES: dict[type[Any], CredentialFactory[Any]] = {}


def register_credential_factory[ConfigT](
    config_type: type[ConfigT],
    factory: CredentialFactory[ConfigT],
) -> None:
    _FACTORIES[config_type] = factory


@overload
def resolve_credentials(source: None, **kwargs: Any) -> None: ...


@overload
def resolve_credentials(
    source: CredentialProvider | BaseModel, **kwargs: Any
) -> CredentialProvider: ...


def resolve_credentials(
    source: CredentialProvider | BaseModel | None,
    **kwargs: Any,
) -> CredentialProvider | None:
    if source is None:
        return None
    if isinstance(source, CredentialProvider):
        return source
    for cls in type(source).__mro__:
        factory = _FACTORIES.get(cls)
        if factory is not None:
            return factory(source, **kwargs)
    raise TypeError(
        f"No credential provider registered for {type(source).__name__}"
    )
