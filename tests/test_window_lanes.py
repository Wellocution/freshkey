# SPDX-License-Identifier: FSL-1.1-ALv2
"""The window's lanes: prod and non-prod run side by side and neither waits for the other, a prod stop ends new work in
both, a non-prod failure leaves prod running, and prod's mints and writes overlap the recovery pass only where a
retirement allows it. Each blocking wait below would time out on a serial window."""

import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest

from freshkey import cutover, reach_map, runner, state, window
from freshkey.interfaces import Observed
from freshkey.model import FolderDescription, Location
from freshkey.secret import RotationError

from . import test_window
from .test_window import (
    START,
    Deploy,
    FakeVendor,
    entry,
    labels,
    prod_sync,
    rendered_map,
    runner_reach_map,
    short_soak,
)
from freshkey.testing import from_entry

world = test_window.world
WAIT_S = 5


def webhook_target(credential, audience):
    return {
        "kind": "webhook",
        "token": "prod:/vendors/webhook:TOKEN",
        "audience": f"prod:/vendors/webhook:{audience}",
        "url": "https://api.example.com/hook",
        "sources": [str(loc) for loc in credential.locations],
    }


def audience(target):
    return Location.parse(target["audience"]).key


def on_mint(monkeypatch, hooks):
    """Runs `hooks[credential id]` inside that credential's mint."""
    mint = FakeVendor.mint

    def hooked(self, old):
        hooks.get(self.credential.id, lambda: None)()
        return mint(self, old)

    monkeypatch.setattr(FakeVendor, "mint", hooked)


def written_flag(world, env):
    """An event set once a batch for `env` reached Infisical."""
    written = threading.Event()
    send = world.fake.write

    def sending(request):
        send(request)
        if request.env == env:
            written.set()

    world.fake.write = sending
    return written


def two_lanes(world):
    return {
        "credentials": [
            short_soak(world, "dev-first", env="dev"),
            short_soak(world, "staging-next", env="staging"),
            short_soak(world, "prod-short", env="prod"),
        ]
    }


def test_a_slow_staging_step_does_not_delay_prod(world, monkeypatch):
    prod_written = written_flag(world, "prod")
    seen = []
    on_mint(
        monkeypatch, {"staging-next": lambda: seen.append(prod_written.wait(WAIT_S))}
    )
    result = world.run(registry=two_lanes(world))
    assert seen == [True]
    assert labels(result, "done") == ["dev-first", "staging-next", "prod-short"]
    assert result["stopped"] is None


def test_a_prod_stop_halts_the_nonprod_lane_and_sets_the_switch(world, monkeypatch):
    stopped = threading.Event()
    stop_every_lane = window.stop_every_lane

    def noticed(why):
        stop_every_lane(why)
        stopped.set()

    monkeypatch.setattr(window, "stop_every_lane", noticed)
    seen = []
    on_mint(monkeypatch, {"dev-first": lambda: seen.append(stopped.wait(WAIT_S))})
    registry = two_lanes(world)
    world.fake.sync_list = [prod_sync("/vendors/prod-short", auto_redeploy=True)]
    world.health["status"] = 503
    result = world.run(registry=registry)
    assert seen == [True]
    assert "the forward deploy failed again" in result["stopped"]
    assert result["paused"] and world.switch["set"] == 1
    # The minted dev credential is given back unwritten, and staging never starts.
    assert {request.env for request in world.fake.batches} == {"prod"}
    assert not state.pending_propagation("dev-first")
    assert labels(result) == ["dev-first", "prod-short"]
    assert window.kill_switch_stop() is None


def test_a_prod_stop_sets_the_switch_while_the_nonprod_lane_still_runs(
    world, monkeypatch
):
    switched = threading.Event()
    set_kill_switch = window.set_kill_switch

    def noting():
        set_kill_switch()
        switched.set()

    monkeypatch.setattr(window, "set_kill_switch", noting)
    seen = []
    on_mint(monkeypatch, {"dev-first": lambda: seen.append(switched.wait(WAIT_S))})
    registry = two_lanes(world)
    world.fake.sync_list = [prod_sync("/vendors/prod-short", auto_redeploy=True)]
    world.health["status"] = 503
    result = world.run(registry=registry)
    assert seen == [True]
    assert result["paused"] and world.switch["set"] == 1


