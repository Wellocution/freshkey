# SPDX-License-Identifier: FSL-1.1-ALv2
"""Has every consumer of a rotated credential cut over to the new value? Read-only, but for the Render deploy trigger the window uses.

Each consumer in the registry entry is CUT_OVER, PENDING or UNKNOWN, with evidence. Secret Syncs that reach the
rotated locations (directly, through a `${...}` reference, or through a folder import) are found live, or in runner mode
from the admin-rendered reach map (`reach_map.py`); a consumer folder is judged by those syncs and their destination's
deploys. Named consumers (kinds `render`, `modal`, `cloud_run`, `github-workflow`, `heroku`, `host-drain`)
or a consumer's `signals` name the deploys to check. Anything that cannot be signalled, or whose signal fails, is UNKNOWN; a transient signal
failure (5xx, 429, timeout) is marked so the gate waits for a later read instead of failing.
Every folder that receives the rotated value through a reference or an import (`dependents.py`) must be a registry
consumer, the entry's own or a reaching sync's folder; any other is UNKNOWN, so a reader the registry does not name blocks revoke.
"""

import json
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from urllib.parse import quote

import httpx

from . import dependents, installation, plugins, reach_render, shared_reads, transient
from .ambient import progress, runner_mode
from .kinds import SOAK_COVERED_PICKUPS
from .gate import GateDecision
from .interfaces import DeploySignal, SyncDestination
from .consumers.github import GitHub, branch, repository
from .model import Location
from .store import capabilities_at, resolved_value, topology_locations
from .reach_map import ReachMap, ReachMapStale
from .registry import Credential
from .secret import RotationError, cli_error, shown

RENDER_API = "https://api.render.com/v1"
# The runner's clock may run ahead of Render's; a deploy this much older than the POST is still the one it created.
RENDER_CLOCK_SKEW = timedelta(seconds=5)
RENDER_DEPLOY_PAGE = 100
RENDER_EVENT_PAGE = 100
RENDER_SERVED = {"live", "deactivated"}
# Measured 0.08 to 0.4 s between a sync's own redeploy and its `lastSyncedAt` stamp.
RENDER_SYNC_DEPLOY_LEAD = timedelta(seconds=30)
HEROKU_API = "https://api.heroku.com"
MAX_REFERENCE_HOPS = 10
# Sync destinations that are themselves secret stores: the value is in place once the sync succeeded.
SECRET_STORES = {"gcp-secret-manager", "github"}


def deploy_signal(name: str) -> str:
    """`deploy_signals`: render_token, heroku_token, gcp_project, gcp_region or modal_environment."""
    return installation.settings()["deploy_signals"][name]


def render_token() -> Location:
    return Location.parse(deploy_signal("render_token"))


def modal_rows(rows, kind):
    required, allowed = {
        "history": (
            {"version", "time_deployed"},
            {"version", "time_deployed", "client", "deployed_by", "commit", "tag"},
        ),
        "containers": (
            {"app_name", "start_time"},
            {"container_id", "app_id", "app_name", "start_time"},
        ),
    }[kind]
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or not required <= row.keys()
        or row.keys() - allowed
        or any(row[key] is None for key in required)
        for row in rows
    ):
        raise RotationError(f"Modal 1.6.2 {kind} JSON schema mismatch")
    return rows


class Cutover(Enum):
    CUT_OVER = "CUT_OVER"
    PENDING = "PENDING"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ConsumerStatus:
    consumer: str
    pickup: str
    status: Cutover
    evidence: list[str] = field(default_factory=list)
    soak_covered: bool = False
    # UNKNOWN only because a signal read failed transiently (5xx, 429, timeout): a later read may pass, nothing failed.
    signal_retry: bool = False
    env: str | None = None

    def line(self) -> str:
        covered = " (soak covers it)" if self.soak_covered else ""
        return f"{self.consumer} [{self.pickup}]: {self.status.value}{covered}: {'; '.join(self.evidence)}"


@dataclass(frozen=True)
class Deploy:
    status: str
    created_at: datetime
    trigger: str | None = None
    id: str | None = None


def _render_artifact(deploy: dict) -> str | None:
    return (deploy.get("image") or {}).get("sha") or (deploy.get("commit") or {}).get("id")


def carries_sync(
    created_at: datetime, trigger: str | None, synced: datetime, redeployed_since: datetime | None
) -> bool:
    """A redeploying sync creates its own API deploy just before stamping `lastSyncedAt`; any other deploy in the
    write-to-sync gap runs the old environment."""
    return created_at > synced or (
        redeployed_since is not None
        and trigger == "api"
        and created_at > max(redeployed_since, synced - RENDER_SYNC_DEPLOY_LEAD)
    )


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


CLI_TIMEOUT_S = 120


def _cli_json(args: list[str]) -> object:
    result = transient.run(
        args,
        lambda: subprocess.run(
            args,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=CLI_TIMEOUT_S,
        ),
    )
    if result.returncode != 0:
        raise RotationError(
            f"`{' '.join(args[:3])}` exited {result.returncode}: {cli_error(result.stderr)}"
        )
    return json.loads(result.stdout or "null")


@dataclass(frozen=True)
class AllRevisionsBut:
    """Every revision of the service except `names`: one Monitoring read covers them all, so a service with
    a thousand revisions is never listed."""

    names: frozenset[str]


