from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from fastloom.db.sql.manager import PGManager
from fastloom.db.sql.settings import PostgresSettings
from fastloom.tenant.settings import Configs


@asynccontextmanager
async def pg_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    async with PGManager.lifespan(Configs[PostgresSettings].general):
        yield
