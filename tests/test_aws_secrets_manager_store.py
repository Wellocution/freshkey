# SPDX-License-Identifier: FSL-1.1-ALv2
"""The AWS Secrets Manager store against a fake boto3 client and, with FRESHKEY_IT_AWS_ENDPOINT set and boto3
installed, against LocalStack or moto (FRESHKEY_IT_AWS_SERVER=moto, which `tests/servers.sh` starts)."""

import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from time import sleep, time
from types import SimpleNamespace

import pytest

from freshkey.model import Location
from freshkey.secret import RotationError, Secret
from freshkey.stores.aws_secrets_manager import AwsSecretsManagerStore, from_settings
from freshkey.testing import StoreContract

from .conformance import conforming

A, B, OTHER = (
    Location.parse(text)
    for text in ("prod:/vendor:A", "prod:/vendor:B", "prod:/elsewhere:C")
)


class FakeClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeSecretsManager:
    """The Secrets Manager calls the store makes, on one region: versions dated to the millisecond, `AWSCURRENT` and
    `AWSPREVIOUS` moving on every put, and only labeled versions in `VersionIdsToStages`. `before_put` runs inside
    a put, before it lands, as another client's write would."""

    exceptions = SimpleNamespace(ClientError=FakeClientError)
    meta = SimpleNamespace(region_name="us-east-1")

    def __init__(self):
        self.secrets: dict[str, dict] = {}
        self.before_put = None
        self._clock = (
            datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(milliseconds=n)
            for n in range(10**6)
        )

    def _find(self, secret_id: str) -> dict:
        for name, secret in self.secrets.items():
            if secret_id in (name, secret["ARN"]):
                return secret
        raise FakeClientError("ResourceNotFoundException")

    def create_secret(self, Name: str, SecretString: str) -> dict:
        arn = f"arn:aws:secretsmanager:us-east-1:000000000000:secret:{Name}-{secrets.token_hex(3)}"
        self.secrets[Name] = {"Name": Name, "ARN": arn, "versions": {}, "order": []}
        return self.put_secret_value(SecretId=Name, SecretString=SecretString, ClientRequestToken=str(uuid.uuid4()))

    def put_secret_value(self, SecretId: str, SecretString: str, ClientRequestToken: str) -> dict:
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook()
        secret = self._find(SecretId)
        for version in secret["versions"].values():
            version["stages"] = ["AWSPREVIOUS"] if "AWSCURRENT" in version["stages"] else []
        secret["versions"][ClientRequestToken] = {
            "string": SecretString,
            "created": next(self._clock),
            "stages": ["AWSCURRENT"],
        }
        secret["order"].append(ClientRequestToken)
        return {"ARN": secret["ARN"], "Name": secret["Name"], "VersionId": ClientRequestToken}

    def get_secret_value(self, SecretId: str, VersionStage: str = "AWSCURRENT", VersionId: str | None = None) -> dict:
        secret = self._find(SecretId)
        if VersionId is None:
            [VersionId] = [v for v, data in secret["versions"].items() if VersionStage in data["stages"]]
        version = secret["versions"].get(VersionId)
        if version is None:
            raise FakeClientError("ResourceNotFoundException")
        return {
            "ARN": secret["ARN"],
            "Name": secret["Name"],
            "VersionId": VersionId,
            "SecretString": version["string"],
            "VersionStages": list(version["stages"]),
            "CreatedDate": version["created"],
        }

    def describe_secret(self, SecretId: str) -> dict:
        secret = self._find(SecretId)
        return {
            "ARN": secret["ARN"],
            "VersionIdsToStages": {
                v: list(data["stages"]) for v, data in secret["versions"].items() if data["stages"]
            },
        }

    def list_secret_version_ids(self, SecretId: str, IncludeDeprecated: bool = False, NextToken: str | None = None) -> dict:
        secret = self._find(SecretId)
        listed = [
            {"VersionId": v, "CreatedDate": secret["versions"][v]["created"], "VersionStages": secret["versions"][v]["stages"]}
            for v in secret["order"]
            if IncludeDeprecated or secret["versions"][v]["stages"]
        ]
        start = int(NextToken or 0)
        page = {"Versions": listed[start : start + 2]}
        if start + 2 < len(listed):
            page["NextToken"] = str(start + 2)
        return page

    def delete_secret(self, SecretId: str, ForceDeleteWithoutRecovery: bool) -> None:
        del self.secrets[self._find(SecretId)["Name"]]