def test_a_prod_deadline_stop_is_unpaused_whatever_the_nonprod_lane_read(
    world, monkeypatch
):
    monkeypatch.setattr(window, "unit_reserve", lambda: timedelta(days=30))
    result = world.run(registry=two_lanes(world))
    assert result["at_deadline"] and not result["paused"]
    assert world.switch["set"] == 0


def test_a_nonprod_failure_leaves_prod_running(world, monkeypatch):
    registry = two_lanes(world)
    FakeVendor.fail_cleanup.add("dev-first")
    noted = threading.Event()
    went_on = window.went_on

    def noting(*args):
        answer = went_on(*args)
        noted.set()
        return answer

    monkeypatch.setattr(window, "went_on", noting)
    seen = []
    on_mint(monkeypatch, {"prod-short": lambda: seen.append(noted.wait(WAIT_S))})
    result = world.run(registry=registry)
    assert seen == [True]
    outcomes = {outcome.label: outcome for outcome in result["outcomes"]}
    assert outcomes["dev-first"].status == "error"
    assert outcomes["prod-short"].actions == ["rotated"]
    assert result["stopped"] is None and world.switch["set"] == 0
    assert any(
        note.startswith("non-prod stop, the window went on: ")
        for note in result["notes"]
    )


def test_a_crashing_prod_lane_sets_the_switch_and_still_raises(world, monkeypatch):
    def crash(*args):
        raise ValueError("unexpected")

    monkeypatch.setattr(window, "run_prod", crash)
    with pytest.raises(ValueError, match="unexpected"):
        world.run(registry=two_lanes(world))
    assert world.switch["set"] == 1


def test_a_crash_says_when_the_switch_could_not_be_set(world, monkeypatch):
    def crash(*args):
        raise ValueError("unexpected")

    def unreachable():
        raise RotationError("ssm down")

    monkeypatch.setattr(window, "run_prod", crash)
    monkeypatch.setattr(window, "set_kill_switch", unreachable)
    with pytest.raises(ValueError) as raised:
        world.run(registry=two_lanes(world))
    assert "ssm down" in raised.value.__notes__[0]


def test_a_crashing_nonprod_lane_is_a_note_and_prod_finishes(world, monkeypatch):
    def crash(*args):
        raise ValueError("unexpected")

    monkeypatch.setattr(window, "run_nonprod", crash)
    result = world.run(registry=two_lanes(world))
    assert labels(result, "done") == ["prod-short"]
    assert result["stopped"] is None and world.switch["set"] == 0
    assert result["notes"] == [
        "non-prod lane failed, prod went on: ValueError"
    ]


def test_a_nonprod_unit_sharing_a_prod_deploy_runs_after_the_prod_lane(
    world, monkeypatch
):
    registry = {
        "credentials": [
            short_soak(world, "staging-shared", env="staging"),
            short_soak(world, "staging-free", env="staging"),
            short_soak(world, "prod-shared", env="prod"),
        ]
    }
    scripts = {
        "staging-shared": "shared",
        "prod-shared": "shared",
        "staging-free": "free",
    }
    monkeypatch.setattr(
        window.pickup,
        "targets",
        lambda credential: [webhook_target(credential, scripts[credential.id])],
    )
    monkeypatch.setattr(window.pickup, "perform", lambda *a, **k: None)
    monkeypatch.setattr(window.pickup, "perform_groups", lambda *a, **k: None)
    order = []
    send = world.fake.write

    def sending(request):
        send(request)
        order.append(request.keys and request.path)

    world.fake.write = sending
    prod_first = []
    on_mint(
        monkeypatch,
        {
            "staging-shared": lambda: prod_first.append(
                "/vendors/prod-shared" in order
            )
        },
    )
    result = world.run(registry=registry)
    assert prod_first == [True]
    assert sorted(labels(result, "done")) == [
        "prod-shared",
        "staging-free",
        "staging-shared",
    ]


