from __future__ import annotations

import asyncio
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
    from sqlalchemy.util import await_only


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


_PG_AUTH_SQLSTATES = frozenset({"28P01", "28000"})


def _is_pg_auth_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        code = getattr(cur, "sqlstate", None) or getattr(cur, "pgcode", None)
        if code in _PG_AUTH_SQLSTATES:
            return True
        msg = str(cur).lower()
        if "password authentication failed" in msg or (
            type(cur).__name__ == "ProtocolViolationError"
            and "authentication failed" in msg
        ):
            return True
        for attr in ("orig", "__cause__", "__context__"):
            nxt = getattr(cur, attr, None)
            if isinstance(nxt, BaseException):
                stack.append(nxt)
    return False


class PGManager(SQLAlchemyManager[PostgresSettings]):
    _vault_lease: VaultDatabaseLease | None = None

    def get_engine(self) -> AsyncEngine:
        if hasattr(self, "engine"):
            return self.engine
        if (
            self.settings.POSTGRES_VAULT_ROLE is not None
            and not VaultHandler.enabled
        ):
            raise RuntimeError(
                "POSTGRES_VAULT_ROLE is set but Vault is not enabled "
                "(set VAULT_ADDR)"
            )
        engine = create_async_engine(
            self.settings.POSTGRES_DSN,
            echo=False,
            pool_size=self.settings.POSTGRES_POOL_SIZE,
            max_overflow=self.settings.POSTGRES_MAX_OVERFLOW,
            pool_timeout=self.settings.POSTGRES_POOL_TIMEOUT,
            pool_recycle=self.settings.POSTGRES_POOL_RECYCLE,
            pool_pre_ping=self.settings.POSTGRES_POOL_PRE_PING,
        )
        lease: VaultDatabaseLease | None = None
        if self.settings.POSTGRES_VAULT_ROLE is not None:
            lease = VaultDatabaseLease(
                self.settings.POSTGRES_VAULT_ROLE,
                static=self.settings.POSTGRES_VAULT_STATIC,
                pool_recycle=self.settings.POSTGRES_POOL_RECYCLE,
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
                    creds = await_only(
                        asyncio.to_thread(lease.get_credentials)
                    )
                cparams["user"], cparams["password"] = creds
                try:
                    return dialect.connect(*cargs, **cparams)
                except Exception as exc:
                    if not _is_pg_auth_error(exc):
                        raise
                    refreshed = await_only(
                        asyncio.to_thread(
                            lease.refresh_after_auth_failure, *creds
                        )
                    )
                    if refreshed is None:
                        raise
                    cparams["user"], cparams["password"] = refreshed
                    return dialect.connect(*cargs, **cparams)

        self._vault_lease = lease
        self.engine = engine
        return self.engine

    @classmethod
    async def close(cls) -> None:
        if cls._self is None:
            return
        lease = cls._vault_lease
        try:
            await super().close()
        finally:
            if lease is not None:
                await lease.revoke()


type PGSession = Annotated[
    AsyncSession, Depends(PGManager.session, scope="function")
]
