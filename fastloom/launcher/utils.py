import importlib.util
import logging
import os
import shutil
import signal
import sys
import tempfile
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
)
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from fastloom.launcher.schemas import App

SettingsCls = type[BaseModel]


def is_installed(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def _dynamic_import(name: str):
    if (cwd := Path.cwd()) not in sys.path:
        sys.path.insert(0, str(cwd))
    module_name = name
    module_path = Path.cwd() / f"{name}.py"

    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None:
        raise ImportError(f"Failed to import {module_name}, {module_path}")
    app_module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = app_module
    assert spec.loader is not None
    spec.loader.exec_module(app_module)
    return app_module


def get_app() -> "App":
    return _dynamic_import("app").app


@lru_cache
def _get_settings_module():
    return _dynamic_import("settings")


def get_settings_cls() -> SettingsCls:
    return _get_settings_module().Settings


def get_tenant_cls() -> SettingsCls:
    try:
        return _get_settings_module().TenantSettings
    except AttributeError:
        logging.debug("No TenantSettings Found In settings.py")
        return BaseModel


def setup_brokers() -> None:
    from fastloom.extras import AIO_PIKA_INSTALLED, CONFLUENT_KAFKA_INSTALLED
    from fastloom.launcher.settings import LauncherSettings
    from fastloom.monitoring import instrument_brokers
    from fastloom.observability.settings import ObservabilitySettings
    from fastloom.signals.kafka.depends import KafkaSubscriber
    from fastloom.signals.kafka.settings import (
        KafkaSettings,
        KafkaSubscriptable,
    )
    from fastloom.signals.rabbit.depends import (
        RabbitSubscriber,
        RabbitSubscriptable,
    )
    from fastloom.signals.rabbit.settings import RabbitmqSettings
    from fastloom.tenant.settings import Configs

    instrument_brokers(Configs[ObservabilitySettings].general)
    if isinstance(
        Configs[RabbitSubscriptable].general,
        RabbitmqSettings,
    ):
        RabbitSubscriber(Configs[RabbitSubscriptable].general)
    elif AIO_PIKA_INSTALLED:
        logging.warning("Settings Does Not Inherit from RabbitmqSettings")
    if isinstance(
        Configs[KafkaSubscriptable].general,
        KafkaSettings,
    ):
        debug = Configs[LauncherSettings].general.DEBUG
        KafkaSubscriber(
            Configs[KafkaSubscriptable].general,
            allow_auto_create_topics=debug,
        )
    elif CONFLUENT_KAFKA_INSTALLED:
        logging.warning("Settings Does Not Inherit from KafkaSettings")


_GRANIAN_PID_ENV = "FASTLOOM_GRANIAN_PID"
_RELOAD_DIR_ENV = "FASTLOOM_RELOAD_DIR"
_RELOAD_GEN_ENV = "FASTLOOM_RELOAD_GEN"

logger = logging.getLogger(__name__)


def reload_marker_path(reload_dir: str | Path, generation: int) -> Path:
    return Path(reload_dir) / f"gen-{generation}"


def configure_reload_hooks(server: Any, master_pid: int) -> Path:
    reload_dir = Path(tempfile.mkdtemp(prefix="fastloom-reload-"))
    generation = 0
    os.environ[_GRANIAN_PID_ENV] = str(master_pid)
    os.environ[_RELOAD_DIR_ENV] = str(reload_dir)
    os.environ[_RELOAD_GEN_ENV] = "0"

    @server.on_reload
    def _advance_reload_generation() -> None:
        nonlocal generation
        generation += 1
        os.environ[_RELOAD_GEN_ENV] = str(generation)
        if generation >= 2:
            reload_marker_path(reload_dir, generation - 2).unlink(
                missing_ok=True
            )

    @server.on_shutdown
    def _cleanup_reload_markers() -> None:
        shutil.rmtree(reload_dir, ignore_errors=True)

    return reload_dir


def reload_app() -> bool:
    try:
        pid = int(os.environ[_GRANIAN_PID_ENV])
        reload_dir = os.environ[_RELOAD_DIR_ENV]
        generation = int(os.environ.get(_RELOAD_GEN_ENV, "0"))
    except (KeyError, ValueError):
        return False
    if not reload_dir or pid != os.getppid():
        return False
    marker = reload_marker_path(reload_dir, generation)
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        logger.warning(
            "Failed to create reload marker %s; skipping SIGHUP",
            marker,
            exc_info=True,
        )
        return False
    os.close(fd)
    try:
        os.kill(pid, signal.SIGHUP)
    except BaseException:
        marker.unlink(missing_ok=True)
        raise
    return True


def combine_lifespans[AppT](
    *lifespans: Callable[
        [AppT], AbstractAsyncContextManager[Mapping[str, Any] | None]
    ],
) -> Callable[[AppT], AbstractAsyncContextManager[dict[str, Any]]]:
    """Combine multiple lifespans into a single lifespan.

    Useful when mounting FastMCP into FastAPI and you need to run
    both your app's lifespan and the MCP server's lifespan.

    Works with both FastAPI-style lifespans (yield None) and FastMCP-style
    lifespans (yield dict). Results are merged; later lifespans override
    earlier ones on key conflicts.

    Lifespans are entered in order and exited in reverse order (LIFO).

    Example:
        ```python
        from fastmcp import FastMCP
        from fastmcp.utilities.lifespan import combine_lifespans
        from fastapi import FastAPI

        mcp = FastMCP("Tools")
        mcp_app = mcp.http_app()

        app = FastAPI(lifespan=combine_lifespans(app_lifespan, mcp_app.lifespan))
        app.mount("/mcp", mcp_app)  # MCP endpoint at /mcp
        ```

    Args:
        *lifespans: Lifespan context manager factories to combine.

    Returns:
        A combined lifespan context manager factory.
    """  # noqa: E501

    @asynccontextmanager
    async def combined(app: AppT) -> AsyncGenerator[dict[str, Any]]:
        merged: dict[str, Any] = {}
        async with AsyncExitStack() as stack:
            for ls in lifespans:
                result = await stack.enter_async_context(ls(app))
                if result is not None:
                    merged.update(result)
            yield merged

    return combined