def test_pickups_sharing_a_resource_across_lanes_take_turns_beside_the_prod_lane(
    world, monkeypatch
):
    registry = test_window.daily_pair(world)
    registry["credentials"] += [
        short_soak(world, "staging-shared", env="staging"),
        short_soak(world, "prod-shared", env="prod"),
    ]

    def targets(credential):
        if credential.id not in ("staging-shared", "prod-shared"):
            return []
        return [webhook_target(credential, "shared")]

    monkeypatch.setattr(window.pickup, "targets", targets)
    webhook = window.pickup.consumers()["webhook"]
    monkeypatch.setattr(webhook, "deploys_in_deliver", True)
    entered = {"staging-shared": threading.Event(), "prod-shared": threading.Event()}
    active, overlapped = set(), []
    staging_delivered = threading.Event()

    def deliver(ctx, credential, target, values, guard):
        active.add(credential.id)
        entered[credential.id].set()
        [other] = set(entered) - {credential.id}
        entered[other].wait(1)
        overlapped.append(other in active)
        active.discard(credential.id)
        if credential.id == "staging-shared":
            staging_delivered.set()
        return {"posted_at": ctx.now().isoformat(), "confirmed": "fingerprints"}

    monkeypatch.setattr(webhook, "deliver", deliver)
    monkeypatch.setattr(webhook, "verify", lambda *args: Observed())
    dual_key_waited = []
    send = world.fake.write

    def sending(request):
        if request.env == "prod" and request.path == "/api" and not dual_key_waited:
            dual_key_waited.append(staging_delivered.wait(WAIT_S))
        send(request)

    world.fake.write = sending
    result = world.run(registry=registry)
    assert overlapped and True not in overlapped
    assert dual_key_waited == [True]
    assert sorted(labels(result, "done")) == [
        "prod-shared",
        "prod:/api:SIGNING_SECRET",
        "staging-shared",
    ]


def retired_next_day(world, monkeypatch, units, scripts):
    """Every unit written once, then the next day's window with `scripts` as each unit's pickup audience."""
    registry = {"credentials": units}
    for unit in units:
        runner.rotate(from_entry(unit), world.ctx, True)
    world.clock.offset += timedelta(days=1)
    monkeypatch.setattr(
        window.pickup,
        "targets",
        lambda credential: [webhook_target(credential, scripts[credential.id])],
    )
    return registry


def test_a_slow_retirement_does_not_hold_up_a_write_it_shares_nothing_with(
    world, monkeypatch
):
    units = [short_soak(world, "slow", env="prod")]
    registry = retired_next_day(
        world, monkeypatch, units, {"slow": "svc-a", "unrelated": "svc-b"}
    )
    registry["credentials"].append(short_soak(world, "unrelated", env="prod"))
    prod_written = written_flag(world, "prod")
    released = []

    def perform(ctx, credential, **kwargs):
        if credential.id == "slow" and "since" in kwargs:
            released.append(prod_written.wait(WAIT_S))

    monkeypatch.setattr(window.pickup, "perform", perform)
    monkeypatch.setattr(window.pickup, "perform_groups", lambda *a, **k: None)
    result = world.run(registry=registry)
    assert released == [True]
    assert sorted(labels(result, "done")) == ["slow", "unrelated"]
    assert FakeVendor.revoked == ["slow"]
    assert result["stopped"] is None


def test_a_unit_mints_after_its_own_retirement_and_writes_after_a_shared_one(
    world, monkeypatch
):
    units = [
        short_soak(world, "slow", env="prod"),
        short_soak(world, "sharer", env="prod"),
    ]
    registry = retired_next_day(
        world, monkeypatch, units, {"slow": "svc-a", "sharer": "svc-a"}
    )
    order = []
    revoke = FakeVendor.revoke

    def recording(self, old, prior_values):
        order.append(("revoke", self.credential.id))
        return revoke(self, old, prior_values)

    monkeypatch.setattr(FakeVendor, "revoke", recording)
    on_mint(monkeypatch, {"slow": lambda: order.append(("mint", "slow"))})
    send = world.fake.write

    def sending(request):
        send(request)
        order.append(("write",))

    world.fake.write = sending
    monkeypatch.setattr(window.pickup, "perform", lambda *a, **k: None)
    monkeypatch.setattr(window.pickup, "perform_each", lambda *a, **k: {})
    result = world.run(registry=registry)
    assert order.index(("revoke", "slow")) < order.index(("mint", "slow"))
    assert max(
        order.index(("revoke", cid)) for cid in ("slow", "sharer")
    ) < order.index(("write",))
    assert result["stopped"] is None


