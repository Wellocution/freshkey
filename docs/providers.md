# Provider settings: generic vendors, Cloudflare, Postgres role pairs and dual keys

freshkey ships a provider for each credential type in the [README table](../README.md#what-it-rotates). This page holds the settings for five of them. The first two serve any vendor; `cloudflare_api_token` rotates account-owned Cloudflare tokens; `postgres_ab` and `dual_key` rotate credentials you own (a Postgres role pair, a secret your own code generates). The cloud key providers are set up in the [AWS](quickstart/aws-secrets-manager.md) and [GCP](quickstart/gcp-secret-manager.md) quickstarts, and each vendor provider's settings are the keys its module under `src/freshkey/contrib/providers/` reads. Try them in this order: `http_token` when the vendor has a key API, `generic_manual` when a person has to use the vendor's dashboard, and a [plugin](plugins/provider.md) when neither fits.

## `http_token`

A vendor API token rotated through the vendor's own key API, described in the registry entry's `provider` block. No code.

| Setting | Required | Meaning |
| --- | --- | --- |
| `base_url` | yes | The vendor API's origin. `https`, or plain `http` only for 127.0.0.1, `::1` or localhost. |
| `management_token` | yes | The store location of a token that may create, list and delete keys. |
| `mint` | yes | `{path, body, value, id}`: POST `path` with the JSON `body`, which must request the same scopes or permissions as the key it replaces (a body with only a name usually gets the vendor's default scope, and `verify` does not catch it); the new key's value and id are at the dotted paths `value` and `id` in the response. |
| `verify` | yes | `{path}`: GET with the new key; any 2xx passes. |
| `list` | yes | `{path, items, id}`: GET every key in one response; `items` is the dotted path of the list (`""` for the whole document) and `id` the path of each key's id. |
| `revoke` | yes | `{path}`: DELETE, with `{id}` in the path standing for the key's id. |
| `header`, `prefix` | no | How both tokens are sent. Default `Authorization` and `"Bearer "`. |
| `legacy_id`, `legacy_fp` | no, together | The vendor's id for the current token before the first rotation, and that token's fingerprint (`old.value_fps` in the plan). Without them the first revoke refuses. |

Each `path` starts with one `/` and is joined to `base_url`, so neither token reaches another origin. Revoke goes by id alone, so the old value is never needed and an unversioned store can retire it. A key the vendor does not list is never deleted: revoke refuses rather than claim a retirement nobody can see. The key API reports no per-key use, so revoke rests on the soak and a complete consumer list.

```yaml
    provider:
      module: http_token
      base_url: https://api.vendor.example
      management_token: prod:/vendor-admin:VENDOR_ADMIN_TOKEN
      mint: {path: /v1/keys, body: {name: freshkey, scopes: [read, write]}, value: data.secret, id: data.id}
      verify: {path: /v1/me}
      list: {path: /v1/keys, items: data, id: id}
      revoke: {path: "/v1/keys/{id}"}
      legacy_id: key_123
      legacy_fp: 1a2b3c4d
```

The [local quickstart](quickstart/local-files.md) runs this block end to end against `freshkey demo-vendor`.

## `generic_manual`

A person rotates the credential in the vendor's dashboard while freshkey handles the store, the gates and the journal. In a terminal, freshkey prompts the person at each step; without one (an agent driving the CLI), each step stops the command with exit 77 and a `needs_approval` record, see [Approvals](quickstart/local-files.md#approvals). The new value travels by clipboard, never by terminal: freshkey reads it with `pbpaste` and clears it afterwards, so this provider runs on macOS only. It never runs in a scheduled window. Its revoke needs the old value, so it needs a store that keeps versions: on `env-files` or `kubernetes` the plan refuses it before anything is minted.

| Setting | Required | Meaning |
| --- | --- | --- |
| `steps.mint` | yes | The dashboard steps to create the new key, shown in order. `freshkey check --strict` fails an entry without them. |
| `steps.revoke` | no | The dashboard steps to delete the old key. |
| `verify_http` | no | GET checks freshkey runs itself with the new value: a list of `{url, headers, basic_auth, envs}`, where `{KEY}` in the url, a header or the `basic_auth` pair stands for that key's new value (other keys are read from the store). Each must return 200. Without one, the person confirms the entry's `verify` text. |
| `keys` | no | For a credential of several values that change together (a key id and its secret): the key names, read from the clipboard one at a time. |
| `revoke_per_key`, `post_disable_soak_minutes` | no | For `keys`: disable each old value and wait (10 to 1080 minutes, default 10) before deleting it. |

When freshkey asks whether the old key is still used, the person answers from the dashboard: no use, in use, or no usage data.

```yaml
  - id: acme-dashboard-key
    locations: ["prod:/billing:ACME_DASHBOARD_KEY"]
    vendor: acme
    provider:
      module: generic_manual
      steps:
        mint:
          - "Acme console > Settings > API keys > Create key, scope: billing"
          - "Copy the new key to the clipboard"
        revoke:
          - "Acme console > Settings > API keys: delete the key created before this rotation"
      verify_http:
        - url: https://api.acme.example/v1/me
          headers: {Authorization: "Bearer {ACME_DASHBOARD_KEY}"}
    risk: R2
    mechanism: browser-manual
    cadence: 90d
    last_rotated: null
    soak: 1d
    copies_outside_store: []
    consumers:
      - {kind: plain, name: billing worker (restarted by its nightly deploy), pickup: restart}
    usage_signal: the dashboard's last-used date
    verify: GET /v1/me with the new key returns 200
    runbook: null
    notes: ""
```

`freshkey due` lists `manual` and `browser-manual` entries that are overdue or due within 14 days.

## `cloudflare_api_token`

An account-owned Cloudflare API token. Mint creates a new token beside the old one with the old token's policies (it never rolls the old value), verify checks the new one is active, and revoke deletes the old one by id once the gates pass.

| Setting | Required | Meaning |
| --- | --- | --- |
| `owner` | yes | Must be `account`: only account-owned tokens are supported. A user-owned token rotates with `generic_manual`, or move its readers to an account-owned token. |
| `account_id` | yes | The store location holding the Cloudflare account id. |
| `admin` | yes | `{location: env:/path:KEY}`, the store location of a token with Account API Tokens Write on that account. |
| `verify_timeout_s` | no | How long verify waits for the new token to become active. Default 60. |
| `r2` | no | `true` when the entry also holds the token's R2 S3 keys (`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`); verify then lists `verify_bucket` with the new keys. Default false. |
| `verify_bucket` | with `r2` | An R2 bucket the token may list. |
| `verify_consumer` | no | One extra check that the new token can do its reader's job: `account-members` reads the account's members, permission groups and resource groups; `zone-settings` reads `zone_id`'s IPv6 setting; `zone-analytics` queries yesterday's HTTP request totals for `zone_id` over GraphQL. Unset, verify checks only that the token is active. |
| `zone_id` | with `zone-settings` or `zone-analytics` | The zone those checks read. |

Usage comes from the old token's `last_used_on`: an advance after the write reads as in use, otherwise unknown, because Cloudflare documents no freshness bound for it. Revoke therefore rests on the soak, a complete consumer list and no live copies outside the store.

```yaml
    provider:
      module: cloudflare_api_token
      owner: account
      account_id: prod:/cloudflare:ACCOUNT_ID
      admin: {location: "prod:/cloudflare-admin:CLOUDFLARE_ADMIN_TOKEN"}
```

## `postgres_ab`

A Postgres password rotated across two login roles, A and B, that both act as one owner role. Consumers log in as one of them (the active role); a rotation sets a new password on the other (the idle role), verifies it, writes the idle role's name and password to the store in one batch, and leaves the active role valid until the gates pass. The next rotation flips back. No plaintext password reaches the server: freshkey computes the SCRAM-SHA-256 verifier itself and sends only that.

### The roles

| Role | Needs |
| --- | --- |
| The two login roles (`roles`) | `LOGIN`; membership in the owner; `ALTER ROLE <role> SET role = '<owner>'`, so every session runs as the owner; `ALTER ROLE <role> SET pgaudit.log = 'all'`. Preflight checks all four on both roles, with or without a usage source, and refuses while the idle role has a live session. |
| The owner (`owner`) | Owns the objects and holds the privileges. Consumers never log in as it. Verify passes only when a fresh login shows `session_user` = the login role and `current_user` = the owner. |
| The admin connection (`admin`) | Reads `pg_roles` and `pg_stat_activity` (on the primary, and on the replica when `replica_host` is set) and runs `ALTER ROLE <login role> PASSWORD '<verifier>'` on both login roles and on an `adopt` role. It needs Postgres's privilege to change those roles' passwords: a superuser, or `CREATEROLE` (on Postgres 16 and later, with `ADMIN OPTION` on each login role). Every statement runs inside `BEGIN; SET LOCAL statement_timeout = '30s'; ...; COMMIT`, read-only except the `ALTER ROLE`. |

### Settings

All keys go in the entry's `provider` block.

| Setting | Required | Meaning |
| --- | --- | --- |
| `roles` | yes | The two login roles, distinct plain lowercase identifiers. |
| `owner` | yes | The role both log in as. |
| `admin` | yes | Where the admin connection URI comes from: `{location: env:/path:KEY}`, a `postgres://` URI in the store; or `{bridge_cluster: <cluster id>}`, read from Crunchy Bridge with the API key at the store location the installation config names as `providers.postgres_ab.bridge_api_key`. |
| `user_key`, `password_key`, `url_key` | no | The key names freshkey writes. Default `DB_USER`, `DB_PASSWORD`, `DATABASE_URL`. |
| `host_key`, `database_key` | no | Keys in the same folder that verify reads to connect. Default `DB_HOST`, `DB_DATABASE`. |
| `pooler_port` | no | The port verify connects on, also in URL-only mode. Default 5432. |
| `sslmode` | no | libpq `sslmode` for verify. Default `require`. |
| `verify_timeout_s` | no | How long verify retries a failed login. Default 120. |
| `verify_sql` | no | A read-only query verify runs as the new login. When set, revoke first checks the store now logs in as the new role and runs the query again. |
| `folder` | no | The `env:/path` freshkey writes, when several listed folders hold the keys. |
| `replica_host` | no | A store location holding a replica's host name; its `pg_stat_activity` is sampled too. |
| `activity_samples` | no | How many `pg_stat_activity` samples, one second apart, each usage read takes. Default 3. |
| `usage_source` | no | Count the old role's log lines in the installation's usage source. Default true. Older name `betterstack`; set only one. |
| `betterstack_tables` | no | For a `betterstack` usage source: this entry's `[hot table, cold table]`, overriding the source's `tables`. |
| `soak_only` | no | Accept that usage cannot be read; needs `usage_source: false`. Default false. |
| `adopt` | no | A legacy login role outside the pair that consumers use today. The first rotation moves them onto `roles[0]` and revoke retires the legacy role. It needs `pgaudit.log = 'all'` too. `freshkey import` records a move off it made by hand. |

### Store layout

Exactly one folder holds the literal values: `DB_USER` and `DB_PASSWORD` (with `DATABASE_URL` beside them if you keep one), or only `DATABASE_URL` (URL-only mode, where the host and database come from the URL). In the pair layout, `DB_HOST` and `DB_DATABASE` must exist in that folder too. Any other listed location must be a `${...}` reference to it, and no listed location may hold a literal copy of the current password: the plan refuses both, since the flip would leave them stale.

**Readers take the user name from the store as well as the password.** The active role flips every rotation, so a reader that hard-codes `app_a` and reads only `DB_PASSWORD` breaks on the next rotation. Read `DB_USER` and `DB_PASSWORD` together, or the whole `DATABASE_URL`, which freshkey rewrites with the new user and password.

### How usage is judged and revoke is gated

Revoke replaces the old role's password with a random verifier nobody keeps. The role stays, so the next rotation can use it again. Before that, usage of the old role is read from:

- the installation's [usage source](plugins/usage-source.md) (a `usage_source` block in `freshkey.yaml`, required unless `usage_source: false`), counting lines containing `[user=<old role>,` since the propagate. Your Postgres logs must carry exactly that text: set `log_line_prefix` to include `[user=%u,` (for example `'%m [%p] [user=%u,db=%d] '`) and confirm, before the first revoke, that a login as each role produces such a line in the usage source. A different prefix counts 0 and reads as unused. Where you cannot set the prefix (Amazon RDS and Aurora fix it to `%t:%r:%u@%d:[%p]:`, which never matches), use `usage_source: false` with `soak_only: true`. On another managed Postgres (Cloud SQL, Azure Database for PostgreSQL), check that `log_line_prefix` is settable before relying on a usage source. The source must keep the whole soak. This is the only reading that covers the soak window;
- `pg_stat_activity` on the primary and the replica: sessions of the old role right now. An instant sample, never proof that nobody used it during the soak.

Any session or line reads as in use: revoke then waits until every consumer has cut over, and the reader still on the old role is broken on purpose. A failed read refuses revoke. With `usage_source: false` only the instant samples remain, so `freshkey check` refuses the entry unless it sets `soak_only: true`. Then usage reads as unknown, and revoke rests on the soak, a complete consumer list and no live copies outside the store ([concepts](concepts.md#soak-usage-and-the-revoke-gates)). An `adopt` role is retired only when no other `postgres_ab` entry with the same `admin` still logs in as it. Revoke resets only a role of the pair or the `adopt` role, never the one the store serves, so keep `adopt` configured until its revoke closes.

On a window cadence (one in `window.cadence_days`, default 1 and 7 days) the soak must be at least 10 minutes and end at least 6 hours before the next window, so a `7d` cadence needs a `soak` shorter than the 7-day default. With a usage source, keep the soak long enough for every reader to have connected at least once.

```yaml
  - id: app-database
    locations:
      - prod:/app-db:DB_USER
      - prod:/app-db:DB_PASSWORD
      - prod:/app-db:DATABASE_URL
    vendor: postgres
    provider:
      module: postgres_ab
      roles: [app_a, app_b]
      owner: app_owner
      admin: {location: "prod:/app-db-admin:DATABASE_URL"}
      verify_sql: SELECT 1 FROM app_settings LIMIT 1
    risk: R1
    mechanism: custom
    cadence: 7d
    last_rotated: null
    soak: 1d
    copies_outside_store: []
    consumers:
      - {kind: plain, name: api (restarted by every deploy), pickup: restart}
    usage_signal: pgaudit lines naming the old role in the usage source
    verify: log in as the new role; session_user is it, current_user is app_owner
    runbook: null
    notes: ""
```

## `dual_key`

A secret your own code generates and checks: a signing key, an internal token one service sends and another accepts. There is no vendor. freshkey generates the new value, and your code accepts two values for a while, `<KEY>` and `<KEY>_PREVIOUS`, so the value changes in three steps with every reader working throughout.

### What the reading code must do

This is a code change in every service that reads the key, and it must ship before the first stage.

- **Verify with both.** Accept a signature or token that matches `<KEY>` or any value in `<KEY>_PREVIOUS`. `<KEY>_PREVIOUS` is a comma-separated list, newest first, with no spaces; split on commas and skip empty parts. With `keep_previous` unset it is empty between rotations; otherwise it keeps old values.
- **Sign with the current.** Sign, encrypt or send only with `<KEY>`, never with a value from `<KEY>_PREVIOUS`.
- Read both keys from the same source at the same time, and treat an empty `<KEY>_PREVIOUS` as "no previous value", not as an error.

freshkey generates each value as 48 random bytes, URL-safe base64 encoded (64 characters of `A-Z a-z 0-9 - _`). There is no length or format setting. The current value must not contain a comma.

### Registry shape

List each `<KEY>` with its `<KEY>_PREVIOUS` in the same folder. Both must exist in the store before the first stage (create `<KEY>_PREVIOUS` empty; on a store you have not used before, run `freshkey selftest --store <name> --yes` first, with a person's yes ([agent-setup.md](agent-setup.md#3-discover)), which checks that an empty value reads back empty) and both must hold literals, not references. Any other listed location holding the same value is refused: make it a reference first.

| Setting | Required | Meaning |
| --- | --- | --- |
| `provider.module: dual_key` | yes | Selects this module. |
| `provider.anchor` | no | When the entry lists several `<KEY>` / `<KEY>_PREVIOUS` pairs, the one `<KEY>` location it rotates. Must name a listed pair. Without it, every listed pair is a unit of its own. |
| `provider.minimum_previous_hours` | with `keep_previous: 1` | A positive whole number: how long a demoted value stays accepted after the swap that demoted it, at least the longest life of anything it signed. Also holds back a `trim`. Default 0. |
| `keep_previous` (entry level) | no | How many old values `<KEY>_PREVIOUS` keeps. Unset: one, removed by `clear`. `1`: one, replaced by the next stage, so there is no `clear`. Above 1: list mode, where `trim` drops values beyond that count. |
| `window_enrolled` (entry level) | no | `true` lets `freshkey window` run the entry. Default `false` for `dual_key`, unlike other modules. |

The window runs entries whose cadence is in `window.cadence_days` (default 1 and 7 days); it stages again once `cadence` has passed since the last stage. As for any window entry, the soak must be at least 10 minutes and end at least 6 hours before the next window.

### The steps

| Step | Writes | Runs when |
| --- | --- | --- |
| `stage` | A new value at the front of `<KEY>_PREVIOUS`. Verifiers accept it; signers still use `<KEY>`. | Nothing is in progress: `<KEY>_PREVIOUS` is empty (or, in list mode, the last step was not a stage). A replacing stage (`keep_previous: 1`) also waits for the previous swap's pickup, the soak and `minimum_previous_hours` since that swap. |
| `swap` | The staged value becomes `<KEY>`; the old `<KEY>` moves to the front of `<KEY>_PREVIOUS`. | The last journaled step is that stage, and every consumer has cut over to it (for a production location, every production consumer). A second swap is the rollback and runs at once. |
| `clear` | Empties `<KEY>_PREVIOUS`. | The last journaled step is a swap, the soak has passed since it, every consumer in every environment has cut over, and both keys still hold what the swap wrote. |
| `trim` | Drops the values beyond `keep_previous`. | List mode only, no stage awaiting swap, and the soak and `minimum_previous_hours` have passed since the swap that demoted each dropped value. |

Every step except a plain stage needs a complete consumer list and no live copies outside the store. A `restart` or `next-run` consumer with no signal counts as cut over once the soak since the previous step has passed. A dev or staging consumer that holds back a production `clear` or `trim` only delays it to a later pass. A `cloud_run` signal must watch the `<KEY>_PREVIOUS` version: a stage never writes `<KEY>`, so a signal on it would never fire and the swap would wait forever (`freshkey check` refuses it).

### Pickups and cutover between steps

Only the window runs pickups. After each step it runs the pickups whose `sources` include the pair, journals that they completed, and reads cutover again every 10 seconds until the next gate opens or the deploy timeout ends. A step whose pickup has not been confirmed within 2 days stops its unit for a person. In production, a `clear` or `trim` also waits a full soak after the swap's pickup was confirmed, and runs in a later pass once that is over.

By hand, each step only checks its gate and writes; it runs no pickup. Redeploy the readers yourself (or let their signals show it), then run the next step:

```bash
FRESHKEY_CONFIG=freshkey.yaml uvx --from 'freshkey==<version>' python -m freshkey.dual_key stage prod:/api:SESSION_SIGNING_KEY --execute
# redeploy the readers, then:
FRESHKEY_CONFIG=freshkey.yaml uvx --from 'freshkey==<version>' python -m freshkey.dual_key swap prod:/api:SESSION_SIGNING_KEY
FRESHKEY_CONFIG=freshkey.yaml uvx --from 'freshkey==<version>' python -m freshkey.dual_key swap prod:/api:SESSION_SIGNING_KEY --execute
```

Without `--execute` a step prints what it would write (as fingerprints) and whether its gate passes. `--registry` names another registry file.

```yaml
  - id: api-session-signing-key
    locations:
      - prod:/api:SESSION_SIGNING_KEY
      - prod:/api:SESSION_SIGNING_KEY_PREVIOUS
    vendor: self
    provider:
      module: dual_key
    window_enrolled: true
    risk: R1
    mechanism: custom
    cadence: 7d
    last_rotated: null
    soak: 1d
    copies_outside_store: []
    consumers:
      - {kind: plain, name: api (restarted by every deploy), pickup: restart}
    usage_signal: none; both values verify until clear
    verify: sign in after each step; old and new sessions both stay valid
    runbook: null
    notes: ""
```
