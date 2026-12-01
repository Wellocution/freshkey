# modal (consumer and deploy signal)

Tier: documented. Entry points: `freshkey.consumers` `modal-redeploy` and `modal-secret`; `freshkey.signals` `modal`. Extra: `freshkey[modal]` for `modal-secret` (the Modal SDK, pinned to `modal==1.6.2`), `freshkey[gcp]` for `modal-redeploy` (google-auth signs the GitHub App JWT). Code: `src/freshkey/consumers/modal.py`, `src/freshkey/consumers/modal_secret.py`, `src/freshkey/consumers/github.py`, `src/freshkey/cutover.py` (`Signals.modal_latest_deploy`, `modal_rows`).

Three connectors share one record. `modal-redeploy` dispatches a GitHub Actions workflow that redeploys Modal apps from a reviewed ref, waits for the run, then proves each app's newest deploy came from that run. When a source is in production and the caller requests draining, it also proves that no container started at or before the run's own deploy still runs: a later redeploy for another credential does not restart the drain, and a later deploy no post-propagation run made (a rollback, a hand deploy) moves it to the newest deploy. Dual-key stage pickup passes `drain=False`: verifiers accept the staged value, but signers do not use it until swap. A receipt re-check before a redeploy also passes `drain=False`, since draining containers do not make a redeploy necessary. It reads an app's histories two at a time. `modal-secret` merges the rotated values into a named Modal secret (and, when the target names one, a Modal Dict), then rolls the app over so new containers read them. The `modal` signal says a Modal app is cut over once its newest deploy is later than the store write. The one rule: the Modal CLI's JSON output must match the field set the code accepts, or every read fails with a schema mismatch.

## Settings

Installation config, read through `installation.consumer_settings("modal")` (the `consumers.modal` block) and `installation.consumer_settings("github")` (the `consumers.github` block, shared with the `github-workflow` signal):

```yaml
consumers:
  github:
    repository: acme/acme-deploys
    branch: main
    app_id: prod:/automation/github-app:GITHUB_APP_ID
    app_private_key: prod:/automation/github-app:GITHUB_APP_PRIVATE_KEY
    workflows: .github/workflows
  modal:
    credentials:
      - prod:/deploys/modal:MODAL_TOKEN_ID
      - prod:/deploys/modal:MODAL_TOKEN_SECRET
    run_marker: "[deploy:{environment}:{service}]"
    environments:
      production: {modal: prod, ref: main}
      staging: {modal: staging}
    service_environments:
      acme-worker-staging: staging
    workflows:
      deploy-acme.yml:
        concurrency: [environment]
        inputs:
          environment: "{environment}"
          service: "{service}"
        run_inputs: {request_id: "{request}", expected_sha: "{sha}"}
        duration: modal satellite
        merge: {service: everything, aliases: [auto], duration: modal satellite}
        services:
          acme-api: {production: acme-api, staging: acme-api-staging}
          acme-worker: {production: acme-worker, staging: acme-worker-staging}
deploy_signals:
  modal_environment: prod
```

Registry, a `pickups` item of kind `modal-redeploy`, of kind `modal-secret`, and a `signals` item of kind `modal`:

```yaml
pickups:
  - kind: modal-redeploy
    sources: [prod:/acme-api:API_KEY]
    ref: main
    environment: production
    service: acme-api
    apps: [acme-api]
    sha: 0123456789abcdef0123456789abcdef01234567
  - kind: modal-secret
    sources: [prod:/acme-worker:API_KEY]
    environment: prod
    secret: acme-worker-secrets
    app: acme-worker
    keys: {"prod:/acme-worker:API_KEY": API_KEY}
    dict: acme-worker-credentials
signals:
  - kind: modal
    app: prod/acme-api
```

