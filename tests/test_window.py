# SPDX-License-Identifier: FSL-1.1-ALv2
import dataclasses
from functools import partial
import itertools
import subprocess
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import yaml

from freshkey import (
    cli,
    cutover,
    installation,
    kill_switch,
    pickup,
    reach_map,
    reach_render,
    runner,
    state,
    step_time,
    window,
)
from freshkey.cadence import rotation_date
from freshkey.cutover import Deploy
from freshkey.gate import GateDecision, Usage, UsageReading
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.providers.base import Minted, Provider
from freshkey.secret import RegistryInvalid, RotationError, Secret

from . import test_aws_iam_access_key as aws_test
from freshkey.testing import FakeAws, FakeConsumer, FakeSignals, FakeStore, from_document, install_provider
from freshkey.consumers import cloud_run as cloud_run_pickup
from freshkey.consumers import modal as modal_pickup

START = datetime(2026, 11, 3, 16, tzinfo=timezone.utc)
AFTER_WRITE = START + timedelta(minutes=1)
SERVICE = "srv-api-server"
HEROKU_APP = "example-api"
CONFIG = {
    "health": {
        "render": {"api-server": "https://health.example/healthz"},
        "heroku": {HEROKU_APP: "https://heroku.example/healthz"},
    },
    "deploy_timeout_s": 0,
    "health_timeout_s": 0,
    "sync_timeout_s": 0,
}


class Clock:
    def __init__(self):
        self.offset = timedelta(0)

    def __call__(self):
        return START + self.offset


class FakeVendor(Provider):
    """A headless vendor whose keys are numbered; `fail_mint` and `usage_signal` steer one credential."""

    fail_mint: set[str] = set()
    fail_cleanup: set[str] = set()
    usage_signal: dict[str, Usage] = {}
    revoked: list[str] = []
    counter = itertools.count(1)

    def mint(self, old):
        if self.credential.id in self.fail_mint:
            raise RotationError("vendor API returned 503")
        return Minted(
            {"token": Secret(f"{self.credential.id}-key-{next(self.counter)}")}, {}
        )

    def verify(self, minted):
        return ["vendor ok"]

    def cleanup(self, minted):
        if self.credential.id in self.fail_cleanup:
            raise RotationError("cleanup failed after the write")
        return []

    def usage(self, old, since):
        return UsageReading(
            self.usage_signal.get(self.credential.id, Usage.UNUSED), since
        )

    def revoke(self, old, prior_values):
        self.revoked.append(self.credential.id)
        return ["revoked"]


class Webhook(FakeConsumer):
    """A webhook URL per audience carrying the rotated value; tests patch its pickup and status reads."""

    required = ("token", "audience", "url")

    def validate(self, target):
        pass

    def resources(self, target):
        return {("webhook", target["audience"])}


class FailingInfisical(FakeStore):
    """A prod batch touching a `failing` credential's folder is rejected, after dev was written."""

    failing: set[str] = set()

    def write(self, request):
        if request.env == "prod" and set(request.path.split(",")) & self.failing:
            raise RotationError("Infisical batch PATCH returned 502")
        super().write(request)


def entry(cid, risk, locations, **fields):
    return {
        "id": cid,
        "vendor": "vendor",
        "mechanism": "custom",
        "risk": risk,
        "locations": locations,
        "cadence": "7d",
        "soak": "6d",
        "last_rotated": None,
        "window_enrolled": True,
        "consumers": [{"kind": "plain", "name": "vendor laptops", "pickup": "next-run"}],
        "copies_outside_store": [],
        "provider": {"module": "fake_vendor", "sync_wait_s": 0},
        **fields,
    }


REGISTRY = {
    "credentials": [
        entry("prod-r0", "R0", ["prod:/vendors/prod-r0:KEY"]),
        entry("dev-r0", "R0", ["dev:/vendors/dev-r0:KEY"]),
        entry("prod-r3", "R3", ["prod:/vendors/prod-r3:KEY"]),
        entry("staging-r1", "R1", ["staging:/vendors/staging-r1:KEY"]),
        entry("dev-r3", "R3", ["dev:/vendors/dev-r3:KEY"]),
        entry("quarterly", "R3", ["dev:/vendors/quarterly:KEY"], cadence="90d"),
        entry(
            "manual",
            "R3",
            ["dev:/vendors/manual:KEY"],
            provider={"module": "generic_manual"},
        ),
    ]
}
ORDER = ["dev-r3", "dev-r0", "staging-r1", "prod-r3", "prod-r0"]
DEV_ENTRIES = [e for e in REGISTRY["credentials"] if e["id"] in ("dev-r3", "dev-r0")]


def install_webhook(monkeypatch):
    monkeypatch.setitem(pickup.consumers(), "webhook", Webhook())


@pytest.fixture
def world(monkeypatch, state_dir):
    clock = Clock()

    class JournalTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock()

    monkeypatch.setattr(state, "datetime", JournalTime)
    install_provider(monkeypatch, "fake_vendor", FakeVendor)
    install_webhook(monkeypatch)
    monkeypatch.setattr(FakeVendor, "fail_mint", set())
    monkeypatch.setattr(FakeVendor, "fail_cleanup", set())
    monkeypatch.setattr(FakeVendor, "usage_signal", {})
    monkeypatch.setattr(FakeVendor, "revoked", [])
    monkeypatch.setattr(FailingInfisical, "failing", set())
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.offset += timedelta(seconds=seconds)

    monkeypatch.setattr(window.time, "sleep", sleep)
    switch = {"reads": 0, "paused_after": None, "set": 0, "error": None}

    def read():
        switch["reads"] += 1
        if switch["error"]:
            raise RotationError(switch["error"])
        return (
            switch["paused_after"] is not None
            and switch["reads"] > switch["paused_after"]
        )

    def set_switch():
        switch["set"] += 1

    monkeypatch.setattr(window, "read_kill_switch", read)
    monkeypatch.setattr(window, "set_kill_switch", set_switch)
    health = {"status": 200, "urls": []}

    def get(url, timeout):
        health["urls"].append(url)
        return window.httpx.Response(health["status"])

    monkeypatch.setattr(window.httpx, "get", get)
    values = {
        loc: "initial-value" for e in REGISTRY["credentials"] for loc in e["locations"]
    }
    fake = FailingInfisical(values)
    signals = FakeSignals()
    signals.render_service_names[SERVICE] = "api-server"
    signals.render[SERVICE] = Deploy("live", AFTER_WRITE)
    signals.render_deploy_statuses[SERVICE] = "live"
    ctx = Context(store=fake, now=clock, signals=signals, runner=True)

    class World:
        pass

    w = World()
    w.clock, w.sleeps, w.fake, w.signals, w.ctx, w.switch, w.health = (
        clock,
        sleeps,
        fake,
        signals,
        ctx,
        switch,
        health,
    )
    w.run = lambda execute=True, registry=REGISTRY: window.run(
        ctx, from_document(registry), execute, CONFIG
    )
    return w


def prod_sync(folder, auto_redeploy):
    return {
        "name": f"render {folder}",
        "env": "prod",
        "folder": folder,
        "status": "succeeded",
        "last_synced_at": (START + timedelta(days=365)).isoformat(),
        "destination": "render",
        "destination_config": {"serviceId": SERVICE},
        "auto_redeploy": auto_redeploy,
    }


def labels(result, status=None):
    return [o.label for o in result["outcomes"] if status is None or o.status == status]


def test_order_is_env_then_lowest_risk_and_operator_modules_are_skipped(world):
    result = world.run()
    assert labels(result) == ORDER
    assert [o.label for o in result["skipped"]] == ["manual"]
    assert "quarterly" not in labels(result)
    # Once per unit, and once more before each env's write (dev, staging and prod here).
    assert world.switch["reads"] == len(ORDER) + 3
    assert result["stopped"] is None


def test_production_rolls_out_last_wherever_the_config_lists_it(monkeypatch):
    config = {**installation.settings(), "environments": ["prod", "dev", "staging"], "prod_environment": "prod"}
    monkeypatch.setattr(installation, "settings", lambda: config)
    assert window.env_order() == ("dev", "staging", "prod")


def test_the_window_takes_daily_and_weekly_entries_only(world):
    registry = {
        "credentials": [
            entry(
                f"every-{days}",
                "R3",
                [f"dev:/vendors/every-{days}:KEY"],
                cadence=f"{days}d",
            )
            for days in (1, 7, 30)
        ]
    }
    units, skipped = window.plan_units(from_document(registry))
    assert [u.credential.id for u in units] == ["every-1", "every-7"]
    assert skipped == []


def daily_aws(world, monkeypatch):
    fake_aws = FakeAws(unsettled=0)
    monkeypatch.setattr(aws_test.aws_module.subprocess, "run", fake_aws)
    for folder in aws_test.FOLDERS:
        for key, value in (
            ("AWS_ACCESS_KEY_ID", aws_test.OLD_ID),
            ("AWS_DEFAULT_REGION", "us-east-1"),
            ("AWS_SECRET_ACCESS_KEY", aws_test.OLD_SECRET),
        ):
            world.fake.put(Location.parse(f"{folder}:{key}"), value)
    daily = entry(
        "aws/ci-deployer",
        "R1",
        [
            f"{folder}:{key}"
            for folder in aws_test.FOLDERS
            for key in (
                "AWS_ACCESS_KEY_ID",
                "AWS_DEFAULT_REGION",
                "AWS_SECRET_ACCESS_KEY",
            )
        ],
        vendor="aws",
        cadence="1d",
        soak="18h",
        consumers=[{"kind": "plain", "name": "developer machines", "pickup": "next-run"}],
        provider={"module": "aws_iam_access_key", "sync_wait_s": 0},
    )
    return fake_aws, {"credentials": [daily]}


def test_a_long_soak_aws_key_takes_three_windows_mint_deactivate_then_delete_and_mint(
    world, monkeypatch
):
    fake_aws, registry = daily_aws(world, monkeypatch)
    outcomes, mints = [], []
    for _ in range(3):
        before = len(fake_aws.commands("create-access-key"))
        [outcome] = world.run(registry=registry)["outcomes"]
        outcomes.append((outcome.status, outcome.actions))
        mints.append(len(fake_aws.commands("create-access-key")) - before)
        world.clock.offset += timedelta(days=1)
    assert outcomes == [
        ("done", ["rotated"]),
        ("done", ["deactivated"]),
        ("done", ["revoked", "rotated"]),
    ]
    assert mints == [1, 0, 1]
    assert aws_test.OLD_ID not in fake_aws.keys
    assert {k["Status"] for k in fake_aws.keys.values()} == {"Active"}
    assert len(fake_aws.keys) == 2
    pending = state.pending_propagation("aws/ci-deployer")
    assert pending["old"]["access_key_id"] == aws_test.NEW_ID


def test_a_dry_run_reports_the_aws_deactivation_window_without_planning_a_rotation(
    world, monkeypatch
):
    fake_aws, registry = daily_aws(world, monkeypatch)
    world.run(registry=registry)
    world.clock.offset += timedelta(days=1)
    writes = ("create-access-key", "update-access-key", "delete-access-key")
    before = [len(fake_aws.commands(w)) for w in writes]
    [outcome] = world.run(registry=registry, execute=False)["outcomes"]
    assert (outcome.status, outcome.actions) == ("done", ["would deactivate"])
    assert [len(fake_aws.commands(w)) for w in writes] == before
    assert {k["Status"] for k in fake_aws.keys.values()} == {"Active"}


def fail_health_after_deactivation(fake_aws, monkeypatch):
    monkeypatch.setattr(
        window.Window,
        "_url_ok",
        lambda self, url: fake_aws.keys[aws_test.OLD_ID]["Status"] == "Active",
    )


def test_a_failed_health_check_after_a_deactivation_keeps_the_rollback_command(
    world, monkeypatch
):
    fake_aws, registry = daily_aws(world, monkeypatch)
    world.run(registry=registry)
    world.clock.offset += timedelta(days=1)
    prod_folder = next(f for f in aws_test.FOLDERS if f.startswith("prod:"))
    world.fake.sync_list = [prod_sync(prod_folder.split(":", 1)[1], auto_redeploy=True)]
    fail_health_after_deactivation(fake_aws, monkeypatch)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert outcome.status == "stopped" and outcome.actions == ["deactivated"]
    assert "health check failed" in outcome.reason
    assert "update-access-key" in outcome.reason and "--status Active" in outcome.reason


def test_a_dry_run_inside_the_inactive_soak_is_blocked_and_plans_no_rotation(
    world, monkeypatch
):
    fake_aws, registry = daily_aws(world, monkeypatch)
    world.run(registry=registry)
    world.clock.offset += timedelta(days=1)
    world.run(registry=registry)
    world.clock.offset += timedelta(hours=6)
    [outcome] = world.run(registry=registry, execute=False)["outcomes"]
    assert outcome.status == "blocked" and "delete waits until" in outcome.reason
    assert outcome.actions == ["revoke"]


def test_a_journal_failure_after_deactivation_still_runs_the_health_check(
    world, monkeypatch
):
    fake_aws, registry = daily_aws(world, monkeypatch)
    world.run(registry=registry)
    world.clock.offset += timedelta(days=1)
    prod_folder = next(f for f in aws_test.FOLDERS if f.startswith("prod:"))
    world.fake.sync_list = [prod_sync(prod_folder.split(":", 1)[1], auto_redeploy=True)]
    fail_health_after_deactivation(fake_aws, monkeypatch)
    real_append = state.append

    def failing_append(record):
        if record.get("action") in ("aws-key-deactivated", "revoke-incomplete"):
            raise OSError("journal unreachable")
        return real_append(record)

    monkeypatch.setattr(state, "append", failing_append)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert outcome.status == "stopped" and outcome.actions == ["deactivated"]
    assert "health check failed" in outcome.reason
    assert "journaling aws-key-deactivated failed" in outcome.reason
    assert "journaling revoke-incomplete failed" in outcome.reason
    assert {k["Status"] for k in fake_aws.keys.values()} == {"Active", "Inactive"}


def test_next_window_revokes_then_rotates_and_a_blocked_revoke_never_mints_again(world):
    world.run()
    FakeVendor.usage_signal["prod-r3"] = Usage.FAILED
    world.clock.offset += timedelta(days=7)
    result = world.run()
    by_label = {o.label: o for o in result["outcomes"]}
    assert by_label["dev-r3"].actions == ["revoked", "rotated"]
    assert by_label["prod-r3"].status == "blocked"
    assert "a usage source failed" in by_label["prod-r3"].reason
    assert "prod-r3" not in FakeVendor.revoked
    pending = state.pending_propagation("prod-r3")
    assert pending["propagated_at"] == START.isoformat()


def test_a_dry_run_writes_nothing_and_never_sets_the_switch(world):
    result = world.run(execute=False)
    assert all(o.actions == ["would rotate"] for o in result["outcomes"])
    assert world.fake.batches == [] and world.switch["set"] == 0


def test_a_failing_credential_is_skipped_and_the_window_goes_on(world):
    FakeVendor.fail_mint.add("dev-r0")
    result = world.run()
    assert labels(result, "error") == ["dev-r0"]
    assert labels(result, "done") == [x for x in ORDER if x != "dev-r0"]
    assert result["stopped"] is None and world.switch["set"] == 0


def test_an_incomplete_propagate_stops_the_window_and_sets_the_kill_switch(world):
    registry = {
        "credentials": [
            entry(
                "split",
                "R3",
                ["dev:/vendors/split:KEY", "prod:/vendors/split:KEY"],
            ),
            entry("after", "R0", ["prod:/vendors/after:KEY"]),
        ]
    }
    world.fake.put(Location.parse("dev:/vendors/split:KEY"), "initial-value")
    world.fake.put(Location.parse("prod:/vendors/split:KEY"), "initial-value")
    world.fake.put(Location.parse("prod:/vendors/after:KEY"), "initial-value")
    FailingInfisical.failing.add("/vendors/split")
    result = world.run(registry=registry)
    split, after = result["outcomes"]
    assert "propagate-incomplete" in split.reason
    assert world.switch["set"] == 1 and result["paused"] is True
    # The shared prod request was refused; "after" wrote nothing in it, so it was written on its own.
    assert (after.status, after.actions) == ("done", ["rotated"])
    assert state.pending_propagation("after") is not None


def test_a_failure_after_a_prod_write_health_checks_it_and_stops_only_that_unit(world):
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=False)]
    FakeVendor.fail_cleanup.add("prod-r3")
    result = world.run()
    assert labels(result)[-2:] == ORDER[-2:]
    stopped, written_with_it = result["outcomes"][-2:]
    assert stopped.status == "stopped" and not stopped.stop
    assert "failed after the write" in stopped.reason
    assert stopped.written == [Location.parse("prod:/vendors/prod-r3:KEY")]
    # prod-r0 shared the write and is health-checked with it, then after the deploy both owe, which still goes out.
    assert written_with_it.status == "done"
    assert world.health["urls"] == ["https://health.example/healthz"] * 2
    assert result["owed_deploys"] == {}
    assert any(line.startswith("deployed Render") for line in result["deploys"])
    assert world.switch["set"] == 0


def test_a_dual_key_failure_after_its_write_stops_the_window(world, monkeypatch):
    key, previous = (
        "prod:/api:SESSION_KEY",
        "prod:/api:SESSION_KEY_PREVIOUS",
    )
    world.fake.put(Location.parse(key), "current-session-secret")
    world.fake.put(Location.parse(previous), "")
    world.fake.put(Location.parse("prod:/vendors/after:KEY"), "initial-value")
    registry = {
        "credentials": [
            entry(
                "api/session",
                "R3",
                [key, previous],
                vendor="internal",
                provider={"module": "dual_key"},
            ),
            entry("after", "R0", ["prod:/vendors/after:KEY"]),
        ]
    }
    appended = state.append

    def journal_down(record):
        if str(record.get("action", "")).startswith("dual-key-"):
            raise RotationError("journal write kept conflicting")
        return appended(record)

    monkeypatch.setattr(state, "append", journal_down)
    result = world.run(registry=registry)
    assert labels(result) == [previous.removesuffix("_PREVIOUS"), "after"]
    assert result["outcomes"][0].written == [Location.parse(previous)]
    assert "kept conflicting" in result["outcomes"][0].reason
    assert world.switch["set"] == 1


class UnreadableReach(FailingInfisical):
    def list_folder(self, env, path):
        raise RotationError("Infisical GET /api/v3/secrets/raw returned 403")


def test_an_unreadable_reach_after_a_prod_write_stops(world):
    world.fake.__class__ = UnreadableReach
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=False)]
    result = world.run(registry={"credentials": REGISTRY["credentials"][2:3]})
    assert result["outcomes"][-1].status == "stopped"
    assert any(
        line.startswith("prod-r3: health check could not run")
        for line in result["health_failures"]
    )


def runner_reach_map(world, tmp_path, monkeypatch, data):
    """Runner mode reading this map, as a runner without project-wide value read: its live render of a stale map fails."""
    path = tmp_path / "reach-map.yaml"
    if data is not None:
        path.write_text(yaml.safe_dump(data))
    monkeypatch.setattr(reach_map, "default_path", lambda: path)
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")

    def refused(store):
        raise RotationError("runner may not read values")

    monkeypatch.setattr(reach_render, "refreshed", refused)


SHARED = ("prod", "/shared")


def import_shared(world, folder):
    """`folder` imports /shared, which holds nothing rotated: a folder in the credential's reach that does not receive
    its value, so a key added there still blocks (`ReachMap._covered`)."""
    world.fake.put(Location.parse("prod:/shared:REGION"), "us-east-1")
    world.fake.folder_imports[folder] = [*world.fake.folder_imports.get(folder, []), SHARED]


def rendered_map(world, ids, syncs=(), registry=REGISTRY):
    """The map a reach render would write for these registry entries: every location written, each folder recorded."""
    entries = [e for e in registry["credentials"] if e["id"] in ids]
    written = {Location.parse(loc) for e in entries for loc in e["locations"]}
    reaching = {s["name"]: s for s in syncs}
    folders = {(loc.env, loc.path) for loc in written} | {
        (sync["env"], sync["folder"]) for sync in syncs
    }
    folders |= {target for folder in set(folders) for target in world.fake.folder_imports.get(folder, [])}
    return {
        "syncs": {
            name: {
                **reach_map.sync_identity(sync),
                "folders_seen": [reach_map.folder_text((sync["env"], sync["folder"]))],
            }
            for name, sync in reaching.items()
        },
        "folders": {
            reach_map.folder_text(folder): reach_map.folder_record(
                folder, world.fake.describe_folder(*folder), written
            )
            for folder in sorted(folders)
        },
        "written": sorted(str(loc) for loc in written),
        "dependents": {
            str(loc): sorted(str(d) for d in world.fake.reference_dependents(loc))
            for loc in written
        },
        "credentials": {
            e["id"]: {
                loc: [
                    n
                    for n, s in reaching.items()
                    if s["folder"] == Location.parse(loc).path
                ]
                for loc in e["locations"]
            }
            for e in entries
        },
    }


def test_in_runner_mode_a_map_stale_before_the_write_blocks_only_that_unit(
    world, tmp_path, monkeypatch
):
    sync = prod_sync("/vendors/prod-r3", auto_redeploy=False)
    world.fake.sync_list = [sync]
    runner_reach_map(
        world, tmp_path, monkeypatch, rendered_map(world, {"prod-r3"}, [sync])
    )
    world.fake.list_folder = None
    result = world.run(registry={"credentials": REGISTRY["credentials"][1:3]})
    [blocked] = [o for o in result["outcomes"] if o.label == "dev-r0"]
    assert blocked.status == "blocked" and blocked.stale_map
    assert blocked.line() == (
        "blocked dev-r0: rotate (reach map stale before write (dev-r0 is not in the map); re-render)"
    )
    assert {b.path for b in world.fake.batches} == {"/vendors/prod-r3"}
    assert labels(result, "done") == ["prod-r3"]
    assert result["stopped"] is None and not result["paused"]
    assert world.switch["set"] == 0
    assert (
        f"- skipped, reach map stale before write: dev-r0; re-render with `{reach_map.rerender()}`"
        in window.summary(result)
    )


