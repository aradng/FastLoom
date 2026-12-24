from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import JSONResponse

from fastloom.constants import HEALTHCHECK_PATH


def init_healthcheck(
    app: FastAPI,
    healthcheck_handlers: list[Callable[[], Coroutine[Any, Any, None]]],
    prefix: str = "",
) -> None:
    router = APIRouter()

    @router.get(HEALTHCHECK_PATH)
    async def healthcheck_endpoint() -> JSONResponse:
        try:
            for handler in healthcheck_handlers:
                await handler()

        except Exception as e:
            raise HTTPException(status_code=503, detail=str(e)) from e

        return JSONResponse(content={"status": "ok"})

    app.include_router(
        router,
        tags=["Healthcheck"],
        include_in_schema=prefix == "",
    )
    if prefix != "":
        app.include_router(router, prefix=prefix, tags=["Healthcheck"])
