# SPDX-License-Identifier: FSL-1.1-ALv2
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from freshkey import cutover, pickup, state
from freshkey.consumers import kubernetes_rollout
from freshkey.secret import BudgetStop, RotationError

from freshkey.testing import FakeStore, from_entry

pytestmark = pytest.mark.real_cutover
NOW = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
SOURCE = "prod:/api:DATABASE_PASSWORD"
TARGET = dict(kind="kubernetes-rollout", namespace="shop", workload="deployment/api", sources=[SOURCE])


def stamp(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


class Cluster:
    """One Deployment (or StatefulSet) and its pods; each GET of the workload advances a started rollout one step."""

    def __init__(self, kind="Deployment"):
        self.kind = kind
        self.generation = 4
        self.status = dict(
            observedGeneration=4,
            replicas=2,
            updatedReplicas=2,
            readyReplicas=2,
            availableReplicas=2,
            currentRevision="r1",
            updateRevision="r1",
        )
        self.spec: dict = {}
        self.pods = [self.pod("api-old-1", NOW - timedelta(days=1)), self.pod("api-old-2", NOW - timedelta(days=1))]
        self.steps: list[dict] = []
        self.patches: list[tuple[str, dict]] = []
        self.stalled = False

    @staticmethod
    def pod(name, started, terminating=False):
        metadata = {"name": name, **({"deletionTimestamp": stamp(NOW)} if terminating else {})}
        return {"metadata": metadata, "status": {"startTime": stamp(started)}}

    def workload(self):
        return {
            "kind": self.kind,
            "metadata": {"generation": self.generation},
            "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "api"}}, **self.spec},
            "status": dict(self.status),
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/namespaces/shop/pods":
            assert request.url.params["labelSelector"] == "app=api"
            return httpx.Response(200, json={"items": self.pods})
        assert path in {"/apis/apps/v1/namespaces/shop/deployments/api", "/apis/apps/v1/namespaces/shop/statefulsets/api"}
        if request.method == "PATCH":
            self.patches.append((request.headers["content-type"], json.loads(request.content)))
            self.generation += 1
            self.steps = [
                dict(observedGeneration=self.generation, updatedReplicas=1, readyReplicas=2, replicas=3),
                dict(updatedReplicas=2, readyReplicas=2, replicas=3, updateRevision="r2"),
                dict(updatedReplicas=2, readyReplicas=2, replicas=2, currentRevision="r2"),
            ]
            return httpx.Response(200, json=self.workload())
        if self.steps and not self.stalled:
            self.status.update(self.steps.pop(0))
            if not self.steps:
                started = NOW + timedelta(seconds=30)
                self.pods = [self.pod("api-new-1", started), self.pod("api-new-2", started)]
        return httpx.Response(200, json=self.workload())


@pytest.fixture
def cluster(monkeypatch):
    fake = Cluster()
    monkeypatch.setattr(
        kubernetes_rollout,
        "client",
        lambda context: httpx.Client(base_url="https://k8s.test", transport=httpx.MockTransport(fake)),
    )
    monkeypatch.setattr(kubernetes_rollout, "POLL_S", 0)
    return fake


def credential():
    return from_entry(
        dict(id="db/shop", locations=[SOURCE], consumers=[{"kind": "plain", "name": "api", "pickup": "redeploy", "pickups": [TARGET]}])
    )


@pytest.fixture
def world(state_dir):
    state.append(
        dict(
            credential="db/shop",
            action="propagate",
            mode="execute",
            propagated_at=(NOW - timedelta(seconds=1)).isoformat(),
            old={},
        )
    )
    return SimpleNamespace(store=FakeStore({SOURCE: "new-password"}), now=lambda: NOW)


def test_restarts_waits_for_the_rollout_and_proves_every_pod_is_new(world, cluster):
    assert pickup.status(TARGET, NOW, world.store, None)[0] is cutover.Cutover.PENDING
    pickup.perform(world, credential())
    [(content_type, body)] = cluster.patches
    assert content_type == "application/strategic-merge-patch+json"
    assert body == {"spec": {"template": {"metadata": {"annotations": {kubernetes_rollout.RESTARTED_AT: NOW.isoformat()}}}}}
    [receipt] = [r for r in state.read_journal() if r.get("action") == "pickup"]
    assert receipt["pickup_result"] == {"generation": 5, "restarted_at": NOW.isoformat()}
    assert "new-password" not in json.dumps(receipt)
    assert pickup.status(TARGET, NOW - timedelta(seconds=1), world.store, None)[0] is cutover.Cutover.CUT_OVER


def test_an_old_ready_pod_is_pending_and_an_old_terminating_pod_is_draining(cluster):
    since = NOW - timedelta(hours=1)
    cluster.pods = [Cluster.pod("api-new", NOW), Cluster.pod("api-old", NOW - timedelta(hours=2))]
    status, why = kubernetes_rollout.rollout_status({"namespace": "shop", "workload": "deployment/api"}, since, None, True)
    assert status is cutover.Cutover.PENDING and "api-old" in why
    cluster.pods[1] = Cluster.pod("api-old", NOW - timedelta(hours=2), terminating=True)
    status, why = kubernetes_rollout.rollout_status({"namespace": "shop", "workload": "deployment/api"}, since, None, True)
    assert status is cutover.Cutover.PENDING and "terminating" in why
    status, _ = kubernetes_rollout.rollout_status({"namespace": "shop", "workload": "deployment/api"}, since, None, False)
    assert status is cutover.Cutover.CUT_OVER


def test_a_rollout_that_never_finishes_stops_at_the_window_deadline_without_a_receipt(world, cluster):
    cluster.stalled = True
    ticks = iter(range(1000))
    world.now = lambda: NOW + timedelta(minutes=next(ticks))
    with pytest.raises(BudgetStop) as stopped:
        pickup.perform(world, credential(), deadline=NOW + timedelta(minutes=15))
    assert "last seen: shop/deployment/api: controller has observed generation 4, not 5" in stopped.value.__notes__
    assert not [r for r in state.read_journal() if r.get("action") == "pickup"]


def test_a_rollout_past_its_progress_deadline_fails_at_once(world, cluster):
    cluster.stalled = True
    cluster.status["conditions"] = [{"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}]
    cluster.status["observedGeneration"] = 99
    with pytest.raises(RotationError, match="exceeded its progress deadline"):
        pickup.perform(world, credential())


def test_a_statefulset_waits_for_its_update_revision(monkeypatch):
    fake = Cluster("StatefulSet")
    fake.status.update(updateRevision="r2")
    monkeypatch.setattr(
        kubernetes_rollout,
        "client",
        lambda context: httpx.Client(base_url="https://k8s.test", transport=httpx.MockTransport(fake)),
    )
    status, why = kubernetes_rollout.rollout_status(
        {"namespace": "shop", "workload": "statefulset/api"}, NOW - timedelta(days=2), None, True
    )
    assert status is cutover.Cutover.PENDING and "revision r1 is not yet r2" in why


def test_ready_pods_short_of_min_ready_seconds_are_not_yet_available(cluster):
    cluster.status.update(availableReplicas=1)
    status, why = kubernetes_rollout.rollout_status(
        {"namespace": "shop", "workload": "deployment/api"}, NOW - timedelta(days=2), None, True
    )
    assert status is cutover.Cutover.PENDING and "1 available" in why


@pytest.mark.parametrize(
    "kind, spec, reason",
    [
        ("Deployment", {"paused": True}, "is paused"),
        ("StatefulSet", {"updateStrategy": {"type": "OnDelete"}}, "OnDelete replaces a pod only when it is deleted"),
        ("StatefulSet", {"updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"partition": 1}}}, "partition 1"),
    ],
)
def test_a_rollout_that_never_progresses_on_its_own_fails_before_restarting(world, cluster, kind, spec, reason):
    cluster.kind, cluster.spec = kind, spec
    with pytest.raises(RotationError, match=reason):
        pickup.perform(world, credential())
    assert cluster.patches == []


def test_an_unsupported_workload_is_refused():
    with pytest.raises(RotationError, match="deployment/<name> or statefulset/<name>"):
        pickup.validate({**TARGET, "workload": "daemonset/api"})
