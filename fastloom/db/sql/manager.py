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
    from sqlalchemy.util import await_only


class SQLAlchemyManager[T: BaseModel](BoundSingleton):
    settings: T
    engine: AsyncEngine
    _session_factory: async_sessionmaker[AsyncSession]
    _vault_lease: VaultDatabaseLease | None

    def __init__(self, settings: T) -> None:
        self.settings = settings
        self._vault_lease = None
        try:
            self.get_engine()
            self.get_session_factory()
            self.instrument()
        except BaseException:
            if self._vault_lease is not None:
                self._vault_lease.revoke_sync()
                self._vault_lease = None
            raise
        super().__init__()

    @abstractmethod
    def get_engine(self) -> AsyncEngine:
        raise NotImplementedError

    def attach_vault_lease(
        self,
        engine: AsyncEngine,
        role: str,
        *,
        static: bool = False,
        mount_point: str | None = None,
        pool_recycle: int | None = None,
        user_param: str = "user",
        password_param: str = "password",
    ) -> VaultDatabaseLease:
        if self._vault_lease is not None:
            raise RuntimeError(
                "A Vault database lease is already attached to this manager"
            )
        resolved_recycle = (
            pool_recycle
            if pool_recycle is not None
            else getattr(engine.sync_engine.pool, "_recycle", None)
        )
        lease = VaultDatabaseLease(
            role,
            static=static,
            mount_point=mount_point,
            pool_recycle=resolved_recycle,
        )

        @event.listens_for(engine.sync_engine, "do_connect")
        def _inject_vault_creds(
            dialect: Dialect,
            _conn_rec: ConnectionPoolEntry,
            cargs: Sequence[Any],  # NOTE: DBAPI positional args
            cparams: dict[str, Any],  # NOTE: DBAPI connect kwargs
        ) -> Any:
            creds = lease.get_cached_credentials()
            if creds is None:
                creds = await_only(lease.get_credentials_async())
            cparams[user_param], cparams[password_param] = creds
            try:
                return dialect.connect(*cargs, **cparams)
            except Exception:
                refreshed = await_only(lease.refresh_if_invalid_async(*creds))
                if refreshed is None:
                    raise
                cparams[user_param], cparams[password_param] = refreshed
                return dialect.connect(*cargs, **cparams)

        self._vault_lease = lease
        return lease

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
        instance = cls._self
        if instance is None:
            return
        lease = instance._vault_lease
        instance._vault_lease = None
        try:
            await instance.engine.dispose()
        finally:
            if cls._self is instance:
                cls.unbind()
            if lease is not None:
                await lease.revoke()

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
        engine = create_async_engine(
            self.settings.POSTGRES_DSN,
            echo=False,
            pool_size=self.settings.POSTGRES_POOL_SIZE,
            max_overflow=self.settings.POSTGRES_MAX_OVERFLOW,
            pool_timeout=self.settings.POSTGRES_POOL_TIMEOUT,
            pool_recycle=self.settings.POSTGRES_POOL_RECYCLE,
            pool_pre_ping=self.settings.POSTGRES_POOL_PRE_PING,
        )
        if self.settings.POSTGRES_VAULT_ROLE is not None:
            self.attach_vault_lease(
                engine,
                self.settings.POSTGRES_VAULT_ROLE,
                static=self.settings.POSTGRES_VAULT_STATIC,
                mount_point=self.settings.POSTGRES_VAULT_MOUNT,
                pool_recycle=self.settings.POSTGRES_POOL_RECYCLE,
            )
        self.engine = engine
        return self.engine


type PGSession = Annotated[
    AsyncSession, Depends(PGManager.session, scope="function")
]
