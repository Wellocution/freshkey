# SPDX-License-Identifier: FSL-1.1-ALv2
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import cutover, runner, shared_reads
from freshkey.consumers import render
from freshkey.cutover import Cutover, Deploy
from freshkey.model import Location
from freshkey.registry import ConsumerItem
from freshkey.secret import RotationError
from freshkey.store import StoreRouter
from freshkey.stores.env_file import EnvFileStore

from freshkey.testing import FakeSignals, FakeStore, consumer_items, from_entry

pytestmark = pytest.mark.real_cutover

PROPAGATED = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
VENDOR_LOC = Location.parse("prod:/vendors/vendor:VENDOR_KEY")
ORDERS_REF = "prod:/orders:VENDOR_KEY"


def at(minutes: float) -> datetime:
    return PROPAGATED + timedelta(minutes=minutes)


def iso(minutes: float) -> str:
    return f"{at(minutes):%Y-%m-%dT%H:%M:%S.%fZ}"


def sync(name, folder, destination, config, synced=1.0, status="succeeded", auto=True):
    env, path = folder.split(":", 1)
    return {
        "name": name,
        "env": env,
        "folder": path,
        "status": status,
        "last_synced_at": iso(synced),
        "destination": destination,
        "destination_config": config,
        "auto_redeploy": auto,
    }


@pytest.fixture
def world():
    """A vendor key referenced by /orders; /orders/worker imports /orders; /storefront reads nothing rotated; both
    /orders/worker and /storefront import /shared, which holds nothing rotated."""
    fake = FakeStore(
        {
            str(VENDOR_LOC): "new-value",
            ORDERS_REF: "${prod.vendors.vendor.VENDOR_KEY}",
            "prod:/orders:OTHER": "unrelated",
            "prod:/orders/worker:PORT": "8080",
            "prod:/storefront:STOREFRONT_ONLY": "unrelated",
            "prod:/shared:REGION": "us-east-1",
        }
    )
    fake.folder_imports[("prod", "/orders/worker")] = [("prod", "/orders"), ("prod", "/shared")]
    fake.folder_imports[("prod", "/storefront")] = [("prod", "/shared")]
    fake.sync_list = [
        sync(
            "heroku-orders-api",
            "prod:/orders",
            "heroku",
            {"appName": "orders-api"},
        ),
        sync(
            "render-orders-worker",
            "prod:/orders/worker",
            "render",
            {"serviceId": "srv-1"},
        ),
        sync("render-storefront", "prod:/storefront", "render", {"serviceId": "srv-storefront"}),
    ]
    signals = FakeSignals()
    signals.heroku["orders-api"] = Deploy("succeeded", at(1.5))
    signals.render["srv-1"] = Deploy("live", at(2))
    signals.render["srv-storefront"] = AssertionError(
        "a sync that does not reach the rotated value was checked"
    )
    return fake, signals


def credential(consumers, **extra):
    return from_entry(
        {
            "id": "vendor",
            "vendor": "vendor",
            "mechanism": "manual",
            "locations": [str(VENDOR_LOC), ORDERS_REF],
            "consumers": consumers,
            "copies_outside_store": [],
            "verify": "call the API",
            **extra,
        }
    )


def run(world, consumers, **extra):
    fake, signals = world
    return cutover.evaluate(
        credential(consumers, **extra), fake, signals, PROPAGATED, {VENDOR_LOC}
    )


def by_name(statuses):
    return {s.consumer: s for s in statuses}


def only(world, consumers, **extra):
    """The status of the one named consumer, leaving aside the world's reaching syncs it does not account for."""
    [item] = consumer_items(consumers)
    return by_name(run(world, consumers, **extra))[item.label]


def test_a_folder_consumer_is_judged_by_every_sync_that_reaches_it_through_references_and_imports(
    world,
):
    [status] = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    assert status.status is Cutover.CUT_OVER, status.line()
    assert len(status.evidence) == 2
    assert any("heroku-orders-api" in e for e in status.evidence)
    assert any("render-orders-worker" in e for e in status.evidence)


def test_an_embedded_reference_and_a_nested_import_also_reach(world):
    fake, signals = world
    fake.put(
        Location.parse(ORDERS_REF),
        "postgres://${prod.vendors.vendor.VENDOR_KEY}@host",
    )
    fake.put(Location.parse("prod:/orders/nested:X"), "x")
    fake.folder_imports[("prod", "/orders/nested")] = [
        ("prod", "/orders/worker")
    ]
    fake.sync_list.append(
        sync("render-nested", "prod:/orders/nested", "render", {"serviceId": "srv-n"})
    )
    signals.render["srv-n"] = Deploy("live", at(1))
    [status] = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    assert any("render-nested" in e for e in status.evidence), status.line()


