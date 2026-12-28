from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
)

logger = logging.getLogger(__name__)


class VaultDatabaseLease:
    def __init__(
        self,
        role: str,
        *,
        static: bool = False,
        mount_point: str | None = None,
        on_rotate: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.role = role
        self.static = static
        self.mount_point = mount_point
        self._on_rotate = on_rotate
        self._creds: DatabaseCredentials | StaticDatabaseCredentials = (
            self._fetch()
        )
        self._initial_ttl = (
            self._creds.lease_duration
            if isinstance(self._creds, DatabaseCredentials)
            else 0
        )
        self._expires_at = time.monotonic() + (
            self._creds.lease_duration
            if isinstance(self._creds, DatabaseCredentials)
            else self._creds.ttl
        )
        self._task: asyncio.Task[None] | None = None

    @property
    def username(self) -> str:
        return self._creds.username

    @property
    def password(self) -> str:
        return self._creds.password

    def _fetch(self) -> DatabaseCredentials | StaticDatabaseCredentials:
        if self.static:
            return VaultHandler.get_static_database_credentials(
                self.role, mount_point=self.mount_point
            )
        return VaultHandler.get_database_credentials(
            self.role, mount_point=self.mount_point
        )

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._refresh_loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def revoke(self) -> None:
        if isinstance(self._creds, DatabaseCredentials):
            try:
                await asyncio.to_thread(
                    VaultHandler.revoke_lease, self._creds.lease_id
                )
            except Exception:
                logger.warning(
                    "Vault lease revocation failed for role %s",
                    self.role,
                    exc_info=True,
                )

    def _retry_sleep(self, failures: int) -> float:
        backoff = min(5.0 * (2 ** (failures - 1)), 60.0)
        remaining = self._expires_at - time.monotonic() - 2.0
        return max(min(backoff, remaining), 1.0)

    async def _refresh_loop(self) -> None:
        failures = 0
        while True:
            delay = (
                self._creds.next_sleep()
                if failures == 0
                else self._retry_sleep(failures)
            )
            await asyncio.sleep(delay)
            try:
                await self._step()
                failures = 0
            except Exception:
                failures += 1
                logger.exception(
                    "Vault credential refresh failed for role %s (attempt %d)",
                    self.role,
                    failures,
                )

    async def _notify_rotated(self) -> None:
        if self._on_rotate is not None:
            await self._on_rotate()

    async def _step(self) -> None:
        if isinstance(self._creds, StaticDatabaseCredentials):
            previous = (self._creds.username, self._creds.password)
            fresh_static = await asyncio.to_thread(
                VaultHandler.get_static_database_credentials,
                self.role,
                mount_point=self.mount_point,
            )
            self._creds = fresh_static
            self._expires_at = time.monotonic() + fresh_static.ttl
            if (fresh_static.username, fresh_static.password) != previous:
                await self._notify_rotated()
            return

        if self._creds.renewable:
            try:
                renewed = await asyncio.to_thread(
                    VaultHandler.renew_lease, self._creds.lease_id
                )
                if renewed.lease_duration >= max(self._initial_ttl // 2, 10):
                    self._creds = self._creds.model_copy(
                        update={
                            "lease_duration": renewed.lease_duration,
                            "renewable": renewed.renewable,
                        }
                    )
                    self._expires_at = (
                        time.monotonic() + renewed.lease_duration
                    )
                    return
            except Exception:
                logger.warning(
                    "Vault lease renewal failed for role %s; rotating",
                    self.role,
                    exc_info=True,
                )

        fresh = await asyncio.to_thread(
            VaultHandler.get_database_credentials,
            self.role,
            mount_point=self.mount_point,
        )
        self._creds = fresh
        self._initial_ttl = fresh.lease_duration
        self._expires_at = time.monotonic() + fresh.lease_duration
        await self._notify_rotated()
