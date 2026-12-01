# SPDX-License-Identifier: FSL-1.1-ALv2
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from freshkey.cutover import Deploy
from freshkey.dual_key import (
    attempt,
    current_locations,
    next_commands,
    plan,
    previous_of,
    run,
)
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.secret import RotationError, Secret, WrittenError

from freshkey import state

from freshkey.testing import FakeSignals, FakeStore, from_entry

pytestmark = pytest.mark.real_cutover

CURRENT = Location("prod", "/orders", "SESSION_KEY")
PREVIOUS = Location("prod", "/orders", "SESSION_KEY_PREVIOUS")
OLD = "old-session-secret-value"


def credential(consumers=None, **fields):
    if fields.get("keep_previous") == 1:
        fields.setdefault("provider", {"minimum_previous_hours": 24})
    return from_entry(
        {
            "id": "orders/session",
            "vendor": "internal",
            "mechanism": "manual",
            "locations": [str(CURRENT), str(PREVIOUS)],
            "consumers": consumers or [{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
            "verify": "sign in",
            "soak": "7d",
            **fields,
        }
    )


START = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


class Clock:
    """One clock for the gate and the journal, so a step's ts and later deploys are ordered as in real life."""

    def __init__(self):
        self.offset = timedelta(0)

    def __call__(self):
        return START + self.offset


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    shared = Clock()

    class JournalTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return shared()

    monkeypatch.setattr(state, "datetime", JournalTime)
    return shared


def world(clock, previous=""):
    fake = FakeStore({str(CURRENT): OLD, str(PREVIOUS): previous})
    fake.sync_list = [
        {
            "name": "heroku-orders-api",
            "env": "prod",
            "folder": "/orders",
            "status": "succeeded",
            "last_synced_at": None,
            "destination": "heroku",
            "destination_config": {"appName": "orders-api"},
            "auto_redeploy": False,
        }
    ]
    signals = FakeSignals()
    return (
        fake,
        signals,
        Context(store=fake, interactive=False, now=clock, signals=signals),
    )


def picked_up(fake, signals, clock, step_ts):
    """The sync and a Heroku release land a minute after the journaled step; the operator comes back an hour later."""
    later = datetime.fromisoformat(step_ts) + timedelta(minutes=1)
    fake.sync_list[0] = {**fake.sync_list[0], "last_synced_at": later.isoformat()}
    signals.heroku["orders-api"] = Deploy("succeeded", later)
    clock.offset += timedelta(hours=1)


def last_ts():
    return state.read_all()[-1]["ts"]


def value(fake, location):
    return fake.get_secret(location).value.reveal()


def test_full_rotation_keeps_both_values_accepted_at_every_step(state_dir, clock):
    fake, signals, ctx = world(clock)

    run(ctx, credential(), "stage", CURRENT, execute=True)
    new = value(fake, PREVIOUS)
    assert value(fake, CURRENT) == OLD
    assert len(new) >= 64 and new != OLD
    picked_up(fake, signals, clock, last_ts())

    held = credential(hold="activation pending")
    run(ctx, held, "swap", CURRENT, execute=True)
    assert (value(fake, CURRENT), value(fake, PREVIOUS)) == (new, OLD)
    swap_batch = json.loads(fake.batches[-1].body)
    assert {s["secretKey"] for s in swap_batch["secrets"]} == {
        "SESSION_KEY",
        "SESSION_KEY_PREVIOUS",
    }
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=8)

    run(ctx, held, "clear", CURRENT, execute=True)
    assert (value(fake, CURRENT), value(fake, PREVIOUS)) == (new, "")
    assert len(fake.batches) == 3
    journal = Path(state.journal_target()).read_text()
    assert [
        json.loads(line)["action"]
        for line in journal.splitlines()
        if json.loads(line)["action"].startswith("dual-key-")
    ] == [
        "dual-key-stage",
        "dual-key-swap",
        "dual-key-clear",
    ]
    assert OLD not in journal and new not in journal


def test_swap_waits_until_every_consumer_picked_up_the_stage(state_dir, clock):
    fake, signals, ctx = world(clock)
    run(ctx, credential(), "stage", CURRENT, execute=True)
    signals.heroku["orders-api"] = Deploy(
        "succeeded", datetime.fromisoformat(last_ts()) - timedelta(hours=1)
    )
    with pytest.raises(
        RotationError, match="swap refused: not cut over: prod:/orders: PENDING"
    ):
        run(ctx, credential(), "swap", CURRENT, execute=True)
    assert len(fake.batches) == 1

    picked_up(fake, signals, clock, last_ts())
    run(ctx, credential(), "swap", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == OLD


def test_clear_waits_out_the_soak_after_the_swap_even_when_everyone_cut_over(
    state_dir, clock
):
    fake, signals, ctx = world(clock)
    run(ctx, credential(), "stage", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, credential(), "swap", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=6)
    with pytest.raises(RotationError, match="clear refused: soak not over"):
        run(ctx, credential(), "clear", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == OLD


def test_clear_waits_for_every_consumer_to_pick_up_the_swap(state_dir, clock):
    fake, signals, ctx = world(clock)
    run(ctx, credential(), "stage", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, credential(), "swap", CURRENT, execute=True)
    clock.offset += timedelta(days=8)
    with pytest.raises(
        RotationError, match="clear refused: not cut over: prod:/orders: PENDING"
    ):
        run(ctx, credential(), "clear", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == OLD


@pytest.mark.parametrize(
    "consumer",
    [
        {"kind": "plain", "name": "developer machines", "pickup": "restart"},
        {"kind": "store-scope", "scope": "prod:/reports/adhoc", "pickup": "next-run"},
    ],
)
def test_readers_without_a_signal_hold_swap_until_the_soak_since_the_stage(
    state_dir, clock, consumer
):
    name = consumer.get("name") or consumer["scope"]
    fake, signals, ctx = world(clock)
    if "scope" in consumer:
        fake.put(Location("prod", "/reports/adhoc", "SESSION_KEY_PREVIOUS"), "${prod.orders.SESSION_KEY_PREVIOUS}")
    laptops = credential([{"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"}, consumer])
    run(ctx, laptops, "stage", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    with pytest.raises(RotationError, match=f"{name}: UNKNOWN"):
        run(ctx, laptops, "swap", CURRENT, execute=True)
    assert len(fake.batches) == 1
    clock.offset += timedelta(days=8)
    run(ctx, laptops, "swap", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == OLD
    picked_up(fake, signals, clock, last_ts())
    with pytest.raises(RotationError, match="clear refused: soak not over"):
        run(ctx, laptops, "clear", CURRENT, execute=True)
    clock.offset += timedelta(days=8)
    run(ctx, laptops, "clear", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == ""


def test_a_reader_nothing_can_signal_blocks_swap_even_after_the_soak(state_dir, clock):
    fake, signals, ctx = world(clock)
    unmapped = credential([
        {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
        {"kind": "store-scope", "scope": "prod:/reports", "pickup": "redeploy"},
    ])
    run(ctx, unmapped, "stage", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=8)
    with pytest.raises(RotationError, match="prod:/reports: UNKNOWN"):
        run(ctx, unmapped, "swap", CURRENT, execute=True)
    assert len(fake.batches) == 1


def test_a_second_swap_rolls_back_at_once_and_clear_then_waits_again(state_dir, clock):
    fake, signals, ctx = world(clock)
    run(ctx, credential(), "stage", CURRENT, execute=True)
    new = value(fake, PREVIOUS)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, credential(), "swap", CURRENT, execute=True)
    run(ctx, credential(), "swap", CURRENT, execute=True)
    assert (value(fake, CURRENT), value(fake, PREVIOUS)) == (OLD, new)
    clock.offset += timedelta(days=8)
    with pytest.raises(RotationError, match="clear refused: not cut over"):
        run(ctx, credential(), "clear", CURRENT, execute=True)


@pytest.mark.parametrize("command", ["swap", "clear"])
def test_a_step_with_no_journaled_predecessor_is_refused(state_dir, clock, command):
    fake, signals, ctx = world(clock, previous="staged-before-the-journal")
    with pytest.raises(RotationError, match="needs a journaled dual-key-"):
        run(ctx, credential(), command, CURRENT, execute=True)
    assert fake.batches == []


@pytest.mark.parametrize("command", ["stage", "swap"])
def test_a_step_the_shared_journal_missed_is_journaled_not_replayed(
    state_dir, clock, monkeypatch, command
):
    fake, signals, ctx = world(clock)
    if command == "swap":
        run(ctx, credential(), "stage", CURRENT, execute=True)
        picked_up(fake, signals, clock, last_ts())
    shared = state._write_journal

    def journal_down(record):
        if record["action"].startswith("dual-key-"):
            raise RotationError("journal write kept conflicting")
        shared(record)

    with monkeypatch.context() as down:
        down.setattr(state, "_write_journal", journal_down)
        with pytest.raises(WrittenError):
            run(ctx, credential(), command, CURRENT, execute=True)
    assert state.read_all()[-1]["action"] == f"dual-key-{command}"
    pair = (value(fake, CURRENT), value(fake, PREVIOUS))
    writes = len(fake.batches)
    run(ctx, credential(), command, CURRENT, execute=True)
    assert (value(fake, CURRENT), value(fake, PREVIOUS)) == pair
    assert len(fake.batches) == writes
    assert state.read_all()[-1]["action"] == f"dual-key-{command}"
    fake.put(PREVIOUS, "a-value-no-step-wrote")
    with pytest.raises(RotationError):
        run(ctx, credential(), "swap" if command == "stage" else "clear", CURRENT, execute=True)


def test_dry_run_writes_nothing_journals_nothing_and_prints_no_value(state_dir, clock):
    fake, signals, ctx = world(clock)
    lines = run(ctx, credential(), "stage", CURRENT, execute=False)
    assert fake.batches == []
    assert lines[0].startswith("would write prod:/orders:SESSION_KEY_PREVIOUS = ")
    assert lines[-1].startswith("gate: allowed")
    assert OLD not in " ".join(lines)
    assert not Path(state.journal_target()).exists()


@pytest.mark.parametrize(
    "command,previous,match",
    [
        ("stage", "in-flight-value", "rotation is in progress"),
        ("swap", "", "run stage first"),
    ],
)
def test_refuses_out_of_order_steps(state_dir, clock, command, previous, match):
    fake, signals, ctx = world(clock, previous)
    with pytest.raises(RotationError, match=match):
        run(ctx, credential(), command, CURRENT, execute=True)
    assert fake.batches == []


def test_refuses_a_reference_and_a_missing_previous_key(state_dir, clock):
    fake = FakeStore(
        {str(CURRENT): "${prod.vendors.x.SESSION_KEY}", str(PREVIOUS): ""}
    )
    with pytest.raises(RotationError, match="is a reference"):
        run(
            Context(store=fake, signals=FakeSignals()),
            credential(),
            "stage",
            CURRENT,
            execute=True,
        )
    missing = FakeStore({str(CURRENT): OLD})
    with pytest.raises(RotationError, match="404"):
        run(
            Context(store=missing, signals=FakeSignals()),
            credential(),
            "stage",
            CURRENT,
            execute=True,
        )


def listed(fake):
    return value(fake, PREVIOUS).split(",")


def cycle(ctx, cred, fake, signals, clock, days=7):
    """One stage and one swap, each picked up, a window apart; returns the value the swap promoted."""
    run(ctx, cred, "stage", CURRENT, execute=True)
    staged = listed(fake)[0]
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=days)
    run(ctx, cred, "swap", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=days)
    assert value(fake, CURRENT) == staged
    return staged


def test_list_mode_refuses_trim_while_staged_and_trims_after_the_swap(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=2, soak="6d")
    first = cycle(ctx, cred, fake, signals, clock)
    second = cycle(ctx, cred, fake, signals, clock)
    third = cycle(ctx, cred, fake, signals, clock)
    assert listed(fake) == [second, first, OLD]
    assert " " not in value(fake, PREVIOUS)

    run(ctx, cred, "stage", CURRENT, execute=True)
    fourth = listed(fake)[0]
    assert listed(fake) == [fourth, second, first, OLD]
    with pytest.raises(RotationError, match="swap first, then trim"):
        run(ctx, cred, "trim", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, cred, "swap", CURRENT, execute=True)
    assert value(fake, CURRENT) == fourth
    with pytest.raises(RotationError, match="trim refused: not cut over"):
        run(ctx, cred, "trim", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=7)
    run(ctx, cred, "trim", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == f"{third},{second}"
    [trim] = [r for r in state.read_all() if r["action"] == "dual-key-trim"]
    assert set(trim["removed"]) == {Secret(first).fp, Secret(OLD).fp}
    assert OLD not in Path(state.journal_target()).read_text()


def test_swap_promotes_only_the_journaled_staged_value(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=2, soak="6d")
    run(ctx, cred, "stage", CURRENT, execute=True)
    fake.put(PREVIOUS, "planted-by-hand," + value(fake, PREVIOUS))
    picked_up(fake, signals, clock, last_ts())
    with pytest.raises(RotationError, match="not the journaled"):
        run(ctx, cred, "swap", CURRENT, execute=True)
    assert value(fake, CURRENT) == OLD


def test_trim_waits_out_the_soak_since_the_swap_that_demoted_each_value(
    state_dir, clock
):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=2, soak="6d")
    cycle(ctx, cred, fake, signals, clock, days=0)
    cycle(ctx, cred, fake, signals, clock, days=0)
    cycle(ctx, cred, fake, signals, clock, days=0)
    with pytest.raises(RotationError, match="trim refused: soak not over"):
        run(ctx, cred, "trim", CURRENT, execute=True)
    clock.offset += timedelta(days=6)
    run(ctx, cred, "trim", CURRENT, execute=True)
    assert len(listed(fake)) == 2


def test_trim_refuses_a_value_no_journaled_swap_demoted(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=1, soak="6d")
    cycle(ctx, cred, fake, signals, clock)
    fake.put(PREVIOUS, value(fake, PREVIOUS) + ",unexplained-value")
    with pytest.raises(
        RotationError, match="no journaled dual-key-swap record that demoted it"
    ):
        run(ctx, cred, "trim", CURRENT, execute=True)


def test_one_value_mode_never_stages_onto_a_held_value_and_has_no_trim(
    state_dir, clock
):
    fake, signals, ctx = world(clock)
    cred = credential(soak="6d")
    cycle(ctx, cred, fake, signals, clock)
    assert value(fake, PREVIOUS) == OLD
    with pytest.raises(RotationError, match="rotation is in progress"):
        run(ctx, cred, "stage", CURRENT, execute=True)
    with pytest.raises(RotationError, match="sets no keep_previous"):
        run(ctx, cred, "trim", CURRENT, execute=True)


def test_weekly_pipeline_one_value_mode_is_stage_swap_clear(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(soak="6d", cadence="7d", last_rotated=None)

    def today():
        return clock().date()

    assert next_commands(fake, cred, CURRENT, today()) == ["stage"]
    run(ctx, cred, "stage", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=7)
    assert next_commands(fake, cred, CURRENT, today()) == ["swap"]
    run(ctx, cred, "swap", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=7)
    assert next_commands(fake, cred, CURRENT, today()) == ["clear", "stage"]
    run(ctx, cred, "clear", CURRENT, execute=True)
    assert next_commands(fake, cred, CURRENT, today()) == ["stage"]


def test_weekly_pipeline_list_mode_trims_only_what_exceeds_keep_previous(
    state_dir, clock
):
    fake, signals, ctx = world(clock)
    cred = credential(soak="6d", cadence="7d", last_rotated=None, keep_previous=2)

    def today():
        return clock().date()

    cycle(ctx, cred, fake, signals, clock)
    assert next_commands(fake, cred, CURRENT, today()) == ["stage"]
    cycle(ctx, cred, fake, signals, clock)
    cycle(ctx, cred, fake, signals, clock)
    assert next_commands(fake, cred, CURRENT, today()) == ["trim", "stage"]


@pytest.mark.parametrize(
    "drift",
    ["rolled back by hand", "staged by hand"],
)
def test_clear_refuses_once_the_values_changed_since_the_swap(state_dir, clock, drift):
    fake, signals, ctx = world(clock)
    run(ctx, credential(), "stage", CURRENT, execute=True)
    new = value(fake, PREVIOUS)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, credential(), "swap", CURRENT, execute=True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=8)
    if drift == "rolled back by hand":
        fake.put(CURRENT, OLD)
        fake.put(PREVIOUS, new)
    else:
        fake.put(PREVIOUS, "planted-by-hand")
    held = (value(fake, CURRENT), value(fake, PREVIOUS))
    batches = len(fake.batches)

    with pytest.raises(RotationError, match="not what the journaled swap wrote"):
        run(ctx, credential(), "clear", CURRENT, execute=True)

    assert (value(fake, CURRENT), value(fake, PREVIOUS)) == held
    assert len(fake.batches) == batches


def test_a_step_is_stamped_before_its_write_so_a_pickup_during_the_write_counts(
    state_dir, clock
):
    fake, signals, ctx = world(clock)
    write = fake.write

    def slow(request):
        write(request)
        clock.offset += timedelta(minutes=5)

    fake.write = slow
    run(ctx, credential(), "stage", CURRENT, execute=True)

    assert last_ts() == START.isoformat()
    during = START + timedelta(minutes=2)
    fake.sync_list[0] = {**fake.sync_list[0], "last_synced_at": during.isoformat()}
    signals.heroku["orders-api"] = Deploy("succeeded", during)
    run(ctx, credential(), "swap", CURRENT, execute=True)
    assert value(fake, PREVIOUS) == OLD


def test_a_failure_after_the_write_names_what_was_written(
    state_dir, clock, monkeypatch
):
    fake, signals, ctx = world(clock)

    real = state.append

    def journal_down(record):
        if record["action"].startswith("dual-key-"):
            raise RotationError("journal write kept conflicting")
        return real(record)

    monkeypatch.setattr(state, "append", journal_down)
    with pytest.raises(WrittenError, match="kept conflicting") as error:
        attempt(ctx, credential(), "stage", CURRENT, execute=True)
    assert error.value.written == [PREVIOUS]


def test_a_rejected_write_is_a_plain_error(state_dir, clock):
    fake, signals, ctx = world(clock)

    def rejected(request):
        raise RotationError("Infisical batch write returned 403")

    fake.write = rejected
    with pytest.raises(RotationError, match="returned 403") as error:
        attempt(ctx, credential(), "stage", CURRENT, execute=True)
    assert not isinstance(error.value, WrittenError)


def test_a_value_copied_into_another_folder_is_not_rotated(clock):
    copy = Location("prod", "/reports", "COPY_KEY")
    cred = credential(locations=[str(CURRENT), str(PREVIOUS), str(copy)])
    fake = FakeStore({str(CURRENT): OLD, str(PREVIOUS): "", str(copy): OLD})
    with pytest.raises(
        RotationError, match="shares its value with prod:/reports:COPY_KEY"
    ):
        plan(fake, cred, "stage", CURRENT)


def test_clear_is_refused_in_list_mode(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=2, soak="6d")
    cycle(ctx, cred, fake, signals, clock)
    with pytest.raises(RotationError, match="use trim, not clear"):
        run(ctx, cred, "clear", CURRENT, execute=True)
    assert listed(fake) == [OLD]


@pytest.mark.parametrize("command", ["stage", "swap"])
def test_hold_refuses_new_dual_key_mutation(state_dir, clock, command):
    fake, signals, ctx = world(
        clock, previous="untracked-key" if command == "swap" else ""
    )
    with pytest.raises(RotationError, match="held: activation pending"):
        run(ctx, credential(hold="activation pending"), command, CURRENT, execute=True)
    assert not fake.batches
    assert state.read_all() == []


def test_swap_refuses_unmanaged_copies(clock, state_dir):
    fake, signals, ctx = world(clock)
    cred = credential(copies_outside_store=["unmanaged Modal named secret"])
    run(ctx, cred, "stage", CURRENT, True)
    picked_up(fake, signals, clock, last_ts())
    result = attempt(ctx, cred, "swap", CURRENT, True)
    assert not result.allowed
    assert "unmanaged copies" in result.reason
    assert value(fake, CURRENT) == OLD


def test_swap_refuses_unknown_inventory(clock, state_dir):
    fake, signals, ctx = world(clock)
    cred = credential(copies_outside_store="unknown")
    run(ctx, cred, "stage", CURRENT, True)
    picked_up(fake, signals, clock, last_ts())
    assert not attempt(ctx, cred, "swap", CURRENT, True).allowed


def test_current_locations_rotates_only_explicit_anchor():
    alias = Location("prod", "/alias", "ALIAS_KEY")
    cred = credential(
        locations=[str(CURRENT), str(PREVIOUS), str(alias), str(previous_of(alias))]
    )
    cred.provider["anchor"] = str(CURRENT)
    assert current_locations(cred) == [CURRENT]
    cred.provider["anchor"] = "prod:/missing:ALIAS_KEY"
    with pytest.raises(RotationError, match="anchor must list"):
        current_locations(cred)


def test_one_previous_drops_at_next_stage(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=1, cadence="1d", soak="10m")
    run(ctx, cred, "stage", CURRENT, True)
    first = value(fake, PREVIOUS)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, cred, "swap", CURRENT, True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(days=1)
    assert next_commands(fake, cred, CURRENT, clock().date()) == ["stage"]
    run(ctx, cred, "stage", CURRENT, True)
    candidate = value(fake, PREVIOUS)
    assert candidate and "," not in candidate
    assert candidate not in (OLD, first)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, cred, "swap", CURRENT, True)
    assert value(fake, CURRENT) == candidate
    assert value(fake, PREVIOUS) == first
    assert OLD not in (value(fake, CURRENT), value(fake, PREVIOUS))


@pytest.mark.parametrize("failure", ["pickup", "soak", "drift", "copies"])
def test_one_previous_drop_requires_prior_swap_proof(state_dir, clock, failure):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=1, soak="10m")
    run(ctx, cred, "stage", CURRENT, True)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, cred, "swap", CURRENT, True)
    if failure != "pickup":
        picked_up(fake, signals, clock, last_ts())
    if failure == "soak":
        clock.offset -= timedelta(hours=1)
    else:
        clock.offset += timedelta(days=1)
    if failure == "copies":
        cred.copies_outside_store = ["unmanaged Modal secret"]
    if failure == "drift":
        fake.put(PREVIOUS, "untracked")
    before = value(fake, PREVIOUS)
    with pytest.raises(RotationError):
        run(ctx, cred, "stage", CURRENT, True)
    assert value(fake, PREVIOUS) == before


@pytest.mark.parametrize("after_swap", [False, True])
@pytest.mark.parametrize("drift", ["extra-previous", "current"])
def test_one_previous_swap_rejects_drift(state_dir, clock, after_swap, drift):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=1)
    run(ctx, cred, "stage", CURRENT, True)
    picked_up(fake, signals, clock, last_ts())
    if after_swap:
        run(ctx, cred, "swap", CURRENT, True)
    if drift == "extra-previous":
        fake.put(PREVIOUS, value(fake, PREVIOUS) + ",unexpected")
    else:
        fake.put(CURRENT, "unexpected")
    with pytest.raises(RotationError, match="exactly one|current changed"):
        run(ctx, cred, "swap", CURRENT, True)


def test_one_previous_rollback_stays_within_pair(state_dir, clock):
    fake, signals, ctx = world(clock)
    cred = credential(keep_previous=1)
    run(ctx, cred, "stage", CURRENT, True)
    new = value(fake, PREVIOUS)
    picked_up(fake, signals, clock, last_ts())
    run(ctx, cred, "swap", CURRENT, True)
    run(ctx, cred, "swap", CURRENT, True)
    assert value(fake, CURRENT) == OLD
    assert value(fake, PREVIOUS) == new


@pytest.mark.parametrize(
    "elapsed,allowed",
    [
        (timedelta(hours=23, minutes=59, seconds=59), False),
        (timedelta(hours=24), True),
    ],
)
def test_one_previous_retains_full_elapsed_lifetime_across_midnight(
    state_dir, clock, elapsed, allowed
):
    fake, signals, ctx = world(clock)
    cred = credential(
        keep_previous=1,
        cadence="1d",
        soak="10m",
        provider={"minimum_previous_hours": 24},
    )
    run(ctx, cred, "stage", CURRENT, True)
    picked_up(fake, signals, clock, last_ts())
    clock.offset += timedelta(hours=11)
    run(ctx, cred, "swap", CURRENT, True)
    swapped_at = clock()
    picked_up(fake, signals, clock, last_ts())
    clock.offset = swapped_at - START + elapsed
    before = value(fake, PREVIOUS)
    result = attempt(ctx, cred, "stage", CURRENT, True)
    assert result.allowed is allowed
    assert (value(fake, PREVIOUS) != before) is allowed
    if not allowed:
        assert "previous lifetime not over" in result.reason
