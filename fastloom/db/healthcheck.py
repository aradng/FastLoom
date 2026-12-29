from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import partial
from typing import TYPE_CHECKING, Any

from fastloom.db.lifehooks import get_active_mongo_healthcheck
from fastloom.extras import PYMONGO_INSTALLED

if TYPE_CHECKING or PYMONGO_INSTALLED:
    import pymongo


class MongoConnectionError(Exception): ...


async def check_mongo_connection(mongo_uri: str | None = None) -> None:
    if not PYMONGO_INSTALLED:
        raise RuntimeError("pymongo is not installed; install fastloom[mongo]")
    try:
        if (target := get_active_mongo_healthcheck(mongo_uri)) is not None:
            active, on_unauthenticated = target
            if on_unauthenticated is None:
                await asyncio.wait_for(
                    active.admin.command("ping"), timeout=2.0
                )
                return
            # NOTE: MongoDB allows unauthenticated `ping` on an existing
            # connection even after `dropUser`; `connectionStatus` checks
            # server reachability and live session auth in one admin command.
            status = await asyncio.wait_for(
                active.admin.command("connectionStatus"), timeout=2.0
            )
            if not status.get("authInfo", {}).get("authenticatedUsers"):
                on_unauthenticated()
                raise RuntimeError(
                    "MongoDB session is no longer authenticated"
                )
            return
        if mongo_uri is None:
            raise RuntimeError(
                "MongoDB is not initialized and no mongo_uri was provided"
            )
        client: pymongo.AsyncMongoClient[Any] = pymongo.AsyncMongoClient(
            mongo_uri, timeoutms=2000
        )
        async with client:
            await client.admin.command("ping")
    except Exception as er:
        raise MongoConnectionError(f"MongoDB connection error: {er}") from er


def get_healthcheck(
    mongo_uri: str | None = None,
) -> Callable[[], Coroutine[Any, Any, None]]:
    return partial(check_mongo_connection, mongo_uri=mongo_uri)
