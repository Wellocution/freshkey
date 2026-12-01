# SPDX-License-Identifier: FSL-1.1-ALv2
"""The window's recovery pass retires credentials concurrently: the same decisions as one at a time, revokes in
turns, no revoke after a stop or the kill switch, and retirements sharing a deploy target never overlap."""

import threading
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import cli, cutover, shared_reads, state, window
from freshkey.gate import Usage
from freshkey.model import Location
from freshkey.secret import RotationError

from . import test_window
from .test_window import CONFIG, REGISTRY, START, FakeVendor, Monotonic, entry, prod_sync
from freshkey.testing import from_document, from_entry

world = test_window.world
PLAIN = ["dev-r3", "dev-r0", "staging-r1", "prod-r3", "prod-r0"]


class Pickups:
    """Each credential's pickup is one webhook update; `shared` puts the named credentials on one audience."""

    def __init__(self, monkeypatch, shared=(), barrier=None, hold_until=None):
        self.lock = threading.Lock()
        self.running: dict[str, int] = {}
        self.overlap: dict[str, int] = {}
        self.most = 0
        self.now = 0
        self.barrier = barrier
        self.hold_until = hold_until
        self.held_enough = threading.Event()
        self.shared = set(shared)
        monkeypatch.setattr(window.pickup, "targets", self.targets)
        monkeypatch.setattr(window.pickup, "perform", self.perform)

    def audience(self, cid):
        return "shared" if cid in self.shared else cid

    def targets(self, credential):
        return [
            {
                "kind": "webhook",
                "token": "prod:/vendors/webhook:TOKEN",
                "audience": f"prod:/vendors/webhook:{self.audience(credential.id)}",
                "url": "https://api.example.com/hook",
                "sources": [str(loc) for loc in credential.locations],
            }
        ]

    def perform(self, ctx, credential, **kwargs):
        audience = self.audience(credential.id)
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
            if self.hold_until and self.now >= self.hold_until:
                self.held_enough.set()
            self.running[audience] = self.running.get(audience, 0) + 1
            self.overlap[audience] = max(
                self.overlap.get(audience, 0), self.running[audience]
            )
        try:
            if self.barrier is not None:
                self.barrier.wait(timeout=5)
            elif self.hold_until:
                self.held_enough.wait(timeout=5)
                threading.Event().wait(0.05)
            else:
                threading.Event().wait(0.05)
        finally:
            with self.lock:
                self.now -= 1
                self.running[audience] -= 1


def rotate_all(world, monkeypatch, registry=REGISTRY):
    """Every credential written once; the next run, past the soak, only retires."""
    world.run(registry=registry)
    world.clock.offset += timedelta(days=7)
    monkeypatch.setattr(window, "rotation_due", lambda credential, today: False)


def decisions(result):
    return {
        o.label: (o.status, o.actions[:1], (o.reason or "").split(";")[0])
        for o in result["outcomes"]
    }


@pytest.mark.parametrize("workers", [1, 6])
def test_concurrent_retirements_decide_as_serial_ones(world, monkeypatch, workers):
    monkeypatch.setattr(window, "retire_workers", lambda: workers)
    rotate_all(world, monkeypatch)
    pickups = Pickups(monkeypatch, hold_until=3 if workers > 2 else None)
    FakeVendor.usage_signal.update({"prod-r3": Usage.FAILED, "dev-r0": Usage.FAILED})
    result = world.run()
    assert decisions(result) == {
        "dev-r3": ("done", ["revoked"], ""),
        "dev-r0": ("blocked", ["revoke"], "usage: a usage source failed, so disuse is not established"),
        "staging-r1": ("done", ["revoked"], ""),
        "prod-r3": ("blocked", ["revoke"], "usage: a usage source failed, so disuse is not established"),
        "prod-r0": ("done", ["revoked"], ""),
    }
    assert sorted(FakeVendor.revoked) == ["dev-r3", "prod-r0", "staging-r1"]
    assert result["stopped"] is None
    # One lane's bound: the non-prod lane's pickups run beside the prod retirements.
    assert (pickups.most > 2) == (workers > 2)


