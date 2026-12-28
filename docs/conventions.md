# Conventions

Patterns and rules that repeat across the codebase. Follow them when extending the library or building a service against it.

## `Configs.general` — universal settings access

`Configs` (aka `fastloom.tenant.settings.ConfigAlias`) is a class-level singleton built on `BoundSingleton`. After the launcher calls `Configs(Settings, TenantSettings)`, anywhere in the codebase you read service-wide settings via `Configs.general`:

```python
from fastloom.tenant.settings import ConfigAlias as Configs

prefix = Configs.general.API_PREFIX
url = Configs.general.MONGO_URI
```

Most services expose `Configs` as `TC` (tenant configs) in `settings.py` using a lazy instance handle (zero side effects at import time; the older `TC: type[Configs[Settings, TenantSettings]] = Configs` class-alias form also remains supported):

```python
# settings.py
from pydantic import BaseModel
from fastloom.tenant.settings import Configs


class Settings(...): ...
class TenantSettings(BaseModel): ...


TC = Configs.handle(Settings, TenantSettings)
```

Then everywhere else:

```python
from settings import TC

TC.general.API_PREFIX
TC.auth.get_claims
TC.from_[TokenHeaderSource]
```

`TC` is a typed handle backed by the `Configs` singleton — its descriptors delegate straight to the active `Configs` instance once the launcher constructs it, while giving `ty` / `mypy` the exact `Settings` and `TenantSettings` types up front. Pick one alias per project and stick to it.

### Eager vs. deferred `TC.general` reads

`Configs.handle(...)` (and the older class-alias form) does not load YAML or connect to brokers at import time. So any module-level constant computed from `TC.general.X` (a Kafka topic name, say) must be a function/classmethod called at actual use time, not a plain value computed at import time — `Configs` isn't built yet when `settings.py` is merely imported, and won't be until the launcher (or a test fixture) calls `Configs(Settings, TenantSettings)`. This is the safe default: it works regardless of who imports the module or in what order, including pytest collecting a test file before any fixture runs.

If you'd rather write plain constants or a `StrEnum` instead of wrapper functions, `settings.py` can bind `TC` eagerly instead:

```python
TC = Configs(service_cls=Settings, tenant_cls=TenantSettings)
```

This works because anything that needs `TC` does `from settings import TC`, which forces Python to fully execute `settings.py` — including this line — before the importing module's own subsequent code runs. But it moves the burden onto your test setup: `Configs` now gets built the moment anything imports `settings.py` for the first time, so your `conftest.py` must patch the tenant-YAML loader *before that first import can happen*. See [`patch_tenant_loader_at_import`](test.md#patch_tenant_loader_at_import) — it must run as a bare statement at conftest module scope, not inside a fixture (a fixture runs after pytest's whole collection phase, too late if any test file imports the constant at its own module level).

Default to the deferred form. Reach for the eager form only when you're also willing to keep the conftest discipline it requires.

### `await Configs[tenant_id]` for tenant settings

To resolve **per-tenant** settings (cache → Mongo → YAML), subscript the singleton with a tenant id and await:

```python
tenant_cfg = await Configs["acme"]            # equivalent to: await Configs.get("acme")
print(tenant_cfg.website_url)
```

To **persist** an update, use the explicit method (no `__asetitem__` in Python, so `Configs[id] = value` would not be awaitable):

```python
await Configs.set("acme", tenant_cfg)
```

### Type narrowing

When you need mypy to know that a particular capability is configured, prefer `isinstance` over subscript syntax:

```python
if isinstance(Configs.general, RedisSettings):
    url = Configs.general.REDIS_URL   # narrowed
```

Inside the library itself, you'll see the older `Configs[CapabilitySettings].general` form (using PEP 695 generic subscript). Both compile to the same singleton access — but in user code, plain `Configs.general` (or `TC.general`) is preferred.

## `BoundSingleton` — process-wide singletons

`fastloom.meta.BoundSingleton` is the metaclass-free singleton base used by `Configs`, `RabbitSubscriber`, `KafkaSubscriber`, and `RedisHandler` (`SelfSustaining` remains exported and `@deprecated` only for legacy downstream subclasses).

`BoundSingleton.__init_subclass__` automatically wraps every annotated attribute on a subclass (skipping `ClassVar` and existing descriptors) in a `BoundAttr` descriptor, preserving any class-level default (e.g. `enabled: bool = False`). Explicit `BoundAttr[...]` declarations are only needed on generic `TypeVar` fields accessed directly through a class (`Configs[Capability].general`).

Three things to remember:

