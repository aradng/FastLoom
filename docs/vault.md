# Secrets & Dynamic Credentials (HashiCorp Vault)

Fastloom integrates [HashiCorp Vault](https://www.vaultproject.io/) (`hvac`) under `fastloom.vault` via the `vault` extra, designed first for a sidecar **Vault Proxy / Vault Agent** (`api_proxy { use_auto_auth_token = "force" }`) so application containers hold zero Vault credentials.

**Symbols at a glance**

- `fastloom.vault.settings.VaultSettings` — `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TOKEN_FILE`, `VAULT_ROLE_ID`, `VAULT_SECRET_ID`, `VAULT_APPROLE_MOUNT` (`approle`), `VAULT_NAMESPACE`, `VAULT_KV_MOUNT` (`secret`), `VAULT_SECRET_PATH`, `VAULT_DB_MOUNT` (`database`), `VAULT_RABBIT_MOUNT` (`rabbitmq`), `VAULT_DB_ROTATE_RATIO` (`0.5`), `VAULT_DB_FAILURE_BACKOFF` (`30.0`s), `VAULT_DB_STATIC_REFRESH_MARGIN` (`5.0`s), `VAULT_VERIFY` (`True` or CA bundle path), `VAULT_TIMEOUT` (`5.0`s). Connection/auth fields use `OptionalEnv` / `EnvBackend` (empty env strings normalize to defaults) and reject mutually conflicting auth methods.
- `fastloom.vault.lifehooks.VaultHandler` — thread-safe `BoundSingleton` supporting tokenless Vault Proxy/Agent (`api_proxy` with `use_auto_auth_token = "force"`), `VAULT_TOKEN_FILE` (auto-reloaded on mtime change or `403`), `VAULT_TOKEN`, and AppRole auth (auto-reauthenticated on `403`); KV v2 `read_secret(path, *, mount_point=None, version=None, cached=False)`; dynamic DB creds (`get_database_credentials()`, `renew_lease()`, `is_lease_valid()`, `revoke_lease()`); static rotated DB creds (`get_static_database_credentials()`); and dynamic RabbitMQ creds (`get_rabbitmq_credentials()`). Fails fast when `VAULT_ADDR` is set and `hvac` is missing or auth fails; stays disabled silently when `VAULT_ADDR` is unset.
- `fastloom.vault.utils.resolve_vault_refs` — resolves `vault://<path>#<key>` (with optional `?mount=<mount>&version=<int>` before `#<key>`, case-preserving) references in `tenants.yaml`, cached per path.
- `fastloom.credentials.CredentialProvider`, `register_credential_factory`, `resolve_credentials` — Vault-free strategy protocol and factory registry injected into SQL, Redis, MongoDB, and RabbitMQ managers so backend modules stay decoupled from `fastloom.vault`.
- `fastloom.vault.db.VaultDatabaseLease` — loop-free `CredentialProvider` implementation taking a `DynamicVaultRoleConfig` / `VaultRoleConfig` (or role string) for dynamic (`database/creds/<role>`, `rabbitmq/creds/<role>`) and static (`database/static-creds/<role>`) Vault roles; rotates lazily at `VAULT_DB_ROTATE_RATIO` (or `ttl - pool_recycle`), recovers out-of-band lease revocations via `sys/leases/lookup`, and revokes leases cleanly via `close()` / `revoke()`.
- `fastloom.cache.credentials.RedisCredentialProvider`, `build_credential_redis_pool`, `strip_redis_url_credentials` — Vault-free async Redis `CredentialProvider` adapter + connection subclasses for `RedisHandler` and `setup_http_cache`.
- `fastloom.db.sql.manager.SQLAlchemyManager.attach_credentials` — reusable `do_connect` + shutdown close helper for `PGManager` and any custom async `SQLAlchemyManager` subclass (MySQL, MariaDB, ClickHouse, secondary Postgres pools).
- `fastloom.db.lifehooks.init_db` / `close_db` — initializes `AsyncMongoClient` + Beanie with optional `CredentialProvider` / `MONGO_VAULT`, reuses the client in healthchecks and transactions, closes/revokes on shutdown, and triggers Granian `SIGHUP` reload on verified auth failures (pair with `WORKERS_LIFETIME` for proactive rolling rotation).
- `fastloom.signals.rabbit.depends.RabbitSubscriber` — accepts a `CredentialProvider` (or `RABBIT_VAULT`) via a `RobustConnection` subclass that refreshes credentials on every connect/reconnect and closes owned providers after broker shutdown.
- `fastloom.vault.schemas.VaultRef`, `DynamicVaultRoleConfig`, `VaultRoleConfig`, `BaseDatabaseCredentials`, `VaultLease`, `DatabaseCredentials`, `StaticDatabaseCredentials` — typed Pydantic models validating Vault references, role configs, leases, and credentials at the boundary.

## Setup (Vault Proxy sidecar — recommended)

Run a `vault proxy` (or `vault agent`) sidecar with AppRole `auto_auth` and `api_proxy`:

```hcl
# vault-proxy/proxy.hcl
auto_auth {
  method "approle" {
    config = {
      role_id_file_path                   = "/etc/vault/approle/role_id"
      secret_id_file_path                 = "/etc/vault/approle/secret_id"
      remove_secret_id_file_after_reading = false
    }
  }
}

api_proxy {
  use_auto_auth_token = "force"
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
}
```

Add the extra and inherit `VaultSettings` in `settings.py`—no Vault paths live in Python code:

```bash
uv add "fastloom[vault]"
```

```python
# settings.py
from fastloom.db.sql import PostgresSettings
from fastloom.settings.general import BaseGeneralSettings
from fastloom.vault.settings import VaultSettings


class Settings(BaseGeneralSettings, VaultSettings, PostgresSettings):
    OPENAI_KEY: str
```

## Referencing secrets in `tenants.yaml`

Keep non-secret config in `tenants.yaml` and point any secret value at its own Vault KV v2 path using `vault://<path>#<key>` (with optional `?mount=<mount>&version=<int>` before `#<key>`). Paths are cached per `VaultHandler` instance so multiple keys on the same path make a single request to the sidecar.

```yaml
# tenants.yaml (prod)
default:
  VAULT_ADDR: http://vault-proxy:8200
  VAULT_SECRET_PATH: my-service/prod           # optional bulk KV overlay
  OPENAI_KEY: vault://shared/llm/prod#openai
  LEGACY_TOKEN: vault://app/legacy?mount=kv-legacy&version=2#token
```

In local development, omit `VAULT_ADDR` and put plain values in `tenants.yaml`—`VaultHandler.enabled` stays `False` and `tenants.yaml` loads normally.

## Dynamic & static rotatable SQL credentials (`PGManager` & `SQLAlchemyManager`)

Set `POSTGRES_VAULT` to a Vault role name (shorthand string) or `{role, static, mount}` mapping alongside a credential-free `POSTGRES_DSN`:

```yaml
default:
  VAULT_ADDR: http://vault-proxy:8200
  POSTGRES_DSN: postgresql+asyncpg://postgres:5432/my_service
  POSTGRES_VAULT: postgres-my-service-prod
  # or:
  # POSTGRES_VAULT:
  #   role: postgres-my-service-prod
  #   static: true
  #   mount: database
```

`PGManager` delegates to `SQLAlchemyManager.attach_credentials(...)`, which resolves `POSTGRES_VAULT` (or an injected `CredentialProvider`) and injects credentials on every new pool connection via SQLAlchemy's `do_connect` hook—with no background polling loop (cached hits stay in-memory; refreshes are offloaded via `asyncio.to_thread` so Vault I/O never blocks the event loop):

- **Dynamic roles (`static: false`, default):** `VaultDatabaseLease` rotates lazily on `do_connect` at `min(ttl * VAULT_DB_ROTATE_RATIO, ttl - pool_recycle)` so pooled connections drain onto the new role before the old lease expires. On transient Vault errors during the overlap window it backs off by `VAULT_DB_FAILURE_BACKOFF` (`30.0`s) and keeps reusing the still-valid lease. Do **not** enable `vault proxy` response caching (`cache {}`) on `database/creds/*`, as proxy caching holds the old lease until `max_ttl` without an overlap window.
- **Static roles (`static: true`):** `VaultDatabaseLease` caches the rotated password until `ttl - VAULT_DB_STATIC_REFRESH_MARGIN` (`5.0`s) with the same unexpired backoff fallback; existing database sessions stay alive across password rotations.
- **Out-of-band revocation recovery:** If a connect fails, `on_auth_error()` verifies the cached dynamic lease against Vault via `sys/leases/lookup` (rate-limited by `VAULT_DB_FAILURE_BACKOFF`) and retries the connect once transparently if Vault confirms the lease was revoked—without minting roles during unrelated database outages.
- **Other SQL engines (MySQL, MariaDB, ClickHouse, secondary Postgres):** Any custom `SQLAlchemyManager` subclass gets the exact same zero-downtime rotation and shutdown cleanup by calling `self.attach_credentials(engine, config_or_provider, pool_recycle=...)` inside `get_engine()` (with optional `user_param` / `password_param` overrides for non-standard DBAPIs).
- On shutdown, `SQLAlchemyManager.close()` disposes the engine first and then closes owned providers (revoking active and still-unexpired prior dynamic leases).

## Dynamic & static rotatable Redis credentials (`RedisHandler`)

Set `REDIS_VAULT` to a Vault role name or `{role, static, mount}` mapping with a credential-free `REDIS_URL` (any credentials embedded in `REDIS_URL` are stripped automatically when `REDIS_VAULT` is set):

```yaml
default:
  VAULT_ADDR: http://vault-proxy:8200
  REDIS_URL: redis://redis:6379/0
  REDIS_VAULT: redis-my-service-prod
```

`RedisHandler` shares a single `CredentialProvider` (resolved from `REDIS_VAULT` or injected via `credentials=`) across `redis`, `redis_bytes`, `cache_backend`, and `setup_http_cache`—with zero polling and zero per-command listeners:

- **Connect & reconnect:** Authenticated via `RedisCredentialProvider` (`redis://` and `rediss://`) on every new socket connect/reconnect, with one transparent fresh-socket `AuthenticationError` retry backed by `on_auth_error()` (`sys/leases/lookup`) if a lease was revoked out-of-band.
- **Dynamic leases & live sockets:** Existing Redis connections stay authenticated on the initial user until disconnected; when Vault expires a dynamic lease (`ACL DELUSER`), Redis closes live sockets for that user. For zero-error dynamic `REDIS_VAULT` rotation on busy pools, either use a static Vault Redis role (`static: true`) or set `WORKERS_LIFETIME` below the dynamic lease TTL (with `DEBUG=False`) so workers roll gracefully before lease expiry.
- **Idle connections:** `redis-py`'s `ConnectionPool.ensure_connection()` detects closed sockets and reconnects with fresh credentials before issuing commands; `REDIS_HEALTH_CHECK_INTERVAL` (default `30`s) runs `PING` checks on idle sockets.
- **Healthcheck & shutdown:** `check_redis_connection` reuses `RedisHandler.redis`, and `RedisHandler.app_lifespan` closes pools and revokes owned dynamic leases on shutdown (re-initializing cleanly on subsequent lifespan cycles). Note: `setup_http_cache` with `REDIS_VAULT` shares `RedisHandler`'s authenticated pool and requires `fastloom[redis]`.

## Dynamic & static rotatable MongoDB credentials (`init_db` / `close_db`)

Set `MONGO_VAULT` to a Vault role name or `{role, static, mount}` mapping with a credential-free `MONGO_URI` (include `?authSource=admin` when Vault creates users in `admin`):

```yaml
default:
  VAULT_ADDR: http://vault-proxy:8200
  MONGO_URI: mongodb://mongo:27017/?authSource=admin
  MONGO_DATABASE: my_service
  MONGO_VAULT: mongo-my-service-prod
```

Because PyMongo binds SCRAM credentials immutably per `AsyncMongoClient`, rotation relies on Granian's graceful worker respawning with zero polling, zero background timers, and zero Beanie monkey-patching:

- **Proactive zero-downtime rotation:** Set `WORKERS_LIFETIME` in `LauncherSettings` below the Vault role TTL (e.g. `1800`s for a `1h` TTL) with `DEBUG=False` (Granian ignores `WORKERS_LIFETIME` when `DEBUG=True`). Granian rolls workers one by one—spawning the new worker with fresh Vault credentials, waiting `RESPAWN_INTERVAL` (`3.5`s default), then gracefully shutting down the old worker.
- **Out-of-band revocation:** Command auth failures (Mongo error codes `13` / `18`) verify the lease via `provider.on_auth_error()` (`sys/leases/lookup`) and send `SIGHUP` to the Granian master (`reload_app()`) only when Vault confirms the lease expired or was revoked.
- **Healthcheck, transactions & shutdown:** `check_mongo_connection` and `MongoTransactionManager` reuse the active client from `init_db`, and `close_db()` (wired automatically via `App.close()`) closes the client and revokes owned Vault leases during worker shutdown.

## Dynamic RabbitMQ credentials (`RabbitSubscriber`)

Set `RABBIT_VAULT` to a Vault `rabbitmq` secrets engine role name (or `{role, mount}`; RabbitMQ only supports dynamic roles) alongside a credential-free `RABBIT_URI`:

```yaml
default:
  VAULT_ADDR: http://vault-proxy:8200
  RABBIT_URI: amqp://rabbitmq:5672/
  RABBIT_VAULT: rabbitmq-my-service-prod
```

`RabbitSubscriber` uses a `VaultDatabaseLease(..., engine="rabbitmq")` and attaches a `RobustConnection` subclass to both the FastStream broker and the DLX topology connection:

- **Connect & reconnect:** Fresh credentials are applied to the AMQP URL on every connect/reconnect, with one immediate `sys/leases/lookup` retry on `AuthenticationError` / `ProbableAuthenticationError`.
- **Proactive rotation:** When a dynamic RabbitMQ lease expires, RabbitMQ drops the active AMQP connection with `320 CONNECTION_FORCED` and `aio_pika` reconnects with a fresh lease. To avoid even brief reconnect blips on busy consumers, set `WORKERS_LIFETIME` below the dynamic lease TTL with `DEBUG=False` so Granian rolls workers gracefully before lease expiry.
- **Shutdown:** The router lifespan closes the broker first (allowing in-flight messages to drain), then closes the topology connection and revokes the active Vault lease.

Minimum Vault ACL policy for a service using KV v2 + dynamic database/Redis/MongoDB/RabbitMQ creds (with `token_no_default_policy = true`):

```hcl
path "secret/data/my-service/prod" {
  capabilities = ["read"]
}

path "database/creds/postgres-my-service-prod" {
  capabilities = ["read"]
}

path "database/creds/redis-my-service-prod" {
  capabilities = ["read"]
}

path "database/creds/mongo-my-service-prod" {
  capabilities = ["read"]
}

path "rabbitmq/creds/rabbitmq-my-service-prod" {
  capabilities = ["read"]
}

path "sys/leases/lookup" {
  capabilities = ["update"]
}

path "sys/leases/revoke" {
  capabilities = ["update"]
  allowed_parameters = {
    "lease_id" = [
      "database/creds/postgres-my-service-prod/*",
      "database/creds/redis-my-service-prod/*",
      "database/creds/mongo-my-service-prod/*",
      "rabbitmq/creds/rabbitmq-my-service-prod/*",
    ]
  }
}

path "auth/token/lookup-self" {
  capabilities = ["read"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}
```

## Runtime API

```python
from fastloom.vault.lifehooks import VaultHandler

secret = VaultHandler.read_secret("my-service/prod")
creds = VaultHandler.get_database_credentials("postgres-my-service-prod")
static_creds = VaultHandler.get_static_database_credentials("postgres-static-role")
rabbit_creds = VaultHandler.get_rabbitmq_credentials("rabbitmq-my-service-prod")
lease = VaultHandler.renew_lease(creds.lease_id)
VaultHandler.revoke_lease(creds.lease_id)
```
