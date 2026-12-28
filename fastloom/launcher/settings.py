from typing import Literal

from pydantic import BaseModel, Field

from fastloom.settings.utils import EnvBackend, EnvDefault


class LauncherSettings(BaseModel):
    APP_HOST: EnvBackend[str] = EnvDefault("0.0.0.0")
    APP_PORT: int = 8000
    DEBUG: bool = True
    WORKERS: int = 4
    SETTINGS_PUBLIC: bool = False
    HTTP_MODE: Literal["auto", "1", "2"] = "1"
    BACKLOG: int = Field(default=4096, ge=128)
    BACKPRESSURE: int = Field(default=2048, ge=1)
    ACCESS_LOG: bool = True
    RESPAWN_FAILED_WORKERS: bool = True
