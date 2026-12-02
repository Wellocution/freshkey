# render (sync destination and deploy signal)

Tier: documented. Entry points: `freshkey.destinations` `render`; `freshkey.signals` `render`. Extra: none. Code: `src/freshkey/consumers/render.py`, `src/freshkey/cutover.py` (`Signals._render`, `_render_post`, `render_service_name`, `render_service_id`, `render_trigger_deploy`, `render_deploy_status`, `render_pull_failed`, `render_latest_deploy`, `render_live_deploy`).

A Render service that receives secrets through a store sync. When the sync redeploys on its own (`auto_redeploy`), freshkey only checks the live deploy. When it does not, freshkey owes the service a deploy and triggers one through the Render API after the sync lands, then waits for it to go live. The `render` signal says a named service is cut over once its live deploy was created after the store write. The one rule: a signal names a service by its name, and exactly one Render service may carry that name.

## Settings

Installation config, read through `cutover.deploy_signal` (the `deploy_signals` block) and the window's `deploy_checks` block:

```yaml
deploy_signals:
  render_token: prod:/deploys/render:RENDER_API_KEY
deploy_checks:
  health:
    render:
      acme-api: https://api.acme.example/healthz
  deploy_timeout_s: 1200
  health_timeout_s: 300
  sync_timeout_s: 300
```

Registry, a `signals` item (or a consumer item of kind `render`, which signals itself):

```yaml
signals:
  - kind: render
    service: acme-api
```

The `paths.step_targets` file may list `manual_render_syncs`, the syncs triggered by hand, for window planning.

| Key | Required | Meaning |
| --- | --- | --- |
| `deploy_signals.render_token` | yes | Store location of the Render API key, sent as a Bearer token. |
| `deploy_checks.health.render.<service name>` | no | A URL that must return 200 after a deploy. Keyed by the service's Render name. |
| `deploy_checks.deploy_timeout_s` | no (default 300) | How long to wait for a triggered deploy, or a sync's own deploy, to appear and settle. |
| `deploy_checks.health_timeout_s` | no (default 300) | How long to wait for a health URL to return 200. |
| `deploy_checks.sync_timeout_s` | no (default 300) | How long to wait for the sync to land before deploying. |
| signal `service` | yes | The Render service name. |
| store sync `destination_config.serviceId` | yes | The Render service id a sync writes to (from the store's sync listing). |
| store sync `auto_redeploy` | no | When true the sync's own deploy counts and nothing is owed. |

## API calls

All calls go to `https://api.render.com/v1` with `Authorization: Bearer {token}` and `Accept: application/json`. GETs have a 30 s timeout and are retried up to four times on 5xx, 429 and connection failures; any status but 200 fails. The POST is sent once.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET /services?name={name}&limit=20` | `[].service.id`, `[].service.name` | A list of `{service, cursor}`. Whether `name` matches exactly or by substring is not documented; the code keeps exact matches from one page of 20 (`limit` allows up to 100). [Unverified] | [1], [3] |
| `GET /services/{id}` | `name` | The service object; `name` is required. | [1] |
| `GET /services/{id}/deploys?limit=1` | `[0].deploy.id`, `status`, `createdAt`, `trigger` | A list of `{deploy, cursor}`; only `id` is required in a deploy. Newest first is not documented: the pagination page states no order. [Unverified] | [1], [3] |
| `GET /services/{id}/deploys?status=live&limit=1` | `[0].deploy.status`, `createdAt`, `trigger` | Filtered to `live`, so a newer deploy still building is not returned. `api` is a documented `trigger` value; that an API-triggered deploy carries it, and newest-first order, are not documented. [Unverified] | [1] |
| `POST /services/{id}/deploys` body `{}` | `id` | Answers 201 with the new deploy, or 202 `Queued` with no documented body; under the Wait overlapping deploy policy a deploy that overlaps a running one is queued. A 201 returns its `id`. A 202, or a transient failure (a POST whose response timed out may still have created the deploy), returns the newest deploy created no more than 5 s before the POST; a 202 with no such deploy fails. An empty body defaults to `deployMode: build_and_deploy`, and a new deploy picks up environment changes; which commit or image an empty body builds, and that a POST is not idempotent, are not documented. [Unverified] | [1], [2], [5] |
| `GET /services/{id}/deploys/{deploy_id}` | `status` | `status` is one of `created`, `queued`, `build_in_progress`, `update_in_progress`, `pre_deploy_in_progress`, `live`, `deactivated`, `build_failed`, `update_failed`, `canceled`, `pre_deploy_failed`. The first five are treated as in progress and `live` as the only success; Render does not mark which statuses are final. [Unverified] | [1] |
| `GET /services/{id}/events?limit=100` | `[].event.type`, `timestamp`, `details.deployId` | A list of `{event, cursor}`; `type`, `timestamp` and `details` are required. `deploy_started` and `deploy_ended` details carry `deployId`; `image_pull_failed` details carry only `message` and `imageURL`, so a pull failure is tied to the failed deploy whose start and end events enclose it, and that deploy is deployed once more. That a pull failure always falls inside its deploy's span, and newest-first order, are not documented. An unreadable page, or a span not on it, means no retry. [Unverified] | [1], [3] |

The destination also reads the store's sync records (`destination`, `destination_config.serviceId`, `auto_redeploy`, `status` `succeeded`, `last_synced_at`, `name`). Those calls belong to the store's record.

## Minimum permissions

```text
Render API key for the workspace that owns the services. Scoped keys (early access)
can be limited to one workspace with Services: Read and Deploys: Read and Run [4];
which permission covers listing service events is not documented. [Unverified]
The code lists and reads services, lists and reads deploys, lists service events, and creates deploys.
Store identity: read on the deploy_signals.render_token location.
```

## Known limits

- A service name that matches zero or more than one service fails the signal.
- A sync with `auto_redeploy` counts an API deploy created up to 30 s before the sync's `lastSyncedAt` stamp, since the sync deploys just before stamping.
- The window redeploys and health-checks only destinations reached by syncs in the production environment (`prod_environment`, default `prod`).
- Owed deploys of non-prod writes are triggered and not awaited.
- No pagination: the name lookup reads one page of 20.

## Sources

1. Render, [Render Public API OpenAPI description](https://api-docs.render.com/openapi/render-public-api-1.json) (list and retrieve services, list, trigger and retrieve deploys; `deploy` and `deployStatus` schemas), read 2026-11-13; list events and the `serviceEventWithCursor` details, read 2026-12-02.
2. Render, [Trigger deploy](https://api-docs.render.com/reference/create-deploy) (body defaults, 201 and 202 responses), read 2026-11-13.
3. Render, [Pagination](https://api-docs.render.com/reference/pagination) (`limit`, `cursor`, no stated order), read 2026-11-13.
4. Render, [Scoped API keys](https://render.com/docs/scoped-api-keys) (early access, one workspace, Services and Deploys permissions), read 2026-11-13.
5. Render, [Deploying on Render](https://render.com/docs/deploys) and [changelog: wait for an in-progress deploy](https://render.com/changelog/wait-for-an-in-progress-service-deploy-to-finish-before-starting-a-new-one) (overlapping deploy policy; environment changes need a deploy), read 2026-11-13.
