# Writing a usage source

A usage source counts log lines that name a credential since a time. A provider combines that count with its own evidence to decide whether the old credential is still in use before revoke. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.usage_sources`. Contract kit: none yet; see "Testing" below. Reference implementations: `src/freshkey/log_queries.py` (`cloudwatch-logs`, `loki`), `src/freshkey/usage_sources.py` (`betterstack`).

Today only the `postgres_ab` provider asks the installation's usage source, to count pgaudit lines naming the old database role. Other providers read usage from their own vendor or report it as unknown.

## Where it appears

```yaml
usage_source:
  type: acme-logs
  url: https://logs.acme.example
  query: 'count where message contains "${text}" since ${range}'
```

The factory is `from_settings(store, config, tables)`: `store` is the installation's store, for credentials the log backend needs; `config` is this block, `type` included; `tables` is a pair of Better Stack table names a provider passes, which other backends ignore.

```toml
[project.entry-points."freshkey.usage_sources"]
acme-logs = "acme_freshkey.usage:from_settings"
```

## The protocol

```python
from datetime import datetime


class AcmeLogs:
    def count(self, text: str, since: datetime) -> int: ...


def from_settings(store, config, tables):
    return AcmeLogs(...)
```

`count(text, since)` returns how many lines containing `text` were written since `since`. Raise `RotationError` when the backend cannot answer: a timeout, an error, a result with no count, or a span the backend no longer holds. A wrong 0 lets a revoke run while the old credential is in use, so never return 0 for "I do not know".

### Rules

- Escape `text` for your query language. `log_queries.py` shows one way: it fills a `string.Template` with the text escaped as a double-quoted string's contents.
- Cover the whole span from `since`. If the backend keeps less (a retention limit, a hot and cold split), query both parts or raise.
- Bound the query's run time and cost; say both in the record.

## Testing

There is no `UsageSourceContract` yet. Test against the vendor's emulator or official image (`grafana/loki` for Loki, moto or LocalStack for CloudWatch) and check at least: a known number of matching lines counts exactly; lines before `since` are not counted; text with quotes and backslashes is escaped; a backend error, a timeout and an empty answer each raise or return what your record says.

## Used by postgres_ab

`postgres_ab` counts the old role's pgaudit lines through whichever source is installed, signing in with the source's `username` and `password` when it names them. An entry turns this off with `provider.usage_source: false` (older name: `betterstack: false`).

## Research record

Write `docs/connectors/<type>.md` before the code: the query call, its language and escaping rules, how results are returned, retention, run-time limits, cost and the least permissions. See [README.md](README.md) and [../connectors/loki.md](../connectors/loki.md).
