# SPDX-License-Identifier: FSL-1.1-ALv2
from datetime import timedelta

import httpx
import pytest

from freshkey import cutover, runner, state, window
from freshkey.model import Location
from freshkey.secret import RotationError

from . import test_window
from .test_window import (
    CONFIG,
    HEROKU_APP,
    SERVICE,
    START,
    FakeVendor,
    entry,
    heroku_sync,
    prod_sync,
)
from freshkey.testing import from_document, from_entry

pytestmark = pytest.mark.real_cutover
world = test_window.world


def batch(world, monkeypatch, destination):
    entries = []
    for n in range(3):
        loc = Location.parse(f"prod:/vendors/key-{n}:KEY")
        world.fake.put(loc, "old")
        world.fake.put(
            Location.parse(f"prod:/api:KEY_{n}"),
            f"${{prod.vendors.key-{n}.KEY}}",
        )
        entries.append(
            entry(
                f"key-{n}",
                "R3",
                [str(loc)],
                soak="10m",
                consumers=[{"kind": "store-scope", "scope": "prod:/api", "pickup": "sync-redeploy"}],
            )
        )
    sync = (
        prod_sync("/api", auto_redeploy=False)
        if destination == "render"
        else {**heroku_sync("/api"), "id": "sync-heroku", "auto_sync_enabled": False}
    )
    sync["last_synced_at"] = (START - timedelta(days=1)).isoformat()
    world.fake.sync_list = [sync]
    calls = []
    send = world.fake.write
    seen = {}
    rounds = []

    def all_written_since_last_deploy():
        """Each of the three keys changed since the previous deploy, however many requests carried them, after the
        previous round's revokes; or none did, a retried deploy."""
        values = {
            n: world.fake.get_secret(
                Location.parse(f"prod:/vendors/key-{n}:KEY")
            ).value.reveal()
            for n in range(3)
        }
        if values == seen:
            return
        assert all(values[n] != seen.get(n, "old") for n in range(3))
        assert sorted(FakeVendor.revoked) == sorted(
            ["key-0", "key-1", "key-2"] * len(rounds)
        )
        rounds.append(values)
        seen.update(values)

    def write(request):
        send(request)
        world.clock.offset += timedelta(seconds=1)
        if destination == "render":
            sync["last_synced_at"] = (
                world.clock() + timedelta(milliseconds=100)
            ).isoformat()

    def deploy(service_id):
        all_written_since_last_deploy()
        calls.append(service_id)
        world.clock.offset += timedelta(seconds=2)
        if world.signals.render_deploy_statuses.get(SERVICE) != "build_failed":
            world.signals.render[SERVICE] = cutover.Deploy("live", world.clock())
        return "dep-batched"

    def trigger(s):
        all_written_since_last_deploy()
        calls.append(s["name"])
        world.clock.offset += timedelta(seconds=2)
        sync["last_synced_at"] = world.clock().isoformat()
        world.signals.heroku[HEROKU_APP] = cutover.Deploy("succeeded", world.clock())

    monkeypatch.setattr(world.fake, "write", write)
    monkeypatch.setattr(world.fake, "trigger_sync", trigger, raising=False)
    monkeypatch.setattr(world.signals, "render_trigger_deploy", deploy)
    world.signals.render[SERVICE] = cutover.Deploy("live", START - timedelta(days=1))
    world.signals.heroku[HEROKU_APP] = cutover.Deploy(
        "succeeded", START - timedelta(days=1)
    )
    return {"credentials": entries}, calls


@pytest.mark.parametrize("destination", ["render", "heroku"])
@pytest.mark.parametrize("recovery", [False, True])
def test_failed_deploy_stops_before_any_revoke(
    world, monkeypatch, destination, recovery
):
    reg, calls = batch(world, monkeypatch, destination)
    if recovery:
        for e in reg["credentials"]:
            runner.rotate(from_entry(e), world.ctx, True)
        world.clock.offset += timedelta(minutes=11)
    if destination == "render":
        world.signals.render_deploy_statuses[SERVICE] = "build_failed"
    else:
        trigger = world.fake.trigger_sync

        def fail(sync):
            trigger(sync)
            world.signals.heroku[HEROKU_APP] = cutover.Deploy("failed", world.clock())

        monkeypatch.setattr(world.fake, "trigger_sync", fail)
    result = world.run(registry=reg)
    # A unit this window wrote retries its forward deploy once; one it recovers sits out.
    assert bool(result["paused"]) == (not recovery)
    assert {o.status for o in result["outcomes"]} == {"stopped"}
    assert len(calls) == (1 if recovery else 2)
    assert FakeVendor.revoked == []
    assert [line for line in result["deploys"] if line.startswith("FAILED")]
    assert all(state.pending_propagations(e["id"]) for e in reg["credentials"])


