from __future__ import annotations

import copy
import csv
import inspect
import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from functools import wraps
from typing import (
    Annotated,
    Any,
    ClassVar,
    NoReturn,
    Self,
    TypeAliasType,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

_IMMUTABLE_SCALARS = (bool, int, float, str, bytes, type(None))


class PayloadType(StrEnum):
    STRING = "string"
    NUMBER = "number"
    JSON = "json"
    CSV = "csv"


class VariantPayload(BaseModel):
    type: PayloadType
    value: str


class UnleashVariant(BaseModel):
    name: str = "disabled"
    enabled: bool = False
    payload: VariantPayload | None = None


class UnleashContext(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    user_id: str | None = Field(default=None, serialization_alias="userId")
    properties: dict[str, str] = Field(default_factory=dict)

    def to_unleash_dict(
        self,
    ) -> dict[str, Any]:  # NOTE: Unleash SDK wire dict
        data = self.model_dump(by_alias=True, exclude_none=True)
        if not self.properties:
            data.pop("properties", None)
        return data


class _UnsetType:
    pass


_UNSET = _UnsetType()


def _copy_if_mutable[T](value: T) -> T:
    if isinstance(value, _IMMUTABLE_SCALARS):
        return value
    return copy.deepcopy(value)


def _is_bool_annotation(
    annotation: Any,  # NOTE: arbitrary typing annotation
) -> bool:
    current = annotation
    while True:
        if isinstance(current, TypeAliasType):
            current = current.__value__
            continue
        if get_origin(current) is Annotated:
            current = get_args(current)[0]
            continue
        return current is bool


class _BaseFlag[T]:
    _global: ClassVar[bool] = False

    def __init__(
        self,
        name: str | None = None,
        *,
        default: T | _UnsetType = _UNSET,
        default_factory: Callable[[], T] | None = None,
    ) -> None:
        if name is not None and name.strip() == "":
            raise ValueError("Flag name must not be blank")
        if (isinstance(default, _UnsetType) and default_factory is None) or (
            not isinstance(default, _UnsetType) and default_factory is not None
        ):
            raise ValueError(
                "Provide exactly one of 'default' or 'default_factory'"
            )
        self._name: str | None = name.strip() if name is not None else None
        self._default: T | _UnsetType = default
        self._default_factory = default_factory
        self._is_bool = (
            isinstance(default, bool)
            if not isinstance(default, _UnsetType)
            else False
        )
        self._adapter: TypeAdapter[T] | None = None
        self._bound = False
        self._override: ContextVar[T | _UnsetType] = ContextVar(
            f"fastloom_flag_{id(self)}", default=_UNSET
        )

    @property
    def name(self) -> str:
        return self._name if self._name is not None else ""

    @property
    def default(self) -> T:
        if self._default_factory is not None:
            return self._default_factory()
        assert not isinstance(self._default, _UnsetType)
        return _copy_if_mutable(self._default)

    @property
    def _type_adapter(self) -> TypeAdapter[T]:
        if self._adapter is None:
            sample = self.default
            self._adapter = TypeAdapter(type(sample))
        return self._adapter

    def _bind(
        self,
        attr_name: str,
        value_type: Any,  # NOTE: extracted generic type argument
    ) -> None:
        if self._name is None:
            self._name = attr_name.lower().replace("_", "-")
        self._is_bool = _is_bool_annotation(value_type)
        self._adapter = TypeAdapter(value_type)
        if not isinstance(self._default, _UnsetType):
            self._default = self._adapter.validate_python(self._default)
        else:
            assert self._default_factory is not None
            self._adapter.validate_python(self._default_factory())
        self._bound = True

    @overload
    def __get__(self, obj: None, owner: type) -> Self: ...

    @overload
    def __get__(self, obj: BaseFlags, owner: type) -> T: ...

    def __get__(self, obj: BaseFlags | None, owner: type) -> Self | T:
        if obj is None:
            return self
        return self.get()

    def __set__(self, obj: BaseFlags, value: T) -> NoReturn:
        raise AttributeError(
            f"Flag {self.name!r} is read-only; use override() in tests"
        )

    def _require_name(self) -> str:
        if self._name is None:
            raise RuntimeError(
                "Flag has no name; bind it on a BaseFlags subclass or pass "
                "an explicit name"
            )
        return self._name

    def _check_bool(self) -> None:
        if not self._is_bool:
            raise TypeError(
                f"Flag {self.name!r} is not boolean; "
                "gating requires Flag[bool]"
            )

    def _eval(
        self,
        *,
        context: UnleashContext | None = None,
        use_ambient_context: bool = True,
    ) -> T:
        from fastloom.flags.lifehooks import UnleashHandler

        flag_name = self._require_name()
        override = self._override.get()
        if not isinstance(override, _UnsetType):
            return _copy_if_mutable(override)

        if self._is_bool:
            return cast(
                T,
                UnleashHandler.is_enabled(
                    flag_name,
                    context=context,
                    default=bool(self.default),
                    use_ambient_context=use_ambient_context,
                ),
            )

        adapter = self._type_adapter
        try:
            variant = UnleashHandler.get_variant(
                flag_name,
                context=context,
                use_ambient_context=use_ambient_context,
            )
            if not variant.enabled:
                return self.default

            if variant.payload is not None:
                ptype = variant.payload.type
                raw = variant.payload.value
                if ptype in (PayloadType.JSON, PayloadType.NUMBER):
                    return adapter.validate_json(raw)
                if ptype == PayloadType.CSV:
                    row = next(csv.reader([raw], skipinitialspace=True), [])
                    return adapter.validate_python(
                        [s for part in row if (s := part.strip())]
                    )
                return adapter.validate_python(raw)
            if variant.name != "disabled":
                return adapter.validate_python(variant.name)
        except ValidationError:
            logger.error(
                "Invalid Unleash payload for flag %s; falling back to default",
                flag_name,
                exc_info=True,
            )
        return self.default

    def get(self) -> T:
        return self._eval(use_ambient_context=not self._global)

    @property
    def dep(self) -> Any:  # NOTE: FastAPI Depends parameter annotation
        async def _resolve() -> T:
            return self.get()

        return Depends(_resolve)

    def require(
        self: _BaseFlag[bool],
        *,
        status_code: int = 404,
        detail: str = "Feature not enabled",
    ) -> Any:  # NOTE: FastAPI Depends parameter
        self._check_bool()

        async def _check() -> None:
            if not self.get():
                raise HTTPException(status_code=status_code, detail=detail)

        return Depends(_check)

    @property
    def required(self: _BaseFlag[bool]) -> Any:  # NOTE: FastAPI Depends param
        return self.require()

    def guard[**P, R](
        self: _BaseFlag[bool],
        *,
        status_code: int = 404,
        detail: str = "Feature not enabled",
    ) -> Callable[[Callable[P, R]], Callable[P, R]]:
        self._check_bool()

        def _assert_enabled() -> None:
            if not self.get():
                raise HTTPException(status_code=status_code, detail=detail)

        def _decorator(fn: Callable[P, R]) -> Callable[P, R]:
            if inspect.iscoroutinefunction(fn):

                @wraps(fn)
                async def _async_wrapper(
                    *args: P.args, **kwargs: P.kwargs
                ) -> Any:  # NOTE: wraps generic coroutine return
                    _assert_enabled()
                    return await fn(*args, **kwargs)

                return cast(Callable[P, R], _async_wrapper)

            @wraps(fn)
            def _sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                _assert_enabled()
                return fn(*args, **kwargs)

            return _sync_wrapper

        return _decorator

    @contextmanager
    def override(self, value: T) -> Generator[None]:
        token = self._override.set(
            _copy_if_mutable(self._type_adapter.validate_python(value))
        )
        try:
            yield
        finally:
            self._override.reset(token)


class Flag[T](_BaseFlag[T]):
    def get(
        self,
        *,
        user_id: str | None = None,
        org_id: str | None = None,
        org_name: str | None = None,
        tenant: str | None = None,
        properties: Mapping[str, str] | None = None,
    ) -> T:
        if (
            user_id is None
            and org_id is None
            and org_name is None
            and tenant is None
            and properties is None
        ):
            return self._eval(use_ambient_context=True)

        props: dict[str, str] = (
            dict(properties) if properties is not None else {}
        )
        if org_id is not None:
            props["organization"] = org_id
        if org_name is not None:
            props["organizationName"] = org_name
        if tenant is not None:
            props["tenant"] = tenant
        return self._eval(
            context=UnleashContext(user_id=user_id, properties=props),
            use_ambient_context=False,
        )


class GlobalFlag[T](_BaseFlag[T]):
    _global: ClassVar[bool] = True


class BaseFlags:
    _flags: ClassVar[
        dict[str, _BaseFlag[Any]]  # NOTE: heterogeneous flag registry
    ] = {}

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        hints = get_type_hints(cls, include_extras=True)

        bound: dict[str, _BaseFlag[Any]] = {}
        for base in reversed(cls.__mro__[1:]):
            if issubclass(base, BaseFlags) and base is not BaseFlags:
                bound.update(base._flags)

        seen_instances: set[int] = {id(f) for f in bound.values()}
        for attr_name, value in cls.__dict__.items():
            if not isinstance(value, _BaseFlag):
                bound.pop(attr_name, None)
                continue
            if value._bound or id(value) in seen_instances:
                raise ValueError(
                    f"Flag instance on {cls.__name__}.{attr_name} is already "
                    "bound to another attribute"
                )
            hint = hints.get(attr_name)
            origin = get_origin(hint)
            args = get_args(hint)
            if not (
                isinstance(origin, type)
                and issubclass(origin, _BaseFlag)
                and args
            ):
                raise TypeError(
                    f"{cls.__name__}.{attr_name} must be annotated as "
                    "Flag[T] or GlobalFlag[T]"
                )
            value._bind(attr_name, args[0])
            bound[attr_name] = value
            seen_instances.add(id(value))

        seen_names: dict[str, str] = {}
        for attr_name, flag in bound.items():
            if flag.name in seen_names:
                raise ValueError(
                    f"Duplicate Unleash flag key {flag.name!r} on "
                    f"{cls.__name__} ({seen_names[flag.name]} and {attr_name})"
                )
            seen_names[flag.name] = attr_name

        cls._flags = bound

    @classmethod
    def all_flags(
        cls,
    ) -> dict[str, _BaseFlag[Any]]:  # NOTE: heterogeneous flag registry
        return dict(cls._flags)
