# infisical (store)

Tier: verified (freshkey runs in production on Infisical). Entry point: `freshkey.stores` `infisical`. Extra: none; the `infisical` CLI must be on PATH for sign-in. Code: `src/freshkey/stores/infisical.py`.

Infisical over its HTTP API. The location `env:/a/b:KEY` is the secret `KEY` in folder `/a/b` of the environment slug `env`. This is the only store with all three capabilities: versions, references (`${env.path.KEY}` values) and topology (Secret Syncs, imports and the reference tree), so freshkey can see where a written value fans out.

## Settings

```yaml
secret_store:
  type: infisical
  host: https://infisical.acme.example
  project: 00000000-0000-0000-0000-000000000000
  pacing: acme-pacing
```

| Key | Required | Meaning |
| --- | --- | --- |
| `host` | yes | The Infisical base URL: `https://`, or plain `http://` only to a loopback address. |
| `project` | yes | The project id. |
| `pacing` | no | The name of a `freshkey.pacing` entry point (`acme-pacing = "acme_pacing:request_slot"` in your package's `[project.entry-points."freshkey.pacing"]`): a `request_slot(runner)` context manager that spaces operator requests across processes and yields a `cooldown(retry_after, fallback_s)` for a 429. |

The installation's `environments` must be the project's environment slugs. One Infisical store per installation.

Sign-in:

- Operator mode: the token from `infisical user get token --plain --silent` (run `infisical login` first; with an expired session the CLI starts a login, which fails without a terminal) [1].
- Runner mode (`FRESHKEY_HEADLESS=1`): `infisical login --method=<method> --machine-identity-id=$INFISICAL_ROTATOR_IDENTITY_ID --plain --silent` [1], with the method from `INFISICAL_ROTATOR_LOGIN_METHOD`, and `--domain=<host>` from the store's `host`, so a self-hosted or EU Cloud instance is signed in to, not US Cloud:
  - `aws-iam` (the default): signed by the host's AWS role. The identity's AWS Auth lists that role in Allowed Principal ARNs (`arn:aws:iam::<account>:role/<role name>`), with the default STS endpoint unless you use a regional one [21]. Long-term `AWS_*` key variables are removed first, while temporary role credentials with a session token (an assumed role, as GitHub Actions OIDC provides) stay.
  - `gcp-id-token`: the CLI fetches an ID token for the host's service account from the GCP metadata server, so it needs no key file. Infisical documents it for Compute Engine, GKE with Workload Identity and Cloud Run, among others [20]; freshkey has run it on Compute Engine only. The identity's GCP auth must be type `gce` and list that service account.

  These are the two methods supported so far; any other value is refused before the CLI runs.

  Adding a method is a small change. A method where the CLI proves the host's own identity from the machine identity id alone (`kubernetes`, `azure`) is one more entry in `ROTATOR_LOGIN_METHODS` in `src/freshkey/stores/infisical.py`, plus one proof run: an untrusted identity refused, a trusted one signed in. Ask for one in an issue. A method that would put a secret or a JWT on the command line (`universal-auth`, `oidc-auth`), or that needs a key file (`gcp-iam`), needs a different design that keeps the secret out of process arguments, so it is not a one-line addition.

## API calls

All requests send `Authorization: Bearer <token>`. Calls the API reference omits are checked against Infisical's source at commit `d46cf54`.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET /api/v3/secrets/raw/{KEY}` (with `version` for one version) | `secret.id`, `secret.version`, `secret.secretValue` | `version` reads one version by number; values come back unexpanded with `expandSecretReferences=false` (the v3 default). Machine identity tokens are accepted. Deprecated in favor of `GET /api/v4/secrets/{KEY}`, which takes the same `version`. | [2], [18] |
| `GET /api/v4/secrets/{KEY}` with `viewSecretValue=false` | `secret.version`, `secret.updatedAt` | Metadata without the value. | [3] |
| `GET /api/v1/secret/{id}/secret-versions` | `secretVersions[].id`, `version`, `secretValue` | Undocumented route. Infisical's source returns versions newest first (`createdAt` descending) with `limit` up to 1000, accepts only user and OAuth tokens, and checks `commits` `read`. The call reads the newest 100. | [16], [19] |
| `GET /api/v3/secrets/raw` (a folder) | `secrets[]`, `imports[]` | Describes a folder's keys, versions and imports (`include_imports`, `viewSecretValue`). A listing (values included) is kept as the folder's description, and the import scan reuses any read kept since the client's last write, so a live render reads each folder once. Deprecated in favor of `GET /api/v4/secrets`. | [4] |
| `PATCH /api/v3/secrets/batch/raw` | | One request per environment updates several keys; each item may name its own `secretPath`, and with the default `mode` `failOnNotFound` a missing key fails the request [5]. Infisical's source applies the batch in one database transaction; the docs are silent [19]. Deprecated in favor of `PATCH /api/v4/secrets/batch`. | [5], [19] |
| `POST /api/v4/secrets/{KEY}` | | Create only: Infisical's source answers 400 when the key already exists (the docs do not say). | [6], [19] |
| `GET /api/v3/secrets/raw` with `secretPath=/`, `recursive=true`, `expandSecretReferences=false` | `secrets[].secretPath`, `secretKey`, `secretValue` | One environment's every value, unexpanded: `reference_dependents` keeps only who references whom and drops each value. Needs value read across the environment. Infisical's reverse reference tree (`GET /api/v4/secrets/{KEY}/reference-dependency-tree`, undocumented) would answer without values but accepts only user and OAuth tokens, so a machine identity cannot call it. | [4], [17] |
| `GET /api/v1/folders`, `POST /api/v2/folders` | `folders[].relativePath` | Recursive folder listing (`recursive`); folder create. The v1 list is legacy; `GET /api/v2/folders` exists. | [7], [8] |
| `GET /api/v1/secret-syncs` | `secretSyncs[]` (`environment.slug`, `folder.path`, `includeAllSubFolders`, `syncStatus`, `lastSyncedAt`, `destination`, `destinationConfig`, `syncOptions.autoRedeployServices`, `isAutoSyncEnabled`) | The topology: where a written folder is copied. A sync with `includeAllSubFolders` also copies every folder beneath its path [9], [12]; `syncs()` reports it as `subfolders`, and `cutover.Reach.sync_folders` then counts every folder under the sync's path from the recursive folder list. `syncOptions.autoRedeployServices` exists on Render syncs only [10]. | [9], [10], [12] |
| `POST /api/v1/secret-syncs/heroku/{id}/sync-secrets` | | Triggers a Heroku sync. Requiring auto-sync off is freshkey's own guard. | [11] |

Infisical Cloud limits requests per client IP per minute: 600 overall, plus per-plan Read, Write and Secret categories. A self-hosted instance enforces none [13]. A 429's `message` names the seconds to wait [13], [14]. The docs do not mention `Retry-After`, which the code reads first before waiting 2^attempt seconds; it retries 5 times in runner mode and twice for an operator. [Unverified] that the header is sent.

## Minimum permissions

The runner's machine identity needs, per environment and folder it rotates [15]:

- `secrets`: `describeSecret` and `readValue` (the legacy `read` grants both), `edit`, and `create` for a new key.
- `secret-folders`: `read`, and `create` for a new folder.
- `secret-syncs`: `read`, and `sync-secrets` to trigger a Heroku sync.
- `secret-imports`: `read`, for the imports a folder description lists. [Unverified] whether `include_imports` enforces it.

In runner mode, rendering the reach map on the host, which happens when its file is missing or stale, needs `secrets` `describeSecret` and `readValue`, `secret-folders` `read` and `secret-imports` `read` on every environment and folder of the project, since references and imports can point anywhere. Without them the render fails and the cutover checks stop with `reach map stale`.

Listing a secret's versions, which only an operator does, needs `commits` `read` [19]. Writing a new value through a Secret Sync also needs the sync to be able to deploy.

## Known limits

- Headless sign-in supports `aws-iam` and `gcp-id-token` so far. Until another method is added (see Sign-in above), a runner with neither an AWS role nor a GCP service account (a cluster outside AWS and GCP, say) rotates by hand on this store. `gcp-id-token` was proven on a Compute Engine VM on 2026-11-22: Infisical refused an untrusted service account (401) and signed in the trusted one, which then read a secret. The tier above rests on `aws-iam`, which the production runner uses.
- A machine identity may read one version by number but may not call the secret-versions list, so the runner pins and checks versions by number [16], [18].
- Version listing reads the newest 100 versions.

## Sources

Calls the API reference omits are checked against Infisical's source at commit `d46cf54`.

1. Infisical, [CLI reference for agents](https://infisical.com/docs/cli/reference-agents) (`infisical login` methods, `--machine-identity-id`, `--plain`, the global `--silent`, `infisical user get token`), read 2026-11-13.
2. Infisical, [Retrieve (legacy)](https://infisical.com/docs/api-reference/endpoints/deprecated/secrets/read) (`GET /api/v3/secrets/raw/{secretName}`: `version`, `expandSecretReferences`, deprecation), read 2026-11-13.
3. Infisical, [Retrieve](https://infisical.com/docs/api-reference/endpoints/secrets/read) (`GET /api/v4/secrets/{secretName}`: `viewSecretValue`, `version`, `updatedAt`), read 2026-11-13.
4. Infisical, [List (legacy)](https://infisical.com/docs/api-reference/endpoints/deprecated/secrets/list) (`GET /api/v3/secrets/raw`: `include_imports`, `secrets[]`, `imports[]`), read 2026-11-13.
5. Infisical, [Bulk update (legacy)](https://infisical.com/docs/api-reference/endpoints/deprecated/secrets/update-many) (`PATCH /api/v3/secrets/batch/raw`: per-item `secretPath`, `mode`), read 2026-11-13.
6. Infisical, [Create](https://infisical.com/docs/api-reference/endpoints/secrets/create) (`POST /api/v4/secrets/{secretName}` body and errors), read 2026-11-13.
7. Infisical, [List folders (legacy)](https://infisical.com/docs/api-reference/endpoints/deprecated/folders/list) (`recursive`, `relativePath`), read 2026-11-13.
8. Infisical, [Create folder](https://infisical.com/docs/api-reference/endpoints/folders/create) (`POST /api/v2/folders` body), read 2026-11-13.
9. Infisical, [List Secret Syncs](https://infisical.com/docs/api-reference/endpoints/secret-syncs/list) (sync fields, `isAutoSyncEnabled`, `includeAllSubFolders`), read 2026-11-13.
10. Infisical, [List Render Syncs](https://infisical.com/docs/api-reference/endpoints/secret-syncs/render/list) (`syncOptions.autoRedeployServices`), read 2026-11-13.
11. Infisical, [Heroku Sync: sync secrets](https://infisical.com/docs/api-reference/endpoints/secret-syncs/heroku/sync-secrets) (manual trigger), read 2026-11-13.
12. Infisical, [Secret Syncs overview](https://infisical.com/docs/integrations/secret-syncs/overview#include-all-subfolders) (syncs that include subfolders), read 2026-11-13.
13. Infisical, [Rate limiting](https://infisical.com/docs/api-reference/overview/rate-limits) (per-IP limits, self-hosted, the 429 body), read 2026-11-13.
14. Infisical, [Errors](https://infisical.com/docs/api-reference/overview/errors) (status codes, retrying a 429), read 2026-11-13.
15. Infisical, [Project permissions](https://infisical.com/docs/internals/permissions/project-permissions) (subjects and actions), read 2026-11-13.
16. Infisical source, [ee/routes/v1/secret-version-router.ts at d46cf54](https://github.com/Infisical/infisical/blob/d46cf5459476722e8266c2abaebeacf0b60ec9f0/backend/src/ee/routes/v1/secret-version-router.ts) (secret-versions route, `limit` up to 1000, user and OAuth tokens only), read 2026-11-13.
17. Infisical source, [server/routes/v4/secret-router.ts at d46cf54](https://github.com/Infisical/infisical/blob/d46cf5459476722e8266c2abaebeacf0b60ec9f0/backend/src/server/routes/v4/secret-router.ts) (reference-dependency-tree auth, v4 auth modes), read 2026-11-13.
18. Infisical source, [server/routes/v3/deprecated-secret-router.ts at d46cf54](https://github.com/Infisical/infisical/blob/d46cf5459476722e8266c2abaebeacf0b60ec9f0/backend/src/server/routes/v3/deprecated-secret-router.ts) (v3 raw read and batch accept machine identity tokens), read 2026-11-13.
19. Infisical source, [services/secret-v2-bridge/secret-v2-bridge-service.ts at d46cf54](https://github.com/Infisical/infisical/blob/d46cf5459476722e8266c2abaebeacf0b60ec9f0/backend/src/services/secret-v2-bridge/secret-v2-bridge-service.ts) (create refuses an existing key, bulk update transaction, version order and the `commits` check), read 2026-11-13.
20. Infisical, [GCP Auth](https://infisical.com/docs/documentation/platform/identities/gcp-auth) (GCP ID Token Auth: the services it supports, the ID token from the metadata server, Allowed Service Account Emails, and Allowed Projects and Zones checked for Compute Engine only), read 2026-11-22.
21. Infisical, [AWS Auth](https://infisical.com/docs/documentation/platform/identities/aws-auth) (Allowed Principal ARNs as `user/`, `role/` or account-wide `*` forms, Allowed Account IDs, the STS endpoint), read 2026-11-22.
