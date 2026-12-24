from gettext import gettext as _
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from fastloom.constants import (
    RELOAD_PATH,
    TENANT_SCHEMA_PATH,
    TENANT_SETTINGS_PATH,
)
from fastloom.i18n.base import DoesNotExist
from fastloom.launcher.settings import LauncherSettings
from fastloom.launcher.utils import reload_app
from fastloom.settings.base import FastAPISettings
from fastloom.tenant.depends import TenantNotFound
from fastloom.tenant.settings import ConfigAlias as Configs


def init_settings_endpoints(
    app: FastAPI,
    configs: type[Configs[Any]],
) -> None:
    router = APIRouter()

    @router.get(TENANT_SCHEMA_PATH)
    async def get_tenant_schema() -> dict[str, Any]:
        return configs.tenant_schema.get_schema()

    @router.get(TENANT_SETTINGS_PATH)
    async def get_tenant_settings(tenant: str):
        try:
            return await configs.self[tenant]
        except TenantNotFound as e:
            raise DoesNotExist(_("Tenant")) from e

    @router.post(TENANT_SETTINGS_PATH)
    async def set_tenant_settings(setting: dict[str, Any], tenant: str):
        old_doc = (
            old_doc.model_dump()
            if (old_doc := await configs.tenant_schema.document.get(tenant))
            is not None
            else {}
        )
        try:
            doc = configs.tenant_schema.document.model_validate(
                old_doc | setting | {"id": tenant}
            )
            configs.tenant_schema.validate(doc)
            # ^check if its valid with current default configs
        except ValidationError as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": _("Invalid tenant settings"),
                    "errors": e.errors(),
                },
            ) from e
        await doc.save()
        await configs.tenant_schema.cache.delete(tenant)
        # ^invalidate cache

    @router.get(RELOAD_PATH)
    async def reload_endpoint() -> JSONResponse:
        reload_app()
        return JSONResponse(content={"status": "ok"})

    app.include_router(router, tags=["System"])
    if Configs[LauncherSettings].general.SETTINGS_PUBLIC:  # type: ignore[misc]
        app.include_router(
            router,
            prefix=Configs[FastAPISettings].general.API_PREFIX,  # type: ignore[misc]
            tags=["System"],
        )