def test_in_runner_mode_a_key_added_since_the_render_blocks_only_the_writes_it_reaches(
    world, tmp_path, monkeypatch
):
    import_shared(world, ("prod", "/vendors/prod-r3"))
    runner_reach_map(
        world, tmp_path, monkeypatch, rendered_map(world, {"dev-r0", "prod-r3"})
    )
    world.fake.put(Location.parse("prod:/shared:UNRELATED"), "literal")
    result = world.run(registry={"credentials": REGISTRY["credentials"][1:3]})
    assert labels(result, "blocked") == ["prod-r3"]
    assert labels(result, "done") == ["dev-r0"]
    [blocked] = [o for o in result["outcomes"] if o.status == "blocked"]
    assert (
        "keys added since the render: prod:/shared:UNRELATED"
        in blocked.reason
    )
    assert {b.path for b in world.fake.batches} == {"/vendors/dev-r0"}
    assert FakeVendor.revoked == []
    assert result["stopped"] is None and world.switch["set"] == 0
    assert [line for line in window.summary(result).splitlines() if "warning" in line] == [
        "- warning: reach map drift that blocked no checked unit: "
        f"prod:/shared:UNRELATED added; re-render with `{reach_map.rerender()}`"
    ]


def test_in_runner_mode_no_map_blocks_every_write_and_names_the_rerender(
    world, tmp_path, monkeypatch
):
    runner_reach_map(world, tmp_path, monkeypatch, None)
    result = world.run(registry={"credentials": REGISTRY["credentials"][1:3]})
    assert labels(result, "blocked") == ["dev-r0", "prod-r3"]
    assert world.fake.batches == [] and world.switch["set"] == 0
    assert reach_map.rerender() in window.summary(result)


def test_in_runner_mode_a_map_gone_stale_between_the_write_and_its_pickup_stops_the_unit(
    world, tmp_path, monkeypatch
):
    sync = prod_sync("/vendors/prod-r3", auto_redeploy=True)
    world.fake.sync_list = [sync]
    runner_reach_map(
        world, tmp_path, monkeypatch, rendered_map(world, {"prod-r3"}, [sync])
    )
    send = world.fake.write

    def concurrent_change(request):
        send(request)
        world.fake.folder_imports[("prod", "/vendors/prod-r3")] = [("prod", "/other")]

    world.fake.write = concurrent_change
    result = world.run(registry={"credentials": REGISTRY["credentials"][2:3]})
    [outcome] = result["outcomes"]
    assert outcome.status == "stopped" and outcome.actions == ["rotated"]
    assert any(
        "prod:/vendors/prod-r3 (imports changed)" in line
        for line in result["health_failures"]
    )
    assert not result["paused"] and world.switch["set"] == 0


def test_in_runner_mode_the_reach_map_owes_the_deploy_across_the_window_own_write(
    world, tmp_path, monkeypatch
):
    sync = prod_sync("/vendors/prod-r3", auto_redeploy=False)
    world.fake.sync_list = [sync]
    written = Location.parse("prod:/vendors/prod-r3:KEY")
    folder = ("prod", "/vendors/prod-r3")
    runner_reach_map(
        world,
        tmp_path,
        monkeypatch,
        {
            "syncs": {
                sync["name"]: {
                    **reach_map.sync_identity(sync),
                    "folders_seen": [reach_map.folder_text(folder)],
                }
            },
            "folders": {
                reach_map.folder_text(folder): reach_map.folder_record(
                    folder, world.fake.describe_folder(*folder), {written}
                )
            },
            "written": [str(written)],
            "credentials": {"prod-r3": {str(written): [sync["name"]]}},
        },
    )
    world.fake.list_folder = None
    result = world.run(registry={"credentials": REGISTRY["credentials"][2:3]})
    assert labels(result, "done") == ["prod-r3"]
    assert world.signals.triggered == [SERVICE]
    assert result["stopped"] is None and result["health_failures"] == []


def unrecorded_sync():
    return {
        **prod_sync("/new-config", auto_redeploy=True),
        "destination_config": {"serviceId": "srv-new"},
    }


@pytest.mark.parametrize(
    "keeps_old, fields",
    [(True, {}), (False, {}), (True, {"overlap": "unverified"})],
    ids=["old-value-lives", "replaced-at-mint", "overlap"],
)
def test_in_runner_mode_a_sync_on_an_unrecorded_folder_blocks_only_writes_that_end_the_old_value(
    world, tmp_path, monkeypatch, keeps_old, fields
):
    monkeypatch.setattr(FakeVendor, "abandon_revokes", keeps_old)
    registry = {"credentials": [{**REGISTRY["credentials"][2], **fields}]}
    sync = prod_sync("/vendors/prod-r3", auto_redeploy=False)
    world.fake.sync_list = [sync]
    runner_reach_map(
        world, tmp_path, monkeypatch, rendered_map(world, {"prod-r3"}, [sync], registry)
    )
    world.fake.sync_list = [sync, unrecorded_sync()]
    world.fake.list_folder = None
    detail = "Secret Syncs added: render /new-config; removed: none; changed: none"
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    if not keeps_old or fields:
        assert outcome.status == "blocked" and outcome.stale_map, outcome.line()
        assert detail in outcome.reason and world.fake.batches == []
        return
    assert outcome.status == "done", outcome.line()
    assert world.signals.triggered == [SERVICE]
    assert result["stopped"] is None and result["health_failures"] == []
    assert [line for line in window.summary(result).splitlines() if "warning" in line] == [
        (
            "- warning: reach map drift that blocked no checked unit: "
            f"{detail}; re-render with `{reach_map.rerender()}`"
        )
    ]

    world.clock.offset += timedelta(days=7)
    batches = len(world.fake.batches)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert FakeVendor.revoked == []
    assert outcome.status == "blocked" and outcome.stale_map and detail in outcome.reason
    assert outcome.actions == ["revoke"] and len(world.fake.batches) == batches


def test_in_runner_mode_a_waived_write_with_failing_health_rolls_back_and_stops_the_window(
    world, tmp_path, monkeypatch
):
    monkeypatch.setattr(FakeVendor, "abandon_revokes", True)
    registry = {"credentials": [REGISTRY["credentials"][2]]}
    [location] = registry["credentials"][0]["locations"]
    sync = prod_sync("/vendors/prod-r3", auto_redeploy=False)
    world.fake.sync_list = [sync]
    runner_reach_map(
        world, tmp_path, monkeypatch, rendered_map(world, {"prod-r3"}, [sync], registry)
    )
    old = world.fake.get_secret(Location.parse(location)).value.reveal()
    world.fake.sync_list = [sync, unrecorded_sync()]
    world.fake.list_folder = None
    world.health["status"] = 503
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert "rolled back" in outcome.actions, outcome.line()
    assert world.fake.get_secret(Location.parse(location)).value.reveal() == old
    assert "still failing after the rollback" in result["stopped"]


@pytest.mark.real_cutover
def test_in_runner_mode_a_sync_on_an_unrecorded_folder_blocks_a_dual_key_step(
    world, monkeypatch, tmp_path
):
    registry, key, _, _ = daily_dual(world, monkeypatch)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    steps = state.dual_key_steps(str(key))
    world.clock.offset += timedelta(days=1)
    runner_reach_map(
        world,
        tmp_path,
        monkeypatch,
        rendered_map(world, {"api/session"}, world.fake.sync_list, registry),
    )
    world.fake.sync_list.append(unrecorded_sync())
    batches = len(world.fake.batches)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert outcome.status == "blocked" and outcome.stale_map, outcome.line()
    assert "Secret Syncs added: render /new-config" in outcome.reason
    assert len(world.fake.batches) == batches
    assert state.dual_key_steps(str(key)) == steps


def test_the_kill_switch_is_reread_before_every_credential(world):
    world.switch["paused_after"] = 2
    result = world.run(registry={"credentials": DEV_ENTRIES})
    assert labels(result) == ORDER[:2]
    assert "kill switch" in result["stopped"]
    assert world.switch["set"] == 0


def test_an_unreadable_kill_switch_stops_before_anything_runs(world):
    world.switch["error"] = (
        "kill switch /freshkey-tests/paused unreadable: AccessDenied"
    )
    result = world.run()
    assert result["outcomes"] == [] and "unreadable" in result["stopped"]
    assert world.fake.batches == []


def test_a_failed_prod_health_check_stops_the_window_and_sets_the_switch(world):
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=True)]
    world.health["status"] = 503
    result = world.run()
    assert labels(result)[-2:] == ORDER[-2:]
    # Only the unit behind the failing service stops; prod is still unhealthy and it had no rollback to try.
    assert [o.status for o in result["outcomes"][-2:]] == ["stopped", "done"]
    assert any("did not return 200" in line for line in result["health_failures"])
    assert world.switch["set"] == 1


def test_a_newer_prod_deploy_that_fails_fails_the_health_check(world):
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=True)]
    world.signals.render[SERVICE] = Deploy("build_failed", AFTER_WRITE)
    result = world.run()
    assert any(
        f"deploy from {AFTER_WRITE.isoformat()} ended build_failed" in line
        for line in result["health_failures"]
    )
    assert world.switch["set"] == 1

def test_a_retry_after_an_image_pull_failure_that_also_fails_fails_the_health_check(world):
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=True)]
    world.signals.render[SERVICE] = Deploy("update_failed", AFTER_WRITE, "new_commit", "dep-pull")
    world.signals.render_pull_failures |= {"dep-pull", f"dep-{SERVICE}-1"}
    world.signals.render_deploy_statuses[SERVICE] = "update_failed"
    result = world.run()
    assert world.signals.triggered == [SERVICE, SERVICE]
    assert result["deploys"] == [f"redeployed Render api-server (dep-{SERVICE}-2)"]
    assert any("ended update_failed after a retry" in line for line in result["health_failures"])
    assert world.switch["set"] == 1

def test_a_failed_owed_deploy_ends_while_the_flush_holds_the_deploy_lock(world):
    """`deploy_env` keeps the deploy lock on its own thread while its pool runs each owed deploy."""
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=False)]
    world.signals.render_deploy_statuses[SERVICE] = "update_failed"
    checks = window.Window(world.ctx, CONFIG, True)
    owed = window.OwedDeploy("render", SERVICE, {"render /vendors/prod-r3": START}, {"prod-r3"})
    checks.deploy_due["prod"][SERVICE] = owed
    flushed = []
    worker = threading.Thread(
        target=lambda: flushed.append(checks._deploy_owed("prod", checks.deploy_due, SERVICE, owed, False))
    )
    with checks._deploy_lock:
        worker.start()
        worker.join(10)
        ended = not worker.is_alive()
    worker.join()
    assert ended
    [(done, failures, _)] = flushed
    assert done == [] and "ended update_failed" in failures[0]
    assert world.signals.triggered == [SERVICE]


class Monotonic:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += window.POLL_S
        return self.now


def polled(world, monkeypatch, deploys):
    reads = []

    def latest(service_id):
        reads.append(service_id)
        return deploys[min(len(reads), len(deploys)) - 1]

    monkeypatch.setattr(world.signals, "render_latest_deploy", latest)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=True)]
    config = {**CONFIG, "deploy_timeout_s": 60}
    return reads, window.run(
        world.ctx, from_document({"credentials": REGISTRY["credentials"][2:3]}), True, config
    )


def test_no_new_deploy_by_the_timeout_fails_the_health_check(world, monkeypatch):
    reads, result = polled(
        world, monkeypatch, [Deploy("live", START - timedelta(days=1))]
    )
    assert len(reads) > 2
    assert any("nothing deployed since" in line for line in result["health_failures"])
    assert world.switch["set"] == 1


def test_a_deploy_that_starts_and_goes_live_during_the_wait_passes(world, monkeypatch):
    old = Deploy("live", START - timedelta(days=1))
    reads, result = polled(
        world,
        monkeypatch,
        [old, Deploy("build_in_progress", AFTER_WRITE), Deploy("live", AFTER_WRITE)],
    )
    assert len(reads) == 3
    assert result["health_failures"] == [] and result["stopped"] is None
    assert world.health["urls"] == ["https://health.example/healthz"]


def heroku_sync(folder):
    return {
        "name": f"heroku {folder}",
        "env": "prod",
        "folder": folder,
        "status": "succeeded",
        "last_synced_at": AFTER_WRITE.isoformat(),
        "destination": "heroku",
        "destination_config": {"appName": HEROKU_APP},
    }


def test_a_heroku_app_without_a_release_since_the_write_fails_the_health_check(
    world, monkeypatch
):
    world.fake.sync_list = [heroku_sync("/vendors/prod-r3")]
    world.signals.heroku[HEROKU_APP] = Deploy("succeeded", START - timedelta(days=1))
    reads = []
    latest = world.signals.heroku_latest_release

    def read(app):
        reads.append(app)
        return latest(app)

    monkeypatch.setattr(world.signals, "heroku_latest_release", read)
    result = world.run()
    assert labels(result)[-2:] == ORDER[-2:]
    assert any(
        f"Heroku {HEROKU_APP}: nothing deployed since" in line
        for line in result["health_failures"]
    )
    # The sync's write was the release: a forward-only unit stops on it without a second wait for one.
    assert reads == [HEROKU_APP]
    assert "its Heroku release failed" in result["stopped"]
    assert world.switch["set"] == 1


def test_a_heroku_app_with_a_succeeded_release_since_the_write_passes(world):
    world.fake.sync_list = [heroku_sync("/vendors/prod-r3")]
    world.signals.heroku[HEROKU_APP] = Deploy("succeeded", AFTER_WRITE)
    result = world.run()
    assert result["stopped"] is None and result["health_failures"] == []
    assert world.health["urls"] == ["https://heroku.example/healthz"]


def test_a_deploy_during_the_revoke_does_not_count_for_the_rotation_after_it(
    world, monkeypatch
):
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=True)]
    registry = {"credentials": REGISTRY["credentials"][2:3]}
    assert world.run(registry=registry)["stopped"] is None
    world.clock.offset += timedelta(days=7)
    revoke_check_ends = START + timedelta(days=7, minutes=10)
    world.signals.render[SERVICE] = Deploy("live", START + timedelta(days=7, minutes=1))
    real_get = window.httpx.get

    def slow_get(url, timeout):
        world.clock.offset = revoke_check_ends - START
        return real_get(url, timeout)

    monkeypatch.setattr(window.httpx, "get", slow_get)
    result = world.run(registry=registry)
    assert result["outcomes"][0].actions == ["revoked", "rotated"]
    assert any(
        f"nothing deployed since {revoke_check_ends.isoformat()}" in line
        for line in result["health_failures"]
    )
    assert result["outcomes"][0].status == "stopped"


def test_services_whose_syncs_do_not_redeploy_get_one_deploy_at_the_end_of_the_env(
    world,
):
    world.fake.sync_list = [
        prod_sync("/vendors/prod-r3", auto_redeploy=False),
        {**prod_sync("/vendors/prod-r0", auto_redeploy=False), "name": "second"},
    ]
    result = world.run()
    assert world.signals.triggered == [SERVICE]
    assert result["deploys"] == [f"deployed Render api-server (dep-{SERVICE}-1)"]
    # One check after the shared write, one after the deploy.
    assert world.health["urls"].count("https://health.example/healthz") == 2
    assert result["stopped"] is None


def test_a_sync_that_landed_during_the_sync_wait_still_gets_its_owed_deploy(
    world, monkeypatch
):
    def wait(seconds):
        world.clock.offset += timedelta(seconds=seconds)

    monkeypatch.setattr(runner.time, "sleep", wait)
    during_wait = {
        **prod_sync("/vendors/prod-r3", auto_redeploy=False),
        "last_synced_at": (START + timedelta(minutes=2)).isoformat(),
    }
    world.fake.sync_list = [during_wait]
    slow = entry(
        "prod-r3",
        "R3",
        ["prod:/vendors/prod-r3:KEY"],
        provider={"module": "fake_vendor", "sync_wait_s": 300},
    )
    result = world.run(registry={"credentials": [slow]})
    assert world.signals.triggered == [SERVICE]
    assert result["deploys"] == [f"deployed Render api-server (dep-{SERVICE}-1)"]
    assert result["stopped"] is None


def test_a_deploy_whose_sync_has_not_landed_is_not_triggered(world):
    stale = {
        **prod_sync("/vendors/prod-r3", auto_redeploy=False),
        "last_synced_at": START.isoformat(),
    }
    world.fake.sync_list = [stale]
    world.clock.offset += timedelta(hours=1)
    result = world.run()
    assert world.signals.triggered == []
    assert any("did not succeed after the write" in line for line in result["deploys"])
    assert world.switch["set"] == 1


def test_a_dual_key_entry_stages_and_swaps_each_due_window(world):
    key, previous = (
        "prod:/api:SESSION_KEY",
        "prod:/api:SESSION_KEY_PREVIOUS",
    )
    world.fake.put(Location.parse(key), "current-session-secret")
    world.fake.put(Location.parse(previous), "")
    registry = {
        "credentials": [
            entry(
                "api/session",
                "R1",
                [key, previous],
                vendor="internal",
                keep_previous=5,
                provider={"module": "dual_key"},
            )
        ]
    }
    steps = []
    for _ in range(3):
        result = world.run(registry=registry)
        steps += [o.actions for o in result["outcomes"]]
        world.clock.offset += timedelta(days=7)
    assert steps == [["stage", "swap"]] * 3
    held = world.fake.get_secret(Location.parse(previous)).value.reveal().split(",")
    assert len(held) == 3 and "current-session-secret" in held


def test_summary_carries_no_value(world):
    result = world.run()
    text = window.summary(result)
    assert "key-" not in text and "initial-value" not in text
    assert text.startswith("*Secret rotation window* 2026-11-03 (execute): 5 done")


def test_a_clean_window_alerts_nobody(world):
    result = world.run()
    assert result["outcomes"] and window.alert(result) is None


def alert_result(outcomes, **extra):
    return {
        "mode": "execute",
        "date": "2026-11-13",
        "outcomes": outcomes,
        "deploys": [],
        "health_failures": [],
        "notes": [],
        "owed_deploys": {},
        "stopped": None,
        **extra,
    }


def test_the_alert_names_each_item_needing_a_person_on_one_line():
    result = alert_result(
        [
            window.Outcome("prod-r0", "prod", "done", ["revoked"]),
            window.Outcome(
                "prod-r1",
                "prod",
                "blocked",
                reason="usage in_use within the soak; 3 requests since 2026-11-12 (cloudtrail)",
            ),
            window.Outcome("dev-r3", "dev", "not-due"),
            window.Outcome(
                "prod-r2",
                "prod",
                "blocked",
                reason="usage: soak not over: 1 day, 2:00:00 of 6 days, 0:00:00 since propagate",
                soak_wait=True,
            ),
            window.Outcome(
                "prod-r4",
                "prod",
                "stopped",
                reason=f"{window.AT_DEADLINE} (pickup): next window recovers it",
            ),
            window.Outcome(
                "gcp/sa-key",
                "prod",
                "waiting",
                ["awaiting delete"],
                "old key k1 is disabled; delete waits until 2026-11-14",
            ),
            window.Outcome(
                "acme/ops-key",
                "prod",
                "waiting",
                ["awaiting delete"],
                "usage in_use; 2 requests (cloudtrail)",
                refused_delete="usage in_use; 2 requests (cloudtrail)",
            ),
        ],
        deploys=["render:srv-api deployed dep-123"],
        owed_deploys={"prod": ["render:srv-api"]},
        health_ok=["SQL probe ok"],
        notes=[
            f"dev-r1: {window.NOT_PICKED_UP}: not cut over: dev:/backend: UNKNOWN",
            "non-prod lane failed, prod went on: KeyError: 'region'",
        ],
    )
    assert window.alert(result, footer="Full log: the runner's journal") == (
        ":rotating_light: *Secret rotation needs a person*\n"
        "(window 2026-11-13, execute: 2 blocked, 1 cut at deadline, 1 done, 1 not-due, 2 waiting)\n"
        "• `prod-r1` blocked: usage in_use within the soak\n"
        "• `acme/ops-key`: old key's delete is due but refused: usage in_use\n"
        "• non-prod lane failed, prod went on: KeyError: 'region'\n"
        "• `render:srv-api` (prod): deploy still owed, deploy by hand\n"
        "Full log: the runner's journal"
    )


def test_a_stuck_state_seen_clear_by_one_run_kind_is_posted_again_when_it_returns(state_dir):
    class Sink:
        def __init__(self):
            self.posted = []

        def summary(self, text):
            self.posted.append(text)

    stuck = alert_result([window.Outcome("prod-r1", "prod", "error", reason="boom")])
    clear = alert_result([window.Outcome("prod-r1", "prod", "done")])
    sink = Sink()
    window.report(sink, stuck, "window")
    window.report(sink, stuck, "hourly")
    window.report(sink, clear, "hourly")
    window.report(sink, stuck, "hourly")
    window.report(sink, stuck, "hourly")
    assert ["`prod-r1` error: boom" in text for text in sink.posted] == [True, True, True]


