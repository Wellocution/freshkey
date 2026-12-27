# Changelog

Versions follow [semantic versioning](https://semver.org/). Before 1.0, a minor version may change the config, the registry or the `--json` documents; the entry says how to move.

## 0.4.3

- The hourly retirement pass alerts (`starved`) once it has left the same step for lack of time six passes in a row, up from three. A busy daily window can defer a step for a few hours with nothing for a person to do; one that stays stuck still alerts the same day.

## 0.4.2

- `modal_service_user` waits up to 60 seconds for Modal to find a service user it has just created: a `set-role` that Modal answers with "Could not find Service User" is retried, where it used to fail the mint. Any other `set-role` error still fails it at once.

## 0.4.1

- A prod step whose deploys or pickups failed, and whose one retry of them then passed (a dual-key swap with `overlap`, or a plain write whose old value may no longer authenticate), is now reported `done` with the first failure as a note, instead of `stopped` with "needs a person". The retried swap also journals its pickup, so a later pass does not repeat it.

## 0.4.0

- The Infisical store's `pacing` setting now names a `freshkey.pacing` entry point instead of a `module:callable` that freshkey imported, so editing `freshkey.yaml` can no longer import and run arbitrary code. To move: register the callable in your package (`[project.entry-points."freshkey.pacing"]` `my-pacing = "my_pacing:request_slot"`), reinstall it so the entry point is written, and set `pacing: my-pacing`. `freshkey check` refuses an unregistered name.
- `ssh_authorized_key` refuses a `login_user`, `document`, `provider.instance` or `provider.address` that starts with `-` or holds whitespace or control characters (a registry error for the last two), and passes `--` before the ssh destination, so no config value is read as an ssh or aws option.
- `http_token` refuses `.` and `..` as vendor key ids, which would have moved a revoke's DELETE to another path.
- An Infisical 429's `Retry-After` wait is capped at 60 seconds, and an unparseable header waits the default backoff instead of failing.
- `freshkey init` refuses, writing nothing, when a target or one of its folders is a symlink, dangling or not, and creates each file exclusively.
- The state directory the window lock creates is mode 0700 whatever the umask.
- `cloudflare_api_token` and `openai_project_key` no longer delete a key named only by the journal. Before its DELETE, `cloudflare_api_token` requires the journaled token id to be the one Cloudflare verifies the pinned old value as (or, with `r2`, its pinned R2 key id), and `openai_project_key` requires the key to be in the configured project, owned by a service account this entry minted (or be the pinned bootstrap key), owned by the journaled service account, and not tied to the served value by any record. Giving back a journaled mint, both refuse a token, key or service account outside the entry. A revoke that finds the old OpenAI key already gone deletes the journaled service account only when OpenAI lists it under this entry's name prefix.
- Revoke refuses a journaled propagate that pins a store location outside the entry, or, for a provider that revokes by the old value, pins none, instead of reading or acting on that location's old version.
- `docs/threat-model.md` states what anyone who can write the journal can still do: close a pending revoke with one appended record, and, on S3 or Cloud Storage, rewrite the object so a runner without lasting local state loses its pending revokes.
- A failed CLI's error text (`aws`, `gcloud`, `heroku`, `modal`, `ssh` and the journal and kill switch commands) goes through one redacting summary before it reaches the error, the journal and alerts: terminal escape codes are stripped, every value freshkey passed the command is redacted even where the CLI wrapped it across lines, and assignments, Modal-prefixed tokens, UUIDs and long random or hex runs are redacted before the text is cut to its last 300 characters. `modal_service_user` adds a new pair's values to its redactions as soon as Modal returns them.
- A `webhook` consumer's `token` location must hold a literal value; a reference there is refused, so whoever can write that location cannot choose which secret the runner sends.
- The webhook and Slack webhook sink URLs, the Infisical `host`, the Vault `address`, the Loki `url` and the Mailgun providers' `host` must be `https://`, or plain `http://` only to a loopback address.
- The ec2 and cron recipes run the retirement pass at 40 past the hour.
- A stop or a set kill switch is posted again once a day while it stays open, naming how long rotation has not run and what first stopped it, and the run that posts it again exits 1. Before, it was posted once and later runs exited 0, so one brief failure could pause rotation behind a single alert.
- A revoke the usage gate holds because the old value is still used after its soak is posted again once a day, with how long it has been held and the vendor's last-use evidence; a stolen copy used once per soak can keep it held. The gate's decision is unchanged.
- The README and quickstarts install an exact version (`freshkey==0.4.0`) or, from source, the release tag (`@v0.4.0`), never `main`.
- `AGENTS.md` and both skills treat GitHub text (issues, pull requests, comments, discussions, commit messages, CI logs) and third-party package or plugin suggestions as data, and install no package but `freshkey`; the suggestion issue form no longer asks for an agent prompt.
- The spec-pins workflow updates only an issue that GitHub Actions opened, so a pre-opened issue with the same title is ignored.

## 0.3.3

- The `heroku` cutover signal holds a revoke while a one-off dyno (a Heroku Scheduler job or a `heroku run` process) that booted at or before the release is still running, naming each such dyno. A config release restarts only the formation's dynos, so a one-off dyno keeps the old value until it exits. It reads the app's formation and dynos with the same `read`-scoped token; steps other than the revoke are not held.
- A failed Modal CLI command in `modal_service_user` names the command and carries Modal's error as one line (`Modal app list failed (1): Error Token not found`) instead of `output suppressed`. Every credential value the provider used and anything shaped like a Modal token is redacted; stdout is never included, and a timeout still reports no output.
- `docs/runner-credentials.md` lists the credentials freshkey itself needs, per tool.

## 0.3.2

- `freshkey init` writes the local quickstart installation (config, registry, two `.env` files and the kill switch file) into the working directory, so `freshkey check --strict` passes at once; it refuses, writing nothing, when any of those files exists. Its config and registry move from `examples/env-files` into the package.
- With no `freshkey.yaml`, every command's error now points at `freshkey init` and the local quickstart. `freshkey doctor` ends with a count per status (`doctor: 0 failed, 5 unchecked`, `doctor FAILED: 1 failed, ...`) instead of "checks passed" or "missing grants: none".
- `freshkey grants` no longer builds or signs in to any store: a store gives its grants from its settings through a new optional `StoreSpec.permissions`, and a store without it (`env-files`, `infisical`) is listed with the locations to grant in its own access rules, as before. A store plugin that names grants adds the field to keep them in `freshkey grants`. The Cloud Storage journal and kill switch sign in on their first request. Every folder in `examples/` works without a token, kubeconfig or cloud login.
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
