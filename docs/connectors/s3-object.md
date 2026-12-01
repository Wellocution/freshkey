# s3-object (kill switch)

Tier: emulated (library CI runs it against a moto, `tests/servers.sh`). Entry point: `freshkey.kill_switches` `s3-object`. Extra: none; the `aws` CLI must be on PATH. Code: `src/freshkey/kill_switches.py` (`S3ObjectKillSwitch`).

A kill switch held in one S3 object. Only the text `false` (any case, surrounding whitespace ignored) lets a window run. Any other text, a missing object or a failed read stops it.

## Settings

```yaml
kill_switch:
  type: s3-object
  uri: s3://acme-freshkey/paused
  region: us-east-1
```

| Key | Required | Meaning |
| --- | --- | --- |
| `uri` | yes | `s3://bucket/key`. |
| `region` | yes | The bucket's region. |

Create the object holding `false` before the first window.

## API calls

The CLI runs with the ambient AWS login.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `aws s3api get-object --bucket B --key K --region R <outfile>` | the object body | Any non-zero exit (254 for a service error) is unreadable, so the window stops. | CLIG, CLIRC |
| `aws s3api put-object --bucket B --key K --region R --body <file>` | exit status | Writes `true`, unconditionally. | CLIP |

## Minimum permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
     "Resource": "arn:aws:s3:::acme-freshkey/paused"}
  ]
}
```

The object must already exist, so `s3:ListBucket` is optional (GO).

## Known limits

- freshkey writes `true` to pause and never clears the switch. A person writes `false` to resume.

## Sources

Read on 2026-11-12.

- GO: https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html
- CLIP: https://docs.aws.amazon.com/cli/latest/reference/s3api/put-object.html
- CLIG: https://docs.aws.amazon.com/cli/latest/reference/s3api/get-object.html
- CLIRC: https://docs.aws.amazon.com/cli/latest/userguide/cli-usage-returncodes.html
- S3ACT: https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-actions.html
