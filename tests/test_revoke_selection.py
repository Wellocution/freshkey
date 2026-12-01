# SPDX-License-Identifier: FSL-1.1-ALv2
import pytest

from freshkey.gate import PriorVersion, select_prior_version
from freshkey.model import Location
from freshkey.secret import RotationError, fingerprint

from freshkey.testing import FakeStore

LOC = Location.parse("prod:/vendor:VENDOR_TOKEN")


@pytest.fixture
def history():
    """v1 old token (pinned at propagate), v2 the rotation, v3 a later unrelated rotation."""
    fake = FakeStore({str(LOC): "tok_v1"})
    v1 = fake.get_secret(LOC)
    prior = PriorVersion.from_record(v1, fake.list_versions(v1.secret_id)[0].version_id)
    fake.put(LOC, "tok_v2")
    fake.put(LOC, "tok_v3")
    return fake, prior


def test_selects_exactly_the_pinned_version(history):
    fake, prior = history
    current = fake.get_secret(LOC)
    chosen = select_prior_version(prior, fake.list_versions(current.secret_id), current)
    assert (chosen.version, chosen.value.reveal()) == (1, "tok_v1")


def test_refuses_when_infisical_serves_the_old_value_again(history):
    fake, prior = history
    fake.put(LOC, "tok_v1")
    current = fake.get_secret(LOC)
    assert current.version == 4
    with pytest.raises(RotationError, match="serves the old value again"):
        select_prior_version(prior, fake.list_versions(current.secret_id), current)


def test_refuses_when_pinned_version_is_missing(history):
    fake, prior = history
    current = fake.get_secret(LOC)
    versions = [v for v in fake.list_versions(current.secret_id) if v.version != 1]
    with pytest.raises(RotationError, match="not found exactly once"):
        select_prior_version(prior, versions, current)


def test_refuses_a_version_number_with_a_different_version_id(history):
    fake, prior = history
    current = fake.get_secret(LOC)
    forged = PriorVersion(
        prior.location, prior.secret_id, prior.version, "other-version-id", prior.fp
    )
    with pytest.raises(RotationError, match="not found exactly once"):
        select_prior_version(forged, fake.list_versions(current.secret_id), current)


def test_refuses_when_the_pinned_version_holds_another_value(history):
    fake, prior = history
    current = fake.get_secret(LOC)
    wrong_fp = PriorVersion(
        prior.location,
        prior.secret_id,
        prior.version,
        prior.version_id,
        fingerprint("tok_other"),
    )
    with pytest.raises(RotationError, match="no longer holds the recorded fingerprint"):
        select_prior_version(wrong_fp, fake.list_versions(current.secret_id), current)


def test_refuses_when_the_secret_was_recreated(history):
    fake, prior = history
    current = fake.get_secret(LOC)
    moved = PriorVersion(
        prior.location, "another-secret-id", prior.version, prior.version_id, prior.fp
    )
    with pytest.raises(RotationError, match="secret id changed"):
        select_prior_version(moved, fake.list_versions(current.secret_id), current)
