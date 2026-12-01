# gcp-secret-manager (store)

Tier: documented. Entry point: `freshkey.stores` `gcp-secret-manager`. Extra: `freshkey[gcp]` (google-auth). Code: `src/freshkey/stores/gcp_secret_manager.py`.

Google Cloud Secret Manager over its REST API with Application Default Credentials. GCP versions one payload per secret, so each key is its own secret: `env:/a/b:KEY` is the secret `<prefix>a-b-KEY` in the environment's project (`env:/:KEY` is `<prefix>KEY`). A path segment or key holding `-` is refused, so two locations never name one secret. Versions are GCP's integers.

## Settings

```yaml
secret_store:
  type: gcp-secret-manager
  environments:
    staging: {project: acme-staging}
    prod: {project: acme-prod, prefix: acme-}
```

| Key | Required | Meaning |
| --- | --- | --- |
| `environments.<env>.project` | yes | The GCP project id. |
| `environments.<env>.prefix` | no | Prepended to the secret id, default empty. In one project, two environments' prefixes may neither equal nor start each other (`acme-` and `acme-prod-` overlap); the store refuses them otherwise. |

Credentials come from `google.auth.default` (a service account, workload identity federation or `gcloud auth application-default login`).

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| Token scope | | `https://www.googleapis.com/auth/cloud-platform`. | [1] |
| `GET projects/{p}/secrets/{s}/versions/latest:access` | `name`, `payload.data` | `latest` is the most recently created version; `payload.data` is base64. | [1], [7] |
| `GET projects/{p}/secrets/{s}/versions/{n}:access` | `payload.data` | A 400 or 404 is read as disabled, destroyed or missing. The docs say a disabled version may not be accessed and a destroyed one keeps no data [10][11][12], but not which status the access returns. [Unverified] | [1], [10], [11], [12] |
| `GET projects/{p}/secrets/{s}` | `name`, `createTime` | `createTime` identifies the secret, so a recreated secret reads as another one and an old pin refuses. | [8] |
| `GET projects/{p}/secrets/{s}/versions?filter=state:ENABLED`, paginated | `versions[].name`, `nextPageToken` | Filter syntax as in the examples. | [3], [4] |
| `POST projects/{p}/secrets/{s}:addVersion` | `name` | Body `{"payload": {"data": <base64>}}`, at most 64 KiB. Version numbers start at 1 and increase by one. | [2], [8] |

GCP has no conditional add. The store reads each secret's latest version first, refuses when a key changed since the write was planned, and after the add requires the new number to be the number it read plus one. Reading through `latest` is not covered by the strong consistency that access by number has; eventually consistent operations usually converge within minutes but can take hours [7]. How often a `latest` read lags right after an add is [Unverified]. A lagging read can only return a lower number, so it refuses the write rather than hiding another client's add.

## Minimum permissions

On each secret, or on the project:

- `roles/secretmanager.secretAccessor` (`secretmanager.versions.access`)
- `roles/secretmanager.secretVersionAdder` (`secretmanager.versions.add`)
- `roles/secretmanager.viewer` (`secretmanager.secrets.get`, `secretmanager.versions.list`)

Or one custom role with exactly `secretmanager.versions.access`, `secretmanager.versions.add`, `secretmanager.versions.list` and `secretmanager.secrets.get` [5].

## Known limits

- Global secrets only. Regional secrets (`projects.locations.secrets`) are not supported [9].
- A write that spans several keys is several adds and is not atomic. The core's written-state handling covers a partial write.
- No retry on rate limits. AddSecretVersion is capped at 2 per second and 120 per minute per secret [6].
- Disabled and destroyed versions cannot be pinned or rolled back to.
- No topology: readers that are not listed as consumers cannot be detected.
- No official emulator exists; tests use a fake.

## Sources

1. Google Cloud, [Method: projects.secrets.versions.access](https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets.versions/access) (the `latest` alias, `payload.data`, the token scope), read 2026-11-12.
2. Google Cloud, [Method: projects.secrets.addVersion](https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets/addVersion) (request body, returned version), read 2026-11-12.
3. Google Cloud, [Method: projects.secrets.versions.list](https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets.versions/list) (filter and pagination), read 2026-11-12.
4. Google Cloud, [Filter lists of secrets and secret versions](https://docs.cloud.google.com/secret-manager/docs/filtering) (`state:ENABLED` syntax), read 2026-11-12.
5. Google Cloud, [Access control with IAM](https://docs.cloud.google.com/secret-manager/docs/access-control) (roles and permissions), read 2026-11-12.
6. Google Cloud, [Quotas and limits](https://docs.cloud.google.com/secret-manager/quotas) (AddSecretVersion rate, payload size), read 2026-11-12.
7. Google Cloud, [Access a secret version](https://docs.cloud.google.com/secret-manager/docs/access-secret-version) (consistency of access by number and by `latest`), read 2026-11-13.
8. Google Cloud, [Package google.cloud.secretmanager.v1](https://docs.cloud.google.com/secret-manager/docs/reference/rpc/google.cloud.secretmanager.v1) (`create_time`, version numbering), read 2026-11-12.
9. Google Cloud, [Secret Manager API discovery document](https://secretmanager.googleapis.com/$discovery/rest?version=v1) (global and regional resources), read 2026-11-12.
10. Google Cloud, [REST Resource: projects.secrets.versions](https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets.versions) (`ENABLED`, `DISABLED`, `DESTROYED` meanings), read 2026-11-13.
11. Google Cloud, [Disable a secret version](https://docs.cloud.google.com/secret-manager/docs/disable-secret-version) (a disabled version cannot be accessed), read 2026-11-13.
12. Google Cloud, [Destroy a secret version](https://docs.cloud.google.com/secret-manager/docs/destroy-secret-version) (a destroyed version's data is gone), read 2026-11-13.
