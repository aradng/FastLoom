# Feature Flags (Unleash)

Fastloom integrates [Unleash](https://www.getunleash.io/) (`UnleashClient >= 7`, backed by the Rust `yggdrasil-engine`) under `fastloom.flags` via the `unleash` extra.

**Symbols at a glance**

- `fastloom.flags.settings.UnleashSettings` / `UnleashMode` — `UNLEASH_URL`, `UNLEASH_API_TOKEN` (env-backed, redacted in `repr`), `UNLEASH_APP_NAME`, `UNLEASH_MODE` (`polling` | `streaming`), `UNLEASH_REFRESH_INTERVAL` (`15`s), `UNLEASH_METRICS_INTERVAL` (`60`s), `UNLEASH_METRICS_DISABLED` (`False`), `UNLEASH_PROJECT_NAME` (polling mode only), `UNLEASH_ENABLED` (`True`).
- `fastloom.flags.lifehooks.UnleashHandler` / `unleash_lifespan` — `BoundSingleton` composed into the launcher lifespan whenever `Settings` inherits `UnleashSettings`, with `lifespan()` and `app_lifespan()` helpers for standalone workers/tests.
- `fastloom.flags.depends.require_feature` — FastAPI dependency that raises `HTTPException` when a flag is off.

## Setup

```bash
uv add "fastloom[unleash]"
```

```python
# settings.py
from fastloom.flags.settings import UnleashSettings
from fastloom.settings.general import BaseGeneralSettings


class Settings(BaseGeneralSettings, UnleashSettings): ...
```

When `UNLEASH_APP_NAME` is omitted, Fastloom falls back to `PROJECT_NAME`. In local development, set `UNLEASH_ENABLED: false` to omit `UNLEASH_URL` and return defaults everywhere.

## Checking flags

`UnleashHandler.is_enabled()` and `UnleashHandler.get_variant()` automatically populate the Unleash context from Fastloom's active `Claims` (`userId`, `properties.email`, `properties.roles`, `properties.organization`) and `Tenant` (`properties.tenant`) contextvars:

```python
from fastapi import APIRouter, Depends

from fastloom.flags.depends import require_feature
from fastloom.flags.lifehooks import UnleashHandler

router = APIRouter()


@router.get("/beta", dependencies=[Depends(require_feature("beta-endpoint"))])
async def beta():
    if UnleashHandler.is_enabled("new-pricing"):
        ...
```

When Unleash is disabled (`UNLEASH_ENABLED=False`) or unbound (e.g. unit tests), `is_enabled(...)` returns `default` (`False`) and `get_variant(...)` returns `{"name": "disabled", "enabled": False}`.
