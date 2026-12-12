# loki (usage source)

Tier: emulated (library CI runs it against a Loki container, `tests/servers.sh`). Entry point: `freshkey.usage_sources` `loki`. Extra: none. Code: `src/freshkey/log_queries.py` (`Loki`).

Counts log lines that name a credential since a time, with a Loki instant query. Today only the `postgres_ab` provider asks the installation's usage source.

## Settings

```yaml
usage_source:
  type: loki
  url: https://loki.acme.example
  query: 'sum(count_over_time({app="db"} |= "${text}" [${range}]))'
  tenant: acme
  username: prod:/freshkey/loki:LOKI_USER
  password: prod:/freshkey/loki:LOKI_TOKEN
```

| Key | Required | Meaning |
| --- | --- | --- |
| `url` | yes | Loki's base URL: `https://`, or plain `http://` only to a loopback address. |
| `query` | yes | A LogQL metric query template. `${text}` becomes the searched text, escaped for a double-quoted string; `${range}` becomes the span in seconds (`3600s`). It must sum to one series. |
| `tenant` | no | Sent as `X-Scope-OrgID`. |
| `username`, `password` | no | Store locations for basic auth (Grafana Cloud: the user id and an access policy token). |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET {url}/loki/api/v1/query?query=...&time=...` | `data.resultType`, `data.result[0].value[1]` | `time` is sent as an RFC 3339 time, a documented format. Instant queries take metric queries only; a log query answers 400. | LAPI |
| | | A vector value is `[<seconds>, "<number>"]`. An empty result reads as 0; more than one series raises. | LAPI |
| Tenant header | | With `auth_enabled: true`, a missing `X-Scope-OrgID` answers 401 "no org id". | LMT |

The docs read epoch values as nanoseconds; the server only happens to treat ten digits or fewer as seconds today (LSRC), so an integer epoch in seconds is not a documented `time`. The code sends a documented format.

## Minimum permissions

A tenant id and, for Grafana Cloud, an access policy token with `logs:read` used as the basic-auth password.

## Known limits

- A query runs at most 120 seconds.
- No retry.
- No OpenAPI description of the Loki API was found.

## Sources

Read on 2026-11-12.

- LAPI: https://grafana.com/docs/loki/latest/reference/loki-http-api/
- LMT: https://grafana.com/docs/loki/latest/operations/multi-tenancy/
- LSRC: https://raw.githubusercontent.com/grafana/loki/main/pkg/loghttp/params.go
- LCFG: https://raw.githubusercontent.com/grafana/loki/main/cmd/loki/loki-local-config.yaml
- LDOCK: https://grafana.com/docs/loki/latest/setup/install/docker/

Emulator: the official `grafana/loki:3.7.0` image with `cmd/loki/loki-local-config.yaml` (`auth_enabled: false`, port 3100).
