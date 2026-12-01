# SPDX-License-Identifier: FSL-1.1-ALv2
from unittest.mock import Mock

import pytest
import yaml

from freshkey import cutover, reach_map, registry
from freshkey.cutover import Cutover
from freshkey.model import Location
from freshkey.secret import RotationError
from freshkey.store import StoreRouter
from freshkey.stores.env_file import EnvFileStore
from freshkey.testing import from_document

from .test_cutover import VENDOR_LOC, PROPAGATED, ORDERS_REF, run, sync, world  # noqa: F401
from .test_cutover import credential as cutover_credential

pytestmark = pytest.mark.real_cutover

REACHING = ["heroku-orders-api", "render-orders-worker"]
STALE = f"reach map stale: re-render with `{reach_map.rerender()}`: "


def folders_seen(fake) -> dict[str, list[str]]:
    probe = cutover.Reach(fake, set())
    return {
        s["name"]: sorted(
            reach_map.folder_text(f)
            for f in probe.folders_seen((s["env"], s["folder"]))
        )
        for s in fake.syncs()
    }


def rendered(fake, seen, credentials=None, written=(VENDOR_LOC,), volatile=()) -> dict:
    """The map the reach derivation would render for the world, from the folders the live Reach saw."""
    syncs = {
        s["name"]: {**reach_map.sync_identity(s), "folders_seen": seen[s["name"]]}
        for s in fake.syncs()
    }
    folders = sorted(
        {f for s in syncs.values() for f in s["folders_seen"]}
        | {reach_map.folder_text((VENDOR_LOC.env, VENDOR_LOC.path))}
    )
    return {
        "syncs": syncs,
        "folders": {
            text: reach_map.folder_record(
                reach_map.parse_folder(text),
                fake.describe_folder(*reach_map.parse_folder(text)),
                set(written),
                set(volatile),
            )
            for text in folders
        },
        "written": sorted(str(loc) for loc in written),
        "credentials": credentials
        if credentials is not None
        else {"vendor": {str(VENDOR_LOC): REACHING, ORDERS_REF: REACHING}},
        "dependents": {
            text: sorted(
                str(loc) for loc in fake.reference_dependents(Location.parse(text))
            )
            for text in (str(VENDOR_LOC), ORDERS_REF)
        },
        "imports": {
            reach_map.folder_text(folder): [reach_map.folder_text(t) for t in targets]
            for folder, targets in fake.import_edges().items()
        },
    }


@pytest.fixture
def runner_map(world, tmp_path, monkeypatch):  # noqa: F811
    """Runner mode with a map rendered from the world as it stands, and value reads refused from then on, as for a
    runner identity without project-wide value read: a stale map stays stale because the live render fails."""
    path = tmp_path / "reach-map.yaml"
    monkeypatch.setattr(reach_map, "default_path", lambda: path)
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")
    fake, _ = world
    seen = folders_seen(fake)

    def write(**kwargs):
        path.write_text(yaml.safe_dump(rendered(fake, seen, **kwargs)))

    write()

    def refused(env, path):
        raise RotationError(f"runner may not list {env}:{path}")

    fake.list_folder = refused
    return write


