# github-actions-secret (consumer)

Tier: documented. Entry point: `freshkey.consumers` `github-actions-secret`. Extra: `freshkey[github]` (PyNaCl). Code: `src/freshkey/consumers/github_actions_secret.py`.

A GitHub Actions repository or environment secret as a consumer. The pickup writes the one source value through GitHub's sealed-box API. The secret has cut over while its `updated_at` is still the one the pickup produced. GitHub never returns a secret's value, so a later write by anyone else leaves the receipt unproven and the next pickup writes again.

## Settings

Registry, a consumer item with a pickup:

```yaml
consumers:
  - kind: plain
    name: acme-api deploy workflow
    pickup: next-run
    pickups:
      - kind: github-actions-secret
        sources: [prod:/ci:DEPLOY_TOKEN]
        repository: acme/acme-api
        name: DEPLOY_TOKEN
        environment: production
        token: prod:/freshkey/github:SECRETS_WRITE_TOKEN
```

| Field | Required | Meaning |
| --- | --- | --- |
| `sources` | yes | Exactly one location. |
| `repository` | yes | `owner/name`. |
| `name` | yes | The secret's name: letters, digits and `_`, not starting with a digit, and not starting with `GITHUB_` in any case. |
| `environment` | no | An Actions environment; without it the secret is a repository secret. |
| `token` | yes | The store location of a token that may write the repository's (or environment's) Actions secrets. |

## API calls

Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`. That version is supported until March 10, 2028 (VER).

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET repos/{o}/{r}/actions/secrets/public-key`, or `GET repos/{o}/{r}/environments/{env}/secrets/public-key` (env URL-encoded) | `key`, `key_id` | | GS |
| Encrypt | | PyNaCl `SealedBox` over the base64 public key, base64 of the ciphertext. | GE |
| `PUT .../secrets/{name}` with `{"encrypted_value", "key_id"}` | status | 201 when created, 204 when updated. | GS |
| `GET .../secrets/{name}` | `updated_at` | The value is never returned; `updated_at` is the receipt. | GS |

GitHub stores secret names in uppercase and reserves the `GITHUB_` prefix (SREF). The name check is case-insensitive, so `github_token` is refused when the registry is checked rather than by GitHub after the value is sealed.

## Minimum permissions

- Repository secrets: a fine-grained token or GitHub App installation token with "Secrets: read and write" on the repository.
- Environment secrets: "Environments: read and write" (GitHub puts the environment endpoints there, not under Secrets).
- A classic token needs `repo`.
- The workflow's own `GITHUB_TOKEN` has no `secrets` permission and cannot be used (FG).

## Known limits

- `updated_at` has whole-second granularity [Unverified: GS does not state it], so two writes inside one second share a receipt.
- No retry on rate limits (403 or 429 with `retry-after`, RL).
- No official emulator exists.

## Sources

Read on 2026-11-12.

- GS: https://docs.github.com/en/rest/actions/secrets?apiVersion=2022-11-28
- GE: https://docs.github.com/en/rest/guides/encrypting-secrets-for-the-rest-api?apiVersion=2022-11-28
- FG: https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens?apiVersion=2022-11-28
- SREF: https://docs.github.com/en/actions/reference/security/secrets
- RL: https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api?apiVersion=2022-11-28
- VER: https://docs.github.com/en/rest/about-the-rest-api/api-versions?apiVersion=2022-11-28
- OAS: https://github.com/github/rest-api-description

Machine-readable API: `descriptions/api.github.com/api.github.com.2022-11-28.json` in OAS.