def test_a_failing_retirement_leaves_what_minted_beside_it_writing(world, monkeypatch):
    units = [
        short_soak(world, "failing", env="prod"),
        short_soak(world, "waiting", env="prod"),
    ]
    registry = retired_next_day(
        world, monkeypatch, units, {"failing": "svc-a", "waiting": "svc-a", "new": "svc-a"}
    )
    registry["credentials"].append(short_soak(world, "new", env="prod"))
    writes_before = len(world.fake.batches)
    minted = threading.Event()
    on_mint(monkeypatch, {"new": minted.set})

    def perform(ctx, credential, **kwargs):
        if credential.id == "failing":
            assert minted.wait(WAIT_S)
            raise RotationError("deploy failed")

    monkeypatch.setattr(window.pickup, "perform", perform)
    monkeypatch.setattr(window.pickup, "perform_each", lambda *a, **k: {})
    result = world.run(registry=registry)
    assert not result["stopped"] and world.switch["set"] == 0
    [failing] = [o for o in result["outcomes"] if o.label == "failing"]
    assert "pickup recovery failed" in failing.reason
    assert len(world.fake.batches) > writes_before
    assert state.pending_propagation("new")


def test_a_failing_write_sets_the_switch_while_a_retirement_still_runs(
    world, monkeypatch
):
    units = [short_soak(world, "slow", env="prod")]
    registry = retired_next_day(
        world, monkeypatch, units, {"slow": "svc-a", "unrelated": "svc-b"}
    )
    registry["credentials"].append(short_soak(world, "unrelated", env="prod"))
    switched = threading.Event()
    set_kill_switch = window.set_kill_switch

    def noting():
        set_kill_switch()
        switched.set()

    monkeypatch.setattr(window, "set_kill_switch", noting)
    seen = []

    def perform(ctx, credential, **kwargs):
        if credential.id == "slow" and "since" in kwargs:
            seen.append(switched.wait(WAIT_S))

    def failing(*args, **kwargs):
        raise RotationError("deploy failed")

    monkeypatch.setattr(window.pickup, "perform", perform)
    monkeypatch.setattr(window.pickup, "perform_groups", failing)
    world.fake.sync_list = [prod_sync("/vendors/unrelated", auto_redeploy=True)]
    world.health["status"] = 503
    result = world.run(registry=registry)
    assert seen == [True]
    assert result["paused"] and world.switch["set"] == 1


def test_a_nonprod_deadline_leaves_a_real_prod_failure_paused():
    window_ = SimpleNamespace(
        deadline_stop=window.BudgetStop("out of time"),
        budget_cut={"staging-unit"},
        timed_out=False,
    )
    failure = window.Outcome("prod-unit", "prod", "stopped", stop=True, reason="boom")
    assert window.stop_of(window_, failure) == ("prod-unit: boom", True)
    cut = window.Outcome("staging-unit", "staging", "stopped", stop=True, reason="x")
    assert window.stop_of(window_, cut)[1] is False


def test_a_write_landing_during_a_deploy_keeps_its_debt(world, monkeypatch):
    checks = window.Window(world.ctx, test_window.CONFIG, True)
    since = world.clock()
    owed = window.OwedDeploy("render", test_window.SERVICE, {"sync": since})
    checks.deploy_due["prod"]["srv"] = owed
    delivered = dict(owed.syncs)
    owed.syncs["sync"] = since + timedelta(minutes=1)
    checks._settle_debt(checks.deploy_due["prod"], "srv", delivered)
    assert checks.deploy_due["prod"] == {"srv": owed}
    checks._settle_debt(checks.deploy_due["prod"], "srv", dict(owed.syncs))
    assert checks.deploy_due["prod"] == {}


def test_units_written_together_share_one_reach_check(world, monkeypatch):
    monkeypatch.setattr(window, "runner_mode", lambda: True)
    monkeypatch.setattr(cutover, "reach_stale_before", lambda *a: None)
    calls = []

    def one_stale(infisical, steps, outside, old_stays_valid):
        calls.append([credential_id for credential_id, _ in steps])
        return [
            "folder changed" if credential_id == "prod-two" else None
            for credential_id, _ in steps
        ]

    monkeypatch.setattr(cutover, "reach_stale_before_write", one_stale)
    registry = {
        "credentials": [
            short_soak(world, "prod-one", env="prod"),
            short_soak(world, "prod-two", env="prod"),
        ]
    }
    result = world.run(registry=registry)
    assert calls == [["prod-one", "prod-two"]]
    outcomes = {outcome.label: outcome for outcome in result["outcomes"]}
    assert outcomes["prod-one"].actions == ["rotated"]
    assert outcomes["prod-two"].stale_map and outcomes["prod-two"].actions == ["rotate"]
    assert not state.pending_propagation("prod-two")


