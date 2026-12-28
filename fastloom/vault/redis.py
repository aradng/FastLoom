from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastloom.extras import REDIS_INSTALLED
from fastloom.vault.db import VaultDatabaseLease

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
    from redis.credentials import CredentialProvider
    from redis.event import (
        AsyncAfterConnectionReleasedEvent,
        AsyncEventListenerInterface,
        EventDispatcher,
    )
    from redis.exceptions import AuthenticationError, ConnectionError

logger = logging.getLogger(__name__)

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

    class VaultRedisCredentialProvider(CredentialProvider):
        def __init__(self, lease: VaultDatabaseLease) -> None:
            self.lease = lease

        def get_credentials(self) -> tuple[str, str]:
            return self.lease.get_credentials()

        async def get_credentials_async(self) -> tuple[str, str]:
            return await self.lease.get_credentials_async()

    class _PinnedCredentialProvider(CredentialProvider):
        def __init__(self, creds: tuple[str, str]) -> None:
            self._creds = creds

        def get_credentials(self) -> tuple[str, str]:
            return self._creds

        async def get_credentials_async(self) -> tuple[str, str]:
            return self._creds

    class _VaultConnectionMixin(AsyncAbstractConnection):
        _vault_creds: tuple[str, str] | None = None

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
            if not isinstance(provider, VaultRedisCredentialProvider):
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
                    self._vault_creds = creds
                except AuthenticationError:
                    refreshed = await provider.lease.refresh_if_invalid_async(
                        *creds
                    )
                    if refreshed is None:
                        raise
                    self.credential_provider = _PinnedCredentialProvider(
                        refreshed
                    )
                    await self._base_connect_check_health(
                        check_health, retry_socket_connect
                    )
                    self._vault_creds = refreshed
            finally:
                self.credential_provider = provider

    class _VaultConnection(_VaultConnectionMixin, AsyncConnection):
        pass

    class _VaultSSLConnection(_VaultConnectionMixin, AsyncSSLConnection):
        pass

    async def _reauth_connection(
        conn: _VaultConnectionMixin, creds: tuple[str, str]
    ) -> None:
        await conn.send_command("AUTH", *creds, check_health=False)
        try:
            resp = await conn.read_response()
        except Exception:
            raise
        except BaseException:
            # NOTE: cannot await disconnect during CancelledError
            conn._force_disconnect()  # ty: ignore[missing-attribute]
            raise
        if resp not in (b"OK", "OK"):
            raise ConnectionError(
                "Unexpected reply to AUTH during Vault re-auth"
            )
        conn._vault_creds = creds

    class _VaultReAuthListener(AsyncEventListenerInterface):
        def __init__(self, lease: VaultDatabaseLease) -> None:
            self._lease = lease

        async def listen(self, event: object) -> None:
            if not isinstance(event, AsyncAfterConnectionReleasedEvent):
                return
            conn = event.connection
            if not isinstance(conn, _VaultConnectionMixin):
                return
            if not conn.is_connected or conn.should_reconnect():
                return
            try:
                current = await self._lease.get_credentials_async()
            except Exception:
                logger.warning(
                    "Vault Redis credential refresh failed for role %s",
                    self._lease.role,
                    exc_info=True,
                )
                return
            if conn._vault_creds == current:
                return
            try:
                await _reauth_connection(conn, current)
            except AuthenticationError:
                await self._lease.refresh_if_invalid_async(*current)
                conn.mark_for_reconnect()
            except Exception:
                logger.warning(
                    "Vault Redis re-authentication failed for role %s",
                    self._lease.role,
                    exc_info=True,
                )
                conn.mark_for_reconnect()

    def build_vault_redis_pool(
        url: str,
        lease: VaultDatabaseLease,
        *,
        decode_responses: bool = True,
        max_connections: int | None = None,
        health_check_interval: int = 0,
    ) -> AsyncConnectionPool:
        clean_url = strip_redis_url_credentials(url)
        conn_cls = (
            _VaultSSLConnection
            if urlsplit(clean_url).scheme.lower() == "rediss"
            else _VaultConnection
        )
        dispatcher = EventDispatcher()
        dispatcher.register_listeners(
            {AsyncAfterConnectionReleasedEvent: [_VaultReAuthListener(lease)]}
        )
        return AsyncConnectionPool.from_url(
            clean_url,
            decode_responses=decode_responses,
            max_connections=max_connections,
            health_check_interval=health_check_interval,
            credential_provider=VaultRedisCredentialProvider(lease),
            connection_class=conn_cls,
            event_dispatcher=dispatcher,
        )