def test_a_failing_check_does_not_change_another_credentials_decision(world, monkeypatch):
    monkeypatch.setattr(window, "retire_workers", lambda: 6)
    rotate_all(world, monkeypatch)
    Pickups(monkeypatch)
    usage = FakeVendor.usage

    def flaky(self, old, since):
        if self.credential.id == "staging-r1":
            raise RotationError("usage API returned 503")
        return usage(self, old, since)

    monkeypatch.setattr(FakeVendor, "usage", flaky)
    result = world.run()
    by_label = {o.label: o for o in result["outcomes"]}
    assert by_label["staging-r1"].status == "error"
    assert "usage API returned 503" in by_label["staging-r1"].reason
    assert sorted(FakeVendor.revoked) == ["dev-r0", "dev-r3", "prod-r0", "prod-r3"]
    assert result["stopped"] is None


def prod_pair(world, monkeypatch):
    registry = {
        "credentials": [e for e in REGISTRY["credentials"] if e["id"] in PLAIN[3:]]
    }
    world.fake.sync_list = [
        prod_sync("/vendors/prod-r3", auto_redeploy=False),
        prod_sync("/vendors/prod-r0", auto_redeploy=False),
    ]
    rotate_all(world, monkeypatch, registry)
    return registry


def test_a_health_failure_after_one_revoke_holds_back_a_retirement_already_running(
    world, monkeypatch
):
    registry = prod_pair(world, monkeypatch)
    Pickups(monkeypatch, barrier=threading.Barrier(2))
    revoke = FakeVendor.revoke

    def then_unhealthy(self, old, prior_values):
        world.health["status"] = 503
        return revoke(self, old, prior_values)

    monkeypatch.setattr(FakeVendor, "revoke", then_unhealthy)
    result = world.run(registry=registry)
    assert len(FakeVendor.revoked) == 1
    [first] = FakeVendor.revoked
    outcomes = {o.label: o for o in result["outcomes"]}
    assert outcomes[first].reason == "prod health check failed after the revoke"
    [other] = set(outcomes) - {first}
    assert outcomes[other].status == "waiting"
    assert "not revoked, the window stopped first" in outcomes[other].reason
    assert result["paused"] is True and world.switch["set"] == 1


def test_a_kill_switch_set_during_the_pickups_stops_every_revoke(world, monkeypatch):
    registry = prod_pair(world, monkeypatch)
    barrier = threading.Barrier(2, action=lambda: set_switch(world))
    Pickups(monkeypatch, barrier=barrier)
    result = world.run(registry=registry)
    assert FakeVendor.revoked == []
    assert all(o.status == "waiting" for o in result["outcomes"])
    assert all("kill switch" in o.reason for o in result["outcomes"])
    assert "kill switch" in result["stopped"]
    assert all(state.pending_propagations(cid) for cid in PLAIN[3:])


def test_a_kill_switch_set_during_the_usage_gate_stops_the_revoke(world, monkeypatch):
    registry = prod_pair(world, monkeypatch)
    Pickups(monkeypatch)
    usage = FakeVendor.usage

    def then_paused(self, old, since):
        set_switch(world)
        return usage(self, old, since)

    monkeypatch.setattr(FakeVendor, "usage", then_paused)
    result = world.run(registry=registry)
    assert FakeVendor.revoked == []
    assert all(o.status == "waiting" for o in result["outcomes"])
    assert all("kill switch" in o.reason for o in result["outcomes"])
    assert all(state.pending_propagations(cid) for cid in PLAIN[3:])


def set_switch(world):
    world.switch["paused_after"] = world.switch["reads"]


def test_retirements_sharing_a_deploy_target_never_overlap(world, monkeypatch):
    rotate_all(world, monkeypatch)
    pickups = Pickups(monkeypatch, shared={"dev-r3", "prod-r0"}, hold_until=2)
    result = world.run()
    assert pickups.overlap["shared"] == 1
    assert pickups.most > 1
    assert sorted(FakeVendor.revoked) == sorted(PLAIN)
    assert result["stopped"] is None


def test_a_retirement_whose_targets_cannot_be_read_waits_to_run_alone_and_blocks_only_itself(
    world, monkeypatch
):
    rotate_all(world, monkeypatch)
    pickups = Pickups(monkeypatch)
    readable = pickups.targets

    def targets(credential):
        if credential.id == "prod-r3":
            raise RotationError("pickup requires explicit store sources")
        return readable(credential)

    monkeypatch.setattr(window.pickup, "targets", targets)
    result = world.run()
    # Only it is blocked; every other unit retires and the window goes on.
    assert "prod-r3" not in FakeVendor.revoked
    [blocked] = [o for o in result["outcomes"] if o.label == "prod-r3"]
    assert blocked.status == "blocked" and "explicit store sources" in blocked.reason
    assert not result["stopped"]


