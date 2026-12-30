from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from contextlib import suppress
from types import new_class
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Generic,
    cast,
    overload,
)

from pydantic import BaseModel, StringConstraints, create_model
from typing_extensions import TypeVar

from fastloom.auth.depends import (
    JWTAuth,
    OptionalJWTAuth,
)
from fastloom.cache.base import BaseCache, rewrite_cache_meta
from fastloom.cache.lifehooks import RedisHandler
from fastloom.db.signals import BaseDocumentSignal

if TYPE_CHECKING:
    from aredis_om.model.model import NotFoundError

    from fastloom.db.schemas import BaseTenantSettingsDocument
else:
    try:
        from fastloom.db.schemas import BaseTenantSettingsDocument
    except ImportError:
        BaseTenantSettingsDocument = BaseModel

    try:
        from aredis_om.model.model import NotFoundError
    except ImportError:
        NotFoundError = Exception

from fastloom.cache.settings import RedisSettings
from fastloom.db.settings import MongoSettings
from fastloom.meta import BoundAttr, BoundSingleton
from fastloom.settings.base import MonitoringSettings
from fastloom.tenant.depends import (
    BaseGetFrom,
    ContextSource,
    HeaderSource,
    OptionalTokenHeaderSource,
    PathSource,
    TenantDependancySelector,
    TenantNotFound,
    TokenBodySource,
    TokenHeaderSource,
)
from fastloom.tenant.protocols import TenantHostSchema, TenantNameSchema
from fastloom.tenant.utils import (
    DEFAULT_CONFIG_KEY,
    SettingCacheSchema,
    load_settings,
)
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.settings import VaultSettings

TenantName = Annotated[str, StringConstraints(strip_whitespace=True)]
TenantMapping = MutableMapping[TenantName, TenantNameSchema]
TenantMappingWithHosts = MutableMapping[TenantName, TenantHostSchema]


class GetSettingsFrom[V: BaseModel](BaseGetFrom):
    async def _item_getter(self, tenant: str) -> V:
        return await Configs[BaseModel, V].self.get(tenant)


T = TypeVar("T", bound=BaseModel)
V = TypeVar("V", bound=BaseModel, default=BaseModel)


