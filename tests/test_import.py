# SPDX-License-Identifier: FSL-1.1-ALv2
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from freshkey import runner, state
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.contrib.providers import heroku_authorization as heroku_module
from freshkey.secret import RotationError

from freshkey.testing import FakeStore, from_entry

NOW = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
ROTATED = datetime(2026, 9, 14, 12, tzinfo=timezone.utc)
WRITTEN = ROTATED - timedelta(days=2)
HEROKU = "prod:/platform/heroku:PLATFORM_TOKEN"
OLD = "HRKU-OLD-value"
NEW = "HRKU-NEW-value"


def heroku_credential():
    return from_entry(
        {
            "id": "orders-platform",
            "vendor": "heroku",
            "mechanism": "custom",
            "locations": [HEROKU],
            "consumers": [{"kind": "plain", "name": "orders-scheduler", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
        }
    )


@pytest.fixture
def rotated_by_hand(state_dir):
    fake = FakeStore({HEROKU: OLD})
    fake.put(Location.parse(HEROKU), NEW, WRITTEN)
    return fake, Context(store=fake, interactive=False, now=lambda: NOW)


class FakeHerokuCli:
    """`heroku authorizations`, `:info` and `:revoke` over one account's authorizations."""

    def __init__(self, updated_at: str, user: str = "user-1"):
        self.auths = {
            "auth-0001-old": {
                "id": "auth-0001-old",
                "updated_at": updated_at,
                "user": {"id": "user-1"},
                "access_token": {"token": OLD},
            },
            "auth-0002-new": {
                "id": "auth-0002-new",
                "updated_at": updated_at,
                "user": {"id": "user-1"},
                "access_token": {"token": NEW},
            },
            "cli-session": {
                "id": "cli-session",
                "updated_at": updated_at,
                "user": {"id": user},
                "access_token": {"token": "cli-session-token"},
            },
        }
        self.argv: list[list[str]] = []
        self.fail_revoke = False

    def __call__(self, args, **kwargs):
        self.argv.append(list(args))
        command = args[1]
        topic, _, action = command.partition(":")
        assert topic == "authorizations", command
        if not action:
            return self.done(args, json.dumps(list(self.auths.values())))
        if args[2] not in self.auths:
            return heroku_module.subprocess.CompletedProcess(
                args, 1, "", "Couldn't find that OAuth. Error ID: not_found"
            )
        if action == "info":
            return self.done(args, json.dumps(self.auths[args[2]]))
        if action == "revoke":
            del self.auths[args[2]]
            if self.fail_revoke:
                return heroku_module.subprocess.CompletedProcess(
                    args, 1, "", "connection reset"
                )
            return self.done(args, "")
        raise AssertionError(f"unexpected heroku {command}")

    @staticmethod
    def done(args, out):
        return heroku_module.subprocess.CompletedProcess(args, 0, out, "")


def test_imported_rotation_is_revoked_by_pinned_version(rotated_by_hand, monkeypatch):
    fake, ctx = rotated_by_hand
    cli = FakeHerokuCli("2026-09-15T00:00:00Z")
    monkeypatch.setattr(heroku_module.subprocess, "run", cli)
    report = runner.import_rotation(
        heroku_credential(), ctx, 1, ROTATED, "auth-0001-old",
        execute=True,
    )
    assert (
        report["prior"][HEROKU]["version"] == 1
        and report["prior"][HEROKU]["fp"] is None
    )
    assert OLD not in state.state_path().read_text()

    revoked = runner.revoke(heroku_credential(), ctx, execute=True)

    assert revoked["gate"]["allowed"] is True, revoked["gate"]
    assert revoked["pinned"][0].startswith(f"{HEROKU}: version 1 ")
    assert ["heroku", "authorizations:revoke", "auth-0001-old"] in cli.argv
    assert OLD not in state.state_path().read_text()
    assert state.pending_propagation("orders-platform") is None


def test_import_refuses_a_version_that_is_still_current(state_dir):
    fake = FakeStore({HEROKU: OLD})
    ctx = Context(store=fake, interactive=False, now=lambda: NOW)
    with pytest.raises(RotationError, match="nothing was rotated there"):
        runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", execute=True)
    assert state.pending_propagation("orders-platform") is None


def test_heroku_import_needs_the_old_authorization(rotated_by_hand):
    _, ctx = rotated_by_hand
    with pytest.raises(RotationError, match="needs --old-authorization-id"):
        runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, None, execute=True)


def test_import_refuses_naive_or_future_timestamps(rotated_by_hand):
    _, ctx = rotated_by_hand
    for when in (ROTATED.replace(tzinfo=None), NOW + timedelta(days=1)):
        with pytest.raises(RotationError, match="past timestamp with a timezone"):
            runner.import_rotation(heroku_credential(), ctx, 1, when, "auth-0001-old", execute=True)


def test_import_cannot_start_the_soak_before_the_store_wrote_the_version(rotated_by_hand, monkeypatch):
    _, ctx = rotated_by_hand
    monkeypatch.setattr(heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z"))
    with pytest.raises(RotationError, match="before the store wrote version 2"):
        runner.import_rotation(
            heroku_credential(), ctx, 1, WRITTEN - timedelta(days=365), "auth-0001-old", execute=True
        )
    report = runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", execute=False)
    assert report["mode"] == "dry-run" and report["propagated_at"] == ROTATED.isoformat()
    assert state.read_all() == []


def test_import_refuses_while_a_propagate_awaits_revoke(rotated_by_hand, monkeypatch):
    _, ctx = rotated_by_hand
    monkeypatch.setattr(
        heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z")
    )
    runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", execute=True)
    with pytest.raises(RotationError, match="still awaits revoke"):
        runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", execute=True)


def test_heroku_revoke_rerun_after_a_failed_revoke_finishes(
    rotated_by_hand, monkeypatch
):
    _, ctx = rotated_by_hand
    cli = FakeHerokuCli("2026-09-15T00:00:00Z")
    monkeypatch.setattr(heroku_module.subprocess, "run", cli)
    runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", execute=True)
    cli.fail_revoke = True
    with pytest.raises(RotationError, match="authorizations:revoke failed"):
        runner.revoke(heroku_credential(), ctx, execute=True)
    assert state.pending_propagation("orders-platform") is not None

    cli.fail_revoke = False
    rerun = runner.revoke(heroku_credential(), ctx, execute=True)

    assert rerun["gate"]["allowed"] is True, rerun["gate"]
    assert rerun["usage_evidence"] == ["auth-0001-old: already revoked"]
    assert rerun["revoked"] == ["authorization auth-0001-old already revoked"]
    assert state.pending_propagation("orders-platform") is None


def test_missing_authorization_under_another_login_is_not_taken_as_revoked(
    rotated_by_hand, monkeypatch
):
    _, ctx = rotated_by_hand
    cli = FakeHerokuCli("2026-09-15T00:00:00Z")
    monkeypatch.setattr(heroku_module.subprocess, "run", cli)
    runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", execute=True)
    other_login = FakeHerokuCli("2026-09-15T00:00:00Z", user="user-2")
    del other_login.auths["auth-0001-old"]
    monkeypatch.setattr(heroku_module.subprocess, "run", other_login)

    report = runner.revoke(heroku_credential(), ctx, execute=True)

    assert report["usage"] == "failed"
    assert report["gate"]["allowed"] is False
    assert "revoked" not in report
    assert not any(argv[1] == "authorizations:revoke" for argv in other_login.argv)


def test_import_environment_times_are_persisted_in_both_journals(
    rotated_by_hand, monkeypatch
):
    _, ctx = rotated_by_hand
    monkeypatch.setattr(
        heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z")
    )
    later = ROTATED + timedelta(days=1)
    report = runner.import_rotation(
        heroku_credential(), ctx, 1, ROTATED, "auth-0001-old", {"prod": later},
        execute=True,
    )
    assert report["propagated_at"] == later.isoformat()
    assert report["location_rotated_at"] == {HEROKU: later.isoformat()}
    journal = json.loads(Path(state.journal_target()).read_text().splitlines()[-1])
    assert journal["location_rotated_at"] == report["location_rotated_at"]
    state.state_path().unlink()
    from freshkey import cutover

    def capture(credential, infisical, signals, propagated_at, rotated, times, *, drain_cutoff, first_synced):
        assert times == {Location.parse(HEROKU): later}
        assert propagated_at == later
        pending = state.pending_propagation(credential.id)
        assert drain_cutoff == max(later, datetime.fromisoformat(pending["ts"]))
        return [
            cutover.ConsumerStatus("consumer", "redeploy", cutover.Cutover.CUT_OVER)
        ]

    monkeypatch.setattr(cutover, "evaluate", capture)
    assert runner.status(heroku_credential(), ctx)["revoke_allowed"]


@pytest.mark.parametrize(
    "times",
    [
        {"dev": ROTATED},
        {"prod": ROTATED.replace(tzinfo=None)},
        {"prod": NOW + timedelta(seconds=1)},
    ],
)
def test_invalid_environment_time_leaves_no_import(rotated_by_hand, times):
    _, ctx = rotated_by_hand
    with pytest.raises(RotationError, match="--env-rotated-at"):
        runner.import_rotation(heroku_credential(), ctx, 1, ROTATED, "old", times, execute=True)
    assert state.pending_propagation("orders-platform") is None


def test_import_keeps_default_for_environments_without_override(
    rotated_by_hand, monkeypatch
):
    fake, ctx = rotated_by_hand
    cred = heroku_credential()
    dev = Location.parse(HEROKU.replace("prod:", "dev:"))
    cred.locations.append(dev)
    fake.put(dev, OLD)
    fake.put(dev, NEW, WRITTEN)
    monkeypatch.setattr(
        heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z")
    )
    earlier = ROTATED - timedelta(days=1)
    report = runner.import_rotation(
        cred, ctx, 1, ROTATED, "auth-0001-old", {"prod": earlier},
        execute=True,
    )
    assert report["propagated_at"] == ROTATED.isoformat()
    assert report["location_rotated_at"] == {
        HEROKU: earlier.isoformat(),
        str(dev): ROTATED.isoformat(),
    }


def test_supersede_import_survives_local_state_deletion(rotated_by_hand, monkeypatch):
    fake, ctx = rotated_by_hand
    monkeypatch.setattr(
        heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z")
    )
    cred = heroku_credential()
    runner.import_rotation(cred, ctx, 1, ROTATED, "auth-0001-old", execute=True)
    original = state.pending_propagation(cred.id)
    later = ROTATED + timedelta(days=1)
    report = runner.import_rotation(
        cred, ctx, 1, later, "auth-0001-old", supersede_import=original["id"],
        execute=True,
    )
    assert report["supersedes_import"] == original["id"]
    assert fake.batches == []
    state.state_path().unlink()
    pending = state.pending_propagation(cred.id)
    assert pending["location_rotated_at"] == {HEROKU: later.isoformat()}
    assert pending["supersedes_import"] == original["id"]
    assert pending["id"] != original["id"]
    assert len(state.read_all()) == 2
    assert OLD not in Path(state.journal_target()).read_text()
    assert NEW not in Path(state.journal_target()).read_text()


@pytest.mark.parametrize(
    "change", ["missing", "wrong-id", "not-imported", "incomplete"]
)
def test_supersede_refuses_anything_except_exact_completed_import(
    rotated_by_hand, change, monkeypatch
):
    _, ctx = rotated_by_hand
    monkeypatch.setattr(
        heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z")
    )
    cred = heroku_credential()
    runner.import_rotation(cred, ctx, 1, ROTATED, "auth-0001-old", execute=True)
    original = state.pending_propagation(cred.id)
    replacement_id = original["id"]
    if change == "missing":
        state.append(
            {
                "credential": cred.id,
                "mode": "execute",
                "action": "revoke",
                "propagation_ts": original["ts"],
            }
        )
    elif change == "wrong-id":
        replacement_id = "stale-id"
    else:
        record = {k: v for k, v in original.items() if k not in ("id", "ts")}
        record["imported"] = False if change == "not-imported" else True
        if change == "incomplete":
            record["action"] = "propagate-started"
        replacement_id = state.append(record)["id"]
    before = state.read_all()
    with pytest.raises(RotationError, match="pending completed import's id"):
        runner.import_rotation(
            cred, ctx, 1, ROTATED, "auth-0001-old", supersede_import=replacement_id,
            execute=True,
        )
    assert state.read_all() == before


@pytest.mark.parametrize("invalid", ["version", "provider", "timestamp", "environment"])
def test_failed_supersede_preserves_original_import(
    rotated_by_hand, invalid, monkeypatch
):
    _, ctx = rotated_by_hand
    monkeypatch.setattr(
        heroku_module.subprocess, "run", FakeHerokuCli("2026-09-15T00:00:00Z")
    )
    cred = heroku_credential()
    runner.import_rotation(cred, ctx, 1, ROTATED, "auth-0001-old", execute=True)
    original = state.pending_propagation(cred.id)
    with pytest.raises(RotationError):
        runner.import_rotation(
            cred,
            ctx,
            2 if invalid == "version" else 1,
            NOW + timedelta(days=1) if invalid == "timestamp" else ROTATED,
            None if invalid == "provider" else "auth-0001-old",
            {"dev": ROTATED} if invalid == "environment" else None,
            supersede_import=original["id"],
            execute=True,
        )
    assert state.pending_propagation(cred.id) == original
    assert len(state.read_all()) == 1
