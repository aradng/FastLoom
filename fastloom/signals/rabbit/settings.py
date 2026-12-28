from pydantic import AmqpDsn, BaseModel, field_validator

from fastloom.types import Str
from fastloom.vault.schemas import VaultRoleConfig


class RabbitmqSettings(BaseModel):
    RABBIT_URI: Str[AmqpDsn]
    RABBIT_VAULT: VaultRoleConfig | None = None

    @field_validator("RABBIT_VAULT")
    @classmethod
    def _reject_static_rabbit_vault(
        cls, value: VaultRoleConfig | None
    ) -> VaultRoleConfig | None:
        if value is not None and value.static:
            raise ValueError(
                "RABBIT_VAULT only supports dynamic credentials (static=False)"
            )
        return value
