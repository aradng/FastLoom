from pydantic import BaseModel

from fastloom.vault.schemas import VaultRoleConfig


class MongoSettings(BaseModel):
    MONGO_URI: str
    MONGO_DATABASE: str
    MONGO_VAULT: VaultRoleConfig | None = None
