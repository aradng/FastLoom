from __future__ import annotations

import pkgutil
from collections.abc import Sequence
from decimal import Decimal
from importlib import import_module
from itertools import chain
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from beanie import Document, UnionDoc, View
    from pymongo.monitoring import _EventListener
else:
    try:
        from beanie import Document, UnionDoc, View
    except ImportError:
        from pydantic import (
            BaseModel as Document,
        )
        from pydantic import (
            BaseModel as UnionDoc,
        )
        from pydantic import (
            BaseModel as View,
        )


async def get_mongo_client(
    mongo_uri: str,
    *,
    username: str | None = None,
    password: str | None = None,
    event_listeners: Sequence[_EventListener] | None = None,
):
    from bson.codec_options import TypeDecoder, TypeRegistry
    from bson.decimal128 import Decimal128
    from pymongo import AsyncMongoClient

    class DecimalDecoder(TypeDecoder):
        bson_type = Decimal128

        def transform_bson(self, value: Decimal128) -> Decimal:
            return value.to_decimal()

    kwargs: dict[
        str, Any
    ] = {}  # NOTE: PyMongo AsyncMongoClient dynamic kwargs
    if username is not None:
        kwargs["username"] = username
    if password is not None:
        kwargs["password"] = password
    if event_listeners is not None:
        kwargs["event_listeners"] = list(event_listeners)

    return AsyncMongoClient(
        mongo_uri,
        tz_aware=True,
        connectTimeoutMS=1000,
        serverSelectionTimeoutMS=5000,
        type_registry=TypeRegistry([DecimalDecoder()]),
        **kwargs,
    )


def get_models(
    module: ModuleType,
) -> list[type[Document] | type[UnionDoc] | type[View]]:
    if (
        module.__spec__ is None
        or not module.__spec__.submodule_search_locations
    ):
        return [
            x
            for x in vars(module).values()
            if isinstance(x, type)
            and issubclass(x, Document | UnionDoc | View)
            and x not in [Document, UnionDoc, View]
        ]

    return list(
        chain.from_iterable(
            get_models(import_module(f"{module.__name__}.{i.name}"))
            for i in pkgutil.iter_modules(module.__path__)
        )
    )


async def init_db(
    database_name: str,
    models: Sequence[type[Document] | type[UnionDoc] | type[View] | str],
    mongo_uri: str,
):
    from beanie import init_beanie

    client = await get_mongo_client(mongo_uri)
    db = client[database_name]
    await init_beanie(db, document_models=models, recreate_views=True)


async def destroy_db(
    database_name: str,
    models: Sequence[type[Document] | type[UnionDoc] | type[View]],
    mongo_uri: str,
    drop_database: bool = False,
):
    async with await get_mongo_client(mongo_uri) as client:
        if not drop_database:
            db = client[database_name]
            for model in models:
                await db.drop_collection(model.get_collection_name())
        else:
            await client.drop_database(database_name)
