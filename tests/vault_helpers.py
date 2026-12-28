from __future__ import annotations

from collections.abc import Sequence

import pytest

from fastloom.credentials import Credentials
from fastloom.vault.settings import VaultSettings


def clear_vault_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for field_name in VaultSettings.model_fields:
        monkeypatch.delenv(field_name, raising=False)


def dyn_creds(
    username: str, password: str, lease_id: str, ttl: int = 3600
) -> dict[str, object]:
    return {
        "data": {"username": username, "password": password},
        "lease_id": lease_id,
        "lease_duration": ttl,
        "renewable": True,
    }


class FakeCredentialProvider:
    def __init__(
        self,
        initial: Credentials = ("fake_u1", "fake_p1"),
        *,
        refreshed: Sequence[Credentials | None] = (),
        on_auth_error_exc: Exception | None = None,
    ) -> None:
        self.current = initial
        self._refreshed = list(refreshed)
        self._on_auth_error_exc = on_auth_error_exc
        self.sync_calls = 0
        self.async_calls = 0
        self.auth_errors: list[Credentials] = []
        self.close_sync_calls = 0
        self.close_calls = 0

    def get_credentials(self) -> Credentials:
        self.sync_calls += 1
        return self.current

    async def get_credentials_async(self) -> Credentials:
        self.async_calls += 1
        return self.current

    async def on_auth_error(
        self, failed_username: str, failed_password: str
    ) -> Credentials | None:
        self.auth_errors.append((failed_username, failed_password))
        if self._on_auth_error_exc is not None:
            raise self._on_auth_error_exc
        if not self._refreshed:
            return None
        nxt = self._refreshed.pop(0)
        if nxt is not None:
            self.current = nxt
        return nxt

    def close_sync(self) -> None:
        self.close_sync_calls += 1

    async def close(self) -> None:
        self.close_calls += 1
