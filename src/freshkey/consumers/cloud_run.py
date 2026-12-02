# SPDX-License-Identifier: FSL-1.1-ALv2
"""Cloud Run pickups (`cloud-run-revision`): a new revision pinning the rotated Secret Manager versions, cut over and
drained before its receipt counts."""

import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from .. import installation, pickup, shared_reads
from ..interfaces import Consumer, Observed
from ..model import Location
from ..permissions import Permissions
from ..providers.base import retry_until
from ..secret import RotationError

# Cloud Run's maximum request timeout: an old revision's last request has ended this long after traffic left it, so
# zero old instances is required only until then (an idle old instance can outlive its traffic by hours).
CLOUD_RUN_DRAIN = timedelta(hours=1)
# Instance counts are sampled each minute and visible within 2 minutes of a sample (Cloud Monitoring metrics list), and
# an old revision with no series reads as zero, so a receipt this old has had every still-running old instance
# reported; 7 minutes leaves 4 minutes of margin over that 3.
# Old revisions report explicit zero within about 15 minutes of their pickups.
CLOUD_RUN_METRIC_LAG = timedelta(minutes=7)
# Cloud Run can reject a cutover to a Ready revision and accept the same call minutes later.
TRAFFIC_ATTEMPTS = 3
TRAFFIC_RETRY_PAUSE_S = 30
# Cloud Run starts a revision's first container only at cutover, and a start can die with the same config healthy
# on the next revision. Retrying the call cannot help: that revision never starts again.
# A crash, or a startup probe that ran out of attempts.
FAILED_STARTS = (
    "container failed to start",
    "user-provided container failed",
    "user provided container failed",
    "container failed to become healthy",
)
PLAN_ATTEMPTS = 3
# A no-traffic revision can still report Ready=Unknown when the update returns.
READY_WAIT_S = 300