def test_a_retirement_whose_targets_cannot_be_read_runs_alone(monkeypatch):
    credential = from_entry(entry("odd", "R3", ["dev:/vendors/odd:KEY"]))

    def unreadable(credential):
        raise RotationError("pickup requires explicit store sources")

    monkeypatch.setattr(window.pickup, "targets", unreadable)
    assert window.retirement_resources(credential) is window.ALONE


def test_cutover_reads_count_as_a_retirements_resources():
    credential = from_entry(
        entry(
            "reader",
            "R3",
            ["prod:/vendors/reader:KEY"],
            consumers=[
                {"kind": "store-scope", "scope": "prod:/backend", "pickup": "redeploy", "signals": [{"kind": "modal", "app": "prod/app-a"}, {"kind": "modal", "app": "worker"}, {"kind": "cloud_run", "service": "orders-api", "region": "eu"}]},
            ],
        )
    )
    assert window.retirement_resources(credential) == {
        ("modal-app", "prod", "app-a"),
        ("modal-app", "prod", "worker"),
        ("cloud-run-revision", "example-project-1234", "eu", "orders-api"),
    }


def test_outside_a_round_every_read_is_live():
    calls = []
    assert shared_reads.read("k", lambda: calls.append(1) or len(calls)) == 1
    assert shared_reads.read("k", lambda: calls.append(1) or len(calls)) == 2


