# How the maintainers run freshkey

The maintainers have run freshkey unattended in production since 2026-10-25. This page says how that installation is sized, scheduled and operated, so you have real reference points when you choose cadences, soaks and a window budget for your own.

As of December 2026, from the production journal:

| What | Count |
| --- | --- |
| Credentials the scheduled window rotates | 89 |
| Vendor key rotations | about 1,700 |
| Dual-key app-secret swaps | 910 |
| Old keys revoked | 1,644 |
| Schedule | two windows a day, plus an hourly retirement pass |

Every number below comes with the reason behind it. The reason is the part that transfers, so size your own installation from your own readers.

How to read this page:

- It covers the scheduled window: what freshkey rotates and revokes unattended.
- The figures come from the maintainers' registry, `freshkey.yaml`, the runner's scheduler units and the production journal, as of December 2026. Shares are rounded.
- It names no credential, location, service, host or time of day, and no vendor but the secret store, Infisical, which the README names too. For the other roles it says what kind of system fills each, not whose product.
- A coding agent setting freshkey up reads it with [agent-setup.md](agent-setup.md), when it chooses cadences, soaks and the window budget.

## Scale

| What | Ours | Notes |
| --- | --- | --- |
| Credentials the window rotates | 89 | One registry entry per distinct credential. |
| Cadence | daily for all but two, which are weekly | See [Cadences](#cadences). |
| Issuers | about ten outside vendors, plus our own | A bit over a third of the entries are secrets we generate and verify ourselves. |
| Environments | three: production and two non-production | About 80% of the entries have a production location. The rest are non-production credentials with their own values. |
| Distinct consumers | about 100 | About half are store folders that a sync or a deploy reads. The rest are named services, scheduled jobs, hosts and people's tools. |
| Credential to consumer links | about 300 | Median 2 per credential, largest 24. |
| Store syncs that carry a window credential | about 25 | Most go to hosting platforms, a few to another secret manager and a CI system. |
| Largest fan-in | nine sync destinations each receive about 30% of the window's credentials | This is why batched writes matter, see [Rules](#rules-we-follow). |

The mix by kind of credential:

| Kind | Share | Provider |
| --- | --- | --- |
| Secrets we both sign and verify (signing keys, internal tokens) | about 37% | [`dual_key`](providers.md#dual_key) |
| Vendor API tokens and keys | about 28% | one provider per vendor. We do not run [`http_token`](providers.md#http_token) ourselves; a new installation often can. |
| Cloud access keys and service account keys | about 20% | the cloud key providers, with a two-step retirement ([Soaks](#soaks)) |
| Database login roles | about 15% | mostly [`postgres_ab`](providers.md#postgres_ab) |

How consumers pick up a new value, as a share of the links ([pickup modes](concepts.md#consumers-and-pickups)):

| `pickup` | Share | What proves cutover for us |
| --- | --- | --- |
| `next-run` | about 42% | The soak. These readers fetch from the store on every run. |
| `sync-redeploy` | about 30% | The sync's status and the platform's deploy after it. |
| `redeploy` | about 15% | An explicit pickup's receipt, or a deploy signal. |
| `restart` | about 12% | A deploy or drain signal where one exists, else the soak. |

About 30% of the entries need at least one explicit pickup, because a reader bakes the value in at deploy time and no sync reaches it.

If your inventory has more `restart` readers with no signal than ours, expect longer soaks than the ones below.

## Stack

| Role | What kind of system |
| --- | --- |
| Secret store | Infisical, a hosted secret manager, with references and imports so reader folders follow the folder that holds the literal |
| Sync destinations | Hosting platforms, judged by their deploys; another secret manager and a CI system, judged by the sync alone |
| Explicit pickups | Redeploys of the apps that bake a value in at deploy time, and one database proxy origin |
| Deploy signals | The platforms' own deploy records, a CI workflow run, a host drain probe |
| Journal | Object storage |
| Kill switch | A cloud parameter store |
| Alert sink | A chat bot that posts the "needs a person" summary |
| Usage source | A log platform, for the database roles' audit lines. Cloud keys use the vendor's own last-use data. |
| Runner | A small dedicated VM (2 vCPU, 8 GB) with systemd timers, signed in with its instance identity and no stored credential |

Each kind has connectors to choose from in [connectors/README.md](connectors/README.md), with the support tier behind each one.

## Schedule and sizing

| Setting | Ours | Default | Why |
| --- | --- | --- | --- |
| Windows | twice a day, every day | the recipes ship two a day | A credential rotates at most once per rotation day. The second window finishes what the first left: recovery, pickups cut off at the budget, non-production work and retirements. |
| `window.cadence_days` | `[1, 7]` | `[1, 7]` | |
| `window.budget_minutes` | 240 | 60 | A `dual_key` entry stages, waits for every reader to redeploy, swaps and waits again, all in one window, and our slowest redeploy takes about 25 minutes a round. |
| `window.stop_margin_minutes` | 5 | 5 | |
| `window.unit_reserve_minutes` | 15 | 10 | A plain rotation is not started this close to the stop, so its write, sync wait and health check still fit. |
| `window.retire_workers` | 6 | 2 | How many units mint, retire or start their checks at once. These are vendor and platform API calls. |
| `window.risk_order` | `R3, R2, R1, R0, unknown` | the same | Unchanged: the lowest risk goes first. |
| `window.pickup_minutes` | two duration classes, about 25 minutes each, for the slowest redeploys | none beyond the built-in classes in `src/freshkey/step_time.py` | Minutes for each pickup duration class a consumer names (a consumer plugin's `expected_minutes`, [plugins/consumer.md](plugins/consumer.md)). The window uses them to decide whether a write and its pickups end before its stop. |
| `deploy_checks.deploy_timeout_s` | 1200 | 300 | How long the window waits for a sync destination's deploy to go live. A deploy still building at the timeout counts as failed, so set it above the slowest deploy. |
| `deploy_checks.sync_timeout_s`, `health_timeout_s` | 300 each | 300 each | How long it waits for a sync to succeed, and for a health URL to answer after a deploy. Every timeout also ends at the window's stop. |
| Scheduler hard timeout | 5 hours | the ec2 and cron recipes ship 110 minutes over a 60 minute budget | The budget, plus the 45 minutes a window may wait for the lock (next row), plus a margin. |
| Retirement pass | hourly | `freshkey window --retire --execute`, scheduled hourly by the ec2 and cron recipes | It revokes rotations whose soak has ended, and clears or trims `dual_key` entries, so a revoke does not wait for the next window. It shares one lock with the window: a busy pass skips and tries again the next hour, and a window waits for a running pass. |

Every key is in [reference/config.md](reference/config.md#window). Size the scheduler timeout and the budget as a pair, as [deploy/README.md](../deploy/README.md#sizing-the-timeout) says.

You do not need a retirement pass to start. Without one, a revoke lands in the first window after its soak ends ([agent-setup.md](agent-setup.md#9-schedule-and-alert)), so with short soaks the gap between windows becomes most of an old value's life. With the pass, an old value is retired soon after its soak ends.

Size the host's memory for the pickups that run side by side. [concepts.md](concepts.md#parallel-pickups) says how the window admits them.

### Cadences

We run two cadences in the window.

- **Daily** is the default for anything a provider can rotate unattended. It bounds the life of a leaked value to about a day, and a broken reader, grant or provider shows up within a day of the change that broke it.
- **Weekly** is for the two entries where daily would hurt a reader: something signed with the value stays valid for up to a week, or every revoke makes people fetch the value again by hand.

The rule: pick the shortest window cadence that no reader notices, and name the reader that forces a longer one in the entry's `notes`.

## Soaks

The soak is a floor, not the whole gate. Revoke also needs every listed consumer cut over ([concepts.md](concepts.md#soak-usage-and-the-revoke-gates)). So we keep the soak at the 10 minute minimum by default, and lengthen it only for a failure we can name.

| Soak | Share of window entries | When we use it |
| --- | --- | --- |
| `10m` | about 80% | The default. Readers are covered by a sync and its deploy, an explicit pickup or a drain probe, or they read the store each time they start or run. A sync redeploy finishes in minutes, and the cutover gate holds the revoke if one does not. |
| `15m` to `20m` | a few | A verifier accepts things signed with the old value for a fixed time (a token lifetime, a signature freshness window). The soak is that time plus the pickup. |
| `1h` to `2h` | about 15% | Most are cloud keys, see below. The rest have a reader that keeps material made with the old value for a fixed time, or a vendor that retires the old value itself after a grace period: the soak equals that time, so freshkey's revoke only confirms what the vendor did. |

Cloud access keys and service account keys retire in two steps, and all of ours set `delete_after`:

1. When the soak ends (`10m` or `1h`) and the gates pass, the old key is disabled. That can be undone at once.
2. The delete follows `delete_after` later (`3h` for service account keys, `4h` for cloud access keys), once the vendor has published the key's last use. freshkey refuses an entry whose delete would run before the provider's usage lag.

This keeps the reversible step early (a leaked old key stops working soon after the soak) and makes the irreversible step wait for evidence.

Rules for sizing a soak:

- The soak runs from the store write, not from when a sync lands. It must cover the sync's lag as well as the reader's own refresh interval, or a `next-run` reader's longest single run ([agent-setup.md](agent-setup.md#soak)).
- A `restart` reader with no signal and no pickup is counted as moved when the soak ends. freshkey does not check. If nothing restarts it within the soak, the revoke breaks it. Give it a signal or a pickup, or do not enroll the entry ([agent-setup.md](agent-setup.md#reader-behavior-to-consumer-item)).
- Every wait names the live failure it prevents and is sized to that failure. A soak nobody can explain gets shortened to the floor.

For `dual_key` entries, about half clear the previous value after the soak. The rest set `keep_previous` (mostly `1`) with `provider.minimum_previous_hours` between 1 and 24, because something signed with the old value must stay valid longer than a soak. With `keep_previous: 1` the next stage replaces the previous value, so there is no separate clear ([providers.md](providers.md#dual_key)).

## Rollout: from registry entry to enrolled

A new installation starts with the path in [agent-setup.md](agent-setup.md#10-growing): first rotation and revoke by hand, one credential enrolled, two full cycles watched. What follows is how we enroll credentials now that the window is established.

1. **Register it with its readers.** The entry lists every consumer with its pickup mode and evidence, and `copies_outside_store` is empty or each copy has become a consumer. Our CI runs `freshkey check --strict` and an installation check that fails when a secret in the store belongs to no entry, on every pull request.
2. **Give it its own credential first.** Prefer one credential per reader class, issued to a service identity, and a separate value for non-production where the vendor allows it. A key that belongs to a person cannot be rotated by a runner without breaking that person.
3. **Check its prerequisites before the enrolling change.** They are: the provider's management authority exists and is distinct from every key it rotates; every reader has a pickup, a signal or an honest soak; and for `dual_key`, both slots exist and the deployed verifiers accept the current and the previous value and reject anything else.
4. **Enroll it in one reviewed change.** The change sets the enrollment and carries the regenerated runner grants and reach map, since both are rendered from the registry. The reviewer checks that the window's selection, the grants and the reach map name the same set of entries, that the write locations are exact, and that every pickup has its grant.
5. **Apply grants, then release.** Grants go on before the runner gets the new registry, so the first window that selects the entry can already reach it.
6. **The next scheduled window is the first run.** We do not add a supervised or shadow stage. A unit that fails after its write goes back to its previous value on its own where the old value is still valid. Where it is not, the window retries forward once and sets the kill switch if that fails too ([agent-setup.md](agent-setup.md#ask-4-go-live), "When the window pauses itself").

Non-production credentials are entries of their own in the same window. They run in a lane beside production, never make production wait, and a failure there is a note in the summary, not a stop ([concepts.md](concepts.md#windows-and-cadence)).

If a run fails after a write, we recover it from the shared journal within a day. Taking the entry back out of the window or removing its grants does not undo a pending rotation, and can strand it.

## Alerts and blocked revokes

Alerts are quiet by design. A clean window posts nothing. The sink receives only what needs a person, one line each, and a stuck unit is posted once, then again only when its status or reason changes. Two states are posted again every day they last, because each one means rotation is not doing its job: a stop or a set kill switch (the run that posts it again exits 1), and a revoke held because the old value is still used after its soak.

Three layers, each covering the one before:

| Layer | Fires when | Why it is separate |
| --- | --- | --- |
| The window's own summary to the sink | A unit errored, stopped or is blocked, a deploy or health check failed, or the window stopped | Names the unit, the step and the gate reason. |
| The scheduler's failure handler | The job exits non-zero, times out or is killed | Covers a run that died before it could write a summary. |
| An off-host heartbeat, pinged after every window whatever its result | No window finished within one schedule period plus a grace | Covers a stopped host, a stopped timer and a hung run. |

Set up all three ([agent-setup.md](agent-setup.md#alerting)), and test the first through the real scheduler before anything is enrolled.

Our target is that a failed or stuck unit is resolved within one day, by rollback or by rotating forward, never by bypassing a gate.

How we handle a blocked revoke:

1. **First report: do nothing.** A gate refused (soak, usage or cutover), nothing was revoked, and a later pass retries.
2. **It repeats: fix the reader, not the gate.** `freshkey <id> --status --json` names the consumer that is `PENDING` or `UNKNOWN`. Redeploy or restart that reader, or repair the signal that cannot be read. Never shorten the soak or remove the consumer to make the gate pass ([agent-setup.md](agent-setup.md#1-what-you-are-setting-up-and-the-rules), rule 7).
3. **Usage says "in use" but every listed consumer has cut over.** The revoke goes ahead and breaks the remaining reader on purpose, and the summary names it. The fix is to make that reader fetch from the store, not to keep the old value alive ([threat-model.md](threat-model.md#readers-you-did-not-list)).
4. **The old value is still in use after the soak, and the revoke is held.** That happens while the entry records `copies_outside_store`, its consumer list is incomplete or a listed consumer has not cut over. The alert repeats daily with the hold's age and the last use the vendor reports. Either a reader you have not moved is still on the old value, or someone holding a copy (possibly a stolen one) is using it, and a caller using it once per soak can hold the revoke indefinitely. Find the caller in the vendor's own logs. If it is not one of yours, revoke by hand at the vendor and treat the value as leaked; the gate does not decide that for you, because a real reader may still be on it.
5. **The window paused itself.** Find the cause before writing `false` to the kill switch. For a write that stopped half-way, stop the schedule, settle it with `--resolve-incomplete`, then resume ([concepts.md](concepts.md#kill-switch)).

When several units stop in one window and every reason names the same platform (failed builds on a hosting platform, 5xx answers from the code host it builds from), check that platform's status page. If it shows an outage and the window did not pause itself, do nothing: a unit that rolled back left every reader on a value that still works, and it rotates again on the next rotation day. Read that window's summary, because a unit's repeat with an unchanged reason is not posted again. A unit the summary says was not rolled back gets a look now: its old value may already be dead.

We never turn the schedule off to make an alert stop, and never leave a retirement parked: an old value that is not revoked is the thing rotation exists to remove.

## Rules we follow

| Rule | Reason | More |
| --- | --- | --- |
| Keep a value's literal in one folder per environment; every other folder that needs it holds a reference or an import | A rotation writes one place and every reader follows. A second literal copy goes stale at the first rotation. | [agent-setup.md](agent-setup.md#limits-to-plan-around) |
| Keep copies behind a sync, never pasted into a platform's settings | A deploy after the write does not change a pasted variable, and a deploy signal only proves that a deploy happened. | [agent-setup.md](agent-setup.md#reader-behavior-to-consumer-item) |
| List every `restart` reader, and give long-running ones a signal or a pickup | A listed `restart` reader with no signal is revoked at soak end whether it restarted or not. An unlisted one breaks with no warning at all. | [concepts.md](concepts.md#consumers-and-pickups) |
| Use `dual_key` for anything you both sign and verify | The verifier accepts both values through every step, so no reader ever holds a dead one, and a failed swap goes back by a second swap. | [providers.md](providers.md#dual_key) |
| Deploy and test the verifier before enrolling a `dual_key` entry | An entry whose verifier ignores the previous value signs users out at the first swap. Test that it accepts both and rejects a third. | [providers.md](providers.md#dual_key) |
| People's tools and scripts fetch from the store at run time | They are `next-run` readers the soak covers. A value copied into a local file keeps working until the revoke and then fails, which is the intended outcome. | [concepts.md](concepts.md#soak-usage-and-the-revoke-gates) |
| Leave automatic sync and automatic redeploy on for shared syncs | Writes also come from outside the window: a single-credential command, a rollback, an edit in the store. Each needs its pickup without the window. Let the window deploy by hand only where every writer owns the pickup. | [connectors/README.md](connectors/README.md) |
| Let writes batch | The window writes every due credential of an environment in one request, so a service that reads dozens of them redeploys once per step, not once per credential. | [plugins/store.md](plugins/store.md) |
| Configure a health URL for each main production service | It is what turns "the deploy finished" into "the service works on the new value", and what triggers the rollback. | [reference/config.md](reference/config.md#deploy_checks) |
| Non-production never blocks production | A failed non-production deploy is a note. Only production failures roll back or stop. | [concepts.md](concepts.md#windows-and-cadence) |
| Disable before delete where the vendor allows it | The reversible step can run early. The irreversible one waits for the vendor's usage data. | [Soaks](#soaks) |
| Retire a consumer in order: remove its registry entry, release that to the runner, then delete the service | A runner still holding the old registry runs the pickup for a service that no longer exists, and the window stops. | [concepts.md](concepts.md#consumers-and-pickups) |
| Render the reach map again after changing references, imports or syncs | A stale map blocks the units it can reach until it is rendered again. | [agent-setup.md](agent-setup.md#limits-to-plan-around) |
| The runner's grants are written from the registry's enrolled entries and reviewed with each enrollment | The runner can mint everything it rotates, so its writes and vendor permissions should cover exactly the enrolled entries and nothing else. Where the store has references or imports, it also reads values across the store, which the reach map's render needs ([agent-setup.md](agent-setup.md#limits-to-plan-around)). | [deploy/README.md](../deploy/README.md#least-privilege) |
