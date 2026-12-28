from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import logfire
from pydantic import BaseModel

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
            pool_size=self.settings.POOL_SIZE,
            max_overflow=self.settings.MAX_OVERFLOW,
            pool_timeout=self.settings.POOL_TIMEOUT,
            pool_recycle=self.settings.POOL_RECYCLE,
            pool_pre_ping=self.settings.POOL_PRE_PING,
        )
        return self.engine
