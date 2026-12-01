# betterstack (usage source)

Tier: documented. Entry point: `freshkey.usage_sources` `betterstack`. Extra: none. Code: `src/freshkey/usage_sources.py`, `src/freshkey/installation.py` (`usage_source`, `usage_source_logins`, `usage_source_tables`).

Counts log lines that contain a given text since a time, across one Better Stack log source's hot table and its archive, with one SQL query over Better Stack's ClickHouse HTTP endpoint. Today the `postgres_ab` provider is its only caller: it counts pgaudit lines naming the old database role to show the role is no longer used before revoke. The one rule: both table names must be given as a pair, hot table first, and each must look like `t<team>_<source>`.

## Settings

Installation config, the `usage_source` block:

```yaml
usage_source:
  type: betterstack
  endpoint: https://logs.acme.example
  username: prod:/observability/logs:LOGS_USERNAME
  password: prod:/observability/logs:LOGS_PASSWORD
  tables: [t1000_acme_postgres_logs, t1000_acme_postgres_s3]
```

A `postgres_ab` registry entry may name its own pair as `provider.betterstack_tables`, and may turn the usage source off with `provider.usage_source: false` (`provider.betterstack: false` is the older name and still works; set only one).

| Key | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `betterstack`. |
| `endpoint` | yes | The ClickHouse HTTP query URL. |
| `username` | yes | Store location of the connection's user name. |
| `password` | yes | Store location of the connection's password. |
| `tables` | yes, unless every caller names its own | `[hot table, archive table]`. Read through `installation.usage_source_tables()`, which refuses any other `type`. Each must match `^t[0-9]+_[a-z0-9_]+$` (checked by `postgres_ab`). |

`installation.usage_source_logins()` adds the `username` and `password` locations to the `postgres_ab` provider's store reads, and also refuses any `type` but `betterstack`.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `POST {endpoint}` with HTTP Basic auth, header `Content-Type: plain/text`, body `SELECT count() AS n FROM ( SELECT dt FROM remote({hot}) WHERE dt >= toDateTime('{since UTC}', 'UTC') AND raw LIKE '%{text}%' UNION ALL SELECT dt FROM s3Cluster(primary, {archive}) WHERE _row_type = 1 AND dt >= toDateTime('{since UTC}', 'UTC') AND raw LIKE '%{text}%' ) FORMAT JSONEachRow` | `n` | A read-only HTTP endpoint that runs ClickHouse SQL, with HTTP Basic auth [1], [2]. `remote({hot})` reads recent rows, `s3Cluster(primary, {archive})` the archive, and `_row_type = 1` selects log rows there [1]. Each row has `dt` and `raw` (Better Stack's examples select them but do not define them) [1]. `count()` is `UInt64` [3], which JSON output quotes or not depending on `output_format_json_quote_64bit_integers` [4], so `n` comes back as a number or a numeric string. ClickHouse answers 200 on success and 500 on error, but a 200 does not guarantee success, since an error can follow in the body [2]; such a body fails to parse as JSON and the count raises. 120 s timeout, sent once; Better Stack states no timeout. [Unverified] whether a row can sit in both the hot table and the archive; Better Stack says only to use `UNION ALL` for complete results [1]. Overlap could only raise `n`. | [1], [2], [3], [4] |

## Minimum permissions

```text
A Better Stack ClickHouse connection (user name and password). Connections are
read-only and team-scoped: one can query every source of the teams it is created
for, so it cannot be limited to one source [1]. Create it for the one team that
owns the log source.
Store identity: read on the `username` and `password` locations.
```

## Known limits

- Table names must match `t<team>_<source>` (the form of Better Stack's example names [1]) and are refused otherwise. The search text is escaped for a `LIKE` pattern inside a single-quoted string (backslashes and `'`); `_` and `%` in the text stay `LIKE` wildcards, which can only raise the count [5].
- Only one log source per installation, unless a `postgres_ab` entry names its own tables.
- No retry and no paging; one query per count. With Standard querying, Better Stack allows 4 concurrent log queries [1].
- The `Content-Type` header is `plain/text`, as in Better Stack's own example [1]. ClickHouse does not document a Content-Type requirement for a query in the POST body [2].
- Lines that reach Better Stack after the query runs are not counted.

## Sources

1. Better Stack, [Connect remotely](https://betterstack.com/docs/logs/query-api/connect-remotely/) (the HTTP endpoint and Basic auth example with `Content-type: plain/text`, `remote()`, `s3Cluster(primary, ...)`, `_row_type`, output formats, read-only team-scoped connections, concurrency limits), read 2026-11-13.
2. ClickHouse, [HTTP interface](https://clickhouse.com/docs/interfaces/http) (the query in the POST body, Basic auth, 200 and 500, errors after a 200), read 2026-11-13.
3. ClickHouse, [count](https://clickhouse.com/docs/sql-reference/aggregate-functions/reference/count) (returns `UInt64`), read 2026-11-13.
4. ClickHouse, [FormatFactorySettings.h](https://github.com/ClickHouse/ClickHouse/blob/master/src/Core/FormatFactorySettings.h) (`output_format_json_quote_64bit_integers`, default false), read 2026-11-13.
5. ClickHouse, [LIKE](https://clickhouse.com/docs/sql-reference/functions/string-search-functions#like) (escaping `%`, `_` and backslash inside string literals), read 2026-11-13.
