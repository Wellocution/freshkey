# SPDX-License-Identifier: FSL-1.1-ALv2
"""Pickups run side by side as far as the host's memory allows, across every lane at once, and at least one at a time."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from freshkey import installation, pickup, state
from freshkey.testing import from_entry

from .test_window import short_soak, world  # noqa: F401
from .test_window_lanes import webhook_target

ESTIMATE_MB = 64
PER_LANE = 4


@pytest.mark.parametrize(("room_for", "peak"), [(6, 6), (0, 1)])
def test_two_lanes_of_pickups_share_one_memory_budget(world, monkeypatch, room_for, peak):
    reserve = installation.settings()["window"]["memory_reserve_mb"]
    monkeypatch.setattr(pickup, "available_memory_mb", lambda: reserve + room_for * ESTIMATE_MB)
    webhook = pickup.consumers()["webhook"]
    monkeypatch.setattr(webhook, "memory_mb", ESTIMATE_MB)
    monkeypatch.setattr(
        pickup, "targets", lambda credential: [webhook_target(credential, f"{credential.id}-{n}") for n in range(PER_LANE)]
    )
    changed, active, most, reached = threading.Condition(), [0], [0], threading.Event()

    def deliver(ctx, credential, target, values, guard):
        with changed:
            active[0] += 1
            most[0] = max(most[0], active[0])
            if active[0] >= peak:
                reached.set()
            changed.notify_all()
            changed.wait_for(reached.is_set, timeout=5)
        threading.Event().wait(0.2)
        with changed:
            active[0] -= 1
        return {"posted_at": ctx.now().isoformat(), "confirmed": "fingerprints"}

    monkeypatch.setattr(webhook, "deliver", deliver)
    lanes = [from_entry(short_soak(world, cid, env="prod")) for cid in ("lane-a", "lane-b")]
    with ThreadPoolExecutor(len(lanes)) as pool:
        for job in [pool.submit(pickup.perform, world.ctx, credential) for credential in lanes]:
            job.result()
    assert most[0] == peak
    assert len([r for r in state.read_all() if r.get("action") == "pickup"]) == PER_LANE * len(lanes)


def test_zero_charge_delivers_run_beside_a_full_budget_and_count_in_the_peak(world, monkeypatch, capsys):
    reserve = installation.settings()["window"]["memory_reserve_mb"]
    monkeypatch.setattr(pickup, "available_memory_mb", lambda: reserve + ESTIMATE_MB)
    webhook = pickup.consumers()["webhook"]
    monkeypatch.setattr(webhook, "memory_mb", ESTIMATE_MB)
    monkeypatch.setattr(webhook, "deliver_memory_mb", 0)
    monkeypatch.setattr(
        pickup, "targets", lambda credential: [webhook_target(credential, f"{credential.id}-{n}") for n in range(PER_LANE)]
    )
    lanes = [from_entry(short_soak(world, cid, env="prod")) for cid in ("lane-a", "lane-b")]
    everyone = PER_LANE * len(lanes)
    changed, active, most = threading.Condition(), [0], [0]

    def deliver(ctx, credential, target, values, guard):
        with changed:
            active[0] += 1
            most[0] = max(most[0], active[0])
            changed.notify_all()
            changed.wait_for(lambda: most[0] == everyone, timeout=5)
            active[0] -= 1
        return {"posted_at": ctx.now().isoformat(), "confirmed": "fingerprints"}

    monkeypatch.setattr(webhook, "deliver", deliver)
    with ThreadPoolExecutor(len(lanes)) as pool:
        for job in [pool.submit(pickup.perform, world.ctx, credential) for credential in lanes]:
            job.result()
    assert most[0] == everyone
    assert f"at most {everyone} delivering at once" in capsys.readouterr().err


def test_a_zero_charge_deliver_does_not_hold_back_a_full_budget_one(world, monkeypatch):
    reserve = installation.settings()["window"]["memory_reserve_mb"]
    monkeypatch.setattr(pickup, "available_memory_mb", lambda: reserve + ESTIMATE_MB)
    webhook = pickup.consumers()["webhook"]
    monkeypatch.setattr(
        pickup, "deliver_memory_mb", lambda target: 0 if target["audience"].endswith("free") else ESTIMATE_MB
    )
    monkeypatch.setattr(
        pickup, "targets", lambda credential: [webhook_target(credential, name) for name in ("free", "charged")]
    )
    changed, active, most = threading.Condition(), [0], [0]

    def deliver(ctx, credential, target, values, guard):
        with changed:
            active[0] += 1
            most[0] = max(most[0], active[0])
            changed.notify_all()
            changed.wait_for(lambda: most[0] == 2, timeout=5)
            active[0] -= 1
        return {"posted_at": ctx.now().isoformat(), "confirmed": "fingerprints"}

    monkeypatch.setattr(webhook, "deliver", deliver)
    pickup.perform(world.ctx, from_entry(short_soak(world, "lane-a", env="prod")))
    assert most[0] == 2


def test_overlapping_rounds_with_equal_peaks_close_in_any_order(monkeypatch):
    monkeypatch.setattr(pickup, "takes_turns", lambda target: False)
    monkeypatch.setattr(pickup, "deliver_memory_mb", lambda target: ESTIMATE_MB)
    monkeypatch.setattr(pickup, "nonprod", lambda target: False)
    admission = pickup.Admission()
    target = {}
    first = admission.round_()
    first_seen = first.__enter__()
    second = admission.round_()
    second_seen = second.__enter__()
    assert first_seen == second_seen
    second.__exit__(None, None, None)
    with admission.admitted(target):
        pass
    first.__exit__(None, None, None)
    assert admission._rounds == []
