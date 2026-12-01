# SPDX-License-Identifier: FSL-1.1-ALv2
"""A Kubernetes Deployment or StatefulSet that reads a rotated value at container start: the `kubernetes-rollout`
pickup restarts it the way `kubectl rollout restart` does and waits for the rollout, and the `kubernetes-rollout`
cutover signal (for a workload something else restarts, such as Reloader) checks the same thing without restarting.

A target names `workload` (`deployment/<name>` or `statefulset/<name>`), `namespace` and, optionally, the kubeconfig
`context`. The cluster comes from `consumers.kubernetes.kubeconfig` in the installation config, or the engine's own
service account in a cluster, signed in as the Kubernetes store does (bearer tokens only). It has cut over once the
rollout is complete and every ready pod the workload selects started after the secret changed; an older pod still
terminating is draining. A paused Deployment, or a StatefulSet with updateStrategy OnDelete or a rollingUpdate
partition, never rolls every pod on its own, so it is refused rather than waited for.
"""

import time
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

import httpx

from .. import grant_checks, installation
from ..ambient import progress
from ..interfaces import Consumer, Observed
from ..permissions import Grant, Permissions
from ..secret import RotationError
from ..stores.kubernetes import LABEL, _from_kubeconfig, _in_cluster

RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"
KINDS = {"deployment": "deployments", "statefulset": "statefulsets"}
POLL_S = 5
# Kubernetes' default progressDeadlineSeconds: a rollout stalled longer than this fails rather than finishing.
EXPECTED_MINUTES = 10


@cache
def client(context: str | None) -> httpx.Client:
    config = (installation.settings().get("consumers") or {}).get("kubernetes") or {}
    if not config.get("kubeconfig"):
        return _in_cluster()
    return _from_kubeconfig(installation.config_path().parent / Path(config["kubeconfig"]).expanduser(), context)


def workload_path(target: dict) -> str:
    kind, _, name = target["workload"].partition("/")
    return f"/apis/apps/v1/namespaces/{target['namespace']}/{KINDS[kind]}/{name}"


def validate(target: dict) -> None:
    kind, _, name = target["workload"].partition("/")
    if kind not in KINDS or not LABEL.match(name) or not LABEL.match(target["namespace"]):
        raise RotationError(
            "kubernetes-rollout needs workload deployment/<name> or statefulset/<name> and a namespace label"
        )


def _json(response: httpx.Response, what: str) -> dict:
    if not response.is_success:
        raise RotationError(f"Kubernetes {what} returned {response.status_code}")
    return response.json()


def _get(target: dict, path: str, what: str, **arguments) -> dict:
    try:
        response = client(target.get("context")).get(path, **arguments)
    except httpx.HTTPError as error:
        raise RotationError(f"Kubernetes {what} failed: {type(error).__name__}") from None
    return _json(response, what)


def refuse_stuck(workload: dict, label: str) -> None:
    """Raises for a workload whose rollout never completes on its own, which `kubectl rollout status` refuses too."""
    spec = workload["spec"]
    if spec.get("paused"):
        raise RotationError(f"{label}: the Deployment is paused, so it does not roll out until resumed")
    if workload["kind"] != "StatefulSet":
        return
    strategy = spec.get("updateStrategy") or {}
    if strategy.get("type", "RollingUpdate") != "RollingUpdate":
        raise RotationError(f"{label}: updateStrategy {strategy['type']} replaces a pod only when it is deleted")
    if partition := (strategy.get("rollingUpdate") or {}).get("partition", 0):
        raise RotationError(f"{label}: rollingUpdate partition {partition} keeps the pods below it on the old revision")


def rollout_waiting(workload: dict, generation: int, label: str) -> str | None:
    """What the rollout of `generation` still waits for, or None once it is complete, as `kubectl rollout status`
    decides it: every replica updated and available (ready for minReadySeconds), no old one left. Raises when the
    rollout stalled, or is unfinished and never progresses on its own."""
    status, spec = workload.get("status") or {}, workload["spec"]
    observed = status.get("observedGeneration", 0)
    if observed < generation:
        return f"{label}: controller has observed generation {observed}, not {generation}"
    for condition in status.get("conditions") or []:
        if condition.get("type") == "Progressing" and condition.get("reason") == "ProgressDeadlineExceeded":
            raise RotationError(f"{label}: rollout exceeded its progress deadline")
    wanted = spec.get("replicas", 1)
    updated, available, total = (
        status.get("updatedReplicas", 0),
        status.get("availableReplicas", 0),
        status.get("replicas", 0),
    )
    if updated < wanted or total > updated or available < updated:
        waiting = f"{label}: {updated} of {wanted} replicas updated, {available} available, {total} running"
    elif workload["kind"] == "StatefulSet" and status.get("currentRevision") != status.get("updateRevision"):
        waiting = f"{label}: StatefulSet revision {status.get('currentRevision')} is not yet {status.get('updateRevision')}"
    else:
        return None
    refuse_stuck(workload, label)
    return waiting


