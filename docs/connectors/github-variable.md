# github-variable (kill switch)

Tier: documented. Entry point: `freshkey.kill_switches` `github-variable`. Extra: none. Code: `src/freshkey/kill_switches.py` (`GitHubVariableKillSwitch`).

A kill switch held in a GitHub Actions repository variable. Only the text `false` (any case, surrounding whitespace ignored) lets a window run. Any other text, a missing variable or a failed read stops it.

## Settings

```yaml
kill_switch:
  type: github-variable
  repository: acme/ops
  variable: FRESHKEY_PAUSED
  token_env: FRESHKEY_GITHUB_TOKEN
```

| Key | Required | Meaning |
| --- | --- | --- |
| `repository` | yes | `owner/name`. |
| `variable` | yes | The variable's name. |
| `token_env` | yes | The environment variable holding a token that may read and write the repository's Actions variables. |

Create the variable holding `false` before the first window.

## API calls

Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET repos/{owner}/{repo}/actions/variables/{name}` | `value` | | GV |
| `PATCH repos/{owner}/{repo}/actions/variables/{name}` with `{"name", "value": "true"}` | status | 204 on success. | GV |

## Minimum permissions

A fine-grained token or GitHub App installation token with the repository permission "Variables: read and write". A classic token needs `repo`. The workflow's own `GITHUB_TOKEN` has no `variables` permission and cannot be used (FG).

## Known limits

- freshkey writes `true` to pause and never clears the switch. A person sets `false` to resume.
- No retry on rate limits.
- No official emulator exists.

## Sources

Read on 2026-11-12.

- GV: https://docs.github.com/en/rest/actions/variables?apiVersion=2022-11-28
- FG: https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens?apiVersion=2022-11-28