class CloudRunRevision(Consumer):
    """A new Cloud Run revision pinning the rotated Secret Manager versions."""

    required = ("project", "region", "service", "bindings")
    # gcloud peaked at 165 MB on a `run services describe --help` (macOS); a real deploy loads more.
    memory_mb = 320
    deploys_in_deliver = True
    shares_runs = True
    drain = CLOUD_RUN_DRAIN
    # Two of one credential's targets on one service stay two revisions; only different credentials' writes share one.
    merges_own_targets = False

    def validate(self, target):
        sources = target["sources"]
        if not isinstance(target["bindings"], dict) or set(target["bindings"]) != set(
            sources
        ):
            raise RotationError("Cloud Run bindings must cover every source")
        for binding in target["bindings"].values():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_-]+", binding):
                raise RotationError("Cloud Run binding must be ENV=SECRET_MANAGER_NAME")

    def resources(self, target):
        return {
            (
                "cloud-run-revision",
                target["project"],
                target["region"],
                target["service"],
            )
        }

    def merge_key(self, target):
        return (target["kind"], target["project"], target["region"], target["service"])

    def merged(self, merged, group):
        bindings = {}
        for target in group:
            for source, binding in target["bindings"].items():
                if bindings.setdefault(source, binding) != binding:
                    raise RotationError(
                        "shared Cloud Run pickup binds one source two ways"
                    )
        variables = [binding.split("=", 1)[0] for binding in bindings.values()]
        if len(set(variables)) != len(variables):
            raise RotationError(
                "shared Cloud Run pickup binds one variable from two sources"
            )
        merged["bindings"] = bindings
        return merged

    def delivers(self, shared, target):
        return target["bindings"].items() <= shared["bindings"].items()

    def permissions(self, target):
        project = target["project"]
        service = f"{project}/{target['region']}/{target['service']}"
        roles = {
            ("run", service, "roles/run.developer"),
            ("run-identity", service, "roles/iam.serviceAccountUser"),
        }
        for binding in target["bindings"].values():
            secret = f"{project}/{binding.split('=', 1)[1]}"
            roles |= {
                ("secret", secret, "roles/secretmanager.secretAccessor"),
                ("secret", secret, "roles/secretmanager.viewer"),
            }
        return Permissions(
            clis={"gcloud"},
            gcp_pickup_roles=roles,
            gcp_project_roles={
                (project, "roles/run.viewer"),
                (project, "roles/monitoring.viewer"),
                # A pickup whose new revision fails its startup probe is diagnosed from that revision's logs.
                (project, "roles/logging.viewer"),
            },
        )

    def deliver(self, ctx, credential, target, values, guard):
        return _cloud_run(target, values, guard)

    def verify(self, target, since, receipt, infisical, signals, drain):
        from ..cutover import AllRevisionsBut, parse_time

        result = receipt["pickup_result"]
        receipt_at = parse_time(receipt["ts"])
        service = cloud_run_describe(
            "services", target["service"], target["project"], target["region"]
        )
        if any(row.get("tag") for row in service["status"].get("traffic", [])):
            return Observed(
                "Cloud Run has tagged revision URLs outside the pickup contract"
            )
        revisions = signals.cloud_run_serving_revisions(
            target["service"], target["region"], target["project"]
        )
        if len(revisions) != 1:
            return Observed("Cloud Run traffic differs from pickup revision")
        [(serving, serving_created)] = revisions.items()
        old = AllRevisionsBut(frozenset({result["revision"]}))
        if serving != result["revision"]:
            if refusal := _successor_refusal(
                target, result["revision"], serving, serving_created, receipt_at
            ):
                return Observed(refusal)
            old = AllRevisionsBut(frozenset({serving, result["revision"]}))
        # Outside the production environment the pickup revision serving all traffic is enough.
        if drain and not pickup.nonprod(target):
            now = datetime.now(timezone.utc)
            if now < receipt_at + CLOUD_RUN_METRIC_LAG:
                return Observed(
                    "Cloud Run instance metrics may not yet show old revisions' in-flight requests (seven minutes)"
                )
            routed_at = _routes_ready_at(service)
            drained = bool(routed_at) and now >= (
                max(receipt_at, routed_at) + CLOUD_RUN_DRAIN
            )
            if not drained and not signals.cloud_run_zero_instances(
                target, old, receipt_at, serving
            ):
                return Observed(
                    "Cloud Run old revisions still report instances, or the serving revision has no instance metric"
                )
        return Observed()

    def duration_class(self, target):
        return "cloud-run-revision"


CLOUD_RUN_REVISION = CloudRunRevision()


def _cloud_secret_version(project, name, expected):
    versions = pickup._cli(
        [
            "gcloud",
            "secrets",
            "versions",
            "list",
            name,
            "--project",
            project,
            "--filter=state=ENABLED",
            "--sort-by=~createTime",
            "--limit=1",
            "--format=json",
        ]
    )
    if not versions:
        return None
    number = versions[0]["name"].rsplit("/", 1)[1]
    if not number.isdigit():
        raise RotationError("Secret Manager returned no numeric version")
    delivered = pickup._cli(
        [
            "gcloud",
            "secrets",
            "versions",
            "access",
            number,
            "--secret",
            name,
            "--project",
            project,
        ],
        expect_json=False,
        capture_value=True,
    )
    return number if delivered == expected.reveal() else None


RELEASE_ENV = ("COMMIT_SHA", "SENTRY_RELEASE")


def _serving_release_flags(service, serving):
    # Another deployer can leave the template on a newer build; the pickup redeploys
    # the serving image, so it must carry the serving revision's release labels.
    def plain(containers):
        return {
            e["name"]: e.get("value", "")
            for e in containers[0].get("env", [])
            if e["name"] in RELEASE_ENV and "valueFrom" not in e
        }

    template = plain(service["spec"]["template"]["spec"]["containers"])
    served = plain(serving["spec"]["containers"])
    flags = []
    if served:
        flags += ["--update-env-vars", ",".join(f"{k}={v}" for k, v in served.items())]
    stale = [name for name in template if name not in served]
    if stale:
        flags += ["--remove-env-vars", ",".join(stale)]
    return flags


