# SPDX-License-Identifier: FSL-1.1-ALv2
"""Five days of daily windows and hourly retirement passes for each module shape the window rotates: every key gets a
new value every day, through realistic pickups, a transient signal outage and an out-of-band Modal deploy."""

from datetime import datetime, timedelta

import httpx
import pytest

from freshkey import cutover, installation, state, window
from freshkey.cadence import rotation_date
from freshkey.model import Location
from freshkey.secret import RotationError

from . import test_window
from .test_window import CONFIG, FakeVendor, entry, shared_duals
from freshkey.testing import from_document, from_entry

world = test_window.world


E2E_CONFIG = {**CONFIG, "deploy_timeout_s": 300}


@pytest.mark.real_cutover
def test_plain_prod_rotates_before_dual_key_lanes_that_fill_the_window(
    world, monkeypatch
):
    registry, keys, deploys = shared_duals(world, monkeypatch)
    deploys["minutes"] = 112
    location = Location.parse("prod:/vendors/vendor:KEY")
    world.fake.put(location, "initial-value")
    registry["credentials"].append(
        entry(
            "vendor",
            "R0",
            [str(location)],
            cadence="1d",
            soak="10m",
        )
    )
    result = window.run(world.ctx, from_document(registry), True, E2E_CONFIG)
    by = {o.label: o for o in result["outcomes"]}
    assert by["vendor"].actions == ["rotated"], by["vendor"].reason
    assert all(by[str(key)].actions == ["stage", "swap"] for key in keys), result
    assert result["stopped"] is None


@pytest.mark.parametrize("module", ["plain", "dual_key"])
def test_a_late_manual_run_west_of_utc_counts_for_its_own_day(world, monkeypatch, module):
    """21:00 at UTC-5 is the next UTC date; the run belongs to the installation's day, so the next morning's window
    rotates again instead of finding the key rotated 'today'."""
    config = {**installation.settings(), "timezone": "Etc/GMT+5"}
    monkeypatch.setattr(installation, "settings", lambda: config)
    location = Location.parse("prod:/vendors/vendor:KEY")
    world.fake.put(location, "initial-value")
    if module == "plain":
        credential = entry(
            "vendor",
            "R0",
            [str(location)],
            cadence="1d",
            soak="10m",
        )
        expected = ["rotated"]
    else:
        previous = window.dual_key.previous_of(location)
        world.fake.put(previous, "")
        credential = entry(
            "vendor",
            "R0",
            [str(location), str(previous)],
            vendor="internal",
            cadence="1d",
            soak="10m",
            provider={"module": "dual_key", "sync_wait_s": 0},
        )
        expected = ["stage", "swap"]
    registry = {"credentials": [credential]}
    world.clock.offset = timedelta(hours=10)
    assert world.clock().date() != rotation_date(world.clock())
    [evening] = world.run(registry=registry)["outcomes"]
    assert evening.actions[: len(expected)] == expected
    rotated = world.fake.get_secret(location).value.reveal()
    world.clock.offset = timedelta(days=1)
    [morning] = world.run(registry=registry)["outcomes"]
    assert expected[0] in morning.actions, morning
    assert world.fake.get_secret(location).value.reveal() != rotated


class Signals:
    def __init__(self, error):
        self.error = error

    def pickup_status(self, target, since, drain=True):
        raise self.error


@pytest.mark.parametrize(
    "error, waiting",
    [
        (RotationError("Modal app history returned 503 Service Unavailable"), True),
        (httpx.ConnectTimeout("timed out"), True),
        (RotationError("GitHub GET actions/runs returned 403"), False),
        (KeyError("revision-500"), False),
    ],
)
def test_only_a_transient_signal_failure_reads_as_a_pickup_in_progress(error, waiting):
    status = cutover._consumer_status(
        "fleet",
        "redeploy",
        {"pickups": [{"kind": "modal-redeploy"}]},
        [],
        datetime(2026, 11, 3, 16),
        Signals(error),
    )
    assert status.status is cutover.Cutover.UNKNOWN
    decision = cutover.gate([status], soak_elapsed=True)
    assert (decision.allowed, decision.waiting) == (False, waiting)


