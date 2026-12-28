from collections.abc import Callable, Coroutine
from functools import partial
from typing import Any

from fastloom.db.sql.manager import PGManager


class PostgresConnectionError(Exception): ...


async def check_postgres_connection(postgres_dsn: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    try:
        if PGManager._self is not None:
            async with PGManager.get_session() as session:
                await session.execute(text("SELECT 1"))
            return
        engine = create_async_engine(postgres_dsn, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        finally:
            await engine.dispose()
    except Exception as er:
        raise PostgresConnectionError(
            f"Postgres connection error: {er}"
        ) from er


def get_postgres_healthcheck(
    postgres_dsn: str,
) -> Callable[[], Coroutine[Any, Any, None]]:
    return partial(check_postgres_connection, postgres_dsn=postgres_dsn)