def test_a_stop_and_a_revoke_held_by_use_are_posted_again_each_day_they_stay_open(state_dir, monkeypatch):
    class Sink:
        def __init__(self):
            self.posted = []

        def summary(self, text):
            self.posted.append(text)

    clock = [datetime(2026, 11, 13, 6, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(window, "datetime", Clock)
    held = window.Outcome(
        "prod-r1",
        "prod",
        "blocked",
        ["revoke"],
        "usage: old credential is still in use; a consumer was missed",
        usage_held={
            "since": "2026-11-12T06:00:00+00:00",
            "evidence": ["acme-key-1: last used 2026-11-13T05:10:00Z (sts, us-east-1)"],
        },
    )
    tripped = alert_result([held], stopped="prod health check failed after the revoke", paused=True)
    paused = alert_result([held], stopped="kill switch acme-switch is set")
    sink = Sink()
    posts = []
    for result, hours in [(tripped, 0), (paused, 1), (paused, 1), (paused, 24)]:
        clock[0] += timedelta(hours=hours)
        posted = window.report(sink, result)
        posts.append((posted is not None, window.all_reported(posted, result)))
    assert posts == [(True, False), (True, False), (False, True), (True, False)]
    assert "window stopped: kill switch acme-switch is set; rotation not running for 1d02h, first stopped by: " \
        "prod health check failed after the revoke" in sink.posted[-1]
    assert "`prod-r1` revoke held by use for 2d02h; a reader still on the old value, or a stolen copy, keeps it " \
        "alive; last use: acme-key-1: last used 2026-11-13T05:10:00Z" in sink.posted[-1]

@pytest.fixture
def ssm_switch(monkeypatch):
    """The SSM switch itself, its `aws` call faked by each test, in place of the in-memory one every test gets."""
    switch = kill_switch.SsmParameterKillSwitch("/freshkey-tests/paused", "us-east-1")
    monkeypatch.setattr(installation, "kill_switch", lambda: switch)
    return switch


@pytest.mark.parametrize(
    ("value", "paused"),
    [("false", False), ("true", True), ("TRUE", True), ("paused", True)],
)
def test_the_kill_switch_pauses_on_anything_but_false(ssm_switch, monkeypatch, value, paused):
    def ssm(*args, timeout=60):
        assert args[:4] == ("ssm", "get-parameter", "--name", ssm_switch.name)
        body = '{"Parameter": {"Value": "%s"}}' % value
        return subprocess.CompletedProcess(args, 0, body, "")

    monkeypatch.setattr(kill_switch, "aws", ssm)
    assert window.kill_switch().paused() is paused


def test_a_write_or_revoke_reads_the_switch_fresh_where_planning_reuses_a_recent_reading(
    ssm_switch, monkeypatch
):
    answers = [(0, "false"), (0, "true"), (254, "")]

    def ssm(*args, timeout=60):
        code, value = answers[0]
        body = '{"Parameter": {"Value": "%s"}}' % value
        return subprocess.CompletedProcess(args, code, body, "AccessDenied")

    monkeypatch.setattr(kill_switch, "aws", ssm)
    assert window.kill_switch_stop() is None
    answers.pop(0)
    assert window.kill_switch_stop() is None
    assert (
        window.kill_switch_stop(fresh=True)
        == f"kill switch {ssm_switch.name} is set"
    )
    answers.pop(0)
    assert "unreadable" in window.kill_switch_stop(fresh=True)


def test_an_unreadable_kill_switch_raises_and_setting_it_overwrites(ssm_switch, monkeypatch):
    calls = []

    def ssm(*args, timeout=60):
        calls.append(args)
        if args[1] == "get-parameter":
            return subprocess.CompletedProcess(args, 254, "", "ParameterNotFound")
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(kill_switch, "aws", ssm)
    with pytest.raises(RotationError, match="unreadable: ParameterNotFound"):
        window.kill_switch().paused()
    window.kill_switch().pause()
    put = calls[-1]
    assert put[:2] == ("ssm", "put-parameter") and "--overwrite" in put
    assert put[put.index("--value") + 1] == "true"


def test_a_multi_env_credential_still_gets_its_earlier_env_deploys(world):
    dev_service = "srv-dev-server"
    world.signals.render_service_names[dev_service] = "dev-server"
    world.signals.render[dev_service] = Deploy("live", START)
    world.signals.render_deploy_statuses[dev_service] = "live"
    multi = entry(
        "multi", "R1", ["dev:/vendors/multi:KEY", "prod:/vendors/multi:KEY"]
    )
    world.fake.put(Location.parse("dev:/vendors/multi:KEY"), "initial-value")
    world.fake.put(Location.parse("prod:/vendors/multi:KEY"), "initial-value")
    world.fake.sync_list = [
        {
            **prod_sync("/vendors/multi", auto_redeploy=False),
            "name": "dev multi",
            "env": "dev",
            "destination_config": {"serviceId": dev_service},
        }
    ]
    result = world.run(registry={"credentials": [multi]})
    assert world.signals.triggered == [dev_service]
    assert result["deploys"] == [
        f"triggered Render dev-server (dep-{dev_service}-1), not awaited"
    ]


def test_units_written_together_are_judged_from_the_shared_write(world, monkeypatch):
    def wait(seconds):
        world.clock.offset += timedelta(seconds=seconds)

    monkeypatch.setattr(runner.time, "sleep", wait)
    world.fake.sync_list = [
        prod_sync("/vendors/prod-r3", auto_redeploy=True),
        {**prod_sync("/vendors/prod-r0", auto_redeploy=True), "name": "second"},
    ]
    slow = entry(
        "prod-r3",
        "R3",
        ["prod:/vendors/prod-r3:KEY"],
        provider={"module": "fake_vendor", "sync_wait_s": 300},
    )
    world.signals.render[SERVICE] = Deploy("live", START - timedelta(minutes=1))
    result = world.run(registry={"credentials": [slow, REGISTRY["credentials"][0]]})
    assert labels(result) == ["prod-r3", "prod-r0"]
    assert len(world.fake.batches) == 1
    # One sync wait (the longest) for both; the check and the forward retry's both judge from their one write.
    assert result["health_failures"] == [
        f"{label}: Render api-server: nothing deployed since "
        f"{START.isoformat()} (latest live from {(START - timedelta(minutes=1)).isoformat()})"
        for label in ("prod-r3", "prod-r0")
    ] * 2


def test_the_window_pins_and_revokes_without_the_user_only_version_list(
    world, monkeypatch
):
    def forbidden(secret_id):
        raise RotationError(
            "Infisical GET /api/v1/secret/.../secret-versions returned 403"
        )

    monkeypatch.setattr(world.fake, "list_versions", forbidden)
    assert {o.actions[0] for o in world.run()["outcomes"]} == {"rotated"}
    world.clock.offset += timedelta(days=7)
    by_label = {o.label: o for o in world.run()["outcomes"]}
    assert by_label["dev-r3"].actions == ["revoked", "rotated"]


def short_soak(world, cid, risk="R3", env="dev", minutes=10):
    location = f"{env}:/vendors/{cid}:KEY"
    world.fake.put(Location.parse(location), "initial-value")
    return entry(
        cid, risk, [location], cadence="1d", soak=f"{minutes}m"
    )


def journal(cid, action):
    return [
        r
        for r in state.read_all()
        if r.get("credential") == cid
        and r.get("mode") == "execute"
        and r.get("action") == action
    ]


def window_exit_status(monkeypatch, world, registry, result):
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document(registry))
    monkeypatch.setattr("freshkey.stores.infisical.session_token", lambda: "test-token")
    monkeypatch.setattr(
        "freshkey.stores.infisical.InfisicalClient", lambda token: world.fake
    )
    monkeypatch.setattr(cli.window, "run", lambda *args, **kwargs: result)
    monkeypatch.setattr(cli, "runner_mode", lambda: False)
    return cli.main(["window", "--execute"])


def test_a_non_standard_reader_is_reported_though_its_revoke_failed(world, monkeypatch):
    registry = {"credentials": [short_soak(world, "prod-short", env="prod")]}
    world.run(registry=registry)
    FakeVendor.usage_signal["prod-short"] = Usage.IN_USE

    def fail(self, old, prior_values):
        raise RotationError("revoke unavailable")

    monkeypatch.setattr(FakeVendor, "revoke", fail)
    world.clock.offset = timedelta(days=1)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert outcome.status == "error" and "revoke unavailable" in outcome.reason
    assert "non-standard reader of an old credential" in window.summary(result)


def test_a_dry_run_plans_rotations_and_waits_for_nothing(world):
    registry = {"credentials": [short_soak(world, "prod-short", env="prod")]}
    result = world.run(execute=False, registry=registry)
    assert [o.actions for o in result["outcomes"]] == [["would rotate"]]
    assert world.clock() == START and world.sleeps == []
    assert FakeVendor.revoked == [] and world.fake.batches == []


def test_pickups_finish_in_the_window_and_recover_before_a_later_revoke(
    world, monkeypatch
):
    registry = {"credentials": [short_soak(world, "prod-short", env="prod")]}
    events = []

    def perform(ctx, credential, **kwargs):
        events.append(("pickup", kwargs.get("since")))
        if not kwargs:
            world.clock.offset += timedelta(minutes=2)

    monkeypatch.setattr(window.pickup, "perform", perform)
    monkeypatch.setattr(
        window.pickup, "targets", lambda credential: [{"kind": "webhook"}]
    )
    monkeypatch.setattr(window, "unpicked", lambda prod: [])
    revoke = FakeVendor.revoke

    def record(self, old, prior_values):
        assert events[-1][0] == "pickup"
        events.append(("revoke", world.clock()))
        return revoke(self, old, prior_values)

    monkeypatch.setattr(FakeVendor, "revoke", record)
    world.run(registry=registry)
    assert events == [("pickup", None)]
    world.clock.offset = timedelta(days=1)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert outcome.actions == ["revoked", "rotated"]
    assert [event for event, _ in events] == ["pickup", "pickup", "revoke", "pickup"]
    assert events[1][1] == START


def test_invalid_pickup_is_blocked_before_rotation(world, monkeypatch):
    def invalid(credential):
        raise RotationError("pickup requires explicit store sources")

    monkeypatch.setattr(window.pickup, "targets", invalid)
    result = world.run()
    assert labels(result, "blocked") == ORDER
    assert world.fake.batches == []


def staging_pickup_then_prod(world, monkeypatch, pickup_minutes=15, fail=False):
    """A window with a staging credential with a Cloud Run pickup, then a prod credential, both short soaks."""
    registry = {
        "credentials": [
            short_soak(world, "staging-short", env="staging"),
            short_soak(world, "prod-short", env="prod"),
        ]
    }
    events = []

    def perform(ctx, credential, **kwargs):
        if credential.id != "staging-short":
            return
        events.append(("pickup", credential.id, world.clock()))
        world.clock.offset += timedelta(minutes=pickup_minutes)
        if fail:
            raise RotationError("Cloud Run revision not ready")

    monkeypatch.setattr(window.pickup, "perform", perform)
    monkeypatch.setattr(
        window.pickup,
        "targets",
        lambda credential: [
            {
                "kind": "cloud-run-revision",
                "project": "test-project",
                "region": "us-central1",
                "service": "staging-service",
            }
        ]
        if credential.id == "staging-short"
        else [],
    )
    revoke = FakeVendor.revoke

    def record(self, old, prior_values):
        events.append(("revoke", self.credential.id, world.clock()))
        return revoke(self, old, prior_values)

    monkeypatch.setattr(FakeVendor, "revoke", record)
    return registry, events


def test_a_staging_pickup_runs_in_its_own_lane_and_nothing_waits_for_a_soak(
    world, monkeypatch
):
    registry, events = staging_pickup_then_prod(world, monkeypatch)
    result = world.run(registry=registry)
    staging, prod = result["outcomes"]
    assert staging.actions == ["rotated"]
    assert prod.actions == ["rotated"]
    assert [(kind, cid) for kind, cid, _ in events] == [("pickup", "staging-short")]
    assert result["deploys"] == ["ran pickups for staging-short"]
    assert result["stopped"] is None and world.switch["set"] == 0
    assert state.pending_propagation("staging-short")


def test_a_staging_pickup_failure_is_a_note_and_the_next_window_retries_it_last(
    world, monkeypatch
):
    registry, events = staging_pickup_then_prod(world, monkeypatch, fail=True)
    result = world.run(registry=registry)
    assert result["stopped"] is None and world.switch["set"] == 0
    assert result["notes"] == [
        "staging-short: non-prod pickups left for the next window: "
        "RotationError: Cloud Run revision not ready"
    ]
    assert FakeVendor.revoked == []
    world.clock.offset = timedelta(days=1)
    events.clear()
    world.run(registry=registry)
    # The fake's consumers carry no pickup gate; what matters is that recovery ran no pickup inline.
    ran = [(kind, cid) for kind, cid, _ in events]
    assert sorted(ran) == [
        ("pickup", "staging-short"),
        ("revoke", "prod-short"),
        ("revoke", "staging-short"),
    ]
    assert ran.index(("revoke", "staging-short")) < ran.index(
        ("pickup", "staging-short")
    )


@pytest.mark.parametrize("paused", [False, True])
def test_a_staging_failure_after_its_write_never_stops_prod_unless_paused(
    world, monkeypatch, paused
):
    registry, _ = staging_pickup_then_prod(world, monkeypatch)
    FakeVendor.fail_cleanup.add("staging-short")
    if paused:
        registry = {"credentials": registry["credentials"][:1]}
        cleanup = FakeVendor.cleanup

        def operator_pauses(self, minted):
            world.switch["paused_after"] = world.switch["reads"]
            return cleanup(self, minted)

        monkeypatch.setattr(FakeVendor, "cleanup", operator_pauses)
    result = world.run(registry=registry)
    staging = result["outcomes"][0]
    assert "failed after the write" in staging.reason
    if paused:
        assert labels(result) == ["staging-short"]
        assert result["stopped"].startswith("staging-short: failed after the write")
        return
    assert (staging.status, staging.stop) == ("error", False)
    assert result["outcomes"][1].actions == ["rotated"]
    assert result["stopped"] is None and world.switch["set"] == 0
    assert result["notes"][0].startswith("non-prod stop, the window went on: ")


@pytest.mark.real_cutover
def test_a_staging_revoke_reads_its_deferred_pickup_at_the_end_of_the_window(
    world, monkeypatch
):
    item = short_soak(world, "staging-short", env="staging")
    target = {
        "kind": "webhook",
        "sources": item["locations"],
        "token": "staging:/vendors/webhook:WEBHOOK_API_KEY",
        "audience": "staging:/vendors/webhook:WEBHOOK_AUDIENCE",
        "url": "https://api.example.com/hook",
    }
    item.update(
        consumers=[{"kind": "plain", "name": "worker", "pickup": "redeploy", "pickups": [target]}]
    )
    registry = {"credentials": [item]}
    receipts = []
    landed = {"ok": False}

    def perform(ctx, credential, **kwargs):
        if not landed["ok"]:
            raise RotationError("worker deploy failed")
        receipts.append(world.clock())

    monkeypatch.setattr(window.pickup, "perform", perform)
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (
            cutover.Cutover.CUT_OVER if receipts else cutover.Cutover.PENDING,
            "test pickup receipt",
        ),
    )
    first = world.run(registry=registry)
    assert first["outcomes"][0].actions == ["rotated"]
    assert first["stopped"] is None and world.clock() == START
    world.clock.offset = timedelta(days=1)
    landed["ok"] = True
    [outcome] = world.run(registry=registry)["outcomes"]
    # Refused at the lane's start; the deferred pickup lands at its end and the re-read revokes.
    assert outcome.actions == ["revoked"]
    assert FakeVendor.revoked == ["staging-short"]
    assert receipts == [START + timedelta(days=1)]


@pytest.mark.parametrize("when", ["before", "during", "unreadable"])
def test_a_kill_switch_in_the_nonprod_phase_stops_the_window(world, monkeypatch, when):
    registry, events = staging_pickup_then_prod(world, monkeypatch)
    second = short_soak(world, "staging-second", env="staging")
    registry["credentials"].insert(1, second)
    monkeypatch.setattr(
        window.pickup,
        "targets",
        lambda credential: [{"kind": "cloud-run-revision"}]
        if credential.id.startswith("staging")
        else [],
    )

    def pickup_then_pause(ctx, credential, **kwargs):
        if not credential.id.startswith("staging"):
            return
        events.append(("pickup", credential.id, world.clock()))
        if when == "during":
            world.switch["paused_after"] = world.switch["reads"]

    monkeypatch.setattr(window.pickup, "perform", pickup_then_pause)
    monkeypatch.setattr(
        window.pickup,
        "perform_groups",
        lambda ctx, groups, **kw: [
            pickup_then_pause(ctx, c) for group in groups for c in group
        ],
    )
    monkeypatch.setattr(
        window.pickup, "batches", lambda credentials: [[c] for c in credentials]
    )
    send = world.fake.write

    def write_then_pause(request):
        send(request)
        if request.path != "/vendors/prod-short":
            return
        if when == "before":
            world.switch["paused_after"] = world.switch["reads"]
        elif when == "unreadable":
            world.switch["error"] = "SSM throttled"

    monkeypatch.setattr(world.fake, "write", write_then_pause)
    result = world.run(registry=registry)
    pickups = [cid for kind, cid, _ in events if kind == "pickup"]
    # The two staging units were written together, so their pickups are one group: the switch is read after it.
    during = ["staging-second", "staging-short"]
    assert pickups == (during if when == "during" else [])
    assert state.pending_propagation("prod-short")
    assert result["stopped"]
    assert ("SSM throttled" if when == "unreadable" else "kill switch") in result[
        "stopped"
    ]
    assert world.switch["set"] == 0 and not result["paused"]
    assert window_exit_status(monkeypatch, world, registry, result) == 1


@pytest.mark.parametrize("failure", ["delete-access-key", "update-access-key", "used"])
def test_daily_aws_never_mints_if_retirement_fails(world, monkeypatch, failure):
    fake, registry = daily_aws(world, monkeypatch)
    registry["credentials"][0].update(
        soak="10m", delete_after="4h"
    )
    world.switch["paused_after"] = 2
    world.run(registry=registry)
    world.switch["paused_after"] = None
    world.clock.offset += timedelta(days=1)
    if failure == "used":
        fake.keys[aws_test.OLD_ID]["used"] = world.clock().isoformat()
    else:
        fake.fail.add(failure)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert "rotated" not in outcome.actions
    assert len(fake.commands("create-access-key")) == 1


@pytest.mark.parametrize("failure", ["usage", "kill-switch", "health"])
def test_short_aws_soak_rechecks_before_delete_and_mint(world, monkeypatch, failure):
    fake, registry = daily_aws(world, monkeypatch)
    registry["credentials"][0].update(
        soak="10m", delete_after="4h"
    )
    world.switch["paused_after"] = 2
    world.run(registry=registry)
    world.switch["paused_after"] = None
    world.clock.offset += timedelta(days=1)
    if failure == "health":
        prod_folder = next(f for f in aws_test.FOLDERS if f.startswith("prod:"))
        world.fake.sync_list = [
            prod_sync(prod_folder.split(":", 1)[1], auto_redeploy=True)
        ]
        fail_health_after_deactivation(fake, monkeypatch)
    else:
        sleep = window.time.sleep

        def interrupted(seconds):
            sleep(seconds)
            if failure == "usage":
                fake.keys[aws_test.OLD_ID]["used"] = world.clock().isoformat()
            else:
                world.switch["paused_after"] = world.switch["reads"]

        monkeypatch.setattr(window.time, "sleep", interrupted)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert "revoked" not in outcome.actions
    assert "rotated" not in outcome.actions
    assert fake.commands("delete-access-key") == []
    assert len(fake.commands("create-access-key")) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_aws_delayed_pre_disable_usage_deletes_once_inactive_past_the_lag(
    world, monkeypatch, legacy
):
    fake, registry = daily_aws(world, monkeypatch)
    registry["credentials"][0].update(
        soak="10m", delete_after="4h"
    )
    world.switch["paused_after"] = 2
    world.run(registry=registry)
    world.switch["paused_after"] = None
    world.clock.offset += timedelta(days=1)
    [disabled] = world.run(registry=registry)["outcomes"]
    assert disabled.actions == ["deactivated"]
    record = next(
        r for r in state.read_all() if r.get("action") == "aws-key-deactivated"
    )
    assert record["usage_since"] == (world.clock() - timedelta(minutes=10)).isoformat()
    if legacy:
        read = state.read_all
        monkeypatch.setattr(
            state,
            "read_all",
            lambda: [
                {k: v for k, v in r.items() if k != "usage_since"} for r in read()
            ],
        )
    fake.keys[aws_test.OLD_ID]["used"] = (
        world.clock() - timedelta(minutes=1)
    ).isoformat()
    world.clock.offset += timedelta(days=1)
    [retry] = world.run(registry=registry)["outcomes"]
    assert (retry.status, retry.actions) == (
        "done",
        ["revoked", "rotated"],
    ), retry.reason
    assert len(fake.commands("delete-access-key")) == 1
    assert len(fake.commands("create-access-key")) == 2


@pytest.mark.parametrize("failed", [False, True])
def test_window_runs_provider_health_after_prod_cutover(world, monkeypatch, failed):
    calls = []

    def health(provider):
        assert world.fake.batches
        calls.append(provider.credential.id)
        if failed:
            raise RotationError("SQL probe failed")
        return ["SQL probe ok"]

    monkeypatch.setattr(FakeVendor, "health", health)
    result = world.run()
    assert calls
    assert all(cid.startswith("prod-") for cid in calls)
    if failed:
        assert any("SQL probe failed" in f for f in result["health_failures"])
        assert world.switch["set"] == 1
    else:
        assert result["health_failures"] == []
        assert "SQL probe ok" in result["health_ok"]


def daily_dual(world, monkeypatch, keep=2, auto=False):
    key = Location.parse("prod:/api:SESSION_KEY")
    previous = Location.parse("prod:/api:SESSION_KEY_PREVIOUS")
    world.fake.put(key, "original")
    world.fake.put(previous, "")
    credential = entry(
        "api/session",
        "R1",
        [str(key), str(previous)],
        vendor="internal",
        cadence="1d",
        soak="10m",
        consumers=[{"kind": "store-scope", "scope": "prod:/api", "pickup": "sync-redeploy"}],
        provider={"module": "dual_key", "sync_wait_s": 0},
        **({"keep_previous": keep} if keep else {}),
    )
    world.fake.sync_list = [prod_sync("/api", auto_redeploy=auto)]
    world.signals.render[SERVICE] = Deploy("live", START - timedelta(days=1))
    pickup = {"sync": True, "deploy": True, "accepted": []}
    send = world.fake.write

    def write(request):
        send(request)
        world.clock.offset += timedelta(seconds=1)
        world.fake.sync_list[0]["last_synced_at"] = world.clock().isoformat()
        world.fake.sync_list[0]["status"] = "succeeded" if pickup["sync"] else "failed"
        if auto:
            deploy(SERVICE)

    def deploy(service_id):
        world.clock.offset += timedelta(seconds=1)
        world.signals.render[service_id] = Deploy(
            "live" if pickup["deploy"] else "build_failed", world.clock()
        )
        world.signals.render_deploy_statuses[service_id] = world.signals.render[
            service_id
        ].status
        pickup["accepted"].append(
            (
                world.fake.get_secret(key).value.reveal(),
                world.fake.get_secret(previous).value.reveal().split(","),
            )
        )
        world.signals.triggered.append(service_id)
        return f"dep-{len(world.signals.triggered)}"

    monkeypatch.setattr(world.fake, "write", write)
    monkeypatch.setattr(world.signals, "render_trigger_deploy", deploy)
    monkeypatch.setattr(
        window.time,
        "sleep",
        lambda seconds: setattr(
            world.clock, "offset", world.clock.offset + timedelta(seconds=seconds)
        ),
    )
    return {"credentials": [credential]}, key, previous, pickup