def test_a_stage_after_the_trim_waits_out_the_swaps_previous_lifetime(world):
    location = Location.parse("prod:/api:SIGNING_SECRET")
    credential = from_entry(
        entry(
            "keys/test",
            "R0",
            [str(location), str(window.dual_key.previous_of(location))],
            vendor="internal",
            cadence="1d",
            soak="10m",
            keep_previous=1,
            provider={
                "module": "dual_key",
                "sync_wait_s": 0,
                "minimum_previous_hours": 23,
            },
        )
    )
    base = {
        "credential": credential.id,
        "module": "dual_key",
        "mode": "execute",
        "location": str(location),
    }
    swapped_at = world.clock()
    state.append({**base, "ts": swapped_at.isoformat(), "action": "dual-key-swap"})
    trim = {
        **base,
        "ts": (swapped_at + timedelta(hours=2)).isoformat(),
        "action": "dual-key-trim",
    }
    state.append(trim)
    assert window.replacing_stage_ready_at(
        credential, location, trim
    ) == swapped_at + timedelta(hours=23)


def test_a_one_previous_stage_refuses_a_pair_changed_after_the_trim(world):
    location = Location.parse("prod:/api:SIGNING_SECRET")
    previous = window.dual_key.previous_of(location)
    world.fake.put(location, "current")
    world.fake.put(previous, "old-one,old-two")
    credential = from_entry(
        entry(
            "keys/test",
            "R0",
            [str(location), str(previous)],
            vendor="internal",
            cadence="1d",
            soak="10m",
            keep_previous=1,
            provider={
                "module": "dual_key",
                "sync_wait_s": 0,
                "minimum_previous_hours": 23,
            },
        )
    )
    current_fp = world.fake.get_secret(location).value.fp
    held_fp = world.fake.get_secret(previous).value.fp
    base = {
        "credential": credential.id,
        "module": "dual_key",
        "mode": "execute",
        "location": str(location),
    }
    state.append(
        {
            **base,
            "ts": world.clock().isoformat(),
            "action": "dual-key-swap",
            "fps": {str(location): current_fp, str(previous): "before-the-trim"},
        }
    )
    state.append(
        {
            **base,
            "ts": world.clock().isoformat(),
            "action": "dual-key-trim",
            "fps": {str(previous): held_fp},
        }
    )
    plan = window.dual_key.plan(world.fake, credential, "stage", location)
    assert len(plan.record["removed"]) == 2
    world.fake.put(previous, "hand-edited")
    with pytest.raises(RotationError, match="signing pair changed"):
        window.dual_key.plan(world.fake, credential, "stage", location)


def test_a_no_quota_key_whose_revoke_fails_reports_the_error_and_mints_nothing(
    world, monkeypatch
):
    monkeypatch.setattr(FakeVendor, "quota_free", True)
    location = Location.parse("prod:/vendors/vendor:KEY")
    world.fake.put(location, "initial-value")
    registry = {
        "credentials": [
            entry(
                "vendor",
                "R0",
                [str(location)],
                cadence="1d",
                soak="10m",
            )
        ]
    }
    world.run(registry=registry)
    minted = world.fake.get_secret(location).value.reveal()

    def vendor_down(self, old, prior_values):
        raise RotationError("vendor API returned 500")

    monkeypatch.setattr(FakeVendor, "revoke", vendor_down)
    world.clock.offset = timedelta(days=1)
    [outcome] = world.run(registry=registry)["outcomes"]
    assert outcome.status == "error" and "vendor API returned 500" in outcome.reason
    assert world.fake.get_secret(location).value.reveal() == minted


def test_a_manual_rotate_of_a_no_quota_key_still_waits_for_its_revoke(
    world, monkeypatch
):
    monkeypatch.setattr(FakeVendor, "quota_free", True)
    location = Location.parse("prod:/vendors/vendor:KEY")
    world.fake.put(location, "initial-value")
    registry = {
        "credentials": [
            entry(
                "vendor",
                "R0",
                [str(location)],
                cadence="1d",
                soak="10m",
            )
        ]
    }
    world.run(registry=registry)
    credential = from_entry(registry["credentials"][0])
    with pytest.raises(RotationError, match="still awaits revoke"):
        window.runner.prepare(credential, world.ctx, True)
