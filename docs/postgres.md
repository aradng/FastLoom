# PostgreSQL / SQLAlchemy (async)

Fastloom provides an async SQLAlchemy 2.0 foundation under `fastloom.db.sql` via the `postgres` extra (`sqlalchemy[postgresql-asyncpg]` + `logfire[sqlalchemy,asyncpg]`).

**Symbols at a glance**

- `fastloom.db.sql.PostgresSettings` — `POSTGRES_DSN`, `POOL_SIZE` (5), `MAX_OVERFLOW` (10), `POOL_TIMEOUT` (30), `POOL_RECYCLE` (1800), `POOL_PRE_PING` (True).
- `fastloom.db.sql.SQLAlchemyManager` — generic `BoundSingleton` base for any async SQLAlchemy engine (Postgres, ClickHouse, etc.) with `session()` FastAPI dependency, `get_session()` context manager, `close()`, and Logfire SQLAlchemy commenter instrumentation.
- `fastloom.db.sql.PGManager` — concrete `SQLAlchemyManager[PostgresSettings]`, initialized and disposed automatically by the launcher lifespan whenever `Settings` inherits `PostgresSettings`.
- `fastloom.db.sql.get_healthcheck` / `check_postgres_connection` — runs `SELECT 1` (reusing `PGManager` when bound); enabled via `App(postgres_healthcheck=True)`.

## Setup

```bash
uv add "fastloom[postgres]"
```

```python
# settings.py
from fastloom.db.sql import PostgresSettings
from fastloom.settings.general import BaseGeneralSettings


class Settings(BaseGeneralSettings, PostgresSettings): ...


# app.py
from fastloom.launcher.schemas import App

app = App(routes=routes, postgres_healthcheck=True)
```

In routes, inject a transactional `AsyncSession` with `Depends(PGManager.session)`:

```python
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fastloom.db.sql import PGManager

router = APIRouter()


@router.get("/items")
async def list_items(db: Annotated[AsyncSession, Depends(PGManager.session)]):
    return (await db.execute(select(Item))).scalars().all()
```

Outside routes (background tasks, consumers), use `async with PGManager.get_session() as db:`.

## Custom engines

Subclass `SQLAlchemyManager[MySettings]` and implement `get_engine()` (e.g. for ClickHouse or a read replica). Override `instrument()` to customize or skip Logfire SQLAlchemy instrumentation.
