# freshkey documentation

## Start

- [../README.md](../README.md): what freshkey does, what it rotates, how it compares, the safety model, install.
- Quickstarts, one per store: [local `.env` files](quickstart/local-files.md), [Vault KV v2](quickstart/vault.md), [AWS Secrets Manager](quickstart/aws-secrets-manager.md), [GCP Secret Manager](quickstart/gcp-secret-manager.md), [Kubernetes Secrets](quickstart/kubernetes.md), [Infisical](quickstart/infisical.md).
- [agent-setup.md](agent-setup.md): for a coding agent setting freshkey up for you, from discovery to a scheduled window, with four approvals kept by a person. What to expect as that person: [agents.md](agents.md#set-up-with-an-agent).
- [../examples/](../examples/README.md): one complete installation folder per store, and least-privilege grants for the operator and the runner.
- [concepts.md](concepts.md): credentials, providers, consumers and pickups, soak and the revoke gates, windows, the journal, the kill switch, and what changes when a store has no versions or topology.
- [glossary.md](glossary.md): every freshkey term in one line.
- [license.md](license.md): what the license allows and does not, in plain language.
- [providers.md](providers.md): settings and working examples for `http_token`, `generic_manual`, `cloudflare_api_token`, `postgres_ab` and `dual_key`.

## Run it safely

- [threat-model.md](threat-model.md): what freshkey guarantees, what it cannot protect, and what you must do.
- [runner-credentials.md](runner-credentials.md): the credentials freshkey itself needs, per tool, and how each is stored and rotated.
- [agents.md](agents.md): setting up and driving freshkey with a coding agent, with approvals kept by a person.
- [../deploy/README.md](../deploy/README.md): running the window on a schedule (cron, GitHub Actions, a Kubernetes CronJob, EC2, a container).
- [in-production.md](in-production.md): how the maintainers run freshkey in production, unattended since 2026-10-25: scale, schedule and sizing, soaks, rollout, alerts and the rules they follow.

## Reference

- [reference/cli.md](reference/cli.md): every command and flag.
- [reference/config.md](reference/config.md): `freshkey.yaml`, key by key.
- [reference/registry.md](reference/registry.md): `registry.yaml`, field by field.
- [reference/plugins.md](reference/plugins.md): every installed plugin by entry-point group.
- [reference/json-output.md](reference/json-output.md): the `--json` documents and exit codes.

`cli.md`, `config.md`, `registry.md` and `plugins.md` are generated from the code and schemas by `gen_reference.py`. Regenerate them from the library folder with `uv run python docs/gen_reference.py`; `--check` exits 1 when they are stale.

## Connectors

- [connectors/README.md](connectors/README.md): support tiers and one research record per connector: the API calls it makes, the permissions it needs, and the vendor documentation behind each claim.

## Extend it

- [plugins/README.md](plugins/README.md): how to write a plugin, in order: research record, protocol, contract kit, entry point.
- Guides: [provider](plugins/provider.md), [consumer](plugins/consumer.md), [store](plugins/store.md), [journal](plugins/journal.md), [kill switch](plugins/kill-switch.md), [event sink](plugins/event-sink.md), [usage source](plugins/usage-source.md).

## Project

[../LICENSE](../LICENSE), [../NOTICE](../NOTICE), [../SECURITY.md](../SECURITY.md), [../CONTRIBUTING.md](../CONTRIBUTING.md), [../CODE_OF_CONDUCT.md](../CODE_OF_CONDUCT.md).