@pytest.mark.parametrize(
    "change,expected",
    [
        (
            lambda f, s: f.sync_list.__setitem__(
                0, {**f.sync_list[0], "status": "failed"}
            ),
            Cutover.PENDING,
        ),
        (
            lambda f, s: f.sync_list.__setitem__(
                0, {**f.sync_list[0], "last_synced_at": iso(-5)}
            ),
            Cutover.PENDING,
        ),
        (
            lambda f, s: s.heroku.__setitem__(
                "orders-api", Deploy("succeeded", at(-60))
            ),
            Cutover.PENDING,
        ),
        (
            lambda f, s: s.heroku.__setitem__(
                "orders-api", Deploy("failed", at(2))
            ),
            Cutover.PENDING,
        ),
        (
            lambda f, s: s.render.__setitem__(
                "srv-1", Deploy("build_in_progress", at(2))
            ),
            Cutover.PENDING,
        ),
        (
            lambda f, s: s.render.__setitem__("srv-1", Deploy("live", at(-1))),
            Cutover.PENDING,
        ),
        (
            lambda f, s: s.render.__setitem__(
                "srv-1", RotationError("Render GET returned 500")
            ),
            Cutover.UNKNOWN,
        ),
        (
            lambda f, s: s.heroku.__setitem__(
                "orders-api", RotationError("heroku exited 1")
            ),
            Cutover.UNKNOWN,
        ),
    ],
    ids=[
        "sync-failed",
        "sync-before-propagate",
        "heroku-release-before-propagate",
        "heroku-release-failed",
        "render-deploy-building",
        "render-deploy-before-propagate",
        "render-fetch-fails",
        "heroku-fetch-fails",
    ],
)
def test_one_lagging_or_unreadable_destination_holds_the_consumer_back(
    world, change, expected
):
    change(*world)
    [status] = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    assert status.status is expected, status.line()


@pytest.mark.parametrize(
    "deployed,trigger,sync_change,expected",
    [
        (-1, "api", {}, Cutover.PENDING),
        (-1, "new_commit", {}, Cutover.PENDING),
        (1, "new_commit", {}, Cutover.PENDING),
        (1, "deploy_hook", {}, Cutover.PENDING),
        (1, None, {}, Cutover.PENDING),
        (1, "api", {}, Cutover.PENDING),
        (3, "new_commit", {}, Cutover.CUT_OVER),
        (3, "deploy_hook", {}, Cutover.CUT_OVER),
        (3, "api", {"status": "failed"}, Cutover.PENDING),
        (3, "api", {"last_synced_at": None}, Cutover.PENDING),
        (3, "api", {"last_synced_at": iso(-0.5)}, Cutover.PENDING),
    ],
    ids=[
        "api-deploy-before-write",
        "push-deploy-before-write",
        "push-deploy-between-write-and-sync",
        "hook-deploy-between-write-and-sync",
        "untagged-deploy-between-write-and-sync",
        "api-deploy-a-minute-before-sync",
        "push-deploy-after-sync",
        "hook-deploy-after-sync",
        "sync-failed",
        "sync-time-missing",
        "sync-before-write",
    ],
)
def test_render_auto_redeploy_needs_a_deploy_after_the_sync_or_its_own_api_deploy(
    world, deployed, trigger, sync_change, expected
):
    """Write at 0, sync stamped at 2: a non-API deploy created in between ran the environment the sync replaced."""
    fake, signals = world
    fake.sync_list[1] = {**fake.sync_list[1], "last_synced_at": iso(2), **sync_change}
    signals.render["srv-1"] = Deploy("live", at(deployed), trigger)
    [status] = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    assert status.status is expected, status.line()


@pytest.mark.parametrize(
    "seconds,trigger,expected",
    [
        (-0.4, "api", Cutover.CUT_OVER),
        (-29, "api", Cutover.CUT_OVER),
        (-30, "api", Cutover.PENDING),
    ],
)
def test_render_auto_redeploy_accepts_an_api_deploy_only_just_before_the_sync(
    seconds, trigger, expected
):
    s = sync("auto", "prod:/orders", "render", {"serviceId": "srv-1"}, synced=2)
    signals = FakeSignals()
    signals.render["srv-1"] = Deploy(
        "live", at(2) + timedelta(seconds=seconds), trigger
    )
    assert render.RENDER_SYNC_DEPLOY_LEAD == timedelta(seconds=30)
    assert cutover.sync_status(s, at(0), signals)[0] is expected


