# Credentials freshkey itself needs

Before freshkey can rotate anything, the installation needs credentials of its own: an identity to sign in to the store, the journal and the kill switch, a token for each vendor it mints keys with, and a token for each pickup, deploy signal, usage source and alert channel you configure. This page lists them per tool, so you can collect them in one pass. Each row links to the connector record that holds the exact policy and the vendor documentation behind it.

## Three kinds

| Kind | Examples | Where it lives | How it is rotated |
| --- | --- | --- | --- |
| **The runner's identity** | An AWS role, a GCP service account, a Kubernetes service account, an Infisical machine identity that trusts one of those | Given by the host the runner runs on (instance profile, workload identity, GitHub OIDC). Nothing is stored. | Nothing to rotate: the host issues short-lived credentials. |
| **Tokens in the store** | A vendor management token, the Heroku or Render token for deploy signals, a GitHub App key, a Slack bot token | A store location named in `freshkey.yaml` or in a provider's `management_token`. The runner reads it at run time. | A registry entry for each, usually `mechanism: manual` with a `cadence`, so `freshkey due` reminds a person. |
| **Bootstrap secrets** | A Vault AppRole secret id, the Postgres journal password, a kubeconfig token | Outside the store, because they unlock the store or the journal: the host's environment or a file beside the config. | By the host's own mechanism. freshkey does not read them from a store. |

Prefer the first kind wherever the tool allows it. Every stored token is one more secret to rotate, and every bootstrap secret is one freshkey cannot rotate.

## Rules

