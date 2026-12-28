from __future__ import annotations

from typing import Any, overload

from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.schemas import VaultRef


def _resolve_vault_uri(
    raw: str,
) -> Any:  # NOTE: KV v2 values may be any JSON type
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
def resolve_vault_refs(
    value: dict[str, Any],  # NOTE: raw YAML mapping
) -> dict[str, Any]: ...


@overload
def resolve_vault_refs(
    value: list[Any],  # NOTE: raw YAML sequence
) -> list[Any]: ...


@overload
def resolve_vault_refs[T](value: T) -> T: ...


def resolve_vault_refs(
    value: Any,  # NOTE: recursive raw YAML value
) -> Any:
    if isinstance(value, str) and value.startswith("vault://"):
        return _resolve_vault_uri(value)
    if isinstance(value, dict):
        return {k: resolve_vault_refs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_vault_refs(item) for item in value]
    return value