@pytest.mark.real_cutover
@pytest.mark.parametrize("auto", [False, True])
def test_daily_dual_stage_pickup_swap_in_one_window(world, monkeypatch, auto):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, auto=auto)
    result = world.run(registry=registry)
    assert result["health_failures"] == []
    assert result["outcomes"][0].actions == ["stage", "swap"]
    assert result["stopped"] is None
    (signer_before, stage_accepted), (signer_after, swap_accepted) = pickup["accepted"]
    assert signer_before == "original"
    assert stage_accepted == [signer_after]
    assert swap_accepted == [signer_before]
    assert len(world.signals.triggered) == 2
    assert len(world.health["urls"]) >= 2
    assert world.run(registry=registry)["outcomes"][0].status == "not-due"


@pytest.mark.real_cutover
def test_dual_pickups_stop_at_the_deadline_and_the_next_window_resumes(
    world, monkeypatch
):
    registry, key, previous, _ = daily_dual(world, monkeypatch)
    bindings = {
        str(key): "SESSION_KEY=SS",
        str(previous): "SESSION_KEY_PREVIOUS=SSP",
    }
    targets = [
        {
            "kind": "cloud-run-revision",
            "sources": list(bindings),
            "project": "p",
            "region": region,
            "service": "svc",
            "bindings": bindings,
        }
        for region in ("us-central1", "asia-east1")
    ]
    registry["credentials"][0]["consumers"].insert(
        0, {"kind": "plain", "name": "fleet", "pickup": "redeploy", "pickups": targets}
    )
    monkeypatch.setattr(window.pickup, "available_memory_mb", lambda: 0)
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (
            cutover.Cutover.CUT_OVER
            if window.pickup._receipt(target, since, world.fake)
            else cutover.Cutover.PENDING,
            "test receipt",
        ),
    )
    deployed, slow = [], [True]

    def deploy(target, values, guard):
        deployed.append(target["region"])
        if slow[0]:
            world.clock.offset += (
                window.window_budget()
                - window.window_stop_margin()
                - window.pickup.STOP_MARGIN
            )
        return {"revision": target["region"], "old_revisions": []}

    monkeypatch.setattr(cloud_run_pickup, "_cloud_run", deploy)
    result = world.run(registry=registry)
    assert result["at_deadline"] and not result["paused"]
    assert any(
        "window budget exhausted during pickups" in f for f in result["health_failures"]
    )
    assert result["outcomes"][0].actions == ["stage"]
    assert deployed == ["us-central1"]
    stage = window.dual_key.last_step(key)
    assert stage["action"] == "dual-key-stage" and not window.dual_key.pickup_complete(
        stage
    )
    batches = len(world.fake.batches)

    slow[0] = False
    world.clock.offset += timedelta(days=1)
    world.fake.sync_list[0]["last_synced_at"] = world.clock().isoformat()
    resumed = world.run(registry=registry)
    assert resumed["stopped"] is None, resumed["stopped"]
    # The stage's missing pickup only, then the swap's two.
    assert deployed == ["us-central1", "asia-east1", "us-central1", "asia-east1"]
    assert window.dual_key.pickup_complete(stage)
    assert [r["action"] for r in state.dual_key_steps(str(key))] == [
        "dual-key-stage",
        "dual-key-swap",
    ]
    assert resumed["outcomes"][0].actions == ["swap"]
    assert len(world.fake.batches) == batches + 1


def plain_with_slow_pickup(world, monkeypatch):
    """A daily prod vendor key whose pickup polls its guard for an hour after dispatch, as `_modal` does."""
    location = "prod:/vendors/prod-r0:KEY"
    target = {
        "kind": "cloud-run-revision",
        "sources": [location],
        "project": "p",
        "region": "us-central1",
        "service": "svc",
        "bindings": {location: "KEY=SM_KEY"},
    }
    registry = {
        "credentials": [
            entry(
                "prod-r0",
                "R0",
                [location],
                cadence="1d",
                soak="10m",
                consumers=[{"kind": "plain", "name": "fleet", "pickup": "redeploy", "pickups": [target]}],
            )
        ]
    }
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (
            cutover.Cutover.CUT_OVER
            if window.pickup._receipt(target, since, world.fake)
            else cutover.Cutover.PENDING,
            "test receipt",
        ),
    )
    deployed, slow = [], [True]

    def deploy(target, values, guard):
        deployed.append(world.clock())
        if slow[0]:
            for _ in range(360):
                try:
                    guard()
                except window.BudgetStop as stop:
                    stop.running = True
                    raise
                world.clock.offset += timedelta(seconds=10)
        return {"revision": "svc-rot", "old_revisions": []}

    monkeypatch.setattr(cloud_run_pickup, "_cloud_run", deploy)
    mint = FakeVendor.mint
    monkeypatch.setattr(FakeVendor, "slow_mint", timedelta(0), raising=False)

    def timed_mint(self, old):
        world.clock.offset += self.slow_mint
        return mint(self, old)

    monkeypatch.setattr(FakeVendor, "mint", timed_mint)
    return registry, deployed, slow


@pytest.mark.real_cutover
def test_a_plain_units_pickup_stops_at_the_window_stop_and_the_next_window_resumes(
    world, monkeypatch
):
    registry, deployed, slow = plain_with_slow_pickup(world, monkeypatch)
    monkeypatch.setattr(window, "window_budget", lambda: timedelta(minutes=40))
    stop_at = window.window_budget() - window.window_stop_margin()

    result = world.run(registry=registry)
    assert not result["paused"] and result["at_deadline"] and world.switch["set"] == 0
    assert (
        "stopped at the window deadline (redeploy still running)" in result["stopped"]
    )
    assert "redeploy still running" in window.summary(result)
    assert any(
        "window budget exhausted during pickups" in f for f in result["health_failures"]
    )
    assert window.alert(result) is None
    assert world.clock() <= START + stop_at
    assert result["outcomes"][0].actions == ["rotated"]
    assert state.pending_propagation("prod-r0") and not journal("prod-r0", "pickup")
    assert FakeVendor.revoked == []
    timed_out = result

    day = START + timedelta(days=1)
    world.clock.offset = timedelta(days=1)
    result = world.run(registry=registry)
    assert not result["paused"] and result["at_deadline"]
    assert "stopped at the window deadline" in result["stopped"]
    assert world.clock() <= day + stop_at
    assert FakeVendor.revoked == [] and len(deployed) == 2

    slow[0] = False
    world.clock.offset = timedelta(days=2)
    result = world.run(registry=registry)
    assert result["stopped"] is None, result["stopped"]
    assert result["outcomes"][0].actions[:2] == ["revoked", "rotated"]
    assert FakeVendor.revoked[0] == "prod-r0"
    assert len(deployed) == 4
    assert window_exit_status(monkeypatch, world, registry, timed_out) == 0


def test_a_plain_unit_too_close_to_the_window_stop_is_left_for_the_next_window(
    world, monkeypatch
):
    registry = {
        "credentials": [
            entry("prod-r3", "R3", ["prod:/vendors/prod-r3:KEY"], cadence="1d"),
            entry(
                "prod-r1",
                "R1",
                ["prod:/vendors/prod-r1:KEY"],
                last_rotated=START.date(),
            ),
            entry("prod-r0", "R0", ["prod:/vendors/prod-r0:KEY"], cadence="1d"),
        ]
    }
    monkeypatch.setattr(window, "window_budget", lambda: timedelta(minutes=40))
    # One mint at a time, so prod-r0's deadline check runs after prod-r3's mint has used the time up.
    monkeypatch.setattr(window, "retire_workers", lambda: 1)
    mint = FakeVendor.mint

    def slow_mint(self, old):
        if self.credential.id == "prod-r3":
            world.clock.offset += timedelta(minutes=25)
        return mint(self, old)

    monkeypatch.setattr(FakeVendor, "mint", slow_mint)
    result = world.run(registry=registry)
    first, idle, second = result["outcomes"]
    assert first.actions == ["rotated"]
    assert idle.status == "not-due"
    assert second.status == "stopped" and second.actions == []
    assert second.reason.startswith("stopped at the window deadline")
    assert not result["paused"] and world.switch["set"] == 0
    assert result["at_deadline"] and "prod-r0" in result["stopped"]
    assert "stopped at the window deadline" in window.summary(result)
    timed_out = result
    assert not state.pending_propagation("prod-r0")
    assert world.clock() < START + window.window_budget() - window.window_stop_margin()

    world.clock.offset = timedelta(days=1)
    monkeypatch.setattr(FakeVendor, "mint", mint)
    result = world.run(registry=registry)
    assert result["stopped"] is None
    assert result["outcomes"][2].actions == ["rotated"]
    assert window_exit_status(monkeypatch, world, registry, timed_out) == 0


@pytest.mark.real_cutover
def test_a_pickup_refused_at_the_deadline_before_it_starts_stops_without_pausing(
    world, monkeypatch
):
    registry, deployed, slow = plain_with_slow_pickup(world, monkeypatch)
    slow[0] = False
    monkeypatch.setattr(window, "window_budget", lambda: timedelta(minutes=40))
    monkeypatch.setattr(FakeVendor, "slow_mint", timedelta(minutes=26))
    result = world.run(registry=registry)
    assert deployed == []
    assert not result["paused"] and world.switch["set"] == 0
    assert result["at_deadline"]
    assert "stopped at the window deadline" in result["stopped"]
    assert state.pending_propagation("prod-r0") and FakeVendor.revoked == []

    monkeypatch.setattr(FakeVendor, "slow_mint", timedelta(0))
    world.clock.offset = timedelta(days=1)
    result = world.run(registry=registry)
    assert result["stopped"] is None, result["stopped"]
    assert result["outcomes"][0].actions[:2] == ["revoked", "rotated"]
    assert len(deployed) == 2


def test_a_not_due_unit_with_an_unsoaked_propagation_passes_the_stop(
    world, monkeypatch
):
    registry = {
        "credentials": [
            short_soak(world, "prod-r3", env="prod"),
            entry("prod-r2", "R2", ["prod:/vendors/prod-r2:KEY"], cadence="1d"),
            entry("prod-r1", "R1", ["prod:/vendors/prod-r1:KEY"]),
        ]
    }
    for cid in ("prod-r2", "prod-r1"):
        world.fake.put(Location.parse(f"prod:/vendors/{cid}:KEY"), "initial-value")
    assert world.run(registry=registry)["stopped"] is None
    assert state.pending_propagation("prod-r1") and state.pending_propagation("prod-r2")

    monkeypatch.setattr(window, "window_budget", lambda: timedelta(minutes=40))
    mint = FakeVendor.mint

    def slow_mint(self, old):
        if self.credential.id == "prod-r3":
            world.clock.offset += timedelta(minutes=25)
        return mint(self, old)

    monkeypatch.setattr(FakeVendor, "mint", slow_mint)
    world.clock.offset = timedelta(days=2)
    result = world.run(registry=registry)
    assert result["stopped"] is None and not result["paused"]
    for cid in ("prod-r2", "prod-r1"):
        late = next(o for o in result["outcomes"] if o.label == cid)
        assert late.status == "blocked" and not late.stop


@pytest.mark.real_cutover
@pytest.mark.parametrize("failure", ["sync", "deploy", "health", "unknown"])
def test_daily_dual_failed_pickup_never_swaps(world, monkeypatch, failure):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    if failure in pickup:
        pickup[failure] = False
    elif failure == "health":
        world.health["status"] = 503
    else:
        registry["credentials"][0]["consumers"].append(
            {"kind": "store-scope", "scope": "prod:/backend", "pickup": "redeploy"}
        )
    result = world.run(registry=registry)
    assert result["outcomes"][0].actions == ["stage"]
    # Prod still unhealthy once the stage, which has nothing to roll back, failed is the one failure that pauses.
    assert result["paused"] == bool(result["stopped"]) == (failure == "health")
    assert world.fake.get_secret(key).value.reveal() == "original"
    assert world.fake.get_secret(previous).value.reveal()
    assert [r["action"] for r in state.dual_key_steps(str(key))] == ["dual-key-stage"]


@pytest.mark.real_cutover
@pytest.mark.parametrize("pickup_kind", ["restart", "next-run"])
@pytest.mark.parametrize("receives_staged", [True, False])
def test_daily_dual_signal_less_reader_of_the_staged_value_waits_out_the_soak_then_swaps(
    world, monkeypatch, pickup_kind, receives_staged
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    registry["credentials"][0]["consumers"].append(
        {"kind": "store-scope", "scope": "prod:/backend/jobs", "pickup": pickup_kind}
    )
    world.fake.put(Location.parse("prod:/backend/jobs:OWN"), "unrelated")
    if receives_staged:
        world.fake.put(Location.parse("prod:/backend/jobs:SESSION_KEY_PREVIOUS"), "${prod.api.SESSION_KEY_PREVIOUS}")
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    result = window.run(world.ctx, from_document(registry), True, {**CONFIG, "deploy_timeout_s": 1200})
    assert result["health_failures"] == []
    assert result["outcomes"][0].actions == ["stage", "swap"]
    assert result["stopped"] is None
    stage, swap = state.dual_key_steps(str(key))
    assert stage["action"] == "dual-key-stage" and swap["action"] == "dual-key-swap"
    waited = datetime.fromisoformat(swap["ts"]) - datetime.fromisoformat(stage["ts"])
    assert (waited >= timedelta(minutes=10)) is receives_staged, waited


@pytest.mark.real_cutover
@pytest.mark.parametrize("after", ["stage", "swap"])
def test_daily_dual_kill_switch_between_steps(world, monkeypatch, after):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)

    def paused():
        return any(
            r["action"] == f"dual-key-{after}" for r in state.dual_key_steps(str(key))
        )

    monkeypatch.setattr(window, "read_kill_switch", paused)
    result = world.run(registry=registry)
    expected = ["stage"] if after == "stage" else ["stage", "swap"]
    assert result["outcomes"][0].actions == expected
    assert (
        any("kill switch" in line for line in result["deploys"])
        or "kill switch" in result["stopped"]
    )
    assert world.fake.get_secret(previous).value.reveal()


@pytest.mark.real_cutover
@pytest.mark.parametrize("keep,retire", [(None, "clear"), (2, "trim")])
def test_daily_dual_dry_run_plans_every_step_without_writing(
    world, monkeypatch, keep, retire
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=keep)
    result = world.run(execute=False, registry=registry)
    assert result["outcomes"][0].actions == [
        "would stage",
        "would swap",
        f"would {retire}",
    ]
    assert "gates" in result["outcomes"][0].reason
    assert world.fake.batches == [] and state.dual_key_steps(str(key)) == []
    assert world.signals.triggered == []


@pytest.mark.real_cutover
def test_daily_dual_resumes_failed_stage_pickup_before_swapping(world, monkeypatch):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    pickup["sync"] = False
    world.run(registry=registry)
    staged = world.fake.get_secret(previous).value.reveal()
    pickup["sync"] = True
    world.clock.offset += timedelta(minutes=5)
    world.fake.sync_list[0]["status"] = "succeeded"
    world.fake.sync_list[0]["last_synced_at"] = world.clock().isoformat()
    result = world.run(registry=registry)
    assert result["outcomes"][0].actions == ["swap"]
    assert world.fake.get_secret(key).value.reveal() == staged
    assert result["stopped"] is None


