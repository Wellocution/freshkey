# SPDX-License-Identifier: FSL-1.1-ALv2
import json
import socket
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from freshkey import runner
from freshkey.model import Location
from freshkey.providers import build, http_token, http_token_blocker
from freshkey.providers.base import Context
from freshkey.secret import RotationError, Secret

from freshkey.testing import FakeStore, from_entry

OLD = "synthetic-old-token"
ADMIN = "synthetic-admin-token"
NOW = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
TOKEN = Location("dev", "/vendors/acme", "ACME_TOKEN")
ADMIN_LOC = Location("dev", "/vendors/acme-admin", "ACME_ADMIN_TOKEN")
ENGINE = {
    "module": "http_token",
    "base_url": "https://api.acme.test",
    "management_token": str(ADMIN_LOC),
    "mint": {"path": "/v1/keys", "body": {"name": "freshkey"}, "value": "data.secret", "id": "data.id"},
    "verify": {"path": "/v1/me"},
    "list": {"path": "/v1/keys", "items": "data", "id": "id"},
    "revoke": {"path": "/v1/keys/{id}"},
    "sync_wait_s": 0,
}


class Acme:
    def __init__(self):
        self.keys = {"k1": OLD}
        self.calls: list[tuple[str, str]] = []
        self.created = 1
        self.rejects_new = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        bearer = request.headers["authorization"].removeprefix("Bearer ")
        if request.url.path == "/v1/me":
            ok = bearer in self.keys.values() and not (self.rejects_new and bearer != OLD)
            return httpx.Response(200 if ok else 401)
        if bearer != ADMIN:
            return httpx.Response(401)
        if request.url.path == "/v1/keys" and request.method == "POST":
            assert json.loads(request.content) == {"name": "freshkey"}
            self.created += 1
            key = f"k{self.created}"
            self.keys[key] = f"synthetic-new-{key}"
            return httpx.Response(201, json={"data": {"id": key, "secret": self.keys[key]}})
        if request.url.path == "/v1/keys":
            return httpx.Response(200, json={"data": [{"id": key} for key in self.keys]})
        key = request.url.path.rsplit("/", 1)[1]
        if request.method == "DELETE" and key in self.keys:
            del self.keys[key]
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def setup(state_dir, monkeypatch):
    acme = Acme()

    def provider(credential, ctx):
        built = build(credential, ctx)
        built.http = httpx.Client(base_url=ENGINE["base_url"], transport=httpx.MockTransport(acme))
        return built

    monkeypatch.setattr(runner, "build", provider)
    store = FakeStore({str(TOKEN): OLD, str(ADMIN_LOC): ADMIN})
    ctx = Context(store=store, interactive=False, now=lambda: NOW)
    return acme, store, ctx


def credential(**engine):
    return from_entry(
        {
            "id": "acme/api",
            "vendor": "acme",
            "mechanism": "custom",
            "cadence": "1d",
            "soak": "10m",
            "locations": [str(TOKEN)],
            "consumers": [{"kind": "store-scope", "scope": "dev:/billing", "pickup": "restart"}],
            "copies_outside_store": [],
            "provider": {**ENGINE, **engine},
        }
    )


def test_rotates_and_retires_by_id_with_the_journal_naming_each_generation(setup, state_dir):
    acme, store, ctx = setup
    cred = credential(legacy_id="k1", legacy_fp=Secret(OLD).fp)
    first = runner.rotate(cred, ctx, execute=True)
    assert first["new"]["key_id"] == "k2"
    assert store.get_secret(TOKEN).value.reveal() == "synthetic-new-k2"
    ctx.now = lambda: NOW + timedelta(minutes=11)
    assert runner.revoke(cred, ctx, execute=True)["revoked"]
    assert set(acme.keys) == {"k2"}
    second = runner.rotate(cred, ctx, execute=True)
    assert second["old"]["key_id"] == "k2"
    ctx.now = lambda: NOW + timedelta(minutes=22)
    assert runner.revoke(cred, ctx, execute=True)["revoked"]
    assert set(acme.keys) == {"k3"}
    text = json.dumps([first, second]) + (state_dir / "state.jsonl").read_text()
    assert OLD not in text and ADMIN not in text and "synthetic-new-" not in text