| Key | Required | Meaning |
| --- | --- | --- |
| `consumers.modal.credentials` | yes | Two store locations: the Modal token id first, the token secret second. Each location's key name is set as an environment variable for every `modal` CLI call, so the keys must carry the names the Modal CLI reads. |
| `consumers.modal.run_marker` | `modal-redeploy` | A template with `{environment}` and `{service}`. A run counts for a service only when its `display_title` ends with this marker. |
| `consumers.modal.environments.<env>.modal` | `modal-redeploy` | The Modal environment a pickup `environment` deploys to. |
| `consumers.modal.environments.<env>.ref` | no | The one branch a pickup of that environment may dispatch. |
| `consumers.modal.service_environments` | `modal-redeploy` (may be `{}`) | A service whose Modal environment differs from its pickup environment's. |
| `consumers.modal.workflows.<file>.concurrency` | `modal-redeploy` | Input names that key the workflow's resource lane. `freshkey` checks the workflow file's concurrency group reads each of them. |
| `consumers.modal.workflows.<file>.inputs` | `modal-redeploy` (may be `{}`) | `workflow_dispatch` inputs, templates with `{environment}` and `{service}`. |
| `consumers.modal.workflows.<file>.run_inputs` | no | Per-run inputs, templates with `{request}` (a fresh random id) and `{sha}`. |
| `consumers.modal.workflows.<file>.duration` | no | The typical-duration class used to plan the window: a built-in row or a `window.pickup_minutes` key. |
| `consumers.modal.workflows.<file>.merge` | no | `service`, `aliases` and `duration`: a service name whose run deploys every service of the workflow in one run. |
| `consumers.modal.workflows.<file>.services.<service>.<env>` | `modal-redeploy` | The Modal app a service deploys in each pickup environment. |
| `consumers.github.repository` | `modal-redeploy` | `owner/name` of the repository holding the workflows. |
| `consumers.github.branch` | `modal-redeploy` | The deploy branch. Only a pickup whose `ref` is this branch may have a stale receipt replaced by a later successful run on it. |
| `consumers.github.app_id` | `modal-redeploy` | Store location of the GitHub App id, used as the JWT `iss`. |
| `consumers.github.app_private_key` | `modal-redeploy` | Store location of the GitHub App private key (PEM). |
| `consumers.github.workflows` | `modal-redeploy` | Directory of workflow files, relative to the config, read for the concurrency check. |
| `deploy_signals.modal_environment` | `modal` signal without `env/` | Default Modal environment for a signal `app` with no environment prefix. Read through `cutover.deploy_signal`. |
| pickup `ref`, `environment`, `service`, `apps` | `modal-redeploy` | Branch to dispatch, a key of `consumers.modal.environments`, a service of a workflow, and the exact app list that service deploys in that environment. |
| pickup `sha` | no | A full 40-character commit SHA the ref must resolve to. |
| pickup `environment`, `secret`, `app`, `keys` | `modal-secret` | Modal environment name (used as is, not mapped), secret name, app name, and a map from every source to a distinct environment variable name. |
| pickup `dict` | no | A Modal Dict whose entry `credentials` receives the same keys, merged into what it holds; pickups naming one Dict never run at once. |
| signal `app` | `modal` signal | `app` or `environment/app`. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET https://api.github.com/repos/{repository}/installation` (App JWT) | `id` | Returns the App's installation on the repository; needs the App JWT. | [8] |
| `POST https://api.github.com/app/installations/{id}/access_tokens` body `{repositories: [name], permissions: {actions: write, contents: read}}` | `token` | Returns (201) a token limited to the named repositories and permissions. Tokens expire after one hour; the code refreshes after 3000 s. | [8] |
| `GET /repos/{repository}/commits/{ref}` | `sha` | Resolves a branch, tag or SHA to its commit; `sha` is a required response field. | [8] |
| `POST /repos/{repository}/actions/workflows/{file}/dispatches` body `{ref, inputs, return_run_details: true}` | `workflow_run_id` | With `return_run_details: true` the answer is 200 with `workflow_run_id`, `run_url` and `html_url` (without it, 204). Not retried: GitHub documents no idempotency for a dispatch, so a failed one may have applied. | [8], [9] |
| `GET /repos/{repository}/actions/runs/{run_id}` | `head_sha`, `head_branch`, `event`, `status`, `conclusion`, `display_title`, `updated_at` | `status` reaches `completed`; `conclusion` is one of `success`, `failure`, `neutral`, `cancelled`, `skipped`, `timed_out`, `action_required`, and only `success` counts. `event` is `workflow_dispatch` (or `push` when a later run stands in); the schema types it as a string without listing values. Polled every 10 s for up to 3600 s. A 404 for up to 120 s after dispatch (retried every 5 s) is not documented. [Unverified] | [8] |
| `GET /repos/{repository}/actions/workflows/{file}/runs?branch={ref}&status=success&per_page=100&page={n}` | `workflow_runs[].id`, `run_started_at`, `head_branch`, `head_sha`, `event`, `status`, `conclusion`, `display_title`, `updated_at` | `per_page` is at most 100; `status=success` filters by conclusion. With `branch` or `status` set, GitHub returns at most 1,000 runs per search. GitHub paginates with the `Link` header; treating a short page as the last is not documented. [Unverified] Read only to find a newer run that redeployed a stale app. | [8], [11] |
| `modal app history {app} --env {env} --json` | `version`, `time_deployed`, `commit` | Keys `version`, `time_deployed`, `client`, `deployed_by`, `commit`, plus `tag` only when some row has one; the CLI derives keys from its table columns. `version` is `v<n>`. `time_deployed` is a local-offset ISO time in whole seconds, or null. `commit` is the 7-character short hash, `*` appended for a dirty tree, or null. Any other key, or a null `version` or `time_deployed`, fails the read as a schema mismatch; a null `commit` matches no run. The public reference documents only the `--json` flag. Retried on transient stderr (429, 5xx, gRPC `UNAVAILABLE` and similar); Modal documents no CLI error format. [Unverified] | [1], [7] |
| `modal container list --env {env} --json` | `app_name`, `start_time` | Keys `container_id`, `app_id`, `app_name`, `start_time`; a null `app_name` or `start_time` fails the read as a schema mismatch. A container not yet started shows `start_time` as the string `Pending`, so the list is re-read up to 4 times, 20 s apart. `app_name` comes from the container's app description, assumed equal to the deployed app's name. [Unverified] | [2], [7] |
| `modal app rollover {app} --env {env} --strategy rolling` | exit status | Adds a deployment-history entry; `rolling` gracefully replaces running containers. That new containers read the named secret at start is not documented (observed, not documented). [Unverified] Not retried; 1800 s timeout. | [1] |
| SDK `modal.Client.from_credentials(token_id, token_secret)` | none | Returns an authenticated client for the token id and secret. | [5] |
| SDK `modal.Secret.from_name(secret, environment_name=env).hydrate(client).update(mapping)` | none | Merges the given keys into the named secret; other keys stay; every value must be a string. | [3], [7] |
| SDK `modal.Dict.from_name(dict, environment_name=env)` `.put("credentials", mapping)` and `.get("credentials")` | the stored mapping | `put` overwrites the entry `credentials` unless `skip_if_exists` is set, so the code reads the mapping, merges the pickup's keys and writes it back in one `put`; `get` returns its default when the entry is absent. | [4], [7] |

