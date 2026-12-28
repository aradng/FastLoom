from enum import StrEnum
from typing import Self

from pydantic import BaseModel, Field, HttpUrl, model_validator

from fastloom.settings.utils import EnvDefault, OptionalEnv
from fastloom.types import Str


class UnleashMode(StrEnum):
    POLLING = "polling"
    STREAMING = "streaming"


class UnleashSettings(BaseModel):
    UNLEASH_URL: OptionalEnv[Str[HttpUrl]] = EnvDefault(None)
    UNLEASH_API_TOKEN: OptionalEnv[str] = EnvDefault(None, repr=False)
    UNLEASH_APP_NAME: str | None = Field(default=None, min_length=1)
    UNLEASH_MODE: UnleashMode = UnleashMode.POLLING
    UNLEASH_REFRESH_INTERVAL: int = Field(default=15, ge=1)
    UNLEASH_METRICS_INTERVAL: int = Field(default=60, ge=1)
    UNLEASH_METRICS_DISABLED: bool = False
    UNLEASH_PROJECT_NAME: str | None = Field(default=None, min_length=1)
    UNLEASH_ENABLED: bool = True

    @model_validator(mode="after")
    def _validate_config(self) -> Self:
        if self.UNLEASH_ENABLED and self.UNLEASH_URL is None:
            raise ValueError(
                "UNLEASH_URL is required when UNLEASH_ENABLED is True"
            )
        if (
            self.UNLEASH_MODE == UnleashMode.STREAMING
            and self.UNLEASH_PROJECT_NAME is not None
        ):
            raise ValueError(
                "UNLEASH_PROJECT_NAME is only supported in polling mode"
            )
        return self
