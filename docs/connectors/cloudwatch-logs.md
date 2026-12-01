# cloudwatch-logs (usage source)

Tier: documented. Entry point: `freshkey.usage_sources` `cloudwatch-logs`. Extra: `freshkey[aws]` (boto3). Code: `src/freshkey/log_queries.py` (`CloudWatchLogs`).

Counts log lines that name a credential since a time, with a CloudWatch Logs Insights query. Today only the `postgres_ab` provider asks the installation's usage source; other providers read usage from their own vendor or report it as unknown.

## Settings

```yaml
usage_source:
  type: cloudwatch-logs
  region: us-east-1
  log_groups: [/acme/postgres/audit]
  query: 'filter @message like "${text}" | stats count() as n'
```

| Key | Required | Meaning |
| --- | --- | --- |
| `region` | yes | The log groups' region. |
| `log_groups` | yes | Up to 50 log group names. |
| `query` | yes | A Logs Insights query template. `${text}` becomes the searched text, escaped for a double-quoted string; `${range}` becomes the span in seconds (`3600s`). It must yield one number named `n`. |

boto3 uses its default credential chain.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `StartQuery(logGroupNames, startTime, endTime, queryString)` | `queryId` | Times are epoch seconds. | [1] |
| `GetQueryResults(queryId)`, polled every second | `status`, `results` | Done on `Complete`; failed on `Failed`, `Cancelled`, `Timeout` or `Unknown`; keeps polling on `Scheduled` or `Running`. Results are rows of `{field, value}`. No row reads as 0; anything but one row with a field `n` raises. Whether `stats count()` over no matches gives no row or a row of 0 is not stated, and both work. | [2] |
| `StopQuery(queryId)` at 120 seconds | | Stopping a finished query errors; that error is reported as a failed query rather than a timeout. | [3] |

boto3's standard retry mode retries throttling [7]. StartQuery and GetQueryResults allow 10 requests per second [4].

## Minimum permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "logs:StartQuery",
     "Resource": ["arn:aws:logs:REGION:ACCOUNT:log-group:/acme/postgres/audit:*"]},
    {"Effect": "Allow", "Action": ["logs:GetQueryResults", "logs:StopQuery"], "Resource": "*"}
  ]
}
```

Action names and the policy shape follow [5], [6]. `StopQuery` names no resource type, so it takes `Resource: "*"` [9]. `StartQuery` names only the `log-group` resource and no condition keys, so a log group ARN (the `:*` form, as `LogGroup.arn` advises for IAM) or `*` is the only scoping [8], [9]. The reference lists `log-group` as the resource of `GetQueryResults` too; `*` there still works [9].

## Known limits

- A query runs at most 120 seconds.
- Logs Insights is billed per GB scanned. Keep `log_groups` narrow.
- moto does not implement `StopQuery`, so the timeout path needs LocalStack or real AWS.

## Sources

1. AWS, [StartQuery](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_StartQuery.html) (times in epoch seconds, `queryId`), read 2026-11-12.
2. AWS, [GetQueryResults](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_GetQueryResults.html) (statuses, result rows), read 2026-11-12.
3. AWS, [StopQuery](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_StopQuery.html) (stopping a query), read 2026-11-12.
4. AWS, [CloudWatch Logs quotas](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/cloudwatch_limits_cwl.html) (request rates), read 2026-11-12.
5. AWS, [CloudWatch Logs permissions reference](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/permissions-reference-cwl.html) (action names per API operation), read 2026-11-13.
6. AWS, [Identity-based access control](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/iam-identity-based-access-control-cwl.html) (policy examples), read 2026-11-12.
7. AWS, [boto3 retries](https://docs.aws.amazon.com/boto3/latest/guide/retries.html) (standard retry mode), read 2026-11-12.
8. AWS, [LogGroup](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_LogGroup.html) (the `arn` with `:*` for IAM policies), read 2026-11-13.
9. AWS, [Service reference JSON for CloudWatch Logs](https://servicereference.us-east-1.amazonaws.com/v1/logs/logs.json) (the log-group ARN, resources and condition keys per action), read 2026-11-13.