class SecondApart:
    """A LocalStack client whose puts each land in a new second: LocalStack dates versions to the second, where AWS
    dates them to the millisecond, and the store numbers versions by that date."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    def put_secret_value(self, **arguments):
        sleep(1.05 - time() % 1)
        return self._client.put_secret_value(**arguments)

    def create_secret(self, **arguments):
        sleep(1.05 - time() % 1)
        return self._client.create_secret(**arguments)


def localstack_client():
    endpoint = os.environ.get("FRESHKEY_IT_AWS_ENDPOINT")
    if not endpoint:
        pytest.skip("set FRESHKEY_IT_AWS_ENDPOINT to run against LocalStack or moto")
    boto3 = pytest.importorskip("boto3")
    return SecondApart(
        boto3.client(
            "secretsmanager",
            region_name="us-east-1",
            endpoint_url=endpoint,
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
    )


class SecretsManager:
    """A name prefix of its own on the fake or LocalStack, written as another client would and deleted afterwards."""

    def __init__(self, client):
        self.client = client
        self.prefix = f"freshkey-test-{secrets.token_hex(4)}/"

    def name(self, location: Location) -> str:
        return f"{self.prefix}{location.env}{location.path}"

    def store(self) -> AwsSecretsManagerStore:
        return AwsSecretsManagerStore({"prod": (self.client, f"{self.prefix}prod/")})

    def seed(self, values: dict[Location, str]) -> None:
        by_name: dict[str, dict] = {}
        for location, value in values.items():
            by_name.setdefault(self.name(location), {})[location.key] = value
        for name, fields in by_name.items():
            self.client.create_secret(Name=name, SecretString=json.dumps(fields))
        self.names = list(by_name)

    def outside_write(self, location: Location, value: str) -> None:
        name = self.name(location)
        fields = json.loads(self.client.get_secret_value(SecretId=name)["SecretString"])
        self.client.put_secret_value(
            SecretId=name,
            SecretString=json.dumps({**fields, location.key: value}),
            ClientRequestToken=str(uuid.uuid4()),
        )

    def delete(self) -> None:
        for name in self.names:
            self.client.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)


@pytest.fixture(params=["fake", "localstack"])
def manager(request):
    manager = SecretsManager(
        localstack_client() if request.param == "localstack" else conforming(FakeSecretsManager(), "secretsmanager")
    )
    manager.seed({A: "alpha", B: "beta", OTHER: "gamma"})
    yield manager
    manager.delete()


def skip_on_moto_history(request) -> None:
    if request.node.callspec.params["manager"] == "localstack" and os.environ.get("FRESHKEY_IT_AWS_SERVER") == "moto":
        pytest.skip("moto redates every listed version to its latest stage move, so history runs on the fake and LocalStack")


class TestAwsSecretsManagerStore(StoreContract):
    refuses_concurrent_change = False

    def test_secret_id_holds_and_history_matches_the_capability(self, subject, request):
        skip_on_moto_history(request)
        super().test_secret_id_holds_and_history_matches_the_capability(subject)

    def test_a_pin_selects_the_prior_version_and_refuses_it_served_again(self, subject, request):
        skip_on_moto_history(request)
        super().test_a_pin_selects_the_prior_version_and_refuses_it_served_again(subject)

    @pytest.fixture
    def store(self, manager):
        return manager.store()

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, manager):
        return manager.outside_write

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("dev", "/vendor", "A"): Secret("x")}]


def test_a_write_that_overwrote_another_client_raises_naming_the_versions():
    manager = SecretsManager(conforming(FakeSecretsManager(), "secretsmanager"))
    manager.seed({A: "alpha", B: "beta"})
    store = manager.store()
    [batch] = store.write_batches([{A: Secret("mine")}])
    manager.client.before_put = lambda: manager.outside_write(B, "theirs")
    with pytest.raises(RotationError, match="another client wrote") as raised:
        store.write(batch)
    assert "mine" not in str(raised.value) and "theirs" not in str(raised.value)


@pytest.mark.parametrize("staging_prefix", ["", "app/", "app/staging/"])
def test_two_environments_that_could_name_the_same_secret_are_refused(tmp_path, staging_prefix):
    pytest.importorskip("boto3")
    environments = {"prod": {"region": "us-east-1", "prefix": "app/"}, "staging": {"region": "us-east-1", "prefix": staging_prefix}}
    with pytest.raises(RotationError, match="could name the same secret"):
        from_settings({"environments": environments}, tmp_path)