@pytest.mark.parametrize("destination", ["render", "heroku", None])
def test_unrelated_manual_debt_does_not_defer_provider_health(
    world, monkeypatch, destination
):
    reg, _ = batch(world, monkeypatch, "render")
    units, _ = window.plan_units(from_document(reg))
    checks = window.Window(world.ctx, CONFIG, True)
    first = units[0]
    report = runner.rotate(first.credential, world.ctx, True)
    assert not checks.after_step(
        first, {Location.parse(loc) for loc in report["new_versions"]}, wrote=True
    )
    assert checks.has_deploys() and first.label in checks.provider_health
    automatic = units[1]
    world.fake.put(
        Location.parse("prod:/automatic:KEY"), "${prod.vendors.key-1.KEY}"
    )
    if destination == "render":
        world.fake.sync_list.append(prod_sync("/automatic", auto_redeploy=True))
    elif destination == "heroku":
        world.fake.sync_list.append(heroku_sync("/automatic"))
    world.fake.put(Location.parse("prod:/api:KEY_1"), "unrelated")
    probes = []

    def health(provider):
        probes.append(provider.credential.id)
        raise RotationError("provider unavailable")

    monkeypatch.setattr(FakeVendor, "health", health)
    report = runner.rotate(automatic.credential, world.ctx, True)
    world.signals.render[SERVICE] = cutover.Deploy("live", world.clock())
    world.signals.heroku[HEROKU_APP] = cutover.Deploy("succeeded", world.clock())
    assert checks.after_step(
        automatic, {Location.parse(loc) for loc in report["new_versions"]}, wrote=True
    )
    assert probes == [automatic.label]
    assert automatic.label not in checks.provider_health
    assert FakeVendor.revoked == []


@pytest.mark.parametrize("destination", ["render", "heroku"])
@pytest.mark.parametrize("next_rotation_due", [False, True])
def test_daily_rebuilds_and_flushes_all_debts_before_revoke_or_new_rotation(
    world, monkeypatch, destination, next_rotation_due
):
    reg, calls = batch(world, monkeypatch, destination)
    for e in reg["credentials"]:
        e["cadence"] = "1d"
        runner.rotate(from_entry(e), world.ctx, True)
    world.clock.offset += (
        timedelta(days=1) if next_rotation_due else timedelta(minutes=11)
    )
    result = world.run(registry=reg)
    generations = 2 if next_rotation_due else 1
    assert result["stopped"] is None, result
    assert len(calls) == generations
    # The recovery pass retires concurrently, so its revokes keep no fixed order; new rotations wait for the hourly pass.
    assert sorted(FakeVendor.revoked) == ["key-0", "key-1", "key-2"]
    # The direct rotations write one request each; the window's rotation writes all three in one.
    assert len(world.fake.batches) == 3 + (generations - 1)
    assert all(o.status == "done" for o in result["outcomes"])
    assert all(
        ("rotated" in o.actions) == next_rotation_due for o in result["outcomes"]
    )
    assert result["owed_deploys"] == {}
    assert all(
        len(state.pending_propagations(e["id"])) == int(next_rotation_due)
        for e in reg["credentials"]
    )


def test_daily_reports_all_historical_retirements_when_a_new_write_stops(
    world, monkeypatch
):
    reg, calls = batch(world, monkeypatch, "render")
    for e in reg["credentials"]:
        e["cadence"] = "1d"
        runner.rotate(from_entry(e), world.ctx, True)
    world.clock.offset += timedelta(days=1)
    FakeVendor.fail_cleanup = {"key-0"}
    result = world.run(registry=reg)
    assert not result["stopped"] and not result["paused"]
    assert len(calls) == 2 and len(world.fake.batches) == 4
    assert sorted(FakeVendor.revoked) == ["key-0", "key-1", "key-2"]
    assert len(result["outcomes"]) == 3
    assert all("revoked" in o.actions for o in result["outcomes"])


