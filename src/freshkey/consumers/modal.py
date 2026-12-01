# SPDX-License-Identifier: FSL-1.1-ALv2
"""Modal pickups: a guarded GitHub workflow that redeploys Modal apps (`modal-redeploy`) and a Modal secret rewritten
in place and rolled over (`modal-secret`), with their receipts' live verification."""

import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import quote

from .. import installation, pickup, shared_reads, state
from ..interfaces import Consumer, Observed
from ..model import Location
from ..permissions import Permissions
from ..providers.base import retry_until
from ..secret import BudgetStop, RotationError
from ..store import resolved_value
from .github import GitHub, GitHubNotFound, app_locations, branch

MODAL_NO_HISTORY = "Modal {app} has no deploy history"
MODAL_STALE_RECEIPT = "Modal latest deploy has no matching successful workflow"
MODAL_NOT_AT_PIN = "Modal {app} has no pickup deploy at the pinned SHA"
MODAL_UNKNOWN_AGE = "Modal {app} has a container of unknown age"
MODAL_OLD_CONTAINER = (
    "Modal {app} has a container started at or before its pickup deploy"
)
# Modal lists a starting container before it sets start_time (it appears within minutes), and
# a container row names no deployment version, so a missing start_time is re-read for about a minute before PENDING.
MODAL_START_ATTEMPTS = 4
MODAL_START_PAUSE_S = 20
# One per runner vCPU, which the modal CLI keeps busy; two reads (73 MB each) fit in ModalRedeploy.memory_mb.
MODAL_HISTORY_READERS = 2
DISPATCHED_RUN_VISIBLE_S = 120
DISPATCHED_RUN_PAUSE_S = 5


def modal_settings() -> dict:
    return installation.consumer_settings("modal")


def modal_locations() -> list[Location]:
    return [Location.parse(location) for location in modal_settings()["credentials"]]


