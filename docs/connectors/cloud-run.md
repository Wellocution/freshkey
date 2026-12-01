# cloud-run (consumer and deploy signal)

Tier: documented. Entry points: `freshkey.consumers` `cloud-run-revision`; `freshkey.signals` `cloud_run`. Extra: none (the `gcloud` CLI must be on PATH). Code: `src/freshkey/consumers/cloud_run.py`, `src/freshkey/cutover.py` (`Signals.cloud_run_serving_revisions`, `Signals.cloud_run_zero_instances`, `Signals.secret_manager_latest_version`).

The `cloud-run-revision` pickup builds a new no-traffic revision of the serving image that pins the rotated Secret Manager versions by number, checks it is ready and otherwise identical to the serving revision, routes all traffic to it by name, and later proves old revisions have drained. The `cloud_run` signal says a service is cut over once every revision that serves traffic was created after the store write (or after the newest Secret Manager version, when the signal names a secret). The one rule: the service must have one container, no tagged traffic, and exactly one revision at 100% before a pickup starts.

## Settings

Installation config, read through `installation.consumer_settings("cloud_run")` (the `consumers.cloud_run` block) and `cutover.deploy_signal` (the `deploy_signals` block):

```yaml
consumers:
  cloud_run:
    serving_tag: keep-{service}-{region}
deploy_signals:
  gcp_project: acme-prod
  gcp_region: us-central1
```

Registry, a `pickups` item and a `signals` item:

```yaml
pickups:
  - kind: cloud-run-revision
    sources: [prod:/acme-api:API_KEY, prod:/acme-api:API_KEY_PREVIOUS]
    project: acme-prod
    region: us-central1
    service: acme-api
    bindings:
      "prod:/acme-api:API_KEY": API_KEY=acme-api-credential
      "prod:/acme-api:API_KEY_PREVIOUS": API_KEY_PREVIOUS=acme-api-credential-previous
signals:
  - kind: cloud_run
    service: acme-api
    project: acme-prod
    region: us-central1
    secret: acme-api-credential
```

| Key | Required | Meaning |
| --- | --- | --- |
| `consumers.cloud_run.serving_tag` | no | Docker tag template with `{service}` and `{region}`. When set, the pickup adds it to the serving image so a registry cleanup policy can spare it; without it the pickup tags nothing and needs no Artifact Registry role. |
| `deploy_signals.gcp_project` | signal without `project` | Default project for a `cloud_run` signal. |
| `deploy_signals.gcp_region` | signal without `region` | Default region for a `cloud_run` signal. |
| pickup `project`, `region`, `service` | yes | The Cloud Run service. |
| pickup `bindings` | yes | A map from every source to `ENV_VAR=SECRET_MANAGER_NAME`. A source whose value is empty removes its variable, and only when both the variable and the source key end in `_PREVIOUS`. |
| signal `service` | yes | The service name. |
| signal `project`, `region` | no | Override the `deploy_signals` defaults. |
| signal `secret` | no | A Secret Manager secret whose newest enabled version must postdate the write; that version's time becomes the floor. |

## API calls