CONSUMERS = [
    {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
    {"kind": "store-scope", "scope": "prod:/orders/worker", "pickup": "redeploy"},
]


def lines(statuses):
    return [s.line() for s in statuses]


def assert_stale(statuses, detail: str):
    assert statuses[0].consumer.startswith(
        f"Secret Syncs reaching the rotated value ({STALE}"
    ), statuses[0].consumer
    assert all(s.status is Cutover.UNKNOWN for s in statuses), lines(statuses)
    assert all(STALE in s.line() and detail in s.line() for s in statuses), lines(
        statuses
    )
    decision = cutover.gate(statuses, soak_elapsed=True)
    assert not decision.allowed
    assert decision.reason.startswith(
        f"not cut over: Secret Syncs reaching the rotated value ({STALE}"
    )


def test_a_matching_map_judges_every_consumer_as_the_live_reach_does(
    world,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    monkeypatch.delenv("FRESHKEY_HEADLESS", raising=False)
    live = lines(run(world, CONSUMERS))
    assert all("CUT_OVER" in line for line in live), live
    path = tmp_path / "reach-map.yaml"
    path.write_text(yaml.safe_dump(rendered(world[0], folders_seen(world[0]))))
    monkeypatch.setattr(reach_map, "default_path", lambda: path)
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")
    world[0].list_folder = None
    world[0].reference_dependents = Mock(
        side_effect=AssertionError("runner rendered a map that still matched")
    )
    assert lines(run(world, CONSUMERS)) == live
    world[0].reference_dependents.assert_not_called()


def test_the_map_pins_which_syncs_reach_and_the_live_list_gives_their_status(
    world,  # noqa: F811
    runner_map,
):
    fake, _ = world
    fake.sync_list[0] = {**fake.sync_list[0], "status": "failed"}
    statuses = {s.consumer: s for s in run(world, CONSUMERS)}
    assert statuses["prod:/orders"].status is Cutover.PENDING
    assert "sync heroku-orders-api failed" in statuses["prod:/orders"].line()
    assert statuses["prod:/orders/worker"].status is Cutover.CUT_OVER


@pytest.mark.parametrize(
    "drift,detail",
    [
        (
            lambda syncs: syncs.append(
                sync("render-new", "prod:/new", "render", {"serviceId": "srv-new"})
            ),
            "added: render-new; removed: none; changed: none",
        ),
        (
            lambda syncs: syncs.pop(0),
            "added: none; removed: heroku-orders-api; changed: none",
        ),
        (
            lambda syncs: syncs.__setitem__(
                1, {**syncs[1], "destination_config": {"serviceId": "srv-other"}}
            ),
            "added: none; removed: none; changed: render-orders-worker",
        ),
        (
            lambda syncs: syncs.__setitem__(2, {**syncs[2], "folder": "/orders"}),
            "added: none; removed: none; changed: render-storefront",
        ),
    ],
    ids=["added", "removed", "destination-changed", "folder-changed"],
)
def test_a_sync_set_that_drifted_from_the_map_blocks_every_folder_consumer(
    world,  # noqa: F811
    runner_map,
    drift,
    detail,
):
    fake, _ = world
    drift(fake.sync_list)
    assert_stale(run(world, CONSUMERS), detail)


def rotate(fake):
    """The window writing the rotated value again, so anything added earlier was added before the write."""
    fake.put(VENDOR_LOC, "rotated")


@pytest.mark.parametrize(
    "drift,detail",
    [
        (
            lambda fake: fake.put(
                Location.parse(ORDERS_REF), "${prod.vendors.vendor.VENDOR_KEY}"
            ),
            "folders changed since the render: prod:/orders (VENDOR_KEY changed)",
        ),
        (
            lambda fake: fake.folder_imports.__setitem__(
                ("prod", "/storefront"), [("prod", "/orders")]
            ),
            "folders changed since the render: prod:/storefront (imports changed)",
        ),
        (
            lambda fake: fake.delete(Location.parse(ORDERS_REF)),
            "folders changed since the render: prod:/orders (VENDOR_KEY removed)",
        ),
        (
            lambda fake: fake.delete(VENDOR_LOC),
            "folders changed since the render: prod:/vendors/vendor (VENDOR_KEY removed)",
        ),
        (
            lambda fake: fake.missing_folders.add(("prod", "/orders/worker")),
            "folders changed since the render: prod:/orders/worker (deleted)",
        ),
        (
            lambda fake: (
                fake.put(
                    Location.parse("prod:/shared:VENDOR_KEY"),
                    "${prod.vendors.vendor.VENDOR_KEY}",
                ),
                rotate(fake),
            ),
            "keys added before the last write: prod:/shared:VENDOR_KEY",
        ),
        (
            lambda fake: (
                fake.put(Location.parse("prod:/shared:LOOKS_UNRELATED"), "literal"),
                rotate(fake),
            ),
            "keys added before the last write: prod:/shared:LOOKS_UNRELATED",
        ),
    ],
    ids=[
        "dependent-version-bumped",
        "import-added",
        "dependent-removed",
        "rotated-key-removed",
        "folder-deleted",
        "reference-added-before-the-write",
        "literal-added-before-the-write",
    ],
)
def test_a_recorded_folder_that_could_route_the_value_unseen_blocks_every_folder_consumer(
    world,  # noqa: F811
    runner_map,
    drift,
    detail,
):
    fake, _ = world
    drift(fake)
    assert_stale(run(world, CONSUMERS), detail)


@pytest.mark.parametrize(
    "drift",
    [
        lambda fake: fake.put(
            Location.parse("prod:/orders:EXPORT_LINK_KEY"), "literal"
        ),
        lambda fake: fake.put(
            Location.parse("prod:/orders/worker:VENDOR_KEY"),
            "${prod.vendors.vendor.VENDOR_KEY}",
        ),
        lambda fake: fake.delete(Location.parse("prod:/orders:OTHER")),
        lambda fake: fake.put(Location.parse("prod:/orders:OTHER"), "changed"),
    ],
    ids=[
        "key-added-after-the-write",
        "reference-added-after-the-write",
        "unpinned-key-removed",
        "unowned-key-version-bumped",
    ],
)
def test_a_change_that_cannot_route_an_earlier_value_unseen_is_not_drift(
    world,  # noqa: F811
    runner_map,
    drift,
):
    """A key created after the last write hands out only the written value, which is all cutover waits for."""
    before = lines(run(world, CONSUMERS))
    drift(world[0])
    assert lines(run(world, CONSUMERS)) == before
    assert all("CUT_OVER" in line for line in before), before


def test_an_infisical_native_version_bump_is_written(
    world,  # noqa: F811
    runner_map,
):
    """The store's own rotation bumps its key; the derivation renders it as written, like the window's own keys."""
    fake, _ = world
    native = Location(VENDOR_LOC.env, VENDOR_LOC.path, "VENDOR_KEY_ROTATED")
    fake.put(native, "rk-1")
    runner_map(written=(VENDOR_LOC, native))
    before = lines(run(world, CONSUMERS))
    assert all("CUT_OVER" in line for line in before), before

    fake.put(native, "rk-2")
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, True) is None
    assert lines(run(world, CONSUMERS)) == before


def test_a_volatile_key_version_bump_or_removal_is_not_drift(
    world,  # noqa: F811
    runner_map,
):
    """An app rewrites a counter key on every deploy; that must not pause rotation."""
    fake, _ = world
    counter = Location(VENDOR_LOC.env, VENDOR_LOC.path, "COUNTER")
    fake.put(counter, "3")
    runner_map(volatile=(counter,))
    before = lines(run(world, CONSUMERS))
    assert all("CUT_OVER" in line for line in before), before

    fake.put(counter, "2")
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, True) is None
    assert lines(run(world, CONSUMERS)) == before

    fake.delete(counter)
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, True) is None