- **Give the runner its own identity**, bound to the scheduler, never a long-lived key ([threat-model.md](threat-model.md#the-runners-identity)). The operator who runs the first rotations by hand uses their own login.
- **One token per job.** A deploy signal only reads, so give it a read-only token, separate from any token that can change the app. A management token may create, list and delete keys and nothing else, if the vendor allows that scope. A leaked signal token can then only read.
- **Register every stored token.** Each one goes in the registry like any other credential. An expired one stops its pickups and revokes until a person replaces it, so give it a `cadence` shorter than its lifetime and let `freshkey due` remind you.
- **Keep them out of the window.** The runner's own credentials and the vendor management tokens stay out of the window until a person decides otherwise on purpose: the runner can mint everything it rotates ([agent-setup.md](agent-setup.md#10-growing)).
- **Grant store read on each location.** The runner's store policy must include read on every location this page names, as well as the locations of the credentials it rotates.

## Per tool

"Identity" means the runner's own identity holds the grant. "Store: `key`" means a token in the store, at the location that `freshkey.yaml` key names. "Host: `NAME`" means a bootstrap secret the host provides.

### Stores

| Tool | What the runner holds | Minimum scope | Where |
| --- | --- | --- | --- |
| [Infisical](connectors/infisical.md#minimum-permissions) | A machine identity that signs in with the runner's AWS role or GCP service account | Per environment and folder it rotates: secrets read and edit, folders read, syncs read and trigger, imports read. Project-wide read to render the reach map on the host. | Identity: `INFISICAL_ROTATOR_IDENTITY_ID` names it ([deploy/README.md](../deploy/README.md#what-every-runner-sets)) |
| [AWS Secrets Manager](connectors/aws-secrets-manager.md#minimum-permissions) | The runner's AWS role | Get, put, describe and list versions on the secrets under the prefix; KMS only for a customer managed key | Identity |
| [GCP Secret Manager](connectors/gcp-secret-manager.md#minimum-permissions) | The runner's service account | Access, add versions, view, on each secret or the project | Identity |
| [Vault KV v2](connectors/vault-kv2.md#minimum-permissions) | A Vault token or AppRole | Read and update on the data path, read on the metadata path | Host: `auth.token_env`, or `auth.role_id_env` and `auth.secret_id_env` |
| [Kubernetes Secrets](connectors/kubernetes.md#minimum-permissions) | A service account, or a kubeconfig user | `get` and `update` on the named Secrets | Identity (the pod's service account), or host: the `kubeconfig` file |

### Journal and kill switch

| Tool | What the runner holds | Minimum scope | Where |
| --- | --- | --- | --- |
| [S3 journal](connectors/s3-journal.md#minimum-permissions) | The runner's AWS role | Get and put on the journal object and its segments, list on the bucket | Identity |
| [GCS journal](connectors/gs-journal.md#minimum-permissions) | The runner's service account | `roles/storage.objectUser` on the bucket | Identity |
| [Postgres journal](connectors/postgres-journal.md#minimum-permissions) | A database role | `SELECT, INSERT` on the journal table | Host: libpq's `PGPASSWORD` or `PGPASSFILE`, never in `ROTATION_JOURNAL` |
| [SSM parameter switch](connectors/aws-ssm-parameter.md#minimum-permissions) | The runner's AWS role | Get and put on the one parameter | Identity |
| [S3 object switch](connectors/s3-object.md#minimum-permissions) | The runner's AWS role | Get and put on the one object | Identity |
| [GCS object switch](connectors/gcs-object.md#minimum-permissions) | The runner's service account | `roles/storage.objectUser` on the bucket | Identity |
| [GitHub variable switch](connectors/github-variable.md#minimum-permissions) | A fine-grained token or GitHub App installation token | Variables: read and write, on the one repository | Host: `token_env` |

### Providers

| Tool | What the runner holds | Minimum scope | Where |
| --- | --- | --- | --- |
| [`aws_iam_access_key`](quickstart/aws-secrets-manager.md#permissions) | The runner's AWS role | List, create, update and delete access keys, and read their last use, on the named IAM users | Identity |
| [`gcp_sa_key`](quickstart/gcp-secret-manager.md#permissions) | The runner's service account | List, create, disable and delete keys on the named service accounts; `roles/monitoring.viewer` on their project for usage | Identity. A runner in another cloud needs a GCP identity too, through workload identity federation ([agent-setup.md](agent-setup.md#limits-to-plan-around)) |
| [`http_token`](providers.md#http_token) | A vendor management token | Create, list and delete keys, nothing else where the vendor allows it | Store: the provider's `management_token` |
| [`cloudflare_api_token`](providers.md#cloudflare_api_token) | A Cloudflare API token for the account | Account API Tokens Write | Store: the provider's `admin` location |
| [`postgres_ab`](providers.md#postgres_ab) | An admin connection URI, or a Crunchy Bridge API key that yields one | Read `pg_roles` and `pg_stat_activity`, and `ALTER ROLE ... PASSWORD` on the two login roles | Store: the provider's `admin` location, or `providers.postgres_ab.bridge_api_key` |

### Pickups and deploy signals

| Tool | What the runner holds | Minimum scope | Where |
| --- | --- | --- | --- |
| [Heroku](connectors/heroku.md#minimum-permissions) | An OAuth authorization | `read`, which never reads config vars. The sync that delivers the new value runs in the store. | Store: `deploy_signals.heroku_token` |
| [Render](connectors/render.md#minimum-permissions) | An API key for the workspace | Services read, deploys read and run (scoped keys are early access) | Store: `deploy_signals.render_token` |
| [Cloud Run](connectors/cloud-run.md#minimum-permissions) | The runner's service account | Developer on each service, act as its runtime service account, read its bound secrets, project viewer for monitoring and logs | Identity |
| [Kubernetes rollout](connectors/kubernetes-rollout.md#minimum-permissions) | A service account | `get` and `patch` on the named Deployments, `list` on pods | Identity |
| [Modal](connectors/modal.md#minimum-permissions) | A service user's token, and a GitHub App for `modal-redeploy` | A Viewer or Contributor role in each named environment; the App with Actions read and write, Contents read | Store: `consumers.modal.credentials` (two locations), `consumers.github.app_id`, `consumers.github.app_private_key` |
| [GitHub workflow](connectors/github-workflow.md#minimum-permissions) | A GitHub App on the one repository | Actions read and write, Contents read, Metadata read | Store: `consumers.github.app_id`, `consumers.github.app_private_key` |
| [GitHub Actions secret](connectors/github-actions-secret.md#minimum-permissions) | A fine-grained token or App installation token | Secrets read and write (Environments read and write for environment secrets). The workflow's own `GITHUB_TOKEN` cannot do it. | Store: the pickup's `token` |
| [Hyperdrive origin](connectors/hyperdrive-origin.md#minimum-permissions) | A Cloudflare API token for the one account | Hyperdrive Edit | Store: the pickup's `token` |
| [Host drain](connectors/host-drain.md#minimum-permissions) | The runner's AWS role | `ssm:SendCommand` with the one drain document on the named instances, and reading the result | Identity |
| [Webhook](connectors/webhook-consumer.md#minimum-permissions) | Optional bearer token | Whatever your service requires | Store: the pickup's `token` |

One GitHub App can serve Modal and the GitHub workflow signal: both read the same `consumers.github` locations and request the same permissions.

### Usage sources

| Tool | What the runner holds | Minimum scope | Where |
| --- | --- | --- | --- |
| [Better Stack](connectors/betterstack.md#minimum-permissions) | A ClickHouse connection | Read-only, for the one team that owns the log source | Store: `username`, `password` |
| [CloudWatch Logs](connectors/cloudwatch-logs.md#minimum-permissions) | The runner's AWS role | Start a query on the named log groups, get results and stop | Identity |
| [Loki](connectors/loki.md#minimum-permissions) | A tenant id, and for Grafana Cloud an access policy token | `logs:read` | Store: `username`, `password` |

### Alerts

| Tool | What the runner holds | Minimum scope | Where |
| --- | --- | --- | --- |
| [Slack bot](connectors/slack-bot.md#minimum-permissions) | A bot token, the app added to the channel | `chat:write` | Store: `token` |
| [Slack webhook](connectors/slack-webhook.md#minimum-permissions) | An incoming webhook URL for the one channel | The URL itself is the secret | Store: `webhook` |
| [Webhook sink](connectors/webhook-sink.md#minimum-permissions) | A URL, with any token inside it | Whatever the receiver requires | Store: `url` |
| [OpenTelemetry](connectors/otel.md#minimum-permissions) | Nothing in freshkey | The exporter's own configuration | Host |

## Collecting them

`freshkey grants` prints the runner's grants for the window entries, and the grants document in [agent-setup.md](agent-setup.md#7-ask-2-grants) asks a person for everything on this page at once. After a person applies it, `freshkey doctor --json` checks the identity's grants. It does not check what a stored token may do: the first rotation or the first pickup is that test.