@pytest.mark.real_cutover
def test_daily_dual_unreadable_switch_between_unit_and_first_write_stops(
    world, monkeypatch
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    reads = 0

    def switch():
        nonlocal reads
        reads += 1
        if reads == 2:
            raise RotationError("kill switch unreadable")
        return False

    monkeypatch.setattr(window, "read_kill_switch", switch)
    result = world.run(registry=registry)
    assert "kill switch unreadable" in result["stopped"]
    assert world.fake.batches == []


def not_cut_over(monkeypatch, statuses, reads_affected):
    """Every cutover read whose 1-based number `reads_affected` accepts reads one verifier per status."""
    evaluate = cutover.evaluate
    reads = []

    def read(*args, **kwargs):
        reads.append(args)
        if reads_affected(len(reads)):
            return [
                cutover.ConsumerStatus(
                    f"verifier {index}",
                    "redeploy",
                    status,
                    ["Modal app-b has a container of unknown age"],
                )
                for index, status in enumerate(statuses)
            ]
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(cutover, "evaluate", read)
    return reads


def assert_waiting_on(result, key, command):
    outcome = result["outcomes"][0]
    assert outcome.label == str(key)
    assert outcome.status == "waiting" and not outcome.stop
    assert outcome.reason.startswith(f"{command} waits for pickup")
    assert result["stopped"] is None and not result["paused"]
    # The CLI's exit status: neither a stop nor an error outcome.
    assert not any(o.status == "error" for o in result["outcomes"])


@pytest.mark.real_cutover
@pytest.mark.parametrize(
    "statuses",
    [
        [cutover.Cutover.PENDING],
        [cutover.Cutover.UNKNOWN],
    ],
)
def test_daily_dual_rechecks_pickup_at_swap(world, monkeypatch, statuses):
    """The swap gate can see a just-started Modal container as PENDING after the stage pickups passed.
    Nothing is written for the swap and both values stay valid, so only an unreadable (UNKNOWN) consumer stops; a
    PENDING read is checked again later in the same window, which then swaps."""
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    registry["credentials"].append(
        next(e for e in REGISTRY["credentials"] if e["id"] == "prod-r0")
    )
    not_cut_over(monkeypatch, statuses, lambda read: read == 2)
    started = world.clock()
    result = world.run(registry=registry)
    staged = next(
        step["staged"]
        for step in state.dual_key_steps(str(key))
        if step["action"] == "dual-key-stage"
    )
    if cutover.Cutover.UNKNOWN in statuses:
        assert result["outcomes"][0].actions == ["stage"]
        assert world.fake.get_secret(key).value.reveal() == "original"
        assert not result["paused"] and not result["stopped"]
        assert world.switch["set"] == 0
        return
    assert world.switch["set"] == 0 and result["stopped"] is None
    assert result["outcomes"][0].actions == ["stage", "swap"]
    assert world.fake.get_secret(key).value.fp == staged
    swapped = datetime.fromisoformat(
        next(
            step["ts"]
            for step in state.dual_key_steps(str(key))
            if step["action"] == "dual-key-swap"
        )
    )
    assert swapped - started >= window.PICKUP_RECHECK
    assert labels(result) == [str(key), "prod-r0"]
    assert result["outcomes"][1].status == "done"


@pytest.mark.real_cutover
@pytest.mark.parametrize("status", [cutover.Cutover.PENDING, cutover.Cutover.UNKNOWN])
def test_a_pending_pickup_check_before_the_next_windows_swap_waits(
    world, monkeypatch, status
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    not_cut_over(monkeypatch, [cutover.Cutover.PENDING], lambda read: read >= 2)
    assert_waiting_on(world.run(registry=registry), key, "swap")
    world.clock.offset += timedelta(hours=1)
    # The next window's check before the swap still reads the status.
    not_cut_over(monkeypatch, [status], lambda read: True)
    result = world.run(registry=registry)
    if status is cutover.Cutover.UNKNOWN:
        assert "before swap" in result["outcomes"][0].reason
        assert not result["paused"] and world.switch["set"] == 0
        return
    assert_waiting_on(result, key, "swap")
    assert result["outcomes"][0].actions == []
    assert "verifier 0: PENDING" in result["outcomes"][0].reason
    assert result["health_failures"] == []
    assert world.switch["set"] == 0
    assert [r["action"] for r in state.dual_key_steps(str(key))] == ["dual-key-stage"]
    assert world.fake.get_secret(key).value.reveal() == "original"


@pytest.mark.real_cutover
def test_a_step_pending_past_the_wait_limit_stops(world, monkeypatch):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    not_cut_over(monkeypatch, [cutover.Cutover.PENDING], lambda read: read >= 2)
    assert_waiting_on(world.run(registry=registry), key, "swap")
    world.clock.offset += timedelta(days=1)
    assert_waiting_on(world.run(registry=registry), key, "swap")
    world.clock.offset += timedelta(days=1, minutes=5)
    result = world.run(registry=registry)
    assert result["outcomes"][0].status == "stopped"
    assert "still waits for pickup" in result["outcomes"][0].reason
    assert not result["paused"] and world.switch["set"] == 0
    assert world.fake.get_secret(key).value.reveal() == "original"


@pytest.mark.real_cutover
@pytest.mark.parametrize("status", [cutover.Cutover.PENDING, cutover.Cutover.UNKNOWN])
def test_a_consumer_still_pending_after_a_prod_stage_leaves_the_unit_waiting(
    world, monkeypatch, status
):
    """A Modal container older than the stage's rollover reads PENDING: the unit is requeued and left waiting, never
    stopped, and the next window swaps once it is gone. A failed read (UNKNOWN) still stops the unit."""
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    evaluate = cutover.evaluate
    reads = not_cut_over(monkeypatch, [status], lambda read: True)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    result = window.run(world.ctx, from_document(registry), True, {**CONFIG, "deploy_timeout_s": 1200})
    outcome = result["outcomes"][0]
    assert outcome.actions[0] == "stage"
    assert not result["paused"] and not result["stopped"]
    assert world.switch["set"] == 0
    assert world.fake.get_secret(key).value.reveal() == "original"
    if status is cutover.Cutover.UNKNOWN:
        assert outcome.actions == ["stage"]
        assert outcome.status == "stopped" and "PickupFailed" in outcome.reason
        return
    assert outcome.status == "waiting" and not outcome.stop, outcome.reason
    assert outcome.reason.startswith("dual-key-stage pickup check left for a later pass")
    rechecks = outcome.actions[1:]
    assert rechecks and set(rechecks) == {"dual-key-stage pickup"}
    assert len(reads) == 1 + len(rechecks)
    monkeypatch.setattr(cutover, "evaluate", evaluate)
    world.clock.offset += timedelta(hours=12)
    result = world.run(registry=registry)
    assert result["outcomes"][0].actions == ["swap"], result["outcomes"][0].reason
    assert world.fake.get_secret(key).value.reveal() != "original"


@pytest.mark.real_cutover
@pytest.mark.parametrize("phase", ["before-stage", "pickup"])
def test_dual_shared_deadline_stops_before_another_transition(
    world, monkeypatch, phase
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)
    if phase == "before-stage":
        monkeypatch.setattr(window, "window_budget", window.window_stop_margin)
    elif phase == "pickup":
        deploy = world.signals.render_trigger_deploy

        def slow(service):
            result = deploy(service)
            world.clock.offset += timedelta(hours=4)
            return result

        monkeypatch.setattr(world.signals, "render_trigger_deploy", slow)
    result = world.run(registry=registry)
    assert result["at_deadline"] and not result["paused"]
    assert (
        result["outcomes"][0].actions
        == {
            "before-stage": [],
            "pickup": ["stage"],
        }[phase]
    )
    assert "dual-key-clear" not in [s["action"] for s in state.dual_key_steps(str(key))]


@pytest.mark.parametrize("poll", ["deploy", "sync", "health"])
def test_dual_pickup_poll_shares_window_deadline(world, poll):
    w = window.Window(
        world.ctx,
        {
            **CONFIG,
            "deploy_timeout_s": 1200,
            "sync_timeout_s": 1200,
            "health_timeout_s": 1200,
        },
        True,
    )
    w.stop_at = world.clock() + timedelta(seconds=15)
    world.health["status"] = 503
    with pytest.raises(RotationError, match="window budget exhausted"):
        if poll == "deploy":
            w._wait(lambda: "pending", lambda value: True)
        elif poll == "sync":
            w._synced_since(
                window.OwedDeploy("render", "missing-service", {"missing": START})
            )
        else:
            w._url_ok("https://example.test/health")
    assert world.clock() == START + timedelta(seconds=15)


def test_a_timed_out_sync_status_read_polls_again(world, monkeypatch):
    w = window.Window(world.ctx, {**CONFIG, "sync_timeout_s": 60}, True)
    sync = prod_sync("/vendors/served", auto_redeploy=False)
    reads = iter([httpx.ReadTimeout("The read operation timed out"), [sync]])

    def syncs():
        read = next(reads)
        if isinstance(read, Exception):
            raise read
        return read

    monkeypatch.setattr(world.fake, "syncs", syncs)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    assert w._synced_since(window.OwedDeploy("render", SERVICE, {sync["name"]: START}))


def two_duals_and_a_vendor(world, monkeypatch):
    """Two one-value dual_key entries sorted ahead of a plain vendor entry (prod-r0)."""
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)
    second = Location.parse("prod:/api:PROXY_TOKEN")
    world.fake.put(second, "original-proxy")
    world.fake.put(dual_key_previous(second), "")
    proxy = {
        **registry["credentials"][0],
        "id": "api/proxy",
        "locations": [str(second), str(dual_key_previous(second))],
    }
    registry["credentials"] += [
        proxy,
        next(e for e in REGISTRY["credentials"] if e["id"] == "prod-r0"),
    ]
    shared_write = world.fake.write

    def write(request):
        if request.path == "/api":
            return shared_write(request)
        return FailingInfisical.write(world.fake, request)

    monkeypatch.setattr(world.fake, "write", write)
    return registry, [key, second]


def dual_key_previous(location):
    return window.dual_key.previous_of(location)


def step_at(location, action):
    return next(
        datetime.fromisoformat(s["ts"])
        for s in state.dual_key_steps(str(location))
        if s["action"] == f"dual-key-{action}"
    )


def test_a_held_entry_stays_out_of_the_window_and_reports_why():
    from freshkey import window

    reg = from_document(
        {"credentials": [{"id": "held/one", "cadence": "1d", "hold": "awaiting review"}]}
    )
    units, skipped = window.plan_units(reg)
    assert units == []
    assert [(o.label, o.status, o.reason) for o in skipped] == [
        ("held/one", "held", "awaiting review")
    ]


@pytest.mark.parametrize("hold", [None, " ", False])
def test_invalid_hold_aborts_window_before_any_mutation(world, hold):
    reg = {
        "credentials": [
            REGISTRY["credentials"][0],
            entry(
                "invalid-hold",
                "R3",
                ["dev:/invalid:KEY"],
                cadence="1d",
                hold=hold,
            ),
        ]
    }
    with pytest.raises(RegistryInvalid, match="hold must state why"):
        world.run(registry=reg)
    assert world.fake.batches == []
    assert state.read_all() == []


def daily_pair(world):
    key = "prod:/api:SIGNING_SECRET"
    previous = key + "_PREVIOUS"
    world.fake.put(Location.parse(key), "current-signing-key")
    world.fake.put(Location.parse(previous), "")
    return {
        "credentials": [
            entry(
                "keys/test",
                "R0",
                [key, previous],
                vendor="internal",
                cadence="1d",
                soak="10m",
                provider={
                    "module": "dual_key",
                    "sync_wait_s": 0,
                    "minimum_previous_hours": 24,
                },
            )
        ]
    }


@pytest.mark.real_cutover
def test_daily_dual_key_never_swaps_without_stage_pickup(world):
    registry = daily_pair(world)
    registry["credentials"][0]["consumers"] = [{"kind": "plain", "name": "modal missing", "pickup": "redeploy"}]
    result = world.run(registry=registry)
    assert result["outcomes"][0].status == "stopped"
    assert not result["paused"]
    assert result["outcomes"][0].actions == ["stage"]
    key, previous = registry["credentials"][0]["locations"]
    assert (
        world.fake.get_secret(Location.parse(key)).value.reveal()
        == "current-signing-key"
    )
    assert world.fake.get_secret(Location.parse(previous)).value.reveal()
    assert world.clock.offset <= window.window_budget()


def manual_render_deploys(monkeypatch, key):
    """A deploy-by-hand Render service each dual-key step owes until a deploy delivered it; the step each deploy
    delivered, in order."""
    calls, delivered = [], set()

    def owe(self, credential, rotated, since, *, recover=False, old_stays_valid=False):
        if state.record_id(state.dual_key_steps(key)[-1]) not in delivered:
            self.deploy_due["prod"][SERVICE] = window.OwedDeploy("render", SERVICE)
        return True

    def deploy(self, env, nonprod_writes=False):
        if env == "prod" and self.deploy_due[env]:
            calls.append(state.dual_key_steps(key)[-1]["action"])
            delivered.add(state.record_id(state.dual_key_steps(key)[-1]))
            self.deploy_due[env] = {}
        return [], []

    monkeypatch.setattr(window.Window, "_owe_deploys", owe)
    monkeypatch.setattr(window.Window, "deploy_env", deploy)
    return calls


def test_daily_one_previous_never_stages_three_generations(world):
    registry = daily_pair(world)
    registry["credentials"][0]["keep_previous"] = 1
    key, previous = registry["credentials"][0]["locations"]
    older = "current-signing-key"
    for day in range(3):
        world.clock.offset = timedelta(days=day)
        current = world.fake.get_secret(Location.parse(key)).value.reveal()
        result = world.run(registry=registry)["outcomes"][0]
        assert result.status == "done"
        assert result.actions == ["stage", "swap"]
        held = world.fake.get_secret(Location.parse(previous)).value.reveal()
        assert held == current
        if day:
            assert held != older
        older = current


@pytest.mark.parametrize("pickup", ["picked-up", "pending", "early"])
def test_one_previous_stage_trusts_the_journaled_swap_pickup_and_waits_out_the_lifetime(
    world, monkeypatch, pickup
):
    """A later write can re-sync a deploy-by-hand Render service. The swap's pickup is journaled complete, so the
    stage that replaces PREVIOUS does not re-read it and is not held PENDING; a window that starts before the previous
    lifetime ends stages once it does."""
    registry = daily_pair(world)
    registry["credentials"][0]["keep_previous"] = 1
    key, previous = registry["credentials"][0]["locations"]
    calls = manual_render_deploys(monkeypatch, key)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    calls.clear()
    swapped = datetime.fromisoformat(state.dual_key_steps(key)[-1]["ts"])
    world.clock.offset = (
        timedelta(hours=23) if pickup == "early" else timedelta(days=1, minutes=5)
    )
    swap_reads = []
    if pickup == "pending":
        wait = window.Window._cutover_wait

        def cutover_wait(self, unit, since, poll=True, drain=True):
            if since <= swapped:
                swap_reads.append(since)
                return GateDecision(False, "render PENDING", waiting=True)
            return wait(self, unit, since, poll, drain)

        monkeypatch.setattr(window.Window, "_cutover_wait", cutover_wait)
    result = world.run(registry=registry)
    outcome = result["outcomes"][0]
    assert not result["paused"]
    assert outcome.status == "done" and outcome.actions == [
        "stage",
        "swap",
    ], outcome.reason
    assert calls == ["dual-key-stage", "dual-key-swap"]
    assert swap_reads == []
    staged = next(
        datetime.fromisoformat(step["ts"])
        for step in reversed(state.dual_key_steps(key))
        if step["action"] == "dual-key-stage"
    )
    assert staged - swapped >= timedelta(hours=24)


def test_completed_one_previous_swap_stages_later_in_the_window_without_holding_other_rotations(
    world, monkeypatch
):
    registry = daily_pair(world)
    registry["credentials"][0]["keep_previous"] = 1

    def deploy(*args, **kwargs):
        world.clock.offset += timedelta(minutes=5)
        return []

    monkeypatch.setattr(window.pickup, "perform", deploy)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    key, previous = map(Location.parse, registry["credentials"][0]["locations"])
    pair = {loc: world.fake.get_secret(loc).value.fp for loc in (key, previous)}
    registry["credentials"].append(REGISTRY["credentials"][0])
    world.clock.offset = timedelta(days=1)
    result = world.run(registry=registry)
    signing = next(
        outcome for outcome in result["outcomes"] if outcome.label == str(key)
    )
    assert (signing.status, signing.actions) == (
        "done",
        ["stage", "swap"],
    ), signing.reason
    assert not result["paused"]
    assert world.switch["set"] == 0
    assert any(
        outcome.label != signing.label and outcome.status == "done"
        for outcome in result["outcomes"]
    )
    assert world.fake.get_secret(previous).value.fp == pair[key]


@pytest.mark.parametrize(
    "keep,action,complete,pending",
    [
        (1, "stage", True, True),
        (1, "swap", False, True),
        (1, "swap", True, False),
        (2, "swap", True, True),
        (None, "swap", True, True),
        (2, "trim", True, False),
        (None, "clear", False, True),
    ],
)
def test_dual_key_pickup_config_failure_only_stops_pending_rotation(
    world, monkeypatch, keep, action, complete, pending
):
    registry = daily_pair(world)
    if keep is not None:
        registry["credentials"][0]["keep_previous"] = keep
    key = registry["credentials"][0]["locations"][0]
    step = {
        "ts": START.isoformat(),
        "location": key,
        "action": f"dual-key-{action}",
        "mode": "execute",
        "module": "dual_key",
    }
    step = state.append(step)
    if complete:
        state.append(
            {
                "ts": START.isoformat(),
                "action": "post-dual-key",
                "mode": "execute",
                "step_id": state.record_id(step),
            }
        )

    def invalid_targets(credential):
        raise RotationError("invalid pickup configuration")

    monkeypatch.setattr(window.pickup, "targets", invalid_targets)
    result = world.run(registry=registry)
    assert not result["paused"]
    assert result["outcomes"][0].status == ("stopped" if pending else "blocked")
    assert world.switch["set"] == 0


@pytest.mark.parametrize(
    "enrollment,selected",
    [(None, False), (False, False), ("true", False), (True, True)],
)
def test_pending_family_requires_explicit_boolean_enrollment(enrollment, selected):
    raw = entry(
        "keys-canary",
        "R0",
        ["prod:/api:SIGNING_SECRET", "prod:/api:SIGNING_SECRET_PREVIOUS"],
        cadence="1d",
        window_enrolled=enrollment,
        provider={"module": "dual_key"},
    )
    if enrollment is None:
        raw.pop("window_enrolled")
    units, skipped = window.plan_units(from_document({"credentials": [raw]}))
    assert bool(units) is selected
    assert bool(skipped) is not selected


@pytest.mark.real_cutover
@pytest.mark.parametrize("drift", ["unmapped", "key-added"])
def test_in_runner_mode_a_dual_key_unit_stale_before_its_next_write_is_skipped(
    world, monkeypatch, tmp_path, drift
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    steps = state.dual_key_steps(str(key))
    world.clock.offset += timedelta(days=1)
    import_shared(world, ("prod", "/api"))
    runner_reach_map(
        world,
        tmp_path,
        monkeypatch,
        rendered_map(
            world,
            set() if drift == "unmapped" else {"api/session"},
            world.fake.sync_list,
            registry,
        ),
    )
    world.fake.put(Location.parse("prod:/shared:LATER"), "literal")
    batches = len(world.fake.batches)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert outcome.status == "blocked" and outcome.stale_map, outcome.line()
    assert "reach map stale before write" in outcome.reason
    assert len(world.fake.batches) == batches
    assert state.dual_key_steps(str(key)) == steps
    assert result["stopped"] is None and world.switch["set"] == 0


def test_in_runner_mode_a_revoke_judges_added_keys_against_the_last_write_and_the_rotation_after_it_is_skipped(
    world, tmp_path, monkeypatch
):
    registry = {"credentials": REGISTRY["credentials"][2:3]}
    assert labels(world.run(registry=registry), "done") == ["prod-r3"]
    world.clock.offset += timedelta(days=7)
    import_shared(world, ("prod", "/vendors/prod-r3"))
    runner_reach_map(world, tmp_path, monkeypatch, rendered_map(world, {"prod-r3"}))
    world.fake.put(Location.parse("prod:/shared:LATER"), "literal")
    batches = len(world.fake.batches)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert FakeVendor.revoked == ["prod-r3"]
    assert outcome.status == "blocked" and outcome.actions == ["revoked", "rotate"]
    assert (
        "keys added since the render: prod:/shared:LATER"
        in outcome.reason
    )
    assert len(world.fake.batches) == batches
    assert result["stopped"] is None and world.switch["set"] == 0


def test_in_runner_mode_a_key_added_before_a_pending_write_blocks_its_revoke_without_stopping(
    world, tmp_path, monkeypatch
):
    registry = {"credentials": REGISTRY["credentials"][2:3]}
    import_shared(world, ("prod", "/vendors/prod-r3"))
    data = rendered_map(world, {"prod-r3"})
    world.fake.put(Location.parse("prod:/shared:EARLIER"), "literal")
    assert labels(world.run(registry=registry), "done") == ["prod-r3"]
    world.clock.offset += timedelta(days=7)
    runner_reach_map(world, tmp_path, monkeypatch, data)
    result = world.run(registry=registry)
    assert result["stopped"] is None, result["stopped"]
    [outcome] = result["outcomes"]
    assert FakeVendor.revoked == []
    assert outcome.line() == (
        "blocked prod-r3: revoke (reach map stale before write (keys added before the last write: "
        "prod:/shared:EARLIER); re-render)"
    )
    assert result["stopped"] is None and world.switch["set"] == 0


@pytest.mark.real_cutover

@pytest.mark.real_cutover
def test_a_recovery_deploys_once_more_after_an_image_pull_failure(world, monkeypatch):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, auto=True)
    pickup["deploy"] = False
    assert world.run(registry=registry)["outcomes"][0].status == "stopped"
    assert [step["action"] for step in state.dual_key_steps(str(key))] == ["dual-key-stage"]
    failed = world.signals.render[SERVICE]
    world.signals.render[SERVICE] = Deploy(failed.status, failed.created_at, "api", "dep-pull")
    world.signals.render_pull_failures.add("dep-pull")
    pickup["deploy"] = True
    world.switch["set"] = 0
    triggered = len(world.signals.triggered)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert world.signals.triggered[triggered:] == [SERVICE, SERVICE]
    assert outcome.status == "done" and outcome.actions == ["swap"]
    assert result["health_failures"] == [] and world.switch["set"] == 0


@pytest.mark.parametrize(
    "failing_from,overlap,pauses",
    [("stage", None, False), ("swap", None, False), ("swap", "partial", True)],
)
def test_a_failed_dual_key_pickup_recovery_stops_its_unit_and_only_an_overlap_swap_pauses(
    world, monkeypatch, failing_from, overlap, pauses
):
    """Both values verify everywhere while the unit waits, so a later window's failed recovery writes nothing more and
    leaves the other units rotating; only an `overlap` swap, which drops keys, sets the kill switch."""
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    if overlap:
        registry["credentials"][0]["overlap"] = overlap
    deploy = world.signals.render_trigger_deploy

    def failing(service_id):
        if failing_from == "stage" or world.fake.get_secret(key).value.reveal() != "original":
            pickup["deploy"] = False
        return deploy(service_id)

    monkeypatch.setattr(world.signals, "render_trigger_deploy", failing)
    assert world.run(registry=registry)["outcomes"][0].status == "stopped"
    steps = state.dual_key_steps(str(key))
    assert steps[-1]["action"] == f"dual-key-{failing_from}"
    world.switch["set"] = 0
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert outcome.status == "stopped" and "pickup recovery failed" in outcome.reason
    assert state.dual_key_steps(str(key)) == steps
    assert (outcome.stop, result["paused"], world.switch["set"]) == (pauses, pauses, int(pauses))
    assert bool(result["stopped"]) is pauses


@pytest.mark.real_cutover
def test_in_runner_mode_a_dual_key_pickup_recovery_on_a_stale_map_is_skipped(
    world, monkeypatch, tmp_path
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    pickup["sync"] = False
    assert world.run(registry=registry)["outcomes"][0].status == "stopped"
    runner_reach_map(
        world,
        tmp_path,
        monkeypatch,
        rendered_map(world, {"api/session"}, world.fake.sync_list, registry),
    )
    world.fake.folder_imports[("prod", "/api")] = [("prod", "/other")]
    steps = state.dual_key_steps(str(key))
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert outcome.line() == (
        "blocked prod:/api:SESSION_KEY: dual-key-stage pickup (reach map stale before write "
        "(folders changed since the render: prod:/api (imports changed)); re-render)"
    )
    assert state.dual_key_steps(str(key)) == steps
    assert result["stopped"] is None and world.switch["set"] == 0


@pytest.mark.real_cutover
@pytest.mark.parametrize(
    "added,blocks",
    [("prod:/shared:COPY", True), ("prod:/api:COPY", False), ("prod:/other:SESSION_KEY", False)],
    ids=["in-reach", "own-folder-only-warns", "outside-reach-only-warns"],
)
def test_in_runner_mode_a_reference_added_after_stage_blocks_the_swap_only_in_reach(
    world, monkeypatch, tmp_path, added, blocks
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch)
    world.fake.sync_list.append(prod_sync("/other", auto_redeploy=True))
    world.fake.put(Location.parse("prod:/other:UNRELATED"), "literal")
    import_shared(world, ("prod", "/api"))
    runner_reach_map(
        world,
        tmp_path,
        monkeypatch,
        rendered_map(world, {"api/session"}, world.fake.sync_list, registry),
    )
    assert reach_map.ReachMap.load().credentials["api/session"][str(key)] == [
        "render /api"
    ]
    write = world.fake.write

    def stage_then_reference(request):
        write(request)
        world.fake.put(Location.parse(added), "${prod.api.SESSION_KEY}")

    monkeypatch.setattr(world.fake, "write", stage_then_reference)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    if not blocks:
        assert outcome.status == "done" and outcome.actions == ["stage", "swap"]
        assert f"{added} added" in window.summary(result)
        return
    assert outcome.status == "blocked" and outcome.stale_map, outcome.line()
    assert outcome.actions == ["stage", "swap"]
    assert f"keys added since the render: {added}" in outcome.reason
    assert world.fake.get_secret(key).value.reveal() == "original"
    assert [r["action"] for r in state.dual_key_steps(str(key))] == ["dual-key-stage"]
    assert result["stopped"] is None and world.switch["set"] == 0


MODAL_ALL = ["app-a", "app-b"]


def shared_duals(
    world,
    monkeypatch,
    destination="gcp-secret-manager",
    keep=None,
    auto=True,
    alpha_env="prod",
    satellite=False,
):
    """Two dual_key entries in /backend whose pickups are the Modal `everything` deploy and one Cloud Run service, with the
    folder's one Secret Sync delivering to `destination`; each write advances the clock and stamps the sync. A Render
    sync with `auto` starts a deploy that goes live at the next real sleep; without it the window deploys by hand.
    With `satellite` the prod Modal pickup is a short worker deploy instead, which the hourly pass
    can retire."""
    registry, keys = {"credentials": []}, []
    for cid, risk, name, env in (
        ("svc/alpha", "R2", "ALPHA_TOKEN", alpha_env),
        ("svc/beta", "R0", "BETA_TOKEN", "prod"),
    ):
        key = Location.parse(f"{env}:/backend:{name}")
        modal_env, apps, project = (
            ("production", MODAL_ALL, "p")
            if env == "prod"
            else (
                "staging",
                [f"{app}-staging" for app in MODAL_ALL],
                "p-staging",
            )
        )
        service = "everything"
        if satellite and env == "prod":
            service, apps = "worker", ["worker"]
        previous = dual_key_previous(key)
        world.fake.put(key, f"original-{name}")
        world.fake.put(previous, "")
        sources = [str(key), str(previous)]
        pickups = [
            {
                "kind": "modal-redeploy",
                "sources": sources,
                "ref": "main",
                "environment": modal_env,
                "service": service,
                "apps": apps,
            },
            {
                "kind": "cloud-run-revision",
                "sources": sources,
                "project": project,
                "region": "us-central1",
                "service": "orders-api",
                "bindings": {
                    str(key): f"{name}=SM_{name}",
                    str(previous): f"{name}_PREVIOUS=SM_{name}_PREVIOUS",
                },
            },
        ]
        registry["credentials"].append(
            entry(
                cid,
                risk,
                sources,
                vendor="internal",
                cadence="1d",
                soak="10m",
                consumers=[{"kind": "plain", "name": "fleet", "pickup": "redeploy", "pickups": pickups}],
                provider={
                    "module": "dual_key",
                    "sync_wait_s": 0,
                    **({"minimum_previous_hours": 23} if keep == 1 else {}),
                },
                **({"keep_previous": keep} if keep else {}),
            )
        )
        keys.append(key)
    sync = {
        "name": "backend sync",
        "env": "prod",
        "folder": "/backend",
        "status": "succeeded",
        "last_synced_at": START.isoformat(),
        "destination": destination,
        "destination_config": {"serviceId": SERVICE},
        "auto_redeploy": auto,
    }
    world.fake.sync_list = [sync]
    world.signals.render[SERVICE] = Deploy("live", START - timedelta(days=1))
    send = world.fake.write

    def write(request):
        send(request)
        world.clock.offset += timedelta(seconds=1)
        if auto:
            world.signals.render[SERVICE] = Deploy(
                "build_in_progress", world.clock(), "api"
            )
        world.clock.offset += timedelta(seconds=1)
        sync["last_synced_at"] = world.clock().isoformat()

    def deploy(service_id):
        world.clock.offset += timedelta(seconds=1)
        world.signals.render[service_id] = Deploy("live", world.clock(), "api")
        world.signals.triggered.append(service_id)
        return f"dep-{len(world.signals.triggered)}"

    def sleep(seconds):
        world.clock.offset += timedelta(seconds=seconds)
        latest = world.signals.render[SERVICE]
        if seconds and latest.status == "build_in_progress":
            world.signals.render[SERVICE] = Deploy(
                "live", latest.created_at, latest.trigger
            )

    monkeypatch.setattr(world.fake, "write", write)
    monkeypatch.setattr(world.signals, "render_trigger_deploy", deploy)
    monkeypatch.setattr(window.time, "sleep", sleep)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (
            cutover.Cutover.CUT_OVER
            if window.pickup._receipt(target, since, world.fake)
            else cutover.Cutover.PENDING,
            "test receipt",
        ),
    )
    deploys = {
        "modal": [],
        "cloud": [],
        "fail": None,
        "minutes": 3 if satellite else 55,
    }

    def modal(target, infisical, guard):
        deploys["modal"].append(sorted(target["sources"]))
        if deploys["fail"]:
            raise RotationError(deploys["fail"])
        world.clock.offset += timedelta(minutes=deploys["minutes"])
        return {
            "run_id": len(deploys["modal"]),
            "head_sha": "a" * 40,
            "workflow": "deploy.yml",
        }

    def cloud_run(target, values, guard):
        deploys["cloud"].append(dict(target["bindings"]))
        return {"revision": f"rev-{len(deploys['cloud'])}", "old_revisions": []}

    monkeypatch.setattr(modal_pickup, "_modal", modal)
    monkeypatch.setattr(cloud_run_pickup, "_cloud_run", cloud_run)
    monkeypatch.setattr(
        window.pickup,
        "status",
        lambda *args, **kwargs: (cutover.Cutover.CUT_OVER, "test"),
    )
    return registry, keys, deploys


def pickup_receipts():
    return [r for r in state.read_all() if r["action"] == "pickup"]


@pytest.mark.real_cutover
def test_a_failed_shared_pickup_stops_both_dual_keys_before_either_swaps(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch)
    deploys["fail"] = "rotation workflow did not succeed"
    result = world.run(registry=registry)
    assert not result["paused"] and not result["stopped"]
    assert len(deploys["modal"]) == 1
    for outcome in result["outcomes"]:
        assert (outcome.status, outcome.stop, outcome.actions) == (
            "stopped",
            False,
            ["stage"],
        )
        assert "rotation workflow did not succeed" in outcome.reason
    assert sorted(f.split(": ")[0] for f in result["health_failures"]) == sorted(
        map(str, keys)
    )
    for key, name in zip(keys, ("ALPHA_TOKEN", "BETA_TOKEN")):
        assert world.fake.get_secret(key).value.reveal() == f"original-{name}"
        [stage] = state.dual_key_steps(str(key))
        assert not window.dual_key.pickup_complete(stage)
    assert not any(
        r["pickup_target"]["kind"] == "modal-redeploy" for r in pickup_receipts()
    )


@pytest.mark.real_cutover
def test_a_kill_switch_after_one_gate_leaves_both_steps_unwritten(world, monkeypatch):
    registry, keys, deploys = shared_duals(world, monkeypatch, keep=1)
    attempt = window.dual_key.attempt

    def pause_after_alpha_stage(ctx, credential, command, location, execute, **kw):
        result = attempt(ctx, credential, command, location, execute, **kw)
        if location == keys[0] and command == "stage":
            world.switch["paused_after"] = world.switch["reads"]
        return result

    monkeypatch.setattr(window.dual_key, "attempt", pause_after_alpha_stage)
    result = world.run(registry=registry)
    assert result["stopped"] and not result["paused"]
    [alpha] = result["outcomes"]
    # Alpha's stage waited for the shared write, which the switch stopped first: nothing was written.
    assert (alpha.status, alpha.actions) == ("stopped", [])
    assert alpha.reason.startswith("stage not written: kill switch")
    assert world.fake.batches == [] and deploys["modal"] == []
    assert all(state.dual_key_steps(str(key)) == [] for key in keys)

    monkeypatch.setattr(window.dual_key, "attempt", attempt)
    world.switch["paused_after"] = None
    world.clock.offset += timedelta(days=1)
    resumed = world.run(registry=registry)
    assert resumed["stopped"] is None, resumed["stopped"]
    assert [o.actions for o in resumed["outcomes"]] == [["stage", "swap"]] * 2


@pytest.mark.real_cutover
def test_a_refused_step_leaves_the_other_unit_writing(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch, keep=1)
    attempt = window.dual_key.attempt

    def refuse_beta_swap(ctx, credential, command, location, execute, **kw):
        if location == keys[1] and command == "swap":
            return window.dual_key.StepResult(command, False, "test refusal", [], [])
        return attempt(ctx, credential, command, location, execute, **kw)

    monkeypatch.setattr(window.dual_key, "attempt", refuse_beta_swap)
    result = world.run(registry=registry)
    assert not result["paused"] and not result["stopped"]
    alpha, beta = result["outcomes"]
    assert (beta.status, beta.actions) == ("stopped", ["stage"])
    # A refused step is that unit's: alpha's swap goes out on its own, with a deploy of its own.
    assert (alpha.status, alpha.stop, alpha.actions) == ("done", False, ["stage", "swap"])
    assert [len(sources) for sources in deploys["modal"]] == [4, 2]
    swap = window.dual_key.last_step(keys[0])
    assert swap["action"] == "dual-key-swap" and window.dual_key.pickup_complete(swap)


@pytest.mark.real_cutover
def test_one_units_failed_post_step_check_leaves_the_other_writing(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch, keep=1)
    receipt_status = world.signals.pickup_status
    monkeypatch.setattr(
        world.signals,
        "pickup_status",
        lambda target, since, drain=True: (cutover.Cutover.UNKNOWN, "test: beta's pickup failed")
        if str(keys[1]) in target["sources"]
        else receipt_status(target, since),
    )
    result = world.run(registry=registry)
    assert not result["paused"] and not result["stopped"]
    alpha, beta = result["outcomes"]
    assert (beta.status, beta.actions) == ("stopped", ["stage"])
    assert (alpha.status, alpha.stop, alpha.actions) == ("done", False, ["stage", "swap"])
    assert [len(sources) for sources in deploys["modal"]] == [4, 2]
    assert world.fake.get_secret(keys[0]).value.reveal() != "original-ALPHA_TOKEN"
    assert window.dual_key.pickup_complete(window.dual_key.last_step(keys[0]))


@pytest.mark.parametrize("env", ["prod", "dev"])
def test_a_prod_dual_key_cutover_is_polled_and_a_dev_one_awaiting_its_deferred_pickup_is_read_once(
    world, monkeypatch, env
):
    registry = daily_pair(world)
    credential = cli.registry.credential(from_document(registry), "keys/test")
    location = Location.parse(f"{env}:/api:SIGNING_SECRET")
    reads = []

    def evaluate(*args, **kwargs):
        reads.append(world.clock())
        return []

    monkeypatch.setattr(window.cutover, "evaluate", evaluate)
    monkeypatch.setattr(
        window.pickup, "targets", lambda credential: [{"kind": "modal-redeploy"}]
    )
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    checks = window.Window(world.ctx, {**CONFIG, "deploy_timeout_s": 60}, True)
    decision = checks._cutover_wait(window.Unit(credential, env, location), START)
    assert not decision.allowed
    assert len(reads) == (1 if env == "dev" else 6)


@pytest.mark.parametrize("regressed", [False, True])
def test_a_cutover_held_only_by_the_soak_waits_it_out_and_the_read_after_it_decides(
    world, monkeypatch, regressed
):
    registry = daily_pair(world)
    credential = cli.registry.credential(from_document(registry), "keys/test")
    soak_ends = START + credential.soak
    reads = []

    def evaluate(*args, **kwargs):
        reads.append(world.clock())
        deployed = (
            cutover.Cutover.PENDING
            if regressed and world.clock() >= soak_ends
            else cutover.Cutover.CUT_OVER
        )
        return [
            cutover.ConsumerStatus("prod:/api", "sync-redeploy", deployed),
            cutover.ConsumerStatus(
                "prod:/reports", "next-run", cutover.Cutover.UNKNOWN, soak_covered=True
            ),
        ]

    monkeypatch.setattr(window.cutover, "evaluate", evaluate)
    monkeypatch.setattr(window.time, "monotonic", lambda: world.clock().timestamp())
    world.clock.offset = timedelta(minutes=3)
    checks = window.Window(world.ctx, {**CONFIG, "deploy_timeout_s": 1200}, True)
    unit = window.Unit(credential, "prod", Location.parse("prod:/api:SIGNING_SECRET"))
    decision = checks._cutover_wait(unit, START)
    assert reads[:2] == [START + timedelta(minutes=3), soak_ends]
    if regressed:
        assert not decision.allowed
        assert reads[2] - reads[1] == timedelta(seconds=window.POLL_S)
    else:
        assert decision.allowed, decision.reason
        assert len(reads) == 2


def test_a_dev_dual_key_stages_and_swaps_in_one_window_when_its_cutover_reads_clear(
    world,
):
    """A dev unit's single cutover read after the deferred pickups lets it take every step that is due, so it
    swaps every day instead of one step per window."""
    registry = daily_pair(world)
    [credential] = registry["credentials"]
    credential["locations"] = [
        loc.replace("prod:", "dev:") for loc in credential["locations"]
    ]
    key, previous = (Location.parse(loc) for loc in credential["locations"])
    world.fake.put(key, "current-signing-key")
    world.fake.put(previous, "")
    for day in range(3):
        current = world.fake.get_secret(key).value.reveal()
        [outcome] = world.run(registry=registry)["outcomes"]
        steps = ["stage", "swap"] if day == 0 else ["clear", "stage", "swap"]
        assert (outcome.status, outcome.actions) == ("done", steps), outcome.reason
        assert world.fake.get_secret(previous).value.reveal() == current
        assert world.fake.get_secret(key).value.reveal() != current
        world.clock.offset += timedelta(days=1)


@pytest.mark.parametrize("budget", ["fits", "short"])
def test_post_step_wait_covers_the_cloud_run_drain_within_budget(
    world, monkeypatch, budget
):
    from freshkey.testing import from_entry

    source = "prod:/vendors/svc:SERVICE_TOKEN"
    cloud = {
        "kind": "cloud-run-revision",
        "sources": [source],
        "project": "p",
        "region": "us-central1",
        "service": "orders-api",
        "bindings": {source: "SERVICE_TOKEN=SM_SERVICE_TOKEN"},
    }
    credential = from_entry(
        {
            "id": "svc",
            "locations": [source],
            "consumers": [{"kind": "store-scope", "scope": "prod:/backend", "pickup": "redeploy", "pickups": [cloud]}],
        }
    )
    unit = window.Unit(credential, "prod", Location.parse(source))
    world.clock.offset = timedelta(minutes=20)
    finished = world.clock()
    state.append(
        {
            "action": "pickup",
            "mode": "execute",
            "credential": credential.id,
            "pickup_target": cloud,
            "started_at": (START + timedelta(minutes=5)).isoformat(),
            "ts": finished.isoformat(),
        }
    )
    drained = finished + cloud_run_pickup.CLOUD_RUN_DRAIN
    monkeypatch.setattr(window.time, "monotonic", lambda: world.clock().timestamp())
    monkeypatch.setattr(
        cutover,
        "evaluate",
        lambda *args, **kwargs: [
            cutover.ConsumerStatus(
                "prod:/backend",
                "redeploy",
                cutover.Cutover.CUT_OVER
                if world.clock() >= drained
                else cutover.Cutover.PENDING,
                ["test: Cloud Run receipt drains one hour after it finished"],
            )
        ],
    )
    w = window.Window(world.ctx, {**CONFIG, "deploy_timeout_s": 1200}, True)
    w.stop_at = START + (timedelta(hours=4) if budget == "fits" else timedelta(hours=1))
    decision = w._cutover_wait(unit, START)
    if budget == "fits":
        assert decision.allowed, decision.reason
        assert drained <= world.clock() < drained + timedelta(seconds=window.POLL_S)
    else:
        assert not decision.allowed
        assert world.clock() == finished + timedelta(seconds=1200)


def draining_swap(world, monkeypatch, keep=None, soak_minutes=10, budget=None):
    """daily_dual whose stage reads PENDING for 20 minutes, so the window rechecks it once before the swap, and whose
    swap reaches a Cloud Run service that drains for an hour; `drain["stuck"]` holds it PENDING past the drain."""

    registry, key, previous, _ = daily_dual(world, monkeypatch, keep=keep)
    [credential] = registry["credentials"]
    credential["soak"] = f"{soak_minutes}m"
    if keep == 1:
        credential["provider"]["minimum_previous_hours"] = 23
    if budget is not None:
        monkeypatch.setattr(window, "window_budget", lambda: budget)
    drain = {"stuck": False, "reads": [], "cloud_run": True, "unknown": False}
    monkeypatch.setattr(window.time, "monotonic", lambda: world.clock().timestamp())

    def last_of(action):
        steps = [s for s in state.dual_key_steps(str(key)) if s["action"] == action]
        return datetime.fromisoformat(steps[-1]["ts"]) if steps else None

    def drained_at(credential, since):
        swap = last_of("dual-key-swap")
        return swap + cloud_run_pickup.CLOUD_RUN_DRAIN if swap else None

    def evaluate(*args, **kwargs):
        swap = last_of("dual-key-swap")
        if swap is None:
            pending = world.clock() < last_of("dual-key-stage") + timedelta(minutes=20)
        else:
            drain["reads"].append(world.clock())
            pending = drain["stuck"] or (
                drain["cloud_run"] and world.clock() < swap + cloud_run_pickup.CLOUD_RUN_DRAIN
            )
        status = cutover.Cutover.PENDING if pending else cutover.Cutover.CUT_OVER
        if swap is not None and drain["unknown"]:
            status = cutover.Cutover.UNKNOWN
        return [
            cutover.ConsumerStatus(
                "prod:/api", "redeploy", status, ["test: deploy and Cloud Run drain"]
            )
        ]

    monkeypatch.setattr(window.pickup, "drained_at", drained_at)
    monkeypatch.setattr(cutover, "evaluate", evaluate)
    config = {**CONFIG, "deploy_timeout_s": 1200}

    def run():
        return window.run(world.ctx, from_document(registry), True, config)

    return run, key, previous, drain, partial(last_of, "dual-key-swap")


# keep 1: a replacing stage 23h after the swap, the next window's; None: a clear whose 100-minute soak, from a swap
# 20 minutes into a two-hour window, ends past the window's stop.
@pytest.mark.parametrize(
    "keep, soak, budget", [(1, 10, None), (None, 100, timedelta(hours=2))]
)
def test_a_swap_whose_next_step_misses_the_window_reads_once_and_waits(
    world, monkeypatch, keep, soak, budget
):
    run, key, previous, drain, swapped_at = draining_swap(
        world, monkeypatch, keep=keep, soak_minutes=soak, budget=budget
    )
    result = run()
    [outcome] = result["outcomes"]
    assert result["stopped"] is None and not result["paused"], (
        result["notes"],
        result["health_failures"],
    )
    assert world.switch["set"] == 0
    assert outcome.status == "waiting" and not outcome.stop
    assert outcome.actions == ["stage", "dual-key-stage pickup", "swap"]
    assert outcome.reason.startswith("dual-key-swap pickup check left for a later pass")
    # One read for the record, and no wait for the Cloud Run drain.
    assert len(drain["reads"]) == 1
    assert world.clock() - swapped_at() < timedelta(minutes=1)
    assert any("cutover read once" in note for note in result["notes"])
    assert not window.dual_key.pickup_complete(state.dual_key_steps(str(key))[-1])
    assert world.fake.get_secret(previous).value.reveal() == "original"


def test_an_unknown_consumer_after_a_swap_still_fails_the_pickup_check(
    world, monkeypatch
):
    run, key, previous, drain, swapped_at = draining_swap(
        world, monkeypatch, keep=1
    )
    drain["unknown"] = True
    result = run()
    [outcome] = result["outcomes"]
    assert outcome.status != "waiting"
    assert outcome.status == "stopped", result
    assert len(drain["reads"]) > 1
    # The failed swap goes back by a second one: the original signs again and the new value stays accepted.
    assert world.fake.get_secret(key).value.reveal() == "original"
    assert world.fake.get_secret(previous).value.reveal() not in ("", "original")


def orders_pair(world, monkeypatch, ids=("prod-a", "prod-b"), auto=False):
    """Plain prod entries whose vendor folders /api reads, through one Render sync and one Heroku sync
    each per folder, and which list the same Modal `everything` pickup with their own sources."""
    registry = {"credentials": []}
    for cid in ids:
        location = f"prod:/vendors/{cid}:KEY"
        world.fake.put(Location.parse(location), "initial-value")
        registry["credentials"].append(
            entry(
                cid,
                "R1",
                [location],
                cadence="1d",
                consumers=[{"kind": "store-scope", "scope": "prod:/api", "pickup": "sync-redeploy", "pickups": [
                            {
                                "kind": "modal-redeploy",
                                "sources": [location],
                                "ref": "main",
                                "environment": "production",
                                "service": "everything",
                                "apps": MODAL_ALL,
                            }
                        ]}],
                provider={"module": "fake_vendor", "sync_wait_s": 30},
            )
        )
    world.fake.sync_list = [
        {
            **prod_sync(f"/vendors/{cid}", auto_redeploy=auto),
            "name": f"render {cid}",
        }
        for cid in ids
    ]
    world.signals.render[SERVICE] = Deploy("live", START - timedelta(days=1))
    deploys = {"modal": []}

    def deploy(service_id):
        world.clock.offset += timedelta(seconds=1)
        world.signals.render[service_id] = Deploy("live", world.clock(), "api")
        world.signals.triggered.append(service_id)
        return f"dep-{len(world.signals.triggered)}"

    def modal(target, infisical, guard):
        deploys["modal"].append(sorted(target["sources"]))
        world.clock.offset += timedelta(minutes=55)
        return {
            "run_id": len(deploys["modal"]),
            "head_sha": "a" * 40,
            "workflow": "deploy.yml",
        }

    send = world.fake.write

    def write(request):
        send(request)
        world.clock.offset += timedelta(seconds=1)

    monkeypatch.setattr(world.fake, "write", write)
    monkeypatch.setattr(world.signals, "render_trigger_deploy", deploy)
    monkeypatch.setattr(modal_pickup, "_modal", modal)
    return registry, deploys


def own_target(registry, cid):
    credential = next(c for c in registry["credentials"] if c["id"] == cid)
    return next(item for item in credential["consumers"] if item.get("scope") == "prod:/api")["pickups"][0]


def propagated_at(cid):
    return datetime.fromisoformat(state.pending_propagation(cid)["propagated_at"])


def test_plain_units_with_a_shared_write_deploy_once_and_each_get_a_receipt(
    world, monkeypatch
):
    registry, deploys = orders_pair(world, monkeypatch)
    result = world.run(registry=registry)
    assert result["stopped"] is None, (result["health_failures"], result["notes"])
    assert [o.actions for o in result["outcomes"]] == [["rotated"]] * 2
    # One Infisical write carries both folders, so /api's syncs push once.
    [write] = world.fake.batches
    assert write.env == "prod"
    assert set(write.path.split(",")) == {
        "/vendors/prod-a",
        "/vendors/prod-b",
    }
    # The manual Render sync is deployed once, and Modal `everything` is dispatched once for both.
    assert world.signals.triggered == [SERVICE]
    assert deploys["modal"] == [
        ["prod:/vendors/prod-a:KEY", "prod:/vendors/prod-b:KEY"]
    ]
    receipts = pickup_receipts()
    assert sorted(r["credential"] for r in receipts) == ["prod-a", "prod-b"]
    for cid in ("prod-a", "prod-b"):
        [own] = [r for r in receipts if r["credential"] == cid]
        assert own["shared_with"] == ["prod-a", "prod-b"]
        # Each receipt carries exactly its own credential's fingerprints, which match what it serves.
        assert list(own["fps"]) == [f"prod:/vendors/{cid}:KEY"]
        assert window.pickup._receipt(
            own_target(registry, cid), propagated_at(cid), world.fake
        )
        assert state.pending_propagation(cid)["action"] == "propagate"


def test_a_failed_read_back_of_one_unit_does_not_advance_the_other(world, monkeypatch):
    registry, deploys = orders_pair(world, monkeypatch)
    real = world.fake.get_secret
    tampered = Location.parse("prod:/vendors/prod-a:KEY")

    def get_secret(location):
        record = real(location)
        if location == tampered and world.fake.batches:
            return dataclasses.replace(record, value=Secret("lost-write"))
        return record

    monkeypatch.setattr(world.fake, "get_secret", get_secret)
    result = world.run(registry=registry)
    failed, other = result["outcomes"]
    assert failed.status == "stopped" and "read-back fingerprint" in failed.reason
    assert other.actions == ["rotated"]
    # prod-a never journaled a propagate: its write counts as incomplete, so nothing will revoke its old key.
    assert state.pending_propagation("prod-a").get("incomplete")
    assert state.pending_propagation("prod-b")["action"] == "propagate"
    assert window.pickup._receipt(
        own_target(registry, "prod-b"), propagated_at("prod-b"), world.fake
    )
    assert result["paused"]


def test_a_receipt_stops_vouching_once_its_credential_is_written_again(
    world, monkeypatch
):
    registry, deploys = orders_pair(world, monkeypatch)
    assert world.run(registry=registry)["stopped"] is None
    since = {cid: propagated_at(cid) for cid in ("prod-a", "prod-b")}
    world.fake.put(
        Location.parse("prod:/vendors/prod-b:KEY"), "written-after-the-deploy"
    )
    assert window.pickup._receipt(
        own_target(registry, "prod-a"), since["prod-a"], world.fake
    )
    assert (
        window.pickup._receipt(
            own_target(registry, "prod-b"), since["prod-b"], world.fake
        )
        is None
    )
    # A later write of prod-a (after the shared deploy started) is not vouched for by it either.
    world.clock.offset += timedelta(days=1)
    assert (
        window.pickup._receipt(
            own_target(registry, "prod-a"), world.clock(), world.fake
        )
        is None
    )


def test_a_mint_failure_partway_writes_only_the_minted_units(world, monkeypatch):
    registry, deploys = orders_pair(
        world, monkeypatch, ids=("prod-a", "prod-b", "prod-c")
    )
    FakeVendor.fail_mint.add("prod-b")
    result = world.run(registry=registry)
    by = {o.label: o for o in result["outcomes"]}
    assert by["prod-b"].status == "error" and "503" in by["prod-b"].reason
    assert by["prod-a"].actions == by["prod-c"].actions == ["rotated"]
    [write] = world.fake.batches
    assert set(write.path.split(",")) == {
        "/vendors/prod-a",
        "/vendors/prod-c",
    }
    assert (
        world.fake.get_secret(
            Location.parse("prod:/vendors/prod-b:KEY")
        ).value.reveal()
        == "initial-value"
    )
    assert state.pending_propagation("prod-b") is None
    assert deploys["modal"] == [
        ["prod:/vendors/prod-a:KEY", "prod:/vendors/prod-c:KEY"]
    ]
    assert result["stopped"] is None


def test_a_refused_shared_write_retries_each_untouched_unit_alone(world, monkeypatch):
    registry, deploys = orders_pair(world, monkeypatch)
    FailingInfisical.failing.add("/vendors/prod-a")
    result = world.run(registry=registry)
    failed, other = result["outcomes"]
    # Refused alone as well: nothing of it was written, and its journaled start stops the window as before.
    assert failed.status == "stopped" and "propagate-incomplete" in failed.reason
    assert "502" in failed.reason and result["paused"]
    assert other.actions == ["rotated"]
    # Refused: the shared request, then prod-a alone; accepted: prod-b alone.
    assert [b.path for b in world.fake.batches] == ["/vendors/prod-b"]
    assert (
        world.fake.get_secret(
            Location.parse("prod:/vendors/prod-a:KEY")
        ).value.reveal()
        == "initial-value"
    )
    assert deploys["modal"] == [["prod:/vendors/prod-b:KEY"]]


@pytest.mark.real_cutover
def test_a_dual_key_step_that_fails_its_read_back_is_not_journaled(world, monkeypatch):
    registry, keys, deploys = shared_duals(world, monkeypatch)
    real = world.fake.get_secret
    beta_previous = dual_key_previous(keys[1])

    def get_secret(location):
        record = real(location)
        if location == beta_previous and world.fake.batches:
            return dataclasses.replace(record, value=Secret("lost-write"))
        return record

    monkeypatch.setattr(world.fake, "get_secret", get_secret)
    result = world.run(registry=registry)
    alpha, beta = result["outcomes"]
    assert beta.status == "stopped" and "did not read back" in beta.reason
    assert state.dual_key_steps(str(keys[1])) == []
    assert [s["action"] for s in state.dual_key_steps(str(keys[0]))] == [
        "dual-key-stage"
    ]
    assert result["paused"]


@pytest.mark.real_cutover
def test_a_kill_switch_set_after_the_last_gate_leaves_the_shared_dual_key_write_unsent(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch)
    attempt = window.dual_key.attempt

    def pause_after_beta_gate(ctx, credential, command, location, execute, **kw):
        result = attempt(ctx, credential, command, location, execute, **kw)
        if location == keys[1] and command == "stage":
            world.switch["paused_after"] = world.switch["reads"]
        return result

    monkeypatch.setattr(window.dual_key, "attempt", pause_after_beta_gate)
    result = world.run(registry=registry)
    assert world.fake.batches == []
    assert all(state.dual_key_steps(str(key)) == [] for key in keys)
    assert all(
        o.reason.startswith("stage not written: kill switch")
        for o in result["outcomes"]
    )


@pytest.mark.real_cutover
def test_a_reach_map_stale_after_the_gate_blocks_that_units_shared_write(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch)
    attempt = window.dual_key.attempt
    gated = set()

    def note_gate(ctx, credential, command, location, execute, **kw):
        result = attempt(ctx, credential, command, location, execute, **kw)
        gated.add((location, command))
        return result

    def stale_once_both_gated(ctx, checks):
        blocked = []
        for unit, outcome, _ in checks:
            stale = unit.location == keys[0] and {(k, "stage") for k in keys} <= gated
            if stale:
                window.mark_stale(outcome, "test folder changed")
            blocked.append(stale)
        return blocked

    monkeypatch.setattr(window.dual_key, "attempt", note_gate)
    monkeypatch.setattr(window, "reach_blocked_each", stale_once_both_gated)
    result = world.run(registry=registry)
    alpha, beta = result["outcomes"]
    assert alpha.status == "blocked" and alpha.stale_map
    assert state.dual_key_steps(str(keys[0])) == []
    assert [s["action"] for s in state.dual_key_steps(str(keys[1]))][
        0
    ] == "dual-key-stage"
    assert all(
        "ALPHA" not in key for request in world.fake.batches for key in request.keys
    )


def test_a_kill_switch_set_while_a_later_unit_fails_leaves_a_lone_minted_unit_unwritten(
    world, monkeypatch
):
    registry = {
        "credentials": [
            entry("prod-r3", "R3", ["prod:/vendors/prod-r3:KEY"]),
            entry("prod-r0", "R0", ["prod:/vendors/prod-r0:KEY"]),
        ]
    }
    mint = FakeVendor.mint

    def mint_then_pause(self, old):
        if self.credential.id == "prod-r0":
            world.switch["paused_after"] = world.switch["reads"]
            raise RotationError("vendor API returned 503")
        return mint(self, old)

    monkeypatch.setattr(FakeVendor, "mint", mint_then_pause)
    result = world.run(registry=registry)
    first, failed = result["outcomes"]
    assert failed.status == "error"
    assert first.reason.startswith("not written: kill switch")
    assert world.fake.batches == []


@pytest.mark.real_cutover
def test_a_shared_dual_key_step_is_journaled_at_its_write_not_its_gate(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch)
    attempt = window.dual_key.attempt
    sends = []
    send = world.fake.write

    def slow_gate(ctx, credential, command, location, execute, **kw):
        result = attempt(ctx, credential, command, location, execute, **kw)
        if command == "stage":
            world.clock.offset += timedelta(minutes=5)
        return result

    def write(request):
        sends.append(world.clock())
        send(request)

    monkeypatch.setattr(window.dual_key, "attempt", slow_gate)
    monkeypatch.setattr(world.fake, "write", write)
    world.run(registry=registry)
    stages = [step_at(key, "stage") for key in keys]
    assert stages[0] == stages[1] == sends[0]


def test_a_batch_that_cannot_be_built_sends_nothing(world):
    from freshkey.store import write_together

    location = Location.parse("prod:/vendors/prod-r0:KEY")

    results = write_together(
        world.fake, [{location: Secret("one")}, {location: Secret("two")}]
    )
    assert all(isinstance(error, RotationError) for error in results)
    assert world.fake.batches == []
    assert world.fake.get_secret(location).value.reveal() == "initial-value"


def test_a_multi_env_batch_refused_in_one_env_still_credits_groups_that_landed(world):
    from freshkey.store import write_together

    prod_a = Location.parse("prod:/vendors/prod-r0:KEY")
    prod_b = Location.parse("prod:/vendors/prod-r3:KEY")
    staging_b = Location.parse("staging:/vendors/staging-r1:KEY")
    send = world.fake.write

    def refuse_staging(request):
        if request.env == "staging":
            raise RotationError("Infisical batch PATCH returned 502")
        send(request)

    world.fake.write = refuse_staging
    results = write_together(
        world.fake,
        [
            {prod_a: Secret("new-a")},
            {prod_b: Secret("new-b"), staging_b: Secret("new-sb")},
        ],
    )
    assert results[0] is None
    assert isinstance(results[1], RotationError)


def test_a_failed_abandon_of_a_dropped_minted_unit_stops_the_window(world, monkeypatch):
    registry = {
        "credentials": [
            entry("prod-r3", "R3", ["prod:/vendors/prod-r3:KEY"]),
            entry("prod-r0", "R0", ["prod:/vendors/prod-r0:KEY"]),
        ]
    }
    mint = FakeVendor.mint

    def mint_then_pause(self, old):
        minted = mint(self, old)
        if self.credential.id == "prod-r0":
            world.switch["paused_after"] = world.switch["reads"]
        return minted

    def abandon(self, minted):
        raise RotationError("vendor delete returned 500")

    monkeypatch.setattr(FakeVendor, "mint", mint_then_pause)
    monkeypatch.setattr(FakeVendor, "abandon", abandon, raising=False)
    result = world.run(registry=registry)
    for outcome in result["outcomes"]:
        assert outcome.status == "stopped"
        assert outcome.stop and "vendor delete returned 500" in outcome.reason
    assert result["stopped"]
    assert world.fake.batches == []


@pytest.mark.parametrize("raising", ["prod-r3", "prod-r0"])
def test_a_raising_worker_gives_back_its_siblings_minted_credential_and_stops(
    world, monkeypatch, raising
):
    registry = {
        "credentials": [
            entry("prod-r3", "R3", ["prod:/vendors/prod-r3:KEY"]),
            entry("prod-r0", "R0", ["prod:/vendors/prod-r0:KEY"]),
        ]
    }
    prepare = window.prepare_credential
    minted, abandoned = {}, []

    def prepare_or_raise(ctx, unit, *args, **kwargs):
        if unit.credential.id == raising:
            raise RotationError("journal read failed")
        outcome, prepared = prepare(ctx, unit, *args, **kwargs)
        minted[unit.credential.id] = prepared.minted
        return outcome, prepared

    def abandon(self, value):
        abandoned.append(value)

    monkeypatch.setattr(window, "prepare_credential", prepare_or_raise)
    monkeypatch.setattr(FakeVendor, "abandon", abandon, raising=False)
    result = world.run(registry=registry)
    [sibling] = minted
    assert sibling != raising
    assert abandoned == [minted[sibling]]
    assert world.fake.batches == []
    [failed] = [o for o in result["outcomes"] if raising in o.label]
    assert failed.stop and "journal read failed" in failed.reason
    assert "journal read failed" in result["stopped"]
    assert result["paused"] and world.switch["set"] == 1


def test_units_written_together_share_the_write_time_as_their_propagation(
    world, monkeypatch
):
    registry, deploys = orders_pair(world, monkeypatch)
    appended = state.append

    def slow_journal(record):
        world.clock.offset += timedelta(seconds=20)
        return appended(record)

    monkeypatch.setattr(state, "append", slow_journal)
    world.run(registry=registry)
    times = {propagated_at(cid) for cid in ("prod-a", "prod-b")}
    assert len(times) == 1
    [first_journaled] = [r for r in state.read_all() if r["action"] == "propagate"][:1]
    assert times.pop() <= datetime.fromisoformat(first_journaled["ts"])


@pytest.mark.parametrize("retirement_pass", [True, False])
def test_the_hourly_pass_checks_thirteen_lanes_before_writing_side_by_side(
    world, monkeypatch, retirement_pass
):
    import threading

    c = cli.registry.credential(from_document(REGISTRY), "dev-r3")
    units = [
        window.Unit(c, "prod", Location.parse(f"prod:/lane{n}:KEY")) for n in range(13)
    ]
    lock, running, peak = threading.Lock(), [0], [0]

    def checked(ctx, unit, *args, **kwargs):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        threading.Event().wait(0.05)
        with lock:
            running[0] -= 1
        return window.Outcome(unit.label, unit.env, "waiting")
        yield

    monkeypatch.setattr(window, "advance_dual_key", checked)
    monkeypatch.setattr(window, "pickup_config_refusal", lambda *args: None)
    checks = window.Window(world.ctx, CONFIG, True)
    checks.retirement_pass = retirement_pass
    checks.stop_at = world.ctx.now() + step_time.HOURLY_STOP
    steps = []
    lanes = [[[unit]] for unit in units]
    stopped = window.run_dual_keys(
        world.ctx, checks, lanes, True, world.ctx.now().date(), steps, []
    )
    assert stopped == (None, False)
    assert sorted(unit.label for unit, _ in steps) == sorted(u.label for u in units)
    if retirement_pass:
        assert 1 < peak[0] <= window.retire_workers()
    else:
        assert peak[0] == 1


def test_a_split_hourly_write_sends_the_shortest_pickup_paths_first(world, monkeypatch):
    minutes = {"dev-r3": 20, "prod-r3": 5, "prod-r0": 8}
    monkeypatch.setattr(
        step_time,
        "write_time",
        lambda credentials, reach, written: (
            timedelta(minutes=sum(minutes[c.id] for c in credentials)),
            "test path",
        ),
    )

    def unwritten():
        yield

    items = []
    for cid in minutes:
        unit = window.Unit(
            cli.registry.credential(from_document(REGISTRY), cid),
            "prod",
            Location.parse(f"prod:/vendors/{cid}:KEY"),
        )
        outcome = window.Outcome(unit.label, unit.env, "done")
        items.append(
            [unit, unwritten(), window.WriteDue(unit, outcome, "clear", None), 0]
        )
    checks = window.Window(world.ctx, CONFIG, True)
    checks.retirement_pass = True
    checks.stop_at = world.ctx.now() + step_time.HOURLY_STOP
    checks.step_reach = "reach"
    assert checks.fitting_writes(list(items)) == items[1:]
    left = items[0][2]
    assert (left.status, left.stop) == ("waiting", False)
    assert "clear left for the next pass (1 in a row)" in left.reason
    assert "0:20:00 (test path), 0:25:00 left" in left.reason


def test_a_step_deferred_hour_after_hour_alerts_once_on_the_sixth_pass(world):
    unit = window.Unit(
        cli.registry.credential(from_document(REGISTRY), "dev-r3"), "dev"
    )
    outcomes = []
    for _ in range(7):
        outcomes.append(window.record_deferral(world.ctx, unit, "revoke", "no time"))
        world.clock.offset += timedelta(hours=1)
    assert [outcome.status for outcome in outcomes] == ["waiting"] * 5 + [
        "starved",
        "waiting",
    ]
    assert not any(outcome.stop for outcome in outcomes)


@pytest.mark.real_cutover
def test_a_dual_key_whose_soak_ends_past_the_window_stop_never_pauses_it_and_plain_units_rotate(
    world, monkeypatch
):
    registry, keys = two_duals_and_a_vendor(world, monkeypatch)
    for credential in registry["credentials"][:2]:
        credential["soak"] = "600m"
    result = world.run(registry=registry)
    assert (result["stopped"], result["paused"]) == (None, False)
    assert [o.actions for o in result["outcomes"]] == [
        ["stage", "swap"],
        ["stage", "swap"],
        ["rotated"],
    ]
    assert world.switch["set"] == 0
    world.clock.offset += timedelta(hours=3)
    later = world.run(registry=registry)
    assert (later["stopped"], later["paused"]) == (None, False)
    for key in keys:
        assert world.fake.get_secret(dual_key_previous(key)).value.reveal() != ""
    assert world.switch["set"] == 0


@pytest.mark.real_cutover
def test_a_staging_dual_key_step_is_confirmed_in_its_pass_once_its_auto_redeploy_goes_live(
    world, monkeypatch
):
    """The sync's own deploy builds for 80 s after each write."""
    key = Location.parse("staging:/frontend:SESSION_KEY")
    previous = Location.parse("staging:/frontend:SESSION_KEY_PREVIOUS")
    world.fake.put(key, "original")
    world.fake.put(previous, "")
    credential = entry(
        "keys/session-key-staging",
        "R1",
        [str(key), str(previous)],
        vendor="internal",
        cadence="1d",
        soak="10m",
        consumers=[{"kind": "store-scope", "scope": "staging:/frontend", "pickup": "sync-redeploy"}],
        provider={"module": "dual_key", "sync_wait_s": 0},
    )
    world.fake.sync_list = [
        {
            **prod_sync("/frontend", auto_redeploy=True),
            "name": "render staging /frontend",
            "env": "staging",
            "destination_config": {"serviceId": "srv-staging-app"},
        }
    ]
    built = {"at": START - timedelta(days=1)}
    send = world.fake.write

    def write(request):
        send(request)
        world.clock.offset += timedelta(seconds=1)
        world.fake.sync_list[0]["last_synced_at"] = world.clock().isoformat()
        built["at"] = world.clock() + timedelta(seconds=1)

    def latest(service_id):
        live = world.clock() >= built["at"] + timedelta(seconds=80)
        return Deploy("live" if live else "build_in_progress", built["at"], "api")

    def serving(service_id):
        newest = latest(service_id)
        if newest.status == "live":
            return newest
        return Deploy("live", START - timedelta(days=2), "api")

    monkeypatch.setattr(world.fake, "write", write)
    monkeypatch.setattr(world.signals, "render_latest_deploy", latest)
    monkeypatch.setattr(world.signals, "render_live_deploy", serving)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    result = window.run(
        world.ctx, from_document({"credentials": [credential]}), True, {**CONFIG, "deploy_timeout_s": 600}
    )
    [outcome] = result["outcomes"]
    assert outcome.actions == ["stage", "swap"] and outcome.status == "done"
    assert not any("not yet picked up" in note for note in result["notes"])


def pending_until_the_nonprod_pickups(monkeypatch):
    picked_up = []
    finish, wait = window.Window.finish_nonprod, window.Window._cutover_wait

    def finish_nonprod(self):
        picked_up.append(True)
        return finish(self)

    def cutover_wait(self, unit, since, poll=True, drain=True):
        if not picked_up:
            return GateDecision(False, "render PENDING", waiting=True)
        return wait(self, unit, since, poll, drain)

    monkeypatch.setattr(window.Window, "finish_nonprod", finish_nonprod)
    monkeypatch.setattr(window.Window, "_cutover_wait", cutover_wait)


def test_a_later_nonprod_pass_flushes_the_production_deploys_its_writes_owe(
    world, monkeypatch
):
    """A dev write re-syncs a deploy-by-hand prod service; the swap of a later nonprod pass owes that deploy too."""
    registry = daily_pair(world)
    [credential] = registry["credentials"]
    credential["locations"] = [
        loc.replace("prod:", "dev:") for loc in credential["locations"]
    ]
    key, previous = (Location.parse(loc) for loc in credential["locations"])
    world.fake.put(key, "current-signing-key")
    world.fake.put(previous, "")
    deployed = []

    def owe(self, credential, rotated, since, *, recover=False, old_stays_valid=False):
        self.deploy_due["prod"][SERVICE] = window.OwedDeploy("render", SERVICE)
        return True

    def deploy(self, env, nonprod_writes=False):
        if env == "prod" and self.deploy_due[env]:
            deployed.append(state.dual_key_steps(str(key))[-1]["action"])
            self.deploy_due[env] = {}
        return [], []

    monkeypatch.setattr(window.Window, "_owe_deploys", owe)
    monkeypatch.setattr(window.Window, "deploy_env", deploy)
    pending_until_the_nonprod_pickups(monkeypatch)
    result = world.run(registry=registry)
    assert result["outcomes"][0].actions == ["stage", "swap"]
    assert deployed[-1] == "dual-key-swap"
    assert result["owed_deploys"] == {}
    assert result["stopped"] is None


def test_a_failed_production_deploy_after_a_later_nonprod_pass_is_reported_without_a_pause(
    world, monkeypatch
):
    registry = daily_pair(world)
    [credential] = registry["credentials"]
    credential["locations"] = [
        loc.replace("prod:", "dev:") for loc in credential["locations"]
    ]
    key, previous = (Location.parse(loc) for loc in credential["locations"])
    world.fake.put(key, "current-signing-key")
    world.fake.put(previous, "")

    def owe(self, credential, rotated, since, *, recover=False, old_stays_valid=False):
        self.deploy_due["prod"][SERVICE] = window.OwedDeploy("render", SERVICE)
        return True

    def deploy(self, env, nonprod_writes=False):
        if env != "prod" or not self.deploy_due[env]:
            return [], []
        if state.dual_key_steps(str(key))[-1]["action"] == "dual-key-swap":
            return [], [f"render {SERVICE}: deploy failed"]
        self.deploy_due[env] = {}
        return [], []

    monkeypatch.setattr(window.Window, "_owe_deploys", owe)
    monkeypatch.setattr(window.Window, "deploy_env", deploy)
    pending_until_the_nonprod_pickups(monkeypatch)
    result = world.run(registry=registry)
    assert not result["paused"] and not result["stopped"]
    assert f"FAILED render {SERVICE}: deploy failed" in result["deploys"]
    assert result["owed_deploys"] == {"prod": [SERVICE]}


def test_a_later_pass_that_fails_replaces_the_earlier_outcome_and_keeps_its_steps():
    unit = window.Unit(cli.registry.credential(from_document(REGISTRY), "dev-r3"), "dev")
    earlier = window.Outcome(
        unit.label, unit.env, "waiting", ["clear"], "pickup pending"
    )
    earlier.written = ["dev:/a:KEY"]
    steps = [(unit, earlier)]
    window.merge_pass(
        steps, [(unit, window.Outcome(unit.label, unit.env, "error", [], "stage: boom"))]
    )
    [(_, merged)] = steps
    assert (merged.status, merged.actions, merged.reason) == (
        "error",
        ["clear"],
        "stage: boom",
    )
    assert merged.written == ["dev:/a:KEY"]


def test_a_later_pass_that_finds_nothing_to_do_keeps_the_earlier_outcome():
    unit = window.Unit(cli.registry.credential(from_document(REGISTRY), "dev-r3"), "dev")
    earlier = window.Outcome(unit.label, unit.env, "done", ["stage", "swap"])
    steps = [(unit, earlier)]
    window.merge_pass(
        steps, [(unit, window.Outcome(unit.label, unit.env, "waiting", [], "pending"))]
    )
    assert steps == [(unit, earlier)]


@pytest.mark.parametrize("overrun", ["pickups", "before-swap", "failure"])
def test_a_requeued_stage_whose_pickups_overrun_the_stop_ends_at_the_deadline(
    world, monkeypatch, overrun
):
    registry = daily_pair(world)
    registry["credentials"][0]["keep_previous"] = 1
    stages = []
    cut = overrun != "failure"

    def deploy(ctx, credential, **kwargs):
        if world.clock.offset < timedelta(days=1):
            world.clock.offset += timedelta(minutes=5)
            return []
        stages.append(world.clock())
        if overrun == "before-swap":
            world.clock.offset = (
                timedelta(days=1)
                + window.window_budget()
                - window.window_stop_margin()
                + timedelta(minutes=1)
            )
            return []
        world.clock.offset = timedelta(days=1) + window.window_budget()
        if cut:
            raise window.BudgetStop("window budget exhausted during pickups")
        raise RotationError("cloud run deploy failed")

    monkeypatch.setattr(window.pickup, "perform", deploy)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    world.clock.offset = timedelta(days=1)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert stages and outcome.actions == ["stage"]
    assert outcome.status == "stopped"
    assert not result["paused"]
    assert result["at_deadline"] is cut
    assert world.switch["set"] == 0
    if cut:
        assert "window deadline" in outcome.reason


def test_the_kill_switch_ends_the_wait_for_a_requeued_stage(world, monkeypatch):
    """A paused window must not sleep until a requeued stage comes due before reading the switch."""
    registry = daily_pair(world)
    registry["credentials"][0]["keep_previous"] = 1

    def deploy(ctx, credential, **kwargs):
        if world.clock.offset < timedelta(days=1):
            world.clock.offset += timedelta(minutes=5)
        return []

    monkeypatch.setattr(window.pickup, "perform", deploy)
    assert world.run(registry=registry)["outcomes"][0].actions == ["stage", "swap"]
    world.clock.offset = timedelta(days=1)
    sleep, paused_at = window.time.sleep, []

    def pause_while_waiting(seconds):
        if seconds > window.POLL_S and not paused_at:
            paused_at.append(world.clock())
            world.switch["paused_after"] = world.switch["reads"]
        sleep(seconds)

    monkeypatch.setattr(window.time, "sleep", pause_while_waiting)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert paused_at and world.clock() - paused_at[0] <= timedelta(minutes=1)
    assert (outcome.status, outcome.actions) == ("waiting", [])
    assert "kill switch" in result["stopped"]


@pytest.mark.parametrize(
    "reason,paused",
    [(window.BUDGET_EXHAUSTED, False), ("Infisical returned 403", True)],
)
def test_a_requeued_step_the_dual_key_budget_stopped_ends_at_the_deadline(
    world, reason, paused
):
    checks = window.Window(world.ctx, CONFIG, True)
    unit = window.Unit(
        cli.registry.credential(from_document(REGISTRY), "dev-r3"),
        "prod",
        Location.parse("prod:/vendors/dev-r3:KEY"),
    )
    stop = window.Outcome(unit.label, "prod", "stopped", ["stage"], reason, stop=True)
    _, pause = window.deadline_of(
        checks, [(unit, stop)], f"{unit.label}: {reason}", True
    )
    assert pause is paused


def test_a_keyring_value_no_journaled_swap_demoted_is_an_error_not_a_growing_list(
    world,
):
    registry = daily_pair(world)
    registry["credentials"][0]["keep_previous"] = 2
    key, previous = map(Location.parse, registry["credentials"][0]["locations"])
    world.fake.put(previous, "by-hand-one,by-hand-two,by-hand-three")
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert outcome.status == "error"
    assert "no journaled dual-key-swap record" in outcome.reason
    assert not result["paused"] and world.switch["set"] == 0
    assert (
        world.fake.get_secret(previous).value.reveal()
        == "by-hand-one,by-hand-two,by-hand-three"
    )


class GivesBack(FakeVendor):
    """A vendor whose old key stays valid while a new one exists, so a rollback can give the new one back."""

    abandon_revokes = True
    given_back: list[str] = []

    def abandon(self, minted):
        self.given_back.append(minted.values["token"].reveal())
        return []


def shared_deploy(world, monkeypatch, statuses, **fields):
    """Two prod units, only `served` behind a manual Render sync whose deploys end as `statuses`."""
    install_provider(monkeypatch, "gives_back", GivesBack)
    monkeypatch.setattr(GivesBack, "given_back", [])
    engine = {"module": "gives_back", "sync_wait_s": 0}
    registry = {
        "credentials": [
            entry(
                "served",
                "R3",
                ["prod:/vendors/served:KEY"],
                provider=engine,
                soak="10m",
                **fields,
            ),
            entry("apart", "R0", ["prod:/vendors/apart:KEY"], provider=engine),
        ]
    }
    for name in ("served", "apart"):
        world.fake.put(Location.parse(f"prod:/vendors/{name}:KEY"), "old-value")
    world.fake.sync_list = [prod_sync("/vendors/served", auto_redeploy=False)]
    ended = iter(statuses)
    monkeypatch.setattr(
        world.signals, "render_deploy_status", lambda service, deploy: next(ended)
    )
    return registry


def value_of(world, name):
    location = Location.parse(f"prod:/vendors/{name}:KEY")
    return world.fake.get_secret(location).value.reveal()


def test_a_failed_deploy_rolls_back_only_the_units_it_serves_and_the_lanes_carry_on(
    world, monkeypatch
):
    registry = shared_deploy(world, monkeypatch, ["build_failed", "live"])
    result = world.run(registry=registry)
    served, apart = sorted(result["outcomes"], key=lambda o: o.label, reverse=True)
    # The rerun deploy went live with the old value, so the new credential is given back at once.
    assert (served.status, served.stop, served.actions) == (
        "stopped",
        False,
        ["rotated", "rolled back", "gave back"],
    )
    assert value_of(world, "served") == "old-value"
    assert len(GivesBack.given_back) == 1 and state.pending_propagation("served") is None
    assert apart.status == "done" and value_of(world, "apart") != "old-value"
    assert result["stopped"] is None and world.switch["set"] == 0
    assert world.signals.triggered == [SERVICE, SERVICE]
    assert any(line.startswith("FAILED") for line in result["deploys"])
    [unit] = [u for u in window.plan_units(from_document(registry))[0] if u.label == "served"]
    today = rotation_date(world.clock())
    assert not window.rotation_due(unit.credential, today)
    assert window.rotation_due(unit.credential, today + timedelta(days=1))


def test_a_timed_out_deploy_status_read_polls_again_instead_of_rolling_back(
    world, monkeypatch
):
    """A ReadTimeout on one poll must not roll back a unit whose deploy went live."""
    registry = shared_deploy(world, monkeypatch, [])
    reads = iter([httpx.ReadTimeout("The read operation timed out"), "live"])

    def status(service, deploy):
        read = next(reads)
        if isinstance(read, Exception):
            raise read
        return read

    monkeypatch.setattr(world.signals, "render_deploy_status", status)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    result = window.run(world.ctx, from_document(registry), True, {**CONFIG, "deploy_timeout_s": 60})
    assert {o.label: o.status for o in result["outcomes"]} == {"served": "done", "apart": "done"}
    assert world.signals.triggered == [SERVICE]


@pytest.mark.parametrize(
    ("status", "offset", "deploy_id", "served_status"),
    [
        ("live", timedelta(hours=1), "dep-push", "done"),
        ("live", -timedelta(seconds=1), "dep-push", "done"),
        ("canceled", timedelta(hours=1), "dep-served-1", "stopped"),
    ],
)
def test_a_deploy_a_newer_push_canceled_counts_once_that_push_is_live(
    world, monkeypatch, status, offset, deploy_id, served_status
):
    registry = shared_deploy(world, monkeypatch, ["canceled"])
    world.signals.render[SERVICE] = Deploy(status, datetime.now(timezone.utc) + offset, "new_commit", deploy_id)
    result = world.run(registry=registry)
    assert {o.label: o.status for o in result["outcomes"]}["served"] == served_status
    assert len(world.signals.triggered) == (1 if served_status == "done" else 2)


def test_prod_health_still_failing_after_the_rollback_stops_the_window(
    world, monkeypatch
):
    registry = shared_deploy(world, monkeypatch, ["live", "live"])
    world.health["status"] = 503
    result = world.run(registry=registry)
    assert "still failing after the rollback" in result["stopped"]
    assert world.switch["set"] == 1 and result["paused"] is True
    assert value_of(world, "served") == "old-value"


def test_prod_unhealthy_right_after_a_write_rolls_back_only_the_units_reaching_it(
    world, monkeypatch
):
    registry = shared_deploy(world, monkeypatch, ["live"])
    health = window.Window._health
    checks = []

    def unhealthy_once(self, reached, since, *unreleased):
        checks.append(since)
        if len(checks) == 1:
            return {("render", SERVICE): f"Render {SERVICE}: health URL did not return 200"}
        return health(self, reached, since, *unreleased)

    monkeypatch.setattr(window.Window, "_health", unhealthy_once)
    result = world.run(registry=registry)
    served, apart = sorted(result["outcomes"], key=lambda o: o.label, reverse=True)
    assert served.status == "stopped" and "rolled back" in served.actions
    assert value_of(world, "served") == "old-value"
    assert apart.status == "done" and value_of(world, "apart") != "old-value"
    assert result["stopped"] is None and world.switch["set"] == 0


def test_a_failed_deploy_rolls_back_a_unit_whose_post_propagate_step_failed(
    world, monkeypatch
):
    registry = shared_deploy(world, monkeypatch, ["build_failed", "live"])
    FakeVendor.fail_cleanup.add("served")
    result = world.run(registry=registry)
    [served] = [o for o in result["outcomes"] if o.label == "served"]
    assert "rolled back" in served.actions and value_of(world, "served") == "old-value"
    assert "cleanup failed after the write" in served.reason
    assert result["stopped"] is None and world.switch["set"] == 0


@pytest.mark.parametrize(
    "fields, why",
    [({"overlap": "partial"}, "overlap partial"), ({}, "replaces the old credential")],
)
@pytest.mark.parametrize("retry", ["live", "build_failed"])
def test_a_unit_whose_old_value_may_be_dead_retries_its_forward_deploy_once(
    world, monkeypatch, fields, why, retry
):
    """Its consumers may sit on a dead value: one more forward deploy, and the kill switch if that fails too."""
    registry = shared_deploy(world, monkeypatch, ["build_failed", retry], **fields)
    if not fields:
        monkeypatch.setattr(GivesBack, "abandon_revokes", False)
    result = world.run(registry=registry)
    [served] = [o for o in result["outcomes"] if o.label == "served"]
    assert "not rolled back" in served.reason and why in served.reason
    assert value_of(world, "served") != "old-value"
    assert world.signals.triggered == [SERVICE, SERVICE]
    assert ("redeployed" in served.actions) == (served.status == "done") == (retry == "live")
    assert bool(result["paused"]) == bool(world.switch["set"]) == (retry == "build_failed")


@pytest.mark.parametrize(
    "retry, landed", [("live", True), ("build_failed", True), ("live", False)]
)
def test_a_forward_retry_redeploys_an_auto_redeploying_service_itself(
    world, monkeypatch, retry, landed
):
    """Rereading the sync's own failed deploy retries nothing: the retry triggers one, once the sync delivered."""
    sync = prod_sync("/vendors/prod-r3", auto_redeploy=True)
    if not landed:
        sync["last_synced_at"] = (START - timedelta(days=1)).isoformat()
    world.fake.sync_list = [sync]
    world.signals.render[SERVICE] = Deploy("build_failed", AFTER_WRITE)
    trigger = world.signals.render_trigger_deploy

    def redeploy(service_id):
        world.signals.render[SERVICE] = Deploy(retry, world.clock())
        return trigger(service_id)

    monkeypatch.setattr(world.signals, "render_trigger_deploy", redeploy)
    result = world.run()
    assert world.signals.triggered == ([SERVICE] if landed else [])
    stops = (retry, landed) != ("live", True)
    assert bool(result["paused"]) == bool(world.switch["set"]) == stops


def test_a_forward_retry_the_deadline_cuts_stops_without_the_kill_switch(
    world, monkeypatch
):
    """Nothing read the retried deploy: the next window recovers the unit, as after any cut write."""
    world.fake.sync_list = [prod_sync("/vendors/prod-r3", auto_redeploy=True)]
    world.signals.render[SERVICE] = Deploy("build_failed", AFTER_WRITE)
    trigger = world.signals.render_trigger_deploy
    check_budget = window.Window._check_budget
    cut = []

    def check(self):
        if cut:
            raise window.BudgetStop("window budget exhausted; resume pending rotation")
        check_budget(self)

    def redeploy(service_id):
        cut.append(service_id)
        world.signals.render[SERVICE] = Deploy("build_in_progress", world.clock())
        return trigger(service_id)

    monkeypatch.setattr(window.Window, "_check_budget", check)
    monkeypatch.setattr(world.signals, "render_trigger_deploy", redeploy)
    result = world.run()
    [unit] = [o for o in result["outcomes"] if o.label == "prod-r3"]
    assert cut == [SERVICE] and unit.status == "stopped"
    assert not result["paused"] and world.switch["set"] == 0


def test_a_failed_heroku_release_counts_only_for_the_unit_whose_check_read_it(world):
    """A later unit on the same app gets its forward retry: the halt is for the unit whose own release failed."""
    world.fake.sync_list = [heroku_sync("/vendors/prod-r3"), heroku_sync("/vendors/prod-r0")]
    units = {u.label: u for u in window.plan_units(from_document(REGISTRY))[0]}
    checks = window.Window(world.ctx, CONFIG, True)
    world.signals.heroku[HEROKU_APP] = Deploy("succeeded", START - timedelta(days=1))
    for label in ("prod-r3", "prod-r0"):
        checks.step_start = world.clock()
        report = runner.rotate(units[label].credential, world.ctx, True)
        rotated = {Location.parse(loc) for loc in report["new_versions"]}
        assert bool(checks.after_step(units[label], rotated, wrote=True)) == (label == "prod-r3")
        world.signals.heroku[HEROKU_APP] = Deploy("succeeded", world.clock())
    assert checks.unreleased == {"prod-r3": {("heroku", HEROKU_APP)}}


def test_a_failed_swap_pickup_goes_back_by_a_second_swap_with_both_values_live(
    world, monkeypatch
):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)
    deploy = world.signals.render_trigger_deploy
    failed = []

    def fail_the_swaps_deploy(service_id):
        last = window.dual_key.last_step(key)
        pickup["deploy"] = bool(failed) or last["action"] != "dual-key-swap"
        if not pickup["deploy"]:
            failed.append(last["ts"])
        return deploy(service_id)

    monkeypatch.setattr(world.signals, "render_trigger_deploy", fail_the_swaps_deploy)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert (outcome.status, outcome.stop) == ("stopped", False)
    assert "rolled back" in outcome.actions
    assert world.fake.get_secret(key).value.reveal() == "original"
    held = world.fake.get_secret(previous).value.reveal()
    assert held and held != "original"
    # The rerun deploy carries the swapped-back pair: the original signs and the new value is still accepted.
    assert pickup["accepted"][-1] == ("original", [held])
    assert result["stopped"] is None and world.switch["set"] == 0


