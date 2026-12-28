from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal, TypedDict, overload
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastloom.extras import REDIS_INSTALLED
from fastloom.vault.db import VaultDatabaseLease

if TYPE_CHECKING or REDIS_INSTALLED:
    from redis.asyncio.connection import (
        AbstractConnection as AsyncAbstractConnection,
    )
    from redis.asyncio.connection import (
        Connection as AsyncConnection,
    )
    from redis.asyncio.connection import (
        SSLConnection as AsyncSSLConnection,
    )
    from redis.asyncio.connection import (
        UnixDomainSocketConnection as AsyncUnixConnection,
    )
    from redis.connection import (
        AbstractConnection as SyncAbstractConnection,
    )
    from redis.connection import (
        Connection as SyncConnection,
    )
    from redis.connection import (
        SSLConnection as SyncSSLConnection,
    )
    from redis.connection import (
        UnixDomainSocketConnection as SyncUnixConnection,
    )
    from redis.credentials import CredentialProvider
    from redis.event import (
        AfterConnectionReleasedEvent,
        AsyncAfterConnectionReleasedEvent,
        AsyncEventListenerInterface,
        EventDispatcher,
        EventListenerInterface,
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
    if not netloc and url.lower().startswith(f"{parsed.scheme}://"):
        tail = urlunsplit(("", "", parsed.path, query, parsed.fragment))
        return f"{parsed.scheme}://{tail}"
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

    class _VaultAsyncConnectionMixin(AsyncAbstractConnection):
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

    class _VaultSyncConnectionMixin(SyncAbstractConnection):
        _vault_creds: tuple[str, str] | None = None

        def _base_connect_check_health(
            self, check_health: bool, retry_socket_connect: bool
        ) -> None:
            # NOTE: types-redis omits redis-py 8's connect_check_health
            super().connect_check_health(  # ty: ignore[missing-attribute]
                check_health=check_health,
                retry_socket_connect=retry_socket_connect,
            )

        def connect_check_health(
            self, check_health: bool = True, retry_socket_connect: bool = True
        ) -> None:
            if self.is_connected:  # ty: ignore[missing-attribute]
                return
            provider = self.credential_provider
            if not isinstance(provider, VaultRedisCredentialProvider):
                self._base_connect_check_health(
                    check_health, retry_socket_connect
                )
                return
            creds = provider.get_credentials()
            self.credential_provider = _PinnedCredentialProvider(creds)
            try:
                try:
                    self._base_connect_check_health(
                        check_health, retry_socket_connect
                    )
                    self._vault_creds = creds
                except AuthenticationError:
                    refreshed = provider.lease.refresh_if_invalid(*creds)
                    if refreshed is None:
                        raise
                    self.credential_provider = _PinnedCredentialProvider(
                        refreshed
                    )
                    self._base_connect_check_health(
                        check_health, retry_socket_connect
                    )
                    self._vault_creds = refreshed
            finally:
                self.credential_provider = provider

    class _VaultAsyncConnection(_VaultAsyncConnectionMixin, AsyncConnection):
        pass

    class _VaultAsyncSSLConnection(
        _VaultAsyncConnectionMixin, AsyncSSLConnection
    ):
        pass

    class _VaultAsyncUnixConnection(
        _VaultAsyncConnectionMixin, AsyncUnixConnection
    ):
        pass

    class _VaultSyncConnection(_VaultSyncConnectionMixin, SyncConnection):
        pass

    class _VaultSyncSSLConnection(
        _VaultSyncConnectionMixin, SyncSSLConnection
    ):
        pass

    class _VaultSyncUnixConnection(
        _VaultSyncConnectionMixin, SyncUnixConnection
    ):
        pass

    class VaultAsyncRedisKwargs(TypedDict):
        credential_provider: VaultRedisCredentialProvider
        connection_class: type[_VaultAsyncConnectionMixin]
        event_dispatcher: EventDispatcher

    class VaultSyncRedisKwargs(TypedDict):
        credential_provider: VaultRedisCredentialProvider
        connection_class: type[_VaultSyncConnectionMixin]
        event_dispatcher: EventDispatcher

    async def _reauth_async_connection(
        conn: _VaultAsyncConnectionMixin, creds: tuple[str, str]
    ) -> None:
        await conn.send_command("AUTH", *creds, check_health=False)
        try:
            resp = await conn.read_response()
        except Exception:
            raise
        except BaseException:
            # NOTE: cannot await disconnect inside CancelledError cleanup
            conn._force_disconnect()  # ty: ignore[missing-attribute]
            raise
        if resp not in (b"OK", "OK"):
            raise ConnectionError(
                "Unexpected reply to AUTH during Vault re-authentication"
            )
        conn._vault_creds = creds

    def _reauth_sync_connection(
        conn: _VaultSyncConnectionMixin, creds: tuple[str, str]
    ) -> None:
        conn.send_command("AUTH", *creds, check_health=False)
        try:
            resp = conn.read_response()
        except Exception:
            raise
        except BaseException:
            conn.disconnect()
            raise
        if resp not in (b"OK", "OK"):
            raise ConnectionError(
                "Unexpected reply to AUTH during Vault re-authentication"
            )
        conn._vault_creds = creds

    class _VaultAsyncReAuthListener(AsyncEventListenerInterface):
        def __init__(self, lease: VaultDatabaseLease) -> None:
            self._lease = lease

        async def listen(self, event: object) -> None:
            if not isinstance(event, AsyncAfterConnectionReleasedEvent):
                return
            conn = event.connection
            if not isinstance(conn, _VaultAsyncConnectionMixin):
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
                await _reauth_async_connection(conn, current)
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

    class _VaultSyncReAuthListener(EventListenerInterface):
        def __init__(self, lease: VaultDatabaseLease) -> None:
            self._lease = lease

        def listen(self, event: object) -> None:
            if not isinstance(event, AfterConnectionReleasedEvent):
                return
            conn = event.connection
            if not isinstance(conn, _VaultSyncConnectionMixin):
                return
            if not conn.is_connected or conn.should_reconnect():
                return
            try:
                current = self._lease.get_credentials()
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
                _reauth_sync_connection(conn, current)
            except AuthenticationError:
                self._lease.refresh_if_invalid(*current)
                conn.mark_for_reconnect()
            except Exception:
                logger.warning(
                    "Vault Redis re-authentication failed for role %s",
                    self._lease.role,
                    exc_info=True,
                )
                conn.mark_for_reconnect()

    _ASYNC_CONNECTION_CLASSES: dict[str, type[_VaultAsyncConnectionMixin]] = {
        "rediss": _VaultAsyncSSLConnection,
        "unix": _VaultAsyncUnixConnection,
    }
    _SYNC_CONNECTION_CLASSES: dict[str, type[_VaultSyncConnectionMixin]] = {
        "rediss": _VaultSyncSSLConnection,
        "unix": _VaultSyncUnixConnection,
    }

    @overload
    def build_vault_redis_kwargs(
        url: str, lease: VaultDatabaseLease, *, async_: Literal[True]
    ) -> tuple[str, VaultAsyncRedisKwargs]: ...

    @overload
    def build_vault_redis_kwargs(
        url: str, lease: VaultDatabaseLease, *, async_: Literal[False]
    ) -> tuple[str, VaultSyncRedisKwargs]: ...

    def build_vault_redis_kwargs(
        url: str, lease: VaultDatabaseLease, *, async_: bool
    ) -> tuple[str, VaultAsyncRedisKwargs | VaultSyncRedisKwargs]:
        clean_url = strip_redis_url_credentials(url)
        scheme = urlsplit(clean_url).scheme.lower()
        dispatcher = EventDispatcher()
        if async_:
            dispatcher.register_listeners(
                {
                    AsyncAfterConnectionReleasedEvent: [
                        _VaultAsyncReAuthListener(lease)
                    ]
                }
            )
            return clean_url, VaultAsyncRedisKwargs(
                credential_provider=VaultRedisCredentialProvider(lease),
                connection_class=_ASYNC_CONNECTION_CLASSES.get(
                    scheme, _VaultAsyncConnection
                ),
                event_dispatcher=dispatcher,
            )
        dispatcher.register_listeners(
            {AfterConnectionReleasedEvent: [_VaultSyncReAuthListener(lease)]}
        )
        return clean_url, VaultSyncRedisKwargs(
            credential_provider=VaultRedisCredentialProvider(lease),
            connection_class=_SYNC_CONNECTION_CLASSES.get(
                scheme, _VaultSyncConnection
            ),
            event_dispatcher=dispatcher,
        )
