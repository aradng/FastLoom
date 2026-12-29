from pydantic import AmqpDsn, BaseModel

from fastloom.types import Str
from fastloom.vault.schemas import DynamicVaultRoleConfig


class RabbitmqSettings(BaseModel):
    RABBIT_URI: Str[AmqpDsn]
    RABBIT_VAULT: DynamicVaultRoleConfig | None = None
