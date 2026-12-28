# Secrets (HashiCorp Vault)

Fastloom integrates [HashiCorp Vault](https://www.vaultproject.io/) (`hvac`) under `fastloom.vault` via the `vault` extra.

**Symbols at a glance**

- `fastloom.vault.VaultSettings` — `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_ROLE_ID`, `VAULT_SECRET_ID`, `VAULT_APPROLE_MOUNT` (`approle`), `VAULT_NAMESPACE`, `VAULT_KV_MOUNT` (`secret`), `VAULT_SECRET_PATH`, `VAULT_DB_MOUNT` (`database`), `VAULT_VERIFY` (`True`). Connection/auth fields use `EnvBackend` so they can come from env vars or `tenants.yaml`.
- `fastloom.vault.VaultHandler` — `BoundSingleton` supporting Token and AppRole auth, KV v2 `read_secret()` / `write_secret()`, dynamic DB credentials (`get_database_credentials()`), and lease renewal (`renew_lease()`).
- `fastloom.vault.DatabaseCredentials` — typed Pydantic model for dynamic Vault database leases (`username`, `password`, `lease_id`, `lease_duration`, `renewable`).

## Setup

```bash
uv add "fastloom[vault]"
```

```python
# settings.py
from fastloom.settings.general import BaseGeneralSettings
from fastloom.vault import VaultSettings


class Settings(BaseGeneralSettings, VaultSettings): ...
```

## Startup KV v2 secret overlay

When `Settings` inherits `VaultSettings`, `Configs` initializes `VaultHandler` before validating service settings. If `VAULT_SECRET_PATH` is set and Vault authenticates, `Configs` reads that KV v2 secret and overlays its keys onto the `default:` block from `tenants.yaml` before validating `Settings` and per-tenant overrides.

When `VAULT_ADDR` is unset (e.g. local development), `VaultHandler.enabled` stays `False` and `Configs` reads `tenants.yaml` as usual.

## Runtime API

```python
from fastloom.vault import VaultHandler

secret = VaultHandler.read_secret("assistant/prod")
creds = VaultHandler.get_database_credentials("ai-prod")
VaultHandler.renew_lease(creds.lease_id)
```
