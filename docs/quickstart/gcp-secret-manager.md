# Quickstart: GCP Secret Manager

Rotate a GCP service account key kept in Secret Manager, with no person in the loop. About ten minutes to a first rotation, then the soak before the revoke.

You need Python 3.12 or later, the `gcloud` CLI on PATH and signed in as you (never as the service account being rotated), and Application Default Credentials for the store (`gcloud auth application-default login`, or workload identity on a runner).

## 1. Install

```bash
uv tool install 'freshkey[gcp]==0.4.0'        # or: pip install 'freshkey[gcp]==0.4.0'
```

From source: `uv tool install 'freshkey[gcp] @ git+https://github.com/Wellocution/freshkey@v0.4.0'`.

The `gcp` extra adds google-auth, used by the store and by the provider's verify step.

## 2. The secret

GCP keeps one payload per secret, so each key is its own secret. The location `prod:/ci:GCP_SA_KEY` is the secret `acme-ci-GCP_SA_KEY` in project `acme-prod` (the environment's `prefix`, the path segments and the key, joined with `-`).

```bash
gcloud secrets create acme-ci-GCP_SA_KEY --project acme-prod --data-file=current-key.json
```

`current-key.json` is the service account's current key file (raw JSON, or base64 of it). Delete the file afterwards.

## 3. freshkey.yaml

```yaml
paths:
  registry: registry.yaml
  journal: journal.jsonl
secret_store:
  type: gcp-secret-manager
  environments:
    prod: {project: acme-prod, prefix: acme-}
journal:
  shared: gs://acme-freshkey/journal.jsonl
  state_dir: .freshkey-state
kill_switch:
  type: gcs-object
  uri: gs://acme-freshkey/paused
timezone: UTC
environments: [prod]
```

```bash
gcloud storage buckets create gs://acme-freshkey --project acme-prod
echo false | gcloud storage cp - gs://acme-freshkey/paused
```

The kill switch is read only by `freshkey window`, the scheduled run; write `true` to it to stop the next window.

Commands you run write their journal to `paths.journal`. The machine that runs the window writes to the Cloud Storage object instead (set `ROTATION_JOURNAL=gs://acme-freshkey/journal.jsonl` there), and `journal.shared` lets `--status` here read what it did. See [../concepts.md](../concepts.md#journal-and-local-state). `journal.state_dir` is relative to the working directory, so run commands from this folder.

## 4. registry.yaml

```yaml
version: 2
credentials:
  - id: gcp-ci-deployer
    locations: ["prod:/ci:GCP_SA_KEY"]
    vendor: gcp
    provider:
      module: gcp_sa_key
      service_account: ci-deployer@acme-prod.iam.gserviceaccount.com
      verify:
        url: https://cloudresourcemanager.googleapis.com/v1/projects/acme-prod
        scopes: [https://www.googleapis.com/auth/cloud-platform]
        expect_status: 200
    risk: R2
    mechanism: custom
    cadence: 7d
    last_rotated: null
    soak: 1d
    copies_outside_store: []
    consumers:
      - {kind: plain, name: nightly deploy job, pickup: next-run}
    usage_signal: Cloud Monitoring service account key authn events
    verify: a token minted with the new key reads the project
    runbook: null
    notes: ""
```

`verify` is required: freshkey signs a token with the new key for `scopes` and calls `url` (`method` defaults to `GET`, `expect_status` to 200). `service_account` names the account for permission rendering; the rotation reads the account from the stored key.

The soak must be at least 4 hours: GCP publishes key use about 3 hours late, and the delete must wait for it. A `7d` cadence puts the entry in the window (`window.cadence_days`, default 1 to 7 days), so a scheduled `freshkey window --execute` rotates it weekly.

```bash
freshkey check --json
```

## 5. Plan

```bash
freshkey gcp-ci-deployer --json
```

Read-only. Exit 0 means it can run. A `BLOCKED` preflight, or an error naming the reason (the account already has 10 keys, `gcloud` runs as the account being rotated, `verify` lacks `url` or `scopes`), exits 1.

## 6. Rotate

```bash
freshkey gcp-ci-deployer --execute --json
```

freshkey runs `gcloud iam service-accounts keys create` into a 0700 temporary folder, reads the key into memory and deletes the file, verifies it, then adds a version to the secret. It checks the new version number is the one it read plus one, and pins the old version.

## 7. Status and revoke

```bash
freshkey gcp-ci-deployer --status --json
```

Cloud Monitoring reports authentications per key, so the usage gate can show the old key unused. Exit 75 means wait until `waiting.earliest`.

```bash
freshkey gcp-ci-deployer --revoke --execute --json
```

The revoke is two steps: the first call disables the old key (reversible) and exits 75; a call after `delete_after` (default: the soak) deletes it.

## Approvals

`gcp_sa_key` never asks a person anything and may run headless. A provider that needs a person stops with exit 77 and a `needs_approval` record; rerun with `--approve <step>` only on that person's yes. With `"interactive": true` (a manual mint such as `generic_manual`'s), `--approve` does not apply: hand the person the exact command to run in a terminal. See [../reference/json-output.md](../reference/json-output.md).

## Permissions

The store's roles are in [../connectors/gcp-secret-manager.md](../connectors/gcp-secret-manager.md), the journal's in [../connectors/gs-journal.md](../connectors/gs-journal.md) and the kill switch's in [../connectors/gcs-object.md](../connectors/gcs-object.md). The provider needs to list, create, disable and delete the account's keys (for example `roles/iam.serviceAccountKeyAdmin` on that account) and `roles/monitoring.viewer` on its project for the usage reading [Unverified: the key role is inferred from the `gcloud` calls; `monitoring.viewer` is what the provider's permission rendering grants].

## Where things live

| What | Where |
| --- | --- |
| Values and versions | Secret Manager, `projects/acme-prod/secrets/acme-ci-GCP_SA_KEY` |
| Journal | `journal.jsonl` for commands you run; `gs://acme-freshkey/journal.jsonl` for the window's machine |
| Local state | `.freshkey-state/state.jsonl` |
| Kill switch | `gs://acme-freshkey/paused`. Only `freshkey window` reads it. |