class Signals:
    """Deploy signals, read-only except `render_trigger_deploy`. Each method raises on failure; the caller turns
    that into UNKNOWN."""

    def __init__(self, infisical, http: httpx.Client | None = None):
        self._infisical = infisical
        self._http = http or httpx.Client(timeout=30)
        self._render_token = None
        self._render_names: dict[str, str] = {}

    def _get(self, url: str, **kwargs) -> httpx.Response:
        return transient.request("GET", lambda: self._http.get(url, **kwargs))

    def pickup_status(self, target: dict, since: datetime, drain: bool = True):
        from .pickup import status

        return status(target, since, self._infisical, self, drain=drain)

    def cloud_run_zero_instances(
        self, target: dict, revisions: list[str] | AllRevisionsBut, since: datetime, serving_revision: str
    ) -> bool:
        """No series of `revisions` since `since` ends above zero. Monitoring drops a series minutes after it reaches zero
        (only a few series per service even with hundreds of revisions); the serving revision's series proves the read."""
        from .providers.gcp_sa_key import operator_access_token

        if isinstance(revisions, AllRevisionsBut):
            def is_old(name):
                return name not in revisions.names

        elif not revisions:
            return False
        else:
            is_old = set(revisions).__contains__
        runner = runner_mode()
        token = shared_reads.read(
            ("gcloud", "auth", "print-access-token", runner),
            lambda: operator_access_token(runner),
        )
        now = datetime.now(timezone.utc)
        response = self._get(
            f"https://monitoring.googleapis.com/v3/projects/{target['project']}/timeSeries",
            params={
                "filter": 'metric.type="run.googleapis.com/container/instance_count" '
                'AND resource.type="cloud_run_revision" '
                f'AND resource.labels.service_name="{target["service"]}" '
                f'AND resource.labels.location="{target["region"]}"',
                "interval.startTime": since.isoformat(),
                "interval.endTime": now.isoformat(),
                "view": "FULL",
            },
            headers={"Authorization": f"Bearer {token.reveal()}"},
        )
        if response.status_code != 200:
            raise RotationError(
                f"Cloud Run instance metric returned {response.status_code}"
            )
        payload = response.json()
        if payload.get("nextPageToken"):
            return False
        seen_pickup = False
        for series in payload.get("timeSeries", []):
            revision = series["resource"]["labels"]["revision_name"]
            points = series.get("points") or []
            if not points:
                continue
            seen_pickup |= revision == serving_revision
            latest = max(
                points, key=lambda point: parse_time(point["interval"]["endTime"])
            )
            if is_old(revision) and int(latest["value"]["int64Value"]) != 0:
                return False
        return seen_pickup

    def _render(self, path: str, params: dict) -> object:
        if self._render_token is None:
            self._render_token = resolved_value(self._infisical, render_token())
        response = self._get(
            f"{RENDER_API}{path}",
            params=params,
            headers={
                "Authorization": f"Bearer {self._render_token.reveal()}",
                "Accept": "application/json",
            },
        )
        if response.status_code != 200:
            raise RotationError(f"Render GET {path} returned {response.status_code}")
        return response.json()

    def _render_post(self, path: str) -> dict:
        if self._render_token is None:
            self._render_token = resolved_value(self._infisical, render_token())
        response = self._http.post(
            f"{RENDER_API}{path}",
            json={},
            headers={
                "Authorization": f"Bearer {self._render_token.reveal()}",
                "Accept": "application/json",
            },
        )
        if not 200 <= response.status_code < 300:
            raise RotationError(f"Render POST {path} returned {response.status_code}")
        return response.json() if response.content else {}

    def render_service_name(self, service_id: str) -> str:
        if service_id not in self._render_names:
            self._render_names[service_id] = self._render(f"/services/{service_id}", {})["name"]
        return self._render_names[service_id]

    def render_trigger_deploy(self, service_id: str) -> str:
        """Deploy the service's configured artifact with its updated environment. A POST whose response timed out may
        still have created the deploy, and a deploy Render queues behind a running one answers 202 with no
        body, so either returns the deploy created since the POST was sent."""
        sent = datetime.now(timezone.utc)
        try:
            created = self._render_post(f"/services/{service_id}/deploys")
        except (RotationError, httpx.HTTPError) as error:
            if not transient_failure(error) or not (found := self._render_deploy_since(service_id, sent)):
                raise
            return found
        if "id" in created:
            return created["id"]
        if found := self._render_deploy_since(service_id, sent):
            return found
        raise RotationError(f"Render queued a deploy of {service_id} that its deploy list does not show")

    def _render_deploy_since(self, service_id: str, sent: datetime) -> str | None:
        items = self._render(f"/services/{service_id}/deploys", {"limit": 1})
        if items and parse_time(items[0]["deploy"]["createdAt"]) >= sent - RENDER_CLOCK_SKEW:
            return items[0]["deploy"]["id"]
        return None

    def render_deploy_status(self, service_id: str, deploy_id: str) -> str:
        return self._render(f"/services/{service_id}/deploys/{deploy_id}", {})["status"]

    def render_image_broken(
        self, service_id: str, deploy_id: str, synced: datetime, redeployed_since: datetime | None
    ) -> bool:
        """Whether the failure is the image's: another image carrying the synced values went live first, and the failing
        image is not the live one."""
        deploys = [
            item["deploy"]
            for item in self._render(f"/services/{service_id}/deploys", {"limit": RENDER_DEPLOY_PAGE})
        ]
        failing = next((deploy for deploy in deploys if deploy["id"] == deploy_id), None)
        if failing is None:
            return False
        shipped = _render_artifact(failing)
        serving = next(
            (_render_artifact(deploy) for deploy in deploys if deploy["status"] == "live"), None
        )
        return shipped not in (None, serving) and any(
            deploy["status"] in RENDER_SERVED
            and parse_time(deploy["createdAt"]) < parse_time(failing["createdAt"])
            and carries_sync(
                parse_time(deploy["createdAt"]), deploy.get("trigger"), synced, redeployed_since
            )
            and _render_artifact(deploy) not in (None, shipped)
            for deploy in deploys
        )

    def render_pull_failed(self, service_id: str, deploy_id: str) -> bool:
        """Whether Render could not pull the deploy's image: an `image_pull_failed` event, which names no deploy, lies
        between that deploy's `deploy_started` and `deploy_ended` events."""
        events = [
            item["event"]
            for item in self._render(f"/services/{service_id}/events", {"limit": RENDER_EVENT_PAGE})
        ]

        def at(kind: str) -> datetime | None:
            return next(
                (
                    parse_time(event["timestamp"])
                    for event in events
                    if event["type"] == kind and (event.get("details") or {}).get("deployId") == deploy_id
                ),
                None,
            )

        started, ended = at("deploy_started"), at("deploy_ended")
        return bool(started and ended) and any(
            event["type"] == "image_pull_failed" and started <= parse_time(event["timestamp"]) <= ended
            for event in events
        )

    def render_service_id(self, name: str) -> str:
        ids = [
            item["service"]["id"]
            for item in self._render("/services", {"name": name, "limit": 20})
            if item["service"]["name"] == name
        ]
        if len(ids) != 1:
            raise RotationError(f"Render has {len(ids)} services named {name}")
        return ids[0]

    def _render_deploy(self, service_id: str, params: dict) -> Deploy | None:
        items = self._render(f"/services/{service_id}/deploys", {**params, "limit": 1})
        if not items:
            return None
        deploy = items[0]["deploy"]
        return Deploy(
            deploy["status"], parse_time(deploy["createdAt"]), deploy.get("trigger"), deploy.get("id")
        )

    def render_latest_deploy(self, service_id: str) -> Deploy | None:
        return self._render_deploy(service_id, {})

    def render_live_deploy(self, service_id: str) -> Deploy | None:
        """The deploy serving now: a newer one still building serves nothing yet."""
        return self._render_deploy(service_id, {"status": "live"})

    def heroku_latest_release(self, app: str) -> Deploy | None:
        """The app's `released_at`, its latest successful release; a read-scoped token cannot list releases."""
        token = resolved_value(self._infisical, Location.parse(deploy_signal("heroku_token")))
        response = self._get(
            f"{HEROKU_API}/apps/{app}",
            headers={
                "Authorization": f"Bearer {token.reveal()}",
                "Accept": "application/vnd.heroku+json; version=3",
            },
        )
        if response.status_code != 200:
            raise RotationError(
                f"Heroku GET /apps/{app} returned {response.status_code}"
            )
        released = response.json().get("released_at")
        return Deploy("succeeded", parse_time(released)) if released else None

    def heroku_one_offs(self, app: str) -> list[tuple[str, datetime]]:
        """The app's dynos of a process type outside its formation (one-off and Heroku Scheduler dynos), with when each
        booted. A release restarts formation dynos only; a one-off keeps the config it booted with until it exits."""
        token = resolved_value(self._infisical, Location.parse(deploy_signal("heroku_token")))
        headers = {
            "Authorization": f"Bearer {token.reveal()}",
            "Accept": "application/vnd.heroku+json; version=3",
        }

        def listing(path: str) -> list[dict]:
            response = self._get(f"{HEROKU_API}{path}", headers=headers)
            # 206 is a partial page: refuse rather than judge an incomplete list.
            if response.status_code != 200:
                raise RotationError(f"Heroku GET {path} returned {response.status_code}")
            return response.json()

        formation = {item["type"] for item in listing(f"/apps/{app}/formation")}
        return [
            (dyno["name"], parse_time(dyno["created_at"]))
            for dyno in listing(f"/apps/{app}/dynos")
            if dyno["type"] not in formation
        ]

    def modal_latest_deploy(self, app: str) -> datetime | None:
        environment, separator, name = app.partition("/")
        if not separator:
            environment, name = deploy_signal("modal_environment"), app
        if not environment or not name or "/" in name:
            raise RotationError("Modal target must be an app name or environment/app")
        args = ["modal", "app", "history", name, "--env", environment, "--json"]
        if runner_mode():
            from .consumers.modal import _shared_modal

            history = _shared_modal(self._infisical, args)
        else:
            history = shared_reads.read(tuple(args), lambda: _cli_json(args))
        stamps = [
            parse_time(v["time_deployed"]) for v in modal_rows(history, "history")
        ]
        return max(stamps) if stamps else None

    def workflow_success_starts(self, workflow: str) -> list[datetime]:
        """Start times of the workflow's recent runs on the deploy branch that completed successfully."""
        deploy_branch = branch()
        if runner_mode():
            with GitHub(self._infisical) as github:
                runs = github.request(
                    "GET",
                    f"actions/workflows/{quote(workflow, safe='')}/runs?branch={quote(deploy_branch, safe='')}&per_page=20",
                )["workflow_runs"]
            start_key, branch_key = "created_at", "head_branch"
        else:
            runs = _cli_json(
                [
                    "gh",
                    "run",
                    "list",
                    "--repo",
                    repository(),
                    "--workflow",
                    workflow,
                    "--branch",
                    deploy_branch,
                    "--limit",
                    "20",
                    "--json",
                    "createdAt,status,conclusion,headBranch",
                ]
            )
            start_key, branch_key = "createdAt", "headBranch"
        return [
            parse_time(r[start_key])
            for r in runs or []
            if r.get(branch_key) == deploy_branch
            and r.get("status") == "completed"
            and r.get("conclusion") == "success"
        ]

    def cloud_run_serving_revisions(
        self, service: str, region: str, project: str
    ) -> dict[str, datetime]:
        """Creation time of every revision that serves traffic."""
        return shared_reads.read(
            ("cloud-run-serving", service, region, project),
            lambda: self._cloud_run_serving_revisions(service, region, project),
        )

    def _cloud_run_serving_revisions(
        self, service: str, region: str, project: str
    ) -> dict[str, datetime]:
        from .consumers.cloud_run import cloud_run_describe

        described = cloud_run_describe("services", service, project, region)
        status = described.get("status") or {}
        names = {
            t.get("revisionName") or status.get("latestReadyRevisionName")
            for t in status.get("traffic") or []
            if t.get("percent")
        }
        created = {}
        for name in sorted(n for n in names if n):
            revision = cloud_run_describe("revisions", name, project, region)
            created[name] = parse_time(revision["metadata"]["creationTimestamp"])
        if not created:
            raise RotationError(
                f"Cloud Run {service} reports no revision serving traffic"
            )
        return created

    def secret_manager_latest_version(
        self, secret: str, project: str
    ) -> datetime | None:
        versions = shared_reads.read(
            ("secret-manager-latest", secret, project),
            lambda: _secret_manager_versions(secret, project),
        )
        return parse_time(versions[0]["createTime"]) if versions else None


