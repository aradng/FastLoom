from __future__ import annotations

from collections.abc import Callable, Coroutine
from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from faststream.rabbit.fastapi import RabbitRouter


class RabbitConnectionError(Exception): ...


async def check_rabbit_connection(router: RabbitRouter) -> None:
    try:
        ok = await router.broker.ping(timeout=5)
    except Exception as er:
        raise RabbitConnectionError(f"RabbitMQ connection error: {er}") from er
    if not ok:
        raise RabbitConnectionError("RabbitMQ broker did not respond to ping")


def get_healthcheck(
    router: RabbitRouter,
) -> Callable[[], Coroutine[Any, Any, None]]:
    return partial(check_rabbit_connection, router=router)