def _template_drift(service, serving, rotated):
    # gcloud run services update builds from the template, which another deployer
    # may have rewritten for a newer image than the one served.
    template = service["spec"]["template"]["spec"]
    template_env = {e["name"]: e for e in template["containers"][0].get("env", [])}
    served_env = {e["name"]: e for e in serving["spec"]["containers"][0].get("env", [])}
    drift = [
        name
        for name in {**served_env, **template_env}
        if name not in rotated
        and not (name in RELEASE_ENV and "valueFrom" not in served_env.get(name, {}))
        and template_env.get(name) != served_env.get(name)
    ]
    # Image is overridden with the serving digest; every other field the update
    # inherits must equal the serving revision's, whichever side has it. Cloud Run
    # names a nameless template's container '<service>-1' on the revision.
    served_container, kept_container = (
        serving["spec"]["containers"][0],
        template["containers"][0],
    )
    for prefix, served, kept, own in (
        ("", serving["spec"], template, ("containers", "volumes")),
        (
            "containers:",
            served_container,
            kept_container,
            ("image", "env", "volumeMounts", "name"),
        ),
    ):
        drift += [
            prefix + field
            for field in {**served, **kept}
            if field not in own and served.get(field) != kept.get(field)
        ]
    for field, served, kept in (
        ("volumes", serving["spec"], template),
        ("volumeMounts", served_container, kept_container),
    ):
        rows, kept_rows = served.get(field, []), kept.get(field, [])
        drift += dict.fromkeys(
            f"{field}:{row.get('name')}"
            for row in rows + kept_rows
            if (row in rows) != (row in kept_rows)
        )
    return drift


def _newest_secret_version(project, name, at=None):
    versions = pickup._cli(
        [
            "gcloud",
            "secrets",
            "versions",
            "list",
            name,
            "--project",
            project,
            *([f"--filter=createTime<={at.isoformat()}"] if at else []),
            "--sort-by=~createTime",
            "--limit=1",
            "--format=json",
        ]
    )
    if not versions or versions[0].get("state") != "ENABLED":
        return None
    return versions[0]["name"].rsplit("/", 1)[1]


def _secret_version_enabled(project, name, version):
    described = pickup._cli(
        [
            "gcloud",
            "secrets",
            "versions",
            "describe",
            version,
            "--secret",
            name,
            "--project",
            project,
            "--format=json",
        ]
    )
    return described.get("state") == "ENABLED"


def _serving_pins_behind_latest(project, service, serving, drift):
    """Drifted variables the pickup can re-pin to the serving revision's version instead of refusing: another deployer's
    template reads `latest` of the same secret the serving revision pins, and that pin is still enabled, so the pickup
    revision serves what the serving one does. A newer version is another credential's write, which its own pickup
    delivers. A disabled pin leaves the drift in place."""
    template = {
        e["name"]: e
        for e in service["spec"]["template"]["spec"]["containers"][0].get("env", [])
    }
    served = {e["name"]: e for e in serving["spec"]["containers"][0].get("env", [])}
    repins = {}
    for name in drift:
        ref = (served.get(name) or {}).get("valueFrom", {}).get("secretKeyRef")
        if not ref or "/" in ref["name"] or not ref["key"].isdigit():
            continue
        latest = {
            **served[name],
            "valueFrom": {"secretKeyRef": {**ref, "key": "latest"}},
        }
        if template.get(name) == latest and _secret_version_enabled(
            project, ref["name"], ref["key"]
        ):
            repins[name] = f"{name}={ref['name']}:{ref['key']}"
    return repins


def _abandoned_pickup(target, service, serving_name):
    """Whether the template is a pickup revision of ours that never took the traffic: its start failed at cutover
    (`_FailedStart`) or a newer build took the traffic from it (`_Superseded`). No one else's change waits in it, so
    the serving revision's secrets replace its own, whichever credential plans next."""
    created = service["status"].get("latestCreatedRevisionName") or ""
    return (
        re.fullmatch(re.escape(target["service"]) + r"-rot-[0-9a-f]{12}", created) is not None
        and created != serving_name
    )


