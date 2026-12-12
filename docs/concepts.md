# Concepts

This page explains how the parts fit together; [glossary.md](glossary.md) defines each word in a line. The config keys are in [reference/config.md](reference/config.md) and the registry keys in [reference/registry.md](reference/registry.md).

## Credentials and the registry

A credential is one secret that a vendor or your own code issues: an API key, a service account key, a database password. The registry (`registry.yaml`, version 2) lists every credential with:

- where it lives (`locations`),
- who issues it (`vendor`, and the `provider` block that can rotate it),
- how risky it is (`risk`, [below](#risk)),
- how it rotates (`mechanism`, [below](#mechanism)),
- how often (`cadence`: `1d`, `7d`, `30d`, `60d`, `90d`, `180d` or `365d`; `null` for `never`, `not-secret` and `eliminate`),
- when it last rotated (`last_rotated`),
- who reads it (`consumers`) and any copy outside the store (`copies_outside_store`),
- and how to prove it works and is unused (`verify`, `usage_signal`, `runbook`, `notes`).

### Risk

`risk` is how much damage the credential does in the wrong hands. freshkey uses it only to order work: the window takes risks in `window.risk_order` (by default `R3` first and `R0` last, so the least sensitive credentials prove a provider before the most sensitive), and reminders group by it. The scale is yours to apply; a common reading:

| `risk` | Typical credential |
| --- | --- |
| `R0` | Broad administrative or signing authority: a cloud admin key, a token that can mint other tokens, a code-signing key. |
| `R1` | Control of production: a deploy token, a production database owner. |
| `R2` | Scoped service access or spend: a vendor API key one service uses. |
| `R3` | Low impact: a read-only analytics key, a non-production credential. |
| `unknown` | Not assessed yet. |

### Mechanism

`mechanism` says who rotates the credential:

| `mechanism` | Meaning |
| --- | --- |
| `custom` | freshkey rotates it through the entry's `provider`. |
| `store-native` | The secret store rotates it with its own feature; freshkey does not rotate it, and the entry names that rotation and the locations it writes. |
| `manual` | A person rotates it by hand, outside freshkey; `freshkey due` reminds them. |
| `browser-manual` | A person rotates it in the vendor's dashboard, usually guided by the [`generic_manual`](providers.md#generic_manual) provider; `freshkey due` reminds them. |
| `eliminate` | It should not exist: the plan is to replace it (with workload identity or federation, say) and delete it. No cadence. |
| `never` | Deliberately not rotated, with the reason in `notes`. No cadence. |
| `not-secret` | A value kept in the store that is not a secret (an account id, a URL). No cadence. |

`freshkey check` validates the registry and the config offline. Run it after every edit. Then run `freshkey doctor`, which signs in with each configured plugin and so catches a plugin setting it cannot use before a rotation writes.

## Locations

A location names one value in one store:

```text
[store:]env:/path:KEY
```

- `store` names a store from `secret_stores` other than the default. The default store (the only one, or `default_store`) is always written without it; naming it is refused, so every location has one spelling.
- `env` is one of the installation's `environments`.
- `/path` is a folder-like path. Each store maps it to its own layout (a file, a KV secret, a Kubernetes Secret, a GCP secret id).
- `KEY` is the key name inside it.

Examples: `prod:/billing:ACME_API_TOKEN`, `vault:prod:/billing:ACME_API_TOKEN`.

## Providers

A provider rotates one kind of credential at its vendor. It knows how to:

1. **identify** the current credential from the stored value,
2. **mint** a new one beside it (the old one stays valid),
3. **verify** the new one works, as a consumer would use it,
4. **read usage** of the old one, when the vendor reports it,
5. **revoke** the old one, by its id or by its value.

The registry entry's `provider.module` names the provider (an entry point in `freshkey.providers`). The rest of the `provider` block is that provider's settings. `http_token` covers any vendor with a key API; `generic_manual` walks a person through a dashboard. The full list is in [reference/plugins.md](reference/plugins.md).

## Lifecycle of one rotation

1. **Plan** (`freshkey <id>`): read-only. Shows the old value's fingerprint, the steps, the consumers that will redeploy, the soak and a preflight. A `BLOCKED` preflight stops here.
2. **Execute** (`--execute`): mint, verify, then write the new value to every location (the propagate). The old version is pinned.
3. **Pick up**: consumers start reading the new value. Some pick it up on their own (a restart, the next run); some need an explicit pickup (`--pickup`, or the window).
4. **Status** (`--status`): per consumer, has it cut over? What does the usage reading say? How much soak is left?
5. **Revoke** (`--revoke --execute`): only when every gate passes, retire the pinned old credential.

Every executed step is written to the journal before and after, so another run can recover it.

## Consumers and pickups

A consumer is something that reads a credential: a service, a scheduled job, a CI workflow. Each consumer item has a `kind` and a `pickup` mode, which says how it starts reading a new value:

| `pickup` | Meaning |
| --- | --- |
| `sync-redeploy` | The store's sync writes the value to the platform and the platform redeploys. |
| `redeploy` | Something must redeploy it. |
| `restart` | It reads the value when it restarts. With no signal or pickup, freshkey assumes it restarted within the soak; it does not check. |
| `next-run` | It reads the value on its next run, so any run after the write uses the new value. The soak covers it. |
| `app-release` | It ships inside an app release. Always `UNKNOWN`: no signal says every installed build moved, so it blocks revoke. |
| `unknown` | Not established. |

A consumer item may also list:

- `signals`: deploy signals that prove cutover without acting (for example the newest deploy of a service is later than the write),
- `pickups`: explicit pickups freshkey performs (for example restart a Kubernetes Deployment, write a GitHub Actions secret, call a reload webhook). Each pickup names its `kind` and its `sources`, the locations whose new values it delivers.

A consumer is `CUT_OVER`, `PENDING` or `UNKNOWN`. Revoke needs every consumer `CUT_OVER`, except that a `restart` or `next-run` consumer with no signal counts once the soak has passed. That exception is a promise you make in the registry: a `restart` consumer that did not restart within the soak still holds the old value, and the revoke breaks it. Give any reader that nothing restarts on its own (a long-running service, a host process) a pickup or a deploy signal instead.

When a credential's `consumers` is the string `unknown`, the list is incomplete, and revoke cannot lean on it.

## Soak, usage and the revoke gates

The soak (`soak`, default `7d`) is how long freshkey waits after the propagate before revoking. Revoke needs all of:

- the soak has passed,
- the usage reading covers the whole soak,
- and one of:
  - the old credential was **unused** for the whole soak;
  - usage is **unknown**, the consumer list is complete and there are no live copies outside the store;
  - usage shows it **in use**, but every registered consumer has cut over (including signal-less `restart` and `next-run` consumers the soak covers) and there are no live copies. The reader still on the old value is then treated as non-standard and broken on purpose. It is either outside the registry or a listed `restart` consumer that never restarted; the report names the second kind first.

An old credential in use after the soak, with no case above met, holds the revoke: a reader may still be on it. A holder of a copy outside the store, stolen or not, can keep that hold by using it once every soak, so the window posts the hold again each day it lasts, with its age and the vendor's last-use evidence, for a person to find the caller.

There is no override flag. A gate that has not passed yet exits 75 with `waiting` (see [reference/json-output.md](reference/json-output.md)).

Revoke acts on the version pinned at the propagate, and refuses if the store serves that value again.

## Windows and cadence

`freshkey window` is the scheduled run. It rotates every entry whose cadence is in `window.cadence_days` (for example `[1, 7]`), that has no `hold`, and that is enrolled (`window_enrolled`, true by default except for `dual_key` entries); an entry with no production location rotates too, in the non-production lane. It retires earlier rotations whose gates now pass, within `window.budget_minutes`, stopping `stop_margin_minutes` before the end and reserving `unit_reserve_minutes` per unit. `risk_order` sets which risk goes first; a risk it omits takes `unknown`'s place, or goes last when `unknown` is not listed.

The production lane and the non-production lane run side by side. Two pickups sharing a resource (what their consumer's `resources()` names) never deploy at once. When both kinds declare `deploys_in_deliver`, they take turns per resource: each deliver, and each verify read, waits only while another lane deploys that resource, and a production pickup goes first. Otherwise, and for a shared manual Secret Sync or deploy signal, the dev or staging unit runs after the production lane.

Pickups run side by side as far as the host's memory allows, across both lanes and every pool. Each deliver is admitted with its kind's `deliver_memory_mb` estimate (`memory_mb` unless the kind sets it; 0 for `modal-redeploy`, whose deliver is HTTP calls), and a receipt re-check with the rest of `memory_mb`, while the admitted estimates fit in what the host can still give (Linux `MemAvailable`, or macOS free, inactive and speculative pages) less `window.memory_reserve_mb`; one is always admitted when none is running, and a production deliver waiting for memory goes before dev and staging ones. The reserve covers what is not admitted: the runner itself, cutover checks' verify reads (up to six at once) and manual deploys. Each round of pickups logs its budget and the most that delivered at once. `window.retire_workers` still bounds how many units mint, retire or start their checks at once, which are vendor and host API calls.

Longer cadences (30 days and up) rotate when a person runs the credential command. `freshkey due` lists `manual` and `browser-manual` entries that are overdue or due within 14 days.

A window cadence needs a soak of at least 10 minutes, and the soak plus any `delete_after` must be at most the cadence minus 6 hours (18 hours for `1d`), so the revoke lands before the entry is due again.

## The production environment

`prod_environment` names the production environment (default `prod`); `freshkey check` refuses a name that is not in `environments`. Entries with a location there run in the production lane and the rest in the non-production lane; pickups and cutover checks there are the ones whose failure stops a run.

## Parallel pickups

The window runs units side by side wherever they share nothing they deploy to:

- Production and the dev and staging units run in two lanes at once. A dev or staging unit that deploys something a production unit deploys, or shares a manual Secret Sync with one, runs after production instead.
- Production's plain rotations write together and run their pickups as one wave, several at once but never two on one resource; a deploy several credentials share runs once for all of them.
- Production's `dual_key` units that can share a step form one group, with one write and one pickup wave per step. Groups touching a common resource or manual sync take turns in one lane; the other lanes run beside it. A unit one step behind the rest of its lane (a clear before their stage, a recovery) joins the same wave, and writes its next step with theirs.

What a pickup deploys to is its kind's `resources()` ([plugins/consumer.md](plugins/consumer.md#running-in-parallel)). A kind that cannot name it (its pickups fail until it does), or an entry whose Secret Sync reach the reach map does not record, runs alone and sends every dev and staging unit after production. A sync with auto-redeploy off is shared by every credential written through it, since the window deploys it once for all of them.

`freshkey window --lanes` prints this plan for the installation: each pickup's resources, the lanes, what runs after production and why, a rough longest chain, and for each unit that takes turns the change that would free it. It is read-only; it reads the rendered reach map and, when the store signs in, the Secret Syncs once.

## Journal and local state

Every step goes to the local state file (`state.jsonl` in `journal.state_dir`, or `ROTATION_STATE_DIR`). Executed state changes also go, trimmed to value-free fields, to the journal:

- `ROTATION_JOURNAL` when set: a path, or a URL whose scheme picks the plugin (`s3://`, `gs://`, `postgres://`);
- else `paths.journal`, a file beside the config;
- else freshkey stops with an error naming both. It never falls back to a cloud journal.

A remote journal lets another machine recover a run this one started. Records hold ids, times, fingerprints, version numbers and vendor handles (such as a key id), never values.

`journal.shared` is optional: a journal another machine (a runner) writes, as a path or any journal URL (`s3://`, `gs://`, `postgres://` or a plugin's scheme). When it is set and `ROTATION_JOURNAL` is unset, `--status` and the due check read it as well, so a laptop sees what the runner did. Leave it out and only the local journal is read.

## Kill switch

The kill switch is one value outside freshkey (a file, an SSM parameter, an S3 or GCS object, a GitHub variable, an environment variable). Only the text `false` lets the window run. Anything else, or a failed read, stops it.

`freshkey window` reads it before every unit and again before every write and revoke (a reading is reused for up to 30 seconds otherwise). The window sets it itself after a half-written write, after a failed health check that a rollback did not fix, or after a failed forward-only retry. A person clears it by writing `false`. While it stays set, the window and the hourly retirement pass each post the stop again once a day, naming how long rotation has not run and what first stopped it, and exit 1 on that run.

Single-credential commands (`freshkey <id> --execute` and the rest) do not read the kill switch. A person running them is the control.

## Capability degradation

Stores differ. Each declares three capabilities, and freshkey adapts:

| A store without | What freshkey does |
| --- | --- |
| Versions (`env-files`, `kubernetes`) | The pin holds only a fingerprint. There is no rollback to the old value: a failed step goes forward only. Revoke works only for a provider that revokes by handle (`revoke_needs_old_value: false`: `aws_iam_access_key`, `postgres_ab`, `http_token`, `heroku_authorization`). Any other provider is refused before it mints. freshkey never keeps a copy of the old value to make up for it. |
| References | Values are always literals. |
| Topology (every store but `infisical`) | Only listed consumers count. `freshkey check` and the plan warn that unlisted readers cannot be detected. |

A provider with no usage signal reports `unknown`; revoke then rests on the soak, a complete consumer list and no live copies. A consumer with no pickup and no signal must be soak-covered (`restart` or `next-run`).

## Dual key

Some secrets are yours to generate and verify: signing keys, internal tokens. Code that accepts both `<KEY>` and `<KEY>_PREVIOUS` can rotate with no vendor at all. A `dual_key` entry steps through:

1. **stage**: a new random value goes to the front of `<KEY>_PREVIOUS`. Verifiers accept it; signers still use `<KEY>`.
2. **swap**: once every consumer has cut over to the stage, the staged value becomes `<KEY>` and the old `<KEY>` moves into `<KEY>_PREVIOUS`. A second swap is the rollback.
3. **clear** (or **trim** in list mode): once the soak has passed since the swap and every consumer has cut over, the old value leaves `<KEY>_PREVIOUS`.

`keep_previous` sets how many old values `<KEY>_PREVIOUS` holds (comma-separated, newest first). The window runs `dual_key` entries that set `window_enrolled: true`. By hand:

```bash
FRESHKEY_CONFIG=freshkey.yaml uvx --from 'freshkey==<version>' python -m freshkey.dual_key stage prod:/api:SESSION_SIGNING_KEY
FRESHKEY_CONFIG=freshkey.yaml uvx --from 'freshkey==<version>' python -m freshkey.dual_key stage prod:/api:SESSION_SIGNING_KEY --execute
```

`uvx --from 'freshkey==<version>'` runs it in a fresh environment, pinned to the version the runner runs, because `uv tool install` leaves no Python that can import freshkey; add `--with` for any extra or plugin the entry needs.

## Cutover

Cutover is the evidence that a consumer reads the new value. freshkey gathers it per consumer:

- an explicit pickup's receipt (a rollout that completed after the write, a GitHub secret whose `updated_at` is the pickup's, a status URL reporting the new fingerprints),
- a deploy signal (the platform's newest deploy is later than the write),
- on a store with topology, the syncs that reach the rotated locations and their destinations' deploys,
- or the soak, for `restart` and `next-run` consumers.

After a `dual_key` step, a `restart` or `next-run` store folder that receives none of the locations the step wrote (a stage writes only `<KEY>_PREVIOUS`) reads `CUT_OVER`: the step changed nothing it reads, so its swap does not wait out the soak for it. This does not apply while a pickup target of a kind whose old instances keep serving after a deliver (`modal-redeploy`) binds a written location, nor when the receiving folders cannot be read.

A signal that fails for a transient reason (a 5xx, a 429, a timeout) leaves the consumer `UNKNOWN` for a later read rather than failing the run.

After a `dual_key` step, the window reads cutover again every 10 seconds until the gate opens or the deploy timeout ends; revoke gates read it once each time they are checked. While every consumer is cut over and only the soak holds a polled gate, the window reads once when the soak ends instead, and that read decides. What each read takes fresh and what it reuses:

| Read | Freshness |
| --- | --- |
| Each consumer's `verify` and deploy signals, sync status and source values | Every cutover read. A plugin never keeps deploy state between reads: a pickup or a drain is expected to change it. |
| Pickup receipts, from the journal | A local journal file is parsed again whenever it changes; a shared cloud journal's listing is reused for up to 30 seconds. |
| A deploy-state read that several of freshkey's own checks repeat with the same command or request | Fetched once per cutover read, or once across a `dual_key` group's checks before its first step and its first gates, or a wave's post-step checks and the gates that follow them, for at most 60 seconds, and dropped by any write or pickup deploy. A polled re-read after the first is always fetched again. |
| A store's folder descriptions for the reach map's drift check | The store may reuse a description up to a minute old that no write through it followed (`describe_folder`); the check right before a write asks for `fresh=True`. |
| The reach map and the Secret Syncs reaching a unit for sharing pickups | The map's file is parsed again only when it changes, or the live render is used once one was made in the process; the reaching syncs, for sharing and holds only, once per window pass, for every unit from one read of the syncs and the map's folders. |

The `cutover read <id>` progress line ends with how long the reach took and which consumer's check was slowest, so a slow read can be traced to its signal.

## Fingerprints

freshkey wraps every value in a `Secret` type whose printed form is the first 8 hex characters of its SHA-256. Reports, the journal and events carry only these. See [threat-model.md](threat-model.md) for what a fingerprint does and does not protect.
