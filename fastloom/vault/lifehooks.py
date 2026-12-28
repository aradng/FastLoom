from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, overload

from fastloom.extras import HVAC_INSTALLED
from fastloom.meta import BoundSingleton
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
    VaultLease,
    VaultRef,
)
from fastloom.vault.settings import VaultSettings

if TYPE_CHECKING or HVAC_INSTALLED:
    import hvac


class VaultHandler(BoundSingleton):
    enabled: bool = False
    client: hvac.Client
    settings: VaultSettings
    _secret_cache: dict[tuple[str, str, int | None], dict[str, Any]]
    _lock: threading.Lock

    def __init__(self, settings: VaultSettings) -> None:
        self.enabled = False
        self.settings = settings
        self._secret_cache = {}
        self._lock = threading.Lock()
        if not HVAC_INSTALLED or settings.VAULT_ADDR is None:
            super().__init__()
            return
        token = self._resolve_token(settings)
        verify: bool | str = (
            str(settings.VAULT_VERIFY)
            if isinstance(settings.VAULT_VERIFY, Path)
            else settings.VAULT_VERIFY
        )
        # NOTE: pass token="" when unset so hvac does not fall back to
        # ~/.vault-token; Vault Agent/Proxy with use_auto_auth_token="force"
        # injects its own token on lookup_self().
        client = hvac.Client(
            url=settings.VAULT_ADDR,
            token=token if token is not None else "",
            namespace=settings.VAULT_NAMESPACE,
            verify=verify,
        )
        if token is None and settings.VAULT_ROLE_ID is not None:
            client.auth.approle.login(
                role_id=settings.VAULT_ROLE_ID,
                secret_id=settings.VAULT_SECRET_ID,
                mount_point=settings.VAULT_APPROLE_MOUNT,
            )
        client.auth.token.lookup_self()
        self.client = client
        self.enabled = True
        super().__init__()

    @staticmethod
    def _resolve_token(settings: VaultSettings) -> str | None:
        if settings.VAULT_TOKEN is not None:
            return settings.VAULT_TOKEN
        if settings.VAULT_TOKEN_FILE is not None:
            token = settings.VAULT_TOKEN_FILE.read_text().strip()
            if token == "":
                raise ValueError(
                    f"VAULT_TOKEN_FILE {settings.VAULT_TOKEN_FILE} is empty"
                )
            return token
        return None

    @classmethod
    def _require_client(cls) -> hvac.Client:
        if cls._self is None or not cls.enabled:
            raise RuntimeError("Vault is not enabled")
        return cls.client

    @classmethod
    def read_secret(
        cls,
        path: str,
        *,
        mount_point: str | None = None,
        version: int | None = None,
        cached: bool = False,
    ) -> dict[str, Any]:
        client = cls._require_client()
        resolved_mount = (
            mount_point
            if mount_point is not None
            else cls.settings.VAULT_KV_MOUNT
        )
        cache_key = (resolved_mount, path, version)
        with cls._lock:
            if cached and cache_key in cls._secret_cache:
                return dict(cls._secret_cache[cache_key])
            data = dict(
                client.secrets.kv.v2.read_secret_version(
                    path=path,
                    version=version,
                    mount_point=resolved_mount,
                    raise_on_deleted_version=True,
                )["data"]["data"]
            )
            if cached:
                cls._secret_cache[cache_key] = data
            return dict(data)

    @classmethod
    def get_database_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> DatabaseCredentials:
        client = cls._require_client()
        resolved_mount = (
            mount_point
            if mount_point is not None
            else cls.settings.VAULT_DB_MOUNT
        )
        with cls._lock:
            response = client.secrets.database.generate_credentials(
                name=role,
                mount_point=resolved_mount,
            )
        return DatabaseCredentials.model_validate(response | response["data"])

    @classmethod
    def get_static_database_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> StaticDatabaseCredentials:
        client = cls._require_client()
        resolved_mount = (
            mount_point
            if mount_point is not None
            else cls.settings.VAULT_DB_MOUNT
        )
        with cls._lock:
            response = client.secrets.database.get_static_credentials(
                name=role,
                mount_point=resolved_mount,
            )
        return StaticDatabaseCredentials.model_validate(response["data"])

    @classmethod
    def renew_lease(
        cls, lease_id: str, *, increment: int | None = None
    ) -> VaultLease:
        client = cls._require_client()
        with cls._lock:
            response = client.sys.renew_lease(
                lease_id=lease_id, increment=increment
            )
        return VaultLease.model_validate(response)

    @classmethod
    def revoke_lease(cls, lease_id: str) -> None:
        client = cls._require_client()
        with cls._lock:
            client.sys.revoke_lease(lease_id=lease_id)


def _resolve_vault_uri(raw: str) -> Any:
    ref = VaultRef.model_validate(raw)
    if not VaultHandler.enabled:
        raise RuntimeError(
            f"Cannot resolve {raw!r}: Vault is not configured (set VAULT_ADDR)"
        )
    data = VaultHandler.read_secret(
        ref.path, mount_point=ref.mount, version=ref.version, cached=True
    )
    if ref.key not in data:
        raise KeyError(
            f"Key {ref.key!r} not found in Vault secret {ref.path!r}"
        )
    return data[ref.key]


@overload
def resolve_vault_refs(value: dict[str, Any]) -> dict[str, Any]: ...


@overload
def resolve_vault_refs(value: list[Any]) -> list[Any]: ...


@overload
def resolve_vault_refs(value: str) -> Any: ...


@overload
def resolve_vault_refs(value: Any) -> Any: ...


def resolve_vault_refs(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("vault://"):
        return _resolve_vault_uri(value)
    if isinstance(value, dict):
        return {k: resolve_vault_refs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_vault_refs(item) for item in value]
    return value
