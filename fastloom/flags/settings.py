from enum import StrEnum

from pydantic import BaseModel, Field, HttpUrl

from fastloom.settings.utils import EnvBackend, EnvDefault
from fastloom.types import Str


class UnleashMode(StrEnum):
    POLLING = "polling"
    STREAMING = "streaming"


class UnleashSettings(BaseModel):
    UNLEASH_URL: Str[HttpUrl]
    UNLEASH_API_TOKEN: EnvBackend[str] = EnvDefault("")
    UNLEASH_APP_NAME: str | None = None
    UNLEASH_MODE: UnleashMode = UnleashMode.POLLING
    UNLEASH_REFRESH_INTERVAL: int = Field(default=15, ge=1)
    UNLEASH_METRICS_INTERVAL: int = Field(default=60, ge=1)
    UNLEASH_METRICS_DISABLED: bool = False
    UNLEASH_PROJECT_NAME: str | None = None
    UNLEASH_ENABLED: bool = True
