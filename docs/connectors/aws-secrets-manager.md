# aws-secrets-manager (store)

Tier: emulated (library CI runs it against a moto, `tests/servers.sh`). Entry point: `freshkey.stores` `aws-secrets-manager`. Extra: `freshkey[aws]` (boto3). Code: `src/freshkey/stores/aws_secrets_manager.py`.

AWS Secrets Manager through boto3. The location `env:/a/b:KEY` is the field `KEY` of the JSON object in the `SecretString` of the secret `<prefix>a/b`, in the environment's region and profile. AWS names versions by UUID, so a version's number is its `CreatedDate` in epoch milliseconds and a pin matches both that number and the `VersionId`.

## Settings

```yaml
secret_store:
  type: aws-secrets-manager
  environments:
    staging: {region: us-east-1, prefix: acme/staging/, profile: acme-staging}
    prod: {region: us-east-1, prefix: acme/prod/}
  endpoint_url: http://localhost:4566
```

| Key | Required | Meaning |
| --- | --- | --- |
| `environments.<env>.region` | yes | The AWS region. |
| `environments.<env>.prefix` | no | Prepended to the path to form the secret name, default empty. Include the trailing `/`. |
| `environments.<env>.profile` | no | An AWS profile. Without it boto3's default credential chain applies. |
| `endpoint_url` | no | Another endpoint, such as LocalStack. |

Two environments with the same profile and region need prefixes where neither equals nor starts the other (`app/` and `app/staging/` both reach `app/staging/x`); the store refuses them otherwise. Two profiles reaching one account in one region need the same, which freshkey cannot see offline.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GetSecretValue(SecretId, VersionStage="AWSCURRENT")` | `ARN`, `Name`, `VersionId`, `SecretString`, `CreatedDate` | AWSCURRENT is the default stage. `CreatedDate` carries milliseconds (shown by example, not promised in words). | [2] |
| `ListSecretVersionIds(IncludeDeprecated=True)`, paginated | `Versions[].VersionId`, `CreatedDate` | Includes versions without a staging label. A page may have no entries and still a `NextToken`. | [3] |
| `GetSecretValue(SecretId, VersionId=...)` | `SecretString` | Reads a listed version by id. `VersionId` names any version, with no staging-label restriction [2]; the docs do not say a deprecated version stays readable until AWS removes it [5]. [Unverified] | [2], [5] |
| `PutSecretValue(SecretId, SecretString, ClientRequestToken=<uuid4>)` | | Without `VersionStages`, AWS moves AWSCURRENT to the new version and AWSPREVIOUS to the one it replaced. The token becomes the `VersionId`. | [1] |
| `DescribeSecret(SecretId)` after the put | `VersionIdsToStages` | AWSPREVIOUS must be the version the store read, AWSCURRENT the one it put; otherwise another client wrote in between and the store raises. The docs do not say whether DescribeSecret right after a put can lag. [Unverified] A lagging read raises a false overwrite alarm rather than missing one. | [4] |

boto3's standard retry mode retries throttling and 5xx errors before the store sees them [9].

## Minimum permissions

Replace REGION, ACCOUNT and the prefix. Add the KMS statement only for a customer managed key; the `aws/secretsmanager` key already allows same-account callers [7].

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "secretsmanager:GetSecretValue",
        "secretsmanager:PutSecretValue",
        "secretsmanager:DescribeSecret",
        "secretsmanager:ListSecretVersionIds"
      ],
      "Resource": "arn:aws:secretsmanager:REGION:ACCOUNT:secret:acme/prod/*"
    },
    {
      "Effect": "Allow",
      "Action": ["kms:Decrypt", "kms:GenerateDataKey"],
      "Resource": "arn:aws:kms:REGION:ACCOUNT:key/KEY-ID",
      "Condition": {"StringEquals": {"kms:ViaService": "secretsmanager.REGION.amazonaws.com"}}
    }
  ]
}
```

The resource format and the four actions' resource type come from the Service Authorization Reference [12].

## Known limits

- AWS removes deprecated versions once a secret has more than 100, but not versions younger than 24 hours [5], [6]. Many writes to one secret before a revoke can still lose the pinned version; keep one credential per secret where that matters.
- PutSecretValue should not run more than once every 10 minutes at a sustained rate [1].
- No topology: readers that are not listed as consumers cannot be detected.
- LocalStack dates versions to the second, so two writes in one second share a version number there.

## Sources

1. AWS, [PutSecretValue](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_PutSecretValue.html) (stage movement, the token as `VersionId`, the sustained write rate), read 2026-11-12.
2. AWS, [GetSecretValue](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_GetSecretValue.html) (`VersionId`, `VersionStage`, `CreatedDate`), read 2026-11-13.
3. AWS, [ListSecretVersionIds](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_ListSecretVersionIds.html) (`IncludeDeprecated`, paging), read 2026-11-12.
4. AWS, [DescribeSecret](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_DescribeSecret.html) (`VersionIdsToStages`, labeled versions without a value), read 2026-11-13.
5. AWS, [What's in a Secrets Manager secret?](https://docs.aws.amazon.com/secretsmanager/latest/userguide/whats-in-a-secret.html) (staging labels, deprecated versions, pruning), read 2026-11-13.
6. AWS, [Secrets Manager quotas](https://docs.aws.amazon.com/secretsmanager/latest/userguide/reference_limits.html) (version limits), read 2026-11-12.
7. AWS, [Secret encryption and decryption](https://docs.aws.amazon.com/secretsmanager/latest/userguide/security-encryption.html) (the `aws/secretsmanager` key), read 2026-11-12.
8. AWS, [Common errors](https://docs.aws.amazon.com/secretsmanager/latest/apireference/CommonErrors.html) (error codes), read 2026-11-12.
9. AWS, [boto3 retries](https://docs.aws.amazon.com/boto3/latest/guide/retries.html) (standard retry mode), read 2026-11-12.
10. moto, [secretsmanager](https://docs.getmoto.org/en/latest/docs/services/secretsmanager.html) (emulator coverage), read 2026-11-12.
11. LocalStack, [Secrets Manager](https://docs.localstack.cloud/user-guide/aws/secretsmanager/) (emulator coverage), read 2026-11-12.
12. AWS, [Service reference JSON for Secrets Manager](https://servicereference.us-east-1.amazonaws.com/v1/secretsmanager/secretsmanager.json) (the secret ARN format, the resource for each action), read 2026-11-13.

Emulators: moto and LocalStack implement all four calls [10], [11]; neither documents AWSCURRENT and AWSPREVIOUS movement or pruning. Machine-readable API: botocore `botocore/data/secretsmanager/2017-10-17/service-2.json`.