def test_a_new_key_is_judged_against_the_latest_write_of_every_rotated_location(
    world,  # noqa: F811
    runner_map,
):
    fake, signals = world
    server_ref = Location.parse(ORDERS_REF)
    runner_map(written=(VENDOR_LOC, server_ref))
    fake.put(Location.parse("prod:/shared:EARLIER"), "literal")
    fake.put(server_ref, "${prod.vendors.vendor.VENDOR_KEY}")

    def evaluate(rotated):
        return cutover.evaluate(
            cutover_credential(CONSUMERS), fake, signals, PROPAGATED, rotated
        )

    assert all("CUT_OVER" in line for line in lines(evaluate({VENDOR_LOC})))
    assert_stale(
        evaluate({VENDOR_LOC, server_ref}),
        "keys added before the last write: prod:/shared:EARLIER",
    )


def test_a_key_created_in_the_same_instant_as_the_write_is_stale(world, runner_map):  # noqa: F811
    fake, _ = world
    added = Location.parse("prod:/shared:SAME_INSTANT")
    fake.put(added, "literal")
    fake._created[added] = fake.secret_metadata(VENDOR_LOC)["updatedAt"]
    assert_stale(run(world, CONSUMERS), "keys added before the last write: prod:/shared:SAME_INSTANT")


def test_an_unreadable_write_time_is_stale(world, runner_map):  # noqa: F811
    fake, _ = world
    fake.put(Location.parse("prod:/shared:LATER"), "literal")
    fake.secret_metadata = Mock(side_effect=RotationError("Infisical GET returned 403"))
    assert_stale(
        run(world, CONSUMERS),
        "cannot read when the rotated value was written: Infisical GET returned 403",
    )