def old_pods(target: dict, workload: dict, since: datetime) -> tuple[list[str], list[str]]:
    """Pods the workload selects that started at or before `since`: (serving, terminating)."""
    selector = workload["spec"]["selector"]
    if selector.get("matchExpressions") or not selector.get("matchLabels"):
        raise RotationError(f"{target['workload']}: only a matchLabels selector can be checked")
    pods = _get(
        target,
        f"/api/v1/namespaces/{target['namespace']}/pods",
        "pod list",
        params={"labelSelector": ",".join(f"{k}={v}" for k, v in sorted(selector["matchLabels"].items()))},
    )["items"]
    from ..cutover import parse_time

    serving, terminating = [], []
    for pod in pods:
        started = (pod.get("status") or {}).get("startTime")
        if started and parse_time(started) > since:
            continue
        name = pod["metadata"]["name"]
        (terminating if pod["metadata"].get("deletionTimestamp") else serving).append(name)
    return serving, terminating


def observe(target: dict, since: datetime, generation: int | None) -> Observed:
    """The rollout of `generation` (else the workload's latest) complete, and no pod from before `since` serving."""
    label = f"{target['namespace']}/{target['workload']}"
    workload = _get(target, workload_path(target), f"GET {label}")
    waiting = rollout_waiting(workload, generation or workload["metadata"]["generation"], label)
    if waiting:
        return Observed(waiting)
    serving, terminating = old_pods(target, workload, since)
    if serving:
        return Observed(f"{label}: pods started before the secret changed: {', '.join(sorted(serving))}")
    if terminating:
        return Observed(draining=f"{label}: older pods still terminating: {', '.join(sorted(terminating))}")
    return Observed()


def restart(target: dict, stamp: str) -> int:
    """The rollout-restart annotation patch; returns the generation it made."""
    label = f"{target['namespace']}/{target['workload']}"
    try:
        response = client(target.get("context")).patch(
            workload_path(target),
            json={"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: stamp}}}}},
            headers={"Content-Type": "application/strategic-merge-patch+json"},
        )
    except httpx.HTTPError as error:
        raise RotationError(f"Kubernetes PATCH {label} failed: {type(error).__name__}") from None
    return _json(response, f"PATCH {label}")["metadata"]["generation"]


class KubernetesRollout(Consumer):
    required = ("namespace", "workload")
    # In-process HTTP calls, no child process (assumed).
    memory_mb = 64
    deploys_in_deliver = True

    def validate(self, target):
        validate(target)

    def resources(self, target):
        return {("kubernetes", target.get("context"), target["namespace"], target["workload"])}

    def permissions(self, target):
        """get and patch on the workload by name, and list on pods, which Kubernetes cannot scope to names."""
        kind, _, name = target["workload"].partition("/")
        workload = f"{target['namespace']}/{KINDS[kind]}.apps/{name}"
        return Permissions(
            grants={
                Grant("kubernetes", "get", workload),
                Grant("kubernetes", "patch", workload),
                Grant("kubernetes", "list", f"{target['namespace']}/pods"),
            }
        )

    def doctor(self, ctx, target):
        return grant_checks.kubernetes(client(target.get("context")), self.permissions(target).grants)

    def deliver(self, ctx, credential, target, values, guard):
        stamp = ctx.now().astimezone(timezone.utc).isoformat()
        label = f"{target['namespace']}/{target['workload']}"
        refuse_stuck(_get(target, workload_path(target), f"GET {label}"), label)
        generation = restart(target, stamp)
        progress(f"{label}: waiting for the rollout of generation {generation} to finish")
        while waiting := rollout_waiting(_get(target, workload_path(target), f"GET {label}"), generation, label):
            try:
                guard()
            except RotationError as stop:
                stop.add_note(f"last seen: {waiting}")
                raise
            time.sleep(POLL_S)
        return {"generation": generation, "restarted_at": stamp}

    def verify(self, target, since, receipt, infisical, signals, drain):
        seen = observe(target, since, receipt["pickup_result"]["generation"])
        return seen if drain or seen.pending else Observed()

    def duration_class(self, target):
        return "kubernetes-rollout"

    def expected_minutes(self, target):
        return EXPECTED_MINUTES


KUBERNETES_ROLLOUT = KubernetesRollout()


def rollout_status(target, propagated_at: datetime, signals, drain: bool):
    from ..cutover import Cutover

    validate(target)
    seen = observe(target, propagated_at, None)
    if seen.pending or (drain and seen.draining):
        return Cutover.PENDING, seen.pending or seen.draining
    return Cutover.CUT_OVER, f"{target['namespace']}/{target['workload']}: rolled out after the secret changed"
