from collections.abc import Callable, Coroutine
from functools import partial
from typing import Any

from fastloom.db.sql.manager import (
    CHManager,
    PGManager,
    SQLAlchemyManager,
    _patch_asynch_cursor,
)


class PostgresConnectionError(Exception): ...


class ClickHouseConnectionError(Exception): ...


async def _check_sql_connection(
    dsn: str,
    manager_cls: type[SQLAlchemyManager[Any]],
    error_cls: type[Exception],
    label: str,
    *,
    patch_asynch: bool = False,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    try:
        if manager_cls._self is not None:
            async with manager_cls.get_session() as session:
                await session.execute(text("SELECT 1"))
            return
        if patch_asynch:
            _patch_asynch_cursor()
        engine = create_async_engine(dsn, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        finally:
            await engine.dispose()
    except Exception as er:
        raise error_cls(f"{label} connection error: {er}") from er


async def check_postgres_connection(postgres_dsn: str) -> None:
    await _check_sql_connection(
        postgres_dsn, PGManager, PostgresConnectionError, "Postgres"
    )


async def check_clickhouse_connection(clickhouse_dsn: str) -> None:
    await _check_sql_connection(
        clickhouse_dsn,
        CHManager,
        ClickHouseConnectionError,
        "ClickHouse",
        patch_asynch=True,
    )


def get_postgres_healthcheck(
    postgres_dsn: str,
) -> Callable[[], Coroutine[Any, Any, None]]:
    return partial(check_postgres_connection, postgres_dsn=postgres_dsn)


def get_clickhouse_healthcheck(
    clickhouse_dsn: str,
) -> Callable[[], Coroutine[Any, Any, None]]:
    return partial(check_clickhouse_connection, clickhouse_dsn=clickhouse_dsn)