def test_a_map_recorded_by_an_older_render_is_stale(world, runner_map):  # noqa: F811
    data = yaml.safe_load(reach_map.default_path().read_text())
    data["folders"] = {text: "0" * 64 for text in data["folders"]}
    reach_map.default_path().write_text(yaml.safe_dump(data))
    assert_stale(run(world, CONSUMERS), "was recorded by an older reach map render")


@pytest.mark.parametrize(
    "credentials,detail",
    [
        ({}, "vendor is not in the map"),
        (
            {"vendor": {ORDERS_REF: REACHING}},
            f"vendor: {VENDOR_LOC} not in the map",
        ),
    ],
    ids=["credential-missing", "location-missing"],
)
def test_a_credential_or_location_missing_from_the_map_is_stale(
    world,  # noqa: F811
    runner_map,
    credentials,
    detail,
):
    runner_map(credentials=credentials)
    assert_stale(run(world, CONSUMERS), detail)


def test_no_map_on_disk_is_stale(world, runner_map):  # noqa: F811
    reach_map.default_path().unlink()
    assert_stale(run(world, CONSUMERS), "no reach map at")


def test_outside_runner_mode_the_map_is_not_read(world, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.delenv("FRESHKEY_HEADLESS", raising=False)
    monkeypatch.setattr(reach_map, "default_path", lambda: tmp_path / "missing.yaml")
    fake, _ = world
    fake.reference_dependents = Mock(wraps=fake.reference_dependents)
    assert all("CUT_OVER" in line for line in lines(run(world, CONSUMERS)))
    fake.reference_dependents.assert_called_once_with(VENDOR_LOC)


def assert_receivers_stale(statuses, detail: str):
    """Sync reach still checks out; the receiving-folder check names the staleness and blocks the gate."""
    [blocked] = [s for s in statuses if s.consumer.startswith("folders receiving")]
    assert blocked.status is Cutover.UNKNOWN
    assert STALE in blocked.line() and detail in blocked.line(), blocked.line()
    decision = cutover.gate(statuses, soak_elapsed=True)
    assert not decision.allowed and STALE in decision.reason


def test_an_import_changed_after_the_render_is_stale(world, runner_map):  # noqa: F811
    fake, _ = world
    fake.folder_imports[("prod", "/reports/adhoc")] = [("prod", "/orders")]
    runner_map()
    fake.folder_imports[("prod", "/reports/adhoc")] = [("prod", "/storefront")]
    assert_receivers_stale(
        run(world, CONSUMERS),
        "imports changed since the render: prod:/reports/adhoc",
    )


def test_a_rotated_location_without_rendered_dependents_is_stale(world, runner_map):  # noqa: F811
    data = yaml.safe_load(reach_map.default_path().read_text())
    del data["dependents"][str(VENDOR_LOC)]
    reach_map.default_path().write_text(yaml.safe_dump(data))
    assert_receivers_stale(
        run(world, CONSUMERS), f"{VENDOR_LOC} has no reference dependents in the map"
    )


def test_the_map_names_an_unnamed_receiving_folder_without_reading_values(
    world,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    fake, _ = world
    fake.put(
        Location.parse("prod:/notebooks:VENDOR_KEY"),
        "${prod.vendors.vendor.VENDOR_KEY}",
    )
    path = tmp_path / "reach-map.yaml"
    path.write_text(yaml.safe_dump(rendered(fake, folders_seen(fake))))
    monkeypatch.setattr(reach_map, "default_path", lambda: path)
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")
    fake.list_folder = None
    fake.reference_dependents = Mock(
        side_effect=AssertionError("runner called the user-only reverse tree")
    )
    statuses = run(world, CONSUMERS)
    assert [
        s.consumer for s in statuses if "not in the registry consumers" in s.consumer
    ] == [
        "prod:/notebooks (receives the rotated value through a reference or import, not in the registry consumers)"
    ]
    fake.reference_dependents.assert_not_called()
    assert not cutover.gate(statuses, soak_elapsed=True).allowed


STOREFRONT_KEY = Location.parse("prod:/storefront:STOREFRONT_KEY")
SETTING = Location.parse("prod:/storefront:SETTING")
STEPS = [("vendor", {VENDOR_LOC}), ("storefront", {STOREFRONT_KEY})]


@pytest.fixture
def two_credentials(world, runner_map):  # noqa: F811
    """`vendor` reaches /orders through two syncs; `storefront` lives in /storefront behind its own sync; neither reaches the other."""
    fake, _ = world
    fake.put(STOREFRONT_KEY, "storefront-value")
    fake.put(SETTING, "1")
    runner_map(
        credentials={
            "vendor": {str(VENDOR_LOC): REACHING, ORDERS_REF: REACHING},
            "storefront": {str(STOREFRONT_KEY): ["render-storefront"]},
        },
        written=(VENDOR_LOC, STOREFRONT_KEY),
    )
    return fake


def before_write(fake):
    outside = set()
    return cutover.reach_stale_before_write(fake, STEPS, outside), outside


def test_a_changed_folder_blocks_only_the_credential_it_reaches(two_credentials):
    fake = two_credentials
    fake.delete(STOREFRONT_KEY)
    details, outside = before_write(fake)
    assert details == [
        None,
        "folders changed since the render: prod:/storefront (STOREFRONT_KEY removed)",
    ]
    assert outside == {"prod:/storefront (STOREFRONT_KEY removed)"}


def test_a_version_change_blocks_only_the_credentials_whose_key_it_is(two_credentials):
    """An edit to a key that is no credential's location or dependent is noted, never blocking."""
    fake = two_credentials
    fake.put(SETTING, "2")
    fake.put(Location.parse(ORDERS_REF), "${prod.vendors.vendor.VENDOR_KEY}")
    details, outside = before_write(fake)
    assert details == [
        "folders changed since the render: prod:/orders (VENDOR_KEY changed)",
        None,
    ]
    assert outside == {"prod:/storefront (SETTING changed)", "prod:/orders (VENDOR_KEY changed)"}


def test_a_folder_feeding_a_credentials_syncs_blocks_it(two_credentials):
    fake = two_credentials
    fake.missing_folders.add(("prod", "/orders/worker"))
    details, outside = before_write(fake)
    assert details == [
        "folders changed since the render: prod:/orders/worker (deleted)",
        None,
    ]
    assert outside == {"prod:/orders/worker (deleted)"}


def test_a_key_added_where_only_reaching_syncs_read_warns_and_where_another_sync_reads_blocks(
    two_credentials,
):
    """/storefront is outside vendor's reach, and only storefront's own sync reads it; /shared feeds both credentials' syncs, so
    a new key there could hand either value to the other's sync."""
    fake = two_credentials
    fake.put(Location.parse("prod:/storefront:NEW"), "${STOREFRONT_KEY}")
    details, outside = before_write(fake)
    assert details == [None, None]
    assert outside == {"prod:/storefront:NEW added"}
    fake.put(Location.parse("prod:/shared:NEW"), "literal")
    details, outside = before_write(fake)
    assert details == ["keys added since the render: prod:/shared:NEW"] * 2
    assert outside == {"prod:/storefront:NEW added"}


@pytest.mark.parametrize("infisical_write", [True, False], ids=["cutover", "revoke"])
def test_verify_blocks_only_what_the_credential_reaches(
    world,  # noqa: F811
    two_credentials,
    infisical_write,
):
    fake = two_credentials
    before = lines(run(world, CONSUMERS))
    fake.delete(STOREFRONT_KEY)
    outside = set()
    assert (
        cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, infisical_write, outside)
        is None
    )
    assert outside == {"prod:/storefront (STOREFRONT_KEY removed)"}
    assert lines(run(world, CONSUMERS)) == before
    assert cutover.reach_stale_before(fake, "storefront", {STOREFRONT_KEY}, infisical_write) == (
        "folders changed since the render: prod:/storefront (STOREFRONT_KEY removed)"
    )

    fake.put(Location.parse(ORDERS_REF), "${prod.vendors.vendor.VENDOR_KEY}")
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, infisical_write) == (
        "folders changed since the render: prod:/orders (VENDOR_KEY changed)"
    )
    assert_stale(run(world, CONSUMERS), "prod:/orders (VENDOR_KEY changed)")