class Configs(BoundSingleton, Generic[T, V]):
    settings: BoundAttr[MutableMapping[str, T]] = BoundAttr()
    general: BoundAttr[T] = BoundAttr()
    from_: BoundAttr[TenantDependancySelector[T]] = BoundAttr()
    settings_from: BoundAttr[GetSettingsFrom[V]] = BoundAttr()
    auth: JWTAuth
    optional_auth: OptionalJWTAuth
    documents_enabled: bool = False
    cache_enabled: bool = False
    service_cls: BoundAttr[type[T]] = BoundAttr()
    tenant_cls: BoundAttr[type[V]] = BoundAttr()
    tenant_schema: BoundAttr[SettingCacheSchema[V]] = BoundAttr()

    @overload
    @classmethod
    def handle[S: BaseModel](
        cls, service_cls: type[S]
    ) -> Configs[S, BaseModel]: ...

    @overload
    @classmethod
    def handle[S: BaseModel, U: BaseModel](
        cls, service_cls: type[S], tenant_cls: type[U]
    ) -> Configs[S, U]: ...

    @classmethod
    def handle(
        cls,
        service_cls: type[BaseModel],
        tenant_cls: type[BaseModel] = BaseModel,
    ) -> Configs[Any, Any]:
        handle = cast(Configs[Any, Any], cls.__new__(cls))
        handle.service_cls = service_cls
        handle.tenant_cls = tenant_cls
        return handle

    def __call__(
        self,
        service_cls: type[T] | None = None,
        tenant_cls: type[V] | None = None,
    ) -> Configs[T, V]:
        return Configs(
            service_cls if service_cls is not None else self.service_cls,
            tenant_cls if tenant_cls is not None else self.tenant_cls,
        )

    def __init__(
        self,
        service_cls: type[T],
        tenant_cls: type[V],
    ) -> None:
        if type(self)._self is not None:
            return
        self.documents_enabled = False
        self.cache_enabled = False
        self.tenant_cls = tenant_cls
        self.service_cls = service_cls
        self.tenant_schema = SettingCacheSchema(self.tenant_cls)
        vault_secrets = self._setup_vault()
        self._load_settings_yaml(vault_secrets)
        self._load_tenant_yaml(vault_secrets)
        self.from_ = self._from_()
        self.settings_from = GetSettingsFrom[V](self.from_)
        self.auth = self._auth()
        self.optional_auth = self._optional_auth()
        self._setup_mongo()
        self._setup_redis()
        super().__init__()

    def _setup_mongo(self):
        if not issubclass(self.service_cls, MongoSettings):
            return

        self.documents_enabled = True

        if isinstance(self.general, MonitoringSettings):
            BaseDocumentSignal._PROJECT_NAME = self.general.PROJECT_NAME

    def _setup_redis(self):
        if not isinstance(self.general, RedisSettings):
            return

        handler = RedisHandler(self.general)
        self.cache_enabled = handler.enabled

        rewrite_cache_meta(BaseCache, database=handler.redis)

        if isinstance(self.general, MonitoringSettings):
            cache_prefix = f"{self.general.PROJECT_NAME}:cache"
            rewrite_cache_meta(BaseCache, global_key_prefix=cache_prefix)
            rewrite_cache_meta(
                self.tenant_schema.cache, model_key_prefix="tenant_settings"
            )

    def _setup_vault(self) -> dict[str, Any]:
        if not issubclass(self.service_cls, VaultSettings):
            return {}
        vault_model = create_model(  # ty: ignore[no-matching-overload]
            f"{self.service_cls.__name__}VaultSettings",
            __base__=VaultSettings,
            **{
                name: (
                    self.service_cls.model_fields[name].annotation,
                    self.service_cls.model_fields[name]._copy(),
                )
                for name in VaultSettings.model_fields
                if name in self.service_cls.model_fields
            },
        )
        vault_settings = load_settings(
            vault_model, defaults_only=True, resolve_vault=False
        )[DEFAULT_CONFIG_KEY]
        VaultHandler(vault_settings)
        if (
            VaultHandler.enabled
            and vault_settings.VAULT_SECRET_PATH is not None
        ):
            return VaultHandler.read_secret(
                vault_settings.VAULT_SECRET_PATH, cached=True
            )
        return {}

    def _load_settings_yaml(
        self, defaults_overlay: Mapping[str, Any] | None = None
    ):
        self.settings = load_settings(
            cast(
                type[T],
                new_class(
                    "_SettingsWithTenants",
                    (self.service_cls, self.tenant_cls),
                ),
            ),
            defaults_overlay=defaults_overlay,
        )
        # ^backward compatibility
        self.general = self.service_cls.model_validate(
            load_settings(
                self.service_cls,
                defaults_only=True,
                defaults_overlay=defaults_overlay,
            )[DEFAULT_CONFIG_KEY],
            from_attributes=True,
            extra="ignore",
        )

    def _load_tenant_yaml(
        self,
        defaults_overlay: Mapping[str, Any] | None = None,
    ):
        self.tenant_schema.config_default = load_settings(
            settings_cls=self.tenant_schema.config,
            defaults_only=True,
            defaults_overlay=defaults_overlay,
        )[DEFAULT_CONFIG_KEY].model_dump()

    def _from_(self) -> TenantDependancySelector[T]:
        return TenantDependancySelector[T](
            settings=self.settings,
            general=self.general,
            source_clses=(
                TokenHeaderSource,
                PathSource,
                HeaderSource,
                ContextSource,
                TokenBodySource,
                OptionalTokenHeaderSource,
            ),
        )

    def _auth(self) -> JWTAuth:
        return JWTAuth(self.general)  # ty: ignore[invalid-argument-type]

    def _optional_auth(self) -> OptionalJWTAuth:
        return OptionalJWTAuth(
            self.general  # ty: ignore[invalid-argument-type]
        )

    def __getitem__(self, tenant: str):  # farming keks
        return self.get(tenant)

    async def get(self, tenant: str) -> V:
        if self.cache_enabled:
            with suppress(NotFoundError):
                return self.tenant_schema.validate(
                    await self.tenant_schema.cache.get(tenant),
                )
        if self.documents_enabled:
            result = await self.tenant_schema.document.get(tenant)
            if result is not None:
                if self.cache_enabled:
                    await self.tenant_schema.cache.model_validate(
                        result.model_dump()
                    ).save()
                    # ^save in cache for better access time
                return self.tenant_schema.validate(result)
        if tenant in self.settings:
            return self.tenant_schema.model.model_validate(
                self.settings[tenant].model_dump()
            )
        raise TenantNotFound(tenant)

    def __setitem__(self, tenant: str, value: V):  # farming lels
        return self.set(tenant, value)

    async def set(self, tenant: str, value: V):
        # strip defaults before saving
        stripped = self.tenant_schema.strip_defaults(value) | {"id": tenant}
        if self.cache_enabled:
            await self.tenant_schema.cache.model_validate(stripped).save()
        if self.documents_enabled:
            await self.tenant_schema.document.model_validate(stripped).save()


ConfigAlias = Configs[T, BaseModel]
