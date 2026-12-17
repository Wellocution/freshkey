# Quickstart: Kubernetes Secrets

Rotate a vendor API token kept in a Kubernetes Secret, and restart the Deployment that reads it. About ten minutes to a first rotation, then the soak before the revoke.

You need Python 3.12 or later, a cluster, a kubeconfig context whose user signs in with a bearer token (or run freshkey in the cluster with a service account), and a vendor whose API can create, list and delete keys (the `http_token` provider). Examples use a made-up vendor at `https://api.acme.example`.

## 1. Install

```bash
uv tool install 'freshkey==0.4.2'        # or: pipx install 'freshkey==0.4.2', or pip install 'freshkey==0.4.2'
```

From source: `uv tool install 'git+https://github.com/Wellocution/freshkey@v0.4.2'`. The Kubernetes store and rollout consumer need no extra.

## 2. The Secret

The location `prod:/billing:ACME_API_TOKEN` is `data.ACME_API_TOKEN` of the Secret `billing` in the environment's namespace. Each path segment must be a lowercase DNS-1123 label; `/a/b` is the Secret `a.b`.

```bash
kubectl -n acme-prod create secret generic billing --from-literal=ACME_API_TOKEN=<the current token>
kubectl -n acme-prod create secret generic acme-admin --from-literal=ACME_ADMIN_TOKEN=<a token that may manage keys>
```

A Secret that External Secrets Operator or another controller fills is overwritten from its source. Rotate such a value at its source instead.

## 3. freshkey.yaml

```yaml
paths:
  registry: registry.yaml
  journal: journal.jsonl
secret_store:
  type: kubernetes
  kubeconfig: kubeconfig.yaml
  environments:
    prod: {namespace: acme-prod, context: acme-prod}
journal:
  state_dir: .freshkey-state
timezone: UTC
environments: [prod]
```

`kubeconfig` is relative to this file. Leave it out to sign in with the pod's service account. `journal.state_dir` is relative to the working directory. In a cluster, set `ROTATION_JOURNAL` to a remote journal (`s3://`, `gs://` or `postgres://`) so the record survives the pod. To run `freshkey window` on a schedule, add a `kill_switch` as in [the local quickstart](local-files.md#run-it-on-a-schedule).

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
        name: billing deployment
        pickup: restart
        pickups:
          - kind: kubernetes-rollout
            sources: ["prod:/billing:ACME_API_TOKEN"]
            workload: deployment/billing
            namespace: acme-prod
            context: acme-prod
    usage_signal: none; the key API reports no per-key use
    verify: GET /v1/me with the new key
    runbook: null
    notes: ""
```

```bash
freshkey check --json
```

## 5. Plan

```bash
freshkey acme-api-token --json
```

Read-only. Exit 0 means it can run; a `BLOCKED` preflight exits 1. On the first rotation `old.key_id` is null; add the vendor's id for the current key and the fingerprint from `old.value_fps` to the end of the provider block so the revoke can name it:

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

## 6. Rotate and restart

```bash
freshkey acme-api-token --execute --json
freshkey acme-api-token --pickup --execute --json
```

The first command mints, verifies and writes the Secret (a PUT with the `resourceVersion` it read). The second restarts `deployment/billing` the way `kubectl rollout restart` does and waits until the rollout is complete and every pod started after the write. `freshkey window` does both in one run.

The store keeps no versions, so there is no rollback to the old value: a failed step goes forward. `http_token` revokes by id, so it works here; a provider that needs the old value to revoke is refused before it mints.

## 7. Status and revoke

```bash
freshkey acme-api-token --status --json
freshkey acme-api-token --revoke --execute --json
```

Status exits 75 while the soak or the rollout is pending, and 0 with `"revoke_allowed": true` when the revoke may run.

## Approvals

`http_token` never asks a person anything. A provider that needs a person stops with exit 77 and a `needs_approval` record; rerun with `--approve <step>` only on that person's yes. With `"interactive": true` (a manual mint such as `generic_manual`'s), `--approve` does not apply: hand the person the exact command to run in a terminal. See [../reference/json-output.md](../reference/json-output.md).

## Permissions

Roles for the store and the rollout are in [../connectors/kubernetes.md](../connectors/kubernetes.md) and [../connectors/kubernetes-rollout.md](../connectors/kubernetes-rollout.md).

## Where things live

| What | Where |
| --- | --- |
| Values | The Secrets in `acme-prod` (no history) |
| Journal | `journal.jsonl` (`paths.journal`), or `ROTATION_JOURNAL` when set |
| Local state | `.freshkey-state/state.jsonl` |