def test_a_folder_changed_in_one_reach_marks_only_that_credential_unreadable_in_the_batched_read(
    two_credentials,
):
    fake = two_credentials
    fake.delete(STOREFRONT_KEY)
    vendor, storefront = cutover.reaching_syncs_each(fake, STEPS)
    assert sorted(sync["name"] for sync, _ in vendor) == REACHING
    assert isinstance(storefront, reach_map.ReachMapStale)
    assert storefront.detail == "folders changed since the render: prod:/storefront (STOREFRONT_KEY removed)"


def test_a_folder_that_starts_importing_a_receiving_folder_is_in_reach(two_credentials):
    fake = two_credentials
    fake.folder_imports[("prod", "/storefront")] = [("prod", "/orders")]
    details, _ = before_write(fake)
    assert details == ["folders changed since the render: prod:/storefront (imports changed)"] * 2


def test_a_folder_a_receiving_folder_imports_is_in_reach(world, tmp_path, monkeypatch):  # noqa: F811
    fake, _ = world
    fake.put(Location.parse("prod:/shared:SETTING"), "1")
    fake.folder_imports[("prod", "/orders")] = [("prod", "/shared")]
    data = rendered(fake, folders_seen(fake), credentials={"vendor": {str(VENDOR_LOC): []}})
    data["folders"]["prod:/shared"] = reach_map.folder_record(
        ("prod", "/shared"), fake.describe_folder("prod", "/shared"), set()
    )
    mapped = reach_map.ReachMap(data)
    assert mapped.stale_before_write(fake, [("vendor", {VENDOR_LOC})]) == [None]
    fake.put(Location.parse("prod:/shared:SETTING"), "2")
    assert mapped.stale_before_write(fake, [("vendor", {VENDOR_LOC})]) == [
        "folders changed since the render: prod:/shared (SETTING changed)"
    ], "an import source does not receive the value, so a rewritten key there could be a new reference"
    fake.missing_folders.add(("prod", "/shared"))
    assert mapped.stale_before_write(fake, [("vendor", {VENDOR_LOC})]) == [
        "folders changed since the render: prod:/shared (deleted)"
    ]


