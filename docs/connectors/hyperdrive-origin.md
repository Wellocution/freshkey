# hyperdrive-origin (consumer)

Tier: documented. Entry point: `freshkey.consumers` `hyperdrive-origin`. Extra: none. Code: `src/freshkey/consumers/hyperdrive.py`.

Writes a rotated database user and password into a Cloudflare Hyperdrive config's origin with one PATCH, checks the readback, and restores the prior user and password if anything after the PATCH fails. A receipt holds while a GET of the config still matches the current store values and hashes to the revision recorded at pickup. The one rule: the five database keys must live in one store folder, and the config must have caching disabled.

## Settings

Registry, a `pickups` item. This connector reads no installation config block.

```yaml
pickups:
  - kind: hyperdrive-origin
    sources:
      - prod:/acme-db:DB_USER
      - prod:/acme-db:DB_PASSWORD
      - prod:/acme-db:DB_HOST
      - prod:/acme-db:DB_DATABASE
      - prod:/acme-db:DB_PORT
    account: 0123456789abcdef0123456789abcdef
    config: fedcba9876543210fedcba9876543210
    name: acme-db
    token: prod:/deploys/cloudflare:HYPERDRIVE_API_TOKEN
```

| Key | Required | Meaning |
| --- | --- | --- |
| `sources` | yes | Exactly the keys `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_DATABASE`, `DB_PORT`, all in one folder. |
| `account` | yes | Cloudflare account id, 32 lowercase hex characters. |
| `config` | yes | Hyperdrive config id, 32 lowercase hex characters. |
| `name` | yes | The config's name; must equal the API's `name`. |
| `token` | yes | Store location of the Cloudflare API token, sent as a Bearer token. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET https://api.cloudflare.com/client/v4/accounts/{account}/hyperdrive/configs/{config}` | `success`, `result.id`, `result.name`, `result.origin.host`, `origin.database`, `origin.port`, `origin.scheme`, `origin.user`, `result.modified_on`, `result.caching.disabled` | `success` is `true` and `result` holds the config [1]. `origin.port` is a number from 1 to 65535 [1], and the code also requires a JSON integer. Origins reached through Access or a Workers VPC have no `port` and are refused. `scheme` is `postgres`, `postgresql` or `mysql` [1]; the code accepts the first two. The password is write-only and never returned [1]. Retried up to four times on 5xx, 429 and connection failures, 30 s timeout (code). | code, [1] |
| `PATCH` same URL, body `{"origin": {"user": ..., "password": ...}}` | the same fields as the GET | Updates only the fields sent and returns the config [2]. Before applying, Hyperdrive test-connects and runs an empty query, failing with a code such as `2013` for bad credentials [3]. Not retried. The update keeps the existing connection pool, so open connections keep the old user until they end or the pool is restarted [4]. | code, [2], [3], [4] |

After the PATCH the code GETs again and requires the SHA-256 of the sorted JSON `result` to equal that of the PATCH response. Any non-2xx status, transport error or JSON error is a failure.

## Minimum permissions

```text
Cloudflare API token, scoped to the one account:
  Account > Hyperdrive > Edit
Store identity: read on the `token` location, and read of the prior
versions of DB_USER and DB_PASSWORD (for the rollback pins).
```

The dashboard calls the permission Hyperdrive Edit and the API calls it `Hyperdrive Write` [5]; PATCH needs it [2], and GET accepts it or `Hyperdrive Read` [1].

## Known limits

- Only Postgres origins (`postgres` or `postgresql` scheme).
- The config must have caching disabled, or the pickup is refused.
- The pickup needs a complete pending propagation with prior-version pins for `DB_USER` and `DB_PASSWORD`; without them it refuses, since it could not roll back.
- A failed pickup restores the prior user and password. If that restore also fails, the config is left for a person to repair and revoke stays blocked.
- The host, database and port are checked, never written. A change of any of them needs a manual edit first.
- Any change to the config made by someone else (including a new `modified_on`) makes the receipt stop holding.
- An update keeps the existing connection pool, so open connections keep the old user until they end or the pool restarts [4].

## Sources

1. Cloudflare, [Get Hyperdrive](https://developers.cloudflare.com/api/resources/hyperdrive/subresources/configs/methods/get/) (response envelope, `origin` fields and types, write-only password, `caching.disabled`, `modified_on`, accepted permissions), read 2026-11-13.
2. Cloudflare, [Update Hyperdrive](https://developers.cloudflare.com/api/resources/hyperdrive/subresources/configs/methods/edit/) (PATCH of the fields sent, returned config, `Hyperdrive Write`), read 2026-11-13.
3. Cloudflare, [Troubleshoot and debug](https://developers.cloudflare.com/hyperdrive/observability/troubleshooting/) (test connection and test query before create or update, error codes), read 2026-11-13.
4. Cloudflare, [Rotating database credentials](https://developers.cloudflare.com/hyperdrive/configuration/rotate-credentials/) (an update keeps the connection pool), read 2026-11-13.
5. Cloudflare, [API token permissions](https://developers.cloudflare.com/fundamentals/api/reference/permissions/) (Hyperdrive Read and Edit in the dashboard, Read and Write in the API), read 2026-11-13.
