# Changelog

Versions follow [semantic versioning](https://semver.org/). Before 1.0, a minor version may change the config, the registry or the `--json` documents; the entry says how to move.

## Unreleased

- `freshkey init` writes the local quickstart (the `examples/env-files` installation, its two `.env` files and the kill switch file) into the working directory, so `freshkey check --strict` passes at once; it refuses, writing nothing, when any of those files exists.
- With no `freshkey.yaml`, every command's error now points at `freshkey init`, the local quickstart and `examples/`. `freshkey check` labels a config failure with the config's file name instead of "registry check FAILED", and `freshkey doctor` ends with a count per status (`doctor: 0 failed, 5 unchecked`, `doctor FAILED: 1 failed, ...`) instead of "checks passed" or "missing grants: none".
- `freshkey grants` no longer signs in to the `vault-kv2`, `kubernetes`, `aws-secrets-manager` and `gcp-secret-manager` stores: they give their grants from their settings (a new optional `StoreSpec.permissions`; a store without it is still built), and the Cloud Storage journal and kill switch sign in on their first request. Every folder in `examples/` works without a token, kubeconfig or cloud login. `grants --json` is `--format json`.
- A missing optional extra is one line naming the extra to install, with no traceback; a missing kubeconfig is one line too.
- `freshkey selftest` on a store whose plugin cannot make throwaway secrets (such as `env-files`) says it is not supported and exits 2, like an unknown store, instead of failing with exit 1.
- `freshkey demo-vendor` on a port in use says so in one line and suggests `--port`.
- `docs/reference/cli.md` now holds every subcommand's `--help`.

## 0.3.1

- A Render deploy that failed because Render could not pull its image (an `image_pull_failed` event between the deploy's start and end) is deployed once more, in the health check of a sync-redeployed service and for an API-awaited deploy; the retry going live passes. A second failure, or a failed deploy with no such event, fails as before.

## 0.3.0

- `freshkey grants [--format text|json|aws|gcp|vault|kubernetes]`: what the runner identity needs for the window's entries, collected from every plugin's `permissions` (stores, providers, pickups, journal, kill switch, usage source), each grant labeled with the entries or plugins that need it. `aws` prints one IAM policy, `gcp` the permissions and role bindings, `vault` a policy and `kubernetes` a Role per namespace; `text` also names what no format renders (a store whose plugin names no grants, GitHub and Postgres grants, the CLIs the host needs) and each window-cadence entry it left out, with why. Read-only: a person applies the output. `freshkey doctor` then checks it, asking on the store for every registry entry's locations, not only the window's.
- `aws_iam_access_key`, `gcp_sa_key` and `ssh_authorized_key` now name their IAM, service-account-key and SSM grants in `permissions().grants`.

## 0.2.0

- `freshkey window --retire --execute`, the retirement pass: run hourly between windows, it revokes rotations whose soak has ended and clears or trims `dual_key` entries, so an old value is retired soon after its soak instead of at the next window. The ec2 and cron recipes schedule it at 20 past every hour.
- `window --execute` and `window --retire --execute` hold a lock in the state directory: a pass skips while a window runs, and a window waits up to 45 minutes for a running pass. The ec2 and cron recipes raise the window's timeout to 110 minutes to cover that wait; raise yours the same way if you schedule the pass.
- New config key `window.retirement_alert_footer`: the last line of the pass's messages (default: `window.alert_footer`).
- Consumer plugins get `after_revoke(ctx, target, old)`: a `revoke_cleanup` kind removes the copy a revoke left at its target there, and the retirement pass retries it until it succeeds. Its journal records use the action `revoke-cleanup`.
- The `cloud-run-revision` pickup waits up to five minutes for a new revision's Ready condition to settle instead of reading it once, and a revision that does not become ready is named with its region and Ready reason.

## 0.1.0

The first public release.

- Rotate a credential with overlap: plan, mint, verify, write, pickup, status and revoke, each as `freshkey <id>` with `--execute`, `--pickup`, `--status` and `--revoke`; every command has a `--json` document and stable exit codes (0, 75 waiting, 77 needs approval, 1, 2).
- `freshkey window` rotates every due credential on a schedule, guarded by a kill switch, and revokes earlier rotations whose gates pass.
- Stores: `env-files`, `vault-kv2`, `aws-secrets-manager`, `gcp-secret-manager`, `kubernetes` and `infisical`.
- Providers for generic HTTP key APIs (`http_token`), cloud keys (AWS IAM, GCP service accounts), databases and a set of SaaS vendors, plus `generic_manual` for vendors with no key API.
- Journals on a local file, S3, Cloud Storage or Postgres; kill switches on a file, SSM, S3, Cloud Storage, a GitHub variable or an environment variable.
- `freshkey check`, `doctor` and `selftest` to validate a setup offline, read-only against real accounts, and against a throwaway secret.
- `freshkey demo-vendor`, a stand-in key API on 127.0.0.1 for the local quickstart.
- An agent setup guide (`docs/agent-setup.md`, the `freshkey-setup` skill) and `examples/`: a complete installation folder for every store but Infisical, plus least-privilege grants.
- Entry-point plugins for stores, providers, consumers, journals, kill switches, event sinks and usage sources, with contract kits in `freshkey.testing`.
