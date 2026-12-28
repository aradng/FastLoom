from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from fastloom.db.sql.manager import CHManager, PGManager
from fastloom.db.sql.settings import ClickHouseSettings, PostgresSettings
from fastloom.tenant.settings import Configs


@asynccontextmanager
async def pg_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    async with PGManager.lifespan(Configs[PostgresSettings].general):
        yield


@asynccontextmanager
async def ch_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    async with CHManager.lifespan(Configs[ClickHouseSettings].general):
        yield
