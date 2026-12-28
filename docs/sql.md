# SQL Databases (PostgreSQL & ClickHouse)

Fastloom provides an async SQLAlchemy 2.0 foundation under `fastloom.db.sql` via the `postgres` (`sqlalchemy[postgresql-asyncpg]` + `logfire[sqlalchemy,asyncpg]`) and `clickhouse` (`clickhouse-sqlalchemy` + `asynch` + `logfire[sqlalchemy]`) extras.

**Symbols at a glance**

- `fastloom.db.sql.PostgresSettings` — `POSTGRES_DSN`, `POSTGRES_POOL_SIZE` (5), `POSTGRES_MAX_OVERFLOW` (10), `POSTGRES_POOL_TIMEOUT` (30), `POSTGRES_POOL_RECYCLE` (1800), `POSTGRES_POOL_PRE_PING` (True).
- `fastloom.db.sql.ClickHouseSettings` — `CLICKHOUSE_DSN`, `CLICKHOUSE_POOL_SIZE` (5), `CLICKHOUSE_MAX_OVERFLOW` (10), `CLICKHOUSE_POOL_TIMEOUT` (30), `CLICKHOUSE_POOL_RECYCLE` (1800), `CLICKHOUSE_POOL_PRE_PING` (True).
- `fastloom.db.sql.SQLAlchemyManager` — generic `BoundSingleton` base for any async SQLAlchemy engine with `lifespan(settings)`, `app_lifespan(settings)`, `session()` FastAPI dependency, `get_session()` context manager, `close()`, and Logfire SQLAlchemy commenter instrumentation.
- `fastloom.db.sql.PGManager` / `pg_lifespan` — concrete `SQLAlchemyManager[PostgresSettings]`, wired into the launcher's composed lifespans automatically when `Settings` inherits `PostgresSettings`.
- `fastloom.db.sql.CHManager` / `ch_lifespan` — concrete `SQLAlchemyManager[ClickHouseSettings]` (non-transactional `session()` and `AsyncAdapt_asynch_cursor._async_soft_close` compatibility patch), wired into the launcher automatically when `Settings` inherits `ClickHouseSettings`.
- `fastloom.db.sql.get_postgres_healthcheck` / `get_clickhouse_healthcheck` — run `SELECT 1` (reusing the bound manager when active); enabled via `App(postgres_healthcheck=True, clickhouse_healthcheck=True)`.

## Setup

```bash
uv add "fastloom[postgres,clickhouse]"
```

```python
# settings.py
from fastloom.db.sql import ClickHouseSettings, PostgresSettings
from fastloom.settings.general import BaseGeneralSettings


class Settings(BaseGeneralSettings, PostgresSettings, ClickHouseSettings): ...


# app.py
from fastloom.launcher.schemas import App

app = App(
    routes=routes,
    postgres_healthcheck=True,
    clickhouse_healthcheck=True,
)
```

In routes, inject a session with `Depends(PGManager.session)` or `Depends(CHManager.session)`:

```python
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fastloom.db.sql import CHManager, PGManager

router = APIRouter()


@router.get("/items")
async def list_items(db: Annotated[AsyncSession, Depends(PGManager.session)]):
    return (await db.execute(select(Item))).scalars().all()


@router.get("/series")
async def list_series(ch: Annotated[AsyncSession, Depends(CHManager.session)]):
    return (await ch.execute(select(Series))).all()
```

Outside routes (background tasks, consumers), use `async with PGManager.get_session() as db:` or `async with CHManager.get_session() as ch:`.

## Lifespan & custom engines

Every `SQLAlchemyManager` exposes `lifespan(settings)` (for workers, scripts, and tests) and `app_lifespan(settings)` (for FastAPI / `combine_lifespans`):

```python
async with PGManager.lifespan(settings):
    async with PGManager.get_session() as db:
        ...
```

Subclass `SQLAlchemyManager[MySettings]` and implement `get_engine()` (e.g. for a read replica), then wire it via `App(lifespan_fn=MyReplicaManager.app_lifespan(TC.general))`. Override `instrument()` to customize or skip Logfire SQLAlchemy instrumentation.