def _secret_manager_versions(secret: str, project: str) -> list:
    return _cli_json(
        [
            "gcloud",
            "secrets",
            "versions",
            "list",
            secret,
            "--project",
            project,
            "--filter",
            "state=ENABLED",
            "--sort-by",
            "~createTime",
            "--limit",
            "1",
            "--format",
            "json",
        ]
    )


class Reach:
    """Which folders, through their own keys, references or imports, hand a consumer the rotated value."""

    def __init__(self, infisical, rotated: set[Location]):
        self._infisical = infisical
        self._rotated = rotated
        self._listings: dict[tuple[str, str], object] = {}

    def _listing(self, folder: tuple[str, str]):
        if folder not in self._listings:
            self._listings[folder] = self._infisical.list_folder(*folder)
        return self._listings[folder]

    def _hits(self, location: Location, value, hops: int = 0) -> bool:
        """Reference targets are read through their folder's listing: one request per folder, not per key."""
        if location in self._rotated:
            return True
        if value is None:
            return False
        if hops >= MAX_REFERENCE_HOPS:
            raise RotationError(
                f"{location}: reference chain longer than {MAX_REFERENCE_HOPS}"
            )
        return any(
            self._hits(
                target,
                self._listing((target.env, target.path)).secrets.get(target),
                hops + 1,
            )
            for target in self._infisical.references_in(location, value)
        )

    def folders_seen(self, folder: tuple[str, str]) -> set[tuple[str, str]]:
        """The folder and every folder it imports, transitively."""
        seen, queue = set(), [folder]
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            queue.extend(self._listing(current).imports)
        return seen

    def sync_folders(self, sync: dict) -> set[tuple[str, str]]:
        """Every folder a Secret Sync copies: its own and, when it includes subfolders, each folder beneath it, with
        what they import."""
        env, path = sync["env"], sync["folder"]
        roots = [(env, path)]
        if sync.get("subfolders"):
            prefix = path.rstrip("/") + "/"
            roots += [(env, child) for child in sorted(self._infisical.folder_paths(env)) if child.startswith(prefix)]
        return set().union(*(self.folders_seen(root) for root in roots))

    def sync_reaches(self, sync: dict) -> bool:
        return any(
            self._hits(location, value)
            for seen in sorted(self.sync_folders(sync))
            for location, value in self._listing(seen).secrets.items()
        )


