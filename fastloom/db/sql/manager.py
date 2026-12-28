from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Self

import logfire
from fastapi import Depends
from pydantic import BaseModel
from starlette.types import Lifespan

from fastloom.credentials import CredentialProvider, resolve_credentials
from fastloom.db.sql.settings import PostgresSettings
from fastloom.extras import OTEL_SQLALCHEMY_INSTALLED, SQLALCHEMY_INSTALLED
from fastloom.meta import BoundSingleton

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
    _credentials: CredentialProvider | None
    _owns_credentials: bool
    _injected_credentials: CredentialProvider | None

    def __init__(
        self,
        settings: T,
        *,
        credentials: CredentialProvider | None = None,
    ) -> None:
        self.settings = settings
        self._credentials = None
        self._owns_credentials = False
        self._injected_credentials = credentials
        try:
            engine = self.get_engine()
            if credentials is not None and self._credentials is None:
                self.attach_credentials(engine, credentials)
            self.get_session_factory()
            self.instrument()
        except BaseException:
            if self._credentials is not None and self._owns_credentials:
                self._credentials.close_sync()
                self._credentials = None
            raise
        super().__init__()

    @abstractmethod
    def get_engine(self) -> AsyncEngine:
        raise NotImplementedError

    def attach_credentials(
        self,
        engine: AsyncEngine,
        credentials: CredentialProvider | BaseModel,
        *,
        pool_recycle: int | None = None,
        user_param: str = "user",
        password_param: str = "password",
    ) -> CredentialProvider:
        if self._credentials is not None:
            raise RuntimeError(
                "A credential provider is already attached to this manager"
            )
        source: CredentialProvider | BaseModel = (
            self._injected_credentials
            if self._injected_credentials is not None
            else credentials
        )
        resolved_recycle = (
            pool_recycle
            if pool_recycle is not None
            else getattr(engine.sync_engine.pool, "_recycle", None)
        )
        owns = not isinstance(source, CredentialProvider)
        provider = resolve_credentials(source, pool_recycle=resolved_recycle)

        @event.listens_for(engine.sync_engine, "do_connect")
        def _inject_credentials(
            dialect: Dialect,
            _conn_rec: ConnectionPoolEntry,
            cargs: Sequence[Any],  # NOTE: DBAPI positional args
            cparams: dict[str, Any],  # NOTE: DBAPI connect kwargs
        ) -> Any:
            creds = await_only(provider.get_credentials_async())
            cparams[user_param], cparams[password_param] = creds
            try:
                return dialect.connect(*cargs, **cparams)
            except Exception:
                refreshed = await_only(provider.on_auth_error(*creds))
                if refreshed is None:
                    raise
                cparams[user_param], cparams[password_param] = refreshed
                return dialect.connect(*cargs, **cparams)

        self._credentials = provider
        self._owns_credentials = owns
        return provider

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
        provider = instance._credentials
        owns = instance._owns_credentials
        instance._credentials = None
        instance._owns_credentials = False
        try:
            await instance.engine.dispose()
        finally:
            if cls._self is instance:
                cls.unbind()
            if owns and provider is not None:
                await provider.close()

    @classmethod
    @asynccontextmanager
    async def lifespan(
        cls,
        settings: T,
        *,
        credentials: CredentialProvider | None = None,
    ) -> AsyncGenerator[Self]:
        instance = cls(settings, credentials=credentials)
        try:
            yield instance
        finally:
            await cls.close()

    @classmethod
    def app_lifespan(
        cls,
        settings: T,
        *,
        credentials: CredentialProvider | None = None,
    ) -> Lifespan[Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            async with cls.lifespan(settings, credentials=credentials):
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
        if self.settings.POSTGRES_VAULT is not None:
            self.attach_credentials(engine, self.settings.POSTGRES_VAULT)
        self.engine = engine
        return self.engine


type PGSession = Annotated[
    AsyncSession, Depends(PGManager.session, scope="function")
]