def test_a_round_fetches_a_key_once_for_every_thread():
    calls = []
    gate = threading.Event()

    def fetch():
        calls.append(1)
        gate.wait(5)
        return {"rows": [1]}

    results = []
    with shared_reads.round_():
        threads = [
            threading.Thread(
                target=lambda: results.append(shared_reads.read("k", fetch))
            )
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        gate.set()
        for thread in threads:
            thread.join(5)
        results[0]["rows"].append(2)
        assert shared_reads.read("k", fetch) == {"rows": [1]}
    assert len(calls) == 1 and len(results) == 4


def test_a_read_overlapping_a_deploy_is_not_kept(monkeypatch):
    calls = []

    def fetch_during_deploy():
        calls.append(1)
        shared_reads.invalidate()
        return len(calls)

    with shared_reads.round_():
        assert shared_reads.read("k", fetch_during_deploy) == 1
        assert shared_reads.read("k", lambda: calls.append(1) or len(calls)) == 2
        assert shared_reads.read("k", lambda: 99) == 2
        shared_reads.invalidate()
        assert shared_reads.read("k", lambda: 3) == 3


def test_a_failed_or_expired_read_is_fetched_again(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(shared_reads, "monotonic", lambda: clock[0])

    def failing():
        raise RotationError("gcloud exited 1")

    with shared_reads.round_():
        with pytest.raises(RotationError):
            shared_reads.read("k", failing)
        assert shared_reads.read("k", lambda: 1) == 1
        clock[0] += shared_reads.SHARED_READ_TTL_S - 1
        assert shared_reads.read("k", lambda: 2) == 1
        clock[0] += 1
        assert shared_reads.read("k", lambda: 3) == 3


def test_a_read_after_an_outside_deploy_reuses_only_a_later_copy():
    with shared_reads.round_():
        before = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert shared_reads.read("k", lambda: 1) == 1
        assert shared_reads.read("k", lambda: 2, fetched_after=before) == 1
        deployed = datetime.now(timezone.utc)
        assert shared_reads.read("k", lambda: 3, fetched_after=deployed) == 3
        assert shared_reads.read("k", lambda: 4) == 3
        rolled = datetime.now(timezone.utc) + timedelta(milliseconds=200)
        begun = shared_reads.read(
            "k", lambda: datetime.now(timezone.utc), fetched_after=rolled
        )
        assert begun > rolled
    rolled = datetime.now(timezone.utc) + timedelta(milliseconds=200)
    assert shared_reads.read(
        "k", lambda: datetime.now(timezone.utc), fetched_after=rolled
    ) > rolled


def test_a_pickup_deploy_drops_the_rounds_reads(world, monkeypatch):
    """A read kept before a deploy is never served after it."""
    credential = from_entry(entry("deployer", "R3", ["dev:/vendors/deployer:KEY"]))
    target = {"kind": "webhook", "audience": "a", "sources": []}
    monkeypatch.setattr(
        window.pickup,
        "_deploy_one",
        lambda *args: (START, {}, {"webhook_id": "d1"}),
    )
    monkeypatch.setattr(window.pickup, "_values", lambda infisical, target: {})
    guard = window.pickup.Guard(world.ctx.now, None)
    with shared_reads.round_():
        assert shared_reads.read("k", lambda: "before") == "before"
        window.pickup._perform_one(world.ctx, credential, target, None, guard)
        assert shared_reads.read("k", lambda: "after") == "after"


@pytest.mark.real_cutover
def test_a_units_check_and_its_next_gate_fetch_each_deploy_read_once(world, monkeypatch):
    registry, *_ = test_window.daily_dual(world, monkeypatch)
    evaluate = cutover.evaluate
    fetched = []

    def reading(*args, **kwargs):
        before = len(fetched)
        shared_reads.read(("modal", "app", "history", "scorer"), lambda: fetched.append(1))
        reads.append(len(fetched) > before)
        return evaluate(*args, **kwargs)

    reads = []
    monkeypatch.setattr(cutover, "evaluate", reading)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    assert reads[:2] == [True, False]


def test_a_pending_units_next_poll_fetches_again(world, monkeypatch):
    credential = cli.registry.credential(from_document(test_window.daily_pair(world)), "keys/test")
    fetched = []

    def evaluate(*args, **kwargs):
        shared_reads.read(("modal", "app", "history", "scorer"), lambda: fetched.append(1))
        status = cutover.Cutover.CUT_OVER if len(fetched) > 1 else cutover.Cutover.PENDING
        return [cutover.ConsumerStatus("prod:/api", "sync-redeploy", status)]

    monkeypatch.setattr(window.cutover, "evaluate", evaluate)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    checks = window.Window(world.ctx, {**CONFIG, "deploy_timeout_s": 60}, True)
    unit = window.Unit(credential, "prod", Location.parse("prod:/api:SIGNING_SECRET"))
    with shared_reads.round_():
        decision = checks._cutover_wait(unit, START)
    assert decision.allowed, decision.reason
    assert len(fetched) == 2


def test_a_round_joined_by_another_thread_outlives_the_thread_that_opened_it():
    opened, left, fetched = threading.Event(), threading.Event(), []

    def first():
        with shared_reads.round_():
            opened.set()
            left.wait(timeout=5)

    def second():
        opened.wait(timeout=5)
        with shared_reads.round_():
            shared_reads.read("k", lambda: fetched.append(1))
            left.set()
            thread.join(timeout=5)
            shared_reads.read("k", lambda: fetched.append(1))

    thread = threading.Thread(target=first)
    thread.start()
    second()
    assert len(fetched) == 1
    assert shared_reads._active is None


def test_a_failed_pickup_of_one_retirement_leaves_the_others_revoke_running(
    world, monkeypatch
):
    """Revokes keep unit order: prod-r0's quick pickup waits for prod-r3's slow one, whose failure stops only prod-r3."""
    registry = {
        "credentials": [
            e for e in REGISTRY["credentials"] if e["id"] in ("prod-r3", "prod-r0")
        ]
    }
    rotate_all(world, monkeypatch, registry)
    Pickups(monkeypatch)
    quick_done = threading.Event()

    def perform(ctx, credential, **kwargs):
        if credential.id == "prod-r3":
            quick_done.wait(5)
            threading.Event().wait(0.1)
            raise RotationError("Worker deploy failed")
        quick_done.set()

    monkeypatch.setattr(window.pickup, "perform", perform)
    result = world.run(registry=registry)
    assert FakeVendor.revoked == ["prod-r0"]
    outcomes = {o.label: o for o in result["outcomes"]}
    assert "pickup recovery failed" in outcomes["prod-r3"].reason
    assert outcomes["prod-r0"].status == "done"
    assert not result["stopped"] and not result["paused"]
