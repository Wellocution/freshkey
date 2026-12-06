# heroku (sync destination and deploy signal)

Tier: documented. Entry points: `freshkey.destinations` `heroku`; `freshkey.signals` `heroku`. Extra: none. Code: `src/freshkey/consumers/heroku.py`, `src/freshkey/cutover.py` (`Signals.heroku_latest_release`).

A Heroku app that receives secrets through a store sync. A config var change is itself a release [4], so the sync's write is the deploy. When the sync does not run on its own (auto-sync off), freshkey triggers that sync through the store and then waits for a release newer than the trigger. The `heroku` signal says an app is cut over once its latest release is later than the store write and, when the revoke is judged, no one-off dyno (a Heroku Scheduler job or a `heroku run` process) that booted before that release is still running. A release restarts the app's formation dynos; a one-off keeps the config it booted with until it exits [5], so revoking under it breaks it. List a `heroku` signal for every app that runs Scheduler jobs or one-offs, beside its sync, so the revoke waits for them. The one rule: each app must have exactly one sync, so one trigger makes one release.

## Settings

Installation config, read through `cutover.deploy_signal` (the `deploy_signals` block) and the window's `deploy_checks` block:

```yaml
deploy_signals:
  heroku_token: prod:/deploys/heroku:HEROKU_API_KEY
deploy_checks:
  health:
    heroku:
      acme-api: https://api.acme.example/healthz
  deploy_timeout_s: 1200
  health_timeout_s: 300
  sync_timeout_s: 300
```

Registry, a `signals` item (or a consumer item of kind `heroku`, which signals itself):

```yaml
signals:
  - kind: heroku
    app: acme-api
    scheduler: true
```

The `paths.step_targets` file may list `manual_heroku_syncs`, the syncs triggered by hand, for window planning.

| Key | Required | Meaning |
| --- | --- | --- |
| `deploy_signals.heroku_token` | yes | Store location of the Heroku API token, sent as a Bearer token. |
| `deploy_checks.health.heroku.<app>` | no | A URL that must return 200 after a release. |
| `deploy_checks.deploy_timeout_s` | no (default 300) | How long to wait for a release newer than the trigger. |
| `deploy_checks.health_timeout_s` | no (default 300) | How long to wait for a health URL to return 200. |
| signal `app` | yes | The Heroku app name. |
| signal `scheduler` | no | A boolean that only changes the consumer's label to `heroku-scheduler (<app>)`. |
| store sync `destination_config.appName` | yes | The Heroku app a sync writes to (from the store's sync listing). |
| store sync `auto_sync_enabled` | no (default true) | When false, freshkey triggers the sync and owes the release. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET https://api.heroku.com/apps/{app}` with `Authorization: Bearer {token}`, `Accept: application/vnd.heroku+json; version=3` | `released_at` | `released_at` is documented only as "when app was released" and may be null; that only a successful release moves it is not documented. [Unverified] The `read` scope reads apps. Requests need the version 3 `Accept` header and a Bearer token. Any status but 200 fails. 30 s timeout; retried up to four times on 5xx, 429 (Heroku's rate-limit answer) and connection failures. | [1], [2], [3] |
| `GET https://api.heroku.com/apps/{app}/formation`, same headers (signal only, when the revoke is judged) | `type` | Lists the app's process types; a dyno whose type is not among them is a one-off. Any status but 200 fails. Same timeout and retries. | [2], [5] |
| `GET https://api.heroku.com/apps/{app}/dynos`, same headers (signal only, when the revoke is judged) | `name`, `type`, `created_at` | `created_at` is when the dyno booted. A 206 (a partial page) or any other status but 200 fails rather than judge an incomplete list. Same timeout and retries. | [2], [5] |

The destination also triggers the sync through the store (`trigger_sync`) and reads sync records (`destination`, `destination_config.appName`, `auto_sync_enabled`, `name`). Those calls belong to the store's record. A trigger that failed before it was sent, or with a 429, is raised; one that timed out or got a 5xx may have applied, so the code goes on to read the sync.

## Minimum permissions

```text
Heroku OAuth authorization with the `read` scope, which reads apps, their formation and
dynos but not config vars [3], for an account that can see each app. The code makes no Heroku write call.
Store identity: read on the deploy_signals.heroku_token location, and the store
permission to trigger the app's sync.
```

## Known limits

- The code reads `released_at`, never the release list. A failed or pending release is not visible: assuming `released_at` moves only on a successful release [Unverified], freshkey sees only that no newer one exists, and waits until `deploy_timeout_s` ends.
- More than one sync for an app fails the owed release.
- The window triggers and health-checks only destinations reached by syncs in the production environment (`prod_environment`, default `prod`).
- No direct Heroku config write: the store's sync is the only writer.

## Sources

1. Heroku, [Platform API JSON schema](https://api.heroku.com/schema) (`app.released_at`, release `status` values), read 2026-11-13.
2. Heroku, [Platform API Reference](https://devcenter.heroku.com/articles/platform-api-reference) (Accept header, Bearer auth, rate limits and 429), read 2026-11-13.
3. Heroku, [OAuth](https://devcenter.heroku.com/articles/oauth) (scopes), read 2026-11-13.
4. Heroku, [Releases](https://devcenter.heroku.com/articles/releases) (config var changes create a release), read 2026-11-13.
5. Heroku, [One-Off Dynos](https://devcenter.heroku.com/articles/one-off-dynos) and [Heroku Scheduler](https://devcenter.heroku.com/articles/scheduler) (Scheduler jobs run as one-off dynos), and the Platform API's dyno and formation lists, read 2026-12-06.
