from __future__ import annotations

import inspect
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Self, cast, get_origin

from pydantic import BaseModel, create_model
from pydantic.fields import FieldInfo
from typing_extensions import deprecated

if sys.version_info >= (3, 14):
    from annotationlib import Format, get_annotations


@dataclass(frozen=True, slots=True)
class Token[T]:
    previous: T


_MISSING = object()


def _own_annotations(cls: type) -> dict[str, Any]:
    if sys.version_info >= (3, 14):
        return get_annotations(cls, format=Format.STRING)
    return cls.__dict__.get("__annotations__", {})


def _is_classvar(annotation: Any) -> bool:
    if isinstance(annotation, str):
        stripped = annotation.strip()
        return stripped in {
            "ClassVar",
            "typing.ClassVar",
        } or stripped.startswith(("ClassVar[", "typing.ClassVar["))
    return annotation is ClassVar or get_origin(annotation) is ClassVar


class BoundAttr[A]:
    name: str
    default: Any

    def __init__(self, default: Any = _MISSING) -> None:
        self.default = default

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, instance: Any, owner: Any) -> A:
        if instance is not None and self.name in instance.__dict__:
            return instance.__dict__[self.name]
        target = owner._self
        if target is not None and self.name in target.__dict__:
            return target.__dict__[self.name]
        if self.default is not _MISSING:
            return self.default
        if target is None:
            raise AttributeError(f"{owner.__name__} is not bound")
        raise AttributeError(self.name)

    def __set__(self, instance: Any, value: A) -> None:
        instance.__dict__[self.name] = value


class BoundSelf:
    def __get__[C: BoundSingleton](
        self, instance: C | None, owner: type[C]
    ) -> C:
        return cast(C, owner._require_bound())


class BoundSingleton:
    _self: ClassVar[Any] = None
    self: BoundSelf = BoundSelf()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls._self = None
        for name, annotation in _own_annotations(cls).items():
            if _is_classvar(annotation):
                continue
            existing = cls.__dict__.get(name, _MISSING)
            if existing is not _MISSING and hasattr(existing, "__get__"):
                continue
            descriptor = BoundAttr(existing)
            descriptor.__set_name__(cls, name)
            setattr(cls, name, descriptor)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        type(self).bind(self)

    @classmethod
    def _require_bound(cls) -> Any:
        if cls._self is None:
            raise AttributeError(f"{cls.__name__} is not bound")
        return cls._self

    @classmethod
    def bind(cls, instance: Self) -> Token[Self | None]:
        token = Token(cls._self)
        cls._self = instance
        return token

    @classmethod
    def unbind(cls) -> Token[Self | None]:
        token = Token(cls._self)
        cls._self = None
        return token

    @classmethod
    def reset(cls, token: Token[Self | None]) -> None:
        cls._self = token.previous


class SelfSustainingMeta(type):
    def __new__(mcls, name, bases, namespace):
        namespace["_self"] = None
        return super().__new__(mcls, name, bases, namespace)

    @property
    def self(cls):
        if (instance := cls._self) is None:
            raise AttributeError(f"{cls.__name__} is not bound")
        return instance

    def __getattr__(cls, name):
        if (instance := cls._self) is None:
            raise AttributeError(f"{cls.__name__} is not bound")
        return getattr(instance, name)

    def __setattr__(cls, name, value):
        if (instance := cls._self) is None:
            return super().__setattr__(name, value)
        return setattr(instance, name, value)


@deprecated("Use BoundSingleton and BoundAttr instead.")
class SelfSustaining(metaclass=SelfSustainingMeta):
    def __init__(self, *args, **kwargs):
        type(self).bind(self)  # store the singleton

    @classmethod
    def bind(cls, instance: Self) -> Token[Self | None]:
        token = Token(cls._self)
        type.__setattr__(cls, "_self", instance)
        return token

    @classmethod
    def unbind(cls) -> Token[Self | None]:
        token = Token(cls._self)
        type.__setattr__(cls, "_self", None)
        return token

    @classmethod
    def reset(cls, token: Token[Self | None]) -> None:
        type.__setattr__(cls, "_self", token.previous)


def optional_fieldinfo(
    field: FieldInfo, strip: bool = False
) -> tuple[Any, FieldInfo]:
    field = field._copy()
    if field.is_required() or strip:
        field.default = None
        field.default_factory = None
        field.validate_default = False
        if field.annotation is not None:
            field.annotation = cast(Any, field.annotation) | None
    return field.annotation, field


def create_optional_model[T: BaseModel](
    model: type[T], strip: bool = False, name: str | None = None
) -> type[T]:
    return create_model(
        f"Optional{model.__name__}" if name is None else name,
        **{
            k: cast(Any, optional_fieldinfo(v, strip=strip))
            for k, v in model.model_fields.items()
        },
    )


def infer_project_name():
    file = (
        Path(
            next(
                filter(
                    lambda x: (
                        __name__.split(".")[0] not in x.filename
                        and ".venv" not in x.filename
                        and "site-packages" not in x.filename
                    ),
                    inspect.stack(),
                ),
            ).filename
        ).parent
        / "pyproject.toml"
    )
    return read_project_name(file)


def read_project_name(file: Path) -> str:
    if not file.exists():
        raise FileNotFoundError(f"Could not find {file} to infer project name")
    data = tomllib.loads(file.read_text())
    project_name = (
        data.get("project", {}).get("name")  # PEP 621
        or data.get("tool", {}).get("poetry", {}).get("name")  # Poetry
    )
    if not isinstance(project_name, str):
        raise ValueError(f"Could not infer project name in {file}")
    return project_name
