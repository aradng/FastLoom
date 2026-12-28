from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import (
    AsyncGenerator,
    Callable,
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
from fastloom.launcher.utils import request_worker_reload
from fastloom.meta import BoundSingleton

if TYPE_CHECKING or BEANIE_INSTALLED:
    from beanie import Document, UnionDoc, View, init_beanie
    from pymongo import AsyncMongoClient, monitoring
    from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

_MONGO_AUTH_ERROR_CODES = frozenset({13, 18})

type MongoModel = type[Document] | type[UnionDoc] | type[View]


if TYPE_CHECKING or BEANIE_INSTALLED:

    class _AuthFailureListener(monitoring.CommandListener):
        def __init__(self, manager: MongoManager) -> None:
            self._manager = manager

        def started(self, event: monitoring.CommandStartedEvent) -> None:
            return

        def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
            return

        def failed(self, event: monitoring.CommandFailedEvent) -> None:
            if (
                not self._manager._started
                or self._manager._closed
                or self._manager._reload_triggered
            ):
                return
            if (
                isinstance(event.failure, Mapping)
                and event.failure.get("code") in _MONGO_AUTH_ERROR_CODES
            ):
                self._manager._schedule_recovery()


class MongoManager(BoundSingleton):
    settings: MongoSettings
    client: AsyncMongoClient[Any]
    db: AsyncDatabase[Any]
    _credentials: CredentialProvider | None
    _owns_credentials: bool
    _active_creds: Credentials | None
    _on_auth_failure: Callable[[], bool]
    _recovery_task: asyncio.Task[bool] | None
    _started: bool
    _closed: bool
    _reload_triggered: bool

    @classmethod
    async def start(
        cls,
        settings: MongoSettings,
        models: Sequence[MongoModel | str] = (),
        *,
        credentials: CredentialProvider | None = None,
        on_auth_failure: Callable[[], bool] = request_worker_reload,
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
        instance._credentials = None
        instance._owns_credentials = False
        instance._active_creds = None
        instance._on_auth_failure = on_auth_failure
        instance._recovery_task = None
        instance._started = False
        instance._closed = False
        instance._reload_triggered = False

        owns = credentials is None and settings.MONGO_VAULT is not None
        provider: CredentialProvider | None = credentials
        client: AsyncMongoClient[Any] | None = None
        try:
            if provider is None and settings.MONGO_VAULT is not None:
                provider = await asyncio.to_thread(
                    functools.partial(
                        resolve_credentials,
                        settings.MONGO_VAULT,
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
                    event_listeners=[_AuthFailureListener(instance)],
                )
            else:
                client = await get_mongo_client(settings.MONGO_URI)

            db = client[settings.MONGO_DATABASE]
            if models:
                await init_beanie(
                    db, document_models=list(models), recreate_views=True
                )
            instance.client = client
            instance.db = db
            instance._started = True
        except BaseException:
            instance._closed = True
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

    def _schedule_recovery(self) -> None:
        if (
            self._closed
            or not self._started
            or self._reload_triggered
            or (
                self._recovery_task is not None
                and not self._recovery_task.done()
            )
        ):
            return
        with suppress(RuntimeError):
            self._recovery_task = asyncio.get_running_loop().create_task(
                self._handle_auth_failure()
            )

    async def _handle_auth_failure(self) -> bool:
        if (
            self._closed
            or self._reload_triggered
            or self._credentials is None
            or self._active_creds is None
        ):
            return False
        try:
            refreshed = await self._credentials.on_auth_error(
                *self._active_creds
            )
        except Exception:
            logger.warning(
                "MongoDB credential verification failed", exc_info=True
            )
            return False
        if refreshed is None or self._closed or self._reload_triggered:
            return False
        self._reload_triggered = True
        reloaded = self._on_auth_failure()
        if reloaded:
            logger.warning(
                "MongoDB credentials expired or revoked; "
                "triggered graceful worker reload"
            )
        else:
            logger.warning(
                "MongoDB credentials expired or revoked; "
                "worker reload unavailable outside Granian"
            )
        return reloaded

    @classmethod
    async def close(cls) -> None:
        instance = cls._self
        if instance is None:
            return
        instance._closed = True
        if (
            instance._recovery_task is not None
            and not instance._recovery_task.done()
        ):
            instance._recovery_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await instance._recovery_task
        provider = instance._credentials
        owns = instance._owns_credentials
        instance._credentials = None
        instance._owns_credentials = False
        try:
            with suppress(Exception):
                await instance.client.close()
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
        on_auth_failure: Callable[[], bool] = request_worker_reload,
    ) -> AsyncGenerator[MongoManager]:
        instance = await cls.start(
            settings,
            models,
            credentials=credentials,
            on_auth_failure=on_auth_failure,
        )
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
        on_auth_failure: Callable[[], bool] = request_worker_reload,
    ) -> Lifespan[Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            async with cls.lifespan(
                settings,
                models,
                credentials=credentials,
                on_auth_failure=on_auth_failure,
            ):
                yield

        return _lifespan
