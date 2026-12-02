# freshkey

freshkey rotates credentials with overlap. It mints a new value while the old one stays valid, verifies the new one the way a consumer would use it, writes it to your secret store, and helps each consumer pick it up. It revokes the old value only once every listed consumer shows it runs the new one (or, for a reader that picks it up at restart or next run, the soak has passed) and the evidence says the old one is no longer used.

It works with Vault, AWS Secrets Manager, GCP Secret Manager, Kubernetes Secrets, Infisical and plain `.env` files. Stores, credential types, deployment targets, journals, kill switches and alerting are plugins, so your own package can add any of them.

**Infisical has the deepest support so far.** It is the store freshkey was first built against, so its connector does the most: it reads Infisical's Secret Syncs, references and imports, so it finds folders that receive a value without being listed, judges a sync to Render or Heroku by the deploys it causes, and blocks a revoke that could strand a reader. Start with the [Infisical quickstart](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/infisical.md). Other stores have less behind them today ([Support tiers](#support-tiers)), and issues about them are welcome.

Coding agents start from [AGENTS.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/AGENTS.md): it routes to the setup guide ([docs/agent-setup.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md)) or to the loop for an installation that already exists.

## Safety model

1. The old value stays valid until revoke, and revoke runs only after a soak, with every listed consumer cut over and usage evidence that clears the gates.
2. freshkey never prints or logs a value, never puts one in a process's arguments, and writes values only to your store and the consumers you list; reports carry 8-character SHA-256 fingerprints.
3. Every step is recorded in an append-only journal (conditional writes on S3, plain appends to a file), so a later run can finish what an earlier one started and a revoke knows what to retire. freshkey takes no lock across processes; the deployment recipes run one window at a time.
4. A failed read stops the run: an unreadable kill switch, store or usage source never counts as "safe to proceed".
5. `--execute` and `--approve` keep an honest agent or person on the safe loop; they are not an authorization boundary. The gate is who can run freshkey with which credentials and, for an agent, its harness's permission prompts.
6. freshkey only knows the readers you list (and, in Infisical, the syncs and references it can see); a reader you did not list can break at revoke, and so can a listed `restart` reader that did not restart within the soak. See [docs/threat-model.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/threat-model.md).

## Why freshkey

Most rotation tools change the value in a store on a timer and leave the readers to catch up. That is where rotation breaks things, so freshkey is built around the readers:

- **It rotates at the issuer.** freshkey mints the new credential at the vendor or system that issued it, verifies it the way a reader would use it, and only then writes it to your store.
- **The old value stays valid until the listed readers have moved.** Revoke waits for each listed consumer's cutover signal (a deploy, a sync, a redeploy it triggered, a drain probe); a reader with no signal is covered by the soak. Usage evidence is checked too: where the vendor reports use, the old value must be idle; where it cannot, revoke needs a complete consumer list and the full soak. A reader still on the old value after every listed consumer has cut over is broken on purpose and named in the report ([threat model](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/threat-model.md#readers-you-did-not-list)).
- **It finds readers you would miss.** On Infisical it follows Secret Syncs, references and imports, and judges a sync to a platform by the deploy it causes. It can trigger the redeploys a reader needs (Modal, Cloud Run, GitHub Actions secrets and more) instead of waiting for one.
- **A half-finished run is recoverable.** Every step goes to an append-only journal, so a later run finishes or rolls back what an earlier one started. A failed read stops the run, and a kill switch pauses everything.
- **One loop for the long tail.** The same overlap, verification and evidence rules apply to every vendor, database role, cloud key and signing secret, in the store you already use. Stores, providers and consumers are plugins.
- **It is built to be run by agents.** [AGENTS.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/AGENTS.md) and the [setup guide](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md) let a coding agent inventory your readers and set up an installation, and freshkey reports in JSON and writes only on an explicit flag: `--execute` for rotations, `--yes` for `selftest`'s throwaway secret.
- **It runs in production.** The maintainers rotate about 85 credentials with it, almost all daily, unattended: [how we run it](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/in-production.md).

How it compares with other approaches:

