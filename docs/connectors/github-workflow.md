# github-workflow (deploy signal)

Tier: documented. Entry point: `freshkey.signals` `github-workflow`. Extra: `freshkey[gcp]` in runner mode (google-auth signs the GitHub App JWT). Code: `src/freshkey/consumers/github.py`, `src/freshkey/cutover.py` (`Signals.workflow_success_starts`).

Says a GitHub Actions workflow has cut over once a run of it, started after the store write, completed successfully. Use it for a consumer that a workflow deploys or that reads the secret on each run. In runner mode it authenticates as a GitHub App with a repository-scoped installation token; otherwise it uses the operator's own `gh` CLI login. The one rule: only runs on the branch `consumers.github.branch` count.

## Settings

Installation config, read through `installation.consumer_settings("github")` (the `consumers.github` block):

```yaml
consumers:
  github:
    repository: acme/acme-app
    branch: main
    app_id: prod:/automation/github-app:GITHUB_APP_ID
    app_private_key: prod:/automation/github-app:GITHUB_APP_PRIVATE_KEY
```

Registry, a `signals` item (or a consumer item of kind `github-workflow`, which signals itself):

```yaml
signals:
  - kind: github-workflow
    workflow: deploy-acme-api.yml
```

| Key | Required | Meaning |
| --- | --- | --- |
| `consumers.github.repository` | yes | `owner/name` of the repository. |
| `consumers.github.branch` | yes | The branch deploy workflows run on; only its runs count. |
| `consumers.github.app_id` | runner mode | Store location of the GitHub App id, used as the JWT `iss`. |
| `consumers.github.app_private_key` | runner mode | Store location of the App's private key (PEM). |
| signal `workflow` | yes | The workflow file name; must end in `.yml` or `.yaml`. |

## API calls

Runner mode:

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET https://api.github.com/repos/{repository}/installation` with an RS256 App JWT (`iat` now minus 60 s, `exp` now plus 540 s) | `id` | Returns the App's installation on the repository; the JWT is RS256 with `iat` 60 s back and `exp` within 10 minutes, as GitHub asks. | [1], [2] |
| `POST https://api.github.com/app/installations/{id}/access_tokens` body `{repositories: [name], permissions: {actions: write, contents: read}}` | `token` | Returns (201) a token limited to that repository and those permissions. Tokens expire after one hour; the code reuses one for 3000 s. Not retried. | [1] |
| `GET /repos/{repository}/actions/workflows/{workflow}/runs?branch={branch}&per_page=20` | `workflow_runs[].created_at`, `head_branch`, `status`, `conclusion` | A run that counts has `status` `completed` and `conclusion` `success`. That the 20 returned are the newest is not documented; neither the endpoint nor `gh` states an order. [Unverified] | [1], [4], [5] |

Every request sends `Accept: application/vnd.github+json` and `X-GitHub-Api-Version: 2022-11-28`, has a 30 s timeout, and a GET is retried up to four times on 5xx, 429 and connection failures. A 404 raises a not-found error.

Operator mode:

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `gh run list --repo {repository} --workflow {workflow} --branch {branch} --limit 20 --json createdAt,status,conclusion,headBranch` | `createdAt`, `status`, `conclusion`, `headBranch` | `gh` reads the same workflow-runs endpoint and fills these from the API's `created_at`, `status`, `conclusion`, `head_branch`. 120 s timeout; retried on transient stderr. | [5], [6] |

## Minimum permissions

```text
GitHub App installed on the one repository, with repository permissions [3]:
  Actions: Read and write
  Contents: Read-only
  Metadata: Read-only
The signal only reads runs, but the token request always asks for
{actions: write, contents: read}, so the App must hold both.
Store identity (runner mode): read on the two consumers.github App locations.
Operator mode: a `gh` login that can read the repository's Actions runs.
```

## Known limits

- Only the newest 20 runs are read. A successful run after the write that is older than 20 newer runs is missed.
- A run's creation time (`created_at`) is used as its start. GitHub documents that `run_started_at` resets on a re-run [1] but not that `created_at` stays, so a re-run of an old run is assumed to keep its old creation time and not count. [Unverified]
- The module docstring says it never uses an ambient `gh` login; that holds only in runner mode.

## Sources

1. GitHub, [REST API description at the pinned commit](https://github.com/github/rest-api-description/blob/bd6df26d2a0104874fe5025a25ebcde356413364/descriptions/api.github.com/api.github.com.json) (installation, access token, list runs; `workflow-run` and `check-run` schemas), read 2026-11-13.
2. GitHub, [Generating a JSON Web Token (JWT) for a GitHub App](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-json-web-token-jwt-for-a-github-app) (`iat`, `exp`, `iss`, RS256), read 2026-11-13.
3. GitHub, [Permissions required for GitHub Apps](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps?apiVersion=2022-11-28) (Actions read for runs), read 2026-11-13.
4. GitHub, [Workflow runs](https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28) (filters, no stated order), read 2026-11-13.
5. GitHub CLI, [gh run list](https://cli.github.com/manual/gh_run_list) (flags, default limit, JSON fields), read 2026-11-13.
6. GitHub CLI, [pkg/cmd/run/shared/shared.go](https://github.com/cli/cli/blob/trunk/pkg/cmd/run/shared/shared.go) (the `Run` fields behind the JSON export; the request it sends), read 2026-11-13.
