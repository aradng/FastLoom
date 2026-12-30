from typing import TYPE_CHECKING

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


class BaseCache(JsonModel):
    class Meta:
        global_key_prefix = "cache"
        model_key_prefix = "base"
        # ^should be overriden in sub

    @property
    async def invalidate(self):
        return await self.expire(0)


# Abstract bases are never indexed, but aredis_om snapshots Meta.index_name
# onto every JsonModel class at definition time. Clear it so subclasses that
# inherit `class Meta(BaseCache.Meta)` compute their own index_name instead of
# inheriting `cache:base:index`.
if hasattr(BaseCache.Meta, "index_name"):
    BaseCache.Meta.index_name = None


class BaseTenantSettingCache(BaseCache):
    id: str = Field(primary_key=True)


if hasattr(BaseTenantSettingCache.Meta, "index_name"):
    BaseTenantSettingCache.Meta.index_name = None


class HostTenantMapping(BaseCache, index=True):
    host: str = Field(primary_key=True)
    tenant: str = Field(index=True)

    class Meta(BaseCache.Meta):
        model_key_prefix = "host_mapping"


def rewrite_cache_meta(cls: type[BaseCache], **meta_fields: object) -> None:
    # NOTE: recurses into every subclass, however deep or however
    # late-defined — aredis_om snapshots Meta.global_key_prefix and
    # Meta.index_name onto each subclass at class-definition time rather than
    # looking them up dynamically, so a plain assignment on BaseCache only
    # reaches subclasses defined after this call, not ones already imported
    # (e.g. HostTenantMapping, tenant_schema.cache, or models imported before
    # Configs.__init__).
    for name, value in meta_fields.items():
        setattr(cls.Meta, name, value)
    if (
        "global_key_prefix" in meta_fields or "model_key_prefix" in meta_fields
    ) and getattr(cls.Meta, "index_name", None) is not None:
        global_prefix = getattr(cls.Meta, "global_key_prefix", "")
        model_prefix = getattr(cls.Meta, "model_key_prefix", "")
        if model_prefix:
            cls.Meta.index_name = (
                f"{global_prefix}:{model_prefix}:index"
                if global_prefix
                else f"{model_prefix}:index"
            )
    for subclass in cls.__subclasses__():
        rewrite_cache_meta(subclass, **meta_fields)
