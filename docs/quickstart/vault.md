# Quickstart: HashiCorp Vault (KV v2)

Rotate one vendor API token kept in Vault, and have a service of yours reload it through a webhook. About ten minutes once Vault is reachable, then the soak before the revoke.

You need Python 3.12 or later, a Vault server with a KV v2 mount, a token or AppRole that the policy below allows, and a vendor whose API can create, list and delete keys (the `http_token` provider). Examples use a made-up vendor at `https://api.acme.example` and a service at `https://worker.acme.example`.

To try it without a real Vault, run `vault server -dev`. It serves plain http on `127.0.0.1:8200` with KV v2 mounted at `secret/`, so set `export VAULT_ADDR=http://127.0.0.1:8200` for the `vault` commands below and `address: http://127.0.0.1:8200` in step 3. To try it without a real vendor too, run `freshkey demo-vendor` and use the provider block from the [local quickstart's registry.yaml](../../src/freshkey/quickstart/registry.yaml).

## 1. Install

```bash
uv tool install 'freshkey==0.4.2'        # or: pipx install 'freshkey==0.4.2', or pip install 'freshkey==0.4.2'
```

From source: `uv tool install 'git+https://github.com/Wellocution/freshkey@v0.4.2'`. The Vault store needs no extra.

## 2. Put the values in Vault

The location `prod:/billing:ACME_API_TOKEN` is the field `ACME_API_TOKEN` of the KV secret `acme/prod/billing` in mount `secret` (the environment's `prefix` plus the path).

```bash
vault kv put secret/acme/prod/billing ACME_API_TOKEN=<the current token>
vault kv put secret/acme/prod/acme-admin ACME_ADMIN_TOKEN=<a token that may manage keys>
```

freshkey's identity needs this policy (more in [../connectors/vault-kv2.md](../connectors/vault-kv2.md)):

```hcl
path "secret/data/acme/prod/*" {
  capabilities = ["read", "update"]
}
path "secret/metadata/acme/prod/*" {
  capabilities = ["read"]
}
```

## 3. freshkey.yaml

In a new folder:

```yaml
paths:
  registry: registry.yaml
  journal: journal.jsonl
secret_store:
  type: vault-kv2
  address: https://vault.acme.example:8200
  auth:
    method: token
    token_env: VAULT_TOKEN
  environments:
    prod: {mount: secret, prefix: acme/prod}
journal:
  state_dir: .freshkey-state
timezone: UTC
environments: [prod]
```

```bash
export VAULT_TOKEN=<your token>
```

For AppRole instead of a token: `auth: {method: approle, role_id_env: VAULT_ROLE_ID, secret_id_env: VAULT_SECRET_ID}`. For Vault Enterprise or HCP, add `namespace`. A dev server needs `address: http://127.0.0.1:8200`.

`journal.state_dir` is relative to the working directory, so run commands from this folder. To run `freshkey window` on a schedule, add a `kill_switch` as in [the local quickstart](local-files.md#run-it-on-a-schedule).

## 4. registry.yaml

```yaml
version: 2
credentials:
  - id: acme-api-token
    locations: ["prod:/billing:ACME_API_TOKEN"]
    vendor: acme
    provider:
      module: http_token
      base_url: https://api.acme.example
      management_token: prod:/acme-admin:ACME_ADMIN_TOKEN
      mint: {path: /v1/keys, body: {name: freshkey, scopes: [billing:write]}, value: data.secret, id: data.id}
      verify: {path: /v1/me}
      list: {path: /v1/keys, items: data, id: id}
      revoke: {path: "/v1/keys/{id}"}
    risk: R2
    mechanism: custom
    cadence: 7d
    last_rotated: null
    soak: 1d
    copies_outside_store: []
    consumers:
      - kind: plain
        name: acme-worker
        pickup: redeploy
        pickups:
          - kind: webhook
            sources: ["prod:/billing:ACME_API_TOKEN"]
            pickup_url: https://worker.acme.example/freshkey/reload
            status_url: https://worker.acme.example/freshkey/status
    usage_signal: none; the key API reports no per-key use
    verify: GET /v1/me with the new key
    runbook: null
    notes: ""
```

The `webhook` pickup POSTs `{"credential", "fingerprints": {"ACME_API_TOKEN": "<sha256 hex>"}}` to your service, then polls `status_url` until it reports the same fingerprints or a `deployed_at` after the POST. The contract is in [../connectors/webhook-consumer.md](../connectors/webhook-consumer.md).

```bash
freshkey check --json
```

## 5. Plan

```bash
freshkey acme-api-token --json
```

Read-only. It shows `old.value_fps`, the steps, the version it will pin under `prior_versions`, the consumers that redeploy (`redeploy`) and the preflight. The webhook pickup itself shows under `--pickup` (step 6). Exit 0 means it can run; a `BLOCKED` preflight exits 1.

On the first rotation `old.key_id` is null: freshkey cannot yet tell which vendor key the stored token is. Add the current key's id (from the vendor's console) and its fingerprint (from `old.value_fps`) to the end of the provider block, so the revoke can name it:

```yaml
    provider:
      module: http_token
      base_url: https://api.acme.example
      management_token: prod:/acme-admin:ACME_ADMIN_TOKEN
      mint: {path: /v1/keys, body: {name: freshkey, scopes: [billing:write]}, value: data.secret, id: data.id}
      verify: {path: /v1/me}
      list: {path: /v1/keys, items: data, id: id}
      revoke: {path: "/v1/keys/{id}"}
      legacy_id: key_123
      legacy_fp: 1a2b3c4d
```

## 6. Rotate

```bash
freshkey acme-api-token --execute --json
```

freshkey mints a new key, verifies it, writes it to Vault with a check-and-set on the version it read, and pins the old version. Vault keeps versions, so a failed step before the revoke can roll back to the pinned version.

Then run the pickup, which calls your service's reload webhook and waits for its status:

```bash
freshkey acme-api-token --pickup --json             # plan the pickup
freshkey acme-api-token --pickup --execute --json   # run it
```

A single-credential `--execute` writes the store and stops; `--pickup` delivers. `freshkey window` does both in one run.

## 7. Status and revoke

```bash
freshkey acme-api-token --status --json
```

Exit 75 with `waiting.condition` `soak` or `cutover` means come back at `waiting.earliest`. Exit 0 with `"revoke_allowed": true` means the revoke may run. Check it once more without acting, then revoke:

```bash
freshkey acme-api-token --revoke --json
freshkey acme-api-token --revoke --execute --json
```

## Approvals

`http_token` never asks a person anything, and its `mint.body` must request the same scopes as the key it replaces ([providers.md](../providers.md)). A provider that needs a person stops with exit 77 and a `needs_approval` record. Show its `action` to the person; on their yes, rerun the same command with `--approve <step>`. With `"interactive": true` (a manual mint such as `generic_manual`'s), `--approve` does not apply: hand the person the exact command to run in a terminal. See [../reference/json-output.md](../reference/json-output.md).

## Where things live

| What | Where |
| --- | --- |
| Values and versions | Vault, `secret/acme/prod/...` |
| Journal | `journal.jsonl` (`paths.journal`). For several machines use `s3://`, `gs://` or `postgres://` (see [../concepts.md](../concepts.md#journal-and-local-state)). |
| Local state | `.freshkey-state/state.jsonl` |
