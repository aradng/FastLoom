from granian.constants import HTTPModes, Loops
from pydantic import BaseModel, Field

from fastloom.settings.utils import EnvBackend, EnvDefault


class LauncherSettings(BaseModel):
    APP_HOST: EnvBackend[str] = EnvDefault("0.0.0.0")
    APP_PORT: int = 8000
    DEBUG: bool = True
    WORKERS: int = 4
    SETTINGS_PUBLIC: bool = False
    LOOP: Loops = Loops.auto
    HTTP_MODE: HTTPModes = HTTPModes.auto
    BACKLOG: int = Field(default=1024, ge=128)
    BACKPRESSURE: int | None = Field(default=None, ge=1)
    ACCESS_LOG: bool = False
    RESPAWN_FAILED_WORKERS: bool = False
    RESPAWN_INTERVAL: float = Field(default=3.5, ge=0)
    WORKERS_LIFETIME: int | None = Field(default=None, ge=60)
    WORKERS_KILL_TIMEOUT: int | None = Field(default=None, ge=1)