@pytest.mark.parametrize(
    "seconds,expected", [(0, Cutover.PENDING), (5, Cutover.CUT_OVER)]
)
def test_render_auto_redeploy_api_deploy_must_still_follow_the_write(seconds, expected):
    """Sync stamped 15 s after the write, so the lead reaches back past the write."""
    s = sync("auto", "prod:/orders", "render", {"serviceId": "srv-1"}, synced=0.25)
    signals = FakeSignals()
    signals.render["srv-1"] = Deploy("live", at(0) + timedelta(seconds=seconds), "api")
    assert cutover.sync_status(s, at(0), signals)[0] is expected


@pytest.mark.parametrize(
    "minutes,expected", [(0, Cutover.PENDING), (1, Cutover.CUT_OVER)]
)
def test_named_render_consumer_keeps_the_propagate_floor(minutes, expected):
    """No Render signal says when a named service's environment changed, so the propagate floor holds."""
    signals = FakeSignals()
    signals.render_names["orders-dashboard"] = "srv-e"
    signals.render["srv-e"] = Deploy("live", at(minutes), "new_commit")
    status, _ = cutover._spec_status(
        "render", "orders-dashboard", at(0), signals
    )
    assert status is expected


def test_a_reaching_sync_no_consumer_names_must_cut_over_too(world):
    fake, signals = world
    signals.render["srv-1"] = Deploy("live", at(-1))
    statuses = by_name(run(world, [{"kind": "store-scope", "scope": "prod:/orders/notify", "pickup": "sync-redeploy"}]))
    extras = [s for name, s in statuses.items() if name.startswith("sync ")]
    assert {s.consumer.split()[1] for s in extras} == {
        "heroku-orders-api",
        "render-orders-worker",
    }
    assert any(s.status is Cutover.PENDING for s in extras)
    assert not cutover.gate(list(statuses.values()), soak_elapsed=True).allowed


def test_people_and_hosts_without_a_signal_pass_only_after_the_soak(world):
    statuses = run(
        world,
        [
            {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
            {"kind": "store-scope", "scope": "prod:/reports/adhoc", "pickup": "next-run"},
            {"kind": "plain", "name": "developer machines", "pickup": "restart"},
        ],
    )
    named = by_name(statuses)
    for consumer in ("prod:/reports/adhoc", "developer machines"):
        assert (
            named[consumer].status is Cutover.UNKNOWN and named[consumer].soak_covered
        )
    inside_soak = cutover.gate(statuses, soak_elapsed=False)
    assert not inside_soak.allowed and inside_soak.waiting
    assert cutover.gate(statuses, soak_elapsed=True).allowed


@pytest.mark.parametrize(
    "consumers",
    [
        [{"kind": "store-scope", "scope": "prod:/reports", "pickup": "redeploy"}],
        [{"kind": "store-scope", "scope": "prod:/mobile", "pickup": "app-release"}],
        [{"kind": "plain", "name": "cloudflare worker orders-edge", "pickup": "redeploy"}],
        [{"kind": "plain", "name": "consumers not established", "pickup": "unknown"}],
    ],
    ids=[
        "folder-redeploy-without-sync",
        "app-release",
        "unmapped-named",
        "unknown-consumers",
    ],
)
def test_a_consumer_with_no_signal_that_is_not_a_person_blocks_even_after_the_soak(
    world, consumers
):
    status = only(world, consumers)
    assert status.status is Cutover.UNKNOWN and not status.soak_covered, status.line()
    assert not cutover.gate([status], soak_elapsed=True).allowed


def test_an_app_release_consumer_blocks_even_when_a_sync_reaches_its_folder(world):
    status = only(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "app-release"}])
    assert status.status is Cutover.UNKNOWN and not status.soak_covered


def test_a_sync_reach_failure_makes_every_folder_consumer_unknown(world):
    fake, _ = world

    def denied(env, path):
        raise RotationError("Infisical GET /api/v3/secrets/raw returned 403")

    fake.list_folder = denied
    statuses = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    assert [s.status for s in statuses] == [Cutover.UNKNOWN, Cutover.UNKNOWN]
    assert not any(s.soak_covered for s in statuses)
    assert all("403" in s.line() for s in statuses)


