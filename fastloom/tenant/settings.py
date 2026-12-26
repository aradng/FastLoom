from collections.abc import MutableMapping
from contextlib import suppress
from types import new_class
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Generic,
    cast,
    overload,
)

from pydantic import BaseModel, StringConstraints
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
from fastloom.meta import Token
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

TenantName = Annotated[str, StringConstraints(strip_whitespace=True)]
TenantMapping = MutableMapping[TenantName, TenantNameSchema]
TenantMappingWithHosts = MutableMapping[TenantName, TenantHostSchema]


class GetSettingsFrom[V: BaseModel](BaseGetFrom):
    async def _item_getter(self, tenant: str) -> V:
        return await Configs[BaseModel, V].self.get(tenant)


T = TypeVar("T", bound=BaseModel)
V = TypeVar("V", bound=BaseModel, default=BaseModel)

_MISSING = object()


class _BoundAttr[A]:
    name: str
    default: Any

    def __init__(self, default: Any = _MISSING) -> None:
        self.default = default

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, instance: Any, owner: Any) -> A:
        target = instance if instance is not None else owner._require_bound()
        if self.name in target.__dict__:
            return target.__dict__[self.name]
        if self.default is not _MISSING:
            return self.default
        raise AttributeError(self.name)

    def __set__(self, instance: Any, value: A) -> None:
        instance.__dict__[self.name] = value


class _ConfigsSelf:
    def __get__[C: "Configs[Any, Any]"](
        self, instance: C | None, owner: type[C]
    ) -> C:
        return (
            instance
            if instance is not None
            else cast(C, owner._require_bound())
        )


class ConfigsHandle(Generic[T, V]):
    def __init__(
        self,
        service_cls: type[T],
        tenant_cls: type[V],
    ) -> None:
        self.service_cls = service_cls
        self.tenant_cls = tenant_cls

    def __call__(
        self,
        service_cls: type[T] | None = None,
        tenant_cls: type[V] | None = None,
    ) -> "Configs[T, V]":
        return Configs(
            service_cls if service_cls is not None else self.service_cls,
            tenant_cls if tenant_cls is not None else self.tenant_cls,
        )

    @property
    def self(self) -> "Configs[T, V]":
        return cast("Configs[T, V]", Configs._require_bound())

    @property
    def general(self) -> T:
        return self.self.general

    @property
    def settings(self) -> MutableMapping[str, T]:
        return self.self.settings

    @property
    def from_(self) -> TenantDependancySelector[T]:
        return self.self.from_

    @property
    def settings_from(self) -> GetSettingsFrom[V]:
        return self.self.settings_from

    @property
    def auth(self) -> JWTAuth:
        return self.self.auth

    @property
    def optional_auth(self) -> OptionalJWTAuth:
        return self.self.optional_auth

    @property
    def documents_enabled(self) -> bool:
        return self.self.documents_enabled

    @property
    def cache_enabled(self) -> bool:
        return self.self.cache_enabled

    @property
    def tenant_schema(self) -> SettingCacheSchema[V]:
        return self.self.tenant_schema

    def __getitem__(self, tenant: str):
        return self.self.get(tenant)

    async def get(self, tenant: str) -> V:
        return await self.self.get(tenant)

    def __setitem__(self, tenant: str, value: V):
        return self.self.set(tenant, value)

    async def set(self, tenant: str, value: V) -> None:
        await self.self.set(tenant, value)

    def bind(
        self, instance: "Configs[T, V]"
    ) -> Token["Configs[Any, Any] | None"]:
        return Configs.bind(instance)

    def unbind(self) -> Token["Configs[Any, Any] | None"]:
        return Configs.unbind()

    def reset(self, token: Token["Configs[Any, Any] | None"]) -> None:
        Configs.reset(token)


class Configs(Generic[T, V]):
    _self: ClassVar["Configs[Any, Any] | None"] = None

    self: _ConfigsSelf = _ConfigsSelf()
    settings: _BoundAttr[MutableMapping[str, T]] = _BoundAttr()
    general: _BoundAttr[T] = _BoundAttr()
    from_: _BoundAttr[TenantDependancySelector[T]] = _BoundAttr()
    settings_from: _BoundAttr[GetSettingsFrom[V]] = _BoundAttr()
    auth: _BoundAttr[JWTAuth] = _BoundAttr()
    optional_auth: _BoundAttr[OptionalJWTAuth] = _BoundAttr()
    documents_enabled: _BoundAttr[bool] = _BoundAttr(False)
    cache_enabled: _BoundAttr[bool] = _BoundAttr(False)
    service_cls: _BoundAttr[type[T]] = _BoundAttr()
    tenant_cls: _BoundAttr[type[V]] = _BoundAttr()
    tenant_schema: _BoundAttr[SettingCacheSchema[V]] = _BoundAttr()

    @classmethod
    def _require_bound(cls) -> "Configs[Any, Any]":
        if cls._self is None:
            raise AttributeError(f"{cls.__name__} is not bound")
        return cls._self

    @classmethod
    def bind(
        cls, instance: "Configs[Any, Any]"
    ) -> Token["Configs[Any, Any] | None"]:
        token = Token(cls._self)
        cls._self = instance
        return token

    @classmethod
    def unbind(cls) -> Token["Configs[Any, Any] | None"]:
        token = Token(cls._self)
        cls._self = None
        return token

    @classmethod
    def reset(cls, token: Token["Configs[Any, Any] | None"]) -> None:
        cls._self = token.previous

    @overload
    @classmethod
    def handle[S: BaseModel](
        cls, service_cls: type[S]
    ) -> ConfigsHandle[S, BaseModel]: ...

    @overload
    @classmethod
    def handle[S: BaseModel, U: BaseModel](
        cls, service_cls: type[S], tenant_cls: type[U]
    ) -> ConfigsHandle[S, U]: ...

    @classmethod
    def handle(
        cls, service_cls: type[Any], tenant_cls: type[Any] = BaseModel
    ) -> ConfigsHandle[Any, Any]:
        return ConfigsHandle(service_cls, tenant_cls)

    def __init__(
        self,
        service_cls: type[T],
        tenant_cls: type[V],
    ) -> None:
        if type(self)._self is not None:
            return
        type(self).bind(self)
        self.documents_enabled = False
        self.cache_enabled = False
        self.tenant_cls = tenant_cls
        self.service_cls = service_cls
        self.tenant_schema = SettingCacheSchema(self.tenant_cls)
        self._load_settings_yaml()
        self._load_tenant_yaml()
        self.from_ = self._from_()
        self.settings_from = GetSettingsFrom[V](self.from_)
        self.auth = self._auth()
        self.optional_auth = self._optional_auth()
        self._setup_mongo()
        self._setup_redis()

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
            self.tenant_schema.cache.Meta.model_key_prefix = "tenant_settings"

    def _load_settings_yaml(self):
        self.settings = load_settings(
            cast(
                type[T],
                new_class(
                    "_SettingsWithTenants",
                    (self.service_cls, self.tenant_cls),
                ),
            ),
        )
        # ^backward compatibility
        self.general = self.service_cls.model_validate(
            load_settings(self.service_cls, defaults_only=True)[
                DEFAULT_CONFIG_KEY
            ],
            from_attributes=True,
            extra="ignore",
        )

    def _load_tenant_yaml(
        self,
    ):
        self.tenant_schema.config_default = load_settings(
            settings_cls=self.tenant_schema.config,
            defaults_only=True,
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
