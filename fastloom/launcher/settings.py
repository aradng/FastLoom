from granian.constants import HTTPModes
from pydantic import BaseModel, Field

from fastloom.settings.utils import EnvBackend, EnvDefault


class LauncherSettings(BaseModel):
    APP_HOST: EnvBackend[str] = EnvDefault("0.0.0.0")
    APP_PORT: int = 8000
    DEBUG: bool = True
    WORKERS: int = 4
    SETTINGS_PUBLIC: bool = False
    HTTP_MODE: HTTPModes = HTTPModes.auto
    BACKLOG: int | None = Field(default=None, ge=128)
    BACKPRESSURE: int | None = Field(default=None, ge=1)
    ACCESS_LOG: bool | None = None
    RESPAWN_FAILED_WORKERS: bool | None = None
