# Connector records

A connector is any plugin that talks to a system outside freshkey: a store, a journal, a kill switch, an event sink, a usage source or a consumer. Each one has a record here. The record lists every API call the connector makes, the fields it reads, the behavior it relies on, the least permissions it needs, the sources each claim comes from and the date they were read.

A connector does not ship without a record (see [../plugins/README.md](../plugins/README.md)). A claim with no source is marked `[Unverified]`.

## Support tiers

| Tier | Meaning |
| --- | --- |
| verified | Ran its full lifecycle against the real service within the last seven days. The `infisical` store holds it through the maintainers' production installation, which exercises it every day. |
| emulated | Has a record, and its contract kit runs in library CI against a real server on loopback: the vendor's own where one exists (a Vault dev server, PostgreSQL, Loki, a kind cluster), and moto for the AWS APIs. That is the server suite (`tests/servers.sh`), which runs on every pull request that touches a connector. |
| documented | Has a record. Its requests are checked by unit tests against fakes, and against the vendor's own API description where `specs/` holds one. |

A connector moves up when the evidence exists. A `freshkey selftest` run on a user's own installation is live evidence for that configuration; see "Testing a connector" below.

## Connectors

### Stores

| Record | Entry point | Tier |
| --- | --- | --- |
| [infisical.md](infisical.md) | `freshkey.stores` `infisical` | verified |
| [vault-kv2.md](vault-kv2.md) | `freshkey.stores` `vault-kv2` | emulated |
| [aws-secrets-manager.md](aws-secrets-manager.md) | `freshkey.stores` `aws-secrets-manager` | emulated |
| [gcp-secret-manager.md](gcp-secret-manager.md) | `freshkey.stores` `gcp-secret-manager` | documented |
| [kubernetes.md](kubernetes.md) | `freshkey.stores` `kubernetes` | emulated |

The `env-files` store talks to no external system and needs no record. Its file format is in its module docstring, `src/freshkey/stores/env_file.py`.

### Journals

| Record | Entry point | Tier |
| --- | --- | --- |
| [s3-journal.md](s3-journal.md) | `freshkey.journals` `s3` | emulated |
| [gs-journal.md](gs-journal.md) | `freshkey.journals` `gs` | documented |
| [postgres-journal.md](postgres-journal.md) | `freshkey.journals` `postgres` | emulated |

The `file` journal (a local path) needs no record.

### Kill switches

| Record | Entry point | Tier |
| --- | --- | --- |
| [aws-ssm-parameter.md](aws-ssm-parameter.md) | `freshkey.kill_switches` `aws-ssm-parameter` | emulated |
| [s3-object.md](s3-object.md) | `freshkey.kill_switches` `s3-object` | emulated |
| [gcs-object.md](gcs-object.md) | `freshkey.kill_switches` `gcs-object` | documented |
| [github-variable.md](github-variable.md) | `freshkey.kill_switches` `github-variable` | documented |

The `file` and `env` kill switches need no record.

### Event sinks

| Record | Entry point | Tier |
| --- | --- | --- |
| [slack-bot.md](slack-bot.md) | `freshkey.sinks` `slack-bot` | documented |
| [slack-webhook.md](slack-webhook.md) | `freshkey.sinks` `slack-webhook` | documented |
| [webhook-sink.md](webhook-sink.md) | `freshkey.sinks` `webhook` | documented |
| [otel.md](otel.md) | `freshkey.sinks` `otel` | documented |

The `stdout-json` sink needs no record.

### Usage sources

| Record | Entry point | Tier |
| --- | --- | --- |
| [betterstack.md](betterstack.md) | `freshkey.usage_sources` `betterstack` | documented |
| [cloudwatch-logs.md](cloudwatch-logs.md) | `freshkey.usage_sources` `cloudwatch-logs` | documented |
| [loki.md](loki.md) | `freshkey.usage_sources` `loki` | emulated |

### Consumers, deploy signals and sync destinations

| Record | Entry points | Tier |
| --- | --- | --- |
| [kubernetes-rollout.md](kubernetes-rollout.md) | `freshkey.consumers` and `freshkey.signals` `kubernetes-rollout` | emulated |
| [github-actions-secret.md](github-actions-secret.md) | `freshkey.consumers` `github-actions-secret` | documented |
| [webhook-consumer.md](webhook-consumer.md) | `freshkey.consumers` `webhook` | documented |
| [modal.md](modal.md) | `freshkey.consumers` `modal-redeploy`, `modal-secret`; `freshkey.signals` `modal` | documented |
| [cloud-run.md](cloud-run.md) | `freshkey.consumers` `cloud-run-revision`; `freshkey.signals` `cloud_run` | documented |
| [hyperdrive-origin.md](hyperdrive-origin.md) | `freshkey.consumers` `hyperdrive-origin` | documented |
| [render.md](render.md) | `freshkey.destinations` and `freshkey.signals` `render` | documented |
| [heroku.md](heroku.md) | `freshkey.destinations` and `freshkey.signals` `heroku` | documented |
| [github-workflow.md](github-workflow.md) | `freshkey.signals` `github-workflow` | documented |
| [host-drain.md](host-drain.md) | `freshkey.signals` `host-drain` | documented |

Providers call vendor APIs too, and are documented beside their settings rather than in a record here: [../providers.md](../providers.md) for `http_token`, `generic_manual`, `cloudflare_api_token`, `postgres_ab` and `dual_key`, the [AWS](../quickstart/aws-secrets-manager.md) and [GCP](../quickstart/gcp-secret-manager.md) quickstarts for the cloud key providers, and, for each vendor provider, its module under `src/freshkey/contrib/providers/`.

## Testing a connector

Four checks, from cheapest to most real:

1. **Spec conformance.** Unit tests talk to fakes, and every request they send is checked against the vendor's own API description, trimmed into `specs/` (`tests/conformance.py`). `uv run specs/refresh.py --check` reports an upstream pin that moved; library CI runs it weekly.
2. **The server suite.** `tests/servers.sh` runs the contract kits against local servers (Vault, PostgreSQL, Loki, a kind cluster, and moto for the AWS APIs), pinned by digest. Library CI runs it on pull requests that touch a connector. Passing it makes a connector `emulated`.
3. **`freshkey doctor`.** Read-only: asks each configured platform whether this identity holds the grants the connector's `permissions` names.
4. **`freshkey selftest --store <name> --yes`.** Runs the store contract live on throwaway secrets in your own store and deletes them.

[../../CONTRIBUTING.md](../../CONTRIBUTING.md) has the commands.

## The record template

Copy this for a new connector. Keep every section. Write `none` where a section does not apply.

````markdown
# <name> (<kind>)

Tier: documented. Entry point: `freshkey.<group>` `<name>`. Extra: `freshkey[<extra>]` or none. Code: `src/freshkey/<module>.py`.

One paragraph: what the connector does and the one rule a user must know.

## Settings

```yaml
<the config or registry block, with every key the code reads>
```

| Key | Required | Meaning |
| --- | --- | --- |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET /v1/...` | `data.version` | 404 means absent | A |

## Minimum permissions

```<json, hcl, yaml or text>
<a policy a user can paste>
```

## Known limits

- <what the connector does not handle, such as retries, pagination or a mode of the service>

## Sources

Read on <YYYY-MM-DD>.

- A: <URL of the vendor's official documentation or source>
````