def test_daily_invalid_historical_pickup_blocks_only_its_own_retirement(
    world, monkeypatch
):
    reg, calls = batch(world, monkeypatch, "render")
    for e in reg["credentials"]:
        runner.rotate(from_entry(e), world.ctx, True)
    api = next(item for item in reg["credentials"][1]["consumers"] if item.get("scope") == "prod:/api")
    api["pickups"] = [{"kind": "unsupported"}]
    world.clock.offset += timedelta(minutes=11)
    result = world.run(registry=reg)
    assert not result["stopped"] and not result["paused"]
    assert len(calls) == 1 and len(world.fake.batches) == 3
    assert sorted(FakeVendor.revoked) == ["key-0", "key-2"]
    blocked = [o for o in result["outcomes"] if o.status == "blocked"]
    assert [o.label for o in blocked] == ["key-1"] and "supported kind" in blocked[0].reason


def test_deploy_guard_requires_sync_after_final_propagate(world, monkeypatch):
    reg, calls = batch(world, monkeypatch, "render")
    send = world.fake.write

    def stale(request):
        send(request)
        if len(world.fake.batches) == 1:
            world.fake.sync_list[0]["last_synced_at"] = (
                world.clock() - timedelta(milliseconds=100)
            ).isoformat()

    monkeypatch.setattr(world.fake, "write", stale)
    result = world.run(registry=reg)
    assert calls == [] and any("FAILED" in line for line in result["deploys"])
    assert FakeVendor.revoked == []


def test_unrelated_sync_to_same_render_service_does_not_owe_freshness(
    world, monkeypatch
):
    reg, calls = batch(world, monkeypatch, "render")
    world.fake.sync_list.append(
        {
            **prod_sync("/unrelated", auto_redeploy=False),
            "last_synced_at": (START - timedelta(days=30)).isoformat(),
        }
    )
    result = world.run(registry=reg)
    assert result["stopped"] is None and len(calls) == 1


def test_manual_heroku_sync_failure_is_retried_once(world, monkeypatch):
    reg, calls = batch(world, monkeypatch, "heroku")

    def fail(sync):
        calls.append(sync["name"])
        raise RotationError("sync API returned 500")

    monkeypatch.setattr(world.fake, "trigger_sync", fail)
    result = world.run(registry=reg)
    assert result["paused"] and len(calls) == 2
    assert FakeVendor.revoked == []


REFUSED_TRIGGERS = {
    "429": RotationError("Infisical POST sync-secrets returned 429"),
    "connect": httpx.ConnectError("Connection refused"),
    "connect-timeout": httpx.ConnectTimeout("timed out"),
}


@pytest.mark.parametrize("failure", ["timeout", "504", *REFUSED_TRIGGERS])
def test_a_manual_heroku_sync_trigger_that_failed_releases_only_if_it_ran(
    world, monkeypatch, failure
):
    reg, calls = batch(world, monkeypatch, "heroku")
    trigger = world.fake.trigger_sync

    def failed(sync):
        if failure in REFUSED_TRIGGERS:
            calls.append(sync["name"])
            raise REFUSED_TRIGGERS[failure]
        trigger(sync)
        if failure == "504":
            raise RotationError("Infisical POST sync-secrets returned 504")
        raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(world.fake, "trigger_sync", failed)
    monkeypatch.setattr(window.time, "monotonic", test_window.Monotonic())
    result = window.run(world.ctx, from_document(reg), True, {**CONFIG, "sync_timeout_s": 300})
    if failure in REFUSED_TRIGGERS:
        assert result["paused"] and len(calls) == 2
        assert sum(world.sleeps) < 300
        return
    assert result["stopped"] is None, result
    assert len(calls) == 1
    assert result["owed_deploys"] == {}


def test_multiple_heroku_syncs_to_one_app_fail_without_triggering(world, monkeypatch):
    reg, calls = batch(world, monkeypatch, "heroku")
    world.fake.sync_list.append({**world.fake.sync_list[0], "name": "duplicate"})
    result = world.run(registry=reg)
    assert result["paused"] and calls == []
    assert FakeVendor.revoked == []


def test_dry_run_never_triggers_a_queued_deploy_or_sync(world, monkeypatch):
    reg, calls = batch(world, monkeypatch, "heroku")
    checks = window.Window(world.ctx, CONFIG, False)
    credential = from_entry(reg["credentials"][0])
    checks._owe_deploys(
        window.Unit(credential, "prod"), set(credential.locations), START
    )
    done, failures = checks.deploy_env("prod")
    assert done == [f"would deploy Heroku {HEROKU_APP}"]
    assert failures == [] and calls == []