def test_planning_a_window_reads_the_reach_of_every_unit_at_once(world, tmp_path, monkeypatch):
    registry = two_lanes(world)
    ids = {e["id"] for e in registry["credentials"]}
    runner_reach_map(world, tmp_path, monkeypatch, rendered_map(world, ids, registry=registry))
    listings = []
    syncs = world.fake.syncs
    monkeypatch.setattr(world.fake, "syncs", lambda: listings.append(1) or syncs())
    planned = {}
    beside_prod = window.Window.nonprod_beside_prod

    def planning(self, units):
        listings.clear()
        found = beside_prod(self, units)
        planned.update(units=len(units), listings=len(listings), reach=dict(self.reach))
        return found

    monkeypatch.setattr(window.Window, "nonprod_beside_prod", planning)
    world.run(registry=registry)
    assert planned["units"] == 3 and planned["listings"] == 1
    assert len(planned["reach"]) == 3 and None not in planned["reach"].values()


class CountingFolders:
    def __init__(self, description):
        self.description = description
        self.reads = []

    def syncs(self):
        return []

    def describe_folder(self, env, path, *, fresh=False):
        self.reads.append((env, path, fresh))
        return self.description


def test_one_fresh_read_answers_for_every_credential_of_a_write():
    folder = ("prod", "/orders")
    description = FolderDescription([("OTHER", 1)], [])
    mapped = reach_map.ReachMap(
        {
            "folders": {"prod:/orders": reach_map.folder_record(folder, description, set())},
            "credentials": {"one": {"prod:/orders:KEY": []}, "two": {"prod:/orders:KEY": []}},
        }
    )
    client = CountingFolders(description)
    rotated = {Location.parse("prod:/orders:KEY")}
    assert mapped.stale_before_write(
        client, [("one", rotated), ("two", rotated), ("three", rotated)]
    ) == [None, None, "three is not in the map"]
    assert client.reads == [("prod", "/orders", True)]


def test_a_changed_folder_blocks_each_credential_it_reaches():
    folder = ("prod", "/orders")
    mapped = reach_map.ReachMap(
        {
            "folders": {
                "prod:/orders": reach_map.folder_record(
                    folder, FolderDescription([("OTHER", 1)], []), set()
                )
            },
            "credentials": {"one": {"prod:/orders:KEY": []}},
            "dependents": {"prod:/orders:KEY": ["prod:/orders:OTHER"]},
        }
    )
    client = CountingFolders(FolderDescription([("OTHER", 2)], []))
    rotated = {Location.parse("prod:/orders:KEY")}
    [first, second] = mapped.stale_before_write(
        client, [("one", rotated), ("one", rotated)]
    )
    assert "OTHER changed" in first and first == second


STAGING_SERVICE = "srv-staging-api-server"


def multi_env(world, cid="multi", **fields):
    """A prod-lane unit with a staging location."""
    locations = [f"staging:/vendors/{cid}:KEY", f"prod:/vendors/{cid}:KEY"]
    for location in locations:
        world.fake.put(Location.parse(location), "initial-value")
    return entry(
        cid,
        "R1",
        locations,
        cadence="1d",
        soak="10m",
        **fields,
    )


def multi_target(env):
    source = SimpleNamespace(locations=[f"{env}:/vendors/multi:KEY"])
    return webhook_target(source, f"{env}-hook")


def staging_sync(world, cid="multi", **fields):
    world.signals.render_service_names[STAGING_SERVICE] = "staging-api-server"
    world.signals.render_deploy_statuses[STAGING_SERVICE] = "live"
    return {
        **prod_sync(f"/vendors/{cid}", auto_redeploy=True),
        "name": "staging multi",
        "env": "staging",
        "destination_config": {"serviceId": STAGING_SERVICE},
        **fields,
    }


@pytest.mark.real_cutover
def test_a_failed_staging_auto_deploy_of_a_prod_unit_leaves_prod_running_unrevoked(
    world,
):
    registry = {"credentials": [multi_env(world)]}
    world.fake.sync_list = [staging_sync(world)]
    world.signals.render[STAGING_SERVICE] = Deploy(
        "update_failed", START - timedelta(days=1)
    )
    result = world.run(registry=registry)
    assert result["stopped"] is None and world.switch["set"] == 0
    assert labels(result, "done") == ["multi"]
    world.clock.offset += timedelta(days=1)
    result = world.run(registry=registry)
    assert FakeVendor.revoked == [] and result["stopped"] is None
    world.signals.render[STAGING_SERVICE] = Deploy("live", START + timedelta(days=366))
    world.run(registry=registry)
    assert FakeVendor.revoked == ["multi"]