@pytest.mark.parametrize("retry_lands", [True, False])
def test_a_failed_overlap_swap_retries_its_deploy_once_and_halts_if_that_fails(
    world, monkeypatch, retry_lands
):
    """Some keys die at an overlap swap, so it cannot go back: one more deploy, then the kill switch."""
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)
    registry["credentials"][0]["overlap"] = "partial"
    deploy = world.signals.render_trigger_deploy
    swap_deploys = []

    def fail_the_swaps_deploy(service_id):
        last = window.dual_key.last_step(key)
        if last["action"] == "dual-key-swap":
            swap_deploys.append(service_id)
            pickup["deploy"] = retry_lands and len(swap_deploys) > 1
        return deploy(service_id)

    monkeypatch.setattr(world.signals, "render_trigger_deploy", fail_the_swaps_deploy)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert len(swap_deploys) == 2
    assert "rolled back" not in outcome.actions and "overlap partial" in outcome.reason
    assert world.fake.get_secret(key).value.reveal() != "original"
    assert ("redeployed" in outcome.actions) == (outcome.status == "done") == retry_lands
    swap = window.dual_key.last_step(key)
    picked_up = any(
        r.get("action") == "post-dual-key" and r.get("step_id") == window.state.record_id(swap)
        for r in window.state.read_all()
    )
    assert picked_up == retry_lands
    assert bool(result["paused"]) == bool(world.switch["set"]) == (not retry_lands)