def test_freshness_is_required_only_after_each_syncs_own_last_write(world):
    checks = window.Window(world.ctx, CONFIG, True)
    world.fake.sync_list = [
        {
            **prod_sync("/first", auto_redeploy=False),
            "last_synced_at": (START + timedelta(seconds=1)).isoformat(),
        },
        {
            **prod_sync("/second", auto_redeploy=False),
            "last_synced_at": (START + timedelta(seconds=3)).isoformat(),
        },
    ]
    owed = window.OwedDeploy(
        "render",
        SERVICE,
        {
            "render /first": START,
            "render /second": START + timedelta(seconds=2),
        },
    )
    assert checks._synced_since(owed)


def test_a_nonproduction_deploy_is_triggered_after_prod_and_never_awaited(world):
    loc = Location.parse("dev:/vendors/canary:KEY")
    world.fake.put(loc, "old")
    world.fake.sync_list = [{**prod_sync(loc.path, auto_redeploy=False), "env": "dev"}]
    world.signals.render_deploy_statuses[SERVICE] = "build_failed"
    reg = {
        "credentials": [
            entry("canary", "R3", [str(loc)], soak="10m")
        ]
    }
    result = world.run(registry=reg)
    assert result["stopped"] is None and not result["paused"]
    assert result["deploys"] == [
        "triggered Render api-server (dep-srv-api-server-1), not awaited"
    ]
    assert result["outcomes"][0].actions == ["rotated"]
    assert world.clock() == START and FakeVendor.revoked == []
    assert state.pending_propagation("canary")


def test_a_nonproduction_sync_failure_is_a_note_not_a_stop(world):
    loc = Location.parse("dev:/vendors/canary:KEY")
    world.fake.put(loc, "old")
    world.fake.sync_list = [
        {**prod_sync(loc.path, auto_redeploy=False), "env": "dev", "status": "failed"}
    ]
    reg = {
        "credentials": [
            entry("canary", "R3", [str(loc)], soak="10m"),
            entry("prod-after", "R3", ["prod:/vendors/prod-after:KEY"]),
        ]
    }
    world.fake.put(Location.parse("prod:/vendors/prod-after:KEY"), "old")
    result = world.run(registry=reg)
    assert result["stopped"] is None and not result["paused"]
    assert [o.actions[0] for o in result["outcomes"]] == ["rotated", "rotated"]
    assert any("non-prod deploy left owed" in note for note in result["notes"])
    assert result["owed_deploys"] == {"dev": [SERVICE]}
    assert world.switch["set"] == 0


def test_older_pending_generation_does_not_hide_last_completed_propagate(
    world, monkeypatch
):
    reg, _ = batch(world, monkeypatch, "render")
    latest = START + timedelta(seconds=5)
    monkeypatch.setattr(
        state,
        "pending_propagations",
        lambda cid: [
            {"propagated_at": (START - timedelta(days=1)).isoformat()},
            {"propagated_at": latest.isoformat()},
        ],
    )
    credential = from_entry(reg["credentials"][0])
    checks = window.Window(world.ctx, CONFIG, True)
    assert not checks.after_step(
        window.Unit(credential, "prod"), set(credential.locations), wrote=True
    )
    owed = checks.deploy_due["prod"][SERVICE]
    assert owed.syncs["render /api"] == latest


def test_a_deploy_the_deadline_cuts_ends_the_window_at_its_deadline(world, monkeypatch):
    reg, _ = batch(world, monkeypatch, "render")

    def out_of_time(*args):
        raise window.BudgetStop(window.BUDGET_EXHAUSTED)

    monkeypatch.setattr(world.signals, "render_deploy_status", out_of_time)
    result = world.run(registry=reg)
    assert result["stopped"] and result["at_deadline"] and not result["paused"]
    assert world.switch["set"] == 0 and FakeVendor.revoked == []
    assert all(state.pending_propagations(e["id"]) for e in reg["credentials"])


def test_a_deploy_recovery_the_deadline_cuts_ends_the_window_at_its_deadline(
    world, monkeypatch
):
    reg, _ = batch(world, monkeypatch, "render")
    for e in reg["credentials"]:
        runner.rotate(from_entry(e), world.ctx, True)
    world.clock.offset += timedelta(minutes=11)

    def out_of_time(self, unit):
        raise window.BudgetStop(window.BUDGET_EXHAUSTED)

    monkeypatch.setattr(window.Window, "recover_deploys", out_of_time)
    result = world.run(registry=reg)
    assert result["stopped"] and result["at_deadline"] and not result["paused"]
    assert world.switch["set"] == 0 and FakeVendor.revoked == []
