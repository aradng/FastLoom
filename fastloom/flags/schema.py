from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import (
    Annotated,
    Any,
    ClassVar,
    Self,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

from fastloom.flags.lifehooks import UnleashHandler

logger = logging.getLogger(__name__)


class _UnsetType:
    pass


_UNSET = _UnsetType()


def _is_bool_annotation(annotation: Any) -> bool:
    if annotation is bool:
        return True
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        return bool(args) and args[0] is bool
    return False


class Flag[T]:
    _global: ClassVar[bool] = False

    def __init__(self, name: str | None = None, *, default: T) -> None:
        self._explicit_name = name
        self._name = name or ""
        self._default: T = default
        self._is_bool = isinstance(default, bool)
        self._adapter: TypeAdapter[T] = TypeAdapter(type(default))
        self._override: ContextVar[T | _UnsetType] = ContextVar(
            f"fastloom_flag_{id(self)}", default=_UNSET
        )

    @property
    def name(self) -> str:
        return self._name

    @property
    def default(self) -> T:
        return self._default

    def _bind(self, attr_name: str, value_type: Any) -> None:
        self._name = (
            self._explicit_name
            if self._explicit_name is not None
            else attr_name.lower().replace("_", "-")
        )
        self._is_bool = _is_bool_annotation(value_type)
        self._adapter = TypeAdapter(value_type)
        self._default = self._adapter.validate_python(self._default)

    @overload
    def __get__(self, obj: None, owner: type) -> Self: ...

    @overload
    def __get__(self, obj: BaseFlags, owner: type) -> T: ...

    def __get__(self, obj: BaseFlags | None, owner: type) -> Self | T:
        if obj is None:
            return self
        return self.get()

    @staticmethod
    def _build_extra(
        *,
        user_id: str | None = None,
        org_id: str | None = None,
        org_name: str | None = None,
        tenant: str | None = None,
        properties: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        extra: dict[str, Any] = {}
        props: dict[str, Any] = dict(properties) if properties else {}
        if user_id is not None:
            extra["userId"] = user_id
        if org_id is not None:
            props["organization"] = org_id
        if org_name is not None:
            props["organizationName"] = org_name
        if tenant is not None:
            props["tenant"] = tenant
        if props:
            extra["properties"] = props
        return extra or None

    def get(
        self,
        *,
        user_id: str | None = None,
        org_id: str | None = None,
        org_name: str | None = None,
        tenant: str | None = None,
        properties: Mapping[str, Any] | None = None,
    ) -> T:
        override = self._override.get()
        if not isinstance(override, _UnsetType):
            return override

        extra = self._build_extra(
            user_id=user_id,
            org_id=org_id,
            org_name=org_name,
            tenant=tenant,
            properties=properties,
        )
        if self._is_bool:
            return cast(
                T,
                UnleashHandler.is_enabled(
                    self._name,
                    context=extra,
                    default=bool(self._default),
                    use_ambient_context=not self._global,
                ),
            )

        variant = UnleashHandler.get_variant(
            self._name,
            context=extra,
            use_ambient_context=not self._global,
        )
        if not variant.get("enabled"):
            return self._default

        payload = variant.get("payload")
        try:
            if isinstance(payload, Mapping) and "value" in payload:
                ptype = payload.get("type")
                raw = payload["value"]
                if ptype == "json":
                    return self._adapter.validate_json(raw)
                if ptype == "csv":
                    items = [
                        part.strip()
                        for part in str(raw).split(",")
                        if part.strip()
                    ]
                    return self._adapter.validate_python(items)
                return self._adapter.validate_python(raw)
            variant_name = variant.get("name")
            if isinstance(variant_name, str) and variant_name != "disabled":
                return self._adapter.validate_python(variant_name)
        except ValidationError:
            logger.warning(
                "Invalid Unleash payload for flag %s; falling back to default",
                self._name,
                exc_info=True,
            )
            return self._default
        return self._default

    def dep(self) -> T:
        return self.get()

    def require(
        self: Flag[bool],
        *,
        status_code: int = 404,
        detail: str = "Feature not enabled",
    ) -> Callable[[], None]:
        if not self._is_bool:
            raise TypeError(
                f"Flag {self._name!r} is not boolean; cannot use require()"
            )

        def _check() -> None:
            if not self.get():
                raise HTTPException(status_code=status_code, detail=detail)

        return _check

    def guard[**P, R](
        self: Flag[bool],
        *,
        status_code: int = 404,
        detail: str = "Feature not enabled",
    ) -> Callable[[Callable[P, R]], Callable[P, R]]:
        if not self._is_bool:
            raise TypeError(
                f"Flag {self._name!r} is not boolean; cannot use guard()"
            )

        def _decorator(fn: Callable[P, R]) -> Callable[P, R]:
            if inspect.iscoroutinefunction(fn):

                @wraps(fn)
                async def _async_wrapper(*args: P.args, **kwargs: P.kwargs):
                    if not self.get():
                        raise HTTPException(
                            status_code=status_code, detail=detail
                        )
                    return await fn(*args, **kwargs)

                return cast(Callable[P, R], _async_wrapper)

            @wraps(fn)
            def _sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                if not self.get():
                    raise HTTPException(status_code=status_code, detail=detail)
                return fn(*args, **kwargs)

            return _sync_wrapper

        return _decorator

    @contextmanager
    def override(self, value: T) -> Generator[None]:
        validated = self._adapter.validate_python(value)
        token = self._override.set(validated)
        try:
            yield
        finally:
            self._override.reset(token)


class GlobalFlag[T](Flag[T]):
    _global: ClassVar[bool] = True


class BaseFlags:
    _flags: ClassVar[dict[str, Flag[Any]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        try:
            hints = get_type_hints(cls, include_extras=True)
        except NameError:
            hints = getattr(cls, "__annotations__", {})

        bound: dict[str, Flag[Any]] = dict(cls._flags)
        for attr_name, value in cls.__dict__.items():
            if not isinstance(value, Flag):
                continue
            hint = hints.get(attr_name)
            origin = get_origin(hint)
            if isinstance(origin, type) and issubclass(origin, Flag):
                args = get_args(hint)
                value_type = args[0] if args else type(value.default)
            else:
                value_type = type(value.default)
            value._bind(attr_name, value_type)
            bound[attr_name] = value
        cls._flags = bound

    @classmethod
    def all_flags(cls) -> dict[str, Flag[Any]]:
        return dict(cls._flags)
