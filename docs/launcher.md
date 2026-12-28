# Launcher & App model

The launcher orchestrates service startup. It discovers `app.py` and `settings.py` from the current working directory at runtime, builds the `Configs` singleton, initializes the messaging broker, wires observability, and constructs the FastAPI instance.

**Symbols at a glance**

- `fastloom.launcher.main.app()` — FastAPI factory used by the ASGI server (`factory=True`).
- `fastloom.launcher.main.main()` — CLI entrypoint installed as `launch`; runs the ASGI server against the factory.
- `fastloom.launcher.schemas.App` — declarative pydantic model your `app.py` exports.
- `fastloom.launcher.settings.LauncherSettings` — `APP_HOST`, `APP_PORT`, `DEBUG`, `WORKERS`, `SETTINGS_PUBLIC`, `LOOP`, `HTTP_MODE`, `BACKLOG`, `BACKPRESSURE`, `ACCESS_LOG`, `RESPAWN_FAILED_WORKERS`, `RESPAWN_INTERVAL`, `WORKERS_LIFETIME`, `WORKERS_KILL_TIMEOUT`.
- `fastloom.launcher.utils.combine_lifespans` — compose multiple `Lifespan` context managers into one.
- `fastloom.launcher.utils.is_installed` — runtime check for optional dependencies; see `fastloom.extras` for the precomputed `X_INSTALLED` constants built on top of it.
- `fastloom.launcher.utils.setup_brokers` — instruments and constructs `RabbitSubscriber`/`KafkaSubscriber` (in that order, before `get_app()`) based on which settings the service inherits.
- `fastloom.launcher.utils.reload_app` — send `SIGHUP` to the Granian master process (gated by `FASTLOOM_GRANIAN_PID` so it is a safe no-op outside `launch`).

## Discovery contract

The launcher imports two files dynamically from `cwd`:

```python
# settings.py — must expose `Settings`, optionally `TenantSettings`
class Settings(...): ...
class TenantSettings(...): ...  # optional


# app.py — must expose `app: App`
from fastloom.launcher.schemas import App
app = App(...)
```

If `TenantSettings` is not defined, the launcher uses an empty `pydantic.BaseModel`. The settings module is `lru_cache`d, so the import is cheap on repeated access.

## `App` fields

```python
App(
    routes: list[tuple[APIRouter, str, str]] = [],
    internal_routes: list[tuple[APIRouter, str, str]] = [],
    mounts: list[tuple[str, ASGIApp] | tuple[str, ASGIApp, str]] = [],
    models: list[type[Document | UnionDoc | View]] = [],
    models_module: ModuleType | None = None,
    signals_module: ModuleType | None = None,
    healthchecks: list[Callable[[], Awaitable[None]]] = [],
    additional_instruments: list[Callable] = [],
    lifespan_fn: Lifespan = default_lifespan(),
    exception_handlers: list[tuple[int | type[Exception], handler]] = [],
    otel_sampling: logfire.SamplingOptions | None = None,
    cache_healthcheck: bool = False,
)
```

- **`routes`** — each tuple is `(router, prefix, openapi_tag)`, registered on the public FastAPI sub-app mounted at `API_PREFIX`.
- **`internal_routes`** — same tuple shape as `routes`, registered on the root app bare on `/` (never under `API_PREFIX`, excluded from OpenAPI/MCP), for in-cluster-only endpoints that the edge gateway must not expose.
- **`mounts`** — sub-ASGI apps mounted on the public sub-app (so reachable under `API_PREFIX`). Tuple is `(path, app)` or `(path, app, name)`.
- **`models_module`** — a package whose submodules each contain `beanie.Document` / `View` / `UnionDoc` subclasses. The launcher walks it via `pkgutil.iter_modules` and registers everything for Beanie.
- **`models`** — explicit list; takes precedence over `models_module`.
- **`signals_module`** — a package whose subpackages each contain RabbitMQ subscribers. The launcher imports them so FastStream registers the handlers.
- **`healthchecks`** — extra async callables run by the `/healthcheck` endpoint. Library-provided checks (Mongo, Rabbit, Redis) are added automatically when the corresponding capability is configured.
- **`additional_instruments`** — extra OpenTelemetry instrumentation callables run inside `InitMonitoring`. Use this for service-specific instruments like `instrument_asyncpg`.
- **`lifespan_fn`** — your service's lifespan. The launcher composes it with the library's internal lifespan(s) via `combine_lifespans` (LIFO entry/exit).
- **`exception_handlers`** — list of `(exc_class_or_status_code, handler)` pairs. `CustomI18NException` is registered automatically.
- **`otel_sampling`** — override OTel sampling via `logfire.SamplingOptions` (e.g. parent-based with a custom sampler).
- **`cache_healthcheck`** — when `True`, adds a Redis healthcheck handler.

`App` is a pydantic model with `arbitrary_types_allowed=True`. Validators auto-fill `models` from `models_module` and assert that `signals_module` is only set when `Settings` inherits from `RabbitmqSettings`.

## Startup order (load-bearing)