| You may already have | What it does well | What freshkey adds |
| --- | --- | --- |
| Dynamic or short-lived secrets issued on demand | Nothing long-lived to rotate, for the systems they support. | Where they fit, use them instead. freshkey is for the static keys nothing issues dynamically: vendor API tokens, signing secrets, cloud keys that cannot be federated. |
| Rotation built into a secret store or cloud provider | Scheduled rotation for the databases and vendors on its list, with no extra tool. | Per-reader cutover checks and, where the vendor reports it, usage evidence before the old value stops working; vendors outside that list; the same rules across stores. |
| A cron script per vendor | Whatever you write. | Overlap checks, verification as a reader would use the key, a journal to recover a half-finished write, a kill switch, and revoke gated on cutover and usage evidence as well as the soak, the same way for every vendor. |

It is for teams with a long tail of static credentials (vendor API keys, cloud keys that cannot be federated, database passwords) who want them rotated regularly without breaking a reader, with a record of every step, using the secret store they already have.

### When not to use it

- Every credential you hold can be short-lived or federated (OIDC, workload identity, IAM roles, Vault dynamic secrets). Do that; there is nothing left to rotate.
- Your store's own rotation covers every credential you have, and retiring the old value on a schedule is acceptable to you.
- You want a hosted service with a web interface. freshkey is a command-line tool and a few config files in your repository, run by you.
- Your secrets live in a store freshkey has no plugin for (1Password, Doppler, AWS Systems Manager Parameter Store, Vault KV version 1), and writing a [store plugin](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/plugins/store.md) is not worth it to you.
- You need a mature tool. freshkey is at 0.3.1, and its only production installation so far runs on Infisical; see [Support tiers](#support-tiers).

## Install

```bash
uv tool install freshkey
uv tool install 'freshkey[aws]'
uv tool install 'freshkey[all]'
freshkey --version
```

`pipx install` and `pip install` work the same way. Python 3.12 or later.

Install from source:

```bash
uv tool install 'git+https://github.com/Wellocution/freshkey'
uv tool install 'freshkey[aws] @ git+https://github.com/Wellocution/freshkey'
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

Start with the local page: it needs no account and runs a whole rotation, from mint to revoke, against a stand-in vendor (`freshkey demo-vendor`) in about fifteen minutes, ten of them the soak. The other pages use your own store and a real vendor; each takes about ten minutes to a first rotation, then the soak you choose before the revoke.

- [Local `.env` files](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/local-files.md)
- [HashiCorp Vault KV v2](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/vault.md)
- [AWS Secrets Manager](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/aws-secrets-manager.md)
- [GCP Secret Manager](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/gcp-secret-manager.md)
- [Kubernetes Secrets](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/kubernetes.md)
- [Infisical](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/quickstart/infisical.md)

Complete installation folders to copy, for every store but Infisical, are in [examples/](https://github.com/Wellocution/freshkey/blob/v0.3.1/examples/README.md).

To have a coding agent do the setup for you (discover your secrets and their readers, write the installation, run the first rotation and revoke, schedule the window), point it at [docs/agent-setup.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md). It stops for four approvals; [docs/agents.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agents.md#set-up-with-an-agent) says what it will ask and what access to give it.

Then read [docs/concepts.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/concepts.md); [docs/glossary.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/glossary.md) defines each term in a line. The full map of the docs is [docs/index.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/index.md).

## Commands

| Command | What it does |
| --- | --- |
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

Every flag is in [docs/reference/cli.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/reference/cli.md). The config file is `--config <file>`, else `$FRESHKEY_CONFIG`, else `./freshkey.yaml` ([docs/reference/config.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/reference/config.md)); the registry format is in [docs/reference/registry.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/reference/registry.md). `FRESHKEY_HEADLESS=1` runs as a scheduled runner: no prompts, no personal logins, and providers that need a person are refused.

### JSON output and exit codes

`--json` on any command but `demo-vendor` prints one JSON document on stdout; progress goes to stderr.

| Code | Meaning | Next step |
| --- | --- | --- |
| 0 | Done, or nothing to do (`--status` or `--revoke` with nothing awaiting revoke reports `"pending": null`) | Go on |
| 75 | A gate has not passed yet (`waiting`) | Rerun at `waiting.earliest` or later |
| 77 | A person must approve the step in `needs_approval` | Ask the person; rerun with `--approve <step>` only on their yes. An `interactive` step is run by the person in a terminal |
| 1 | Failure | Read `error`; fix or ask |
| 2 | Bad arguments | Fix the command |

`freshkey window`, `due`, `check` and `doctor` never wait or ask, so they exit 0 or 1. Bad arguments exit 2 with usage on stderr and no JSON document. The documents, field by field: [docs/reference/json-output.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/reference/json-output.md).

## Support tiers

Every connector to an outside system has a research record that cites the vendor's documentation for each call it makes. Its tier says how far it has been tested.

| Tier | Meaning | Connectors today |
| --- | --- | --- |
| verified | Has run its full lifecycle against the real service. | the `infisical` store |
| emulated | Its contract kit runs against an official local server or emulator in library CI. | the `vault-kv2`, `aws-secrets-manager` and `kubernetes` stores; the `postgres` and `s3` journals; the `aws-ssm-parameter` and `s3-object` kill switches; the `loki` usage source; the `kubernetes-rollout` consumer |
| documented | Has a research record; its requests are checked by unit tests against the vendor's API description. | every other connector, including the GCP Secret Manager store, GCS and GitHub |

The full list, with the record for each: [docs/connectors/README.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/connectors/README.md).

## Writing plugins

A store, provider, consumer, journal, kill switch, event sink or usage source is a Python entry point in your own package. Start with [docs/plugins/README.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/plugins/README.md): write the research record, implement the protocol, run the contract kit from `freshkey.testing`, register the entry point.

## What you need to run it

freshkey runs in two places: on your own machine while you set it up, and on a scheduled runner once the window takes over. You need no server until you schedule it.

### Setting up, on your own machine

- Python 3.12 or later, `uv` (or `pipx`), and the extras and vendor CLIs your connectors call ([Install](#install)).
- Your own sign-in to the store and to each vendor. A person, or an agent working for one, runs `freshkey check`, `freshkey doctor`, and the first credential's rotation and revoke by hand, then each credential above `R3` the same way before it joins the window ([docs/agent-setup.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md)).
- Nothing more for credentials a person rotates (cadences of 30 days and up): they never need a runner. `freshkey due` lists the `manual` and `browser-manual` ones that are due when someone runs it; put a `custom` entry on a calendar.

### The scheduled runner

Daily and weekly cadences rotate in `freshkey window --execute`, run headless on a schedule; every recipe runs it twice a day. Pick the recipe for what you already run:

| You already run | Recipe | Pick it when |
| --- | --- | --- |
| A Linux VM | [cron](https://github.com/Wellocution/freshkey/tree/v0.3.1/deploy/cron/) | The VM has a workload identity and you want nothing new to host. |
| AWS | [ec2](https://github.com/Wellocution/freshkey/tree/v0.3.1/deploy/ec2/) | You want the fewest moving parts: one small dedicated instance, a systemd timer, no inbound access. |
| Kubernetes | [kubernetes](https://github.com/Wellocution/freshkey/tree/v0.3.1/deploy/kubernetes/) with the [container image](https://github.com/Wellocution/freshkey/tree/v0.3.1/deploy/container/) | You already run CronJobs and can build and host an image. |
| No servers, but a private GitHub repository | [github-actions](https://github.com/Wellocution/freshkey/tree/v0.3.1/deploy/github-actions/) | Nothing to host. Jobs stop at 6 hours, and local state lasts one run. |
| ECS, Cloud Run jobs, Nomad or anything else | the [container image](https://github.com/Wellocution/freshkey/tree/v0.3.1/deploy/container/) | You wire the environment, a persistent state directory, a hard timeout and the no-overlap guard yourself; there is no tested recipe. |

Whichever recipe, the runner:

- signs in with its own workload identity (an instance profile, an OIDC-assumed role, a pod's workload identity), and with one in each cloud it acts in: Cloud Run pickups run `gcloud`, so a runner on AWS also needs a GCP identity. On Vault the runner holds a token or AppRole secret that nothing rotates. On Infisical the runner signs in with its AWS role or its GCP service account (`INFISICAL_ROTATOR_LOGIN_METHOD`), the two methods supported so far; others, such as Kubernetes service account tokens, are a small addition ([connectors/infisical.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/connectors/infisical.md)). It can mint every credential it rotates, so give it its own account or project where you can.
- needs outbound access only, and nothing connects in: HTTPS to the store, each vendor, the journal, the kill switch and the alert sink; the Postgres port for `postgres_ab`, `heroku_pg_credential` and a `postgres://` journal; SSH for `ssh_authorized_key`; and any private network a consumer's status endpoint lives on.
- has the same freshkey version, extras and vendor CLIs as the setup machine. The container image carries the AWS CLI only; add `gcloud` or `infisical` when your connectors call them.
- gets only the installation's own files (`freshkey.yaml`, the registry and the files its `paths` name, none of which holds a secret value), never a kubeconfig or other credential file from the folder, and sets the environment in [deploy/README.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/deploy/README.md#what-every-runner-sets).
- runs one window at a time, under a hard timeout a few minutes longer than `window.budget_minutes` (60 by default).
- needs a failure alert from the scheduler itself and an off-host heartbeat, which no recipe sets up: you add both, because a window that cannot sign in to the store cannot send freshkey's own alert ([alerting](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md#alerting)).

An agent setting this up picks the recipe in [Scheduler to recipe](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md#scheduler-to-recipe) and schedules it in [section 9](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/agent-setup.md#9-schedule-and-alert).

### Sizing the runner

The window spends most of its time waiting on vendor and platform APIs, so CPU matters little. Memory decides how many redeploys run side by side: each pickup is admitted with its kind's estimate (320 MB for `cloud-run-revision`, 192 MB for `modal-secret` and for a `modal-redeploy` receipt re-check, whose deliver is charged none, 64 MB for webhooks, GitHub Actions secrets and Kubernetes rollouts, 512 MB for a plugin kind that sets none) while the estimates fit in the host's available memory less `window.memory_reserve_mb` (1536 MB by default), and one always runs when none is running ([concepts.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/concepts.md#windows-and-cadence)).

| Installation | Host | What it gives you |
| --- | --- | --- |
| Tens of credentials, few readers to redeploy | 1 to 2 vCPU, 2 GB | Pickups run about one at a time. Enough while a window's redeploys fit its budget one after another. |
| Many readers redeployed each window | 2 vCPU, 4 GB | About 2 GB for pickups. Running pickups count against it twice (their estimate and their real use), so expect about three Cloud Run or five Modal redeploys at once. |
| Our own installation, as a reference point | 2 vCPU, 8 GB | About 85 credentials, a 240 minute budget and many redeploys at once ([in-production.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/in-production.md)). |

- Disk: a few GB for the virtual environment, the vendor CLIs and logs. The local state directory stays small.
- In a container with a memory limit on a shared host (Kubernetes, ECS on EC2, Nomad), the window reads the host's free memory, not the limit, and `memory_reserve_mb` does not cap it. Set the limit above the runner plus every pickup of the largest round (`freshkey window --lanes` shows which run side by side); the Kubernetes manifest's 512Mi covers about one at a time.
- Each round of pickups logs its memory budget and the most that delivered at once (on stderr). A budget near or below zero means one at a time: add memory. When one slow redeploy is what runs out the window, raise `budget_minutes` and the scheduler timeout together.

How our own installation is sized and run (windows, budget, soaks, rollout, alerts), as reference points for yours: [docs/in-production.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/in-production.md).

## Project

- License: FSL-1.1-ALv2, see [License](#license), [LICENSE](https://github.com/Wellocution/freshkey/blob/v0.3.1/LICENSE) and [NOTICE](https://github.com/Wellocution/freshkey/blob/v0.3.1/NOTICE).
- Reporting a vulnerability: [SECURITY.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/SECURITY.md).
- Suggestions: open an issue; freshkey does not accept pull requests right now (see [CONTRIBUTING.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/CODE_OF_CONDUCT.md)).
- Threat model and safety guarantees: [docs/threat-model.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/threat-model.md).

## License

freshkey is source-available ("fair source"), not open source in the OSI sense. It is licensed under the [Functional Source License, Version 1.1, ALv2 Future License](https://github.com/Wellocution/freshkey/blob/v0.3.1/LICENSE) (FSL-1.1-ALv2); the licensor is Wellocution Inc. (BoldVoice). In short: you may use, change and fork it for your own credentials, commercially or not, and each version becomes Apache 2.0 two years after its release. You may not offer it to others as a competing product or service. Common questions, in plain language: [docs/license.md](https://github.com/Wellocution/freshkey/blob/v0.3.1/docs/license.md). The text in [LICENSE](https://github.com/Wellocution/freshkey/blob/v0.3.1/LICENSE) governs.
