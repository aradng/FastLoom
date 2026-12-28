from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from fastloom.settings.utils import EnvBackend, EnvDefault

if TYPE_CHECKING:
    from granian.constants import HTTPModes, Loops
else:
    try:
        from granian.constants import HTTPModes, Loops
    except ImportError:
        from enum import StrEnum

        class HTTPModes(StrEnum):
            auto = "auto"
            http1 = "1"
            http2 = "2"

        class Loops(StrEnum):
            auto = "auto"
            asyncio = "asyncio"
            rloop = "rloop"
            uvloop = "uvloop"
            winloop = "winloop"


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
