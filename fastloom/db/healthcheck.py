from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import partial
from typing import TYPE_CHECKING, Any

from fastloom.db.lifehooks import get_active_mongo_healthcheck_target
from fastloom.extras import PYMONGO_INSTALLED

if TYPE_CHECKING or PYMONGO_INSTALLED:
    import pymongo


class MongoConnectionError(Exception): ...


async def check_mongo_connection(mongo_uri: str | None = None) -> None:
    if not PYMONGO_INSTALLED:
        raise RuntimeError("pymongo is not installed; install fastloom[mongo]")
    try:
        if (
            target := get_active_mongo_healthcheck_target(mongo_uri)
        ) is not None:
            active, auth_db = target
            # NOTE: MongoDB allows unauthenticated `ping` on an existing
            # connection even after the user is dropped; run an O(1)
            # authenticated metadata command when credentials are active so
            # revoked leases fail healthcheck and trigger auth-failure reload.
            probe = (
                active[auth_db].command(
                    "listCollections", nameOnly=True, filter={"name": ""}
                )
                if auth_db is not None
                else active.admin.command("ping")
            )
            await asyncio.wait_for(probe, timeout=2.0)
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
