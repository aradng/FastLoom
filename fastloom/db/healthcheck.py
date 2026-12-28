from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import partial
from typing import TYPE_CHECKING, Any

from fastloom.db.lifehooks import get_active_mongo_client
from fastloom.extras import PYMONGO_INSTALLED

if TYPE_CHECKING or PYMONGO_INSTALLED:
    import pymongo


class MongoConnectionError(Exception): ...


async def check_mongo_connection(mongo_uri: str | None = None) -> None:
    if not PYMONGO_INSTALLED:
        raise RuntimeError("pymongo is not installed; install fastloom[mongo]")
    try:
        if (active := get_active_mongo_client(mongo_uri)) is not None:
            await asyncio.wait_for(active.admin.command("ping"), timeout=2.0)
            return
        if mongo_uri is None:
            raise RuntimeError(
                "MongoDB is not initialized and no mongo_uri was provided"
            )
        async with pymongo.AsyncMongoClient(
            mongo_uri, timeoutms=2000
        ) as client:
            await client.admin.command("ping")
    except Exception as er:
        raise MongoConnectionError(f"MongoDB connection error: {er}") from er


def get_healthcheck(
    mongo_uri: str | None = None,
) -> Callable[[], Coroutine[Any, Any, None]]:
    return partial(check_mongo_connection, mongo_uri=mongo_uri)
