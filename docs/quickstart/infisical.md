# Quickstart: Infisical

Rotate a vendor API token kept in Infisical, where a Secret Sync copies it to the platform that runs your service. About ten minutes to a first rotation, then the soak before the revoke.

You need Python 3.12 or later, the `infisical` CLI on PATH and signed in (`infisical login`), an Infisical project, and a vendor whose API can create, list and delete keys (the `http_token` provider). Examples use a made-up vendor at `https://api.acme.example`.

Infisical is freshkey's first-class store: it is what freshkey runs on in production, and the one store with topology. freshkey can see its Secret Syncs, imports and `${...}` references, so it finds folders that receive the value without being listed and blocks a revoke that could strand them. It does not see past a sync's destination: list each workload that reads a synced copy outside a deploying platform (below).

## 1. Install

```bash
uv tool install 'freshkey==0.4.0'        # or: pipx install 'freshkey==0.4.0', or pip install 'freshkey==0.4.0'
```

From source: `uv tool install 'git+https://github.com/Wellocution/freshkey@v0.4.0'`. The Infisical store needs no extra; it calls the `infisical` CLI only to get a token.

## 2. The values

The location `prod:/billing:ACME_API_TOKEN` is the secret `ACME_API_TOKEN` in folder `/billing` of the environment slug `prod`. Create both secrets in the Infisical UI or CLI:

- `prod:/billing:ACME_API_TOKEN`: the current token.
- `prod:/acme-admin:ACME_ADMIN_TOKEN`: a token that may manage the vendor's keys.

## 3. freshkey.yaml

```yaml
paths:
  registry: registry.yaml
  journal: journal.jsonl
  reach_map: reach.yaml
  step_targets: targets.yaml
reach_map_rerender: "a run from a machine whose identity can read every value in the project"
secret_store:
  type: infisical
  host: https://infisical.acme.example
  project: 00000000-0000-0000-0000-000000000000
journal:
  state_dir: .freshkey-state
timezone: UTC
environments: [prod]
```

```bash
echo '{}' > targets.yaml
```

- `host` and `project` are your Infisical base URL and project id. On Infisical Cloud the host is `https://app.infisical.com` (US) or `https://eu.infisical.com` (EU). `environments` must be the project's environment slugs.
- `paths.step_targets` lists syncs you trigger by hand; `{}` means none.
- `paths.reach_map` and `reach_map_rerender` are required with this store, but the file need not exist and both matter only for headless runs. A run you start reads syncs and references live. A headless run reads the map, which lists where each value reaches, instead of following references on every check; when the file is missing (here, until you keep one) or stale it renders the map in process, which needs value read across the project. When that render fails, the error says `reach map stale: re-render with` followed by `reach_map_rerender`, so write there what your team should do.
- `journal.state_dir` is relative to the working directory, so run commands from this folder. To run `freshkey window` on a schedule, add a `kill_switch` as in [the local quickstart](local-files.md#run-it-on-a-schedule).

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
      - {kind: store-scope, scope: "prod:/billing", pickup: sync-redeploy}
    usage_signal: none; the key API reports no per-key use
    verify: GET /v1/me with the new key
    runbook: null
    notes: ""
```

A `store-scope` consumer is a store folder whose readers are the Secret Syncs that copy it. A sync to Render or Heroku is judged by the deploys at its destination, which needs `deploy_signals.render_token` or `heroku_token` in `freshkey.yaml` ([render](../connectors/render.md), [heroku](../connectors/heroku.md)). A sync to GitHub or GCP Secret Manager counts once it succeeds, so list each workload that reads that destination as its own consumer with a pickup or signal. A sync to any other destination reads `UNKNOWN` and blocks the revoke until a destination plugin can judge it. Any other folder that receives the value through a reference or an import must also be listed as a consumer, or it blocks the revoke.

```bash
freshkey check --json
```

## 5. Plan

```bash
freshkey acme-api-token --json
```

Read-only. Besides the steps and preflight, the plan lists `references`: locations whose value is a `${...}` reference rather than a literal, which freshkey leaves alone because they follow the literal it writes. Unlike the other stores, there is no `readers` warning: Infisical's topology is visible. Exit 0 means it can run; a `BLOCKED` preflight exits 1.

On the first rotation `old.key_id` is null; add the vendor's id for the current key and the fingerprint from `old.value_fps` to the end of the provider block so the revoke can name it:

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

freshkey mints, verifies, writes the new value in one batch request per folder, and pins the old version. Infisical's syncs then push the value; a sync with auto-redeploy restarts the service. The report's `syncs` lists the syncs that reach the written folders and their state.

## 7. Status and revoke

```bash
freshkey acme-api-token --status --json
```

Status shows each sync and destination deploy since the write. Exit 75 means wait until `waiting.earliest`; exit 0 with `"revoke_allowed": true` means:

```bash
freshkey acme-api-token --revoke --execute --json
```

Revoke refuses if Infisical serves the pinned old value again anywhere it was written.

## Approvals

`http_token` never asks a person anything. A provider that needs a person stops with exit 77 and a `needs_approval` record; rerun with `--approve <step>` only on that person's yes. With `"interactive": true` (a manual mint such as `generic_manual`'s), `--approve` does not apply: hand the person the exact command to run in a terminal. See [../reference/json-output.md](../reference/json-output.md).

## Headless runs

With `FRESHKEY_HEADLESS=1`, freshkey signs in as a machine identity: set `INFISICAL_ROTATOR_IDENTITY_ID`, and run on a host with an AWS role (Infisical AWS IAM auth, the default) or a GCP service account (GCP ID token auth, with `INFISICAL_ROTATOR_LOGIN_METHOD=gcp-id-token`). See [../connectors/infisical.md](../connectors/infisical.md).

## Where things live

| What | Where |
| --- | --- |
| Values and versions | Infisical, project `00000000-...`, environment `prod` |
| Journal | `journal.jsonl` (`paths.journal`), or `ROTATION_JOURNAL` when set |
| Local state | `.freshkey-state/state.jsonl` |