1. **`Cls(...)` constructs and binds the singleton once.** The active instance lives at `Cls._self` and is readable via `Cls.self`. A second `Cls(...)` call re-enters `__init__`, so check `if type(self)._self is not None: return` at the top if you need idempotency.
2. **Attribute access on the class or an unbound handle forwards to `Cls._self`.** `Configs.general` and `TC.general` both resolve through `BoundAttr.__get__` to the bound instance, raising `AttributeError("<Cls> is not bound")` if accessed before construction (unless the field defines a default).
3. **Tests isolate bindings with `with Cls.unbound():` and `with Cls.bound(instance):`.** Both restore the previous `_self` on exit (even if setup raises before `yield`). One-shot `Cls.bind(instance)` and `Cls.unbind()` also exist for helpers inside an already-guarded fixture.

Subclassing `BoundSingleton`:

```python
from fastloom.meta import BoundSingleton


class MyHandler(BoundSingleton):
    enabled: bool = False
    redis: Redis

    def __init__(self, settings):
        self.enabled = True
        self.redis = ...
        super().__init__()        # binds `self` as the active singleton

MyHandler(settings)
MyHandler.redis.get("key")        # forwarded via BoundAttr
```

Do not instantiate a `BoundSingleton` class more than once per process — the second instance silently replaces the first and any code that captured `cls.self` early is now stale.

## Optional-dependency import pattern

Several capabilities (`mongo`, `postgres`, `vault`, `unleash`, `rabbit`, `redis`, `mcp`, …) are optional extras. Modules that touch them use this exact shape so type checkers see the real symbol and runtime degrades to a pydantic `BaseModel` stand-in:

```python
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from beanie import Document
else:
    try:
        from beanie import Document
    except ImportError:
        from pydantic import BaseModel as Document
```

Pair it with runtime gates: a precomputed `fastloom.extras.X_INSTALLED` constant (built once, on `fastloom.launcher.utils.is_installed("module_name")`) or `isinstance(Configs.general, Capability)`. Don't put unguarded imports of optional packages at module top level — `import fastloom` must work with the minimum extras.

## Settings field naming

- **Capability fields** use SCREAMING_SNAKE_CASE (`MONGO_URI`, `RABBIT_URI`, `REDIS_URL`, `APP_PORT`). They double as env-var names — `fastloom.settings.utils.pydantic_env_or_default` reads from the environment when present.
- **Tenant-scoped, business-domain fields** use snake_case (`website_url`, `choice_sources`, `questions`).
- Prefer `Annotated[T, BeforeValidator(pydantic_env_or_default)]` for any field that should fall back to its env var (see `fastloom.settings.utils.EnvBackend`).

## Typing discipline

Pydantic-everywhere is load-bearing — the type system is a runtime invariant, not a hint.

- **Statically type every interface.** Reach for generics (`[T]`, `[T: BaseModel]`) when the shape is polymorphic — see `Configs[T, V]`, `PaginatedResponse[T]`, `SignalMessage[T]`, `Str[T]`.
- **No `Any`, no untyped `dict[str, Any]` as a data container.** Model the shape with pydantic and validate at the boundary.
- **Avoid `cast()` / `assert isinstance(...)` as a substitute for proper typing.** If mypy can't follow the flow, fix the surrounding shape rather than silence the checker. The one acceptable carve-out is `# type: ignore[misc]` on `Configs[X].general` lines (mypy can't follow PEP 695 generic + metaclass forwarding).
- **No `dict.get(...)` on a typed dict, no `getattr(obj, name)` on a typed object.** `.get` returning `None` masks bugs the type system would otherwise catch. If a key/attribute is optional, model it that way and let the type checker enforce the `None` branch.

When tempted to reach for `Any` / `dict.get` / `getattr` / `cast`, the upstream schema is almost always wrong — fix that instead.

## Validate at the pydantic boundary

When ingesting data (HTTP body, broker payload, YAML config, env var, file metadata), do validation, normalization, coercion, and alias resolution at the **schema** level. Don't write `if …:` checks after the data has already been parsed.

Reach for these before writing post-ingestion logic:

| Tool | For |
|------|-----|
| `BeforeValidator` | Transform raw input before pydantic's built-in coercion (strip whitespace, lowercase, parse a string into a list). |
| `AfterValidator` | Enforce invariants or transform after coercion (checksums, regex, custom rules). |
| `field_validator(mode="before"\|"after")` | Same idea, class-level — for multi-line logic that doesn't fit a one-liner `*Validator`. |
| `model_validator(mode="after")` | Cross-field invariants (e.g. "if `matched=True` then `path` and `content_type` must be set"). |
| `validation_alias` / `AliasChoices` | Accept different inbound keys (e.g. `tenant: str = Field(validation_alias="bucket")`). |
| `Field(default_factory=...)` | Runtime defaults — `utcnow`, UUID, env lookup. Never set defaults inside `__init__`. |
| Discriminated / left-to-right unions | Tagged shape resolution (`FileField = MatchedFile \| UnmatchedFile`). |
| `EmailStr`, `HttpUrl`, `AnyUrl`, `AmqpDsn`, `RedisDsn`, `Str[T]` | Pre-built validated types — use them, don't roll your own. |