def _after(at: datetime | None, floor: datetime) -> bool:
    return at is not None and at > floor


def sync_status(
    sync: dict,
    propagated_at: datetime,
    signals: Signals,
    *,
    next_run: bool = False,
    first_synced: datetime | None = None,
) -> tuple[Cutover, str]:
    """With `first_synced`, the sync that first delivered the value (`state.first_synced`) is a deploy's floor
    (`SyncDestination.sync_status`): a later resync pushes the same value, so it says nothing about a deploy made after
    that first one."""
    label = f"sync {sync['name']}"
    synced = parse_time(sync["last_synced_at"]) if sync.get("last_synced_at") else None
    if sync.get("status") != "succeeded" or not _after(synced, propagated_at):
        return Cutover.PENDING, (
            f"{label} {sync.get('status')} at {sync.get('last_synced_at')}, not succeeded after propagate"
        )
    destination = sync.get("destination")
    if next_run:
        return (
            Cutover.CUT_OVER,
            f"{label} succeeded at {synced.isoformat()}; pickup at next run",
        )
    if destination in deploy_destinations():
        return deploy_destinations()[destination].sync_status(
            sync, label, synced, propagated_at, first_synced, signals
        )
    if destination in SECRET_STORES:
        return (
            Cutover.CUT_OVER,
            f"{label} ({destination}) succeeded at {synced.isoformat()}",
        )
    return Cutover.UNKNOWN, f"{label}: no deploy signal for destination {destination}"


def deploy_destinations() -> dict[str, SyncDestination]:
    """The installed Secret Sync destinations that deploy what their sync writes (`freshkey.destinations`)."""
    return plugins.loaded(plugins.DESTINATIONS)


def combine(statuses: list[Cutover]) -> Cutover:
    if not statuses or Cutover.UNKNOWN in statuses:
        return Cutover.UNKNOWN
    if Cutover.PENDING in statuses:
        return Cutover.PENDING
    return Cutover.CUT_OVER