def test_an_unreadable_sync_reach_blocks_even_when_every_named_consumer_cut_over(
    world,
):
    fake, signals = world
    signals.render_names["orders-search"] = "srv-p"
    signals.render["srv-p"] = Deploy("live", at(3))

    def denied(env, path):
        raise RotationError("Infisical GET /api/v3/secrets/raw returned 403")

    fake.list_folder = denied
    statuses = run(
        world,
        [
            {"kind": "render", "service": "orders-search", "pickup": "redeploy"},
            {"kind": "plain", "name": "support laptops", "pickup": "next-run"},
        ],
    )
    decision = cutover.gate(statuses, soak_elapsed=True)
    assert decision.allowed is False
    assert decision.reason.startswith(
        "not cut over: Secret Syncs reaching the rotated value (Infisical GET /api/v3/secrets/raw returned 403): UNKNOWN"
    )


def test_named_consumers_map_to_their_deploy_signal(world):
    _, signals = world
    signals.render_names["orders-search"] = "srv-p"
    signals.render["srv-p"] = Deploy("live", at(3))
    signals.modal["orders_app"] = at(4)
    signals.cloud_run["invoices"] = {"invoices-00287": at(5)}
    signals.cloud_run["orders-app"] = {"orders-app-00012": at(5)}
    signals.workflows["deploy-app.yml"] = [at(-30), at(6)]
    signals.heroku["orders-api"] = Deploy("succeeded", at(7))
    statuses = run(
        world,
        [
            {"kind": "render", "service": "orders-search", "pickup": "redeploy"},
            {"kind": "modal", "app": "orders_app", "pickup": "redeploy"},
            {"kind": "cloud_run", "service": "invoices", "pickup": "redeploy"},
            {"kind": "cloud_run", "service": "orders-app", "name": "gcp cloud run orders-app", "pickup": "redeploy"},
            {"kind": "github-workflow", "workflow": "deploy-app.yml", "name": "github:deploy-app.yml (reads it with infisical secrets get)", "pickup": "next-run"},
            {"kind": "heroku", "app": "orders-api", "scheduler": True, "pickup": "sync-redeploy"},
        ],
    )
    cut = {s.consumer: s.status for s in statuses if not s.consumer.startswith("sync ")}
    assert set(cut.values()) == {Cutover.CUT_OVER}, [s.line() for s in statuses]


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.modal.__setitem__("app-a", at(-10)),
        lambda s: s.modal.__setitem__("app-a", None),
        lambda s: s.workflows.__setitem__("release-storefront.yml", [at(-10)]),
        lambda s: s.cloud_run.__setitem__(
            "partner-app", {"partner-app-00009": at(5), "partner-app-00008": at(-10)}
        ),
    ],
    ids=[
        "modal-deployed-before",
        "modal-never-deployed",
        "no-run-after-propagate",
        "old-revision-still-serving",
    ],
)
def test_a_deploy_before_propagate_is_pending(world, change):
    _, signals = world
    signals.modal.update({"app-a": at(3), "invoices": at(3)})
    signals.workflows["release-storefront.yml"] = [at(3)]
    signals.cloud_run["partner-app"] = {"partner-app-00009": at(5)}
    consumers = [
        {
            "kind": "plain",
            "name": "modal-batch-apps",
            "pickup": "redeploy",
            "signals": [{"kind": "modal", "app": "app-a"}, {"kind": "modal", "app": "invoices"}],
        },
        {
            "kind": "github-workflow",
            "workflow": "release-storefront.yml",
            "name": "github:release-storefront.yml (reads it with infisical secrets get)",
            "pickup": "next-run",
        },
        {"kind": "cloud_run", "service": "partner-app", "pickup": "redeploy"},
    ]

    def named():
        return [by_name(run(world, consumers))[item.label] for item in consumer_items(consumers)]

    assert {s.status for s in named()} == {Cutover.CUT_OVER}
    change(signals)
    statuses = named()
    assert Cutover.PENDING in {s.status for s in statuses}, [s.line() for s in statuses]


def test_cloud_run_with_a_secret_manager_copy_waits_for_the_copy_and_then_a_revision(
    world,
):
    _, signals = world
    consumers = [
        {
            "kind": "cloud_run",
            "service": "partner-app",
            "pickup": "redeploy",
            "signals": [{"kind": "cloud_run", "service": "partner-app", "secret": "PARTNER_CLIENT_SECRET"}],
        }
    ]
    signals.secret_manager["PARTNER_CLIENT_SECRET"] = at(-100)
    signals.cloud_run["partner-app"] = {"partner-app-00009": at(5)}
    status = only(world, consumers)
    assert (
        status.status is Cutover.PENDING
        and "no version after propagate" in status.line()
    )

    signals.secret_manager["PARTNER_CLIENT_SECRET"] = at(10)
    status = only(world, consumers)
    assert status.status is Cutover.PENDING and "predate" in status.line()

    signals.cloud_run["partner-app"] = {"partner-app-00010": at(11)}
    status = only(world, consumers)
    assert status.status is Cutover.CUT_OVER


