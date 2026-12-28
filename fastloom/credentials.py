from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

type Credentials = tuple[str, str]
type CredentialFactory = Callable[..., CredentialProvider]


@runtime_checkable
class CredentialProvider(Protocol):
    def get_credentials(self) -> Credentials: ...

    async def get_credentials_async(self) -> Credentials: ...

    async def on_auth_error(
        self, failed_username: str, failed_password: str
    ) -> Credentials | None: ...

    def close_sync(self) -> None: ...

    async def close(self) -> None: ...


_FACTORIES: dict[type[Any], CredentialFactory] = {}


def register_credential_factory(
    config_type: type[Any],
    factory: CredentialFactory,
) -> None:
    _FACTORIES[config_type] = factory


def resolve_credentials(
    source: Any,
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
