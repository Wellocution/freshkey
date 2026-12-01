# SPDX-License-Identifier: FSL-1.1-ALv2
import os
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import runner, state
from freshkey.gate import Usage
from freshkey.model import Location
from freshkey.providers import build, mint_intent
from freshkey.providers.base import Context
from freshkey.providers import aws_iam_access_key as aws_module
from freshkey.providers import base as base_module
from freshkey.secret import RevokeDeferred, RotationError

from freshkey.testing import FakeAws, FakeStore, ProviderContract, from_entry

NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
PROPAGATED = NOW - timedelta(days=8)
USER = FakeAws.USER
OLD_ID, OLD_SECRET = FakeAws.OLD_ID, FakeAws.OLD_SECRET
NEW_ID, NEW_SECRET = FakeAws.NEW_ID, FakeAws.NEW_SECRET
FOLDERS = (
    "prod:/vendors/aws/ci-deployer",
    "staging:/vendors/aws/ci-deployer",
)
ISOLATED_ENV = {
    "PATH",
    "HOME",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_EC2_METADATA_DISABLED",
    "AWS_DEFAULT_REGION",
}


def entry(folders=FOLDERS, soak=None, engine=None):
    return from_entry(
        {
            "id": "aws/ci-deployer",
            "vendor": "aws",
            "mechanism": "custom",
            "locations": [
                f"{folder}:{key}"
                for folder in folders
                for key in (
                    "AWS_ACCESS_KEY_ID",
                    "AWS_DEFAULT_REGION",
                    "AWS_SECRET_ACCESS_KEY",
                )
            ],
            "consumers": [{"kind": "plain", "name": "developer machines", "pickup": "next-run"}],
            "copies_outside_store": [],
            **(soak or {"soak": "7d"}),
            "provider": {
                "module": "aws_iam_access_key",
                "sync_wait_s": 0,
                **(engine or {}),
            },
        }
    )


def infisical(staging_secret=OLD_SECRET):
    values = {}
    for folder in FOLDERS:
        values[f"{folder}:AWS_ACCESS_KEY_ID"] = OLD_ID
        values[f"{folder}:AWS_DEFAULT_REGION"] = "us-east-1"
        values[f"{folder}:AWS_SECRET_ACCESS_KEY"] = (
            staging_secret if folder.startswith("staging") else OLD_SECRET
        )
    return FakeStore(values)


def ctx(fake, now=PROPAGATED):
    return Context(
        store=fake, interactive=False, now=lambda: now, out=lambda s: None
    )


@pytest.fixture
def aws(monkeypatch, state_dir):
    fake_aws = FakeAws()
    monkeypatch.setattr(aws_module.subprocess, "run", fake_aws)
    monkeypatch.setattr(base_module.time, "sleep", lambda s: None)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "injected-by-infisical-run")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "injected-secret")
    monkeypatch.setenv("AWS_PROFILE", "operator")
    return fake_aws


@pytest.fixture
def rotated(aws):
    fake = infisical()
    runner.rotate(entry(), ctx(fake), execute=True)
    return fake, aws


def value(fake, location):
    return fake.get_secret(Location.parse(location)).value.reveal()


def test_rotation_writes_the_verified_pair_once_per_env_and_leaves_the_region(rotated):
    fake, aws = rotated
    assert len(fake.batches) == 2
    for batch in fake.batches:
        assert sorted(batch.keys) == ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]
    for folder in FOLDERS:
        assert value(fake, f"{folder}:AWS_ACCESS_KEY_ID") == NEW_ID
        assert value(fake, f"{folder}:AWS_SECRET_ACCESS_KEY") == NEW_SECRET
        assert value(fake, f"{folder}:AWS_DEFAULT_REGION") == "us-east-1"
    assert aws.keys[OLD_ID]["Status"] == "Active"
    assert state.pending_propagation("aws/ci-deployer") is not None