def test_one_cutover_read_fetches_an_identical_deploy_read_once(world, monkeypatch):
    _, signals = world
    fetched = []

    def modal(app):
        return shared_reads.read(("modal", app), lambda: fetched.append(app) or at(3))

    monkeypatch.setattr(signals, "modal_latest_deploy", modal)
    signals_twice = [{"kind": "modal", "app": "app-a"}, {"kind": "modal", "app": "app-a"}]
    consumers = [
        {"kind": "plain", "name": name, "pickup": "redeploy", "signals": signals_twice}
        for name in ("modal-batch-apps", "modal-app-a")
    ]
    statuses = by_name(run(world, consumers))
    assert {statuses[item.label].status for item in consumer_items(consumers)} == {Cutover.CUT_OVER}
    assert fetched == ["app-a"]
    run(world, consumers)
    assert fetched == ["app-a", "app-a"]


def test_a_cutover_reads_checks_run_up_to_check_workers_at_once_across_consumers(
    world, monkeypatch
):
    _, signals = world
    apps = [f"app-{n}" for n in range(cutover.CHECK_WORKERS + 1)]
    first_six = threading.Barrier(cutover.CHECK_WORKERS, timeout=5)
    extra_started = threading.Event()
    lock, arrived, running, peak = threading.Lock(), [0], [0], [0]

    def modal(app):
        with lock:
            arrived[0] += 1
            first = arrived[0] <= cutover.CHECK_WORKERS
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        if first:
            first_six.wait()
            # Held until a check beyond the cap starts, or briefly when the cap keeps it out.
            extra_started.wait(0.5)
        else:
            extra_started.set()
        with lock:
            running[0] -= 1
        return at(3)

    monkeypatch.setattr(signals, "modal_latest_deploy", modal)
    consumers = [
        {"kind": "plain", "name": name, "pickup": "redeploy", "signals": [{"kind": "modal", "app": app} for app in group]}
        for name, group in (("modal-batch-apps", apps[:3]), ("modal-app-a", apps[3:]))
    ]
    statuses = by_name(run(world, consumers))
    assert {statuses[item.label].status for item in consumer_items(consumers)} == {Cutover.CUT_OVER}
    assert peak[0] == cutover.CHECK_WORKERS


def test_a_signal_failure_is_never_cut_over(world):
    _, signals = world
    signals.modal["app-a"] = ValueError("Invalid isoformat string: 'yesterday'")
    status = only(
        world,
        [
            {"kind": "plain", "name": "modal-batch-apps", "pickup": "redeploy", "signals": [{"kind": "modal", "app": "app-a"}]},
        ],
    )
    assert status.status is Cutover.UNKNOWN and "signal failed" in status.line()


def test_the_gate_refuses_an_entry_with_no_consumers():
    assert not cutover.gate([], soak_elapsed=True).allowed


@pytest.mark.parametrize("deployed", [2, 3])
def test_coalesced_render_gate_requires_deploy_after_last_propagate_and_sync(deployed):
    s = sync(
        "batched",
        "prod:/orders",
        "render",
        {"serviceId": "srv-1"},
        synced=2,
        auto=False,
    )
    signals = FakeSignals()
    signals.render["srv-1"] = Deploy("live", at(deployed))
    status, _ = cutover.sync_status(s, at(1), signals)
    assert (status is Cutover.CUT_OVER) == (deployed > 2)


def test_later_propagate_invalidates_previously_successful_coalesced_deploy():
    s = sync(
        "batched",
        "prod:/orders",
        "render",
        {"serviceId": "srv-1"},
        synced=2,
        auto=False,
    )
    signals = FakeSignals()
    signals.render["srv-1"] = Deploy("live", at(3))
    assert cutover.sync_status(s, at(1), signals)[0] is Cutover.CUT_OVER
    assert cutover.sync_status(s, at(4), signals)[0] is Cutover.PENDING
    s["last_synced_at"] = iso(5)
    assert cutover.sync_status(s, at(4), signals)[0] is Cutover.PENDING
    signals.render["srv-1"] = Deploy("live", at(6))
    assert cutover.sync_status(s, at(4), signals)[0] is Cutover.CUT_OVER


