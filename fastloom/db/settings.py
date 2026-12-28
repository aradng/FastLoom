from pydantic import BaseModel, Field

from fastloom.vault.schemas import VaultRoleConfig


class MongoSettings(BaseModel):
    MONGO_URI: str
    MONGO_DATABASE: str
    MONGO_VAULT: VaultRoleConfig | None = None
    MONGO_CLIENT_DRAIN_SECONDS: float = Field(default=30.0, ge=0)
