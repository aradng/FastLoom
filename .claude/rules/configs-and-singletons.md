---
description: Configs/TC singleton access and BoundSingleton mechanics
paths: ["**/*.py"]
---

# Configs and BoundSingleton

These two concepts are paired — `Configs`, `RedisHandler`, `KafkaSubscriber`, and `RabbitSubscriber` all inherit metaclass-free `BoundSingleton` (`fastloom/meta.py`), which auto-wraps annotated attributes in `BoundAttr` descriptors via `__init_subclass__` (explicit `BoundAttr` is only needed on generic `TypeVar` fields accessed through a class, and `ClassVar` fields are left untouched). `Configs.handle(Settings, TenantSettings)` returns an unbound `Configs` instance whose descriptors delegate to the bound singleton once initialized. `SelfSustaining` remains exported and `@deprecated` only for backwards compatibility with downstream subclasses. Full human-facing explanation lives in `docs/conventions.md`; the rules below are what to follow when writing or reviewing code.

## Reading settings

- **Use `TC.general.FIELD` — never instantiate the settings class yourself.** The launcher constructs `Configs(Settings, TenantSettings)` once at startup; everywhere else, read through `TC`.
- **Declare `TC` as a lazy handle in `settings.py`** (zero side effects at import time; the older `TC: type[Configs[Settings, TenantSettings]] = Configs` form remains supported):
  ```python
  TC = Configs.handle(Settings, TenantSettings)
  ```
- **Don't write `Configs[CapabilitySettings].general` in new user code.** The library uses that form internally for PEP 695 type narrowing, but in service code plain `TC.general` is clearer. If you need narrowing for mypy, use `isinstance(TC.general, RedisSettings)`.

## Tenant-scoped settings

- **Get:** `await TC[tenant_id]` (subscript on the instance returns the coroutine from `get`).
- **Set:** `await TC.set(tenant_id, value)`. There is **no** `TC[tenant_id] = value` shorthand — Python's `__setitem__` is sync, but the write hits async Redis + Mongo.
- The resolution order is **cache → Mongo → in-memory YAML**. Don't re-implement caching or fan-out — call `TC[tenant_id]` and trust it.

## `BoundSingleton` rules

`BoundSingleton` is a metaclass-free, descriptor-backed singleton (`fastloom/meta.py`). Class-level and lazy-handle access (`Configs.general`, `TC.general`, `RedisHandler.redis`, `RabbitSubscriber.router`) forwards to `Cls._self` once an instance has been constructed.

- **Construct once.** `Cls(...)` binds the instance at `Cls._self`. A second `Cls(...)` call re-enters `__init__` and silently replaces the singleton — callers that captured `cls.self` early are now stale.
- **Call `super().__init__()` at the end of `__init__`** once validation and setup succeed, so a failed constructor never leaves `Cls._self` bound to a half-initialized instance.
- **Idempotency guard:** if your `__init__` needs to be safe under repeated calls, check `if type(self)._self is not None: return` at the top.
- **Shared class state uses `ClassVar`.** Plain annotated fields are auto-wrapped in `BoundAttr` by `__init_subclass__` (preserving defaults); anything meant to live on the class itself (locks, caches) must be typed `ClassVar[...]`.
- **Tests isolate bindings with `with Cls.unbound():` / `with Cls.bound(instance):`.** Prefer context managers in pytest fixtures so teardown always restores the previous binding even if setup raises before `yield` (see `fastloom/test/fixtures/settings.py`). One-shot `Cls.bind(instance)` / `Cls.unbind()` remain available for helpers inside an already-guarded fixture.
- **Don't access class attributes before construction.** `Cls.something` before `Cls(...)` raises `AttributeError("<Cls> is not bound")` unless the field has a class-level default.
- **`SelfSustaining` is `@deprecated`.** Use `BoundSingleton` for any new singleton.

## Anti-patterns

- ❌ `Settings()` — re-instantiating the settings class inside a route handler.
- ❌ `Configs[FastAPISettings].general` in new code — verbose and confusing.
- ❌ `Configs.get(tenant)` without `await` — silently returns a coroutine, fields look like methods.
- ❌ `TC[tenant_id] = value` — does nothing useful; use `await TC.set(...)`.
- ❌ Constructing `RabbitSubscriber` / `RedisHandler` / `Configs` outside the launcher.
