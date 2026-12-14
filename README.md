# freshkey

freshkey is credential rotation that waits for the readers. It rotates with overlap: it mints a new value while the old one still works, verifies it the way a reader would use it, writes it to your secret store, shows that every reader you list has moved to it, and only then revokes the old value, on evidence.

- **Why it is different.** Most rotation changes a value on a timer and leaves the readers to catch up. freshkey holds the revoke until each listed reader has cut over (a deploy, a sync, a redeploy it triggers itself, a drain probe, or a soak for readers that fetch the value on every run) and the usage evidence clears its gate, with the same rules in whichever store you run.
- **What it rotates.** AWS IAM access keys, GCP service account keys, Postgres roles, Heroku Postgres credentials, SSH keys on EC2 hosts, keys for OpenAI, Twilio, Cloudflare, Mailgun and other vendors, any vendor with a key API, and the signing secrets your own code checks: [the full table](#what-it-rotates).
- **Where the values live.** Infisical, HashiCorp Vault KV v2, AWS Secrets Manager, GCP Secret Manager, Kubernetes Secrets or plain `.env` files. Stores, credential types and deployment targets are plugins.
- **It runs in production.** The maintainers have run it unattended since 2026-10-25: 89 credentials, about 1,700 vendor key rotations, 910 dual-key app-secret swaps and 1,644 old keys revoked as of December 2026 ([how we run it](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/in-production.md)).
- **A coding agent can set it up and operate it.** [AGENTS.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/AGENTS.md) routes an agent to the setup guide ([docs/agent-setup.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md)) or to the loop for an installation that already exists, and a person keeps every approval.

**Start here:** the [local quickstart](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/local-files.md) runs a whole rotation, from mint to revoke, on your own machine in about fifteen minutes, with no account and no real vendor. Then take the quickstart for your store: [Infisical](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/infisical.md), [Vault KV v2](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/vault.md), [AWS Secrets Manager](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/aws-secrets-manager.md), [GCP Secret Manager](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/gcp-secret-manager.md) or [Kubernetes Secrets](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/kubernetes.md).

## How a rotation runs

1. **Mint.** freshkey creates a new credential at the vendor or system that issued the old one, which stays valid.
2. **Verify.** It uses the new credential the way a reader would, before anything depends on it.
3. **Propagate.** It writes the new value to every location of the credential in your secret store.
4. **Cut over.** It delivers the value where a reader needs a push (a redeploy, a rollout restart, a CI secret, a reload webhook) and collects proof per listed reader: a pickup's receipt, a deploy newer than the write, a sync and the deploy it causes, a drain probe. A reader that fetches the value on every run or restart is covered by the soak you set.
5. **Revoke on evidence.** It retires the old credential only when the soak has passed, every listed reader has cut over, and a usage reading that covers the whole soak clears the gate ([the revoke gates](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/concepts.md#soak-usage-and-the-revoke-gates)). No flag overrides them.

Every step goes to an append-only journal, so a later run finishes or rolls back what an earlier one started. `freshkey window` runs the same loop on a schedule for every enrolled credential, behind a kill switch.

## What it rotates

Every row is a provider that ships in the package. Unattended providers run in the scheduled window; person-assisted ones keep a person at the vendor's dashboard for the mint while freshkey verifies the new value, writes the store, checks the readers and gates the revoke.

| Credential | Provider | Runs |
| --- | --- | --- |
| AWS IAM user access keys | `aws_iam_access_key` | unattended |
| GCP service account keys | `gcp_sa_key` | unattended |
| Postgres login roles (an A/B pair acting as one owner role) | `postgres_ab` | unattended |
| Heroku Postgres credentials | `heroku_pg_credential` | unattended |
| Heroku API tokens (OAuth authorizations) | `heroku_authorization` | unattended |
| SSH authorized keys on EC2 hosts, through a Systems Manager document | `ssh_authorized_key` | unattended |
| OpenAI project keys | `openai_project_key` | unattended |
| Twilio auth tokens | `twilio_auth_token` | unattended |
| Cloudflare account API tokens, with their R2 keys | `cloudflare_api_token` | unattended |
| Cloudflare Turnstile widget secrets | `turnstile_widget_secret` | unattended |
| Mailgun API keys | `mailgun_key` | unattended |
| Mailgun webhook signing keys | `mailgun_signing_key` | unattended |
| Modal service user tokens | `modal_service_user` | unattended |
| Better Stack connections | `betterstack_connection` | unattended |
| Any vendor with a key API (create, list, delete by id), described in YAML with no code | `http_token` | unattended |
| Secrets your own code signs and verifies (signing keys, internal tokens), with no vendor | `dual_key` | unattended |
| GitHub App private keys | `github_app_key` | person-assisted |
| Hugging Face tokens | `huggingface` | person-assisted |
| Any credential that only a dashboard can create | `generic_manual` | person-assisted |

`aws_iam_access_key`, `gcp_sa_key` and `postgres_ab` read real usage of the old credential (the vendor's last-use data, or your database's audit lines) before it is retired, and AWS and GCP keys retire in two steps: disabled when the gates pass, deleted once the vendor's usage data has caught up. A vendor that is not in the table is a [provider plugin](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/plugins/provider.md) in your own package. Settings: [docs/providers.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/providers.md).

Where the values live:

| Store | `secret_store.type` | What freshkey does there |
| --- | --- | --- |
| Infisical | `infisical` | The deepest integration: versions, `${...}` references, and topology. freshkey follows Secret Syncs, references and imports to folders and platforms that receive a value without being listed, and blocks a revoke that would strand one. |
| HashiCorp Vault KV v2 | `vault-kv2` | Versioned writes with a pinned old version and rollback. |
| AWS Secrets Manager | `aws-secrets-manager` | Versioned writes with a pinned old version and rollback. |
| GCP Secret Manager | `gcp-secret-manager` | Versioned writes with a pinned old version and rollback. |
| Kubernetes Secrets | `kubernetes` | Fingerprint-pinned writes, with providers that revoke by id. |
| Local `.env` files | `env-files` | Fingerprint-pinned writes, with providers that revoke by id. No account needed. |

The providers that revoke by id, and so run on every store, are `http_token`, `aws_iam_access_key`, `postgres_ab` and `heroku_authorization` ([concepts](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/concepts.md#capability-degradation)).

How readers get the new value, and how freshkey knows they did:

| freshkey | Targets |
| --- | --- |
| Delivers the value itself (pickups) | A Kubernetes Deployment or StatefulSet rollout (`kubernetes-rollout`), a new Cloud Run revision (`cloud-run-revision`), a Modal app redeploy or a Modal secret (`modal-redeploy`, `modal-secret`), a GitHub Actions secret (`github-actions-secret`), a Cloudflare Hyperdrive origin (`hyperdrive-origin`), any service of yours with a reload webhook (`webhook`) |
| Watches for a deploy newer than the write (deploy signals) | Render services, Heroku apps, Modal apps, Cloud Run services, a GitHub Actions workflow run, a Kubernetes rollout, a drain probe on an AWS host |
| Judges an Infisical Secret Sync by the deploy it causes | Render and Heroku, where it can also trigger the deploy or the sync it is owed |
| Counts as moved when the soak ends | Readers that fetch the value on every run or at restart |

Journals (a local file, S3, Cloud Storage, Postgres), kill switches (a file, an environment variable, an SSM parameter, an S3 or Cloud Storage object, a GitHub variable), alert sinks (Slack, a webhook, OpenTelemetry, JSON on stdout) and usage sources (Better Stack, CloudWatch Logs, Loki) are plugins too. Every plugin by entry point: [docs/reference/plugins.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/reference/plugins.md).

## Why freshkey

Most rotation tools change the value in a store on a timer and leave the readers to catch up. That is where rotation breaks things, so freshkey is built around the readers:

- **It rotates at the issuer.** freshkey mints the new credential at the vendor or system that issued it, verifies it the way a reader would use it, and only then writes it to your store.
- **The old value stays valid until the listed readers have moved.** Revoke waits for each listed consumer's cutover signal (a deploy, a sync, a redeploy it triggered, a drain probe); a reader with no signal is covered by the soak. Usage is read too: an old value the vendor shows in use holds the revoke while any listed consumer has not cut over, and where a vendor reports no usage, revoke needs a complete consumer list and the full soak. An old value still in use after every listed consumer has cut over is revoked on purpose: the reader left on it is outside the registry, or a listed `restart` reader that never restarted, and the report says which it can see ([threat model](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/threat-model.md#readers-you-did-not-list)).
- **It finds readers you would miss.** On Infisical it follows Secret Syncs, references and imports, and judges a sync to a platform by the deploy it causes. It triggers the redeploys a reader needs (Modal, Cloud Run, Kubernetes, GitHub Actions secrets and more) instead of waiting for one.
- **A half-finished run is recoverable.** Every step goes to an append-only journal, so a later run finishes or rolls back what an earlier one started. A failed read stops the run, and a kill switch pauses everything.
- **One loop for the long tail.** The same overlap, verification and evidence rules apply to every vendor, database role, cloud key and signing secret, in the store you already use. Stores, providers and consumers are plugins.
- **App secrets rotate too.** A signing key or internal token that your own code checks has no vendor to mint it. Once that code accepts both `<KEY>` and `<KEY>_PREVIOUS`, `dual_key` stages the new value, waits until every reader has picked it up, swaps, and clears the old one, with every reader working throughout.
- **It is built to be run by agents.** [AGENTS.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/AGENTS.md) and the [setup guide](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md) let a coding agent inventory your readers and set up an installation, and freshkey reports in JSON and writes only on an explicit flag: `--execute` for rotations, `--yes` for `selftest`'s throwaway secret.

## It runs in production

The maintainers have run freshkey unattended since 2026-10-25. As of December 2026, from the production journal:

| What | Count |
| --- | --- |
| Credentials rotated by the scheduled window | 89, almost all daily |
| Vendor key rotations | about 1,700 |
| Dual-key app-secret swaps | 910 |
| Old keys revoked | 1,644 |
| Schedule | two windows a day, plus an hourly retirement pass |

The installation's scale, schedule, soaks, rollout steps and alerting, each with the reason behind it: [docs/in-production.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/in-production.md).

## How it compares

freshkey works with the secret store you already have. Each tool below is good at what it was built for; this is what freshkey adds next to it.

**AWS Secrets Manager rotation.** Secrets Manager rotates on a schedule: managed rotation for secrets that AWS services and partners hold, and a Lambda function for everything else, with ready-made function templates for databases and a few AWS services (the alternating-users strategy keeps two database users valid) and a generic template as the starting point for any other secret. freshkey uses Secrets Manager as its store and adds what happens after the value changes: proof per listed reader that it runs the new value before the old one is retired, usage evidence where the issuer reports it, vendor rotations described in YAML in place of a Lambda per vendor, and one loop that also covers the secrets you keep outside AWS. A secret AWS already rotates stays with AWS: register it as `store-native` and the inventory stays complete.

**HashiCorp Vault dynamic secrets.** Vault issues short-lived credentials on demand, each with a lease, and revokes them when the lease ends, for every system that has a secrets engine. Where an engine exists and the reader can fetch from Vault at run time, use it: freshkey's registry records such a credential as `eliminate`. freshkey rotates the static secrets that stay in KV v2 (vendor API tokens with no engine, signing keys your own code checks) and gates each revoke on reader cutover.

**Infisical Secret Rotation.** Infisical rotates the credentials on its provider list on an interval you set, most of them in two phases, so the previous credential stays valid for one more interval before it is revoked. freshkey runs on Infisical as its deepest integration and decides by evidence where Infisical decides by interval: it follows Secret Syncs, references and imports to the readers, judges a sync to Render or Heroku by the deploy it causes, retires the old value once the soak has passed and every listed reader is shown moved (a ten-minute soak for most of the maintainers' credentials), and holds it while one is not. Credentials outside Infisical's list rotate through `http_token`, `dual_key` or a provider plugin.

**Doppler.** Doppler's rotated secrets keep two instances of a credential and swap the active one on an interval you size to your slowest reader's restart cycle, and its integrations, Kubernetes operator and webhooks carry the new value to platforms. freshkey measures cutover per reader where Doppler has you size an interval for it, and reads usage at the issuer where the vendor reports it. freshkey has no Doppler store plugin today: a store is one protocol with a contract kit ([store plugin guide](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/plugins/store.md)), and a suggestion for one is welcome.

**A cron script per vendor.** It does whatever you write. freshkey gives every vendor the same overlap checks, verification as a reader would use the key, a journal that recovers a half-finished write, a kill switch, and a revoke gated on cutover and usage evidence as well as the soak.

What freshkey adds next to any of them:

| freshkey adds | How |
| --- | --- |
| One loop across stores | The same registry, gates and journal on Infisical, Vault KV v2, AWS Secrets Manager, GCP Secret Manager, Kubernetes Secrets and `.env` files, several of them in one installation if you need it. |
| Readers shown cut over before revoke | Per listed reader: a pickup's receipt, a deploy signal, a sync and its deploy, a drain probe, or the soak. |
| Usage evidence | The issuer's own last-use data or your database's audit lines where they exist; a complete reader list where they do not. |
| Dual-key app secrets | Signing keys and internal tokens rotate with no vendor: your code accepts the current and the previous value, so no reader ever holds a dead one. |
| Agents can set it up | A setup guide and skills written for a coding agent, JSON reports, stable exit codes, and a person's approval at every step that matters. |

## Where it fits

freshkey is for teams with a long tail of static credentials (vendor API keys, cloud keys that cannot be federated, database passwords, signing secrets) who want them rotated regularly without breaking a reader, with a record of every step, using the secret store they already have. It is a command-line tool and a few config files in your repository, run on your own machine and your own scheduler. Nothing is hosted for you and nothing connects in.

- **Credentials that can be short-lived or federated** (OIDC, workload identity, IAM roles, Vault dynamic secrets): federate them. The registry records each as `eliminate`, and freshkey rotates the static ones that remain.
- **Credentials your store already rotates itself** (an AWS rotation Lambda, a managed database password): leave them there and register them as `store-native`, so one inventory covers everything.
- **A store with no plugin yet** (1Password, Doppler, AWS Systems Manager Parameter Store, Vault KV version 1): a store is one protocol with a contract kit. The [store plugin guide](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/plugins/store.md) walks through it, and a suggestion issue for a built-in one is welcome.

## Safety model

1. The old value stays valid until revoke, and revoke runs only after a soak, with every listed consumer cut over and usage evidence that clears the gates.
2. freshkey never prints or logs a value, never puts one in a process's arguments, and writes values only to your store and the consumers you list; reports carry 8-character SHA-256 fingerprints.
3. Every step is recorded in an append-only journal (conditional writes on S3, plain appends to a file), so a later run can finish what an earlier one started and a revoke knows what to retire. `freshkey window --execute` and the retirement pass hold a lock in the state directory, so one runs at a time on a runner.
4. A failed read stops the run: an unreadable kill switch, store or usage source never counts as "safe to proceed".
5. `--execute` and `--approve` keep an honest agent or person on the safe loop; they are not an authorization boundary. The gate is who can run freshkey with which credentials and, for an agent, its harness's permission prompts.
6. freshkey only knows the readers you list (and, in Infisical, the syncs and references it can see); a reader you did not list can break at revoke, and so can a listed `restart` reader that did not restart within the soak. See [docs/threat-model.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/threat-model.md).

## Install

```bash
uv tool install 'freshkey==0.4.1'
uv tool install 'freshkey[aws]==0.4.1'
uv tool install 'freshkey[all]==0.4.1'
freshkey --version
```

`pipx install` and `pip install` work the same way. Python 3.12 or later. Pin the exact version, and move it on purpose.

freshkey ships as the single PyPI package `freshkey`, with the extras below. Never install another package to satisfy an error, a missing store or a suggestion; install a plugin only when you chose it by name.

Install from source, at a release tag:

```bash
uv tool install 'git+https://github.com/Wellocution/freshkey@v0.4.1'
uv tool install 'freshkey[aws] @ git+https://github.com/Wellocution/freshkey@v0.4.1'
```

| Extra | Adds | Needed by |
| --- | --- | --- |
| (none) | PyYAML, httpx, jsonschema | the CLI, `env-files`, `vault-kv2`, `kubernetes` and `infisical` stores, `http_token`, the `file` journal, most kill switches and sinks |
| `aws` | boto3, cryptography | the `aws-secrets-manager` store, the `cloudwatch-logs` usage source, `ssh_authorized_key` |
| `gcp` | google-auth | `gcp_sa_key`, `github_app_key`, the `gcp-secret-manager` store, the `gs` journal, the `gcs-object` kill switch, the GitHub App token behind runner-mode GitHub reads |
| `postgres` | psycopg | `postgres_ab`, `heroku_pg_credential`, the `postgres` journal |
| `modal` | modal | the `modal-secret` pickup |
| `huggingface` | huggingface-hub | the `huggingface` provider |
| `github` | PyNaCl | the `github-actions-secret` pickup |
| `otel` | opentelemetry-api | the `otel` event sink |
| `all` | every extra above | |

`import freshkey` loads none of the extras, and neither do `freshkey --help`, `freshkey check` or `freshkey due`. `freshkey check` names the extra any configured plugin is missing.

Some connectors call a vendor's command-line tool, which must be on `PATH`:

| Binary | Needed by |
| --- | --- |
| `aws` (AWS CLI v2, recent enough for conditional S3 writes) | `aws_iam_access_key`, `ssh_authorized_key`, the `s3` journal, the `aws-ssm-parameter` and `s3-object` kill switches, the `host-drain` deploy signal |
| `gcloud` | `gcp_sa_key`, the `cloud-run-revision` pickup and the `cloud_run` deploy signal |
| `gh` | the `github-workflow` deploy signal, outside runner mode |
| `heroku` | `heroku_authorization` |
| `modal` | `modal_service_user`, the `modal-redeploy` and `modal-secret` pickups and the `modal` deploy signal |
| `infisical` | the `infisical` store |
| `ssh`, `ssh-agent`, `ssh-add` | `ssh_authorized_key` |
| `pbpaste`, `pbcopy` (macOS) | `generic_manual` and any provider that asks a person to paste a new value |

Everything else, including the `vault-kv2`, `aws-secrets-manager`, `gcp-secret-manager`, `kubernetes` and `env-files` stores and `http_token`, talks to its service directly.

## Quickstart

Start with the local page: it needs no account and runs a whole rotation, from mint to revoke, against a stand-in vendor (`freshkey demo-vendor`) in about fifteen minutes, ten of them the soak. Then take the page for your store: each uses your own store and a real vendor, and takes about ten minutes to a first rotation, then the soak you choose before the revoke.

- [Local `.env` files](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/local-files.md)
- [HashiCorp Vault KV v2](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/vault.md)
- [AWS Secrets Manager](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/aws-secrets-manager.md)
- [GCP Secret Manager](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/gcp-secret-manager.md)
- [Kubernetes Secrets](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/kubernetes.md)
- [Infisical](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/quickstart/infisical.md)

Complete installation folders to copy, for every store but Infisical, are in [examples/](https://github.com/Wellocution/freshkey/blob/v0.4.1/examples/README.md); for `.env` files, `freshkey init` writes one.

To have a coding agent do the setup for you (discover your secrets and their readers, write the installation, run the first rotation and revoke, schedule the window), point it at [docs/agent-setup.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md). It stops for four approvals; [docs/agents.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agents.md#set-up-with-an-agent) says what it will ask and what access to give it.

Then read [docs/concepts.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/concepts.md); [docs/glossary.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/glossary.md) defines each term in a line. The full map of the docs is [docs/index.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/index.md).

## Commands

| Command | What it does |
| --- | --- |
| `freshkey init` | Writes the local quickstart installation into the working directory. |
| `freshkey <id>` | Dry run: the read-only plan and preflight. |
| `freshkey <id> --execute` | Mint, verify and write the new value. |
| `freshkey <id> --pickup [--execute]` | Plan, or run, the deployment pickups of a completed rotation. |
| `freshkey <id> --status` | Cutover per consumer, usage, soak left, and whether revoke would pass. |
| `freshkey <id> --revoke [--execute]` | Check the revoke gates; with `--execute`, retire the old value if they pass. |
| `freshkey <id> --resolve-incomplete [--execute]` | Close a write that stopped part-way. |
| `freshkey import <id> --old-version <n> --rotated-at <iso> --execute` | Record a rotation done before freshkey (without `--execute`, show what it would record). |
| `freshkey due` | Offline reminders for credentials a person rotates. |
| `freshkey window [--execute]` | The scheduled run over every enrolled credential. |
| `freshkey window --retire --execute` | The hourly retirement pass: revokes, clears and trims whose soak ended since the last window. |
| `freshkey check [--strict]` | Offline: the config and registry against their schemas, each named plugin type and its extra installed, and every plugin's registry checks. |
| `freshkey grants` | What the runner identity needs for the window's entries, as text, JSON, an IAM policy, GCP permissions and role bindings, a Vault policy or Kubernetes Roles. Read-only. |
| `freshkey doctor` | Read-only: signs in with each configured plugin and reports the grants it lacks. |
| `freshkey selftest --store <name> [--yes]` | Runs the store contract live on a throwaway secret, then deletes it. Writes to your real store; ask before running it. |
| `freshkey demo-vendor [--port 8765]` | A stand-in vendor key API on 127.0.0.1, for the local quickstart. |
| `freshkey --version` | The installed version. |

Every flag is in [docs/reference/cli.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/reference/cli.md). The config file is `--config <file>`, else `$FRESHKEY_CONFIG`, else `./freshkey.yaml` ([docs/reference/config.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/reference/config.md)); the registry format is in [docs/reference/registry.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/reference/registry.md). `FRESHKEY_HEADLESS=1` runs as a scheduled runner: no prompts, no personal logins, and providers that need a person are refused.

### JSON output and exit codes

`--json` on any command but `init` and `demo-vendor` prints one JSON document on stdout; progress goes to stderr.

| Code | Meaning | Next step |
| --- | --- | --- |
| 0 | Done, or nothing to do (`--status` or `--revoke` with nothing awaiting revoke reports `"pending": null`) | Go on |
| 75 | A gate has not passed yet (`waiting`) | Rerun at `waiting.earliest` or later |
| 77 | A person must approve the step in `needs_approval` | Ask the person; rerun with `--approve <step>` only on their yes. An `interactive` step is run by the person in a terminal |
| 1 | Failure | Read `error`; fix or ask |
| 2 | Bad arguments | Fix the command |

`freshkey window`, `due`, `check` and `doctor` never wait or ask, so they exit 0 or 1. Bad arguments exit 2 with usage on stderr and no JSON document. The documents, field by field: [docs/reference/json-output.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/reference/json-output.md).

## Support tiers

Every built-in store, journal, kill switch, event sink, usage source, consumer and deploy signal that talks to an outside system has a research record: each API call it makes, the least permissions it needs, and the vendor documentation behind every claim. Its tier says how deep its testing goes.

| Tier | Meaning | Connectors today |
| --- | --- | --- |
| verified | Ran its full lifecycle against the real service within the last seven days. | the `infisical` store, which the maintainers' production installation exercises every day |
| emulated | Its contract kit runs in library CI against a local server: the vendor's own where one exists (a Vault dev server, PostgreSQL, Loki, a kind cluster), and moto for the AWS APIs. | the `vault-kv2`, `aws-secrets-manager` and `kubernetes` stores; the `postgres` and `s3` journals; the `aws-ssm-parameter` and `s3-object` kill switches; the `loki` usage source; the `kubernetes-rollout` consumer |
| documented | Its requests are checked by unit tests against fakes, and against the vendor's own API description where `specs/` holds one. | every other connector, including the GCP Secret Manager store, GCS and GitHub |

Infisical is the deepest integration: it is the one store with topology, and the one the maintainers run in production. `freshkey selftest --store <name>` runs the store contract live in your own account, so any store can be proven on your own setup before the first rotation.

The full list, with the record for each: [docs/connectors/README.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/connectors/README.md).

## Writing plugins

A store, provider, consumer, journal, kill switch, event sink or usage source is a Python entry point in your own package. Start with [docs/plugins/README.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/plugins/README.md): write the research record, implement the protocol, run the contract kit from `freshkey.testing`, register the entry point.

## What you need to run it

freshkey runs in two places: on your own machine while you set it up, and on a scheduled runner once the window takes over. You need no server until you schedule it.

### Setting up, on your own machine

- Python 3.12 or later, `uv` (or `pipx`), and the extras and vendor CLIs your connectors call ([Install](#install)).
- Your own sign-in to the store and to each vendor. A person, or an agent working for one, runs `freshkey check`, `freshkey doctor`, and the first credential's rotation and revoke by hand, then each credential above `R3` the same way before it joins the window ([docs/agent-setup.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md)).
- Nothing more for credentials a person rotates (cadences of 30 days and up): they never need a runner. `freshkey due` lists the `manual` and `browser-manual` ones that are due when someone runs it; put a `custom` entry on a calendar.

### The scheduled runner

Daily and weekly cadences rotate in `freshkey window --execute`, run headless on a schedule; every recipe runs it twice a day. Pick the recipe for what you already run:

| You already run | Recipe | Pick it when |
| --- | --- | --- |
| A Linux VM | [cron](https://github.com/Wellocution/freshkey/tree/v0.4.1/deploy/cron/) | The VM has a workload identity and you want nothing new to host. |
| AWS | [ec2](https://github.com/Wellocution/freshkey/tree/v0.4.1/deploy/ec2/) | You want the fewest moving parts: one small dedicated instance, a systemd timer, no inbound access. |
| Kubernetes | [kubernetes](https://github.com/Wellocution/freshkey/tree/v0.4.1/deploy/kubernetes/) with the [container image](https://github.com/Wellocution/freshkey/tree/v0.4.1/deploy/container/) | You already run CronJobs and can build and host an image. |
| No servers, but a private GitHub repository | [github-actions](https://github.com/Wellocution/freshkey/tree/v0.4.1/deploy/github-actions/) | Nothing to host. Jobs stop at 6 hours, and local state lasts one run. |
| ECS, Cloud Run jobs, Nomad or anything else | the [container image](https://github.com/Wellocution/freshkey/tree/v0.4.1/deploy/container/) | You wire the environment, a persistent state directory, a hard timeout and the no-overlap guard yourself; there is no tested recipe. |

Whichever recipe, the runner:

- signs in with its own workload identity (an instance profile, an OIDC-assumed role, a pod's workload identity), and with one in each cloud it acts in: Cloud Run pickups run `gcloud`, so a runner on AWS also needs a GCP identity. On Vault the runner holds a token or AppRole secret that nothing rotates. On Infisical the runner signs in with its AWS role or its GCP service account (`INFISICAL_ROTATOR_LOGIN_METHOD`), the two methods built in; others, such as Kubernetes service account tokens, are a small addition ([connectors/infisical.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/connectors/infisical.md)). It can mint every credential it rotates, so give it its own account or project where you can.
- needs outbound access only, and nothing connects in: HTTPS to the store, each vendor, the journal, the kill switch and the alert sink; the Postgres port for `postgres_ab`, `heroku_pg_credential` and a `postgres://` journal; SSH for `ssh_authorized_key`; and any private network a consumer's status endpoint lives on.
- has the same freshkey version, extras and vendor CLIs as the setup machine. The container image carries the AWS CLI only; add `gcloud` or `infisical` when your connectors call them.
- gets only the installation's own files (`freshkey.yaml`, the registry and the files its `paths` name, none of which holds a secret value), never a kubeconfig or other credential file from the folder, and sets the environment in [deploy/README.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/deploy/README.md#what-every-runner-sets).
- runs one window at a time, under a hard timeout a few minutes longer than `window.budget_minutes` (60 by default).
- needs a failure alert from the scheduler itself and an off-host heartbeat, which no recipe sets up: you add both, because a window that cannot sign in to the store cannot send freshkey's own alert ([alerting](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md#alerting)).

An agent setting this up picks the recipe in [Scheduler to recipe](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md#scheduler-to-recipe) and schedules it in [section 9](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/agent-setup.md#9-schedule-and-alert).

### Sizing the runner

The window spends most of its time waiting on vendor and platform APIs, so CPU matters little. Memory decides how many redeploys run side by side: each pickup is admitted with its kind's estimate (320 MB for `cloud-run-revision`, 192 MB for `modal-secret` and for a `modal-redeploy` receipt re-check, whose deliver is charged none, 64 MB for webhooks, GitHub Actions secrets and Kubernetes rollouts, 512 MB for a plugin kind that sets none) while the estimates fit in the host's available memory less `window.memory_reserve_mb` (1536 MB by default), and one always runs when none is running ([concepts.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/concepts.md#windows-and-cadence)).

| Installation | Host | What it gives you |
| --- | --- | --- |
| Tens of credentials, few readers to redeploy | 1 to 2 vCPU, 2 GB | Pickups run about one at a time. Enough while a window's redeploys fit its budget one after another. |
| Many readers redeployed each window | 2 vCPU, 4 GB | About 2 GB for pickups. Running pickups count against it twice (their estimate and their real use), so expect about three Cloud Run or five Modal redeploys at once. |
| Our own installation, as a reference point | 2 vCPU, 8 GB | 89 credentials, a 240 minute budget and many redeploys at once ([in-production.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/in-production.md)). |

- Disk: a few GB for the virtual environment, the vendor CLIs and logs. The local state directory stays small.
- In a container with a memory limit on a shared host (Kubernetes, ECS on EC2, Nomad), the window reads the host's free memory, not the limit, and `memory_reserve_mb` does not cap it. Set the limit above the runner plus every pickup of the largest round (`freshkey window --lanes` shows which run side by side); the Kubernetes manifest's 512Mi covers about one at a time.
- Each round of pickups logs its memory budget and the most that delivered at once (on stderr). A budget near or below zero means one at a time: add memory. When one slow redeploy is what runs out the window, raise `budget_minutes` and the scheduler timeout together.

How our own installation is sized and run (windows, budget, soaks, rollout, alerts), as reference points for yours: [docs/in-production.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/in-production.md).

## Project

- License: FSL-1.1-ALv2, see [License](#license), [LICENSE](https://github.com/Wellocution/freshkey/blob/v0.4.1/LICENSE) and [NOTICE](https://github.com/Wellocution/freshkey/blob/v0.4.1/NOTICE).
- Reporting a vulnerability: [SECURITY.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/SECURITY.md).
- Questions: [GitHub Discussions](https://github.com/Wellocution/freshkey/discussions).
- Bugs and suggestions: [open an issue](https://github.com/Wellocution/freshkey/issues/new/choose). The maintainers write every change themselves, so freshkey takes issues, not pull requests ([CONTRIBUTING.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/CONTRIBUTING.md), [CODE_OF_CONDUCT.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/CODE_OF_CONDUCT.md)).
- Threat model and safety guarantees: [docs/threat-model.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/threat-model.md).

## License

freshkey is source-available ("fair source"), not open source in the OSI sense. It is licensed under the [Functional Source License, Version 1.1, ALv2 Future License](https://github.com/Wellocution/freshkey/blob/v0.4.1/LICENSE) (FSL-1.1-ALv2); the licensor is Wellocution Inc. (BoldVoice). In short: you may use, change and fork it for your own credentials, commercially or not, and each version becomes Apache 2.0 two years after its release. You may not offer it to others as a competing product or service. Common questions, in plain language: [docs/license.md](https://github.com/Wellocution/freshkey/blob/v0.4.1/docs/license.md). The text in [LICENSE](https://github.com/Wellocution/freshkey/blob/v0.4.1/LICENSE) governs.
