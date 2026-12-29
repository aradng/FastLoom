from __future__ import annotations

import asyncio
import logging
import threading
import time
from enum import StrEnum

from fastloom.credentials import Credentials
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import (
    DatabaseCredentials,
    DynamicVaultRoleConfig,
    StaticDatabaseCredentials,
    VaultRoleConfig,
)

logger = logging.getLogger(__name__)


class VaultSecretsEngine(StrEnum):
    DATABASE = "database"
    RABBITMQ = "rabbitmq"


class VaultDatabaseLease:
    def __init__(
        self,
        config: DynamicVaultRoleConfig | str,
        *,
        engine: VaultSecretsEngine | str = VaultSecretsEngine.DATABASE,
        pool_recycle: int | None = None,
        refresh_on_valid_lease: bool = False,
    ) -> None:
        resolved_engine = VaultSecretsEngine(engine)
        resolved: DynamicVaultRoleConfig = (
            DynamicVaultRoleConfig.model_validate(config)
            if isinstance(config, str)
            else config
        )
        static = isinstance(resolved, VaultRoleConfig) and resolved.static
        if resolved_engine is VaultSecretsEngine.RABBITMQ and static:
            raise ValueError(
                "RabbitMQ Vault roles only support dynamic credentials"
            )
        if not VaultHandler.enabled:
            raise RuntimeError(
                f"Vault role {resolved.role!r} is configured but Vault is "
                "not enabled (set VAULT_ADDR)"
            )
        self.role = resolved.role
        self.static = static
        self.mount_point = resolved.mount
        self.engine = resolved_engine
        self._pool_recycle = pool_recycle
        self._refresh_on_valid_lease = refresh_on_valid_lease
        self._lock = threading.Lock()
        self._expires_at = 0.0
        self._rotate_at = 0.0
        self._auth_retry_after = 0.0
        self._prior_leases: list[tuple[str, float]] = []
        self._creds: DatabaseCredentials | StaticDatabaseCredentials
        self._fetch_and_record()

    def _fetch_and_record(self, *, keep_prior: bool = True) -> None:
        if self.static:
            self._record_static(
                VaultHandler.get_static_database_credentials(
                    self.role, mount_point=self.mount_point
                )
            )
            return
        getter = (
            VaultHandler.get_rabbitmq_credentials
            if self.engine is VaultSecretsEngine.RABBITMQ
            else VaultHandler.get_database_credentials
        )
        self._record_dynamic(
            getter(self.role, mount_point=self.mount_point),
            keep_prior=keep_prior,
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

    def get_cached_credentials(self) -> Credentials | None:
        with self._lock:
            if time.monotonic() < self._rotate_at:
                return self._creds.username, self._creds.password
            return None

    def get_credentials(self) -> Credentials:
        with self._lock:
            now = time.monotonic()
            if now < self._rotate_at:
                return self._creds.username, self._creds.password
            try:
                self._fetch_and_record()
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

    async def get_credentials_async(self) -> Credentials:
        cached = self.get_cached_credentials()
        if cached is not None:
            return cached
        return await asyncio.to_thread(self.get_credentials)

    def refresh_if_invalid(
        self, failed_username: str, failed_password: str
    ) -> Credentials | None:
        stale_lease_id: str | None = None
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
                current = self._creds
                lease_still_valid = isinstance(
                    current, DatabaseCredentials
                ) and VaultHandler.is_lease_valid(current.lease_id)
                if lease_still_valid:
                    if not self._refresh_on_valid_lease:
                        return None
                    assert isinstance(current, DatabaseCredentials)
                    stale_lease_id = current.lease_id
                self._fetch_and_record(keep_prior=False)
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
            if not lease_still_valid:
                self._auth_retry_after = 0.0
            new_creds: Credentials = (
                self._creds.username,
                self._creds.password,
            )
        if stale_lease_id is not None:
            try:
                VaultHandler.revoke_lease(stale_lease_id)
            except Exception:
                logger.warning(
                    "Orphaned Vault lease revocation failed for role %s",
                    self.role,
                    exc_info=True,
                )
        return new_creds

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