def test_a_revoke_floors_a_render_deploy_at_the_sync_that_first_delivered_the_value():
    s = sync(
        "batched",
        "prod:/orders",
        "render",
        {"serviceId": "srv-1"},
        synced=5,
        auto=False,
    )
    signals = FakeSignals()
    signals.render["srv-1"] = Deploy("live", at(3))
    assert cutover.sync_status(s, at(1), signals)[0] is Cutover.PENDING
    assert (
        cutover.sync_status(s, at(1), signals, first_synced=at(2))[0]
        is Cutover.CUT_OVER
    )
    signals.render["srv-1"] = Deploy("live", at(1))
    assert (
        cutover.sync_status(s, at(1), signals, first_synced=at(2))[0]
        is Cutover.PENDING
    )


def test_a_sync_that_references_only_an_unwritten_key_of_the_rotated_folder_is_not_reached(
    world,
):
    fake, _ = world
    host = "prod:/vendors/vendor:VENDOR_HOST"
    fake.put(Location.parse(host), "api.vendor.example")
    fake.put(
        Location.parse("prod:/reports/dashboard:VENDOR_HOST"),
        "${prod.vendors.vendor.VENDOR_HOST}",
    )
    fake.sync_list.append(
        sync(
            "render-reports-dashboard",
            "prod:/reports/dashboard",
            "render",
            {"serviceId": "srv-b"},
        )
    )
    pending = {"prior": {str(VENDOR_LOC): {}, host: {}}, "new_versions": {str(VENDOR_LOC): 2}}
    rotated = runner.rotated_set(credential([]), pending)
    assert rotated == {VENDOR_LOC}
    names = {s["name"] for s, _ in cutover.reaching_syncs(fake, "vendor", rotated)}
    assert "render-reports-dashboard" not in names and "render-orders-worker" in names


def test_a_sync_that_includes_subfolders_reaches_a_value_beneath_its_folder(world):
    fake, _ = world
    parent = sync("render-vendors", "prod:/vendors", "render", {"serviceId": "srv-c"})
    fake.sync_list += [parent, {**parent, "name": "render-vendors-deep", "subfolders": True}]
    names = {s["name"] for s, _ in cutover.reaching_syncs(fake, "vendor", {VENDOR_LOC})}
    assert "render-vendors-deep" in names and "render-vendors" not in names


UNNAMED = "receives the rotated value through a reference or import, not in the registry consumers"
NOTEBOOKS_REF = Location.parse("prod:/notebooks:VENDOR_KEY")


def unnamed(statuses) -> list[str]:
    return [s.consumer.split(" ")[0] for s in statuses if UNNAMED in s.consumer]


@pytest.mark.parametrize(
    "location,value",
    [
        (NOTEBOOKS_REF, "${prod.vendors.vendor.VENDOR_KEY}"),
        (NOTEBOOKS_REF, "${prod.orders.VENDOR_KEY}"),
        (NOTEBOOKS_REF, "https://user:${prod.vendors.vendor.VENDOR_KEY}@host"),
    ],
    ids=["direct", "through-another-reference", "embedded"],
)
def test_a_folder_that_references_the_rotated_value_but_is_not_a_consumer_blocks(
    world, location, value
):
    world[0].put(location, value)
    statuses = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    assert unnamed(statuses) == ["prod:/notebooks"]
    decision = cutover.gate(statuses, soak_elapsed=True)
    assert not decision.allowed
    assert "prod:/notebooks" in decision.reason


