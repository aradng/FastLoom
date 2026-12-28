from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Self

from fastapi import FastAPI
from starlette.types import Lifespan

from fastloom.auth import Claims
from fastloom.extras import UNLEASH_INSTALLED
from fastloom.flags.schemas import UnleashContext, UnleashVariant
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
        assert settings.UNLEASH_URL is not None
        resolved_app_name = (
            settings.UNLEASH_APP_NAME
            if settings.UNLEASH_APP_NAME is not None
            else (app_name if app_name is not None else "fastloom")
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
            url=settings.UNLEASH_URL,
            app_name=resolved_app_name,
            api_key=settings.UNLEASH_API_TOKEN,
            mode=mode,
            metrics=MetricsOptions(
                interval=settings.UNLEASH_METRICS_INTERVAL,
                disabled=settings.UNLEASH_METRICS_DISABLED,
            ),
        )
        try:
            client.initialize_client()
        except BaseException:
            client.destroy()
            raise
        self.client = client
        self.enabled = True
        super().__init__()

    @staticmethod
    def _ambient_context(
        ctx_fields: dict[str, Any],  # NOTE: Unleash context fields
        properties: dict[str, str],
    ) -> None:
        if (claims := Claims.get(None)) is not None:
            ctx_fields["user_id"] = str(claims.id)
            properties["email"] = claims.email
            if claims.roles:
                properties["roles"] = ",".join(claims.roles)
            if (org := claims.organization) is not None:
                properties["organization"] = str(org.id)
                properties["organizationName"] = org.name
        if (tenant := Tenant.get(None)) is not None:
            properties["tenant"] = tenant

    @staticmethod
    def _merge_extra(
        extra: UnleashContext | Mapping[str, Any],  # NOTE: wire context
        ctx_fields: dict[str, Any],
        properties: dict[str, str],
    ) -> None:
        items = (
            extra.to_unleash_dict().items()
            if isinstance(extra, UnleashContext)
            else extra.items()
        )
        for key, value in items:
            if key == "properties":
                if value is None:
                    continue
                if not isinstance(value, Mapping):
                    raise TypeError(
                        "Unleash context 'properties' must be a mapping"
                    )
                properties.update({str(k): str(v) for k, v in value.items()})
            elif key == "userId":
                ctx_fields["user_id"] = value
            else:
                ctx_fields[key] = value

    @classmethod
    def _build_context(
        cls,
        extra: UnleashContext | Mapping[str, Any] | None = None,  # NOTE: wire
        *,
        use_ambient_context: bool = True,
    ) -> dict[str, Any]:  # NOTE: Unleash SDK context dict
        ctx_fields: dict[str, Any] = {}
        properties: dict[str, str] = {}
        if use_ambient_context:
            cls._ambient_context(ctx_fields, properties)
        if extra is not None:
            cls._merge_extra(extra, ctx_fields, properties)
        return UnleashContext(
            **ctx_fields, properties=properties
        ).to_unleash_dict()

    @classmethod
    def is_enabled(
        cls,
        feature: str,
        *,
        context: UnleashContext | Mapping[str, Any] | None = None,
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
        context: UnleashContext | Mapping[str, Any] | None = None,
        use_ambient_context: bool = True,
    ) -> UnleashVariant:
        if not cls.enabled:
            return UnleashVariant()
        raw = cls.client.get_variant(
            feature,
            cls._build_context(
                context, use_ambient_context=use_ambient_context
            ),
        )
        return UnleashVariant.model_validate(raw)

    @classmethod
    def close(cls) -> None:
        instance = cls._self
        if instance is None:
            return
        cls.unbind()
        if instance.enabled:
            instance.client.destroy()

    @classmethod
    @asynccontextmanager
    async def lifespan(
        cls,
        settings: UnleashSettings,
        *,
        app_name: str | None = None,
    ) -> AsyncGenerator[Self]:
        instance = await asyncio.to_thread(cls, settings, app_name=app_name)
        try:
            yield instance
        finally:
            await asyncio.to_thread(cls.close)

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
    settings = Configs[UnleashSettings].general
    async with UnleashHandler.lifespan(
        settings,
        app_name=(
            settings.PROJECT_NAME
            if isinstance(settings, ProjectSettings)
            else None
        ),
    ):
        yield
