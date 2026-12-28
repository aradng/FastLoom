from __future__ import annotations

import asyncio
import logging
import threading
import time

from fastloom.credentials import Credentials
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
    VaultRoleConfig,
)

logger = logging.getLogger(__name__)


class VaultDatabaseLease:
    def __init__(
        self,
        config: VaultRoleConfig | str,
        *,
        pool_recycle: int | None = None,
    ) -> None:
        resolved = (
            VaultRoleConfig.model_validate(config)
            if isinstance(config, str)
            else config
        )
        if not VaultHandler.enabled:
            raise RuntimeError(
                f"Vault role {resolved.role!r} is configured but Vault is "
                "not enabled (set VAULT_ADDR)"
            )
        self.role = resolved.role
        self.static = resolved.static
        self.mount_point = resolved.mount
        self._pool_recycle = pool_recycle
        self._lock = threading.Lock()
        self._expires_at = 0.0
        self._rotate_at = 0.0
        self._auth_retry_after = 0.0
        self._prior_leases: list[tuple[str, float]] = []
        self._creds: DatabaseCredentials | StaticDatabaseCredentials
        if self.static:
            self._record_static(
                VaultHandler.get_static_database_credentials(
                    self.role, mount_point=self.mount_point
                )
            )
        else:
            self._record_dynamic(
                VaultHandler.get_database_credentials(
                    self.role, mount_point=self.mount_point
                )
            )

    def _record_dynamic(
        self, creds: DatabaseCredentials, *, keep_prior: bool = True
    ) -> None:
        now = time.monotonic()
        if hasattr(self, "_creds") and isinstance(
            self._creds, DatabaseCredentials
        ):
            if keep_prior and self._expires_at > now:
                self._prior_leases.append(
                    (self._creds.lease_id, self._expires_at)
                )
            self._prior_leases = [
                (lid, exp) for lid, exp in self._prior_leases if exp > now
            ]
        self._creds = creds
        ttl = float(creds.lease_duration)
        self._expires_at = now + ttl
        rotate_after = ttl * VaultHandler.settings.VAULT_DB_ROTATE_RATIO
        if self._pool_recycle is not None:
            if self._pool_recycle <= 0 or self._pool_recycle >= ttl:
                logger.warning(
                    "Vault role %s lease_duration (%ds) is incompatible with "
                    "pool_recycle (%ds); pooled connections may outlive the "
                    "dynamic role",
                    self.role,
                    creds.lease_duration,
                    self._pool_recycle,
                )
            else:
                rotate_after = min(rotate_after, ttl - self._pool_recycle)
        self._rotate_at = now + rotate_after

    def _record_static(self, creds: StaticDatabaseCredentials) -> None:
        now = time.monotonic()
        self._creds = creds
        ttl = float(creds.ttl)
        self._expires_at = now + ttl
        self._rotate_at = now + max(
            ttl - VaultHandler.settings.VAULT_DB_STATIC_REFRESH_MARGIN, 0.0
        )

    def get_cached_credentials(self) -> tuple[str, str] | None:
        with self._lock:
            if time.monotonic() < self._rotate_at:
                return self._creds.username, self._creds.password
            return None

    def get_credentials(self) -> tuple[str, str]:
        with self._lock:
            now = time.monotonic()
            if now < self._rotate_at:
                return self._creds.username, self._creds.password
            try:
                if self.static:
                    self._record_static(
                        VaultHandler.get_static_database_credentials(
                            self.role, mount_point=self.mount_point
                        )
                    )
                else:
                    self._record_dynamic(
                        VaultHandler.get_database_credentials(
                            self.role, mount_point=self.mount_point
                        )
                    )
            except Exception:
                failed_at = time.monotonic()
                if failed_at < self._expires_at:
                    self._rotate_at = min(
                        failed_at
                        + VaultHandler.settings.VAULT_DB_FAILURE_BACKOFF,
                        self._expires_at,
                    )
                    logger.warning(
                        "Vault credential refresh failed for role %s; "
                        "reusing active credentials until expiry",
                        self.role,
                        exc_info=True,
                    )
                else:
                    raise
            return self._creds.username, self._creds.password

    async def get_credentials_async(self) -> tuple[str, str]:
        cached = self.get_cached_credentials()
        if cached is not None:
            return cached
        return await asyncio.to_thread(self.get_credentials)

    def refresh_if_invalid(
        self, failed_username: str, failed_password: str
    ) -> tuple[str, str] | None:
        with self._lock:
            if (
                self._creds.username != failed_username
                or self._creds.password != failed_password
            ):
                return self._creds.username, self._creds.password
            now = time.monotonic()
            if now < self._auth_retry_after:
                return None
            self._auth_retry_after = (
                now + VaultHandler.settings.VAULT_DB_FAILURE_BACKOFF
            )
            try:
                if self.static:
                    self._record_static(
                        VaultHandler.get_static_database_credentials(
                            self.role, mount_point=self.mount_point
                        )
                    )
                else:
                    if isinstance(
                        self._creds, DatabaseCredentials
                    ) and VaultHandler.is_lease_valid(self._creds.lease_id):
                        return None
                    self._record_dynamic(
                        VaultHandler.get_database_credentials(
                            self.role, mount_point=self.mount_point
                        ),
                        keep_prior=False,
                    )
            except Exception:
                logger.warning(
                    "Vault credential verification/refresh failed for role %s",
                    self.role,
                    exc_info=True,
                )
                return None
            if (
                self._creds.username == failed_username
                and self._creds.password == failed_password
            ):
                return None
            return self._creds.username, self._creds.password

    async def on_auth_error(
        self, failed_username: str, failed_password: str
    ) -> Credentials | None:
        return await asyncio.to_thread(
            self.refresh_if_invalid, failed_username, failed_password
        )

    def revoke_sync(self) -> None:
        with self._lock:
            now = time.monotonic()
            lease_ids = [lid for lid, exp in self._prior_leases if exp > now]
            if (
                isinstance(self._creds, DatabaseCredentials)
                and self._expires_at > now
            ):
                lease_ids.append(self._creds.lease_id)
            self._prior_leases.clear()
            self._expires_at = 0.0
            self._rotate_at = 0.0
        for lease_id in lease_ids:
            try:
                VaultHandler.revoke_lease(lease_id)
            except Exception:
                logger.warning(
                    "Vault lease revocation failed for role %s",
                    self.role,
                    exc_info=True,
                )

    async def revoke(self) -> None:
        await asyncio.to_thread(self.revoke_sync)

    close_sync = revoke_sync
    close = revoke