def test_a_syncs_recorded_folder_is_in_reach_without_any_recorded_edge(world):  # noqa: F811
    fake, _ = world
    data = rendered(
        fake,
        folders_seen(fake),
        credentials={"vendor": {str(VENDOR_LOC): ["render-orders-worker"]}},
    )
    mapped = reach_map.ReachMap({**data, "dependents": {}, "imports": {}})
    fake.missing_folders.add(("prod", "/orders/worker"))
    assert mapped.stale_before_write(fake, [("vendor", {VENDOR_LOC})]) == [
        "folders changed since the render: prod:/orders/worker (deleted)"
    ]


def test_a_removed_or_changed_sync_blocks_only_the_credentials_using_it(two_credentials):
    fake = two_credentials
    storefront = fake.sync_list.pop(2)
    detail = "Secret Syncs added: none; removed: render-storefront; changed: none"
    details, outside = before_write(fake)
    assert details == [None, detail]
    assert outside == {detail}
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, False) is None

    fake.sync_list.append({**storefront, "destination_config": {"serviceId": "srv-other"}})
    details, _ = before_write(fake)
    assert details == [
        None,
        "Secret Syncs added: none; removed: none; changed: render-storefront",
    ]


def test_a_sync_moved_onto_a_folder_in_reach_blocks_that_credential_too(two_credentials):
    fake = two_credentials
    fake.sync_list[2] = {**fake.sync_list[2], "folder": "/orders"}
    detail = "Secret Syncs added: none; removed: none; changed: render-storefront"
    assert before_write(fake)[0] == [detail, detail]


def test_a_new_sync_on_a_recorded_folder_blocks_only_the_credentials_reaching_it(
    two_credentials,
):
    fake = two_credentials
    fake.sync_list.append(sync("render-new", "prod:/storefront", "render", {"serviceId": "n"}))
    detail = "Secret Syncs added: render-new; removed: none; changed: none"
    details, outside = before_write(fake)
    assert details == [None, detail]
    assert outside == {detail}


def test_a_new_sync_on_an_unrecorded_folder_blocks_every_credential(two_credentials):
    """Nothing recorded what that folder holds and the runner may not read it, so it may carry any rotated value."""
    fake = two_credentials
    fake.sync_list.append(sync("render-new", "prod:/new", "render", {"serviceId": "n"}))
    detail = "Secret Syncs added: render-new; removed: none; changed: none"
    assert before_write(fake) == ([detail, detail], set())


