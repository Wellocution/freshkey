# host-drain (deploy signal)

Tier: documented. Entry point: `freshkey.signals` `host-drain`. Extra: none (the `aws` CLI must be on PATH). Code: `src/freshkey/consumers/host_drain.py`.

For a long-lived host that runs scheduled jobs, says the host has cut over once no job process on it started at or before the store write. It runs a fixed, account-owned AWS Systems Manager document on the instance. You write that document: it runs as root and prints the job processes and their start times as JSON, because what counts as a job that holds a credential is your host's own. freshkey ships no document. The one rule: the document takes no parameters and only version 1 of it is run.

## Settings

Installation config, read through `installation.consumer_settings("host_drain")` (the `consumers.host_drain` block):

```yaml
consumers:
  host_drain:
    region: us-east-1
    hosts:
      batch-host:
        instance: i-0123456789abcdef0
        document: example-drain
```

Registry, a `signals` item (or a consumer item of kind `host-drain`, which signals itself):

```yaml
signals:
  - kind: host-drain
    host: batch-host
```

| Key | Required | Meaning |
| --- | --- | --- |
| `consumers.host_drain.region` | yes | AWS region of the instances and documents. |
| `consumers.host_drain.hosts.<host>.instance` | yes | EC2 instance id. |
| `consumers.host_drain.hosts.<host>.document` | yes | Name of your SSM drain document. |
| signal `host` | yes | A key of `consumers.host_drain.hosts`. |

## API calls

Both calls run as `aws ssm --region {region} --output json ...`, with a 120 s timeout and no retry of a failed command.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `aws ssm send-command --instance-ids {instance} --document-name {document} --document-version 1` | `Command.CommandId` | Starts one invocation of that document version on the instance; `--document-version` takes a number, `$DEFAULT` or `$LATEST`. | [1] |
| `aws ssm get-command-invocation --command-id {id} --instance-id {instance}` | `Status`, `ResponseCode`, `StandardOutputContent` | `Status` is one of `Pending`, `InProgress`, `Delayed`, `Success`, `Cancelled`, `TimedOut`, `Failed`, `Cancelling`; the first three are not terminal. Success is `Success` with `ResponseCode` 0; -1 means it never ran. The API is eventually consistent, so a new invocation may first answer `InvocationDoesNotExist`; a failed read is retried within the 30 s, polled every 2 s. | [2] |

The document's output must be `{"processes": [{"pid": int, "unit": str, "started_at": epoch seconds}]}`: one item per job process, `unit` a label for reports, and `started_at` the earliest start among the process and the job it belongs to. It must never print arguments or environment values. An empty list means the host is drained.

## Minimum permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": [
        "arn:aws:ssm:REGION:ACCOUNT:document/example-drain",
        "arn:aws:ec2:REGION:ACCOUNT:instance/INSTANCE_ID"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "ssm:GetCommandInvocation",
      "Resource": "*"
    }
  ]
}
```

The instance needs SSM Agent plus either an instance profile with AmazonSSMManagedInstanceCore or Default Host Management Configuration in that account and region (IMDSv2, SSM Agent 3.2.582.0 or later) [3], [4].

## Known limits

- A document that runs longer than 30 s fails the signal with its last status.
- `StandardOutputContent` holds only the first 24,000 characters of stdout [2], so a longer inventory fails the JSON parse.
- The document must have exactly one step: without `--plugin-name`, GetCommandInvocation reads only a one-step document [2].
- The `aws` CLI runs with the caller's full environment, including any `AWS_*` keys set there (the kill switch, by contrast, drops them).

## Sources

The API reference text was read through the botocore 1.43.124 SSM model that `specs/SOURCES.json` pins.

1. AWS, [SendCommand](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_SendCommand.html) (`DocumentName`, `DocumentVersion`), read 2026-11-13.
2. AWS, [GetCommandInvocation](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetCommandInvocation.html) (eventual consistency, statuses, `ResponseCode`, 24,000-character stdout, `PluginName`, `InvocationDoesNotExist`), read 2026-11-13.
3. AWS, [Configure instance permissions required for Systems Manager](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-instance-permissions.html) (instance profile or Default Host Management Configuration), read 2026-11-13.
4. AWS, [Default Host Management Configuration](https://docs.aws.amazon.com/systems-manager/latest/userguide/managed-instances-default-host-management.html) (no instance profile, IMDSv2, SSM Agent version), read 2026-11-13.