def test_a_failed_staging_manual_deploy_of_a_prod_unit_is_a_note(world):
    registry = {"credentials": [multi_env(world)]}
    world.fake.sync_list = [staging_sync(world, auto_redeploy=False, status="failed")]
    result = world.run(registry=registry)
    assert result["stopped"] is None and world.switch["set"] == 0
    assert labels(result, "done") == ["multi"]
    assert any("non-prod deploy left owed" in note for note in result["notes"])
    assert result["owed_deploys"] == {"staging": [STAGING_SERVICE]}


@pytest.mark.real_cutover
def test_a_failed_staging_pickup_of_a_prod_unit_blocks_only_its_revoke(
    world, monkeypatch
):
    staging, prod = multi_target("staging"), multi_target("prod")
    registry = {
        "credentials": [
            multi_env(
                world,
                consumers=[{"kind": "plain", "name": "fleet", "pickup": "redeploy", "pickups": [staging, prod]}],
            )
        ]
    }
    failing, landed, ran = [True], [], []

    def perform(ctx, credential, **kwargs):
        for target in window.pickup.targets(credential):
            ran.append(audience(target))
            if audience(target) == "staging-hook" and failing:
                raise RotationError("revision failed")
            landed.append(audience(target))

    def pickup_status(target, since, drain=True):
        found = audience(target) in landed
        return (
            cutover.Cutover.CUT_OVER if found else cutover.Cutover.PENDING,
            audience(target),
        )

    monkeypatch.setattr(window.pickup, "perform", perform)
    world.signals.pickup_status = pickup_status
    result = world.run(registry=registry)
    assert result["stopped"] is None and world.switch["set"] == 0
    assert labels(result, "done") == ["multi"]
    assert ran == ["prod-hook", "staging-hook"]
    assert any("non-prod pickups left" in note for note in result["notes"])
    world.clock.offset += timedelta(days=1)
    result = world.run(registry=registry)
    assert FakeVendor.revoked == [] and result["stopped"] is None
    failing.clear()
    world.clock.offset += timedelta(days=1)
    world.run(registry=registry)
    # The staging pickup lands after prod (`finish_nonprod`), and the end-of-window re-read revokes.
    assert "staging-hook" in landed
    assert FakeVendor.revoked == ["multi"]


@pytest.mark.real_cutover
def test_a_named_consumers_staging_pickup_does_not_hold_up_a_prod_step(
    world, monkeypatch
):
    location = Location.parse("prod:/vendors/multi:KEY")
    credential = from_entry(
        entry(
            "multi",
            "R1",
            [str(location)],
            consumers=[{"kind": "plain", "name": "edge workers", "pickup": "redeploy", "pickups": [multi_target("prod"), multi_target("staging")]}],
        )
    )
    world.fake.put(location, "value")
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (
            cutover.Cutover.PENDING
            if "staging" in audience(target)
            else cutover.Cutover.CUT_OVER,
            "receipt",
        ),
    )
    unit = window.Unit(credential, "prod", location)
    lanes = SimpleNamespace(ctx=world.ctx)
    decision = window.Window._cutover_wait(lanes, unit, START, poll=False)
    assert decision.allowed, decision.reason


@pytest.mark.real_cutover
def test_a_named_consumers_staging_pickup_still_blocks_what_removes_the_old_value(
    world, monkeypatch
):
    location = Location.parse("prod:/vendors/multi:KEY")
    credential = from_entry(
        entry(
            "multi",
            "R1",
            [str(location)],
            consumers=[{"kind": "plain", "name": "edge workers", "pickup": "redeploy", "pickups": [multi_target("prod"), multi_target("staging")]}],
        )
    )
    world.fake.put(location, "value")
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (
            cutover.Cutover.PENDING
            if "staging" in audience(target)
            else cutover.Cutover.CUT_OVER,
            "receipt",
        ),
    )
    statuses = cutover.evaluate(
        credential, world.fake, world.signals, START, {location}
    )
    assert [status.env for status in statuses] == ["staging", None]
    assert not cutover.gate(statuses, True).allowed
    assert cutover.gate(cutover.prod_only(statuses), True).allowed