All CLI calls run with `--project {project} --region {region}` where they apply. Reads (`describe`, `list`, `secrets versions access`) are retried up to four times on transient stderr (429, 5xx, `UNAVAILABLE` and similar) within 60 s; writes are not retried. A `describe` has a 120 s timeout; other calls 1800 s.

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `gcloud secrets versions list {name} --project {p} --filter=state=ENABLED --sort-by=~createTime --limit=1 --format=json` | `[0].name` (trailing number) | The first row is the newest enabled version: gcloud sorts, then filters, then limits, and `~` sorts descending [2]. The version number is the last segment of `name` [4]. Polled every 5 s for up to 300 s until the store's sync has delivered the value. | code, [2], [4] |
| `gcloud secrets versions access {n} --secret {name} --project {p}` | stdout | Writes the version's data to stdout as UTF-8 [3], compared with the expected value. That nothing is added to it is [Unverified]; if something were, the comparison would fail closed and the poll would time out. | code, [3] |
| `gcloud secrets versions list {name} --project {p} --sort-by=~createTime --limit=1 --format=json` | `[0].name`, `[0].state` | Newest version of any state (descending `createTime`, limit 1 [2]); used only when its `state` is `ENABLED` [4]. | code, [2], [4] |
| `gcloud secrets versions list {name} --project {p} --filter=createTime<={receipt ts} --sort-by=~createTime --limit=1 --format=json` | `[0].name`, `[0].state` | The newest version created by the receipt time, filtered on `createTime` [2]; used only when its `state` is `ENABLED` [4]. It stands for the pin of a pickup revision that binds `latest` (a CI revision the pickup took as its receipt), so a later revision is judged against that version. | code, [2], [4] |
| `gcloud secrets versions describe {n} --secret {name} --project {p} --format=json` | `state` | The serving revision's pinned version is re-pinned onto a template that reads `latest` only when its `state` is `ENABLED` [4]. | code, [4] |
| `gcloud run services describe {service} --format=json` | `spec.template.spec.containers[0].env[]`, `spec.template.spec.volumes`, `status.traffic[].revisionName`, `percent`, `tag`, `status.latestReadyRevisionName`, `status.conditions[].type`, `status`, `message`, `lastTransitionTime` | Traffic rows with a nonzero `percent` are where requests go: `status.traffic` always names revisions and `percent` defaults to zero [5][6]. `RoutesReady` is `True` when the route is ready [5]. That `False` with a failed-start `message` means the route names a dead revision is [Unverified]: the docs call `message` human readable and `reason` the stable field for error handling [7]. | code, [5], [6], [7] |
| `gcloud run revisions describe {revision} --format=json` | `status.imageDigest`, `status.conditions[]`, `spec.containers[0]`, `spec.volumes`, `metadata.creationTimestamp` | `imageDigest` is the digest resolved when the revision was created [8], in the `image@sha256:...` form the deploy guide shows [9]. A ready revision has condition `Ready` `True` [7]. | code, [7], [8], [9] |
| `gcloud artifacts docker tags add {digest} {image}:{tag} --quiet` | exit status | Tags the serving image; only with `serving_tag` set. A tag already in use moves to the newly tagged image [16]. The docs name `roles/artifactregistry.writer` for tagging [16], which lacks `tags.delete` [1]; a tag move is refused without `artifactregistry.tags.delete`, so the record asks for create, update and delete. [Unverified] which of the two holds. | code, [1], [16] |
| `gcloud run services update {service} --update-secrets ... --remove-secrets ... --update-env-vars ... --remove-env-vars ... --image {digest} --revision-suffix rot-{12 hex} --no-traffic --format=json --quiet` | `status.latestCreatedRevisionName` | Builds from the service template, the spec for the next revision [5]; the new revision is named `{service}-{suffix}` [10]. | code, [5], [10] |
| `gcloud run services update-traffic {service} --to-revisions {revision}=100 --format=json --quiet` | exit status | A failed call leaves traffic where it was, but can also fail after the change applied, so the service is re-read. The call is tried up to 3 times, 30 s apart, while only the old and new revisions hold traffic. Stderr containing, in any case, `container failed to start`, `user-provided container failed`, `user provided container failed` or `container failed to become healthy` means the revision never started. [Unverified]: the reference does not say what a failed call leaves [11]; the troubleshooting guide shows failed starts worded `Container failed to start` and `The user provided container failed to start` [12], both covered. | code, [11], [12] |
| `GET https://monitoring.googleapis.com/v3/projects/{project}/timeSeries` with filter `metric.type="run.googleapis.com/container/instance_count"`, `resource.type="cloud_run_revision"`, service and location labels, and `view=FULL` | `timeSeries[].resource.labels.revision_name`, `points[].interval.endTime`, `points[].value.int64Value`, `nextPageToken` | Counts are sampled every 60 s and visible within 120 s [13], split by `state` (`active`, `idle`) [13]; `service_name` and `location` are labels of `cloud_run_revision` [14]. The list returns only series with points in the interval [15], so an old revision with no series reported no sample; that this means no instances is [Unverified]. The serving revision must have a series for the read to count. `view` is required [15]. A token from `gcloud auth print-access-token`. | code, [13], [14], [15] |

The `cloud_run` signal calls `services describe`, then `revisions describe` for each serving revision (reading `metadata.creationTimestamp`), and with `secret` the `--filter state=ENABLED` versions list (reading `createTime`).

## Minimum permissions

```text
On each Cloud Run service (project/region/service):
  roles/run.developer
On the service's runtime service account:
  roles/iam.serviceAccountUser
On each bound Secret Manager secret:
  roles/secretmanager.secretAccessor
  roles/secretmanager.viewer
On the project:
  roles/run.viewer
  roles/monitoring.viewer
  roles/logging.viewer        (diagnose a revision that failed its startup probe)
Only with consumers.cloud_run.serving_tag set, on the Artifact Registry repository holding the serving image:
  roles/artifactregistry.reader
  a custom role with artifactregistry.tags.create, artifactregistry.tags.update and artifactregistry.tags.delete
```

The first seven roles are what the consumer's own `permissions()` declares. The Artifact Registry roles are not: the repository is read from the serving image at run time, so grant them by hand when you set `serving_tag`. `roles/artifactregistry.writer` lacks `tags.delete`, and `roles/artifactregistry.repoAdmin` has it but can also delete images [1].