def _serving_secrets(service, serving, drift):
    """(pins, removals) that put each drifted secret variable back as the serving revision has it."""
    template = {
        e["name"]: e
        for e in service["spec"]["template"]["spec"]["containers"][0].get("env", [])
    }
    served = {e["name"]: e for e in serving["spec"]["containers"][0].get("env", [])}
    pins, removals = {}, []
    for name in drift:
        ref = (served.get(name) or {}).get("valueFrom", {}).get("secretKeyRef")
        if ref and "/" not in ref["name"]:
            pins[name] = f"{name}={ref['name']}:{ref['key']}"
        elif name not in served and "secretKeyRef" in (template.get(name) or {}).get("valueFrom", {}):
            removals.append(name)
    return pins, removals


def _serving_traffic(service):
    return [
        (row.get("revisionName"), row["percent"], row.get("tag"))
        for row in service["status"].get("traffic", [])
        if row.get("percent", 0)
    ]


def _keep_serving_image(target, serving):
    """With `consumers.cloud_run.serving_tag` set, every rotation tags the serving image it rebuilds from, so a registry
    cleanup policy that spares that tag cannot delete an image a service still runs."""
    template = (installation.settings().get("consumers") or {}).get("cloud_run", {}).get("serving_tag")
    if not template:
        return
    image = serving["status"]["imageDigest"]
    tag = template.format(service=target["service"], region=target["region"])
    pickup._cli(
        [
            "gcloud",
            "artifacts",
            "docker",
            "tags",
            "add",
            image,
            f"{image.split('@', 1)[0]}:{tag}",
            "--quiet",
        ],
        expect_json=False,
    )


def _plan_update(target, current, bindings, removed):
    """The serving revision and the `services update` flags that redeploy it with the rotated secrets."""
    if len(current["spec"]["template"]["spec"]["containers"]) != 1:
        raise RotationError("Cloud Run pickup requires a single-container service")
    if any(row.get("tag") for row in current["status"].get("traffic", [])):
        raise RotationError(
            "Cloud Run tagged revisions require explicit migration before pickup"
        )
    traffic = _serving_traffic(current)
    if len(traffic) != 1 or traffic[0][1] != 100 or not traffic[0][0]:
        raise RotationError("Cloud Run pickup requires one pinned serving revision")
    serving_name = traffic[0][0]
    serving = pickup._cli(
        [
            "gcloud",
            "run",
            "revisions",
            "describe",
            serving_name,
            *_cloud_flags(target),
            "--format=json",
        ]
    )
    image = serving["status"]["imageDigest"]
    if "@sha256:" not in image:
        raise RotationError("Cloud Run serving image has no immutable digest")
    rotated = {binding.split("=", 1)[0] for binding in target["bindings"].values()}
    drift = _template_drift(current, serving, rotated)
    repins = _serving_pins_behind_latest(target["project"], current, serving, drift)
    if _abandoned_pickup(target, current, serving_name):
        pins, dropped = _serving_secrets(current, serving, drift)
        repins |= pins
        removed = [*removed, *dropped]
    if drift := [name for name in drift if name not in repins and name not in removed]:
        raise RotationError(
            "Cloud Run template has drifted from the serving revision: "
            + ", ".join(drift)
        )
    flags = []
    if updated := [*bindings, *repins.values()]:
        flags += ["--update-secrets", ",".join(updated)]
    if removed:
        flags += ["--remove-secrets", ",".join(removed)]
    flags += _serving_release_flags(current, serving)
    return serving_name, serving, [*flags, "--image", image]


