from os import getppid

from aredis_om import Field
from pydantic import BaseModel

from fastloom.cache.base import (
    BaseCache,
    BaseTenantSettingCache,
    HostTenantMapping,
)
from fastloom.cache.gate import RedisGuardGate
from fastloom.cache.settings import RedisSettings
from fastloom.settings.base import FastAPISettings, MonitoringSettings
from fastloom.tenant.settings import Configs
from fastloom.tenant.utils import SettingCacheSchema


class _Settings(FastAPISettings, MonitoringSettings, RedisSettings):
    ENVIRONMENT: str = "test"


class _PreDefinedPlainCache(BaseCache, index=True):
    item: str = Field(primary_key=True)

    class Meta:  # ty: ignore[incompatible-attribute-override]
        model_key_prefix = "pre_plain"


class _PreDefinedInheritedMetaCache(BaseCache, index=True):
    item: str = Field(primary_key=True)

    class Meta(BaseCache.Meta):
        model_key_prefix = "pre_inherited"


def test_setup_redis_scopes_all_cache_prefixes_by_project_name():
    settings = _Settings(PROJECT_NAME="my_service")

    configs = Configs.__new__(Configs)
    configs.general = settings
    configs.service_cls = _Settings
    configs.tenant_schema = SettingCacheSchema(BaseModel)

    with Configs.bound(configs):
        configs._setup_redis()

        assert BaseCache.Meta.global_key_prefix == "my_service:cache"
        assert BaseCache.Meta.index_name is None
        assert (
            BaseTenantSettingCache.Meta.global_key_prefix == "my_service:cache"
        )
        assert BaseTenantSettingCache.Meta.index_name is None

        assert HostTenantMapping.Meta.global_key_prefix == "my_service:cache"
        assert HostTenantMapping.Meta.model_key_prefix == "host_mapping"
        assert (
            HostTenantMapping.Meta.index_name
            == "my_service:cache:host_mapping:index"
        )

        assert (
            configs.tenant_schema.cache.Meta.global_key_prefix
            == "my_service:cache"
        )
        assert (
            configs.tenant_schema.cache.Meta.model_key_prefix
            == "tenant_settings"
        )
        assert (
            configs.tenant_schema.cache.Meta.index_name
            == "my_service:cache:tenant_settings:index"
        )

        assert (
            _PreDefinedPlainCache.Meta.index_name
            == "my_service:cache:pre_plain:index"
        )
        assert (
            _PreDefinedInheritedMetaCache.Meta.index_name
            == "my_service:cache:pre_inherited:index"
        )

        class _PostDefinedInheritedMetaCache(BaseCache, index=True):
            item: str = Field(primary_key=True)

            class Meta(BaseCache.Meta):
                model_key_prefix = "post_inherited"

        assert (
            _PostDefinedInheritedMetaCache.Meta.global_key_prefix
            == "my_service:cache"
        )
        assert (
            _PostDefinedInheritedMetaCache.Meta.index_name
            == "my_service:cache:post_inherited:index"
        )

        assert RedisGuardGate("bootstrap").key == "my_service:lock:bootstrap"
        assert (
            RedisGuardGate("tick_loop", scope_to_parent=True).key
            == f"my_service:lock:{getppid()}:tick_loop"
        )