def test_verify_sees_only_the_new_key_and_iam_calls_drop_injected_keys(rotated):
    _, aws = rotated
    assert len(aws.sts_envs) == 2
    for env in aws.sts_envs:
        assert set(env) == ISOLATED_ENV
        assert (env["AWS_ACCESS_KEY_ID"], env["AWS_SECRET_ACCESS_KEY"]) == (
            NEW_ID,
            NEW_SECRET,
        )
        assert (
            env["AWS_CONFIG_FILE"] == env["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull
        )
        assert env["HOME"] != os.environ["HOME"]
    for env in aws.operator_envs:
        assert "AWS_ACCESS_KEY_ID" not in env and "AWS_SECRET_ACCESS_KEY" not in env
        assert env["AWS_PROFILE"] == "operator"


def test_secrets_stay_out_of_argv_and_state(rotated):
    _, aws = rotated
    argv = " ".join(" ".join(c) for c in aws.calls)
    assert OLD_SECRET not in argv and NEW_SECRET not in argv
    log = state.state_path().read_text()
    assert OLD_SECRET not in log and NEW_SECRET not in log


def test_preflight_refuses_a_user_that_already_has_a_second_key(aws):
    aws.extra_keys["AKIASTRAY00000000003"] = {
        "secret": "x",
        "Status": "Active",
        "used": None,
    }
    fake = infisical()
    with pytest.raises(RotationError, match="already has a second key"):
        runner.rotate(entry(), ctx(fake), execute=True)
    assert not aws.commands("create-access-key")
    assert fake.batches == []


def test_new_key_of_another_user_is_deleted_and_nothing_written(aws):
    aws.sts_user = "someone-else"
    fake = infisical()
    with pytest.raises(RotationError, match="not ci-deployer"):
        runner.rotate(entry(), ctx(fake), execute=True)
    assert NEW_ID not in aws.keys
    assert fake.batches == []
    assert state.pending_propagation("aws/ci-deployer") is None


def test_a_journaled_mint_intent_gives_back_only_an_unserved_key_of_the_entrys_user(aws):
    leftover = "AKIALEFTOVER00000003"
    aws.keys[leftover] = {"secret": "leftover", "Status": "Active", "used": None}
    forged = [
        {"user": USER, "access_key_id": OLD_ID, "extra": "defeats covers"},
        {"user": "someone-else", "access_key_id": leftover},
    ]
    for handle in [*forged, {"user": USER, "access_key_id": leftover}]:
        state.append(
            {
                "credential": "aws/ci-deployer",
                "module": "aws_iam_access_key",
                "mode": "execute",
                "action": "mint-intent",
                "new": handle,
            }
        )
    fake = infisical()
    runner.rotate(entry(), ctx(fake), execute=True)
    assert aws.commands("delete-access-key") == [
        ["aws", "iam", "delete-access-key", "--user-name", USER, "--access-key-id", leftover, "--output", "json"]
    ]
    assert OLD_ID in aws.keys and value(fake, f"{FOLDERS[0]}:AWS_ACCESS_KEY_ID") == NEW_ID
    provider = build(entry(), ctx(fake))
    assert [h for h in mint_intent.pending(provider) if "fps" not in h] == forged


def test_a_pair_that_differs_across_envs_is_refused(aws):
    fake = infisical(staging_secret="a-different-secret")
    with pytest.raises(RotationError, match="AWS_SECRET_ACCESS_KEY") as error:
        runner.rotate(entry(), ctx(fake), execute=False)
    assert "a-different-secret" not in str(error.value)
    assert not aws.commands("create-access-key")


@pytest.mark.parametrize(
    ("used", "signal"),
    [
        ((NOW - timedelta(days=1)).isoformat(), Usage.IN_USE),
        ((NOW - timedelta(days=9)).isoformat(), Usage.UNUSED),
        (None, Usage.UNUSED),
    ],
    ids=["used-inside-window", "used-before-window", "never-used"],
)
def test_usage_reads_last_used_date(aws, used, signal):
    aws.keys[OLD_ID]["used"] = used
    provider = build(entry(), ctx(infisical(), now=NOW))
    reading = provider.usage(
        {"access_key_id": OLD_ID, "user": USER}, NOW - timedelta(days=7)
    )
    assert reading.signal is signal


def test_usage_source_failure_reads_failed(aws):
    aws.fail.add("get-access-key-last-used")
    provider = build(entry(), ctx(infisical(), now=NOW))
    reading = provider.usage(
        {"access_key_id": OLD_ID, "user": USER}, NOW - timedelta(days=7)
    )
    assert reading.signal is Usage.FAILED


def test_a_key_still_used_after_every_consumer_cut_over_is_deactivated_and_its_reader_flagged(
    rotated,
):
    fake, aws = rotated
    aws.keys[OLD_ID]["used"] = (NOW - timedelta(hours=2)).isoformat()
    context = ctx(fake, now=NOW)
    with pytest.raises(RevokeDeferred):
        runner.revoke(entry(), context, execute=True)
    assert aws.keys[OLD_ID]["Status"] == "Inactive"
    assert context.non_standard_readers == {
        f"{entry().id}: {OLD_ID}: last used {aws.keys[OLD_ID]['used']} (ec2, us-east-1)"
    }


def test_revoke_deactivates_first_and_deletes_only_after_the_further_soak(rotated):
    fake, aws = rotated
    with pytest.raises(RotationError, match="deactivated old key"):
        runner.revoke(entry(), ctx(fake, now=NOW), execute=True)
    assert aws.keys[OLD_ID]["Status"] == "Inactive"
    assert state.pending_propagation("aws/ci-deployer") is not None

    with pytest.raises(RotationError, match="delete on or after"):
        runner.revoke(entry(), ctx(fake, now=NOW + timedelta(days=3)), execute=True)
    assert OLD_ID in aws.keys

    report = runner.revoke(
        entry(), ctx(fake, now=NOW + timedelta(days=7)), execute=True
    )
    assert report["revoked"] == [
        f"deleted old key {OLD_ID} (inactive since 2026-11-01 12:00 UTC)"
    ]
    assert OLD_ID not in aws.keys and NEW_ID in aws.keys
    assert state.pending_propagation("aws/ci-deployer") is None


def test_revoke_dry_run_changes_nothing(rotated):
    fake, aws = rotated
    report = runner.revoke(entry(), ctx(fake, now=NOW), execute=False)
    assert report["gate"]["allowed"] is True
    assert not aws.commands("update-access-key") and not aws.commands(
        "delete-access-key"
    )


def test_a_key_deactivated_by_hand_waits_the_full_further_soak(rotated):
    fake, aws = rotated
    aws.keys[OLD_ID]["Status"] = "Inactive"
    with pytest.raises(RotationError, match="delete on or after"):
        runner.revoke(entry(), ctx(fake, now=NOW), execute=True)
    assert OLD_ID in aws.keys


def test_revoke_refused_when_infisical_serves_the_old_key_again(rotated):
    fake, aws = rotated
    for folder in FOLDERS:
        fake.put(Location.parse(f"{folder}:AWS_ACCESS_KEY_ID"), OLD_ID)
        fake.put(Location.parse(f"{folder}:AWS_SECRET_ACCESS_KEY"), OLD_SECRET)
    report = runner.revoke(entry(), ctx(fake, now=NOW), execute=True)
    assert report["gate"]["allowed"] is False
    assert "serves the old value again" in report["gate"]["reason"]
    assert aws.keys[OLD_ID]["Status"] == "Active"


@pytest.mark.parametrize(
    "tamper,reason",
    [
        ({"access_key_id": NEW_ID}, "is the one the store serves"),
        ({"user": "someone-else"}, "names IAM user someone-else"),
    ],
)
def test_revoke_refuses_a_journaled_old_key_that_is_served_or_another_users(rotated, tamper, reason):
    fake, aws = rotated
    pending = state.pending_propagation("aws/ci-deployer")
    forged = {**pending, "old": {**pending["old"], **tamper}}
    report = runner.revoke(entry(), ctx(fake, now=NOW), execute=True, pending=forged)
    assert report["gate"]["allowed"] is False
    assert reason in report["gate"]["reason"]
    assert aws.keys[OLD_ID]["Status"] == aws.keys[NEW_ID]["Status"] == "Active"
    assert not aws.commands("update-access-key") and not aws.commands("delete-access-key")


def test_preflight_refuses_an_operator_login_that_is_the_rotated_user(aws):
    aws.operator_arn = f"arn:aws:iam::123456789012:user/{USER}"
    fake = infisical()
    with pytest.raises(RotationError, match="operator's AWS login is IAM user"):
        runner.rotate(entry(), ctx(fake), execute=True)
    assert not aws.commands("create-access-key")
    assert fake.batches == []


def test_delete_waits_from_the_latest_deactivation_after_a_reactivation(rotated):
    fake, aws = rotated
    with pytest.raises(RotationError, match="deactivated old key"):
        runner.revoke(entry(), ctx(fake, now=NOW), execute=True)
    aws.keys[OLD_ID]["Status"] = "Active"
    with pytest.raises(RotationError, match="deactivated old key"):
        runner.revoke(entry(), ctx(fake, now=NOW + timedelta(days=5)), execute=True)

    with pytest.raises(RotationError, match="delete on or after"):
        runner.revoke(entry(), ctx(fake, now=NOW + timedelta(days=8)), execute=True)
    assert OLD_ID in aws.keys

    runner.revoke(entry(), ctx(fake, now=NOW + timedelta(days=12)), execute=True)
    assert OLD_ID not in aws.keys


def runner_ctx(fake, now=PROPAGATED):
    return Context(store=fake, now=lambda: now, out=lambda s: None, runner=True)


def test_the_runner_rotates_as_its_instance_role_with_only_the_new_key_in_verify(aws):
    aws.operator_arn = "arn:aws:sts::123456789012:assumed-role/freshkey-runner/i-0example"
    fake = infisical()
    report = runner.rotate(entry(), runner_ctx(fake), execute=True)
    assert "assumed-role/freshkey-runner" in report["preflight"][0]
    assert value(fake, f"{FOLDERS[0]}:AWS_ACCESS_KEY_ID") == NEW_ID
    assert all(set(env) <= ISOLATED_ENV for env in aws.sts_envs)
    assert not [e for e in aws.operator_envs if "AWS_ACCESS_KEY_ID" in e]


def test_the_runner_refuses_to_mint_when_its_identity_is_the_rotated_user(aws):
    aws.operator_arn = f"arn:aws:iam::123456789012:user/{USER}"
    fake = infisical()
    with pytest.raises(RotationError, match="runner's AWS identity is IAM user"):
        runner.rotate(entry(), runner_ctx(fake), execute=True)
    assert not aws.commands("create-access-key") and fake.batches == []


def test_revoke_refuses_when_the_caller_became_the_rotated_user(rotated):
    fake, aws = rotated
    aws.operator_arn = f"arn:aws:iam::123456789012:user/{USER}"
    with pytest.raises(RotationError, match="is IAM user"):
        runner.revoke(entry(), runner_ctx(fake, now=NOW), execute=True)
    assert aws.keys[OLD_ID]["Status"] == "Active"
    assert not aws.commands("update-access-key")


def test_delete_is_refused_until_the_soak_has_passed_since_the_deactivation(aws):
    daily = entry(soak={"soak": "18h"}, engine={"delete_after_days": 0})
    fake = infisical()
    runner.rotate(daily, ctx(fake, now=NOW - timedelta(hours=18)), execute=True)
    with pytest.raises(RevokeDeferred, match="on or after 2026-11-02 06:00 UTC"):
        runner.revoke(daily, ctx(fake, now=NOW), execute=True)
    assert aws.keys[OLD_ID]["Status"] == "Inactive"

    later = NOW + timedelta(hours=17, minutes=59)
    with pytest.raises(RotationError, match="delete on or after 2026-11-02 06:00 UTC"):
        runner.revoke(daily, ctx(fake, now=later), execute=True)
    assert OLD_ID in aws.keys and not aws.commands("delete-access-key")

    report = runner.revoke(
        daily, ctx(fake, now=NOW + timedelta(hours=18)), execute=True
    )
    assert report["revoked"] == [
        f"deleted old key {OLD_ID} (inactive since 2026-11-01 12:00 UTC)"
    ]
    assert state.pending_propagation("aws/ci-deployer") is None


GATE_START = PROPAGATED + timedelta(minutes=24)
DISABLED = PROPAGATED + timedelta(minutes=84)


def disable_then_delete(rotated, use_before_disable, use_reported_later):
    """A short-soak timeline: propagate, gate window from 24 minutes later, deactivate at 84 minutes."""
    fake, aws = rotated
    short = entry(soak={"soak": "1h", "delete_after": "4h"})
    aws.keys[OLD_ID]["used"] = use_before_disable.isoformat()
    with pytest.raises(RotationError, match="deactivated old key"):
        runner.revoke(short, ctx(fake, now=DISABLED), execute=True)
    [disabled] = [
        r for r in state.read_all() if r.get("action") == aws_module.DEACTIVATED
    ]
    assert disabled["usage_since"] == GATE_START.isoformat()
    if use_reported_later is not None:
        aws.keys[OLD_ID]["used"] = use_reported_later.isoformat()
    return runner.revoke(
        short, ctx(fake, now=DISABLED + timedelta(hours=5)), execute=True
    )


@pytest.mark.parametrize(
    "late",
    [GATE_START + timedelta(seconds=1), PROPAGATED + timedelta(hours=1), DISABLED],
    ids=["just-after-gate-start", "mid-window", "at-the-disable"],
)
def test_a_use_before_the_disable_reported_late_does_not_block_once_inactive_past_the_lag(
    rotated, late
):
    """The delete runs at least the usage-publishing lag after the disable, so every use before it is already
    published and nothing can use an Inactive key: the delete changes nothing for any reader."""
    _, aws = rotated
    report = disable_then_delete(rotated, PROPAGATED + timedelta(minutes=22), late)
    assert (report["usage"], report["gate"]["allowed"]) == ("unused", True)
    assert OLD_ID not in aws.keys


def test_a_use_recorded_after_the_disable_blocks_the_delete(rotated):
    _, aws = rotated
    report = disable_then_delete(
        rotated, PROPAGATED + timedelta(minutes=22), DISABLED + timedelta(minutes=1)
    )
    assert (report["usage"], report["gate"]["allowed"]) == ("in_use", False)
    assert OLD_ID in aws.keys and aws.keys[OLD_ID]["Status"] == "Inactive"


class TestAwsIamAccessKeyContract(ProviderContract):
    rotated_at = PROPAGATED
    revoke_at = NOW

    @pytest.fixture
    def credential(self):
        return entry()

    @pytest.fixture
    def store(self):
        return infisical()

    @pytest.fixture
    def live(self, aws):
        return lambda: set(aws.keys)

    @pytest.fixture
    def break_verify(self, aws):
        return lambda: setattr(aws, "sts_user", "another-user")