def _cloud_run(target, values, guard=lambda: None):
    flags = _cloud_flags(target)
    describe = [
        "gcloud",
        "run",
        "services",
        "describe",
        target["service"],
        *flags,
        "--format=json",
    ]
    bindings = []
    removed = []
    for source, binding in target["bindings"].items():
        variable, name = binding.split("=", 1)
        if not values[source].reveal():
            if not variable.endswith("_PREVIOUS") or not Location.parse(
                source
            ).key.endswith("_PREVIOUS"):
                raise RotationError("only a PREVIOUS Cloud Run binding may be removed")
            removed.append(variable)
            continue
        number = retry_until(
            300,
            lambda: guard()
            or _cloud_secret_version(target["project"], name, values[source]),
            done=lambda version: version is not None,
        )
        if number is None:
            raise RotationError(
                "Secret Sync has not delivered the expected source value"
            )
        bindings.append(f"{binding}:{number}")
    with _service_lock(target):
        for attempt in range(PLAN_ATTEMPTS):
            if attempt:
                guard()
            serving_name, serving, update_flags = _settled_plan(
                target, describe, bindings, removed, guard
            )
            if attempt and _carries(target, serving, bindings, removed):
                return {"revision": serving_name}
            revision = _pickup_revision(target, serving, update_flags, guard)
            try:
                _cut_over(target, revision, serving_name, guard)
            except _Superseded:
                continue
            except _FailedStart:
                if attempt == PLAN_ATTEMPTS - 1:
                    raise
                continue
            return {"revision": revision}
    raise RotationError("Cloud Run traffic kept moving while the pickup cut over")


_SERVICE_LOCKS: dict[tuple, threading.Lock] = {}
_SERVICE_LOCKS_GUARD = threading.Lock()


def _service_lock(target):
    """One pickup per service from plan to cutover: two credentials' pickups planned against each other's in-flight
    revision see its new pins as template drift and stop."""
    with _SERVICE_LOCKS_GUARD:
        return _SERVICE_LOCKS.setdefault(
            (target["project"], target["region"], target["service"]), threading.Lock()
        )


def _failed_start(message):
    return any(phrase in message.lower() for phrase in FAILED_STARTS)


def _routes_to_dead_revision(service):
    return any(
        row.get("type") == "RoutesReady"
        and row.get("status") == "False"
        and _failed_start(row.get("message") or "")
        for row in service["status"].get("conditions", [])
    )


def _without_dead_route(target, describe, guard):
    """The service, once it can take a `services update`: after a failed start the route still names the dead revision,
    and every update fails until it stops. Run on each plan, so a window that stopped there heals in the next one.
    Status traffic is where requests really go, and each attempt reads it afresh, so a deploy that landed meanwhile
    keeps its traffic. The dead revision keeps the service not Ready until a new one is built, so gcloud fails the call
    that clears the route and only RoutesReady tells whether it cleared."""
    for attempt in range(1, TRAFFIC_ATTEMPTS + 1):
        service = pickup._cli(describe)
        traffic = _serving_traffic(service)
        if len(traffic) != 1 or not _routes_to_dead_revision(service):
            return service
        guard()
        try:
            _route_all(target, traffic[0][0])
        except RotationError:
            if not _routes_to_dead_revision(service := pickup._cli(describe)):
                return service
            if attempt == TRAFFIC_ATTEMPTS:
                raise
            time.sleep(TRAFFIC_RETRY_PAUSE_S)
            continue
        return pickup._cli(describe)


def _settled_plan(target, describe, bindings, removed, guard):
    """Planned after the Secret Sync wait, from the service as it is now: another deployer can rewrite the
    template at any time, so only a change between planning and the update is a reason to plan again."""
    for _ in range(PLAN_ATTEMPTS):
        current = _without_dead_route(target, describe, guard)
        serving_name, serving, update_flags = _plan_update(
            target, current, bindings, removed
        )
        settled = pickup._cli(describe)
        if settled["spec"]["template"] == current["spec"]["template"] and (
            _serving_traffic(settled) == _serving_traffic(current)
        ):
            return serving_name, serving, update_flags
    raise RotationError("Cloud Run service kept changing while the pickup planned")


def _carries(target, serving, bindings, removed):
    """Whether a revision that took the traffic already binds the rotated secrets, as a CI pin build can."""
    bound = _rotated_bindings(target, serving)
    for binding in bindings:
        variable, reference = binding.split("=", 1)
        name, number = reference.rsplit(":", 1)
        if bound[variable] != (name, number) and not (
            bound[variable] == (name, "latest")
            and _newest_secret_version(target["project"], name) == number
        ):
            return False
    return all(bound[variable] is None for variable in removed)


