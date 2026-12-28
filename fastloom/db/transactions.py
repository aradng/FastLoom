from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastloom.db.lifehooks import get_mongo_client
from fastloom.db.manager import MongoManager

if TYPE_CHECKING:
    from pymongo import AsyncMongoClient
    from pymongo.asynchronous.client_session import AsyncClientSession


class MongoTransactionManager:
    def __init__(self, mongo_uri: str | None = None):
        self.mongo_uri = mongo_uri
        self._owns_client = True
        self._manager: MongoManager | None = None

    async def __aenter__(self) -> AsyncClientSession:
        self._manager = None
        if MongoManager.is_initialized() and (
            self.mongo_uri is None
            or self.mongo_uri == MongoManager.settings.MONGO_URI
        ):
            self._manager = MongoManager.self
            self._manager.enter_transaction()
            self.client: AsyncMongoClient[Any] = self._manager.client
            self._owns_client = False
        elif self.mongo_uri is None:
            raise RuntimeError(
                "MongoManager is not initialized and no mongo_uri was provided"
            )
        else:
            self.client = await get_mongo_client(self.mongo_uri)
            self._owns_client = True

        session: AsyncClientSession | None = None
        try:
            session = self.client.start_session()
            await session.start_transaction()
            self.session = session
            return session
        except BaseException:
            if session is not None:
                with suppress(Exception):
                    await session.end_session()
            if self._manager is not None:
                self._manager.exit_transaction()
                self._manager = None
            if self._owns_client:
                with suppress(Exception):
                    await self.client.close()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: object | None = None,
    ):
        try:
            try:
                if exc_type:
                    await self.session.abort_transaction()
                else:
                    await self.session.commit_transaction()
            finally:
                await self.session.end_session()
        finally:
            if self._manager is not None:
                self._manager.exit_transaction()
                self._manager = None
            if self._owns_client:
                await self.client.close()


def with_transaction[T](
    mongo_uri: str | None = None,
) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    def transaction_wrapper(
        func: Callable[..., Awaitable[T]],
    ) -> Callable[..., Awaitable[T]]:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            async with MongoTransactionManager(mongo_uri) as session:
                kwargs["session"] = session
                return await func(*args, **kwargs)

        return wrapper

    return transaction_wrapper