def pickups_status(target, propagated_at: datetime, signals: Signals, drain: bool):
    return signals.pickup_status(target, propagated_at, drain=drain)


def deploy_signals() -> dict[str, DeploySignal]:
    """The installed cutover spec kinds (`freshkey.signals`)."""
    return plugins.loaded(plugins.SIGNALS)


def _spec_status(
    kind: str, target, propagated_at: datetime, signals: Signals, drain: bool = True
):
    if kind not in deploy_signals():
        raise RotationError(f"unknown cutover kind {kind!r}")
    return deploy_signals()[kind](target, propagated_at, signals, drain)


CHECK_WORKERS = 6

SIGNAL_ERRORS = (
    RotationError,
    httpx.HTTPError,
    subprocess.SubprocessError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
)


# Errors that carry an HTTP or CLI status in their text; a parsing error naming "500" is not a status.
STATUS_ERRORS = (RotationError, httpx.HTTPError, subprocess.SubprocessError, OSError)


def transient_failure(error: Exception) -> bool:
    return isinstance(error, transient.TRANSIENT_ERRORS) or (
        isinstance(error, STATUS_ERRORS)
        and bool(transient.TRANSIENT_STDERR.search(str(error)))
    )


def _guarded(check) -> tuple[Cutover, str, bool]:
    """The check's status and evidence, and whether it is UNKNOWN only through a transient signal failure."""
    try:
        status, line = check()
        return status, line, False
    except SIGNAL_ERRORS as error:
        return (
            Cutover.UNKNOWN,
            f"signal failed: {shown(error)[:200]}",
            transient_failure(error),
        )


def step_reach(infisical) -> ReachMap:
    """The reach map a step's timing reads its syncs from; a store with no topology has no syncs to time."""
    return judged(infisical, lambda reach: reach) if infisical.capabilities.topology else ReachMap({})


def refreshed_reach(infisical, detail: str) -> ReachMap | None:
    """A live render of the missing or stale reach map (`reach_render.refreshed`), or None when it fails, which the log
    names."""
    try:
        return reach_render.refreshed(infisical)
    except RotationError as error:
        progress(f"reach map stale ({detail}); the live render failed: {error}")
        return None


def judged(infisical, judge):
    """`judge(map)` against the reach map, and once more against a live render when that map is missing or stale; a
    render that fails leaves the stale answer."""
    try:
        return judge(ReachMap.load())
    except ReachMapStale as error:
        fresh = refreshed_reach(infisical, error.detail)
        if fresh is None:
            raise
    return judge(fresh)


def reaching_syncs(
    infisical, credential_id: str, rotated: set[Location], old_stays_valid: bool = False
) -> list[tuple[dict, set]]:
    """Each Secret Sync whose folder reaches a rotated location, with every folder it reads."""
    rotated = topology_locations(infisical, rotated)
    if not rotated:
        return []
    if runner_mode():
        return judged(
            infisical,
            lambda reach: reach.reaching_syncs(infisical, credential_id, rotated, old_stays_valid),
        )
    reach = Reach(infisical, rotated)
    reaching = []
    for sync in infisical.syncs():
        if reach.sync_reaches(sync):
            reaching.append((sync, reach.sync_folders(sync)))
    return reaching


def reaching_syncs_each(
    infisical, steps: list[tuple[str, set[Location]]]
) -> list[list[tuple[dict, set]] | Exception]:
    """`reaching_syncs` for each credential, or why it could not be read; in runner mode from one read of the syncs
    and the map's folders, judged again against a live render when the map cannot vouch for one of them."""
    if not runner_mode():
        found: list[list[tuple[dict, set]] | Exception] = []
        for credential_id, rotated in steps:
            try:
                found.append(reaching_syncs(infisical, credential_id, rotated))
            except Exception as error:
                found.append(error)
        return found
    covered = [(credential_id, topology_locations(infisical, locations)) for credential_id, locations in steps]
    mapped = [index for index, (_, locations) in enumerate(covered) if locations]
    results: list[list[tuple[dict, set]] | Exception] = [[] for _ in steps]
    if mapped:
        judged_steps = [covered[index] for index in mapped]
        try:
            found = judged(infisical, lambda reach: reach).reaching_syncs_each(infisical, judged_steps)
        except ReachMapStale as error:
            found = [error] * len(judged_steps)
        else:
            stale = next((result for result in found if isinstance(result, ReachMapStale)), None)
            if stale is not None and (fresh := refreshed_reach(infisical, stale.detail)) is not None:
                found = fresh.reaching_syncs_each(infisical, judged_steps)
        for index, result in zip(mapped, found):
            results[index] = result
    return results


def reach_stale_before(
    infisical,
    credential_id: str,
    locations: set[Location],
    infisical_write: bool,
    outside: set[str] | None = None,
    old_stays_valid: bool = False,
) -> str | None:
    """Why the runner's reach map cannot vouch for a step about to write (a store write or a provider revoke), or None.
    A store write postdates every key added since the render, so all of them count; a revoke judges added keys
    against the last write, as its gate does. Drift this credential cannot reach, and a version change to a key not its own in a
    folder already receiving its value, lands in `outside` instead. A store with no topology has no map to go stale."""
    locations = topology_locations(infisical, locations)
    if not locations:
        return None

    def verify(reach: ReachMap) -> set[str]:
        noted: set[str] = set()
        reach.verify(
            infisical,
            credential_id,
            locations,
            before_write=infisical_write,
            outside=noted,
            old_stays_valid=old_stays_valid,
        )
        return noted

    try:
        noted = judged(infisical, verify)
    except ReachMapStale as error:
        return error.detail
    if outside is not None:
        outside |= noted
    return None


