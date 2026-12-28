from pathlib import Path

from pydantic import BaseModel, HttpUrl

from fastloom.settings.utils import EnvBackend, EnvDefault
from fastloom.types import Str


class VaultSettings(BaseModel):
    VAULT_ADDR: EnvBackend[Str[HttpUrl] | None] = EnvDefault(None)
    VAULT_TOKEN: EnvBackend[str | None] = EnvDefault(None)
    VAULT_TOKEN_FILE: EnvBackend[Path | None] = EnvDefault(None)
    VAULT_ROLE_ID: EnvBackend[str | None] = EnvDefault(None)
    VAULT_SECRET_ID: EnvBackend[str | None] = EnvDefault(None)
    VAULT_APPROLE_MOUNT: str = "approle"
    VAULT_NAMESPACE: EnvBackend[str | None] = EnvDefault(None)
    VAULT_KV_MOUNT: str = "secret"
    VAULT_SECRET_PATH: EnvBackend[str | None] = EnvDefault(None)
    VAULT_DB_MOUNT: str = "database"
    VAULT_VERIFY: bool = True
