# SPDX-License-Identifier: FSL-1.1-ALv2
"""A rotation end to end on a store that keeps no versions, references or topology."""

from datetime import timedelta

import pytest

from freshkey import runner, state
from freshkey.providers.aws_iam_access_key import AwsIamAccessKey
from freshkey.secret import RevokeDeferred, RotationError
from freshkey.stores.env_file import EnvFileStore

from .test_aws_iam_access_key import (
    FOLDERS,
    NEW_ID,
    NEW_SECRET,
    NOW,
    OLD_ID,
    OLD_SECRET,
    aws,  # noqa: F401
    ctx,
    entry,
)

HEADER = "# managed by freshkey\n"


def file_text(key_id: str, secret: str) -> str:
    return (
        f"{HEADER}AWS_ACCESS_KEY_ID={key_id}\nAWS_DEFAULT_REGION=us-east-1\n"
        f"AWS_SECRET_ACCESS_KEY={secret}\n"
    )


@pytest.fixture
def files(tmp_path):
    paths = []
    for folder in FOLDERS:
        env, path = folder.split(":")
        paths.append(tmp_path / env / f"{path.strip('/')}.env")
        paths[-1].parent.mkdir(parents=True)
        paths[-1].write_text(file_text(OLD_ID, OLD_SECRET))
    return EnvFileStore(tmp_path, {"prod": "prod", "staging": "staging"}), paths


def test_a_by_handle_provider_rotates_and_revokes_forward_only(files, aws):  # noqa: F811
    store, paths = files
    plan = runner.rotate(entry(), ctx(store), execute=False)
    assert plan["readers"] == runner.UNSEEN_READERS

    runner.rotate(entry(), ctx(store), execute=True)
    assert [path.read_text() for path in paths] == [file_text(NEW_ID, NEW_SECRET)] * 2
    pending = state.pending_propagation(entry().id)
    with pytest.raises(runner.ForwardOnly, match="no version history"):
        runner.rollback_values(entry(), ctx(store, now=NOW), pending)

    with pytest.raises(RevokeDeferred, match="deactivated old key"):
        runner.revoke(entry(), ctx(store, now=NOW), execute=True)
    report = runner.revoke(entry(), ctx(store, now=NOW + timedelta(days=7)), execute=True)
    assert len(report["pinned"]) == 4
    assert all("unversioned store, fingerprint pin only" in pin for pin in report["pinned"])
    assert OLD_ID not in aws.keys and NEW_ID in aws.keys
    assert state.pending_propagation(entry().id) is None


def test_a_provider_needing_the_old_value_is_refused_before_the_mint(
    files, aws, monkeypatch  # noqa: F811
):
    store, paths = files
    before = [path.read_bytes() for path in paths]
    monkeypatch.setattr(AwsIamAccessKey, "revoke_needs_old_value", True)
    with pytest.raises(RotationError, match="aws_iam_access_key needs the old value"):
        runner.rotate(entry(), ctx(store), execute=True)
    assert not aws.commands("create-access-key")
    assert [path.read_bytes() for path in paths] == before