def reach_stale_before_write(
    infisical,
    steps: list[tuple[str, set[Location]]],
    outside: set[str] | None = None,
    old_stays_valid: set[str] = frozenset(),
) -> list[str | None]:
    """`reach_stale_before` for credentials about to write in one request, from one fresh read of the map's folders."""
    covered = [(credential_id, topology_locations(infisical, locations)) for credential_id, locations in steps]
    mapped = [index for index, (_, locations) in enumerate(covered) if locations]
    details: list[str | None] = [None] * len(steps)
    if mapped:
        judged_steps = [covered[index] for index in mapped]
        noted: set[str] = set()
        found = judged(infisical, lambda reach: reach).stale_before_write(infisical, judged_steps, noted, old_stays_valid)
        if any(found) and (fresh := refreshed_reach(infisical, next(d for d in found if d))) is not None:
            noted = set()
            found = fresh.stale_before_write(infisical, judged_steps, noted, old_stays_valid)
        if outside is not None:
            outside |= noted
        for index, detail in zip(mapped, found):
            details[index] = detail
    return details


def receiving_folders(infisical, rotated: set[Location]) -> set[tuple[str, str]]:
    covered = topology_locations(infisical, rotated)
    own = {(loc.env, loc.path) for loc in rotated - covered}
    if not covered:
        return own
    if runner_mode():
        return own | judged(infisical, lambda reach: reach.receiving_folders(infisical, covered))
    return own | dependents.live_receiving_folders(infisical, covered)


def unaccounted_folders(
    credential: Credential,
    receiving: set[tuple[str, str]],
    sync_folders: set[tuple[str, str]],
    store,
) -> list[tuple[str, str]]:
    """Topology-store folders receiving the value that are not the entry's own there, not a consumer there and not a
    reaching sync's folder; an entry location or consumer scope in another store at the same path accounts for nothing."""
    accounted = {(loc.env, loc.path) for loc in topology_locations(store, credential.locations)}
    accounted |= {item.folder for item in credential.consumers if item.scope and capabilities_at(store, item.scope).topology}
    return sorted(receiving - accounted - sync_folders)


def unnamed_receivers(
    credential: Credential, infisical, rotated: set[Location], reaching: list
) -> list[ConsumerStatus]:
    """Folders receiving the rotated value that neither the entry nor a reaching sync accounts for."""
    try:
        receiving = receiving_folders(infisical, topology_locations(infisical, rotated))
    except SIGNAL_ERRORS as error:
        return [
            ConsumerStatus(
                f"folders receiving the rotated value ({shown(error)[:600]})",
                "unknown",
                Cutover.UNKNOWN,
                ["reference dependents or imports could not be read"],
            )
        ]
    return [
        ConsumerStatus(
            f"{env}:{path} (receives the rotated value through a reference or import, not in the registry consumers)",
            "unknown",
            Cutover.UNKNOWN,
            [
                "name it in the entry's consumers with its pickup, or remove the reference"
            ],
            env=env,
        )
        for env, path in unaccounted_folders(
            credential,
            receiving,
            {(sync["env"], sync["folder"]) for sync, _ in reaching},
            infisical,
        )
    ]


Plan = tuple[list, Callable[[list], ConsumerStatus]]


def _ready(status: ConsumerStatus) -> Plan:
    return [], lambda _: status


def _with_env(plan: Plan, env: str | None) -> Plan:
    checks, finish = plan
    return checks, lambda results: replace(finish(results), env=env)


def _timed(check) -> tuple[tuple[Cutover, str, bool], float]:
    started = time.perf_counter()
    return _guarded(check), time.perf_counter() - started


def _run(plans: list[Plan]) -> tuple[list[ConsumerStatus], tuple[str, float] | None]:
    """Every plan's checks in one pool, so CHECK_WORKERS stay busy across consumers; statuses in plan order, and the
    consumer whose check took longest with its seconds."""
    checks = [check for plan_checks, _ in plans for check in plan_checks]
    timed = []
    if checks:
        with ThreadPoolExecutor(min(len(checks), CHECK_WORKERS)) as pool:
            timed = list(pool.map(_timed, checks))
    statuses, slowest, start = [], None, 0
    for plan_checks, finish in plans:
        own = timed[start : start + len(plan_checks)]
        status = finish([result for result, _ in own])
        statuses.append(status)
        took = max((seconds for _, seconds in own), default=0.0)
        if own and (slowest is None or took > slowest[1]):
            slowest = (status.consumer, took)
        start += len(plan_checks)
    return statuses, slowest


def _unattributed_sync_plan(
    sync: dict, floor: datetime, signals: Signals, first_synced: datetime | None
) -> Plan:
    def finish(results):
        [(status, line, retry)] = results
        return ConsumerStatus(
            f"sync {sync['name']} ({sync['env']}:{sync['folder']}, not in the registry consumers)",
            "sync-redeploy",
            status,
            [line],
            signal_retry=retry,
            env=sync["env"],
        )

    return [
        lambda: sync_status(sync, floor, signals, first_synced=first_synced)
    ], finish


def _consumer_status(*args, **kwargs) -> ConsumerStatus:
    [status], _ = _run([_consumer_plan(*args, **kwargs)])
    return status


