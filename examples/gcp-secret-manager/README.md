# Example: GCP Secret Manager

A service account key kept in Secret Manager, rotated with `gcp_sa_key`, with the shared journal and the kill switch as Cloud Storage objects. Needs `freshkey[gcp]`, the `gcloud` CLI on `PATH` signed in as you (never as the account being rotated), and Application Default Credentials. Records: [store](../../docs/connectors/gcp-secret-manager.md), [journal](../../docs/connectors/gs-journal.md), [kill switch](../../docs/connectors/gcs-object.md).

## What the files assume

GCP keeps one payload per secret, so each key is its own secret. The location `prod:/ci:GCP_SA_KEY` is the secret `acme-ci-GCP_SA_KEY` in project `acme-prod`: the environment's `prefix`, the path segments and the key, joined with `-`. A path segment or key that itself holds `-` is refused. Only global secrets are supported, not regional ones.

## Replace

| In | Placeholder | With |
| --- | --- | --- |
| `freshkey.yaml` | `project`, `prefix` | the project id and the secret id prefix of this environment |
| `freshkey.yaml` | `journal.shared` | the journal object the runner writes |
| `freshkey.yaml` | `kill_switch.uri` | an object that holds `false` |
| `registry.yaml` | `id`, `locations`, `service_account` | your credential and the service account's email |
| `registry.yaml` | `provider.verify` | a URL the new key must be able to call, the scopes to sign for, and the status to expect |
| `registry.yaml` | `consumers` | every reader of the secret, each with how it picks up a new value |
| `registry.yaml` | `risk`, `cadence`, `soak` | your choices; the soak must be at least `4h` because GCP publishes key use about 3 hours late |

## Resources a person creates once

```bash
gcloud storage buckets create gs://acme-freshkey --project acme-prod
echo false | gcloud storage cp - gs://acme-freshkey/paused
```

The roles for the operator and the runner are in [../grants/gcp-roles.md](../grants/gcp-roles.md).

## Journal

Commands a person or an agent runs by hand write their journal to `paths.journal`, the local file. The runner sets `ROTATION_JOURNAL=gs://acme-freshkey/journal.jsonl` and writes there. `journal.shared` is read only: it lets `--status` on your machine see what the runner did.

## Usage and revoke

Cloud Monitoring reports authentications per key. The revoke is two calls: the first disables the old key (reversible) and exits 75; a call after `delete_after` (default: the soak) deletes it. A service account holds at most 10 keys; the plan refuses at the limit.
