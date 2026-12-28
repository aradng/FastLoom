# Secrets & Dynamic Credentials (HashiCorp Vault)

Fastloom integrates [HashiCorp Vault](https://www.vaultproject.io/) (`hvac`) under `fastloom.vault` via the `vault` extra, designed first for the **Vault Agent TCP `api_proxy`** sidecar pattern so application containers hold zero Vault credentials.

**Symbols at a glance**

- `fastloom.vault.VaultSettings` — `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TOKEN_FILE`, `VAULT_ROLE_ID`, `VAULT_SECRET_ID`, `VAULT_APPROLE_MOUNT` (`approle`), `VAULT_NAMESPACE`, `VAULT_KV_MOUNT` (`secret`), `VAULT_SECRET_PATH`, `VAULT_DB_MOUNT` (`database`), `VAULT_VERIFY` (`True`). Connection/auth fields use `EnvBackend`.
- `fastloom.vault.VaultSecret` / `VaultBackend` / `VaultDefault` — Pydantic field validators (mirroring `EnvBackend` / `EnvDefault`) that bind individual settings fields to their own Vault KV v2 `path`, `key`, `mount_point`, and `version`, falling back cleanly to `tenants.yaml`, env vars, or defaults when Vault is disabled.
- `fastloom.vault.VaultHandler` — `BoundSingleton` supporting tokenless Vault Agent TCP proxy (`api_proxy` with `use_auto_auth_token = "force"`), `VAULT_TOKEN_FILE`, `VAULT_TOKEN`, and AppRole auth; KV v2 `read_secret()` / `write_secret()`; dynamic DB creds (`get_database_credentials()`, `renew_lease()`, `revoke_lease()`); and static rotated DB creds (`get_static_database_credentials()`).
- `fastloom.vault.VaultDatabaseLease` — background lease renewer and credential rotator for dynamic (`database/creds/<role>`) and static (`database/static-creds/<role>`) Vault database roles.
- `fastloom.vault.DatabaseCredentials` / `StaticDatabaseCredentials` — typed Pydantic models for dynamic and static rotated credentials.

## Setup (Vault Agent TCP proxy — recommended)

Run a `vault-agent` sidecar with AppRole `auto_auth` and `api_proxy`:

```hcl
# vault-agent/agent.hcl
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

Point the service at the sidecar with no token in the app container:

```bash
uv add "fastloom[vault]"
```

```yaml
# tenants.yaml (or VAULT_ADDR env var)
default:
  VAULT_ADDR: http://vault-agent:8200
  VAULT_SECRET_PATH: assistant/prod
```

```python
# settings.py
from fastloom.db.sql import PostgresSettings
from fastloom.settings.general import BaseGeneralSettings
from fastloom.vault import VaultSettings


class Settings(BaseGeneralSettings, VaultSettings, PostgresSettings): ...
```

## Combining `tenants.yaml`, `EnvBackend`, and per-field `VaultSecret`

`tenants.yaml` and Vault work side-by-side: keep non-secret config and local dev values in `tenants.yaml`, overlay a shared KV v2 secret via `VAULT_SECRET_PATH`, and bind individual fields to their own Vault paths with `VaultSecret` + `VaultDefault`:

```python
from typing import Annotated

from fastloom.settings.general import BaseGeneralSettings
from fastloom.settings.utils import EnvBackend
from fastloom.vault import VaultBackend, VaultDefault, VaultSecret, VaultSettings


class Settings(BaseGeneralSettings, VaultSettings):
    # Separate path + custom key; required in prod, falls back to tenants.yaml locally
    OPENAI_API_KEY: Annotated[
        str, VaultSecret("shared/llm", key="openai_key")
    ] = VaultDefault()

    # Separate path, key defaults to field name ("STRIPE_KEY"), explicit fallback
    STRIPE_KEY: Annotated[str, VaultSecret("billing/stripe")] = VaultDefault(
        "sk_test_local"
    )

    # Custom KV v2 mount + pinned version
    LEGACY_TOKEN: Annotated[
        str, VaultSecret("app/legacy", key="token", mount_point="kv-legacy", version=2)
    ] = VaultDefault("")

    # Default VAULT_SECRET_PATH (exact mirror of EnvBackend[T])
    WEBHOOK_SECRET: VaultBackend[str] = VaultDefault("dev-secret")

    # Composed with EnvBackend (Vault > env > tenants.yaml > default)
    SHARED_API_KEY: EnvBackend[
        Annotated[str, VaultSecret("shared/api", key="api_key")]
    ] = VaultDefault("dev")
```

Paths are cached per `VaultHandler` instance during validation so multiple fields referencing the same Vault path make a single HTTP request to `vault-agent`.

## Startup KV v2 secret overlay

When `Settings` inherits `VaultSettings`, `Configs` initializes `VaultHandler` before validating service settings. If `VAULT_SECRET_PATH` is set and Vault authenticates, `Configs` reads that KV v2 secret and overlays its keys onto the `default:` block from `tenants.yaml` before validating `Settings` and per-tenant overrides.

When `VAULT_ADDR` is unset (e.g. local development), `VaultHandler.enabled` stays `False` and `Configs` reads `tenants.yaml` as usual.

## Dynamic & static rotatable Postgres credentials

Set `POSTGRES_VAULT_ROLE` (and optionally `POSTGRES_VAULT_STATIC: true` for static rotated roles) with a credential-free `POSTGRES_DSN`:

```yaml
default:
  VAULT_ADDR: http://vault-agent:8200
  POSTGRES_DSN: postgresql+asyncpg://postgres-prod.query.consul:5432/assistant
  POSTGRES_VAULT_ROLE: postgres-assistant-prod
```

`PGManager` fetches credentials from Vault at startup, injects them on every new pool connection via SQLAlchemy's `do_connect` hook, renews/rotates them in the background during `PGManager.lifespan()`, and revokes the dynamic lease after `engine.dispose()` on shutdown.

Minimum Vault ACL policy for a service using KV v2 + dynamic Postgres creds:

```hcl
path "secret/data/assistant/*" {
  capabilities = ["read"]
}

path "database/creds/postgres-assistant-prod" {
  capabilities = ["read"]
}

path "sys/leases/renew" {
  capabilities = ["update"]
}

path "sys/leases/revoke" {
  capabilities = ["update"]
}
```

## Runtime API

```python
from fastloom.vault import VaultHandler

secret = VaultHandler.read_secret("assistant/prod")
creds = VaultHandler.get_database_credentials("postgres-assistant-prod")
static_creds = VaultHandler.get_static_database_credentials("postgres-keep-remediator-prod")
VaultHandler.renew_lease(creds.lease_id)
VaultHandler.revoke_lease(creds.lease_id)
```