def _ready(revision: dict) -> dict:
    return next((row for row in revision["status"].get("conditions", []) if row.get("type") == "Ready"), {})


def _pickup_revision(target, serving, update_flags, guard):
    """A no-traffic revision of the serving image with the rotated secrets, ready and otherwise identical to it."""
    flags = _cloud_flags(target)
    _keep_serving_image(target, serving)
    guard()
    suffix = f"rot-{uuid.uuid4().hex[:12]}"
    service = pickup._cli(
        [
            "gcloud",
            "run",
            "services",
            "update",
            target["service"],
            *flags,
            *update_flags,
            "--revision-suffix",
            suffix,
            "--no-traffic",
            "--format=json",
            "--quiet",
        ]
    )
    revision = service["status"]["latestCreatedRevisionName"]
    if revision != f"{target['service']}-{suffix}":
        raise RotationError("Cloud Run pickup created an unexpected revision")
    created = retry_until(
        READY_WAIT_S,
        lambda: guard()
        or pickup._cli(["gcloud", "run", "revisions", "describe", revision, *flags, "--format=json"]),
        done=lambda described: _ready(described).get("status") in ("True", "False"),
    )
    ready = _ready(created)
    if ready.get("status") != "True":
        raise RotationError(
            f"Cloud Run pickup revision {revision} in {target['region']} is not ready "
            f"(Ready={ready.get('status', 'missing')}, {ready.get('reason', 'no reason')}: "
            f"{str(ready.get('message', ''))[:300]})"
        )
    if created["status"].get("imageDigest") != serving["status"]["imageDigest"]:
        raise RotationError("Cloud Run pickup changed the image")
    # A CI build can still rewrite the template between planning and the update.
    rotated = {binding.split("=", 1)[0] for binding in target["bindings"].values()}
    if drift := _template_drift(
        {"spec": {"template": {"spec": created["spec"]}}}, serving, rotated
    ):
        raise RotationError(
            "Cloud Run pickup revision differs from the serving revision: "
            + ", ".join(drift)
        )
    return revision


def _serves_only(service, revision):
    return _serving_traffic(service) == [(revision, 100, None)]


class _FailedStart(RotationError):
    """The pickup revision's container died at cutover; traffic never left the serving revision."""


class _Superseded(RotationError):
    """Traffic moved to another revision, another deployer or a deploy: `revision` holds the older image, so routing to
    it would roll that back."""


