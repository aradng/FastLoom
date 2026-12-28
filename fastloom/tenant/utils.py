from collections.abc import Mapping, MutableMapping
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    overload,
    runtime_checkable,
)

import yaml
from pydantic import BaseModel, RootModel, create_model
from pydantic.fields import FieldInfo

from fastloom.cache.base import BaseTenantSettingCache

if TYPE_CHECKING:
    from fastloom.db.schemas import BaseTenantSettingsDocument
else:
    try:
        from fastloom.db.schemas import BaseTenantSettingsDocument
    except ImportError:
        from pydantic import BaseModel as BaseTenantSettingsDocument


from fastloom.meta import create_optional_model, optional_fieldinfo
from fastloom.vault.utils import resolve_vault_refs

DEFAULT_CONFIG_KEY: str = "default"
TENANT_FILE_NAME: str = "tenants.yaml"


class SettingCacheSchema[V: BaseModel]:
    model: type[V]
    config: type[V]
    optional: type[V]
    document: type[BaseTenantSettingsDocument]
    cache: type[BaseTenantSettingCache]
    config_default: dict[str, Any] = {}

    def __init__(
        self,
        model: type[V],
    ):
        self.model = model
        self.optional = create_optional_model(
            model, name=f"Optional{model.__name__}", strip=True
        )
        self.config = create_optional_model(
            model, name=f"OptionalConfig{model.__name__}"
        )
        self.document = create_model(  # ty: ignore[invalid-assignment]
            f"{model.__name__}Document",
            __base__=(
                self.optional,
                BaseTenantSettingsDocument,
            ),
        )
        self.cache = create_model(  # ty: ignore[invalid-assignment]
            f"{model.__name__}Cache",
            __base__=(
                self.optional,
                BaseTenantSettingCache,
            ),
            __cls_kwargs__={"index": True},
        )

    def validate(self, fetched: BaseModel) -> V:
        return self.model.model_validate(
            self.config_default | (fetched.model_dump(exclude_defaults=True))
        )

    def strip_defaults(self, fetched: V) -> dict[str, Any]:
        stripped = fetched.model_dump(exclude_defaults=True)
        for key in self.config_default:
            if key in stripped and stripped[key] == self.config_default[key]:
                del stripped[key]

        return stripped

    def get_schema(self) -> dict[str, Any]:
        fields: dict[str, FieldInfo] = {
            k: optional_fieldinfo(v, strip=True)[1]
            if k in self.config_default
            else v._copy()
            for k, v in self.model.model_fields.items()
        }
        schema_model: type[BaseModel] = create_model(  # ty: ignore[no-matching-overload]
            f"{self.model.__name__}Schema",
            **{k: (v.annotation, v) for k, v in fields.items()},
        )
        return schema_model.model_json_schema()


@runtime_checkable
class ReadableText(Protocol):
    def read(self, size: int = -1) -> str: ...


def load_settings[T: BaseModel](
    settings_cls: type[T],
    config_stream: Path | ReadableText | str | None = None,
    defaults_only: bool = False,
    defaults_overlay: Mapping[str, Any] | None = None,
    resolve_vault: bool = True,
) -> MutableMapping[str, T]:
    config_stream = config_stream or (Path.cwd() / TENANT_FILE_NAME)
    _loaded_configs: dict[str, Any]
    match config_stream:
        case Path():
            with config_stream.open() as f:
                _loaded_configs = yaml.safe_load(f)
        case ReadableText() | str() | bytes():
            _loaded_configs = yaml.safe_load(config_stream)
        case _:
            raise ValueError(
                "config_stream must be a Path or TextIO "
                f"recieved: {type(config_stream)}"
            )

    raw_default = _loaded_configs.pop(DEFAULT_CONFIG_KEY, None)
    _default_config: dict[str, Any] = (
        {} if raw_default is None else raw_default
    )
    if resolve_vault:
        _default_config = resolve_vault_refs(_default_config)
    if defaults_overlay is not None:
        _default_config = {**_default_config, **defaults_overlay}
    if defaults_only:
        return {
            DEFAULT_CONFIG_KEY: settings_cls.model_validate(
                _default_config, extra="allow"
            )
        }
    if resolve_vault:
        _loaded_configs = resolve_vault_refs(_loaded_configs)
    return (
        RootModel[dict[str, settings_cls]]  # ty: ignore[invalid-type-form]
        .model_validate(
            {
                tenant: _default_config | (config or {})
                for tenant, config in _loaded_configs.items()
            }
        )
        .root
    )


@overload
def dump_settings[V: BaseModel, T: BaseModel](
    service_settings: V,
    tenant_settings: MutableMapping[str, T] | None = None,
    yaml_mode: Literal[False] = False,
) -> dict[str, Any]: ...


@overload
def dump_settings[V: BaseModel, T: BaseModel](
    service_settings: V,
    tenant_settings: MutableMapping[str, T] | None = None,
    *,
    yaml_mode: Literal[True],
) -> str: ...


def dump_settings[V: BaseModel, T: BaseModel](
    service_settings: V,
    tenant_settings: MutableMapping[str, T] | None = None,
    yaml_mode: bool = False,
):
    settings_dict = {
        DEFAULT_CONFIG_KEY: service_settings.model_dump(mode="json"),
        **{
            tenant: settings.model_dump(mode="json")
            for tenant, settings in (tenant_settings or {}).items()
        },
    }

    if not yaml_mode:
        return settings_dict
    return yaml.safe_dump(settings_dict, sort_keys=False)