def test_a_new_sync_on_an_unrecorded_folder_only_warns_a_write_whose_old_value_stays_valid(
    two_credentials,
):
    fake = two_credentials
    fake.sync_list.append(sync("render-new", "prod:/new", "render", {"serviceId": "n"}))
    detail = "Secret Syncs added: render-new; removed: none; changed: none"
    outside = set()
    assert cutover.reach_stale_before_write(fake, STEPS, outside, {"vendor"}) == [
        None,
        detail,
    ]
    assert outside == {detail}
    assert cutover.reaching_syncs(fake, "vendor", {VENDOR_LOC}, old_stays_valid=True)
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, False) == detail
    with pytest.raises(reach_map.ReachMapStale):
        cutover.reaching_syncs(fake, "vendor", {VENDOR_LOC})

    fake.sync_list.append(sync("render-storefront-2", "prod:/storefront", "render", {"serviceId": "w"}))
    detail = "Secret Syncs added: render-new, render-storefront-2; removed: none; changed: none"
    assert cutover.reach_stale_before_write(fake, STEPS, set(), {"vendor", "storefront"}) == [
        None,
        detail,
    ]


@pytest.mark.parametrize(
    "drift",
    [
        lambda fake: fake.folder_imports.__setitem__(
            ("prod", "/reports/adhoc"), [("prod", "/storefront")]
        ),
        lambda fake: fake.missing_folders.add(("prod", "/reports/adhoc")),
    ],
    ids=["imports-changed", "deleted"],
)
def test_an_import_holder_outside_the_rotated_reach_does_not_block_its_receivers(
    world,  # noqa: F811
    runner_map,
    drift,
):
    fake, _ = world
    fake.put(Location.parse("prod:/reports/adhoc:SETTING"), "1")
    fake.put(Location.parse("prod:/other:SETTING"), "1")
    fake.folder_imports[("prod", "/reports/adhoc")] = [("prod", "/other")]
    runner_map()
    before = lines(run(world, CONSUMERS))
    drift(fake)
    assert lines(run(world, CONSUMERS)) == before


def test_a_stale_map_is_rendered_again_live_once_the_runner_may_read_values(world, runner_map):  # noqa: F811
    fake, _ = world
    fake.put(Location.parse("prod:/shared:NEW"), "literal")
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, True) == "keys added since the render: prod:/shared:NEW"
    del fake.list_folder
    assert cutover.reach_stale_before(fake, "vendor", {VENDOR_LOC}, True) is None
    live = reach_map.live()
    assert reach_map.ReachMap.load() is live
    assert "NEW" in live.folders["prod:/shared"]["keys"]
    assert live.credentials == reach_map.ReachMap.load(reach_map.default_path()).credentials


def test_a_missing_map_is_rendered_live_from_the_registry(world, runner_map, monkeypatch, tmp_path):  # noqa: F811
    fake, _ = world
    (tmp_path / "prod").mkdir()
    (tmp_path / "prod" / "orders.env").write_text("VENDOR_KEY=local\n")
    router = StoreRouter({"main": fake, "local": EnvFileStore(tmp_path, {"prod": "prod"})}, "main")
    entry = {
        "id": "vendor",
        "vendor": "vendor",
        "mechanism": "api",
        "locations": [str(VENDOR_LOC), ORDERS_REF, "local:prod:/orders:VENDOR_KEY"],
        "consumers": CONSUMERS,
        "copies_outside_store": [],
        "verify": "call the API",
        "cadence": "7d",
        "provider": {"module": "dual_key"},
        "window_enrolled": True,
    }
    monkeypatch.setattr(registry, "load", lambda: from_document({"credentials": [entry]}))
    reach_map.default_path().unlink()
    del fake.list_folder
    assert cutover.reach_stale_before(router, "vendor", {VENDOR_LOC}, True) is None
    live = reach_map.ReachMap.load()
    assert live is reach_map.live()
    assert live.credentials["vendor"] == {str(VENDOR_LOC): REACHING, ORDERS_REF: REACHING}
    assert live.written == {VENDOR_LOC}