## Known limits

- One container per service. Multi-container services are refused.
- Tagged revision URLs are refused, before a pickup and at verification.
- A service whose template has drifted from the serving revision (another image, other env, volumes or settings) is refused, except a variable the template binds to `latest` of the same secret whose serving pin is still enabled: the pickup keeps the serving pin, and a newer version is delivered by its own credential's pickup. When the template is one of the consumer's own pickup revisions (`<service>-rot-<12 hex>`) that a build of another image took the traffic from, its secret pins are replaced by the serving revision's; other drift there is still refused.
- One process runs one pickup per service at a time, from planning to cutover; pickups on other services run beside it. Two processes are not coordinated.
- Only the release variables `COMMIT_SHA` and `SENTRY_RELEASE` are copied from the serving revision when they are plain values. These names are fixed in the code.
- The Monitoring read is one page. A response with `nextPageToken` counts as not drained.
- Drain is required only until one hour after traffic moved, and only when a source is in the production environment (`prod_environment`, default `prod`). Verification waits at least 7 minutes after the receipt for metrics to arrive.
- The pickup plans up to 3 times while the service keeps changing, then fails.
- The `gcloud` CLI runs with the caller's own login and environment.

## Sources

1. Google Cloud, [Artifact Registry roles and permissions](https://cloud.google.com/iam/docs/roles-permissions/artifactregistry) (the tag permissions each predefined role holds), read 2026-11-13.
2. Google Cloud, [gcloud secrets versions list](https://docs.cloud.google.com/sdk/gcloud/reference/secrets/versions/list) (order of sort, filter and limit; `~` for descending), read 2026-11-13.
3. Google Cloud, [gcloud secrets versions access](https://docs.cloud.google.com/sdk/gcloud/reference/secrets/versions/access) (output to stdout as UTF-8, binary caveat), read 2026-11-13.
4. Google Cloud, [REST Resource: projects.secrets.versions](https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets.versions) (version `name` format, `state` values, `createTime`), read 2026-11-13.
5. Google Cloud, [REST Resource: namespaces.services](https://docs.cloud.google.com/run/docs/reference/rest/v1/namespaces.services) (template, `status.traffic`, `latestCreatedRevisionName`, service condition types), read 2026-11-13.
6. Google Cloud, [TrafficTarget](https://docs.cloud.google.com/run/docs/reference/rest/v1/TrafficTarget) (`revisionName`, `percent` default, `tag`), read 2026-11-13.
7. Google Cloud, [Condition](https://docs.cloud.google.com/run/docs/reference/rest/v1/Condition) (`Ready`, status values, `message` and `reason`, `lastTransitionTime` format), read 2026-11-13.
8. Google Cloud, [REST Resource: namespaces.revisions](https://docs.cloud.google.com/run/docs/reference/rest/v1/namespaces.revisions) (`imageDigest`, revision conditions), read 2026-11-13.
9. Google Cloud, [Deploy container images to Cloud Run services](https://docs.cloud.google.com/run/docs/deploying) (a tag resolves to a digest; the `@sha256:` form), read 2026-11-13.
10. Google Cloud, [gcloud run services update](https://docs.cloud.google.com/sdk/gcloud/reference/run/services/update) (`--revision-suffix` naming, `--no-traffic`, secret and env flags), read 2026-11-13.
11. Google Cloud, [gcloud run services update-traffic](https://docs.cloud.google.com/sdk/gcloud/reference/run/services/update-traffic) (`--to-revisions`, waits unless `--async`), read 2026-11-13.
12. Google Cloud, [Troubleshoot Cloud Run issues](https://docs.cloud.google.com/run/docs/troubleshooting) (failed-start error wording), read 2026-11-13.
13. Google Cloud, [Google Cloud metrics: P through Z](https://docs.cloud.google.com/monitoring/api/metrics_gcp_p_z) (`run.googleapis.com/container/instance_count`: sampling, visibility delay, `state` label), read 2026-11-13.
14. Google Cloud, [Monitored resource types](https://docs.cloud.google.com/monitoring/api/resources) (`cloud_run_revision` labels), read 2026-11-13.
15. Google Cloud, [Method: projects.timeSeries.list](https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.timeSeries/list) (filter, which series an interval returns, required `view`, page size), read 2026-11-13.
16. Google Cloud, [Manage images](https://docs.cloud.google.com/artifact-registry/docs/docker/manage-images) (a tag in use moves to the newly tagged image; the role each image task needs), read 2026-11-13.

Claims still marked [Unverified] are not stated in the documentation listed.
