from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Self

import logfire
from fastapi import Depends
from pydantic import BaseModel
from starlette.types import Lifespan

from fastloom.db.sql.settings import PostgresSettings
from fastloom.extras import OTEL_SQLALCHEMY_INSTALLED, SQLALCHEMY_INSTALLED
from fastloom.meta import BoundSingleton

if TYPE_CHECKING or SQLALCHEMY_INSTALLED:
    from sqlalchemy.ext.asyncio import (
        AsyncEngine,
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )


class SQLAlchemyManager[T: BaseModel](BoundSingleton):
    settings: T
    engine: AsyncEngine
    _session_factory: async_sessionmaker[AsyncSession]

    def __init__(self, settings: T) -> None:
        super().__init__()
        self.settings = settings
        self.get_engine()
        self.get_session_factory()
        self.instrument()

    @abstractmethod
    def get_engine(self) -> AsyncEngine:
        raise NotImplementedError

    def _instrument(self) -> None:
        if not OTEL_SQLALCHEMY_INSTALLED:
            return
        logfire.instrument_sqlalchemy(
            self.engine,
            enable_commenter=True,
            commenter_options={
                "db_driver": True,
                "db_framework": True,
                "opentelemetry_values": True,
            },
        )

    def instrument(self) -> None:
        self._instrument()

    @classmethod
    async def close(cls) -> None:
        if cls._self is not None:
            await cls.engine.dispose()
            cls.unbind()

    @classmethod
    @asynccontextmanager
    async def lifespan(cls, settings: T) -> AsyncGenerator[Self]:
        instance = cls(settings)
        try:
            yield instance
        finally:
            await cls.close()

    @classmethod
    def app_lifespan(cls, settings: T) -> Lifespan[Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            async with cls.lifespan(settings):
                yield

        return _lifespan

    def get_session_factory(self) -> async_sessionmaker[AsyncSession]:
        if hasattr(self, "_session_factory"):
            return self._session_factory
        self._session_factory = async_sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
            autoflush=False,
            class_=AsyncSession,
        )
        return self._session_factory

    @classmethod
    async def session(cls) -> AsyncGenerator[AsyncSession]:
        async with cls._session_factory() as session, session.begin():
            yield session

    @classmethod
    @asynccontextmanager
    async def get_session(cls) -> AsyncGenerator[AsyncSession]:
        async for session in cls.session():
            yield session


class PGManager(SQLAlchemyManager[PostgresSettings]):
    def get_engine(self) -> AsyncEngine:
        if hasattr(self, "engine"):
            return self.engine
        self.engine = create_async_engine(
            self.settings.POSTGRES_DSN,
            echo=False,
            pool_size=self.settings.POSTGRES_POOL_SIZE,
            max_overflow=self.settings.POSTGRES_MAX_OVERFLOW,
            pool_timeout=self.settings.POSTGRES_POOL_TIMEOUT,
            pool_recycle=self.settings.POSTGRES_POOL_RECYCLE,
            pool_pre_ping=self.settings.POSTGRES_POOL_PRE_PING,
        )
        return self.engine


type PGSession = Annotated[
    AsyncSession, Depends(PGManager.session, scope="function")
]
