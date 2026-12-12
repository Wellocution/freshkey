# vault-kv2 (store)

Tier: emulated (library CI runs it against a Vault dev server, `tests/servers.sh`). Entry point: `freshkey.stores` `vault-kv2`. Extra: none. Code: `src/freshkey/stores/vault_kv2.py`.

HashiCorp Vault's KV version 2 secrets engine over its HTTP API. The location `env:/a/b:KEY` is the field `KEY` of the KV secret `<prefix>/a/b` in the environment's mount. Versions are Vault's integers, so freshkey can pin the old version and roll back to it. A write replaces only its own fields, with a check-and-set on the version it read.

## Settings

Installation config, the `secret_store` block (or one entry of `secret_stores`):

```yaml
secret_store:
  type: vault-kv2
  address: https://vault.acme.example:8200
  namespace: acme
  auth:
    method: approle
    role_id_env: VAULT_ROLE_ID
    secret_id_env: VAULT_SECRET_ID
    mount: approle
  environments:
    staging: {mount: secret, prefix: acme/staging}
    prod: {mount: secret, prefix: acme/prod}
```

| Key | Required | Meaning |
| --- | --- | --- |
| `address` | yes | Vault's base URL: `https://`, or plain `http://` only to a loopback address. |
| `namespace` | no | Sent as `X-Vault-Namespace` (Vault Enterprise and HCP). |
| `auth.method` | yes | `token` or `approle`. |
| `auth.token_env` | with `token` | The environment variable holding the token. |
| `auth.token_file` | with `token`, instead of `token_env` | A file holding the token, relative to the config file. |
| `auth.role_id_env`, `auth.secret_id_env` | with `approle` | Environment variables holding the role id and secret id. |
| `auth.mount` | no | The AppRole mount, default `approle`. |
| `environments.<env>.mount` | yes | The KV v2 mount. |
| `environments.<env>.prefix` | no | A path prefix inside the mount, default empty. |

Two environments in one mount need prefixes where neither equals nor starts the other by path segment (`app` and `app/staging` overlap; `app` and `app2` do not); the store refuses them otherwise.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `POST /v1/auth/{mount}/login` (AppRole) | `auth.client_token` | Login body is `role_id` and `secret_id`. | C |
| Every request | | Token in `X-Vault-Token`; namespace in `X-Vault-Namespace`. | D |
| `GET /v1/{mount}/data/{path}` | `data.data`, `data.metadata.version` | 404 means the secret is absent. | A, S |
| `GET /v1/{mount}/data/{path}?version=N` | `data.data`, `data.metadata.version` | A deleted or destroyed version answers 404 with null data. | A, S |
| `GET /v1/{mount}/metadata/{path}` | `created_time`, `versions` | `created_time` identifies the secret, so a deleted and recreated secret reads as another one and an old pin refuses. | A, M |
| `POST /v1/{mount}/data/{path}` | | Body `{"options": {"cas": N}, "data": {...}}` replaces the version's data. A stale `cas` answers 400 with a "check-and-set" error; the store re-reads and retries once. | A, S, D |

Version listing reads each version's data and treats a 404 or null data as gone. A future `deletion_time` that `delete_version_after` sets at write time does not hide a live version, because Vault treats a version as deleted only once that time has passed (S). Skipping every version with a `deletion_time` would break rollback and revoke on such mounts, so the listing follows the data read.

## Minimum permissions

For mount `secret` and prefix `acme/prod`. The store never creates a secret, so `create` is not needed.

```hcl
path "secret/data/acme/prod/*" {
  capabilities = ["read", "update"]
}
path "secret/metadata/acme/prod/*" {
  capabilities = ["read"]
}
```

## Known limits

- No retry on 412, 429, 500 or 503 (D lists them as retryable). A failed request fails the step.
- A version pruned by `max_versions` (default 10) or deleted cannot be pinned or rolled back to (A). On a shared KV secret, keep one credential per secret so other writes do not push the pinned version out.
- Auth methods: token and AppRole only. Kubernetes auth is not supported.
- No topology: readers that are not listed as consumers cannot be detected.

## Sources

Read on 2026-11-12.

- A: https://developer.hashicorp.com/vault/api-docs/secret/kv/kv-v2
- D: https://developer.hashicorp.com/vault/api-docs
- S: https://raw.githubusercontent.com/hashicorp/vault-plugin-secrets-kv/main/path_data.go
- M: https://raw.githubusercontent.com/hashicorp/vault-plugin-secrets-kv/main/path_metadata.go
- C: https://developer.hashicorp.com/vault/api-docs/auth/approle
- P: https://developer.hashicorp.com/vault/docs/concepts/policies
- Q: https://developer.hashicorp.com/vault/api-docs/system/quotas-config

Emulator: `vault server -dev` (the `hashicorp/vault` image) runs every KV v2 feature in memory. Machine-readable API: `GET /v1/sys/internal/specs/openapi`.