def _cut_over(target, revision, serving, guard):
    """Route all traffic to `revision` by name. A failed update-traffic leaves traffic where it was, so it is retried
    while only `serving` and `revision` hold traffic; gcloud can also fail after Cloud Run applied the change. A newer
    revision does not stop it: pinning by name leaves that revision at 0%."""
    describe = [
        "gcloud",
        "run",
        "services",
        "describe",
        target["service"],
        *_cloud_flags(target),
        "--format=json",
    ]
    for attempt in range(1, TRAFFIC_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(TRAFFIC_RETRY_PAUSE_S)
            guard()
        current = pickup._cli(describe)
        if attempt > 1 and _serves_only(current, revision):
            return
        if not {row[0] for row in _serving_traffic(current)} <= {serving, revision}:
            raise _Superseded("Cloud Run pickup was superseded before traffic cutover")
        try:
            _route_all(target, revision)
            return
        except RotationError as error:
            if _failed_start(str(error)):
                raise _FailedStart(str(error)) from None
            if attempt == TRAFFIC_ATTEMPTS:
                if _serves_only(pickup._cli(describe), revision):
                    return
                raise


def _route_all(target, revision):
    pickup._cli(
        [
            "gcloud",
            "run",
            "services",
            "update-traffic",
            target["service"],
            *_cloud_flags(target),
            "--to-revisions",
            f"{revision}=100",
            "--format=json",
            "--quiet",
        ]
    )


def _cloud_flags(target):
    return ["--project", target["project"], "--region", target["region"]]


def cloud_run_describe(kind, name, project, region):
    """`gcloud run services|revisions describe`, one command for every read of it, so a round fetches it once."""
    args = [
        "gcloud",
        "run",
        kind,
        "describe",
        name,
        "--project",
        project,
        "--region",
        region,
        "--format=json",
    ]
    return shared_reads.read(tuple(args), lambda: pickup._cli(args))


def _rotated_bindings(target, revision):
    rotated = {binding.split("=", 1)[0] for binding in target["bindings"].values()}
    env = {e["name"]: e for e in revision["spec"]["containers"][0].get("env", [])}
    bound = {}
    for variable in rotated:
        ref = (env.get(variable) or {}).get("valueFrom", {}).get("secretKeyRef")
        bound[variable] = (ref["name"], ref["key"]) if ref else env.get(variable)
    return bound


def _successor_refusal(target, pickup_revision, serving, serving_created, receipt_at):
    """Why a revision created after the pickup cannot stand in for it: it must bind every rotated variable to the
    pickup revision's exact secret name and numeric version, or to `latest` of that secret while that version is its
    newest and enabled (a CI pin build), and drop what the pickup dropped. A pickup revision bound to `latest` (one
    `_carries` accepted) pins the version that was newest at the receipt."""
    from ..cutover import parse_time

    described = {
        name: cloud_run_describe("revisions", name, target["project"], target["region"])
        for name in (pickup_revision, serving)
    }
    if serving_created <= parse_time(
        described[pickup_revision]["metadata"]["creationTimestamp"]
    ):
        return f"Cloud Run serving revision {serving} is not newer than the pickup revision"
    pinned = {
        variable: (bound[0], _newest_secret_version(target["project"], bound[0], receipt_at))
        if isinstance(bound, tuple) and bound[1] == "latest"
        else bound
        for variable, bound in _rotated_bindings(target, described[pickup_revision]).items()
    }
    if any(
        bound is not None and not (isinstance(bound, tuple) and (bound[1] or "").isdigit())
        for bound in pinned.values()
    ):
        return "Cloud Run pickup revision has an unpinned rotated variable"
    bound = _rotated_bindings(target, described[serving])
    if any(
        bound[variable] != pin
        and not (
            pin is not None
            and bound[variable] == (pin[0], "latest")
            and _newest_secret_version(target["project"], pin[0]) == pin[1]
        )
        for variable, pin in pinned.items()
    ):
        return f"Cloud Run serving revision {serving} binds rotated variables differently from the pickup revision"
    return None


def _routes_ready_at(service):
    """When traffic last moved: a revision's creation can come long before it serves, a configuration change moves nothing."""
    from ..cutover import parse_time

    for condition in service["status"].get("conditions", []):
        if condition["type"] == "RoutesReady" and condition["status"] == "True":
            return parse_time(condition["lastTransitionTime"])
    return None


def cloud_run_status(target, propagated_at: datetime, signals, drain: bool):
    from ..cutover import Cutover, _after, deploy_signal

    spec = target if isinstance(target, dict) else {"service": target}
    service, project = spec["service"], spec.get("project", deploy_signal("gcp_project"))
    floor = propagated_at
    if spec.get("secret"):
        version = signals.secret_manager_latest_version(spec["secret"], project)
        if not _after(version, propagated_at):
            return (
                Cutover.PENDING,
                f"Secret Manager {spec['secret']}: no version after propagate",
            )
        floor = version
    revisions = signals.cloud_run_serving_revisions(
        service, spec.get("region", deploy_signal("gcp_region")), project
    )
    stale = sorted(name for name, created in revisions.items() if created <= floor)
    if stale:
        return Cutover.PENDING, (
            f"Cloud Run {service}: revisions {', '.join(stale)} serve and predate {floor.isoformat()}"
        )
    return (
        Cutover.CUT_OVER,
        f"Cloud Run {service}: every serving revision created after {floor.isoformat()}",
    )
