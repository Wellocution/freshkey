# SPDX-License-Identifier: FSL-1.1-ALv2
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from freshkey import operator_io, runner, state
from freshkey.cutover import Deploy
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.providers.generic_manual import GenericManual
from freshkey.testing import FakeSignals, FakeStore, from_entry


pytestmark = pytest.mark.real_cutover

PROPAGATED = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
AFTER_SOAK = PROPAGATED + timedelta(days=8)
VENDOR_LOC = "prod:/vendors/vendor:VENDOR_KEY"
OLD, NEW = "old-key-value-999", "new-key-value-123"


def credential(consumers=None):
    return from_entry(
        {
            "id": "vendor",
            "vendor": "vendor",
            "mechanism": "manual",
            "locations": [VENDOR_LOC],
            "consumers": consumers
            or [
                {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
                {"kind": "plain", "name": "developer machines", "pickup": "restart"},
            ],
            "copies_outside_store": [],
            "verify": "call the API",
            "soak": "7d",
        }
    )


def ctx(fake, signals, *answers, now=PROPAGATED):
    queue = list(answers)
    return Context(
        store=fake,
        interactive=True,
        now=lambda: now,
        out=lambda s: None,
        ask_input=lambda prompt: queue.pop(0),
        signals=signals,
    )


@pytest.fixture
def propagated(state_dir, monkeypatch):
    """A credential never rotated before: Infisical holds OLD as version 1, then the engine propagates NEW."""

    def clipboard(args, **kwargs):
        return operator_io.subprocess.CompletedProcess(
            args, 0, NEW if args == ["pbpaste"] else "", ""
        )

    monkeypatch.setattr(operator_io.subprocess, "run", clipboard)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    fake = FakeStore(
        {VENDOR_LOC: OLD, "prod:/orders:VENDOR_KEY": "${prod.vendors.vendor.VENDOR_KEY}"}
    )
    assert not Path(state.journal_target()).exists() and not state.state_path().exists()
    signals = FakeSignals()
    runner.rotate(credential(), ctx(fake, signals, "", "y"), execute=True)
    fake.sync_list = [
        {
            "name": "render-orders-api",
            "env": "prod",
            "folder": "/orders",
            "status": "succeeded",
            "last_synced_at": (PROPAGATED + timedelta(minutes=1)).isoformat(),
            "destination": "render",
            "destination_config": {"serviceId": "srv-1"},
            "auto_redeploy": True,
        }
    ]
    return fake, signals


@pytest.fixture
def revoked_values(monkeypatch):
    calls = []
    original = GenericManual.revoke

    def spy(self, old, prior_values):
        calls.append({str(loc): value.reveal() for loc, value in prior_values.items()})
        return original(self, old, prior_values)

    monkeypatch.setattr(GenericManual, "revoke", spy)
    return calls


def test_revoke_waits_for_every_consumer_to_cut_over_then_revokes_the_value_infisical_held_first(
    propagated, revoked_values
):
    fake, signals = propagated
    pending = state.pending_propagation("vendor")
    assert pending["prior"][VENDOR_LOC]["version"] == 1
    assert (
        pending["prior"][VENDOR_LOC]["fp"]
        == fake.list_versions(fake.get_secret(Location.parse(VENDOR_LOC)).secret_id)[
            -1
        ].value.fp
    )

    signals.render["srv-1"] = Deploy("live", PROPAGATED - timedelta(hours=1))
    report = runner.revoke(
        credential(), ctx(fake, signals, "y", "y", now=AFTER_SOAK), execute=True
    )
    assert report["gate"]["allowed"] is False
    assert "prod:/orders: PENDING" in report["gate"]["reason"]
    assert revoked_values == []
    assert state.pending_propagation("vendor") is not None
    assert state.read_all()[-1]["action"] == "revoke-check"

    signals.render["srv-1"] = Deploy("live", PROPAGATED + timedelta(minutes=2))
    report = runner.revoke(
        credential(), ctx(fake, signals, "y", "y", now=AFTER_SOAK), execute=True
    )
    assert report["gate"]["allowed"] is True, report["gate"]
    assert revoked_values == [{VENDOR_LOC: OLD}]
    assert state.pending_propagation("vendor") is None


def test_people_without_a_signal_hold_revoke_until_the_soak_even_when_usage_reads_unused(
    propagated, revoked_values
):
    fake, signals = propagated
    signals.render["srv-1"] = Deploy("live", PROPAGATED + timedelta(minutes=2))
    early = PROPAGATED + timedelta(days=3)
    report = runner.status(credential(), ctx(fake, signals, "y", now=early))
    assert report["revoke_allowed"] is False
    assert any(
        "developer machines [restart]: UNKNOWN (soak covers it)" in line
        for line in report["cutover"]
    )
    assert report["soak_remaining"] == str(timedelta(days=4))


def test_a_consumer_that_cannot_be_signalled_blocks_revoke_for_good(
    propagated, revoked_values
):
    fake, signals = propagated
    signals.render["srv-1"] = Deploy("live", PROPAGATED + timedelta(minutes=2))
    stuck = credential([
        {"kind": "store-scope", "scope": "prod:/orders", "pickup": "sync-redeploy"},
        {"kind": "store-scope", "scope": "prod:/mobile", "pickup": "app-release"},
    ])
    report = runner.revoke(
        stuck,
        ctx(fake, signals, "y", "y", now=AFTER_SOAK + timedelta(days=90)),
        execute=True,
    )
    assert report["gate"]["allowed"] is False
    assert "prod:/mobile: UNKNOWN" in report["gate"]["reason"]
    assert revoked_values == []


def test_status_is_read_only_and_shows_what_revoke_would_decide(propagated):
    fake, signals = propagated
    signals.render["srv-1"] = Deploy("live", PROPAGATED + timedelta(minutes=2))
    local, journal, batches = (
        state.state_path().read_text(),
        Path(state.journal_target()).read_text(),
        len(fake.batches),
    )
    report = runner.status(credential(), ctx(fake, signals, "y", now=AFTER_SOAK))
    assert report["revoke_allowed"] is True, report["gate"]
    assert report["usage"] == "unused"
    assert report["soak_remaining"] == str(timedelta(0))
    assert any(
        line.startswith("prod:/orders [sync-redeploy]: CUT_OVER")
        for line in report["cutover"]
    )
    assert (state.state_path().read_text(), Path(state.journal_target()).read_text()) == (
        local,
        journal,
    )
    assert len(fake.batches) == batches


def test_the_journal_holds_executed_steps_only_without_values(propagated):
    fake, signals = propagated
    records = [
        json.loads(line) for line in Path(state.journal_target()).read_text().splitlines()
    ]
    assert [r["action"] for r in records] == [
        "propagate-started",
        "propagate-progress",
        "propagate",
        "post-propagate",
    ]
    assert all(r["mode"] == "execute" and r["id"] for r in records)
    assert not any("plan" in r or "verify" in r or "syncs" in r for r in records)
    text = Path(state.journal_target()).read_text()
    assert OLD not in text and NEW not in text

    signals.render["srv-1"] = Deploy("live", PROPAGATED - timedelta(hours=1))
    runner.revoke(
        credential(), ctx(fake, signals, "y", "y", now=AFTER_SOAK), execute=True
    )
    assert Path(state.journal_target()).read_text() == text


def test_a_dry_run_stays_local(state_dir):
    fake = FakeStore({VENDOR_LOC: OLD})
    runner.rotate(credential(), ctx(fake, FakeSignals()), execute=False)
    assert state.read_all()[-1]["mode"] == "dry-run"
    assert not Path(state.journal_target()).exists()


def test_revoke_works_from_a_checkout_with_only_the_committed_journal(
    propagated, revoked_values
):
    fake, signals = propagated
    shutil.rmtree(state.state_path().parent)
    pending = state.pending_propagation("vendor")
    assert pending is not None and pending["prior"][VENDOR_LOC]["version"] == 1

    signals.render["srv-1"] = Deploy("live", PROPAGATED + timedelta(minutes=2))
    report = runner.revoke(
        credential(), ctx(fake, signals, "y", "y", now=AFTER_SOAK), execute=True
    )
    assert report["gate"]["allowed"] is True, report["gate"]
    assert revoked_values == [{VENDOR_LOC: OLD}]
    assert state.pending_propagation("vendor") is None


def test_a_record_in_both_files_is_read_once(propagated):
    ids = [r["id"] for r in state.read_all()]
    assert len(ids) == len(set(ids))
    assert len(ids) == len(state.state_path().read_text().splitlines())
