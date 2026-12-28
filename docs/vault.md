# Secrets & Dynamic Credentials (HashiCorp Vault)

Fastloom integrates [HashiCorp Vault](https://www.vaultproject.io/) (`hvac`) under `fastloom.vault` via the `vault` extra, designed first for the **Vault Agent TCP `api_proxy`** sidecar pattern so application containers hold zero Vault credentials.

**Symbols at a glance**

- `fastloom.vault.settings.VaultSettings` — `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TOKEN_FILE`, `VAULT_ROLE_ID`, `VAULT_SECRET_ID`, `VAULT_APPROLE_MOUNT` (`approle`), `VAULT_NAMESPACE`, `VAULT_KV_MOUNT` (`secret`), `VAULT_SECRET_PATH`, `VAULT_DB_MOUNT` (`database`), `VAULT_VERIFY` (`True`). Connection/auth fields use `EnvBackend`.
- `fastloom.vault.lifehooks.VaultHandler` — `BoundSingleton` supporting tokenless Vault Agent TCP proxy (`api_proxy` with `use_auto_auth_token = "force"`), `VAULT_TOKEN_FILE`, `VAULT_TOKEN`, and AppRole auth; KV v2 `read_secret()` / `read_secret_cached()` / `write_secret()`; dynamic DB creds (`get_database_credentials()`, `renew_lease()`, `revoke_lease()`); and static rotated DB creds (`get_static_database_credentials()`). Fails fast when `VAULT_ADDR` is set and auth fails; stays disabled silently when `VAULT_ADDR` is unset.
- `fastloom.vault.lifehooks.resolve_vault_refs` — resolves `vault://<path>#<key>` (with optional `?mount=<mount>&version=<int>` before `#<key>`) references in `tenants.yaml`, cached per path.
- `fastloom.vault.db.VaultDatabaseLease` — background lease renewer and credential rotator for dynamic (`database/creds/<role>`) and static (`database/static-creds/<role>`) Vault database roles.
- `fastloom.vault.schemas.DatabaseCredentials` / `StaticDatabaseCredentials` — typed Pydantic models for dynamic and static rotated credentials.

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

Keep non-secret config in `tenants.yaml` and point any secret value at its own Vault KV v2 path using `vault://<path>#<key>` (with optional `?mount=<mount>&version=<int>` before `#<key>`). Paths are cached per `VaultHandler` instance so multiple keys on the same path make a single request to `vault-agent`.

```yaml
# tenants.yaml (prod)
default:
  VAULT_ADDR: http://assistant-vault-agent:8200
  VAULT_SECRET_PATH: assistant/prod            # optional bulk KV overlay
  OPENAI_KEY: vault://shared/llm/prod#openai
  CLICKHOUSE_DSN: vault://shared/clickhouse/prod#dsn
  LEGACY_TOKEN: vault://app/legacy?mount=kv-legacy&version=2#token
```

In local development, omit `VAULT_ADDR` and put plain values in `tenants.yaml`—`VaultHandler.enabled` stays `False` and `tenants.yaml` loads normally.

## Dynamic & static rotatable Postgres credentials

Set `POSTGRES_VAULT_ROLE` (and optionally `POSTGRES_VAULT_STATIC: true` for static rotated roles) with a credential-free `POSTGRES_DSN`:

```yaml
default:
  VAULT_ADDR: http://assistant-vault-agent:8200
  POSTGRES_DSN: postgresql+asyncpg://postgres-prod.query.consul:5432/assistant
  POSTGRES_VAULT_ROLE: postgres-assistant-prod
```

`PGManager` fetches credentials from Vault at startup, injects them on every new pool connection via SQLAlchemy's `do_connect` hook, renews/rotates them in the background during `PGManager.lifespan()`, and revokes the dynamic lease after `engine.dispose()` on shutdown.

Minimum Vault ACL policy for a service using KV v2 + dynamic Postgres creds:

```hcl
path "secret/data/assistant/prod" {
  capabilities = ["read"]
}

path "secret/data/shared/clickhouse/prod" {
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
from fastloom.vault.lifehooks import VaultHandler

secret = VaultHandler.read_secret("assistant/prod")
creds = VaultHandler.get_database_credentials("postgres-assistant-prod")
static_creds = VaultHandler.get_static_database_credentials("postgres-keep-remediator-prod")
VaultHandler.renew_lease(creds.lease_id)
VaultHandler.revoke_lease(creds.lease_id)
```
