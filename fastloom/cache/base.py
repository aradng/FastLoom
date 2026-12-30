from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aredis_om import Field, JsonModel
else:
    try:
        from aredis_om import Field, JsonModel
    except ImportError:
        from pydantic import BaseModel, Field

        class JsonModel(BaseModel):
            def __init_subclass__(cls, **kwargs: object) -> None:
                super().__init_subclass__()


_UNSET: Any = object()


class BaseCache(JsonModel):
    class Meta:
        global_key_prefix: str = "cache"
        model_key_prefix: str = "base"
        index_name: str | None = None
        database: Any = None

    @property
    async def invalidate(self):
        return await self.expire(0)


BaseCache.Meta.index_name = None


class BaseTenantSettingCache(BaseCache):
    id: str = Field(primary_key=True)


BaseTenantSettingCache.Meta.index_name = None


class HostTenantMapping(BaseCache, index=True):
    host: str = Field(primary_key=True)
    tenant: str = Field(index=True)

    class Meta(BaseCache.Meta):
        model_key_prefix = "host_mapping"


def rewrite_cache_meta(
    cls: type[BaseCache],
    *,
    database: Any = _UNSET,
    global_key_prefix: str | None = None,
    model_key_prefix: str | None = None,
) -> None:
    meta = cls.Meta
    if database is not _UNSET:
        meta.database = database
    if global_key_prefix is not None:
        meta.global_key_prefix = global_key_prefix
    if model_key_prefix is not None:
        meta.model_key_prefix = model_key_prefix
    if (
        (global_key_prefix is not None or model_key_prefix is not None)
        and meta.index_name is not None
        and meta.model_key_prefix
    ):
        meta.index_name = (
            f"{meta.global_key_prefix}:{meta.model_key_prefix}:index"
            if meta.global_key_prefix
            else f"{meta.model_key_prefix}:index"
        )
    for subclass in cls.__subclasses__():
        rewrite_cache_meta(
            subclass,
            database=database,
            global_key_prefix=global_key_prefix,
            model_key_prefix=model_key_prefix,
        )
