# SPDX-License-Identifier: FSL-1.1-ALv2
import json

import pytest

from freshkey import runner
from freshkey.stores.infisical import build_batch_requests
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.contrib.providers import heroku_authorization as heroku_module
from freshkey.secret import RotationError, Secret

from freshkey.testing import FakeStore, from_entry

NEW = "tok_NEWTOKENVALUE0123456789"


def hub_values(token: str) -> dict[Location, Secret]:
    value = Secret(token)
    return {
        Location(env, "/vendor", key): value
        for env in ("prod", "staging", "dev")
        for key in ("VENDOR_TOKEN", "VENDOR_API_TOKEN")
    }


def test_one_request_per_env_with_every_key():
    requests = build_batch_requests(hub_values(NEW), "project")
    assert [r.env for r in requests] == ["dev", "prod", "staging"]
    for request in requests:
        body = json.loads(request.body)
        assert (body["environment"], body["secretPath"]) == (
            request.env,
            "/vendor",
        )
        assert {s["secretKey"]: s["secretValue"] for s in body["secrets"]} == {
            "VENDOR_TOKEN": NEW,
            "VENDOR_API_TOKEN": NEW,
        }


def test_value_only_in_the_body():
    for request in build_batch_requests(hub_values(NEW), "project"):
        assert NEW not in request.url_path
        assert NEW not in repr(request)
        assert NEW not in " ".join(request.keys)
        assert NEW in request.body.decode()


def test_two_folders_in_one_env_is_refused():
    values = {
        Location("prod", "/team/a", "KEY"): Secret("x"),
        Location("prod", "/team/b", "KEY"): Secret("x"),
    }
    with pytest.raises(RotationError, match="one batch request per env"):
        build_batch_requests(values, "project")


def test_secret_never_formats_its_value():
    secret = Secret(NEW)
    assert NEW not in f"{secret} {secret!r} {[secret]}"
    with pytest.raises(TypeError):
        json.dumps({"value": secret})


def test_only_references_is_refused(state_dir):
    fake = FakeStore(
        {"prod:/orders-api:PLATFORM_TOKEN": "${prod.platform.heroku.PLATFORM_TOKEN}"}
    )
    credential = from_entry(
        {
            "id": "x",
            "vendor": "heroku",
            "mechanism": "custom",
            "locations": ["prod:/orders-api:PLATFORM_TOKEN"],
        }
    )
    with pytest.raises(RotationError, match="no literal store location"):
        runner.rotate(
            credential, Context(store=fake, interactive=False), execute=True
        )


class FakeHerokuCli:
    def __init__(self, old_token: str):
        self.argv: list[list[str]] = []
        self.auths = [
            {
                "id": "old-auth",
                "description": "Heroku CLI",
                "updated_at": "2026-01-01T00:00:00Z",
                "scope": ["global"],
                "user": {"id": "user-1"},
                "access_token": {"token": old_token},
            }
        ]

    def __call__(self, args, **kwargs):
        self.argv.append(list(args))
        command = args[1]
        if command == "authorizations":
            out = json.dumps(self.auths)
        elif command == "authorizations:create":
            self.auths.append(
                {**self.auths[0], "id": "new-auth", "access_token": {"token": NEW}}
            )
            out = NEW + "\n"
        else:
            raise AssertionError(f"unexpected heroku {command}")
        return heroku_module.subprocess.CompletedProcess(args, 0, out, "")


class AccountResponse:
    status_code = 200

    @staticmethod
    def json():
        return {"id": "user-1"}


def test_heroku_rotation_keeps_tokens_out_of_argv_and_writes_once_per_env(
    state_dir, monkeypatch
):
    old = "HRKU-OLDTOKEN-abcdef"
    cli = FakeHerokuCli(old)
    monkeypatch.setattr(heroku_module.subprocess, "run", cli)
    monkeypatch.setattr(heroku_module.httpx, "get", lambda url, **kw: AccountResponse())
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    locations = [
        f"{env}:/platform/heroku:PLATFORM_TOKEN"
        for env in ("prod", "staging", "dev")
    ]
    reference = "prod:/orders-api:PLATFORM_TOKEN"
    fake = FakeStore(
        {
            **{loc: old for loc in locations},
            reference: "${prod.platform.heroku.PLATFORM_TOKEN}",
        }
    )
    credential = from_entry(
        {
            "id": "heroku-api-key",
            "vendor": "heroku",
            "mechanism": "custom",
            "locations": [*locations, reference],
            "consumers": [{"kind": "plain", "name": "heroku-orders-prod", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
        }
    )

    report = runner.rotate(
        credential, Context(store=fake, interactive=False), execute=True
    )

    assert len(fake.batches) == 3
    assert all(old not in arg and NEW not in arg for argv in cli.argv for arg in argv)
    assert report["new"]["authorization_id"] == "new-auth"
    assert list(report["old"]["authorizations"]) == ["old-auth"]
    assert {
        fake.get_secret(Location.parse(loc)).value.reveal() for loc in locations
    } == {NEW}
    assert (
        fake.get_secret(Location.parse(reference)).value.reveal()
        == "${prod.platform.heroku.PLATFORM_TOKEN}"
    )
    assert report["references"] == [reference]
    assert old not in json.dumps(report) and NEW not in json.dumps(report)
    assert (state_dir / "state.jsonl").read_text().count(NEW) == 0
