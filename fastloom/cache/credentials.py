from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastloom.credentials import CredentialProvider
from fastloom.extras import REDIS_INSTALLED

if TYPE_CHECKING or REDIS_INSTALLED:
    from redis.asyncio import ConnectionPool as AsyncConnectionPool
    from redis.asyncio.connection import (
        AbstractConnection as AsyncAbstractConnection,
    )
    from redis.asyncio.connection import (
        Connection as AsyncConnection,
    )
    from redis.asyncio.connection import (
        SSLConnection as AsyncSSLConnection,
    )
    from redis.credentials import (
        CredentialProvider as RedisBaseCredentialProvider,
    )
    from redis.exceptions import AuthenticationError

_CREDENTIAL_QUERY_KEYS = frozenset({"username", "password"})


def strip_redis_url_credentials(url: str) -> str:
    parsed = urlsplit(url)
    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    has_query_creds = any(k in _CREDENTIAL_QUERY_KEYS for k, _ in query_items)
    if (
        parsed.username is None
        and parsed.password is None
        and not has_query_creds
    ):
        return url

    hostname = parsed.hostname or ""
    if ":" in hostname:
        hostname = f"[{hostname}]"
    netloc = (
        f"{hostname}:{parsed.port}" if parsed.port is not None else hostname
    )
    query = (
        urlencode(
            [(k, v) for k, v in query_items if k not in _CREDENTIAL_QUERY_KEYS]
        )
        if has_query_creds
        else parsed.query
    )
    return urlunsplit(
        (parsed.scheme, netloc, parsed.path, query, parsed.fragment)
    )


if TYPE_CHECKING or REDIS_INSTALLED:

    class RedisCredentialProvider(RedisBaseCredentialProvider):
        def __init__(self, provider: CredentialProvider) -> None:
            self.provider = provider

        def get_credentials(self) -> tuple[str, str]:
            return self.provider.get_credentials()

        async def get_credentials_async(self) -> tuple[str, str]:
            return await self.provider.get_credentials_async()

    class _PinnedCredentialProvider(RedisBaseCredentialProvider):
        def __init__(self, creds: tuple[str, str]) -> None:
            self._creds = creds

        def get_credentials(self) -> tuple[str, str]:
            return self._creds

        async def get_credentials_async(self) -> tuple[str, str]:
            return self._creds

    class _CredentialConnectionMixin(AsyncAbstractConnection):
        async def _base_connect_check_health(
            self, check_health: bool, retry_socket_connect: bool
        ) -> None:
            # NOTE: types-redis omits redis-py 8's connect_check_health
            await super().connect_check_health(  # ty: ignore[missing-attribute]
                check_health=check_health,
                retry_socket_connect=retry_socket_connect,
            )

        async def connect_check_health(
            self, check_health: bool = True, retry_socket_connect: bool = True
        ) -> None:
            if self.is_connected:
                return
            provider = self.credential_provider
            if not isinstance(provider, RedisCredentialProvider):
                await self._base_connect_check_health(
                    check_health, retry_socket_connect
                )
                return
            creds = await provider.get_credentials_async()
            self.credential_provider = _PinnedCredentialProvider(creds)
            try:
                try:
                    await self._base_connect_check_health(
                        check_health, retry_socket_connect
                    )
                except AuthenticationError:
                    refreshed = await provider.provider.on_auth_error(*creds)
                    if refreshed is None:
                        raise
                    self.credential_provider = _PinnedCredentialProvider(
                        refreshed
                    )
                    await self._base_connect_check_health(
                        check_health, retry_socket_connect
                    )
            finally:
                self.credential_provider = provider

    class _CredentialConnection(_CredentialConnectionMixin, AsyncConnection):
        pass

    class _CredentialSSLConnection(
        _CredentialConnectionMixin, AsyncSSLConnection
    ):
        pass

    def build_credential_redis_pool(
        url: str,
        provider: CredentialProvider,
        *,
        decode_responses: bool = True,
        max_connections: int | None = None,
        health_check_interval: int = 0,
    ) -> AsyncConnectionPool:
        clean_url = strip_redis_url_credentials(url)
        conn_cls = (
            _CredentialSSLConnection
            if urlsplit(clean_url).scheme.lower() == "rediss"
            else _CredentialConnection
        )
        return AsyncConnectionPool.from_url(
            clean_url,
            decode_responses=decode_responses,
            max_connections=max_connections,
            health_check_interval=health_check_interval,
            credential_provider=RedisCredentialProvider(provider),
            connection_class=conn_cls,
        )