class ModalRedeploy(Consumer):
    """A guarded GitHub workflow that redeploys Modal apps from a reviewed ref. `consumers.modal` names each workflow,
    its dispatch inputs and concurrency, and the services it deploys with their app in each deploy environment. A
    workflow with a `merge` service deploys all its services in one run of it, so its pickups of one environment and
    ref share that run."""

    required = ("ref", "environment", "service", "apps")
    # A receipt re-check's `modal app history` reads, MODAL_HISTORY_READERS at once; a deliver is HTTP calls from the
    # runner's own process.
    memory_mb = 192
    deliver_memory_mb = 0
    old_instances_serve = True
    deploys_in_deliver = True
    shares_runs = True

    @property
    def environments(self) -> dict:
        return modal_settings()["environments"]

    @property
    def service_environments(self) -> dict:
        return modal_settings()["service_environments"]

    @property
    def run_marker(self) -> str:
        return modal_settings()["run_marker"]

    @property
    def workflows(self) -> dict:
        return modal_settings()["workflows"]

    @property
    def workflow_of(self) -> dict[str, str]:
        return {
            service: name
            for name, workflow in self.workflows.items()
            for service in [
                *workflow["services"],
                *([workflow["merge"]["service"]] if "merge" in workflow else []),
            ]
        }

    def workflow(self, target):
        return self.workflow_of[target["service"]]

    def _deploys(self, service):
        """Each service a dispatch of `service` deploys, as its app by environment: all of the workflow's for its
        merge service."""
        workflow = self.workflows[self.workflow_of[service]]
        if service == (workflow.get("merge") or {}).get("service"):
            return list(workflow["services"].values())
        return [workflow["services"][service]]

    def _guarded(self, environment):
        ref = self.environments[environment].get("ref")
        return f"{environment} on {ref}" if ref else environment

    def validate(self, target):
        if "sha" in target and (
            not isinstance(target["sha"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", target["sha"])
        ):
            raise RotationError("Modal pickup sha must be a reviewed full commit SHA")
        environment = target["environment"]
        if environment not in self.environments:
            raise RotationError(
                f"Modal pickup environment must be {' or '.join(self.environments)}"
            )
        guarded = self.environments[environment].get("ref")
        if guarded and target["ref"] != guarded:
            raise RotationError(
                f"{environment} Modal pickup must dispatch the guarded {guarded} branch"
            )
        if target["service"] not in self.workflow_of:
            raise RotationError(
                "Modal pickup service has no registered deploy workflow"
            )
        if not isinstance(target["apps"], list) or not all(
            isinstance(a, str) and a for a in target["apps"]
        ):
            raise RotationError("Modal pickup requires app names")
        deploys = self._deploys(target["service"])
        if not any(environment in apps for apps in deploys):
            allowed = dict.fromkeys(env for apps in deploys for env in apps)
            raise RotationError(
                f"satellite pickups require {' or '.join(map(self._guarded, allowed))}"
            )
        if set(target["apps"]) != {
            apps[environment] for apps in deploys if environment in apps
        }:
            raise RotationError(
                "Modal app inventory must match the workflow service and environment"
            )

    def modal_environment(self, target):
        return self.service_environments.get(
            target["service"], self.environments[target["environment"]]["modal"]
        )

    def dispatch_inputs(self, target):
        """The workflow_dispatch inputs of a target's deploy, apart from the per-run `run_inputs`."""
        return {
            name: value.format(
                environment=target["environment"], service=target["service"]
            )
            for name, value in self.workflows[self.workflow(target)]["inputs"].items()
        }

    def run_inputs(self, target, sha):
        inputs = self.workflows[self.workflow(target)].get("run_inputs") or {}
        if not inputs:
            return {}
        request = uuid.uuid4().hex
        return {
            name: value.format(request=request, sha=sha)
            for name, value in inputs.items()
        }

    def resources(self, target):
        workflow = self.workflow(target)
        inputs = self.dispatch_inputs(target)
        group = tuple(
            inputs[name] for name in self.workflows[workflow]["concurrency"]
        )
        return {("modal-workflow", workflow, *group)} | {
            ("modal-app", self.modal_environment(target), app)
            for app in target["apps"]
        }

    def merge_key(self, target):
        """A merging workflow's runs of one environment and ref are one run, whatever services they name."""
        merging = "merge" in self.workflows[self.workflow(target)]
        apart = {"sources", "service", "apps"} if merging else {"sources"}
        return json.dumps(
            {k: v for k, v in target.items() if k not in apart}, sort_keys=True
        )

    def merged(self, merged, group):
        if len({t["service"] for t in group}) > 1:
            service = self.workflows[self.workflow(merged)]["merge"]["service"]
            merged["service"] = service
            merged["apps"] = [
                apps[merged["environment"]] for apps in self._deploys(service)
            ]
        return merged

    def delivers(self, shared, target):
        return self.merge_key(target) == self.merge_key(shared)

    def run_covers(self, run, target, app):
        """A merging workflow's run of its merge service (or an alias it resolves to it) or of the one service that
        deploys `app` also delivers that app; any other workflow's run counts only under its own marker."""
        services = {target["service"]}
        workflow = self.workflows[self.workflow(target)]
        if merge := workflow.get("merge"):
            services |= {merge["service"], *merge["aliases"]} | {
                s
                for s, apps in workflow["services"].items()
                if apps.get(target["environment"]) == app
            }
        title = run.get("display_title", "")
        return any(
            title.endswith(
                self.run_marker.format(environment=target["environment"], service=s)
            )
            for s in services
        )

    def permissions(self, target):
        return Permissions(
            reads={*app_locations(), *modal_locations()}, clis={"gh", "modal"}
        )

    def deliver(self, ctx, credential, target, values, guard):
        return _modal(target, ctx.store, guard)

    def receipt_holds(self, ctx, target, receipt, since):
        from ..cutover import Cutover

        held, _ = pickup.status(
            target, since, ctx.store, ctx.signals, record=True, drain=False
        )
        return held is Cutover.CUT_OVER

    def verify(self, target, since, receipt, infisical, signals, drain):
        from ..cutover import modal_rows, parse_time

        env = self.modal_environment(target)
        rollovers = _modal_rollovers(env)
        apps = target["apps"]
        with ThreadPoolExecutor(min(len(apps), MODAL_HISTORY_READERS)) as pool:
            fetched = list(
                pool.map(
                    lambda app: _shared_modal(
                        infisical, ["modal", "app", "history", app, "--env", env, "--json"]
                    ),
                    apps,
                )
            )
        histories = {}
        deployments = {}
        for app, history in zip(apps, fetched):
            deploys = [
                row
                for row in modal_rows(history or [], "history")
                if (app, _modal_version(row)) not in rollovers
            ]
            if not deploys:
                return Observed(MODAL_NO_HISTORY.format(app=app))
            histories[app] = deploys
            deployments[app] = max(deploys, key=_modal_version)
        runs = {}
        for ref in _modal_app_runs(target, receipt).values():
            run_id = ref["run_id"]
            if run_id not in runs:
                runs[run_id] = shared_reads.read(
                    ("github-run", run_id), lambda: _github_run(infisical, run_id)
                )
        drain_from = receipt["pickup_result"].get("drain_from") or {
            app: _modal_run_deploy(histories[app], runs[ref["run_id"]], ref, deployments[app])["time_deployed"]
            for app, ref in _modal_app_runs(target, receipt).items()
        }
        stale = [
            app
            for app, ref in _modal_app_runs(target, receipt).items()
            if not _modal_run_delivered(
                target, app, ref, runs[ref["run_id"]], deployments[app]
            )
        ]
        if stale:
            replacement = _newer_modal_receipt(
                target,
                pickup._source_cutoff(target, since),
                receipt,
                deployments,
                histories,
                stale,
                drain_from,
                infisical,
            )
            if replacement is None:
                return Observed(MODAL_STALE_RECEIPT)
            receipt = replacement
            drain_from = replacement["pickup_result"]["drain_from"]
        for app, ref in _modal_app_runs(target, receipt).items():
            if parse_time(deployments[app]["time_deployed"]) <= parse_time(
                ref["started_at"]
            ):
                return Observed(MODAL_NOT_AT_PIN.format(app=app))
        # Draining is reported only after every app is at the pin and the sources still match; staging and dev, as
        # on Cloud Run, are not depended on.
        draining = None
        if drain and not pickup.nonprod(target):
            draining = _modal_draining(drain_from, _modal_containers(infisical, env, target["apps"]))
        return Observed(draining=draining, receipt=receipt)

    def duration_class(self, target):
        workflow = self.workflows[self.workflow(target)]
        merge = workflow.get("merge")
        if merge and target["service"] in (merge["service"], *merge["aliases"]):
            return merge.get("duration")
        return workflow.get("duration")


class ModalSecret(Consumer):
    """A Modal secret rewritten in place, read by its app at its next container start."""

    required = ("environment", "secret", "app", "keys")
    # The modal CLI peaked at 60 MB on `app rollover --help` (macOS); real calls load more.
    memory_mb = 192
    deploys_in_deliver = True

    def validate(self, target):
        from . import modal_secret

        modal_secret.validate(target)

    def resources(self, target):
        return {
            ("modal-app", target["environment"], target["app"]),
            ("modal-secret", target["environment"], target["secret"]),
            *([("modal-dict", target["environment"], target["dict"])] if "dict" in target else []),
        }

    def permissions(self, target):
        return Permissions(reads=set(modal_locations()), clis={"modal"})

    def deliver(self, ctx, credential, target, values, guard):
        return _modal_secret(target, values, ctx.store, guard)

    def verify(self, target, since, receipt, infisical, signals, drain):
        from ..cutover import parse_time
        from . import modal_secret

        result = receipt["pickup_result"]
        app, env = target["app"], target["environment"]
        # A snapshot container's rollover proves nothing by itself: what it restores with is what the Dict holds.
        if "dict" in target and not modal_secret.dict_holds(
            infisical, target, pickup._values(infisical, target)
        ):
            return Observed(
                f"Modal dict {target['dict']} does not hold the current source values"
            )
        history = _modal_history(infisical, app, env, shared=True)
        if _modal_version(history[0]) < int(str(result["version"]).lstrip("v")):
            return Observed(f"Modal {app} history is older than its pickup rollover")
        [rolled] = [row for row in history if row["version"] == result["version"]] or [
            None
        ]
        if rolled is None:
            return Observed(f"Modal {app} history lacks its pickup rollover")
        deployed = parse_time(rolled["time_deployed"])
        # Modal stamps whole seconds, so a listing begun a second after the stamp began after the rollover.
        listed_after = partial(
            _shared_modal, fetched_after=deployed + timedelta(seconds=1)
        )
        for row in _modal_containers(infisical, env, [app], first=listed_after):
            if row["app_name"] != app:
                continue
            try:
                started = parse_time(row["start_time"])
            except ValueError:
                return Observed(f"Modal {app} has a container of unknown age")
            # Equal second-granularity stamps cannot prove the container read the updated secret.
            if started <= deployed:
                return Observed(
                    f"Modal {app} has a container started at or before its pickup rollover"
                )
        return Observed()

    def expected_minutes(self, target):
        return 0


MODAL_REDEPLOY = ModalRedeploy()
MODAL_SECRET = ModalSecret()


def _modal_cli(infisical, args, *, expect_json=True):
    env = os.environ.copy()
    for location in modal_locations():
        value = resolved_value(infisical, location).reveal()
        if not value:
            raise RotationError(f"Modal pickup credential {location.key} is empty")
        env[location.key] = value
    return pickup._cli(args, env=env, expect_json=expect_json)


def _modal_history(infisical, app, env, *, shared=False):
    """The app's deploy history, newest version first; `shared` reuses the round's read, which a rollover's own
    before and after reads never do."""
    from ..cutover import modal_rows

    read = _shared_modal if shared else _modal_cli
    history = read(infisical, ["modal", "app", "history", app, "--env", env, "--json"])
    if not history:
        raise RotationError(f"Modal {app} has no deploy history")
    return sorted(
        modal_rows(history, "history"),
        key=lambda row: int(str(row["version"]).lstrip("v")),
        reverse=True,
    )


def _modal_version(row):
    return int(str(row["version"]).lstrip("v"))


def _modal_rollovers(env):
    """(app, version) of every rollover a modal-secret pickup journaled in `env`: it redeploys the deployed commit
    with an updated named secret, so the deploy before it still stands for every other credential's receipt."""
    return {
        (r["pickup_target"]["app"], _modal_version(r["pickup_result"]))
        for r in state.read_journal()
        if r.get("action") == "pickup"
        and r.get("mode") == "execute"
        and (r.get("pickup_target") or {}).get("kind") == "modal-secret"
        and r["pickup_target"].get("environment") == env
    }


def _modal_secret(target, values, infisical, guard):
    from . import modal_secret

    app, env = target["app"], target["environment"]
    before = _modal_version(_modal_history(infisical, app, env)[0])
    modal_secret.write(infisical, target, values)
    guard()
    # Rolling: old containers drain while new ones, which read the updated secret at start, take traffic.
    _modal_cli(
        infisical,
        ["modal", "app", "rollover", app, "--env", env, "--strategy", "rolling"],
        expect_json=False,
    )
    latest = _modal_history(infisical, app, env)[0]
    if _modal_version(latest) <= before:
        raise RotationError(f"Modal {app} rollover created no new deploy")
    return {"app": app, "version": latest["version"]}


def _shared_modal(infisical, args, fetched_after=None):
    return shared_reads.read(
        tuple(args), lambda: _modal_cli(infisical, args), fetched_after=fetched_after
    )


def _github_run(infisical, run_id):
    with GitHub(infisical) as github:
        return github.request("GET", f"actions/runs/{run_id}")


def _dispatched_run(github, run_id):
    """GitHub returns a dispatched run's id before its read side can serve it, so the first reads may 404."""
    return retry_until(
        DISPATCHED_RUN_VISIBLE_S,
        lambda: github.request("GET", f"actions/runs/{run_id}"),
        retry_on=(GitHubNotFound,),
        interval_s=DISPATCHED_RUN_PAUSE_S,
    )


def _modal(target, infisical, guard=lambda: None):
    from ..cutover import transient_failure

    workflow = MODAL_REDEPLOY.workflow(target)
    with GitHub(infisical) as github:
        sha = github.request("GET", f"commits/{target['ref']}")["sha"]
        if target.get("sha") and target["sha"] != sha:
            raise RotationError("Modal pickup ref differs from configured SHA")
        inputs = {
            **MODAL_REDEPLOY.run_inputs(target, sha),
            **MODAL_REDEPLOY.dispatch_inputs(target),
        }
        dispatch = github.request(
            "POST",
            f"actions/workflows/{workflow}/dispatches",
            {"ref": target["ref"], "inputs": inputs, "return_run_details": True},
        )
        run_id = dispatch["workflow_run_id"]
        deadline = time.monotonic() + 3600
        while True:
            try:
                run = _dispatched_run(github, run_id)
            except Exception as error:
                # The run goes on whatever this read hit, so a transient failure polls again.
                if not transient_failure(error) or time.monotonic() >= deadline:
                    raise
            else:
                if (
                    run["head_sha"] != sha
                    or run["head_branch"] != target["ref"]
                    or run["event"] != "workflow_dispatch"
                ):
                    raise RotationError(
                        "rotation workflow identity differs from dispatch"
                    )
                if run["status"] == "completed":
                    if run["conclusion"] != "success":
                        raise RotationError("rotation workflow did not succeed")
                    return {"run_id": run_id, "head_sha": sha, "workflow": workflow}
                if time.monotonic() >= deadline:
                    raise RotationError("rotation workflow timed out")
            try:
                guard()
            except BudgetStop as stop:
                stop.running = True
                raise
            time.sleep(10)


def _modal_containers(infisical, env, apps, first=_shared_modal):
    from ..cutover import modal_rows, parse_time

    args = ["modal", "container", "list", "--env", env, "--json"]
    for attempt in range(MODAL_START_ATTEMPTS):
        if attempt:
            time.sleep(MODAL_START_PAUSE_S)
        # A re-read must be live: the round's shared copy is the listing that lacked the start time.
        read = _modal_cli if attempt else first
        rows = modal_rows(read(infisical, args), "containers")
        try:
            for row in rows:
                if row["app_name"] in apps:
                    parse_time(row["start_time"])
        except ValueError:
            continue
        return rows
    return rows


def _modal_run_deploy(history, run, ref, newest):
    """The receipt's own run's deploy, since a run queued ahead can deploy a pre-propagation value after it started."""
    from ..cutover import parse_time

    return max(
        (
            row
            for row in history
            if parse_time(row["time_deployed"]) > parse_time(ref["started_at"]) and _modal_deployed_by(run, row)
        ),
        key=_modal_version,
        default=newest,
    )


def _modal_draining(drain_from, rows):
    from ..cutover import parse_time

    for app, since in drain_from.items():
        deployed = parse_time(since)
        for row in rows:
            if row["app_name"] == app:
                try:
                    started = parse_time(row["start_time"])
                except ValueError:
                    return MODAL_UNKNOWN_AGE.format(app=app)
                # Equal second-granularity stamps cannot prove the container uses the new deploy.
                if started <= deployed:
                    return MODAL_OLD_CONTAINER.format(app=app)
    return None


def _modal_deployed_by(run, deployment):
    """Same commit and deployed no later than the run ended, so a later local `modal deploy` at that commit is not
    the run's (`status` checks the start). Modal suffixes `*` to a dirty tree's commit, as a rebuilding run leaves it."""
    from ..cutover import parse_time

    commit = (deployment.get("commit") or "").removesuffix("*")
    return (
        len(commit) >= 7
        and run["head_sha"].startswith(commit)
        and parse_time(deployment["time_deployed"]) <= parse_time(run["updated_at"])
    )


def _modal_app_runs(target, receipt):
    """The run that delivered each app: one run for a dispatched receipt, or one per app once an app was redeployed
    by a later run of its own service."""
    result = receipt["pickup_result"]
    if "apps" in result:
        return result["apps"]
    return {
        app: {
            "run_id": result["run_id"],
            "head_sha": result["head_sha"],
            "started_at": receipt["started_at"],
        }
        for app in target["apps"]
    }


def _modal_run_delivered(target, app, ref, run, deployment):
    return (
        run["head_sha"] == ref["head_sha"]
        and ("sha" not in target or run["head_sha"] == target["sha"])
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["head_branch"] == target["ref"]
        and run["event"] in ("workflow_dispatch", "push")
        and MODAL_REDEPLOY.run_covers(run, target, app)
        and _modal_deployed_by(run, deployment)
    )


def _newer_modal_receipt(target, since, receipt, deployments, histories, stale, drain_from, infisical):
    from ..cutover import parse_time

    if target["ref"] != branch():
        return None
    workflow = MODAL_REDEPLOY.workflow(target)
    runs_by_app = _modal_app_runs(target, receipt)
    chosen = {}
    later_runs = []
    with GitHub(infisical) as github:
        page = 1
        while True:
            runs = github.request(
                "GET",
                f"actions/workflows/{workflow}/runs?branch={quote(target['ref'], safe='')}&status=success"
                f"&per_page=100&page={page}",
            )["workflow_runs"]
            for run in runs:
                started = parse_time(run["run_started_at"])
                if not (
                    started > since
                    and run["head_branch"] == target["ref"]
                    # A push deploy of a target-titled workflow bakes the same store values a dispatch would, and no
                    # rotation re-dispatches over it.
                    and run["event"] in ("workflow_dispatch", "push")
                    and run["status"] == "completed"
                    and run["conclusion"] == "success"
                    and ("sha" not in target or run["head_sha"] == target["sha"])
                ):
                    continue
                later_runs.append(run)
                for app in stale:
                    d = deployments[app]
                    if (
                        MODAL_REDEPLOY.run_covers(run, target, app)
                        and started > parse_time(runs_by_app[app]["started_at"])
                        and _modal_deployed_by(run, d)
                        and parse_time(d["time_deployed"]) > started
                        and (
                            app not in chosen
                            or started > parse_time(chosen[app]["run_started_at"])
                        )
                    ):
                        chosen[app] = run
            if len(runs) < 100:
                break
            page += 1
    if set(chosen) != set(stale):
        return None

    def built_after_propagation(app, row):
        return any(
            MODAL_REDEPLOY.run_covers(run, target, app)
            and _modal_deployed_by(run, row)
            and parse_time(row["time_deployed"]) > parse_time(run["run_started_at"])
            for run in later_runs
        )

    # Any deploy after the anchor that no post-propagation run made (a rollback, a hand deploy) may carry the old value.
    drain_from = {
        app: anchor
        if all(
            built_after_propagation(app, row)
            for row in histories[app]
            if parse_time(row["time_deployed"]) > parse_time(anchor)
        )
        else deployments[app]["time_deployed"]
        for app, anchor in drain_from.items()
    }
    apps = {
        **runs_by_app,
        **{
            app: {
                "run_id": run["id"],
                "head_sha": run["head_sha"],
                "started_at": run["run_started_at"],
            }
            for app, run in chosen.items()
        },
    }
    newest = max(apps.values(), key=lambda ref: parse_time(ref["started_at"]))
    result = {
        "run_id": newest["run_id"],
        "head_sha": newest["head_sha"],
        "workflow": workflow,
        "drain_from": drain_from,
    }
    if any(ref["run_id"] != newest["run_id"] for ref in apps.values()):
        result["apps"] = apps
    return {
        **receipt,
        "replacement": True,
        "started_at": min((ref["started_at"] for ref in apps.values()), key=parse_time),
        "ts": datetime.now(timezone.utc).isoformat(),
        "pickup_result": result,
    }


def modal_status(target, propagated_at: datetime, signals, drain: bool):
    from ..cutover import Cutover, _after

    deployed = signals.modal_latest_deploy(target)
    if _after(deployed, propagated_at):
        return Cutover.CUT_OVER, f"Modal {target} deployed {deployed.isoformat()}"
    shown = deployed.isoformat() if deployed else "never"
    return (
        Cutover.PENDING,
        f"Modal {target}: last deployed {shown}, before propagate",
    )
