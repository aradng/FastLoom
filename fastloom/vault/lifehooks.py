from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from fastloom.extras import HVAC_INSTALLED
from fastloom.meta import BoundSingleton
from fastloom.vault.schemas import (
    DatabaseCredentials,
    StaticDatabaseCredentials,
)
from fastloom.vault.settings import VaultSettings

if TYPE_CHECKING or HVAC_INSTALLED:
    import hvac

VAULT_URI_PREFIX = "vault://"


class VaultHandler(BoundSingleton):
    enabled: bool = False
    client: hvac.Client
    settings: VaultSettings
    _secret_cache: dict[tuple[str, str, int | None], dict[str, Any]]

    def __init__(self, settings: VaultSettings) -> None:
        super().__init__()
        self.enabled = False
        self.settings = settings
        self._secret_cache = {}
        if not HVAC_INSTALLED or settings.VAULT_ADDR is None:
            return
        token = self._resolve_token(settings)
        self.client = hvac.Client(
            url=str(settings.VAULT_ADDR),
            token=token,
            namespace=settings.VAULT_NAMESPACE,
            verify=settings.VAULT_VERIFY,
        )
        if token is None and settings.VAULT_ROLE_ID is not None:
            self.client.auth.approle.login(
                role_id=settings.VAULT_ROLE_ID,
                secret_id=settings.VAULT_SECRET_ID,
                mount_point=settings.VAULT_APPROLE_MOUNT,
            )
        # NOTE: lookup_self() sends the HTTP request even when token is None,
        # so Vault Agent api_proxy (use_auto_auth_token = "force")
        # authenticates without any token in the application process.
        self.client.auth.token.lookup_self()
        self.enabled = True

    @staticmethod
    def _resolve_token(settings: VaultSettings) -> str | None:
        if settings.VAULT_TOKEN is not None:
            return settings.VAULT_TOKEN
        if settings.VAULT_TOKEN_FILE is not None:
            token = settings.VAULT_TOKEN_FILE.read_text().strip()
            if token:
                return token
        return None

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
    def read_secret_cached(
        cls,
        path: str,
        *,
        mount_point: str | None = None,
        version: int | None = None,
    ) -> dict[str, Any]:
        resolved_mount = (
            mount_point
            if mount_point is not None
            else cls.settings.VAULT_KV_MOUNT
        )
        cache_key = (resolved_mount, path, version)
        if cache_key not in cls._secret_cache:
            cls._secret_cache[cache_key] = cls.read_secret(
                path, mount_point=resolved_mount, version=version
            )
        return cls._secret_cache[cache_key]

    @classmethod
    def write_secret(
        cls,
        path: str,
        secret: Mapping[str, Any],
        *,
        mount_point: str | None = None,
    ) -> None:
        resolved_mount = (
            mount_point
            if mount_point is not None
            else cls.settings.VAULT_KV_MOUNT
        )
        cls.client.secrets.kv.v2.create_or_update_secret(
            path=path,
            secret=dict(secret),
            mount_point=resolved_mount,
        )
        cls._secret_cache = {
            k: v
            for k, v in cls._secret_cache.items()
            if (k[0], k[1]) != (resolved_mount, path)
        }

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
    def get_static_database_credentials(
        cls,
        role: str,
        *,
        mount_point: str | None = None,
    ) -> StaticDatabaseCredentials:
        response = cls.client.secrets.database.get_static_credentials(
            name=role,
            mount_point=(
                mount_point
                if mount_point is not None
                else cls.settings.VAULT_DB_MOUNT
            ),
        )
        data = response["data"]
        return StaticDatabaseCredentials(
            username=data["username"],
            password=data["password"],
            rotation_period=data["rotation_period"],
            ttl=data["ttl"],
        )

    @classmethod
    def renew_lease(
        cls, lease_id: str, *, increment: int | None = None
    ) -> dict[str, Any]:
        return dict(
            cls.client.sys.renew_lease(lease_id=lease_id, increment=increment)
        )

    @classmethod
    def revoke_lease(cls, lease_id: str) -> None:
        cls.client.sys.revoke_lease(lease_id=lease_id)


def _resolve_vault_uri(raw: str) -> Any:
    parsed = urlsplit(raw)
    secret_path = f"{parsed.netloc}{parsed.path}".strip("/")
    secret_key = parsed.fragment
    if not secret_path or not secret_key:
        raise ValueError(
            f"Invalid Vault reference {raw!r}; expected vault://<path>#<key>"
        )
    if not VaultHandler.enabled:
        raise RuntimeError(
            f"Cannot resolve {raw!r}: Vault is not configured (set VAULT_ADDR)"
        )
    params = parse_qs(parsed.query)
    mount = params["mount"][0] if "mount" in params else None
    version = int(params["version"][0]) if "version" in params else None
    data = VaultHandler.read_secret_cached(
        secret_path, mount_point=mount, version=version
    )
    if secret_key not in data:
        raise KeyError(
            f"Key {secret_key!r} not found in Vault secret {secret_path!r}"
        )
    return data[secret_key]


def resolve_vault_refs(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(VAULT_URI_PREFIX):
        return _resolve_vault_uri(value)
    if isinstance(value, dict):
        return {k: resolve_vault_refs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_vault_refs(item) for item in value]
    return value
