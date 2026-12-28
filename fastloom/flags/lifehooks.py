from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Self

from fastapi import FastAPI
from starlette.types import Lifespan

from fastloom.auth import Claims
from fastloom.extras import UNLEASH_INSTALLED
from fastloom.flags.settings import UnleashMode, UnleashSettings
from fastloom.meta import BoundSingleton
from fastloom.settings.base import ProjectSettings
from fastloom.tenant import Tenant
from fastloom.tenant.settings import Configs

if TYPE_CHECKING or UNLEASH_INSTALLED:
    from UnleashClient import UnleashClient
    from UnleashClient.config import (
        MetricsOptions,
        PollingOptions,
        StreamingOptions,
    )


class UnleashHandler(BoundSingleton):
    enabled: bool = False
    client: UnleashClient

    def __init__(
        self,
        settings: UnleashSettings,
        *,
        app_name: str | None = None,
    ) -> None:
        self.enabled = False
        if not settings.UNLEASH_ENABLED:
            super().__init__()
            return
        if not UNLEASH_INSTALLED:
            raise RuntimeError(
                "UNLEASH_ENABLED is True but UnleashClient is not installed; "
                "install fastloom[unleash]"
            )
        mode = (
            StreamingOptions()
            if settings.UNLEASH_MODE == UnleashMode.STREAMING
            else PollingOptions(
                interval=settings.UNLEASH_REFRESH_INTERVAL,
                project_name=settings.UNLEASH_PROJECT_NAME,
            )
        )
        client = UnleashClient(
            url=str(settings.UNLEASH_URL),
            app_name=settings.UNLEASH_APP_NAME or app_name or "fastloom",
            api_key=settings.UNLEASH_API_TOKEN,
            mode=mode,
            metrics=MetricsOptions(
                interval=settings.UNLEASH_METRICS_INTERVAL,
                disabled=settings.UNLEASH_METRICS_DISABLED,
            ),
        )
        client.initialize_client()
        self.client = client
        self.enabled = True
        super().__init__()

    @classmethod
    def _build_context(
        cls,
        extra: Mapping[str, Any] | None = None,  # NOTE: Unleash context dict
        *,
        use_ambient_context: bool = True,
    ) -> dict[str, Any]:
        ctx: dict[str, Any] = {}
        properties: dict[str, Any] = {}
        if use_ambient_context:
            if (claims := Claims.get(None)) is not None:
                ctx["userId"] = str(claims.id)
                properties["email"] = claims.email
                if claims.roles:
                    properties["roles"] = ",".join(claims.roles)
                if claims.organization is not None:
                    properties["organization"] = str(claims.organization.id)
                    properties["organizationName"] = claims.organization.name
            if (tenant := Tenant.get(None)) is not None:
                properties["tenant"] = tenant
        if extra is not None:
            for key, value in extra.items():
                if key == "properties" and isinstance(value, Mapping):
                    properties.update(value)
                else:
                    ctx[key] = value
        if properties:
            ctx["properties"] = properties
        return ctx

    @classmethod
    def is_enabled(
        cls,
        feature: str,
        *,
        context: Mapping[str, Any] | None = None,
        default: bool = False,
        use_ambient_context: bool = True,
    ) -> bool:
        if not cls.enabled:
            return default
        return cls.client.is_enabled(
            feature,
            cls._build_context(
                context, use_ambient_context=use_ambient_context
            ),
            fallback_function=lambda _name, _ctx: default,
        )

    @classmethod
    def get_variant(
        cls,
        feature: str,
        *,
        context: Mapping[str, Any] | None = None,
        use_ambient_context: bool = True,
    ) -> dict[str, Any]:  # NOTE: Unleash variant payload
        if not cls.enabled:
            return {"name": "disabled", "enabled": False}
        return cls.client.get_variant(
            feature,
            cls._build_context(
                context, use_ambient_context=use_ambient_context
            ),
        )

    @classmethod
    def close(cls) -> None:
        if cls._self is not None:
            try:
                if cls.enabled:
                    cls.client.destroy()
            finally:
                cls.unbind()

    @classmethod
    @asynccontextmanager
    async def lifespan(
        cls,
        settings: UnleashSettings,
        *,
        app_name: str | None = None,
    ) -> AsyncGenerator[Self]:
        instance = cls(settings, app_name=app_name)
        try:
            yield instance
        finally:
            cls.close()

    @classmethod
    def app_lifespan(
        cls,
        settings: UnleashSettings,
        *,
        app_name: str | None = None,
    ) -> Lifespan[Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncGenerator[None]:
            async with cls.lifespan(settings, app_name=app_name):
                yield

        return _lifespan


@asynccontextmanager
async def unleash_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    project_name = (
        Configs[ProjectSettings].general.PROJECT_NAME
        if isinstance(Configs[ProjectSettings].general, ProjectSettings)
        else None
    )
    async with UnleashHandler.lifespan(
        Configs[UnleashSettings].general, app_name=project_name
    ):
        yield
