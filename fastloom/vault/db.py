from __future__ import annotations

import asyncio
import logging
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
    ) -> None:
        self.role = role
        self.static = static
        self.mount_point = mount_point
        self._creds: DatabaseCredentials | StaticDatabaseCredentials = (
            self._fetch()
        )
        self._initial_ttl = (
            self._creds.ttl
            if isinstance(self._creds, StaticDatabaseCredentials)
            else self._creds.lease_duration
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
            with suppress(Exception):
                await asyncio.to_thread(
                    VaultHandler.revoke_lease, self._creds.lease_id
                )

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self._next_sleep())
            try:
                await self._step()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Vault credential refresh failed for role %s", self.role
                )

    def _next_sleep(self) -> float:
        if isinstance(self._creds, StaticDatabaseCredentials):
            return max(min(self._creds.ttl + 2, 3600), 5)
        return max(int(self._creds.lease_duration * 0.7), 5)

    async def _step(self) -> None:
        if isinstance(self._creds, StaticDatabaseCredentials):
            self._creds = await asyncio.to_thread(self._fetch)
            return
        if self._creds.renewable:
            try:
                renewed = await asyncio.to_thread(
                    VaultHandler.renew_lease, self._creds.lease_id
                )
                duration = int(renewed.get("lease_duration", 0))
                if duration >= max(self._initial_ttl // 2, 10):
                    self._creds = self._creds.model_copy(
                        update={"lease_duration": duration}
                    )
                    return
            except Exception:
                logger.warning(
                    "Vault lease renewal failed for role %s; rotating",
                    self.role,
                    exc_info=True,
                )
        fresh = await asyncio.to_thread(self._fetch)
        self._creds = fresh
        if isinstance(fresh, DatabaseCredentials):
            self._initial_ttl = fresh.lease_duration
