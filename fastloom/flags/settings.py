from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, Field, HttpUrl, model_validator

from fastloom.settings.utils import EnvDefault, OptionalEnv
from fastloom.types import Str


def _strip_header_safe(value: str) -> str:
    stripped = value.strip()
    if stripped == "":
        raise ValueError("Value must not be blank")
    if "\r" in stripped or "\n" in stripped:
        raise ValueError("Value must not contain newline characters")
    return stripped


type _HeaderStr = Annotated[str, AfterValidator(_strip_header_safe)]


class UnleashMode(StrEnum):
    POLLING = "polling"
    STREAMING = "streaming"


class UnleashSettings(BaseModel):
    UNLEASH_URL: OptionalEnv[Str[HttpUrl]] = EnvDefault(None)
    UNLEASH_API_TOKEN: OptionalEnv[_HeaderStr] = EnvDefault(None, repr=False)
    UNLEASH_APP_NAME: _HeaderStr | None = None
    UNLEASH_MODE: UnleashMode = UnleashMode.POLLING
    UNLEASH_REFRESH_INTERVAL: int = Field(default=15, ge=1)
    UNLEASH_METRICS_INTERVAL: int = Field(default=60, ge=1)
    UNLEASH_METRICS_DISABLED: bool = False
    UNLEASH_PROJECT_NAME: _HeaderStr | None = None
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
