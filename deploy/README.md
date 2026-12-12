# Runner recipes

A runner runs `freshkey window --execute` on a schedule, headless. Pick one:

| Recipe | Where it runs | Identity |
| --- | --- | --- |
| [container](container/) | The image the other recipes can run | Whatever the host gives it; nothing is baked in |
| [cron](cron/) | A Linux VM you already run | The VM's instance identity or a workload identity |
| [github-actions](github-actions/) | A scheduled GitHub Actions workflow | A cloud role assumed through GitHub's OIDC token |
| [kubernetes](kubernetes/) | A Kubernetes CronJob | A Kubernetes service account bound to a cloud role |
| [ec2](ec2/) | A dedicated EC2 instance with systemd timers | The instance profile |

## What every runner sets

| Variable | Value |
| --- | --- |
| `FRESHKEY_HEADLESS` | `1`: no personal logins and no prompts; modules that need a person are refused |
| `FRESHKEY_CONFIG` | Path to the installation's `freshkey.yaml` |
| `ROTATION_JOURNAL` | The shared journal URL, the same value as `journal.shared` in `freshkey.yaml`, so the runner appends to it |
| `ROTATION_STATE_DIR` | A private directory (mode 0700) for the local state file. Every gate reads the shared journal, so it may last one run; a directory that lasts across runs also keeps the propagates this runner wrote if the shared journal is rewritten ([threat model](../docs/threat-model.md#the-journal-the-state-directory-the-reach-map-and-the-registry)) |
| `INFISICAL_ROTATOR_IDENTITY_ID` | Infisical store only: the machine identity the runner signs in as ([connectors/infisical.md](../docs/connectors/infisical.md)). The `infisical` CLI must be on the `PATH`. |
| `INFISICAL_ROTATOR_LOGIN_METHOD` | Infisical store only: `aws-iam` (the default) signs in with the runner's AWS role; `gcp-id-token` with its GCP service account, through the metadata server. Infisical documents it for GKE with Workload Identity, Compute Engine and Cloud Run; freshkey has run it on Compute Engine only. The identity must have that auth method, trusting that role or service account. |

The registry, `freshkey.yaml` and the files its `paths` name are read from disk: ship them with the runner (a checkout, an image layer or a mounted volume). They hold no secret values. Ship only those files: an operator's kubeconfig or any other credential file in the installation folder stays behind (keep it outside the folder, or gitignored), and the runner signs in with its own identity.

No recipe alerts when the job itself fails before freshkey's sink exists (a failed store sign-in). Add the scheduler's own failure alert ([agent-setup.md](../docs/agent-setup.md#alerting)).


## Installing

Each release attaches hash-pinned `requirements-<extra>.txt` files (and `requirements.txt` with no extra), exported from the release's `uv.lock` with freshkey's own wheel pinned by hash, and attested like the wheel. Install from one with hash checking, never from a bare version, so the runner, which holds every credential it rotates, gets exactly the dependency tree the release was tested with:

```bash
gh release download v<version> --repo Wellocution/freshkey --pattern requirements-aws.txt
gh attestation verify requirements-aws.txt --repo Wellocution/freshkey
UV_PYTHON_INSTALL_DIR=/opt/freshkey/python uv venv --python 3.12 /opt/freshkey/venv
uv pip install --python /opt/freshkey/venv --require-hashes -r requirements-aws.txt
```

`UV_PYTHON_INSTALL_DIR` keeps a Python that uv downloads under `/opt/freshkey`: by default it lands in the installing user's home, which the runner's own user cannot read (and the EC2 unit's `ProtectHome=true` hides), so the window would not start. Pick the `requirements-<extra>.txt` for every extra your store, journal and providers need (`requirements-all.txt` when unsure; `postgres_ab` needs `postgres`); the recipes show `aws`.

The [container](container/) recipe installs from the repository's `uv.lock` instead.

## Your own plugins

Providers, pickup kinds or a store that only your organization uses belong in your own package, never in a fork of freshkey ([plugins/README.md](../docs/plugins/README.md)). That package depends on freshkey at an exact version with the extras your installation needs, registers its plugins as entry points, and is a good home for the installation folder too:

```toml
[project]
name = "acme-rotation"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["freshkey[aws]==<version>"]

[project.entry-points."freshkey.providers"]
acme_key = "acme_rotation.providers:ACME_KEY"
```

Run `uv lock` in it and commit the lock. The runner then installs your package and freshkey from that one hash-pinned lock, in place of a release's `requirements-<extra>.txt`:

```bash
cd /opt/freshkey/acme-rotation    # your package, with its uv.lock
UV_PYTHON_INSTALL_DIR=/opt/freshkey/python UV_PROJECT_ENVIRONMENT=/opt/freshkey/venv \
  uv sync --frozen --no-dev --python 3.12
/opt/freshkey/venv/bin/freshkey check --json
```

`freshkey check` fails on a registry entry whose `provider.module` or pickup `kind` no installed package registers. To upgrade freshkey, bump the pin and re-lock in your package, run your plugins' contract tests (`freshkey[test]`) against the new version, then install the new lock on the runner.

## The kill switch

`freshkey.yaml` names one switch. The window reads it before each unit and while it waits: only the text `false` lets it run, and an unreadable switch stops the window. When the window stops on a failure it sets the switch itself, so the runner's identity needs read and write on it. A person resumes by writing `false`.

```yaml
kill_switch:
  type: aws-ssm-parameter      # or s3-object, gcs-object, file, env, github-variable
  name: /freshkey/paused
  region: us-east-1
```

## The journal

Every runner appends to one shared journal and never rewrites it; appends are conditional writes, so two writers cannot lose a record. The identity needs read and write on that one object and nothing else in the bucket.

```yaml
journal:
  shared: s3://acme-freshkey-journal/journal.jsonl
  region: us-east-1
  state_dir: /var/lib/freshkey/state
```

## Sizing the timeout

`window.budget_minutes` in `freshkey.yaml` is how long a window may run before it stops starting new work. Give the scheduler a hard timeout a few minutes longer than that budget, and never let two windows of one installation overlap: each recipe shows how. freshkey also holds a lock in the state directory while `window --execute` or `window --retire --execute` runs. The retirement pass skips when it cannot take it; a window waits up to 45 minutes for it, so with the pass scheduled add 45 minutes to the window's timeout. The lock covers runs that share one state directory on one machine; on a scheduler that starts each run on a fresh machine, use its own no-overlap setting for both jobs.

## Least privilege

Beyond the switch and the journal, the identity needs exactly what the enrolled credentials need: read and write on their secret store locations, and each provider's mint, list and revoke calls. `freshkey <id>` prints a credential's plan, and each connector's record under `docs/connectors/` lists its minimum permissions. The runner can mint every credential it rotates, so it is as powerful as their union: give it its own account or project where you can, and enroll an admin credential only on purpose. Every credential the runner itself needs, per tool, including the tokens it reads from the store, is in [../docs/runner-credentials.md](../docs/runner-credentials.md).
