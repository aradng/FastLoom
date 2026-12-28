# Feature Flags (Unleash)

Fastloom integrates [Unleash](https://www.getunleash.io/) (`UnleashClient >= 7`, backed by the Rust `yggdrasil-engine`) under `fastloom.flags` via the `unleash` extra.

**Symbols at a glance**

- `fastloom.flags.UnleashSettings` — `UNLEASH_URL`, `UNLEASH_API_TOKEN` (env-backed), `UNLEASH_APP_NAME`, `UNLEASH_MODE` (`polling` | `streaming`), `UNLEASH_REFRESH_INTERVAL`, `UNLEASH_METRICS_INTERVAL`, `UNLEASH_METRICS_DISABLED`, `UNLEASH_PROJECT_NAME`, `UNLEASH_ENABLED`.
- `fastloom.flags.UnleashHandler` — `BoundSingleton` initialized/destroyed by the launcher lifespan whenever `Settings` inherits `UnleashSettings`.
- `fastloom.flags.require_feature` — FastAPI dependency that raises `HTTPException` when a flag is off.

## Setup

```bash
uv add "fastloom[unleash]"
```

```python
# settings.py
from fastloom.flags import UnleashSettings
from fastloom.settings.general import BaseGeneralSettings


class Settings(BaseGeneralSettings, UnleashSettings): ...
```

When `UNLEASH_APP_NAME` is omitted, Fastloom falls back to `PROJECT_NAME`.

## Checking flags

`UnleashHandler.is_enabled()` and `UnleashHandler.get_variant()` automatically populate the Unleash context from Fastloom's active `Claims` (`userId`, `properties.email`, `properties.roles`, `properties.organization`) and `Tenant` (`properties.tenant`) contextvars:

```python
from fastapi import APIRouter, Depends
from fastloom.flags import UnleashHandler, require_feature

router = APIRouter()


@router.get("/beta", dependencies=[Depends(require_feature("beta-endpoint"))])
async def beta():
    if UnleashHandler.is_enabled("new-pricing"):
        ...
```

When Unleash is disabled (`UNLEASH_ENABLED=False`) or unbound (e.g. unit tests), `is_enabled(...)` returns `default` (`False`).