`fastloom/launcher/main.py` (`app()`) runs these steps in this exact order:

1. Construct `Configs(Settings, TenantSettings)` and load `tenants.yaml`.
2. If `Settings` inherits `LoggingSettings`, call `setup_logging`.
3. If `Settings` inherits `RabbitmqSettings`, construct `RabbitSubscriber(...)` **before** monitoring — so aio-pika instrumentation can attach.
4. Compose lifespans: the library's `lifespan` (Beanie init + Redis migrator + signal stream registration) + optional `mcp_lifespan` + your `App.lifespan_fn`.
5. Enter `InitMonitoring(...)` context — configures Logfire, Sentry, OpenTelemetry. Auto-enables instrumentation for Redis/Rabbit/Mongo/Pydantic-AI via `infer_instruments`.
6. Build `public_app` (owning `routes`, `mounts`, docs/OpenAPI, MCP, Rabbit/Kafka routers, `/healthcheck`, and optionally system endpoints when `SETTINGS_PUBLIC=True`), `internal_app` (owning `internal_routes`, bare `/healthcheck`, and bare system endpoints, with `openapi_url=None`), and an outer root `FastAPI` app (`openapi_url=None`, CORS, lifespan delegated to `public_app`) sharing `dependency_overrides`, `state`, and `openapi`.
7. Register CORS, HTTP cache, exception handlers, healthchecks, system endpoints, `internal_routes`, `routes`, `mounts`, MCP exact route (`/mcp` on `public_app`), and RabbitSubscriber/KafkaSubscriber routers.
8. Call `monitor.instrument(...)` **last** on `internal_app` and `public_app` (via `logfire.instrument_fastapi`), mount `public_app` at `API_PREFIX` and `internal_app` at `/` on the outer app, and eagerly compile route contexts via `iter_route_contexts(...)` so route annotations validate at startup rather than lazily on the first request.

Don't reorder these steps. If you need to inject behavior, hook into `App.lifespan_fn` or `App.additional_instruments`.

## `combine_lifespans`

Lifespans run in **insertion order on enter**, **reverse on exit** (LIFO), with their yielded dicts merged (later keys win on conflict).

```python
from fastloom.launcher.utils import combine_lifespans

app = FastAPI(lifespan=combine_lifespans(db_lifespan, mcp_lifespan, my_lifespan))
```

It accepts both FastAPI-style lifespans (yield `None`) and FastMCP-style (yield `dict`). This is what the launcher uses internally to merge the library's lifespan, the optional MCP lifespan, and your `App.lifespan_fn`.

## `LauncherSettings`

```python
class LauncherSettings(BaseModel):
    APP_HOST: EnvBackend[str] = EnvDefault("0.0.0.0")
    APP_PORT: int = 8000
    DEBUG: bool = True             # enables live reload
    WORKERS: int = 4
    SETTINGS_PUBLIC: bool = False  # when True, /tenant_* is reachable through API_PREFIX too
    LOOP: Loops = Loops.auto
    HTTP_MODE: HTTPModes = HTTPModes.auto
    BACKLOG: int = 1024
    BACKPRESSURE: int | None = None  # None -> server default (backlog // workers)
    ACCESS_LOG: bool = False
    RESPAWN_FAILED_WORKERS: bool = False
    RESPAWN_INTERVAL: float = 3.5          # seconds between spawning a replacement worker and stopping the old one
    WORKERS_LIFETIME: int | None = None    # rolling graceful worker respawn interval (seconds, >= 60; requires DEBUG=False)
    WORKERS_KILL_TIMEOUT: int | None = None  # max seconds to wait for graceful worker drain before force-kill
```

`APP_HOST` reads the environment variable of the same name when it is set (the `EnvBackend` idiom from [settings.md](settings.md)), so a container can rebind without touching `tenants.yaml`.

The system endpoints (`/tenant_schema`, `/tenant_settings`, `/reload`) are registered bare on `/` so the edge gateway (which only forwards `API_PREFIX`) cannot reach them. When `SETTINGS_PUBLIC=True`, `fastloom.tenant.handler.init_settings_endpoints` also mounts them under `API_PREFIX`. Keep `SETTINGS_PUBLIC` off in production unless you front the service with an auth layer.

## `reload_app`

Used by the system `/reload` endpoint and MongoDB auth-failure recovery to trigger a graceful Granian worker reload via `SIGHUP` (works in both `DEBUG=True` and `DEBUG=False`). Gated on `FASTLOOM_GRANIAN_PID == os.getppid()` and atomically deduplicated per reload generation via `O_CREAT | O_EXCL` inside a per-launch `0o700` directory (`FASTLOOM_RELOAD_DIR`) so calling it outside `launch` (tests, scripts, Celery) returns `False` instead of terminating the parent process, stale markers cannot persist across container restarts, and concurrent workers cannot trigger duplicate reloads. Note that Granian ignores `WORKERS_LIFETIME` whenever `DEBUG=True` (`reload=True`).

## Related

- [Settings & Configs](settings.md)
- [Tenant](tenant.md)
- [Observability](observability.md)