def staging_verifier_reads(monkeypatch, status):
    """A prod dual-key entry whose prod consumers are cut over and whose staging consumer reads `status[0]`."""

    def evaluate(*args, **kwargs):
        return [
            cutover.ConsumerStatus(
                "prod:/api", "redeploy", cutover.Cutover.CUT_OVER, ["ok"], env="prod"
            ),
            cutover.ConsumerStatus(
                "staging:/backend", "next-run", status[0], ["sync error"], env="staging"
            ),
        ]

    monkeypatch.setattr(cutover, "evaluate", evaluate)


def test_a_staging_sync_error_leaves_a_prod_dual_key_unit_running(world, monkeypatch):
    staging_verifier_reads(monkeypatch, [cutover.Cutover.UNKNOWN])
    result = world.run(registry=test_window.daily_pair(world))
    [outcome] = result["outcomes"]
    assert outcome.actions == ["stage", "swap"]
    assert result["stopped"] is None and world.switch["set"] == 0


@pytest.mark.parametrize("keep", [None, 1])
def test_a_removing_step_waits_for_staging_without_stopping_prod(
    world, monkeypatch, keep
):
    registry = test_window.daily_pair(world)
    if keep:
        [unit] = registry["credentials"]
        unit["keep_previous"] = keep
        unit["provider"]["minimum_previous_hours"] = 20
    status = [cutover.Cutover.UNKNOWN]
    staging_verifier_reads(monkeypatch, status)
    world.run(registry=registry)
    previous = Location.parse("prod:/api:SIGNING_SECRET_PREVIOUS")
    held = world.fake.get_secret(previous).value.reveal()
    assert held
    world.clock.offset += timedelta(days=1)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert outcome.status == "waiting" and "left for a later pass" in outcome.reason
    assert result["stopped"] is None and world.switch["set"] == 0
    assert world.fake.get_secret(previous).value.reveal() == held
    status[0] = cutover.Cutover.CUT_OVER
    world.clock.offset += timedelta(days=1)
    result = world.run(registry=registry)
    assert result["stopped"] is None
    assert world.fake.get_secret(previous).value.reveal() != held


@pytest.mark.parametrize("execute", [False])
def test_a_dry_run_reads_both_lanes_in_order(world, execute):
    result = world.run(execute=execute, registry=two_lanes(world))
    assert labels(result) == ["dev-first", "staging-next", "prod-short"]
    assert world.fake.batches == [] and result["stopped"] is None


def test_a_refused_generation_is_reported_with_its_own_gate_reason(world, monkeypatch):
    """The error names generation A, whose delete gate refused, with A's own reason, not the "delete waits" reason
    of generation B, read after it."""
    first = {"ts": "a", "propagated_at": "2026-10-14T04:00:00+00:00", "old": {}}
    second = {"ts": "b", "propagated_at": "2026-10-15T02:00:00+00:00", "old": {}}
    results = {
        "a": (window.REFUSED_DELETE, "usage: old credential is still in use"),
        "b": (
            window.AWAITING_DELETE,
            "old key b is disabled; delete waits until 10:00 UTC",
        ),
    }

    def revoke_pending(ctx, unit, pending, execute, after_step):
        result, reason = results[pending["ts"]]
        return result, window.Outcome(
            unit.label, unit.env, "waiting", ["awaiting delete"], reason
        )

    monkeypatch.setattr(window.state, "pending_propagation", lambda cid: first)
    monkeypatch.setattr(
        window.state, "pending_propagations", lambda cid: [first, second]
    )
    monkeypatch.setattr(window, "reach_blocked", lambda *args, **kwargs: False)
    monkeypatch.setattr(window, "revoke_pending", revoke_pending)
    monkeypatch.setattr(window, "rotation_due", lambda credential, today: True)
    monkeypatch.setattr(
        window, "minted_beside_before", lambda credential, refused: True
    )
    credential = from_entry(short_soak(world, "gens", env="prod"))
    ready, outcome = window.retire_credential(
        world.ctx,
        window.Unit(credential, "prod"),
        True,
        START.date(),
        lambda *args, **kwargs: {},
    )
    assert not ready and outcome.status == "error"
    assert outcome.reason.endswith(
        "generation propagated 2026-10-14T04:00:00+00:00: usage: old credential is still in use"
    )
    assert "10:00" not in outcome.reason


