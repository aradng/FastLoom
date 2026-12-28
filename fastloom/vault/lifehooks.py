from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastloom.extras import HVAC_INSTALLED
from fastloom.meta import BoundSingleton
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
    VaultLease,
)
from fastloom.vault.settings import VaultSettings

if TYPE_CHECKING or HVAC_INSTALLED:
    import hvac
    from hvac.exceptions import Forbidden, InvalidRequest


class VaultHandler(BoundSingleton):
    enabled: bool = False
    client: hvac.Client
    settings: VaultSettings
    _secret_cache: dict[
        tuple[str, str, int | None], dict[str, Any]
    ]  # NOTE: dynamic KV v2 JSON payloads
    _lock: threading.Lock
    _token_file_mtime: float | None

    def __init__(self, settings: VaultSettings) -> None:
        self.enabled = False
        self.settings = settings
        self._secret_cache = {}
        self._lock = threading.Lock()
        self._token_file_mtime = None
        if settings.VAULT_ADDR is None:
            super().__init__()
            return
        if not HVAC_INSTALLED:
            raise RuntimeError(
                "VAULT_ADDR is set but hvac is not installed; "
                "install fastloom[vault]"
            )
        token, mtime = self._resolve_token(settings)
        # NOTE: pass token="" when unset so hvac does not fall back to
        # ~/.vault-token; Vault Agent/Proxy with use_auto_auth_token="force"
        # injects its own token on lookup_self().
        client = hvac.Client(
            url=settings.VAULT_ADDR,
            token=token if token is not None else "",
            namespace=settings.VAULT_NAMESPACE,
            verify=(
                str(settings.VAULT_VERIFY)
                if isinstance(settings.VAULT_VERIFY, Path)
                else settings.VAULT_VERIFY
            ),
            timeout=settings.VAULT_TIMEOUT,
        )
        if token is None and settings.VAULT_ROLE_ID is not None:
            client.auth.approle.login(
                role_id=settings.VAULT_ROLE_ID,
                secret_id=settings.VAULT_SECRET_ID,
                mount_point=settings.VAULT_APPROLE_MOUNT,
            )
        client.auth.token.lookup_self()
        self.client = client
        self._token_file_mtime = mtime
        self.enabled = True
        super().__init__()

    @staticmethod
    def _read_token_file(path: Path) -> tuple[str, float]:
        mtime = path.stat().st_mtime
        token = path.read_text().strip()
        if token == "":
            raise ValueError(f"VAULT_TOKEN_FILE {path} is empty")
        return token, mtime

    @classmethod
    def _resolve_token(
        cls, settings: VaultSettings
    ) -> tuple[str | None, float | None]:
        if settings.VAULT_TOKEN is not None:
            return settings.VAULT_TOKEN, None
        if settings.VAULT_TOKEN_FILE is not None:
            return cls._read_token_file(settings.VAULT_TOKEN_FILE)
        return None, None

    @classmethod
    def _require_client(cls) -> hvac.Client:
        if not cls.enabled:
            raise RuntimeError("Vault is not enabled")
        return cls.client

    @classmethod
    def _sync_token_file(cls) -> bool:
        path = cls.settings.VAULT_TOKEN_FILE
        if path is None:
            return False
        mtime = path.stat().st_mtime
        if mtime == cls._token_file_mtime:
            return False
        token, new_mtime = cls._read_token_file(path)
        cls.client.token = token
        cls._token_file_mtime = new_mtime
        return True

    @classmethod
    def _reauth(cls) -> bool:
        if cls.settings.VAULT_TOKEN_FILE is not None:
            token, new_mtime = cls._read_token_file(
                cls.settings.VAULT_TOKEN_FILE
            )
            cls._token_file_mtime = new_mtime
            if token != cls.client.token:
                cls.client.token = token
                return True
            return False
        if cls.settings.VAULT_ROLE_ID is not None:
            cls.client.auth.approle.login(
                role_id=cls.settings.VAULT_ROLE_ID,
                secret_id=cls.settings.VAULT_SECRET_ID,
                mount_point=cls.settings.VAULT_APPROLE_MOUNT,
            )
            return True
        return False

    @classmethod
    def _call[R](cls, fn: Callable[[hvac.Client], R]) -> R:
        client = cls._require_client()
        with cls._lock:
            cls._sync_token_file()
            try:
                return fn(client)
            except Forbidden:
                if not cls._reauth():
                    raise
                return fn(client)

    @classmethod
    def read_secret(
        cls,
        path: str,
        *,
        mount_point: str | None = None,
        version: int | None = None,
        cached: bool = False,
    ) -> dict[str, Any]:  # NOTE: dynamic KV v2 JSON payload
        resolved_mount = (
            mount_point
            if mount_point is not None
            else cls.settings.VAULT_KV_MOUNT
        )
        cache_key = (resolved_mount, path, version) if cached else None
        if cache_key is not None:
            with cls._lock:
                if cache_key in cls._secret_cache:
                    return copy.deepcopy(cls._secret_cache[cache_key])
        data = cls._call(
            lambda client: client.secrets.kv.v2.read_secret_version(
                path=path,
                version=version,
                mount_point=resolved_mount,
                raise_on_deleted_version=True,
            )["data"]["data"]
        )
        if cache_key is not None:
            with cls._lock:
                cls._secret_cache[cache_key] = copy.deepcopy(data)
            return copy.deepcopy(data)
        return dict(data)

    @classmethod
    def get_database_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> DatabaseCredentials:
        response = cls._call(
            lambda client: client.secrets.database.generate_credentials(
                name=role,
                mount_point=(
                    mount_point
                    if mount_point is not None
                    else cls.settings.VAULT_DB_MOUNT
                ),
            )
        )
        return DatabaseCredentials.model_validate(response)

    @classmethod
    def get_static_database_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> StaticDatabaseCredentials:
        response = cls._call(
            lambda client: client.secrets.database.get_static_credentials(
                name=role,
                mount_point=(
                    mount_point
                    if mount_point is not None
                    else cls.settings.VAULT_DB_MOUNT
                ),
            )
        )
        return StaticDatabaseCredentials.model_validate(response)

    @classmethod
    def get_rabbitmq_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> DatabaseCredentials:
        return DatabaseCredentials.model_validate(
            cls._call(
                lambda client: client.secrets.rabbitmq.generate_credentials(
                    name=role,
                    mount_point=(
                        mount_point
                        if mount_point is not None
                        else cls.settings.VAULT_RABBIT_MOUNT
                    ),
                )
            )
        )

    @classmethod
    def renew_lease(
        cls, lease_id: str, *, increment: int | None = None
    ) -> VaultLease:
        response = cls._call(
            lambda client: client.sys.renew_lease(
                lease_id=lease_id, increment=increment
            )
        )
        return VaultLease.model_validate(response)

    @classmethod
    def is_lease_valid(cls, lease_id: str) -> bool:
        try:
            cls._call(lambda client: client.sys.read_lease(lease_id=lease_id))
        except InvalidRequest:
            return False
        return True

    @classmethod
    def revoke_lease(cls, lease_id: str) -> None:
        cls._call(lambda client: client.sys.revoke_lease(lease_id=lease_id))
