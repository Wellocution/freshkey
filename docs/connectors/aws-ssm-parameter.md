# aws-ssm-parameter (kill switch)

Tier: emulated (library CI runs it against a moto, `tests/servers.sh`). Entry point: `freshkey.kill_switches` `aws-ssm-parameter`. Extra: none (the `aws` CLI must be on PATH). Code: `src/freshkey/kill_switch.py`.

A kill switch held in one AWS Systems Manager Parameter Store parameter. The window reads it before each step and stops when it is set; it sets it itself on certain failures. The one rule: the switch is clear only when the parameter's value is `false` (any case, surrounding whitespace ignored). Any other value, a missing parameter or a failed read all stop the window.

## Settings

Installation config, the `kill_switch` block:

```yaml
kill_switch:
  type: aws-ssm-parameter
  name: /acme/freshkey/paused
  region: us-east-1
```

| Key | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `aws-ssm-parameter`. |
| `name` | yes | The parameter name. |
| `region` | yes | The parameter's AWS region. |

## API calls

Both calls run as `aws ssm ... --output json` with a 60 s timeout, no retry, and, when there is no `AWS_SESSION_TOKEN`, the environment's `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SECURITY_TOKEN` removed, so the CLI answers with its profile or the instance role. Temporary role credentials with a session token (an assumed role, as GitHub Actions OIDC provides) stay.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `aws ssm get-parameter --name {name} --region {region}` | `Parameter.Value` | Returns a `String` parameter's value as text; `WithDecryption` is ignored for `String` [1]. A missing parameter is `ParameterNotFound` [1], and any error exits non-zero [4], which fails the read. | [1], [4] |
| `aws ssm put-parameter --name {name} --value true --type String --overwrite --region {region}` | exit status | Creates the parameter or, with `--overwrite`, replaces its value; a type is required only on create. | [2], [3] |

A read is reused for up to 30 s, except before every store write and provider revoke, which read afresh. A failed read is never reused.

## Minimum permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["ssm:GetParameter", "ssm:PutParameter"],
      "Resource": "arn:aws:ssm:REGION:ACCOUNT:parameter/acme/freshkey/paused"
    }
  ]
}
```

A reader that only checks the switch needs `ssm:GetParameter` alone. In the ARN the parameter name follows `parameter` without a doubled slash [5].

## Known limits

- Use a `String` parameter. The read does not decrypt, so a `SecureString` would read as ciphertext and the switch would always be set [1]. Pausing a `SecureString` parameter fails with `HierarchyTypeMismatchException`, since its type cannot change to `String` [2].
- Pausing writes `true`. Clearing the switch is a manual write of `false`; freshkey never clears it.
- The parameter must exist before the first run, or every run stops as unreadable.
- Error text is cut to 160 characters of the CLI's stderr.

## Sources

1. AWS, [GetParameter](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetParameter.html) (`WithDecryption`, `ParameterNotFound`, the SecureString example), read 2026-11-13.
2. AWS, [PutParameter](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_PutParameter.html) (create or update, the `Overwrite` default, type on create, `HierarchyTypeMismatchException`), read 2026-11-13.
3. AWS, [put-parameter CLI reference](https://docs.aws.amazon.com/cli/latest/reference/ssm/put-parameter.html) (`--overwrite`, `--type`), read 2026-11-13.
4. AWS, [Command line return codes in the AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/cli-usage-returncodes.html) (0 on success; 253 for missing configuration or credentials, 254 when the service returns an error), read 2026-11-13.
5. AWS, [Service reference JSON for Systems Manager](https://servicereference.us-east-1.amazonaws.com/v1/ssm/ssm.json) (the parameter ARN format, the resource for GetParameter and PutParameter), read 2026-11-13.
