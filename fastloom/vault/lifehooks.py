from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastloom.extras import HVAC_INSTALLED
from fastloom.meta import BoundSingleton
from fastloom.vault.schemas import DatabaseCredentials
from fastloom.vault.settings import VaultSettings

if TYPE_CHECKING or HVAC_INSTALLED:
    import hvac
    from hvac.exceptions import VaultError


class VaultHandler(BoundSingleton):
    enabled: bool = False
    client: hvac.Client
    settings: VaultSettings

    def __init__(self, settings: VaultSettings) -> None:
        super().__init__()
        self.enabled = False
        self.settings = settings
        if not HVAC_INSTALLED or settings.VAULT_ADDR is None:
            return
        self.client = hvac.Client(
            url=str(settings.VAULT_ADDR),
            token=settings.VAULT_TOKEN,
            namespace=settings.VAULT_NAMESPACE,
            verify=settings.VAULT_VERIFY,
        )
        with suppress(VaultError, OSError):
            if (
                settings.VAULT_TOKEN is None
                and settings.VAULT_ROLE_ID is not None
            ):
                self.client.auth.approle.login(
                    role_id=settings.VAULT_ROLE_ID,
                    secret_id=settings.VAULT_SECRET_ID,
                    mount_point=settings.VAULT_APPROLE_MOUNT,
                )
            self.enabled = bool(self.client.is_authenticated())

    @classmethod
    def read_secret(
        cls,
        path: str,
        *,
        mount_point: str | None = None,
        version: int | None = None,
    ) -> dict[str, Any]:
        response = cls.client.secrets.kv.v2.read_secret_version(
            path=path,
            version=version,
            mount_point=(
                mount_point
                if mount_point is not None
                else cls.settings.VAULT_KV_MOUNT
            ),
        )
        return dict(response["data"]["data"])

    @classmethod
    def write_secret(
        cls,
        path: str,
        secret: Mapping[str, Any],
        *,
        mount_point: str | None = None,
    ) -> None:
        cls.client.secrets.kv.v2.create_or_update_secret(
            path=path,
            secret=dict(secret),
            mount_point=(
                mount_point
                if mount_point is not None
                else cls.settings.VAULT_KV_MOUNT
            ),
        )

    @classmethod
    def get_database_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> DatabaseCredentials:
        response = cls.client.secrets.database.generate_credentials(
            name=role,
            mount_point=(
                mount_point
                if mount_point is not None
                else cls.settings.VAULT_DB_MOUNT
            ),
        )
        return DatabaseCredentials(
            username=response["data"]["username"],
            password=response["data"]["password"],
            lease_id=response["lease_id"],
            lease_duration=response["lease_duration"],
            renewable=response["renewable"],
        )

    @classmethod
    def renew_lease(
        cls, lease_id: str, *, increment: int | None = None
    ) -> dict[str, Any]:
        return dict(
            cls.client.sys.renew_lease(lease_id=lease_id, increment=increment)
        )
