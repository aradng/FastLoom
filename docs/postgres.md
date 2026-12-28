# PostgreSQL / SQLAlchemy (async)

Fastloom provides an async SQLAlchemy 2.0 foundation under `fastloom.db.sql` via the `postgres` extra (`sqlalchemy[postgresql-asyncpg]` + `logfire[sqlalchemy,asyncpg]`).

**Symbols at a glance**

- `fastloom.db.sql.PostgresSettings` — `POSTGRES_DSN`, `POSTGRES_POOL_SIZE` (5), `POSTGRES_MAX_OVERFLOW` (10), `POSTGRES_POOL_TIMEOUT` (30), `POSTGRES_POOL_RECYCLE` (1800), `POSTGRES_POOL_PRE_PING` (True), `POSTGRES_VAULT` (`VaultRoleConfig | None`, default `None`) — see [vault.md](vault.md) for rotatable Vault DB credentials.
- `fastloom.db.sql.SQLAlchemyManager` — generic `BoundSingleton` base for any async SQLAlchemy engine with `attach_credentials(...)`, `lifespan(settings, *, credentials=None)`, `app_lifespan(settings, *, credentials=None)`, `session()` FastAPI dependency, `get_session()` context manager, `close()`, and Logfire SQLAlchemy commenter instrumentation.
- `fastloom.db.sql.PGManager` / `pg_lifespan` — concrete `SQLAlchemyManager[PostgresSettings]`, wired into the launcher's composed lifespans automatically when `Settings` inherits `PostgresSettings`.
- `fastloom.db.sql.PGSession` — `Annotated[AsyncSession, Depends(PGManager.session, scope="function")]` alias that commits and releases the DB connection before the HTTP response is sent.
- `fastloom.db.sql.get_postgres_healthcheck` / `check_postgres_connection` — runs `SELECT 1` (reusing `PGManager` when bound); enabled via `App(postgres_healthcheck=True)`.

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

In routes, inject a transactional `AsyncSession` with `PGSession` (commits and returns the connection to the pool when the endpoint returns, before streaming the response):

```python
from fastapi import APIRouter
from sqlalchemy import select

from fastloom.db.sql import PGSession

router = APIRouter()


@router.get("/items")
async def list_items(db: PGSession):
    return (await db.execute(select(Item))).scalars().all()
```

For streaming responses that query while yielding, use `Annotated[AsyncSession, Depends(PGManager.session)]` (request scope). Outside routes (background tasks, consumers), use `async with PGManager.get_session() as db:`.

## Lifespan & custom engines

Every `SQLAlchemyManager` exposes `lifespan(settings)` (for workers, scripts, and tests) and `app_lifespan(settings)` (for FastAPI / `combine_lifespans`):

```python
async with PGManager.lifespan(settings):
    async with PGManager.get_session() as db:
        ...
```

Subclass `SQLAlchemyManager[MySettings]` and implement `get_engine()` (e.g. for a read replica or another SQLAlchemy dialect), optionally calling `self.attach_credentials(engine, config_or_provider, ...)` for zero-downtime dynamic credential rotation (see [vault.md](vault.md)), then wire it via `App(lifespan_fn=MyManager.app_lifespan(TC.general))`. Override `instrument()` to customize or skip Logfire SQLAlchemy instrumentation.