def _consumer_plan(
    consumer: str,
    pickup: str,
    spec: dict | None,
    serving: list[dict],
    propagated_at: datetime,
    signals: Signals,
    sync_floors: dict[str, datetime] | None = None,
    drain_cutoff: datetime | None = None,
    first_synced: dict[str, datetime] | None = None,
    drain: bool = True,
) -> Plan:
    """The consumer's checks, and how their results make its status."""
    if pickup == "app-release":
        return _ready(
            ConsumerStatus(
                consumer,
                pickup,
                Cutover.UNKNOWN,
                [
                    "shipped app builds keep the old value; no signal says every installed build moved"
                ],
            )
        )
    checks = [
        lambda sync=sync: sync_status(
            sync,
            (sync_floors or {}).get(sync["name"], propagated_at),
            signals,
            next_run=pickup == "next-run",
            first_synced=(first_synced or {}).get(sync["name"]),
        )
        for sync in serving
    ]
    for kind, targets in (spec or {}).items():
        checks += [
            lambda kind=kind, target=target: _spec_status(
                kind,
                target,
                max(propagated_at, drain_cutoff)
                if kind == "host-drain" and drain_cutoff
                else propagated_at,
                signals,
                drain,
            )
            for target in targets or []
        ]
    if checks:

        def finish(results):
            status = combine([status for status, _, _ in results])
            results = sorted(results, key=lambda result: result[0] is not status)
            soak_covered = (
                pickup == "next-run"
                and bool(serving)
                and not spec
                and status is Cutover.CUT_OVER
            )
            return ConsumerStatus(
                consumer,
                pickup,
                Cutover.UNKNOWN if soak_covered else status,
                [line for _, line, _ in results],
                soak_covered=soak_covered,
                signal_retry=status is Cutover.UNKNOWN
                and all(
                    retry for found, _, retry in results if found is Cutover.UNKNOWN
                ),
            )

        return checks, finish
    if pickup in SOAK_COVERED_PICKUPS:
        return _ready(
            ConsumerStatus(
                consumer,
                pickup,
                Cutover.UNKNOWN,
                [
                    "no machine signal (people, laptops or hosts that read the secret store at each run or restart)"
                ],
                soak_covered=True,
            )
        )
    return _ready(
        ConsumerStatus(
            consumer,
            pickup,
            Cutover.UNKNOWN,
            [
                f"no Secret Sync reaching the rotated value serves it and no consumer `signals` names its deploys ({pickup})"
            ],
        )
    )


@shared_reads.round_()
def evaluate(
    credential: Credential,
    infisical,
    signals: Signals,
    propagated_at: datetime,
    rotated: set[Location],
    location_rotated_at: dict[Location, datetime] | None = None,
    *,
    drain_cutoff: datetime | None = None,
    first_synced: dict[str, datetime] | None = None,
    drain: bool = True,
    skip_prod: bool = False,
    written: set[Location] | None = None,
) -> list[ConsumerStatus]:
    """One status per registry consumer, plus one per reaching Secret Sync that no consumer accounts for, or, first so
    the gate reason names the failure, one blocking status for all of them when the syncs cannot be read. A revoke
    passes `first_synced` (`sync_status`); a dual-key step keeps the latest sync as its floor. `drain` False lets old
    Cloud Run revisions still be finishing (`pickup.status`); `skip_prod` reads only dev and staging consumers.
    `written`, the locations the step under judgment wrote, reads a store folder the soak would cover as cut over
    when it receives none of them (`_soak_exempt`)."""
    started = time.perf_counter()
    exempt = _soak_exempt(credential, infisical, written)
    plans, attributed = [], set()
    source_folders = {}
    try:
        for loc in rotated if location_rotated_at else ():
            source_folders[loc] = receiving_folders(infisical, {loc}) | {
                (loc.env, loc.path)
            }
    except SIGNAL_ERRORS as error:
        return [
            ConsumerStatus(
                "rotation timestamp reach",
                "unknown",
                Cutover.UNKNOWN,
                [f"source reach failed: {shown(error)[:200]}"],
            )
        ]

    def floor(folder):
        times = [
            location_rotated_at.get(loc, propagated_at)
            for loc, folders in source_folders.items()
            if folder in folders
        ]
        return max(times) if times else propagated_at

    try:
        reaching, sync_error = reaching_syncs(infisical, credential.id, rotated), None
    except SIGNAL_ERRORS as error:
        reaching, sync_error = (
            [],
            f"Secret Sync reach could not be read: {shown(error)[:200]}",
        )
        plans.append(
            _ready(
                ConsumerStatus(
                    f"Secret Syncs reaching the rotated value ({shown(error)[:200]})",
                    "sync-redeploy",
                    Cutover.UNKNOWN,
                    [sync_error],
                )
            )
        )

    for item in credential.consumers:
        consumer, pickup, folder = item.label, item.pickup, item.folder
        synced = folder if folder and not item.scope.store else None
        if synced is not None and sync_error:
            plans.append(
                _ready(
                    ConsumerStatus(
                        consumer, pickup, Cutover.UNKNOWN, [sync_error], env=folder[0]
                    )
                )
            )
            continue
        serving = [sync for sync, seen in reaching if synced in seen] if synced else []
        attributed.update(sync["name"] for sync in serving)
        spec = item.spec
        env = folder[0] if folder else None
        sync_floors = {
            sync["name"]: floor((sync["env"], sync["folder"])) for sync in serving
        }
        if env in (None, installation.prod_environment()):
            spec, others = _nonprod_pickups(spec)
            plans += [
                _with_env(
                    _consumer_plan(
                        f"{consumer} ({other} pickups)",
                        pickup,
                        {"pickups": targets},
                        [],
                        floor(folder),
                        signals,
                        drain=drain,
                    ),
                    other,
                )
                for other, targets in others.items()
            ]
            if skip_prod or (
                others and not serving and not any(spec.values())
            ):
                continue
        if (
            folder
            and not serving
            and not any((spec or {}).values())
            and pickup in SOAK_COVERED_PICKUPS
            and exempt(folder)
        ):
            plans.append(
                _with_env(
                    _ready(
                        ConsumerStatus(
                            consumer,
                            pickup,
                            Cutover.CUT_OVER,
                            ["receives none of the locations the step wrote"],
                        )
                    ),
                    env,
                )
            )
            continue
        plans.append(
            _with_env(
                _consumer_plan(
                    consumer,
                    pickup,
                    spec,
                    serving,
                    floor(folder),
                    signals,
                    sync_floors,
                    drain_cutoff=drain_cutoff,
                    first_synced=first_synced,
                    drain=drain,
                ),
                env,
            )
        )

    if not sync_error:
        plans += map(
            _ready, unnamed_receivers(credential, infisical, rotated, reaching)
        )
    for sync, _ in reaching:
        if sync["name"] not in attributed and not (skip_prod and sync["env"] == installation.prod_environment()):
            plans.append(
                _unattributed_sync_plan(
                    sync,
                    floor((sync["env"], sync["folder"])),
                    signals,
                    (first_synced or {}).get(sync["name"]),
                )
            )
    reached = time.perf_counter()
    statuses, slowest = _run(plans)
    soaking = sum(
        status.status is Cutover.UNKNOWN and status.soak_covered for status in statuses
    )
    waiting = sum(status.status is not Cutover.CUT_OVER for status in statuses) - soaking
    slowest_text = f", slowest {slowest[0]} {slowest[1]:.0f}s" if slowest else ""
    progress(
        f"cutover read {credential.id}: {len(statuses)} consumers, {waiting} not cut over, "
        f"{soaking} covered by the soak, {time.perf_counter() - started:.0f}s "
        f"(reach {reached - started:.0f}s{slowest_text})"
    )
    return statuses