def test_naming_the_referencing_folder_as_a_consumer_clears_it(world):
    world[0].put(NOTEBOOKS_REF, "${prod.vendors.vendor.VENDOR_KEY}")
    statuses = run(
        world, [
            {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
            {"kind": "store-scope", "scope": "prod:/notebooks", "pickup": "next-run"},
        ]
    )
    assert unnamed(statuses) == []
    assert cutover.gate(statuses, soak_elapsed=True).allowed


def test_a_folder_importing_a_receiving_folder_must_be_named_too(world):
    fake, _ = world
    fake.put(NOTEBOOKS_REF, "${prod.vendors.vendor.VENDOR_KEY}")
    fake.put(Location.parse("prod:/notebooks/sub:OWN"), "unrelated")
    fake.folder_imports[("prod", "/notebooks/sub")] = [("prod", "/notebooks")]
    statuses = run(
        world, [
            {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
            {"kind": "store-scope", "scope": "prod:/notebooks", "pickup": "next-run"},
        ]
    )
    assert unnamed(statuses) == ["prod:/notebooks/sub"]


def test_a_secondary_store_location_receives_only_its_own_folder(world, tmp_path):
    fake, _ = world
    (tmp_path / "prod").mkdir()
    (tmp_path / "prod" / "orders.env").write_text("VENDOR_KEY=local\n")
    router = StoreRouter({"main": fake, "local": EnvFileStore(tmp_path, {"prod": "prod"})}, "main")
    local = Location("prod", "/orders", "VENDOR_KEY", "local")
    assert cutover.receiving_folders(router, {local}) == {("prod", "/orders")}
    assert cutover.reaching_syncs(router, "vendor", {local}) == []
    assert ("prod", "/orders/worker") in cutover.receiving_folders(router, {VENDOR_LOC, local})


@pytest.mark.parametrize("by", ["location", "consumer scope"])
def test_the_same_path_in_a_secondary_store_does_not_account_for_a_topology_folder(world, tmp_path, by):
    fake, _ = world
    (tmp_path / "prod").mkdir()
    (tmp_path / "prod" / "orders.env").write_text("VENDOR_KEY=local\n")
    router = StoreRouter({"main": fake, "local": EnvFileStore(tmp_path, {"prod": "prod"})}, "main")
    local = Location("prod", "/orders", "VENDOR_KEY", "local")
    entry = replace(credential([]), locations=[VENDOR_LOC, local] if by == "location" else [VENDOR_LOC])
    if by == "consumer scope":
        entry = replace(entry, consumers=[ConsumerItem("store-scope", "restart", {"scope": "local:prod:/orders"})])
    statuses = cutover.unnamed_receivers(entry, router, {VENDOR_LOC}, [])
    assert "prod:/orders" in unnamed(statuses)


def test_a_default_store_sync_does_not_prove_cutover_for_a_secondary_store_scope(world, tmp_path):
    fake, signals = world
    (tmp_path / "prod").mkdir()
    (tmp_path / "prod" / "orders.env").write_text("VENDOR_KEY=local\n")
    router = StoreRouter({"main": fake, "local": EnvFileStore(tmp_path, {"prod": "prod"})}, "main")
    scope = ConsumerItem("store-scope", "sync-redeploy", {"scope": "local:prod:/orders"})
    statuses = cutover.evaluate(replace(credential([]), consumers=[scope]), router, signals, PROPAGATED, {VENDOR_LOC})
    [local] = [s for s in statuses if s.consumer == scope.label]
    assert local.status is Cutover.UNKNOWN, local.line()
    assert not cutover.gate(statuses, soak_elapsed=True).allowed


def test_unreadable_reference_dependents_block(world, monkeypatch):
    fake, _ = world

    def refused(location):
        raise RotationError("Infisical GET reference-dependency-tree returned 403")

    monkeypatch.setattr(fake, "reference_dependents", refused, raising=False)
    statuses = run(world, [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}])
    [blocked] = [s for s in statuses if s.consumer.startswith("folders receiving")]
    assert blocked.status is Cutover.UNKNOWN and "403" in blocked.line()
    assert not cutover.gate(statuses, soak_elapsed=True).allowed


@pytest.mark.parametrize(
    "deployed,expected",
    [(0, Cutover.PENDING), (1, Cutover.CUT_OVER)],
)
def test_import_checks_each_receiving_source_time(world, deployed, expected):
    fake, signals = world
    dev = Location.parse("dev:/vendors/vendor:VENDOR_KEY")
    fake.put(dev, "new-dev")
    # A prod folder can read dev; its environment is not the credential's source.
    fake.put(Location.parse("prod:/cross:KEY"), "${dev.vendors.vendor.VENDOR_KEY}")
    fake.folder_imports[("staging", "/imported")] = [("prod", "/cross")]
    fake.sync_list.append(sync("cross", "prod:/cross", "github", {}, synced=3))
    signals.modal["prod-app"] = at(deployed)
    signals.modal["cross-app"] = at(1)
    signals.modal["unscoped"] = at(1)
    cred = credential(
        [
            {"kind": "store-scope", "scope": "prod:/orders", "name": "prod:/orders (Modal prod)", "pickup": "redeploy", "signals": [{"kind": "modal", "app": "prod-app"}]},
            {"kind": "store-scope", "scope": "prod:/cross", "pickup": "redeploy", "signals": [{"kind": "modal", "app": "cross-app"}]},
            {"kind": "store-scope", "scope": "staging:/imported", "pickup": "redeploy", "signals": [{"kind": "modal", "app": "cross-app"}]},
            {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
            {"kind": "modal", "app": "unscoped", "pickup": "redeploy"},
        ],
    )
    statuses = by_name(
        cutover.evaluate(
            cred, fake, signals, at(2), {VENDOR_LOC, dev}, {VENDOR_LOC: at(0), dev: at(2)}
        )
    )
    assert statuses["prod:/orders"].status is Cutover.CUT_OVER
    assert statuses["prod:/orders (Modal prod)"].status is expected
    assert statuses["prod:/cross"].status is Cutover.PENDING
    assert statuses["staging:/imported"].status is Cutover.PENDING
    assert statuses["modal unscoped"].status is Cutover.PENDING


def test_import_unattributed_sync_uses_source_time(world):
    fake, signals = world
    statuses = cutover.evaluate(
        credential([{"kind": "plain", "name": "person", "pickup": "next-run"}]), fake, signals, at(5), {VENDOR_LOC}, {VENDOR_LOC: at(0)}
    )
    syncs = [s for s in statuses if s.consumer.startswith("sync ")]
    assert len(syncs) == 2
    assert all(s.status is Cutover.CUT_OVER for s in syncs)


def test_import_source_reach_failure_blocks(world, monkeypatch):
    fake, signals = world

    def fail(*args):
        raise RotationError("unreadable")

    monkeypatch.setattr(cutover, "receiving_folders", fail)
    statuses = cutover.evaluate(
        credential([{"kind": "plain", "name": "person", "pickup": "next-run"}]), fake, signals, at(5), {VENDOR_LOC}, {VENDOR_LOC: at(0)}
    )
    assert not cutover.gate(statuses, soak_elapsed=True).allowed
    assert statuses[0].status is Cutover.UNKNOWN


def test_import_folder_reading_two_sources_uses_the_later_write(world):
    fake, signals = world
    dev = Location.parse("dev:/vendors/vendor:VENDOR_KEY")
    fake.put(dev, "new-dev")
    fake.put(
        Location.parse("prod:/orders:DEV_KEY"), "${dev.vendors.vendor.VENDOR_KEY}"
    )
    statuses = cutover.evaluate(
        credential([{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}]),
        fake,
        signals,
        at(2),
        {VENDOR_LOC, dev},
        {VENDOR_LOC: at(0), dev: at(2)},
    )
    assert by_name(statuses)["prod:/orders"].status is Cutover.PENDING


def test_import_missing_source_timestamp_uses_global_floor(world):
    fake, signals = world
    dev = Location.parse("dev:/vendors/vendor:VENDOR_KEY")
    fake.put(dev, "new-dev")
    fake.put(
        Location.parse("prod:/orders:DEV_KEY"), "${dev.vendors.vendor.VENDOR_KEY}"
    )
    statuses = cutover.evaluate(
        credential([{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}]),
        fake,
        signals,
        at(2),
        {VENDOR_LOC, dev},
        {VENDOR_LOC: at(0)},
    )
    assert by_name(statuses)["prod:/orders"].status is Cutover.PENDING


VENDOR_PREVIOUS = Location.parse("prod:/vendors/vendor:VENDOR_KEY_PREVIOUS")


@pytest.mark.parametrize(
    "case, bound_kind, soak_covered",
    [
        ("receives-none", None, False),
        ("receives-staged", None, True),
        ("receiving-unreadable", None, True),
        ("bound-to-staged", "modal-redeploy", True),
        ("bound-to-staged", "cloud-run-revision", False),
    ],
)
def test_a_store_reader_that_receives_none_of_the_step_writes_is_cut_over(
    world, monkeypatch, case, bound_kind, soak_covered
):
    fake, signals = world
    fake.put(VENDOR_PREVIOUS, "")
    fake.put(Location.parse("prod:/reports:OWN"), "unrelated")
    if case == "receives-staged":
        fake.put(Location.parse("prod:/reports:VENDOR_KEY_PREVIOUS"), "${prod.vendors.vendor.VENDOR_KEY_PREVIOUS}")
    if case == "receiving-unreadable":
        receiving = cutover.receiving_folders

        def unreadable(infisical, rotated):
            if rotated == {VENDOR_PREVIOUS}:
                raise RotationError("Infisical returned 403")
            return receiving(infisical, rotated)

        monkeypatch.setattr(cutover, "receiving_folders", unreadable)
    if bound_kind:
        monkeypatch.setattr(
            "freshkey.pickup.targets", lambda credential: [{"kind": bound_kind, "sources": [str(VENDOR_PREVIOUS)]}]
        )
    statuses = cutover.evaluate(
        credential(
            [
                {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
                {"kind": "store-scope", "scope": "prod:/reports", "pickup": "next-run"},
            ]
        ),
        fake,
        signals,
        PROPAGATED,
        {VENDOR_LOC, VENDOR_PREVIOUS},
        written={VENDOR_PREVIOUS},
    )
    reader = by_name(statuses)["prod:/reports"]
    assert reader.soak_covered is soak_covered, reader.line()
    assert (reader.status is Cutover.CUT_OVER) is not soak_covered
    assert cutover.gate(statuses, soak_elapsed=False).allowed is not soak_covered
