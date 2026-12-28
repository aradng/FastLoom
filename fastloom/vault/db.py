from __future__ import annotations

import asyncio
import logging
import threading
import time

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
        pool_recycle: int = 1800,
    ) -> None:
        self.role = role
        self.static = static
        self.mount_point = mount_point
        self._pool_recycle = pool_recycle
        self._lock = threading.Lock()
        self._expires_at = 0.0
        self._rotate_at = 0.0
        self._creds: DatabaseCredentials | StaticDatabaseCredentials = (
            self._fetch()
        )
        if isinstance(self._creds, DatabaseCredentials):
            self._record_dynamic(self._creds)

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

    def _record_dynamic(self, creds: DatabaseCredentials) -> None:
        now = time.monotonic()
        ttl = float(creds.lease_duration)
        self._expires_at = now + ttl
        margin = min(60.0, ttl * 0.1)
        min_overlap = self._pool_recycle + margin
        if min_overlap > ttl * 0.75:
            logger.warning(
                "Vault role %s lease_duration (%ds) is too short for "
                "POSTGRES_POOL_RECYCLE (%ds); pooled connections may outlive "
                "the dynamic role",
                self.role,
                creds.lease_duration,
                self._pool_recycle,
            )
            rotate_after = ttl * 0.25
        else:
            overlap = max(ttl * 0.5, min_overlap)
            rotate_after = ttl - overlap
        self._rotate_at = now + rotate_after

    def get_credentials(self) -> tuple[str, str]:
        if self.static:
            creds = VaultHandler.get_static_database_credentials(
                self.role, mount_point=self.mount_point
            )
            self._creds = creds
            return creds.username, creds.password

        with self._lock:
            now = time.monotonic()
            if now >= self._rotate_at:
                try:
                    fresh = VaultHandler.get_database_credentials(
                        self.role, mount_point=self.mount_point
                    )
                except Exception:
                    if now < self._expires_at:
                        logger.warning(
                            "Vault credential rotation failed for role %s; "
                            "reusing active lease until expiry",
                            self.role,
                            exc_info=True,
                        )
                    else:
                        raise
                else:
                    self._creds = fresh
                    self._record_dynamic(fresh)
            return self._creds.username, self._creds.password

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