def _soak_exempt(
    credential: Credential, infisical, written: set[Location] | None
) -> Callable[[tuple[str, str]], bool]:
    """Whether a store folder receives none of `written`, so the step changed nothing it reads. Never while a pickup
    target binds a written location on a kind whose old instances keep serving after a deliver
    (`Consumer.old_instances_serve`): the soak is then their only time to exit. The receiving read runs at most once;
    a failed one exempts nothing."""
    from .pickup import consumers, targets

    if written is None:
        return lambda folder: False
    names = {str(loc) for loc in written}
    if any(
        consumers()[target["kind"]].old_instances_serve and names & set(target["sources"])
        for target in targets(credential)
    ):
        return lambda folder: False
    receiving: list[set[tuple[str, str]] | None] = []

    def exempt(folder: tuple[str, str]) -> bool:
        if not receiving:
            try:
                receiving.append(receiving_folders(infisical, written))
            except SIGNAL_ERRORS as error:
                progress(f"soak exemption off for {credential.id}: receiving folders unreadable: {shown(error)[:200]}")
                receiving.append(None)
        return receiving[0] is not None and folder not in receiving[0]

    return exempt


def _nonprod_pickups(spec: dict | None) -> tuple[dict | None, dict[str, list]]:
    """A prod or named consumer's spec without its dev and staging pickups, and those by env: each env judges its own."""
    others: dict[str, list] = {}
    kept = []
    for target in (spec or {}).get("pickups") or []:
        envs = {Location.parse(source).env for source in target["sources"]}
        if installation.prod_environment() in envs:
            kept.append(target)
        else:
            others.setdefault(min(envs), []).append(target)
    return ({**spec, "pickups": kept} if others else spec), others


def prod_only(statuses: list[ConsumerStatus]) -> list[ConsumerStatus]:
    """Without the consumers of dev and staging: each env's verifiers check its own signer, so they never hold up a
    prod step that leaves the previous value in place."""
    return [status for status in statuses if status.env in (None, installation.prod_environment())]


def _blocker(status: ConsumerStatus) -> str:
    evidence = f" ({status.evidence[0]})" if status.evidence else ""
    return f"{status.consumer}: {status.status.value}{evidence}"


def soak_left(
    statuses: list[ConsumerStatus], soak_ends: datetime, now: datetime
) -> float | None:
    """Seconds until `soak_ends` when only the soak holds the gate (every consumer cut over or covered by the soak),
    else None. No read before then can open the gate, so a poll waits that long and reads once."""
    if (
        not statuses
        or now >= soak_ends
        or any(
            s.status is not Cutover.CUT_OVER
            and not (s.status is Cutover.UNKNOWN and s.soak_covered)
            for s in statuses
        )
    ):
        return None
    return (soak_ends - now).total_seconds()


def gate(statuses: list[ConsumerStatus], soak_elapsed: bool) -> GateDecision:
    """Every consumer cut over, except people and hosts with no signal, whom only the elapsed soak covers."""
    if not statuses:
        return GateDecision(
            False, "the entry lists no consumers, so cutover cannot be established"
        )
    blockers = []
    for status in statuses:
        if status.status is Cutover.CUT_OVER:
            continue
        if status.status is Cutover.UNKNOWN and status.soak_covered and soak_elapsed:
            continue
        blockers.append(status)
    if blockers:
        return GateDecision(
            False,
            "not cut over: " + "; ".join(map(_blocker, blockers)),
            waiting=all(
                s.status is Cutover.PENDING or s.signal_retry or s.soak_covered
                for s in blockers
            ),
            next_run=all(
                s.status is Cutover.PENDING and s.pickup == "next-run" for s in blockers
            ),
        )
    return GateDecision(
        True,
        "every consumer cut over (signal-less people and hosts covered by the soak)",
    )