The `modal` signal makes one call, `modal app history {app} --env {env} --json`, and reads the latest `time_deployed`. In runner mode it runs with the `consumers.modal.credentials` values in its environment; otherwise it uses the operator's own Modal CLI login.

## Minimum permissions

```text
Store identity: read on the two consumers.modal.credentials locations and the two
consumers.github App locations.

Modal token: a service user's token. With RBAC, a service user starts with no
environment access and gets a Viewer or Contributor role per environment [6]; grant
one in each named environment. Which role each call needs is not documented
[Unverified]. The calls:
  - read app history and list containers in each named environment
  - roll over the named apps (modal-secret)
  - update the named secrets and read and write the named Dicts (modal-secret)

GitHub App installed on the one repository, with repository permissions [10]:
  Actions: Read and write   (dispatch and read runs)
  Contents: Read-only       (resolve the ref)
  Metadata: Read-only
The code requests exactly {actions: write, contents: read} for its token.

Host: the `modal` CLI (and `gh` for the operator-mode reads) on PATH.
```

## Known limits

- The run search that replaces a stale receipt runs only when the pickup's `ref` is `consumers.github.branch`. With any other `ref` a stale app fails verification instead of being matched to a later run.
- The Modal JSON schema check is exact. A Modal CLI version that adds a field to `app history` or `container list`, or a row with a null required field, breaks every read until the code changes.
- With `branch` or `status` set, GitHub lists at most 1,000 runs per search [11], so the stale-receipt run search sees only those.
- `consumers.modal.credentials` must list exactly two locations, token id first. `modal-secret` unpacks them in that order.
- `modal-redeploy` maps its `environment` through `consumers.modal.environments`; `modal-secret` uses its `environment` as the Modal environment name directly.
- `duration` and `merge.duration` must name a row of `src/freshkey/step_time.py`'s table or of `window.pickup_minutes`; an unknown name fails window planning with that message. Leave them out and the window plans 10 minutes.
- `modal-redeploy` checks old-container draining only when a source is in the production environment (`prod_environment`, default `prod`) and the caller requests it. Dual-key stage pickup and the receipt re-check skip draining; credential-removal checks still require it.
- A container whose start second equals the deploy second counts as old: second-granularity stamps cannot prove it started after.
- A dispatched run is waited on for at most one hour. The GitHub reads have a 30 s timeout and up to four attempts on 5xx, 429 and connection failures; the dispatch and the token POST are never retried.
- No retries on the Modal SDK calls. A failure reports the error type only.