If a handler / subscriber / repo function starts with `model_dump()` followed by `if …:` checks or key fix-ups, the logic belongs **upstream** in the schema. Push it.

Existing examples worth copying: `fastloom.types.NationalID` (`AfterValidator`), `fastloom.types.Str[T]` (`core_schema.no_info_after_validator_function`), `fastloom.file.schema.MediaPath` (`BeforeValidator`), `BaseFile.validate_content_length_and_matched` (`model_validator(mode="after")`), `FileMessage.tenant` (`validation_alias="bucket"`), `OtelConfig` (`BeforeValidator(pydantic_env_or_default)`).

## Defaults in exactly one place

A pydantic `Field` default is **the** source of truth. Don't restate it in `__init__`, in callers, in a `model_validator`, in YAML examples, or in docs. If you change the default, exactly one line changes.

## Privacy and dedupe

- **Default to public.** A new method is public unless it's a framework internal (FastStream lifecycle hook, Beanie event handler, sidecar wire-format detail). Justify the underscore; "I don't want callers to use this" is not a justification.
- **Dedupe aggressively.** Three repetitions of the same helper across files = lift to `utils.py` for that submodule, or to `fastloom.meta` / `fastloom.types` if it's generic. Frameworks tolerate duplication poorly — they're meant to be the dedup target.

## README and docs are part of the contract

When a change touches the **public surface** — new route, new settings field, extras-list change, renamed public symbol — update `README.md` and the relevant `docs/*.md` in the **same commit**. If a PR adds a new public symbol with no doc update, it isn't done. `README.md` is for users; `docs/` is for contributors onboarding; `.claude/CLAUDE.md` is for editors — different audiences, all required.

## Datetime hygiene

- Use `fastloom.date.utcnow()` (timezone-aware UTC). Never `datetime.utcnow()` (deprecated, naive).
- `fastloom.date.datetime_to_jalali`, `datetime_to_timestamp`, `get_zero_time` are available for common conversions.

## `Str[T]` validated string type

`fastloom.types.Str[HttpUrl]`, `Str[AmqpDsn]`, `Str[RedisDsn]` — string subclass that runs a pydantic adapter on validate and serializes as a plain `str`. Use it whenever you want pydantic to validate a URL/DSN but downstream code needs a plain string (e.g. uvicorn args, env-var exports).

## `HostPort` validated host:port pair

`fastloom.types.HostPort` — a `RootModel[tuple[Host, Port]]` validating a single `"host:port"` string (or a `(host, port)` tuple) via a `model_validator(mode="before")` that splits the string before the tuple's own `Host`/`Port` constraints run (`Host` = ASCII hostname pattern, `Port` = `Field(ge=1, le=65535)`). `str(HostPort(...))` gives back the canonical `"host:port"` form. Used by `fastloom.signals.kafka.schemas.KafkaBootstrapServers` to validate each entry in a comma-separated `KAFKA_URI`.

Note: `RootModel` subclasses aren't fully covered by the `init_typed` pydantic-mypy setting — construct via `HostPort.model_validate(v)` rather than `HostPort(v)` when `v` isn't already the declared tuple shape, or mypy will flag it even though pydantic validates it correctly at runtime.

## Lint / format

- `ruff` with line length **79**, double-quoted strings, magic trailing commas preserved.
- Enabled rule families: `E,W,F,C90,UP,B,SIM,INT,I,FAST`.
- `F401` is **never auto-fixed** (unused imports surface, but aren't deleted).
- `__init__.py` ignores `F` and `E402`; `tests/`, `docs/`, `tools/` ignore `E402`.

## Type checking

- `mypy` with `pydantic.mypy` and `returns.contrib.mypy.returns_plugin`.
- Pydantic `init_forbid_extra = true`, `init_typed = true`, `warn_required_dynamic_aliases = true`. New code must satisfy these.

## prek

Always before pushing:

```bash
uv run prek run --all-files --show-diff-on-failure
```

Hooks: ruff (check + format), mypy, basic file fixers, `uv-lock`.

## Minimalism

No comments that re-state the code, no docstrings that paraphrase signatures, no "added for ticket #123" notes, no error handling for paths that can't happen, no feature flags for code that can just be changed. Trust internal callers; validate only at system boundaries (HTTP, broker, DB).
