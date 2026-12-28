# Feature Flags (Unleash)

Fastloom integrates [Unleash](https://www.getunleash.io/) (`UnleashClient >= 7`, backed by the Rust `yggdrasil-engine`) under `fastloom.flags` via the `unleash` extra.

**Symbols at a glance**

- `fastloom.flags.settings.UnleashSettings` / `UnleashMode` — `UNLEASH_URL`, `UNLEASH_API_TOKEN` (env-backed, redacted in `repr`), `UNLEASH_APP_NAME`, `UNLEASH_MODE` (`polling` | `streaming`), `UNLEASH_REFRESH_INTERVAL` (`15`s), `UNLEASH_METRICS_INTERVAL` (`60`s), `UNLEASH_METRICS_DISABLED` (`False`), `UNLEASH_PROJECT_NAME` (polling mode only), `UNLEASH_ENABLED` (`True`).
- `fastloom.flags.lifehooks.UnleashHandler` / `unleash_lifespan` — `BoundSingleton` composed into the launcher lifespan whenever `Settings` inherits `UnleashSettings`, with `lifespan()` and `app_lifespan()` helpers for standalone workers/tests.
- `fastloom.flags.schema.BaseFlags`, `Flag[T]`, `GlobalFlag[T]` — typed, Pydantic-validated descriptor schema for boolean and variant (`string`, `number`, `json`, `csv`, bare variant name) flags with inline access, FastAPI DI (`.dep`), boolean `.require()` / `.guard()` decorators, explicit worker context (`.get(...)`), and async-safe test overrides (`.override(...)`).
- `fastloom.flags.depends.require_feature` — lightweight string-based FastAPI dependency that raises `HTTPException` when a flag is off.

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

When `UNLEASH_APP_NAME` is omitted, Fastloom falls back to `PROJECT_NAME`. In local development, set `UNLEASH_ENABLED: false` to omit `UNLEASH_URL` and return defaults everywhere. Per-environment targeting is handled by Unleash's env-scoped `UNLEASH_API_TOKEN`.

## Typed flag schema (`BaseFlags` + `Flag[T]` / `GlobalFlag[T]`)

Declare your service's flags in one typed class. Attribute names auto-derive kebab-case Unleash keys (`MAX_ITEMS` → `"max-items"`) unless an explicit name is passed. `GlobalFlag[T]` ignores ambient request `Claims`/`Tenant` context; `Flag[T]` automatically reads `Claims` (`userId`, `email`, `roles`, `organization`, `organizationName`) and `Tenant`:

```python
# flags.py
from typing import Annotated, Literal
from pydantic import BaseModel, Field

from fastloom.flags.schema import BaseFlags, Flag, GlobalFlag


class QuotaConfig(BaseModel):
    max_items: int = Field(default=5, ge=1)
    allow_export: bool = False


class AppFlags(BaseFlags):
    MAINTENANCE: GlobalFlag[bool] = GlobalFlag(default=False)
    DEFAULT_TTL: GlobalFlag[int] = GlobalFlag(default=300)
    NEW_ENGINE: Flag[bool] = Flag("new-engine-v2", default=False)
    MAX_ITEMS: Flag[Annotated[int, Field(ge=1, le=500)]] = Flag(default=5)
    TIER: Flag[Literal["free", "pro"]] = Flag(default="free")
    QUOTA: Flag[QuotaConfig] = Flag(default=QuotaConfig())


Flags = AppFlags()
```

Class access (`AppFlags.MAX_ITEMS`) returns the `Flag[T]` descriptor (for DI, decorators, worker context, and overrides); instance access (`Flags.MAX_ITEMS`) evaluates live to `T`:

```python
from typing import Annotated
from fastapi import APIRouter, Depends

from flags import AppFlags, Flags

router = APIRouter()


# 1. Plain if / inline read
if Flags.NEW_ENGINE:
    limit = Flags.MAX_ITEMS


# 2. FastAPI DI (typed value + boolean route gate)
@router.post("/items", dependencies=[Depends(AppFlags.NEW_ENGINE.require())])
async def create_item(
    max_items: Annotated[int, Depends(AppFlags.MAX_ITEMS.dep)],
):
    return {"max_items": max_items}


# 3. Decorator (works on both async and sync functions; bool flags only)
@AppFlags.NEW_ENGINE.guard(status_code=404)
async def beta_handler(): ...


# 4. Workers (Celery / Kafka) with explicit user/org/tenant context
limit = AppFlags.MAX_ITEMS.get(user_id="u-1", org_id="org-1", tenant="acme")
```

For invalid Unleash UI payloads (e.g. non-numeric string for an `int` flag or out-of-range value), `Flag.get()` logs a warning and returns `default` instead of crashing the request.

## Testing

Use `override()` (backed by a `ContextVar`, async-safe) to test flag branches without mutating global state:

```python
with AppFlags.MAX_ITEMS.override(50), AppFlags.NEW_ENGINE.override(True):
    assert Flags.MAX_ITEMS == 50
    assert Flags.NEW_ENGINE is True
```
