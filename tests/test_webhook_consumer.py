# SPDX-License-Identifier: FSL-1.1-ALv2
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from freshkey import cutover, pickup, state
from freshkey.consumers import webhook
from freshkey.model import Location
from freshkey.secret import BudgetStop, RotationError

from freshkey.testing import FakeStore, from_entry

pytestmark = pytest.mark.real_cutover
NOW = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
SINCE = NOW - timedelta(seconds=1)
SOURCE = "prod:/billing:PAYMENTS_KEY"
TOKEN = "prod:/billing-hooks:HOOK_TOKEN"
TARGET = dict(
    kind="webhook",
    pickup_url="https://billing.test/reload",
    status_url="https://billing.test/status",
    token=TOKEN,
    sources=[SOURCE],
)
NEW_FP = hashlib.sha256(b"synthetic-new-payments-key").hexdigest()[:8]


class Service:
    """Reloads after `lag` status reads; reports `fingerprints` or, with `by_deploy`, a deploy time."""

    def __init__(self, by_deploy=False, lag=2):
        self.by_deploy, self.lag = by_deploy, lag
        self.running = hashlib.sha256(b"synthetic-old-payments-key").hexdigest()[:8]
        self.deployed = NOW - timedelta(days=1)
        self.posts: list[dict] = []
        self.pending: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer synthetic-hook-token"
        if request.url.path == "/reload":
            self.posts.append(json.loads(request.content))
            self.pending = self.lag
            return httpx.Response(202)
        if self.pending is not None:
            self.pending -= 1
            if self.pending <= 0:
                self.running = self.posts[-1]["fingerprints"]["PAYMENTS_KEY"]
                self.deployed = NOW + timedelta(minutes=1)
                self.pending = None
        if self.by_deploy:
            return httpx.Response(200, json={"deployed_at": self.deployed.isoformat()})
        return httpx.Response(200, json={"fingerprints": {"PAYMENTS_KEY": self.running}})


def install(monkeypatch, service):
    monkeypatch.setattr(webhook, "http", lambda: httpx.Client(transport=httpx.MockTransport(service)))
    monkeypatch.setattr(webhook, "POLL_S", 0)


@pytest.fixture
def world(state_dir):
    state.append(
        dict(credential="billing/payments", action="propagate", mode="execute", propagated_at=SINCE.isoformat(), old={})
    )
    store = FakeStore({SOURCE: "synthetic-new-payments-key", TOKEN: "synthetic-hook-token"})
    return SimpleNamespace(store=store, now=lambda: NOW)


def credential():
    return from_entry(
        dict(
            id="billing/payments",
            locations=[SOURCE],
            consumers=[{"kind": "plain", "name": "billing", "pickup": "redeploy", "pickups": [TARGET]}],
        )
    )


@pytest.mark.parametrize("by_deploy", [False, True])
def test_posts_fingerprints_and_polls_until_the_service_runs_them(world, monkeypatch, by_deploy):
    service = Service(by_deploy=by_deploy)
    install(monkeypatch, service)
    pickup.perform(world, credential())
    assert service.posts == [{"credential": "billing/payments", "fingerprints": {"PAYMENTS_KEY": NEW_FP}}]
    [receipt] = [r for r in state.read_journal() if r.get("action") == "pickup"]
    assert receipt["pickup_result"]["confirmed"] == ("deployed_at" if by_deploy else "fingerprints")
    assert "synthetic-" not in json.dumps(receipt)
    assert pickup.status(TARGET, SINCE, world.store, None)[0] is cutover.Cutover.CUT_OVER


def test_a_status_that_never_reports_the_new_fingerprint_stops_at_the_deadline(world, monkeypatch):
    service = Service(lag=10**6)
    install(monkeypatch, service)
    ticks = iter(range(1000))
    world.now = lambda: NOW + timedelta(minutes=next(ticks))
    with pytest.raises(BudgetStop) as stopped:
        pickup.perform(world, credential(), deadline=NOW + timedelta(minutes=15))
    assert any("never reported the new fingerprints" in note for note in stopped.value.__notes__)
    assert not [r for r in state.read_journal() if r.get("action") == "pickup"]
    assert pickup.status(TARGET, SINCE, world.store, None)[0] is cutover.Cutover.PENDING


def test_a_service_that_reverts_is_pending_again(world, monkeypatch):
    service = Service()
    install(monkeypatch, service)
    pickup.perform(world, credential())
    service.running = "0" * 64
    status, why = pickup.status(TARGET, SINCE, world.store, None)
    assert status is cutover.Cutover.PENDING and "neither the current fingerprints" in why


def test_a_status_without_either_signal_fails_loudly(world, monkeypatch):
    monkeypatch.setattr(
        webhook,
        "http",
        lambda: httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))),
    )
    with pytest.raises(RotationError, match="neither fingerprints nor deployed_at"):
        pickup.perform(world, credential())


@pytest.mark.parametrize(
    "change", [{"status_url": "http://billing.test/status"}, {"sources": [SOURCE, "prod:/other:PAYMENTS_KEY"]}]
)
def test_an_invalid_target_is_refused(change):
    with pytest.raises(RotationError):
        pickup.validate({**TARGET, **change})


def test_a_token_that_references_another_secret_is_refused_before_any_request(world, monkeypatch):
    monkeypatch.setattr(webhook, "http", lambda: pytest.fail("requested"))
    world.store.put(Location.parse(TOKEN), "${prod.billing.PAYMENTS_KEY}")
    with pytest.raises(RotationError, match="must hold a literal value, not a reference"):
        pickup.perform(world, credential())
