# SPDX-License-Identifier: FSL-1.1-ALv2
import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from freshkey import cutover, pickup, state
from freshkey.consumers import github_actions_secret
from freshkey.secret import RotationError

from freshkey.testing import FakeStore, from_entry

nacl = pytest.importorskip("nacl.public")

pytestmark = pytest.mark.real_cutover
NOW = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
SINCE = NOW - timedelta(seconds=1)
SOURCE = "prod:/ci:DEPLOY_KEY"
TOKEN = "prod:/ci-admin:GITHUB_SECRETS_TOKEN"
TARGET = dict(
    kind="github-actions-secret",
    repository="acme/shop",
    environment="production",
    name="DEPLOY_KEY",
    token=TOKEN,
    sources=[SOURCE],
)
BASE = "/repos/acme/shop/environments/production/secrets"


class GitHub:
    def __init__(self):
        self.private = nacl.PrivateKey.generate()
        self.stored: str | None = None
        self.updated_at = "2026-11-01T00:00:00Z"
        self.writes = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer synthetic-gh-token"
        if request.url.path == f"{BASE}/public-key":
            key = base64.b64encode(bytes(self.private.public_key)).decode()
            return httpx.Response(200, json={"key_id": "kid-1", "key": key})
        assert request.url.path == f"{BASE}/DEPLOY_KEY"
        if request.method == "PUT":
            body = json.loads(request.content)
            assert body["key_id"] == "kid-1"
            self.stored = nacl.SealedBox(self.private).decrypt(base64.b64decode(body["encrypted_value"])).decode()
            self.writes += 1
            self.updated_at = (NOW + timedelta(seconds=self.writes)).isoformat().replace("+00:00", "Z")
            return httpx.Response(204)
        return httpx.Response(200, json={"name": "DEPLOY_KEY", "updated_at": self.updated_at})


@pytest.fixture
def github(monkeypatch):
    fake = GitHub()
    monkeypatch.setattr(
        github_actions_secret,
        "http",
        lambda: httpx.Client(base_url=github_actions_secret.API, transport=httpx.MockTransport(fake)),
    )
    return fake


@pytest.fixture
def world(state_dir):
    state.append(
        dict(credential="ci/deploy", action="propagate", mode="execute", propagated_at=SINCE.isoformat(), old={})
    )
    store = FakeStore({SOURCE: "synthetic-new-deploy-key", TOKEN: "synthetic-gh-token"})
    return SimpleNamespace(store=store, now=lambda: NOW)


def credential():
    return from_entry(
        dict(id="ci/deploy", locations=[SOURCE], consumers=[{"kind": "plain", "name": "ci", "pickup": "next-run", "pickups": [TARGET]}])
    )


def test_writes_the_sealed_value_and_cuts_over_while_updated_at_is_the_pickups(world, github):
    pickup.perform(world, credential())
    assert github.stored == "synthetic-new-deploy-key"
    [receipt] = [r for r in state.read_journal() if r.get("action") == "pickup"]
    assert receipt["pickup_result"] == {"updated_at": "2026-11-12T15:00:01Z"}
    assert "synthetic-" not in json.dumps(receipt)
    assert pickup.status(TARGET, SINCE, world.store, None)[0] is cutover.Cutover.CUT_OVER
    pickup.perform(world, credential())
    assert github.writes == 1


def test_a_pickup_in_the_propagates_own_second_cuts_over(world, github):
    pickup.perform(world, credential())
    [receipt] = [r for r in state.read_journal() if r.get("action") == "pickup"]
    same_second = NOW + timedelta(seconds=1, milliseconds=400)
    seen = github_actions_secret.GITHUB_ACTIONS_SECRET.verify(TARGET, same_second, receipt, world.store, None, True)
    assert seen == github_actions_secret.Observed()


def test_a_later_write_by_someone_else_leaves_it_pending_and_the_pickup_writes_again(world, github):
    pickup.perform(world, credential())
    github.updated_at = "2026-11-12T16:00:00Z"
    status, why = pickup.status(TARGET, SINCE, world.store, None)
    assert status is cutover.Cutover.PENDING and "after its pickup" in why
    pickup.perform(world, credential())
    assert github.writes == 2


def test_a_refused_write_fails_the_pickup_without_naming_the_value(world, github, monkeypatch):
    monkeypatch.setattr(
        github_actions_secret,
        "http",
        lambda: httpx.Client(
            base_url=github_actions_secret.API,
            transport=httpx.MockTransport(lambda request: httpx.Response(403, text="synthetic-new-deploy-key")),
        ),
    )
    with pytest.raises(RotationError, match="returned 403") as failed:
        pickup.perform(world, credential())
    assert "synthetic-" not in str(failed.value)


@pytest.mark.parametrize(
    "change",
    [{"repository": "shop"}, {"sources": [SOURCE, "prod:/ci:OTHER"]}, {"token": "nope"}],
)
def test_an_invalid_target_is_refused(change):
    with pytest.raises(RotationError):
        pickup.validate({**TARGET, **change})
