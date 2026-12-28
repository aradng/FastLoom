# Feature Flags (Unleash)

Fastloom integrates [Unleash](https://www.getunleash.io/) (`UnleashClient >= 7`, backed by the Rust `yggdrasil-engine`) under `fastloom.flags` via the `unleash` extra.

**Symbols at a glance**

- `fastloom.flags.settings.UnleashSettings` / `UnleashMode` — `UNLEASH_URL` and `UNLEASH_API_TOKEN` (both `OptionalEnv` env-backed; `UNLEASH_API_TOKEN` redacted in `repr`), `UNLEASH_APP_NAME`, `UNLEASH_MODE` (`polling` | `streaming`), `UNLEASH_REFRESH_INTERVAL` (`15`s), `UNLEASH_METRICS_INTERVAL` (`60`s), `UNLEASH_METRICS_DISABLED` (`False`), `UNLEASH_PROJECT_NAME` (polling mode only), `UNLEASH_ENABLED` (`True`).
- `fastloom.flags.lifehooks.UnleashHandler` / `unleash_lifespan` — `BoundSingleton` composed into the launcher lifespan whenever `Settings` inherits `UnleashSettings`, with `lifespan()` and `app_lifespan()` helpers for standalone workers/tests (offloading blocking client init/teardown via `asyncio.to_thread`).
- `fastloom.flags.schemas.BaseFlags`, `Flag[T]`, `GlobalFlag[T]` — typed, Pydantic-validated read-only descriptor schema for boolean (`is_enabled`) and variant (`string`, `number`, `json`, `csv`, bare variant name) flags with inline access, FastAPI DI (`.dep`, `.required`, `.require(...)`), boolean `.guard(...)` decorators, explicit worker context (`.get(...)`), `default_factory` / mutable-default copy safety, and async-safe test overrides (`.override(...)`).
- `fastloom.flags.schemas.UnleashContext`, `UnleashVariant`, `VariantPayload`, `PayloadType` — Pydantic boundary models for Unleash context and variant payloads.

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

from fastloom.flags.schemas import BaseFlags, Flag, GlobalFlag


class QuotaConfig(BaseModel):
    max_items: int = Field(default=5, ge=1)
    allow_export: bool = False


class AppFlags(BaseFlags):
    MAINTENANCE: GlobalFlag[bool] = GlobalFlag(default=False)
    DEFAULT_TTL: GlobalFlag[int] = GlobalFlag(default=300)
    NEW_ENGINE: Flag[bool] = Flag("new-engine-v2", default=False)
    MAX_ITEMS: Flag[Annotated[int, Field(ge=1, le=500)]] = Flag(default=5)
    TIER: Flag[Literal["free", "pro"]] = Flag(default="free")
    QUOTA: Flag[QuotaConfig] = Flag(default_factory=QuotaConfig)


Flags = AppFlags()
```

Class access (`AppFlags.MAX_ITEMS`) returns the read-only `Flag[T]` descriptor (for DI, decorators, worker context, and overrides); instance access (`Flags.MAX_ITEMS`) evaluates live to `T`. `.dep`, `.required`, and `.require(...)` return FastAPI `Depends(...)` objects directly (using `async def` callables so microsecond Rust evaluations stay on the event loop):

```python
from typing import Annotated
from fastapi import APIRouter, Depends

from flags import AppFlags, Flags
from settings import TC

router = APIRouter()
type MaxItems = Annotated[int, AppFlags.MAX_ITEMS.dep]


# 1. Plain if / inline read
if Flags.NEW_ENGINE:
    limit = Flags.MAX_ITEMS


# 2. FastAPI DI (note: place auth/tenant deps before scoped flag gates in
#    route `dependencies=[...]` because FastAPI runs route dependencies before
#    endpoint parameter dependencies)
@router.post(
    "/items",
    dependencies=[
        Depends(TC.auth.get_claims),
        AppFlags.NEW_ENGINE.required,  # or .require(status_code=403, detail="...")
    ],
)
async def create_item(max_items: MaxItems):
    return {"max_items": max_items}


# 3. Decorator (works on both async and sync functions; bool flags only)
@AppFlags.NEW_ENGINE.guard(status_code=404)
async def beta_handler(): ...


# 4. Workers (Celery / Kafka) — explicit context never mixes with ambient Claims
limit = AppFlags.MAX_ITEMS.get(user_id="u-1", org_id="org-1", tenant="acme")
```

For invalid Unleash UI payloads (e.g. non-numeric string for an `int` flag or out-of-range value), `Flag.get()` logs at `ERROR` (capturing in Sentry) and returns `default` instead of crashing the request.

## Testing

Use `override()` (backed by a `ContextVar`, async-safe) to test flag branches without mutating global state:

```python
with AppFlags.MAX_ITEMS.override(50), AppFlags.NEW_ENGINE.override(True):
    assert Flags.MAX_ITEMS == 50
    assert Flags.NEW_ENGINE is True
```