def test_revoke_is_refused_for_an_unknown_id(setup):
    acme, store, ctx = setup
    cred = credential()
    runner.rotate(cred, ctx, execute=True)
    ctx.now = lambda: NOW + timedelta(minutes=11)
    with pytest.raises(RotationError, match="old key's id is unknown"):
        runner.revoke(cred, ctx, execute=True)
    assert not [call for call in acme.calls if call[0] == "DELETE"]
    assert "k1" in acme.keys
    repaired = credential(legacy_id="k1", legacy_fp=Secret(OLD).fp)
    assert runner.revoke(repaired, ctx, execute=True)["revoked"] == ["deleted old key k1"]
    assert set(acme.keys) == {"k2"}


def test_revoke_is_refused_for_an_id_the_vendor_does_not_list(setup):
    acme, store, ctx = setup
    cred = credential(legacy_id="k9", legacy_fp=Secret(OLD).fp)
    runner.rotate(cred, ctx, execute=True)
    ctx.now = lambda: NOW + timedelta(minutes=11)
    with pytest.raises(RotationError, match="lists no key k9"):
        runner.revoke(cred, ctx, execute=True)
    assert not [call for call in acme.calls if call[0] == "DELETE"]


def test_a_new_key_that_fails_verify_is_deleted_and_never_written(setup):
    acme, store, ctx = setup
    acme.rejects_new = True
    with pytest.raises(RotationError, match="returned 401"):
        runner.rotate(credential(legacy_id="k1", legacy_fp=Secret(OLD).fp), ctx, execute=True)
    assert set(acme.keys) == {"k1"}
    assert store.get_secret(TOKEN).value.reveal() == OLD


def test_a_management_token_with_a_trailing_newline_stays_out_of_the_error(state_dir):
    # A real loopback socket: MockTransport skips h11, whose header check quotes the value.
    with socket.create_server(("127.0.0.1", 0)) as vendor:
        store = FakeStore({str(TOKEN): OLD, str(ADMIN_LOC): f"{ADMIN}\n"})
        ctx = Context(store=store, interactive=False, now=lambda: NOW)
        cred = credential(base_url=f"http://127.0.0.1:{vendor.getsockname()[1]}", legacy_id="k1", legacy_fp=Secret(OLD).fp)
        with pytest.raises(RotationError, match="trailing newline") as failed:
            runner.rotate(cred, ctx, execute=True)
    assert ADMIN not in "; ".join([str(failed.value), *getattr(failed.value, "__notes__", [])])


@pytest.mark.parametrize(
    "engine, problem",
    [
        ({"revoke": {"path": "/v1/keys"}}, "by {id}"),
        ({"verify": {"path": "https://elsewhere.test/v1/me"}}, "verify.path must start with one /"),
        ({"list": {"path": "//elsewhere.test/v1/keys", "id": "id"}}, "list.path must start with one /"),
        ({"legacy_id": "k1"}, "go together"),
    ],
)
def test_a_malformed_engine_block_is_a_registry_error(setup, engine, problem):
    acme, store, ctx = setup
    cred = credential(**engine)
    assert problem in http_token_blocker(cred)
    with pytest.raises(RotationError, match="http_token"):
        build(cred, ctx)


@pytest.mark.parametrize("dots", [".", ".."])
def test_a_dot_segment_is_never_a_key_id(dots):
    with pytest.raises(RotationError, match="not a plain id"):
        http_token.key_id(dots)


def test_a_mint_echoing_the_current_id_deletes_nothing(setup):
    acme, store, ctx = setup
    acme.created = 0
    with pytest.raises(RotationError, match="current key's id"):
        runner.rotate(credential(legacy_id="k1", legacy_fp=Secret(OLD).fp), ctx, execute=True)
    assert "k1" in acme.keys and not [call for call in acme.calls if call[0] == "DELETE"]


def test_vendor_errors_carry_no_response_body(setup):
    acme, store, ctx = setup
    provider = runner.build(credential(), ctx)
    provider.http = httpx.Client(
        base_url=ENGINE["base_url"],
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text=ADMIN + OLD)),
    )
    with pytest.raises(RotationError) as failed:
        provider.mint(provider.identify({TOKEN: store.get_secret(TOKEN)}))
    assert ADMIN not in str(failed.value) and OLD not in str(failed.value)