def test_a_deadline_cut_overlap_swap_retry_stops_without_the_kill_switch(world, monkeypatch):
    """Nothing read the retry: the next window's recovery finishes the unit, as after any cut write."""
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)
    registry["credentials"][0]["overlap"] = "partial"
    deploy = world.signals.render_trigger_deploy
    check_budget = window.Window._check_budget
    swap_deploys = []

    def fail_the_swaps_deploy(service_id):
        if window.dual_key.last_step(key)["action"] == "dual-key-swap":
            swap_deploys.append(service_id)
            pickup["deploy"] = False
        return deploy(service_id)

    def check(self):
        if len(swap_deploys) > 1:
            raise window.BudgetStop("window budget exhausted; resume pending rotation")
        check_budget(self)

    monkeypatch.setattr(world.signals, "render_trigger_deploy", fail_the_swaps_deploy)
    monkeypatch.setattr(window.Window, "_check_budget", check)
    result = world.run(registry=registry)
    [outcome] = result["outcomes"]
    assert len(swap_deploys) == 2 and outcome.status == "stopped"
    assert not result["paused"] and world.switch["set"] == 0


def test_a_halt_whose_kill_switch_write_fails_is_retried_and_reported(world, monkeypatch):
    registry, key, previous, pickup = daily_dual(world, monkeypatch, keep=None)
    registry["credentials"][0]["overlap"] = "partial"
    deploy = world.signals.render_trigger_deploy

    def fail_the_swaps_deploys(service_id):
        pickup["deploy"] = window.dual_key.last_step(key)["action"] != "dual-key-swap"
        return deploy(service_id)

    attempts = []

    def ssm_fails_once():
        attempts.append(1)
        if len(attempts) == 1:
            raise RotationError("ssm put-parameter failed")
        world.switch["set"] += 1

    monkeypatch.setattr(world.signals, "render_trigger_deploy", fail_the_swaps_deploys)
    monkeypatch.setattr(window, "set_kill_switch", ssm_fails_once)
    result = world.run(registry=registry)
    assert len(attempts) == 2 and world.switch["set"] == 1
    assert "swap cannot go back" in result["stopped"]


