# Quickstart: AWS Secrets Manager

Rotate an AWS IAM user's access key, kept in AWS Secrets Manager, with no person in the loop. About ten minutes to a first rotation, then the soak before the revoke.

You need Python 3.12 or later, the `aws` CLI on PATH, and an AWS login (profile, SSO or instance role) that may manage the IAM user's keys and read and write the secret.

## 1. Install

```bash
uv tool install 'freshkey[aws]==0.4.0'        # or: pip install 'freshkey[aws]==0.4.0'
```

From source: `uv tool install 'freshkey[aws] @ git+https://github.com/Wellocution/freshkey@v0.4.0'`.

The `aws` extra adds boto3 for the store. The IAM provider calls the `aws` CLI.

## 2. The secret

The store keeps several keys as one JSON `SecretString`. The location `prod:/ci-deployer:AWS_ACCESS_KEY_ID` is the field `AWS_ACCESS_KEY_ID` of the secret `acme/prod/ci-deployer` (the environment's `prefix` plus the path).

```bash
aws secretsmanager create-secret --name acme/prod/ci-deployer \
  --secret-string file://current-key.json
```

where `current-key.json` holds `{"AWS_ACCESS_KEY_ID": "...", "AWS_SECRET_ACCESS_KEY": "..."}` for the user's current key. Delete the file afterwards.

The IAM user must have only that one key: IAM allows two, and freshkey mints the second beside it.

## 3. freshkey.yaml

```yaml
paths:
  registry: registry.yaml
  journal: journal.jsonl
secret_store:
  type: aws-secrets-manager
  environments:
    prod: {region: us-east-1, prefix: acme/prod/}
journal:
  shared: s3://acme-freshkey/journal.jsonl
  region: us-east-1
  state_dir: .freshkey-state
kill_switch:
  type: aws-ssm-parameter
  name: /acme/freshkey/paused
  region: us-east-1
timezone: UTC
environments: [prod]
```

```bash
aws ssm put-parameter --name /acme/freshkey/paused --value false --type String --region us-east-1
```

Use a `String` parameter, not a `SecureString`: the switch is read without decryption.

The kill switch is read only by `freshkey window`, the scheduled run; write `true` to it to stop the next window.

Commands you run write their journal to `paths.journal`. The machine that runs the window writes to the S3 object instead (set `ROTATION_JOURNAL=s3://acme-freshkey/journal.jsonl` there, and create the bucket first), and `journal.shared` lets `--status` here read what it did. See [../concepts.md](../concepts.md#journal-and-local-state).

`journal.state_dir` is relative to the working directory, so run commands from this folder.

## 4. registry.yaml

```yaml
version: 2
credentials:
  - id: aws-ci-deployer
    locations:
      - "prod:/ci-deployer:AWS_ACCESS_KEY_ID"
      - "prod:/ci-deployer:AWS_SECRET_ACCESS_KEY"
    vendor: aws
    provider:
      module: aws_iam_access_key
      iam_user: ci-deployer
    risk: R2
    mechanism: custom
    cadence: 7d
    last_rotated: null
    soak: 1d
    copies_outside_store: []
    consumers:
      - {kind: plain, name: nightly deploy job, pickup: next-run}
    usage_signal: IAM access key last used
    verify: sts get-caller-identity with the new key returns the same user
    runbook: null
    notes: ""
```

`aws_iam_access_key` finds the IAM user from the stored key itself; `iam_user` is still required: the runner's permission rendering and, on a store with topology, its reach map read it. `freshkey check` does not catch a missing one; on such a store the window leaves the entry out of the map and blocks it, and its log names `provider.iam_user`. Optional provider keys: `key_id_key` and `secret_key` (the key names, defaults `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`) and `verify_timeout_s` (default 60).

A `7d` cadence puts the entry in the window (`window.cadence_days`), so a scheduled `freshkey window --execute` rotates it weekly. Its soak must be at least 10 minutes and end at least 6 hours before the next window.

```bash
freshkey check --json
```

## 5. Plan

```bash
freshkey aws-ci-deployer --json
```

Read-only: the old key's id and user, its status and last use, the steps and the preflight. Exit 0 means it can run; a `BLOCKED` preflight (for example the user already has two keys) exits 1.

## 6. Rotate

```bash
freshkey aws-ci-deployer --execute --json
```

freshkey runs `aws iam create-access-key` for a second key, verifies it with `aws sts get-caller-identity` using only the new key (no profile or role reachable), and writes both fields to the secret with `PutSecretValue`. AWS labels the new version `AWSCURRENT` and the old one `AWSPREVIOUS`; freshkey checks that and pins the old version.

## 7. Status and revoke

```bash
freshkey aws-ci-deployer --status --json
```

IAM reports a key's last use, so the usage gate can show the old key unused. IAM publishes it with a lag of up to about four hours, which freshkey accounts for. Exit 75 means wait until `waiting.earliest`.

```bash
freshkey aws-ci-deployer --revoke --execute --json
```

The revoke is two steps: first the old key is made inactive (reversible at once), then, after `delete_after` (default: the soak), deleted. The first call exits 75 after the deactivation; run it again later.

## Approvals

`aws_iam_access_key` never asks a person anything and may run headless (`FRESHKEY_HEADLESS=1`). A provider that needs a person stops with exit 77 and a `needs_approval` record; rerun with `--approve <step>` only on that person's yes. With `"interactive": true` (a manual mint such as `generic_manual`'s), `--approve` does not apply: hand the person the exact command to run in a terminal. See [../reference/json-output.md](../reference/json-output.md).

## Permissions

The store's policy is in [../connectors/aws-secrets-manager.md](../connectors/aws-secrets-manager.md), the journal's in [../connectors/s3-journal.md](../connectors/s3-journal.md) and the kill switch's in [../connectors/aws-ssm-parameter.md](../connectors/aws-ssm-parameter.md). The provider needs, on the IAM user: `iam:ListAccessKeys`, `iam:CreateAccessKey`, `iam:UpdateAccessKey`, `iam:DeleteAccessKey` and `iam:GetAccessKeyLastUsed` [Unverified: read from the CLI calls in the provider, not from an AWS policy reference].

## Where things live

| What | Where |
| --- | --- |
| Values and versions | Secrets Manager, `acme/prod/ci-deployer` |
| Journal | `journal.jsonl` for commands you run; `s3://acme-freshkey/journal.jsonl` for the window's machine |
| Local state | `.freshkey-state/state.jsonl` |
| Kill switch | SSM parameter `/acme/freshkey/paused`. Only `freshkey window` reads it. |