def test_the_end_of_window_reread_keeps_the_generations_revoked_before_it(
    world, monkeypatch
):
    """A unit revoked generation A, then generation B refused; the re-read revoking B must not drop A's revoke."""
    unit = window.Unit(from_entry(short_soak(world, "gens", env="prod")), "prod")
    first = window.Outcome(
        "gens",
        "prod",
        "blocked",
        ["revoked", "revoke"],
        "generation b refused",
        revoked_actions=["revoked"],
        revoke_held=True,
    )
    lane = window.Lane(steps=[(unit, first)], retirements={"gens": (False, first)})

    def reread(ctx, window_, units, today, again):
        again["gens"] = (
            True,
            window.Outcome("gens", "prod", "done", ["revoked"], revoked_actions=["revoked"]),
        )
        return None, False

    monkeypatch.setattr(window, "retire_recovered", reread)
    stopped = window.reread_refused(
        world.ctx,
        SimpleNamespace(stop_at=world.clock() + timedelta(hours=2)),
        [unit],
        [lane],
        START.date(),
    )
    assert stopped == (None, False)
    [(_, outcome)] = lane.steps
    assert outcome.actions == ["revoked", "revoked"]
    assert lane.retirements["gens"] == (True, outcome)


@pytest.mark.parametrize(
    "ready,due,written,reread_expected",
    [
        (True, False, False, True),
        (False, True, False, True),
        (True, True, True, False),
        (True, True, False, False),
    ],
    ids=["ready-not-due", "mint-held", "rotated", "rotation-failed-unwritten"],
)
def test_the_reread_takes_only_a_held_revoke_the_lane_went_no_further_with(
    world, monkeypatch, ready, due, written, reread_expected
):
    """A quota-free credential refused but not due retires `ready` and is re-read; one the lane went on to rotate is
    not, written or not, so its rotation's outcome is never overwritten."""
    unit = window.Unit(from_entry(short_soak(world, "quota-free", env="prod")), "prod")
    refused = window.Outcome(
        "quota-free", "prod", "blocked", ["revoke"], "gate refused", revoke_held=True
    )
    if written:
        refused.written = [Location.parse("prod:/api:K")]
    lane = window.Lane(steps=[(unit, refused)], retirements={"quota-free": (ready, refused)})
    reread: list[str] = []

    def retire(ctx, window_, units, today, again):
        reread.extend(u.label for u in units)
        return None, False

    monkeypatch.setattr(window, "retire_recovered", retire)
    monkeypatch.setattr(window, "rotation_due", lambda credential, today: due)
    window.reread_refused(
        world.ctx,
        SimpleNamespace(stop_at=world.clock() + timedelta(hours=2)),
        [unit],
        [lane],
        START.date(),
    )
    assert reread == (["quota-free"] if reread_expected else [])


def test_an_older_generation_held_back_marks_the_retirement_though_a_newer_one_revoked(
    world, monkeypatch
):
    """The outcome's status is the last generation's; the re-read must still find the older one its gate refused."""
    older = {"ts": "a", "propagated_at": "2026-10-14T04:00:00+00:00", "old": {}}
    newer = {"ts": "b", "propagated_at": "2026-10-15T02:00:00+00:00", "old": {}}

    def revoke_pending(ctx, unit, pending, execute, after_step):
        if pending["ts"] == "a":
            return window.GATE_REFUSED, window.Outcome(
                unit.label, unit.env, "blocked", ["revoke"], "cutover PENDING"
            )
        return window.REVOKED, window.Outcome(unit.label, unit.env, "done", ["revoked"])

    monkeypatch.setattr(window.state, "pending_propagation", lambda cid: older)
    monkeypatch.setattr(window.state, "pending_propagations", lambda cid: [older, newer])
    monkeypatch.setattr(window, "reach_blocked", lambda *args, **kwargs: False)
    monkeypatch.setattr(window, "revoke_pending", revoke_pending)
    monkeypatch.setattr(window, "quota_free", lambda credential: True)
    monkeypatch.setattr(window, "rotation_due", lambda credential, today: False)
    credential = from_entry(short_soak(world, "gens", env="prod"))
    ready, outcome = window.retire_credential(
        world.ctx,
        window.Unit(credential, "prod"),
        True,
        START.date(),
        lambda *args, **kwargs: {},
    )
    assert outcome.status == "done" and outcome.revoke_held
    assert outcome.revoked_actions == ["revoked"]
