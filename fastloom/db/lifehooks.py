from __future__ import annotations

import asyncio
import logging
import pkgutil
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from importlib import import_module
from itertools import chain
from types import ModuleType
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from fastloom.credentials import (
    CredentialProvider,
    Credentials,
    resolve_credentials,
)
from fastloom.extras import PYMONGO_INSTALLED
from fastloom.launcher.utils import reload_app

if TYPE_CHECKING:
    from beanie import Document, UnionDoc, View
    from pymongo import AsyncMongoClient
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

logger = logging.getLogger(__name__)

_MONGO_AUTH_ERROR_CODES = frozenset({13, 18})


if TYPE_CHECKING or PYMONGO_INSTALLED:
    from pymongo import monitoring

    class _AuthFailureListener(monitoring.CommandListener):
        def __init__(
            self,
            provider: CredentialProvider,
            creds: Credentials,
            on_auth_failure: Callable[[], bool],
        ) -> None:
            self._provider = provider
            self._creds = creds
            self._on_auth_failure = on_auth_failure
            self._task: asyncio.Task[bool] | None = None
            self._closed = False
            self._triggered = False

        def started(self, event: monitoring.CommandStartedEvent) -> None:
            return

        def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
            return

        def trigger(self) -> None:
            if (
                self._closed
                or self._triggered
                or (self._task is not None and not self._task.done())
            ):
                return
            with suppress(RuntimeError):
                self._task = asyncio.get_running_loop().create_task(
                    self._recover()
                )

        def failed(self, event: monitoring.CommandFailedEvent) -> None:
            if (
                isinstance(event.failure, Mapping)
                and event.failure.get("code") in _MONGO_AUTH_ERROR_CODES
            ):
                self.trigger()

        async def _recover(self) -> bool:
            if self._closed or self._triggered:
                return False
            try:
                refreshed = await self._provider.on_auth_error(*self._creds)
            except Exception:
                logger.warning(
                    "MongoDB credential verification failed", exc_info=True
                )
                return False
            if refreshed is None or self._closed or self._triggered:
                return False
            try:
                reloaded = self._on_auth_failure()
            except Exception:
                logger.warning(
                    "MongoDB auth-failure reload hook failed", exc_info=True
                )
                return False
            self._triggered = True
            logger.warning(
                "MongoDB credentials expired or revoked; %s",
                "triggered graceful worker reload"
                if reloaded
                else "worker reload unavailable outside Granian",
            )
            return reloaded

        async def cancel(self) -> None:
            self._closed = True
            if self._task is not None and not self._task.done():
                self._task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._task


@dataclass
class _MongoState:
    uri: str
    client: AsyncMongoClient[Any]
    credentials: CredentialProvider | None
    owns_credentials: bool
    listener: _AuthFailureListener | None = None


_active: _MongoState | None = None


def get_active_mongo_client(
    mongo_uri: str | None = None,
) -> AsyncMongoClient[Any] | None:
    if _active is not None and (mongo_uri is None or mongo_uri == _active.uri):
        return _active.client
    return None


def get_active_mongo_healthcheck(
    mongo_uri: str | None = None,
) -> tuple[AsyncMongoClient[Any], Callable[[], None] | None] | None:
    if _active is not None and (mongo_uri is None or mongo_uri == _active.uri):
        on_unauthenticated = (
            _active.listener.trigger if _active.listener is not None else None
        )
        return _active.client, on_unauthenticated
    return None


async def get_mongo_client(
    mongo_uri: str,
    *,
    username: str | None = None,
    password: str | None = None,
    event_listeners: Sequence[monitoring.CommandListener] | None = None,
) -> AsyncMongoClient[Any]:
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
    *,
    credentials: CredentialProvider | BaseModel | None = None,
    on_auth_failure: Callable[[], bool] = reload_app,
) -> AsyncMongoClient[Any]:
    global _active
    if _active is not None:
        await close_db()

    owns = credentials is not None and not isinstance(
        credentials, CredentialProvider
    )
    provider: CredentialProvider | None = None
    listener: _AuthFailureListener | None = None
    client: AsyncMongoClient[Any] | None = None
    try:
        if credentials is not None:
            resolved_creds = credentials
            provider = (
                resolved_creds
                if isinstance(resolved_creds, CredentialProvider)
                else await asyncio.to_thread(
                    lambda: resolve_credentials(resolved_creds)
                )
            )
            creds = await provider.get_credentials_async()
            listener = _AuthFailureListener(provider, creds, on_auth_failure)
            client = await get_mongo_client(
                mongo_uri,
                username=creds[0],
                password=creds[1],
                event_listeners=[listener],
            )
        else:
            client = await get_mongo_client(mongo_uri)

        if models:
            from beanie import init_beanie

            await init_beanie(
                client[database_name],
                document_models=models,
                recreate_views=True,
            )
    except BaseException:
        if listener is not None:
            await listener.cancel()
        if client is not None:
            with suppress(Exception):
                await client.close()
        if owns and provider is not None:
            await provider.close()
        raise

    _active = _MongoState(
        uri=mongo_uri,
        client=client,
        credentials=provider,
        owns_credentials=owns,
        listener=listener,
    )
    return client


async def close_db() -> None:
    global _active
    state = _active
    _active = None
    if state is None:
        return
    if state.listener is not None:
        await state.listener.cancel()
    try:
        with suppress(Exception):
            await state.client.close()
    finally:
        if state.owns_credentials and state.credentials is not None:
            await state.credentials.close()


async def destroy_db(
    database_name: str,
    models: Sequence[type[Document] | type[UnionDoc] | type[View]],
    mongo_uri: str | None = None,
    drop_database: bool = False,
) -> None:
    async def _drop(client: AsyncMongoClient[Any]) -> None:
        if not drop_database:
            db = client[database_name]
            for model in models:
                await db.drop_collection(model.get_collection_name())
        else:
            await client.drop_database(database_name)

    if (active := get_active_mongo_client(mongo_uri)) is not None:
        await _drop(active)
        return
    if mongo_uri is None:
        raise RuntimeError(
            "MongoDB is not initialized and no mongo_uri was provided"
        )
    async with await get_mongo_client(mongo_uri) as client:
        await _drop(client)
