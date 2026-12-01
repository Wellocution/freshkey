# Example grants

Least-privilege policies for the two identities an installation has, written for the names in [../aws-secrets-manager/](../aws-secrets-manager/) and [../gcp-secret-manager/](../gcp-secret-manager/). Every statement comes from a connector record under [../../docs/connectors/](../../docs/connectors/) or from a provider's documented calls; nothing here is broader than its source. Replace `REGION`, `ACCOUNT` and the example names, and add one provider statement per enrolled credential.

| Identity | Who | Why it differs |
| --- | --- | --- |
| operator | The person, or the agent acting for them, who runs the first rotations by hand. | Writes the store and calls the vendor for the credentials it rotates. Reads the runner's journal so `--status` sees it; does not write it. Reads the kill switch; only people allowed to pause get the write. |
| runner | The scheduler's workload identity that runs `freshkey window --execute`. | Everything the enrolled credentials need, plus write on the one journal object and on the kill switch, which it sets when a window stops on a failure. |

The runner can mint and revoke every credential enrolled in its installation. Give it its own role, bound to the scheduler's workload identity (an instance profile, IRSA, GitHub OIDC), never a long-lived key.

## AWS

[aws-runner.json](aws-runner.json) and [aws-operator.json](aws-operator.json).

| `Sid` | Needed by | Source |
| --- | --- | --- |
| `KillSwitch`, `KillSwitchRead` | the `aws-ssm-parameter` kill switch | [aws-ssm-parameter.md](../../docs/connectors/aws-ssm-parameter.md): read and write to pause; `ssm:GetParameter` alone to check |
| `Journal`, `JournalRead`, `JournalSegments` | the `s3://` journal | [s3-journal.md](../../docs/connectors/s3-journal.md): get and put on the object and its numbered segments, list on the bucket. The `s3:prefix` condition is the one in [../../deploy/ec2/instance-role-policy.json](../../deploy/ec2/instance-role-policy.json) |
| `SecretStore` | the `aws-secrets-manager` store, for the credential `aws-ci-deployer` | [aws-secrets-manager.md](../../docs/connectors/aws-secrets-manager.md): the four calls the store makes. A secret's ARN ends in `-` and six random characters, hence `ci-deployer-*` |
| `RotateAccessKeys` | the `aws_iam_access_key` provider, for the IAM user `ci-deployer` | [the AWS quickstart](../../docs/quickstart/aws-secrets-manager.md#permissions) [Unverified: read from the CLI calls in the provider, not from an AWS policy reference] |

Not in the files, add only when they apply:

- A customer managed KMS key on the secret needs `kms:Decrypt` and `kms:GenerateDataKey` on that key, with the `kms:ViaService` condition shown in the store's record. The default `aws/secretsmanager` key needs nothing.
- `freshkey doctor` checks AWS grants with `iam:SimulatePrincipalPolicy` on the caller's own role or user. Without it doctor reports those plugins as `unchecked` ("iam:SimulatePrincipalPolicy is denied to this identity") instead of listing what is missing. Granting it is optional.
- A person who may pause and resume the window needs `ssm:PutParameter` on the kill switch parameter as well.
- Deny `s3:DeleteObject` on the journal object to everyone and turn on bucket versioning ([../../deploy/ec2/README.md](../../deploy/ec2/README.md)).

For GitHub Actions the runner role's trust policy admits only GitHub's OIDC provider with `token.actions.githubusercontent.com:sub` equal to `repo:<owner>/<repo>:environment:rotation` and `aud` equal to `sts.amazonaws.com` ([../../deploy/github-actions/README.md](../../deploy/github-actions/README.md)).

## GCP

[gcp-roles.md](gcp-roles.md).

## Vault and Kubernetes

The Vault policy is in [../vault-kv2/README.md](../vault-kv2/README.md#policy) and the Kubernetes Roles in [../kubernetes/README.md](../kubernetes/README.md#roles). On those stores the operator and the runner hold the same policy on the store; they differ only in the journal and kill switch grants above.

## What these files do not cover

- The vendor management token an `http_token` entry names in `management_token`. Its scope is the vendor's to define: it must be able to create, list and delete keys, and nothing else if the vendor allows that. It is a secret in your store, created by a person with vendor admin access.
- Pickups: each pickup kind's record lists its own permissions (for example "Secrets: read and write" for `github-actions-secret`).
- Checking them. After a person applies a policy, run `freshkey doctor --json` as that identity; its `missing` list names any grant the identity still lacks.
