# SPDX-License-Identifier: FSL-1.1-ALv2
import base64

import httpx
import pytest

from freshkey import operator_io, runner
from freshkey.model import Location
from freshkey.providers import build
from freshkey.providers.base import Context
from freshkey.secret import RotationError, Secret

from freshkey.testing import FakeStore, from_entry

PAIR = {
    "prod:/vendor-x:VENDOR_X_KEY": "APIold",
    "prod:/vendor-x:VENDOR_X_SECRET": "old-secret",
    "prod:/vendor-x:VENDOR_X_ZONE": "prod.example.test",
}
NEW_PAIR = {"VENDOR_X_KEY": "APInew", "VENDOR_X_SECRET": "new-secret"}
TOKEN = {
    "prod:/orders-api:ORDERS_KEY": "old-token",
    "dev:/orders-api:ORDERS_KEY": "old-token",
}


def pair_credential(**engine):
    return from_entry(
        {
            "id": "vendor-x",
            "vendor": "relay",
            "mechanism": "browser-manual",
            "locations": list(PAIR),
            "provider": {"keys": list(NEW_PAIR), "sync_wait_s": 0, **engine},
        }
    )


def token_credential(**engine):
    return from_entry(
        {
            "id": "orders-api",
            "vendor": "orders",
            "mechanism": "browser-manual",
            "locations": list(TOKEN),
            "provider": {"sync_wait_s": 0, **engine},
        }
    )


@pytest.fixture
def run(state_dir, monkeypatch):
    prompts, requests, cleared = [], [], []

    def ask(question):
        prompts.append(question)
        return "y"

    def clipboard():
        asked = prompts[-1]
        key = next((k for k in NEW_PAIR if f"new {k} " in asked), None)
        return Secret(NEW_PAIR[key] if key else "new-token")

    def responder(request):
        requests.append(request)
        if "authorization" in request.headers and request.headers[
            "authorization"
        ].startswith("Basic "):
            user, _, password = (
                base64.b64decode(request.headers["authorization"].split()[1])
                .decode()
                .partition(":")
            )
            ok = "new" in user and "new" in password
        else:
            ok = request.headers.get("x-key") == "new-token"
        return httpx.Response(200 if ok else 401)

    def with_fake_http(provider):
        provider.http = httpx.Client(transport=httpx.MockTransport(responder))
        return provider

    monkeypatch.setattr(operator_io, "read_clipboard", clipboard)
    monkeypatch.setattr(operator_io, "clear_clipboard", lambda: cleared.append(True))
    monkeypatch.setattr(
        "freshkey.runner.build",
        lambda cred, ctx: with_fake_http(build(cred, ctx)),
    )

    def context(fake):
        return Context(
            store=fake, interactive=True, ask_input=ask, out=lambda line: None
        )

    return context, prompts, requests, cleared


def value(fake, location):
    return fake.get_secret(Location.parse(location)).value.reveal()


def test_http_check_fills_new_values_and_identifiers_and_replaces_operator_confirm(
    run,
):
    context, prompts, requests, _cleared = run
    fake = FakeStore(PAIR)
    check = {
        "url": "https://relay.{VENDOR_X_ZONE}/rooms",
        "basic_auth": ["{VENDOR_X_KEY}", "{VENDOR_X_SECRET}"],
    }

    report = runner.rotate(
        pair_credential(verify_http=check), context(fake), execute=True
    )

    assert [r.url.host for r in requests] == ["relay.prod.example.test"]
    assert report["verify"] == [f"prod: GET {check['url']} 200"]
    assert not any("Did the new key pass" in p for p in prompts)
    assert value(fake, "prod:/vendor-x:VENDOR_X_SECRET") == "new-secret"
    assert value(fake, "prod:/vendor-x:VENDOR_X_ZONE") == "prod.example.test"
    assert "new-secret" not in str(report) and "old-secret" not in str(report)


def test_a_single_token_check_runs_per_env(run):
    context, _prompts, requests, _cleared = run
    fake = FakeStore(TOKEN)
    check = {"url": "https://api.example.test/me", "headers": {"X-Key": "{ORDERS_KEY}"}}

    report = runner.rotate(
        token_credential(verify_http=[check]), context(fake), execute=True
    )

    assert len(requests) == 2
    assert report["verify"] == [
        f"dev: GET {check['url']} 200",
        f"prod: GET {check['url']} 200",
    ]
    assert {value(fake, loc) for loc in TOKEN} == {"new-token"}


def test_failed_http_check_writes_nothing(run):
    context, _prompts, _requests, cleared = run
    fake = FakeStore(PAIR)
    check = {"url": "https://api.example.test/", "basic_auth": ["{VENDOR_X_KEY}", "old"]}

    with pytest.raises(RotationError, match="401"):
        runner.rotate(pair_credential(verify_http=check), context(fake), execute=True)
    assert fake.batches == []
    assert cleared == [True]


def test_keys_no_check_names_go_to_the_operator(run):
    context, prompts, requests, _cleared = run
    fake = FakeStore(PAIR)
    check = {
        "url": "https://relay.{VENDOR_X_ZONE}/keys",
        "basic_auth": ["{VENDOR_X_KEY}", "new"],
        "envs": ["prod"],
    }

    report = runner.rotate(
        pair_credential(verify_http=check), context(fake), execute=True
    )

    assert len(requests) == 1
    assert report["verify"][-1] == "operator confirmed VENDOR_X_SECRET"
    assert any("Did the new key pass" in p for p in prompts)
