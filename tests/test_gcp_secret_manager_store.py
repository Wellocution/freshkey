# SPDX-License-Identifier: FSL-1.1-ALv2
"""The GCP Secret Manager store against a fake of the Secret Manager REST API (no emulator exists, and a real project
needs credentials and costs money)."""

import base64
import json

import httpx
import pytest

from freshkey.model import Location
from freshkey.secret import RotationError, Secret
from freshkey.stores.gcp_secret_manager import API, GcpSecretManagerStore
from freshkey.testing import StoreContract

A, B, OTHER = (
    Location.parse(text)
    for text in ("prod:/vendor:A", "prod:/vendor:B", "prod:/elsewhere:C")
)
PROJECT, NUMBER = "acme-prod", "123456789"


class FakeSecretManager:
    """The routes the store uses: secrets with numbered versions in one project, reachable by project id or number
    as GCP allows, names returned with the number, `latest`, disabled versions refused with FAILED_PRECONDITION, and
    `addVersion` with no precondition. `before_add` runs inside an add, before it lands, as another client's would."""

    def __init__(self):
        self.secrets: dict[str, dict] = {}
        self.before_add = None

    def add(self, name: str, value: str) -> int:
        secret = self.secrets.setdefault(name, {"createTime": f"2026-11-01T00:00:0{len(self.secrets)}Z", "versions": []})
        secret["versions"].append({"data": base64.b64encode(value.encode()).decode(), "state": "ENABLED"})
        return len(secret["versions"])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        resource, _, verb = request.url.path.partition(":")
        _, api, projects, project, kind, name, *versions = resource.split("/")
        assert (api, projects, kind) == ("v1", "projects", "secrets") and project in (PROJECT, NUMBER)
        version = versions[1] if len(versions) > 1 else None
        secret = self.secrets.get(name)
        if secret is None:
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
        base = "/".join(("projects", NUMBER, "secrets", name))
        if request.method == "GET" and not verb and not versions:
            return httpx.Response(200, json={"name": base, "createTime": secret["createTime"]})
        if request.method == "GET" and not verb:
            listed = [
                {"name": f"{base}/versions/{n}", "state": v["state"]}
                for n, v in reversed(list(enumerate(secret["versions"], 1)))
                if request.url.params.get("filter") != "state:ENABLED" or v["state"] == "ENABLED"
            ]
            return httpx.Response(200, json={"versions": listed, "totalSize": len(listed)})
        if request.method == "GET" and verb == "access":
            number = len(secret["versions"]) if version == "latest" else int(version)
            if not 1 <= number <= len(secret["versions"]):
                return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
            found = secret["versions"][number - 1]
            if found["state"] != "ENABLED":
                return httpx.Response(400, json={"error": {"status": "FAILED_PRECONDITION"}})
            payload = {"data": found["data"]} if found["data"] else {}
            return httpx.Response(200, json={"name": f"{base}/versions/{number}", "payload": payload})
        if request.method == "POST" and verb == "addVersion":
            if self.before_add:
                hook, self.before_add = self.before_add, None
                hook()
            data = json.loads(request.content)["payload"].get("data", "")
            secret["versions"].append({"data": data, "state": "ENABLED"})
            number = len(secret["versions"])
            return httpx.Response(200, json={"name": f"{base}/versions/{number}", "state": "ENABLED"})
        raise AssertionError(f"unexpected {request.method} {request.url}")


def secret_name(location: Location) -> str:
    return "-".join([*(p for p in location.path.split("/") if p), location.key])


@pytest.fixture
def fake():
    fake = FakeSecretManager()
    for location, value in ((A, "alpha"), (B, "beta"), (OTHER, "gamma")):
        fake.add(secret_name(location), value)
    return fake


class TestGcpSecretManagerStore(StoreContract):
    refuses_concurrent_change = False

    @pytest.fixture
    def store(self, fake):
        return GcpSecretManagerStore(
            httpx.Client(base_url=API, transport=httpx.MockTransport(fake)),
            {"prod": (PROJECT, "")},
        )

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, fake):
        return lambda location, value: fake.add(secret_name(location), value)

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("dev", "/vendor", "A"): Secret("x")}]

    def test_a_version_another_client_added_meanwhile_is_reported(self, store, fake):
        [batch] = store.write_batches([{A: Secret("mine")}])
        fake.before_add = lambda: fake.add(secret_name(A), "theirs")
        with pytest.raises(RotationError, match="another client added a version") as raised:
            store.write(batch)
        assert "mine" not in str(raised.value) and "theirs" not in str(raised.value)

    def test_a_dash_inside_a_segment_or_key_is_refused(self, store):
        for location in (Location("prod", "/vendor-x", "A"), Location("prod", "/vendor", "A-B")):
            with pytest.raises(RotationError, match="holding '-'"):
                store.get_secret(location)