@pytest.mark.real_cutover
def test_a_next_run_consumer_yet_to_run_leaves_the_step_waiting_without_polling(
    world, monkeypatch
):
    """A scheduled job that runs after the window is no failure."""
    registry, key, previous, _ = daily_dual(world, monkeypatch, keep=None)
    evaluate = cutover.evaluate
    reads = []

    def with_a_daily_job(*args, **kwargs):
        reads.append(args[3])
        job = cutover.ConsumerStatus(
            "host-1 nightly-job", "next-run", cutover.Cutover.PENDING
        )
        return evaluate(*args, **kwargs) + [job]

    monkeypatch.setattr(cutover, "evaluate", with_a_daily_job)
    monkeypatch.setattr(window.time, "monotonic", Monotonic())
    result = window.run(world.ctx, from_document(registry), True, {**CONFIG, "deploy_timeout_s": 1200})
    [outcome] = result["outcomes"]
    assert (outcome.status, outcome.stop, outcome.actions) == ("waiting", False, ["stage"])
    assert result["stopped"] is None and world.switch["set"] == 0
    assert len(reads) == 1


def test_a_disabled_aws_key_is_deleted_on_the_usage_gate_alone(world, monkeypatch):
    fake_aws, registry = daily_aws(world, monkeypatch)
    for _ in range(2):
        world.run(registry=registry)
        world.clock.offset += timedelta(days=1)
    monkeypatch.setattr(
        cutover,
        "evaluate",
        lambda *args, **kwargs: [
            cutover.ConsumerStatus("laptops", "next-run", cutover.Cutover.PENDING)
        ],
    )
    [outcome] = world.run(registry=registry)["outcomes"]
    assert "revoked" in outcome.actions
    assert aws_test.OLD_ID not in fake_aws.keys


def test_a_deploy_after_the_first_sync_cuts_a_revoke_over_whatever_a_resync_did_later(
    world,
):
    credential = entry("served", "R3", ["prod:/vendors/served:KEY"])
    credential["soak"] = "10m"
    registry = {"credentials": [credential]}
    world.fake.put(Location.parse("prod:/vendors/served:KEY"), "old-value")
    first = {**prod_sync("/vendors/served", auto_redeploy=False)}
    first["last_synced_at"] = AFTER_WRITE.isoformat()
    world.fake.sync_list = [first]
    world.run(registry=registry)
    pending = state.pending_propagation("served")
    assert state.first_synced(pending) == {first["name"]: AFTER_WRITE}
