# Secrets & Dynamic Credentials (HashiCorp Vault)

Fastloom integrates [HashiCorp Vault](https://www.vaultproject.io/) (`hvac`) under `fastloom.vault` via the `vault` extra, designed first for a sidecar **Vault Proxy / Vault Agent** (`api_proxy { use_auto_auth_token = "force" }`) so application containers hold zero Vault credentials.

**Symbols at a glance**

- `fastloom.vault.settings.VaultSettings` — `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TOKEN_FILE`, `VAULT_ROLE_ID`, `VAULT_SECRET_ID`, `VAULT_APPROLE_MOUNT` (`approle`), `VAULT_NAMESPACE`, `VAULT_KV_MOUNT` (`secret`), `VAULT_SECRET_PATH`, `VAULT_DB_MOUNT` (`database`), `VAULT_DB_FAILURE_BACKOFF` (`30.0`s), `VAULT_DB_STATIC_REFRESH_MARGIN` (`5.0`s), `VAULT_VERIFY` (`True` or CA bundle path), `VAULT_TIMEOUT` (`5.0`s). Connection/auth fields use `OptionalEnv` / `EnvBackend` (empty env strings normalize to defaults) and reject mutually conflicting auth methods.
- `fastloom.vault.lifehooks.VaultHandler` — thread-safe `BoundSingleton` supporting tokenless Vault Proxy/Agent (`api_proxy` with `use_auto_auth_token = "force"`), `VAULT_TOKEN_FILE` (auto-reloaded on mtime change or `403`), `VAULT_TOKEN`, and AppRole auth (auto-reauthenticated on `403`); KV v2 `read_secret(path, *, mount_point=None, version=None, cached=False)`; dynamic DB creds (`get_database_credentials()`, `renew_lease()`, `revoke_lease()`); and static rotated DB creds (`get_static_database_credentials()`). Fails fast when `VAULT_ADDR` is set and `hvac` is missing or auth fails; stays disabled silently when `VAULT_ADDR` is unset.
- `fastloom.vault.utils.resolve_vault_refs` — resolves `vault://<path>#<key>` (with optional `?mount=<mount>&version=<int>` before `#<key>`, case-preserving) references in `tenants.yaml`, cached per path.
- `fastloom.vault.db.VaultDatabaseLease` — loop-free credential manager for dynamic (`database/creds/<role>`) and static (`database/static-creds/<role>`) Vault database roles; rotates dynamic credentials lazily on `do_connect` with an overlap window larger than `POSTGRES_POOL_RECYCLE` so existing connections drain cleanly before the prior lease expires.
- `fastloom.vault.schemas.VaultRef`, `BaseDatabaseCredentials`, `VaultLease`, `DatabaseCredentials`, `StaticDatabaseCredentials` — typed Pydantic models validating Vault references, leases, and credentials at the boundary.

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

## Dynamic & static rotatable Postgres credentials

Set `POSTGRES_VAULT_ROLE` (and optionally `POSTGRES_VAULT_STATIC: true` for static rotated roles) with a credential-free `POSTGRES_DSN`:

```yaml
default:
  VAULT_ADDR: http://vault-proxy:8200
  POSTGRES_DSN: postgresql+asyncpg://postgres:5432/my_service
  POSTGRES_VAULT_ROLE: postgres-my-service-prod
```

`PGManager` fetches credentials from Vault at startup and injects them on every new pool connection via SQLAlchemy's `do_connect` hook—with no background polling loop (cached hits stay in-memory; refreshes are offloaded via `asyncio.to_thread` so Vault I/O never blocks the event loop):

- **Dynamic roles (`POSTGRES_VAULT_STATIC: false`, default):** `VaultDatabaseLease` rotates lazily on `do_connect` once the lease enters its overlap window (leaving `> POSTGRES_POOL_RECYCLE` before Vault revokes the previous role, e.g. `default_ttl = 2h` with default `POSTGRES_POOL_RECYCLE = 30m`). Pooled connections drain onto the new role naturally before the old one expires; on transient Vault errors during the overlap window it backs off by `VAULT_DB_FAILURE_BACKOFF` (`30.0`s) and keeps reusing the still-valid lease. Do **not** enable `vault proxy` response caching (`cache {}`) on `database/creds/*`, as proxy caching holds the old lease until `max_ttl` without an overlap window.
- **Static roles (`POSTGRES_VAULT_STATIC: true`):** `VaultDatabaseLease` caches the rotated password until `ttl - VAULT_DB_STATIC_REFRESH_MARGIN` (`5.0`s) with the same unexpired backoff fallback; existing PostgreSQL sessions stay alive across `ALTER USER` rotations.
- On shutdown, `PGManager.close()` disposes the engine first and then revokes the active (and any still-unexpired prior) dynamic leases.

Minimum Vault ACL policy for a service using KV v2 + dynamic Postgres creds (with `token_no_default_policy = true`):

```hcl
path "secret/data/my-service/prod" {
  capabilities = ["read"]
}

path "database/creds/postgres-my-service-prod" {
  capabilities = ["read"]
}

path "sys/leases/revoke" {
  capabilities = ["update"]
  allowed_parameters = {
    "lease_id" = ["database/creds/postgres-my-service-prod/*"]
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
lease = VaultHandler.renew_lease(creds.lease_id)
VaultHandler.revoke_lease(creds.lease_id)
```
