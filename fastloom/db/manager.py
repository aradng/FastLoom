from __future__ import annotations

import asyncio
import functools
import logging
import math
from collections.abc import (
    AsyncGenerator,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

from starlette.types import Lifespan

from fastloom.credentials import (
    CredentialProvider,
    Credentials,
    resolve_credentials,
)
from fastloom.db.lifehooks import get_mongo_client
from fastloom.db.settings import MongoSettings
from fastloom.extras import BEANIE_INSTALLED
from fastloom.meta import BoundSingleton

if TYPE_CHECKING or BEANIE_INSTALLED:
    from beanie import Document, UnionDoc, View, init_beanie
    from beanie.odm.utils.init import Initializer
    from pymongo import AsyncMongoClient, monitoring
    from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

_MONGO_AUTH_ERROR_CODES = frozenset({13, 18})

type MongoModel = type[Document] | type[UnionDoc] | type[View]


def _rebind_beanie_models(
    models: Sequence[MongoModel], new_db: AsyncDatabase[Any]
) -> None:
    seen: set[type] = set()
    for model in models:
        targets: list[Any] = [model]
        if issubclass(model, Document):
            targets.extend(
                base
                for base in model.__mro__[1:]
                if issubclass(base, Document)
                and base is not Document
                and "_document_settings" in base.__dict__
            )
        for target in targets:
            if target in seen:
                continue
            seen.add(target)
            model_settings = target.get_settings()
            model_settings.pymongo_db = new_db
            if model_settings.name is not None:
                model_settings.pymongo_collection = new_db[model_settings.name]


if TYPE_CHECKING or BEANIE_INSTALLED:

    class _AuthFailureListener(monitoring.CommandListener):
        def __init__(self, manager: MongoManager, creds: Credentials) -> None:
            self._manager = manager
            self._creds = creds

        def started(self, event: monitoring.CommandStartedEvent) -> None:
            return

        def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
            return

        def failed(self, event: monitoring.CommandFailedEvent) -> None:
            if (
                not self._manager._started
                or self._creds != self._manager._active_creds
            ):
                return
            if (
                isinstance(event.failure, Mapping)
                and event.failure.get("code") in _MONGO_AUTH_ERROR_CODES
            ):
                creds = self._creds
                self._manager._schedule(
                    lambda: self._manager._recover_auth(creds)
                )


class MongoManager(BoundSingleton):
    settings: MongoSettings
    client: AsyncMongoClient[Any]
    db: AsyncDatabase[Any]
    models: list[MongoModel]
    _credentials: CredentialProvider | None
    _owns_credentials: bool
    _active_creds: Credentials | None
    _rotate_lock: asyncio.Lock
    _pending_task: asyncio.Task[bool] | None
    _drain_tasks: set[asyncio.Task[None]]
    _draining_clients: set[AsyncMongoClient[Any]]
    _active_transactions: int
    _tx_idle: asyncio.Event
    _started: bool
    _closed: bool

    @classmethod
    async def start(
        cls,
        settings: MongoSettings,
        models: Sequence[MongoModel | str] = (),
        *,
        credentials: CredentialProvider | None = None,
    ) -> MongoManager:
        if not BEANIE_INSTALLED:
            raise RuntimeError(
                "MongoManager requires pymongo and beanie; "
                "install fastloom[mongo]"
            )
        if cls._self is not None:
            await cls.close()

        instance = cls.__new__(cls)
        instance.settings = settings
        instance.models = [
            Initializer.get_model(m) if isinstance(m, str) else m
            for m in models
        ]
        instance._credentials = None
        instance._owns_credentials = False
        instance._active_creds = None
        instance._rotate_lock = asyncio.Lock()
        instance._pending_task = None
        instance._drain_tasks = set()
        instance._draining_clients = set()
        instance._active_transactions = 0
        instance._tx_idle = asyncio.Event()
        instance._tx_idle.set()
        instance._started = False
        instance._closed = False

        owns = credentials is None and settings.MONGO_VAULT is not None
        provider: CredentialProvider | None = credentials
        client: AsyncMongoClient[Any] | None = None
        try:
            if provider is None and settings.MONGO_VAULT is not None:
                pool_recycle = (
                    math.ceil(settings.MONGO_CLIENT_DRAIN_SECONDS)
                    if settings.MONGO_CLIENT_DRAIN_SECONDS > 0
                    else None
                )
                provider = await asyncio.to_thread(
                    functools.partial(
                        resolve_credentials,
                        settings.MONGO_VAULT,
                        pool_recycle=pool_recycle,
                    )
                )
            if provider is not None:
                instance._credentials = provider
                instance._owns_credentials = owns
                creds = await provider.get_credentials_async()
                instance._active_creds = creds
                client = await get_mongo_client(
                    settings.MONGO_URI,
                    username=creds[0],
                    password=creds[1],
                    event_listeners=[_AuthFailureListener(instance, creds)],
                )
            else:
                client = await get_mongo_client(settings.MONGO_URI)

            db = client[settings.MONGO_DATABASE]
            if instance.models:
                await init_beanie(
                    db, document_models=instance.models, recreate_views=True
                )
            instance.client = client
            instance.db = db
            instance._started = True
        except BaseException:
            instance._closed = True
            if (
                instance._pending_task is not None
                and not instance._pending_task.done()
            ):
                instance._pending_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await instance._pending_task
            if client is not None:
                with suppress(Exception):
                    await client.close()
            if owns and provider is not None:
                await provider.close()
                instance._credentials = None
                instance._owns_credentials = False
            raise

        cls.bind(instance)
        return instance

    @classmethod
    def is_initialized(cls) -> bool:
        return cls._self is not None

    def enter_transaction(self) -> None:
        self._active_transactions += 1
        self._tx_idle.clear()

    def exit_transaction(self) -> None:
        self._active_transactions = max(0, self._active_transactions - 1)
        if self._active_transactions == 0:
            self._tx_idle.set()

    def _schedule(
        self, factory: Callable[[], Coroutine[Any, Any, bool]]
    ) -> None:
        if (
            self._closed
            or not self._started
            or (
                self._pending_task is not None
                and not self._pending_task.done()
            )
        ):
            return
        with suppress(RuntimeError):
            self._pending_task = asyncio.get_running_loop().create_task(
                factory()
            )

    async def _swap_client(self, creds: Credentials) -> None:
        listeners = (
            [_AuthFailureListener(self, creds)]
            if self._credentials is not None
            else None
        )
        new_client = await get_mongo_client(
            self.settings.MONGO_URI,
            username=creds[0],
            password=creds[1],
            event_listeners=listeners,
        )
        try:
            await new_client.admin.command("ping")
        except BaseException:
            with suppress(Exception):
                await new_client.close()
            raise

        if self._active_transactions > 0 and not self._closed:
            wait_limit = (
                self.settings.MONGO_CLIENT_DRAIN_SECONDS
                if self.settings.MONGO_CLIENT_DRAIN_SECONDS > 0
                else 5.0
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._tx_idle.wait(), timeout=wait_limit
                )

        if self._closed:
            with suppress(Exception):
                await new_client.close()
            return

        old_client = self.client
        new_db = new_client[self.settings.MONGO_DATABASE]
        _rebind_beanie_models(self.models, new_db)
        self.client = new_client
        self.db = new_db
        self._active_creds = creds
        self._schedule_drain(old_client)

    def _schedule_drain(self, old_client: AsyncMongoClient[Any]) -> None:
        self._draining_clients.add(old_client)

        async def _drain() -> None:
            try:
                if self.settings.MONGO_CLIENT_DRAIN_SECONDS > 0:
                    await asyncio.sleep(
                        self.settings.MONGO_CLIENT_DRAIN_SECONDS
                    )
            finally:
                self._draining_clients.discard(old_client)
                with suppress(Exception):
                    await old_client.close()

        task = asyncio.create_task(_drain())
        self._drain_tasks.add(task)
        task.add_done_callback(self._drain_tasks.discard)

    @classmethod
    async def rotate(cls, username: str, password: str) -> bool:
        instance: MongoManager = cls._require_bound()
        if instance._closed:
            return False
        creds: Credentials = (username, password)
        async with instance._rotate_lock:
            if instance._closed or creds == instance._active_creds:
                return False
            await instance._swap_client(creds)
            return not instance._closed

    async def _recover_auth(self, failed_creds: Credentials) -> bool:
        if self._credentials is None or self._closed:
            return False
        async with self._rotate_lock:
            if (
                self._credentials is None
                or self._closed
                or failed_creds != self._active_creds
            ):
                return False
            try:
                creds = await self._credentials.on_auth_error(*failed_creds)
                if creds is None or creds == self._active_creds:
                    return False
                await self._swap_client(creds)
                return not self._closed
            except Exception:
                logger.warning(
                    "MongoDB auth recovery failed",
                    exc_info=True,
                )
                return False

    @classmethod
    async def close(cls) -> None:
        instance = cls._self
        if instance is None:
            return
        instance._closed = True
        instance._tx_idle.set()
        if (
            instance._pending_task is not None
            and not instance._pending_task.done()
        ):
            instance._pending_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await instance._pending_task
        async with instance._rotate_lock:
            provider = instance._credentials
            owns = instance._owns_credentials
            instance._credentials = None
            instance._owns_credentials = False
            drain_tasks = list(instance._drain_tasks)
            for task in drain_tasks:
                task.cancel()
            if drain_tasks:
                await asyncio.gather(*drain_tasks, return_exceptions=True)
            try:
                with suppress(Exception):
                    await instance.client.close()
                for old_client in list(instance._draining_clients):
                    with suppress(Exception):
                        await old_client.close()
                instance._draining_clients.clear()
            finally:
                if cls._self is instance:
                    cls.unbind()
                if owns and provider is not None:
                    await provider.close()

    @classmethod
    @asynccontextmanager
    async def lifespan(
        cls,
        settings: MongoSettings,
        models: Sequence[MongoModel | str] = (),
        *,
        credentials: CredentialProvider | None = None,
    ) -> AsyncGenerator[MongoManager]:
        instance = await cls.start(settings, models, credentials=credentials)
        try:
            yield instance
        finally:
            await cls.close()

    @classmethod
    def app_lifespan(
        cls,
        settings: MongoSettings,
        models: Sequence[MongoModel | str] = (),
        *,
        credentials: CredentialProvider | None = None,
    ) -> Lifespan[Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            async with cls.lifespan(settings, models, credentials=credentials):
                yield

        return _lifespan
