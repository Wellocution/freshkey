# Example: AWS Secrets Manager

An IAM user's access key kept in one Secrets Manager secret, rotated with `aws_iam_access_key`, with the shared journal in S3 and the kill switch in an SSM parameter. Needs `freshkey[aws]` and the `aws` CLI (version 2) on `PATH`. Records: [store](../../docs/connectors/aws-secrets-manager.md), [journal](../../docs/connectors/s3-journal.md), [kill switch](../../docs/connectors/aws-ssm-parameter.md).

## What the files assume

The store keeps several keys as one JSON `SecretString`. The locations `prod:/ci-deployer:AWS_ACCESS_KEY_ID` and `prod:/ci-deployer:AWS_SECRET_ACCESS_KEY` are two fields of the secret `acme/prod/ci-deployer` (the environment's `prefix` plus the path). The secret must exist. The IAM user must hold only one access key: IAM allows two, and freshkey mints the second beside it.

AWS Systems Manager Parameter Store is supported as a kill switch only, not as a secret store.

## Replace

| In | Placeholder | With |
| --- | --- | --- |
| `freshkey.yaml` | `region`, `prefix` | the secret's region and name prefix (keep the trailing `/`); add `profile` per environment if you use named profiles |
| `freshkey.yaml` | `journal.shared`, `journal.region` | the journal object the runner writes, and its bucket's region |
| `freshkey.yaml` | `kill_switch.name`, `kill_switch.region` | a `String` parameter (never `SecureString`) that holds `false` |
| `registry.yaml` | `id`, `locations`, `iam_user` | your credential and the IAM user's name |
| `registry.yaml` | `consumers` | every reader of the secret, each with how it picks up a new value |
| `registry.yaml` | `risk`, `cadence`, `soak` | your choices |

## Resources a person creates once

```bash
aws s3api create-bucket --bucket acme-freshkey --region us-east-1
aws s3api put-bucket-versioning --bucket acme-freshkey --versioning-configuration Status=Enabled
aws ssm put-parameter --name /acme/freshkey/paused --value false --type String --region us-east-1
```

Do not create the journal object by hand: the runner's first append creates it (as `journal.jsonl.000001`; later segments follow beside it). The policies for the operator and the runner are in [../grants/](../grants/).

## Journal

Commands a person or an agent runs by hand write their journal to `paths.journal`, the local file. The runner sets `ROTATION_JOURNAL=s3://acme-freshkey/journal.jsonl` and writes there. `journal.shared` is read only: it lets `--status` on your machine see what the runner did. Only the runner's identity should be able to write the S3 object.

## Usage and revoke

IAM reports each key's last use, with a lag of up to about four hours that freshkey accounts for. The revoke is two calls: the first makes the old key inactive (reversible) and exits 75; a call after `delete_after` (default: the soak) deletes it.
