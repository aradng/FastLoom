from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Self

import logfire
from fastapi import Depends
from pydantic import BaseModel
from starlette.types import Lifespan

from fastloom.db.sql.settings import PostgresSettings
from fastloom.extras import OTEL_SQLALCHEMY_INSTALLED, SQLALCHEMY_INSTALLED
from fastloom.meta import BoundSingleton
from fastloom.vault.db import VaultDatabaseLease
from fastloom.vault.lifehooks import VaultHandler

if TYPE_CHECKING or SQLALCHEMY_INSTALLED:
    from sqlalchemy import event
    from sqlalchemy.engine import Dialect
    from sqlalchemy.ext.asyncio import (
        AsyncEngine,
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from sqlalchemy.pool import ConnectionPoolEntry


class SQLAlchemyManager[T: BaseModel](BoundSingleton):
    settings: T
    engine: AsyncEngine
    _session_factory: async_sessionmaker[AsyncSession]

    def __init__(self, settings: T) -> None:
        self.settings = settings
        self.get_engine()
        self.get_session_factory()
        self.instrument()
        super().__init__()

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

    def start(self) -> None:
        pass

    @classmethod
    async def close(cls) -> None:
        if cls._self is not None:
            try:
                await cls.engine.dispose()
            finally:
                cls.unbind()

    @classmethod
    @asynccontextmanager
    async def lifespan(cls, settings: T) -> AsyncGenerator[Self]:
        instance = cls(settings)
        instance.start()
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
    _vault_lease: VaultDatabaseLease | None = None

    async def _rotate_pool(self) -> None:
        await self.engine.dispose(close=False)

    def get_engine(self) -> AsyncEngine:
        if hasattr(self, "engine"):
            return self.engine
        lease: VaultDatabaseLease | None = None
        if self.settings.POSTGRES_VAULT_ROLE is not None:
            if not VaultHandler.enabled:
                raise RuntimeError(
                    "POSTGRES_VAULT_ROLE is set but Vault is not enabled "
                    "(set VAULT_ADDR)"
                )
            lease = VaultDatabaseLease(
                self.settings.POSTGRES_VAULT_ROLE,
                static=self.settings.POSTGRES_VAULT_STATIC,
                on_rotate=self._rotate_pool,
            )
        self._vault_lease = lease
        self.engine = create_async_engine(
            self.settings.POSTGRES_DSN,
            echo=False,
            pool_size=self.settings.POSTGRES_POOL_SIZE,
            max_overflow=self.settings.POSTGRES_MAX_OVERFLOW,
            pool_timeout=self.settings.POSTGRES_POOL_TIMEOUT,
            pool_recycle=self.settings.POSTGRES_POOL_RECYCLE,
            pool_pre_ping=self.settings.POSTGRES_POOL_PRE_PING,
        )
        if lease is not None:

            @event.listens_for(self.engine.sync_engine, "do_connect")
            def _inject_vault_creds(
                _dialect: Dialect,
                _conn_rec: ConnectionPoolEntry,
                _cargs: Sequence[Any],  # NOTE: DBAPI positional args
                cparams: dict[str, Any],  # NOTE: DBAPI connect kwargs
            ) -> None:
                cparams["user"] = lease.username
                cparams["password"] = lease.password

        return self.engine

    def start(self) -> None:
        if self._vault_lease is not None:
            self._vault_lease.start()

    @classmethod
    async def close(cls) -> None:
        if cls._self is None:
            return
        lease = cls._vault_lease
        if lease is not None:
            await lease.stop()
        try:
            await super().close()
        finally:
            if lease is not None:
                await lease.revoke()


type PGSession = Annotated[
    AsyncSession, Depends(PGManager.session, scope="function")
]