## Sources

1. Modal, [modal app](https://modal.com/docs/reference/cli/app) (`history` options, `rollover` as a new history entry, rolling and recreate), read 2026-11-13.
2. Modal, [modal container](https://modal.com/docs/reference/cli/container) (`list`, `--env`, `--json`), read 2026-11-13.
3. Modal, [modal.Secret](https://modal.com/docs/reference/modal.Secret) (`from_name`, `hydrate`, `update` merge), read 2026-11-13.
4. Modal, [modal.Dict](https://modal.com/docs/reference/modal.Dict) (`from_name`, `put`, `get`), read 2026-11-13.
5. Modal, [modal.Client](https://modal.com/docs/reference/modal.Client) (`from_credentials`), read 2026-11-13.
6. Modal, [Role-Based Access Control](https://modal.com/docs/guide/rbac) and [Service Users](https://modal.com/docs/guide/service-users) (environment roles, service-user defaults), read 2026-11-13.
7. Modal, [modal 1.6.2](https://pypi.org/project/modal/1.6.2/) released source (`modal/cli/app.py` `history` and `rollover`, `modal/cli/container.py` `list_`, `modal/cli/utils.py` `display_table`, `modal/_utils/time_utils.py`, `modal/secret.py` `update`, `modal/dict.py` `put`), read 2026-11-13.
8. GitHub, [REST API description at the pinned commit](https://github.com/github/rest-api-description/blob/bd6df26d2a0104874fe5025a25ebcde356413364/descriptions/api.github.com/api.github.com.json) (installation, access token, get commit, dispatch, get and list runs; `workflow-run` and `check-run` schemas), read 2026-11-13.
9. GitHub, [Workflow dispatch API now returns run IDs](https://github.blog/changelog/2026-02-19-workflow-dispatch-api-now-returns-run-ids) (`return_run_details`, 200 vs 204), read 2026-11-13.
10. GitHub, [Permissions required for GitHub Apps](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps?apiVersion=2022-11-28) (Actions write for dispatch, Actions read for runs, Contents read for commits), read 2026-11-13.
11. GitHub, [Workflow runs](https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28) (list filters, 1,000-result cap, no stated order), read 2026-11-13.
