# SPDX-License-Identifier: FSL-1.1-ALv2
"""The Kubernetes store against a fake API server's core v1 Secrets (no cluster runs in CI)."""

import base64
import itertools
import json

import httpx
import pytest

from freshkey.model import Location
from freshkey.secret import RotationError, Secret
from freshkey.stores.kubernetes import KubernetesStore
from freshkey.testing import StoreContract

A, B, OTHER = (
    Location.parse(text)
    for text in ("prod:/vendor:A", "prod:/vendor:B", "prod:/elsewhere:C")
)
NAMESPACE = "prod"


class FakeApiServer:
    """Secrets in namespaces, a cluster-wide `resourceVersion` bumped on every write, and a PUT refused with 409
    unless it carries the stored object's `resourceVersion`."""

    def __init__(self):
        self.secrets: dict[tuple[str, str], dict] = {}
        self._versions = itertools.count(100)
        self._uids = itertools.count(1)

    def put_key(self, namespace: str, name: str, key: str, value: str) -> None:
        secret = self.secrets.setdefault(
            (namespace, name),
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "type": "Opaque",
                "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{next(self._uids)}"},
                "data": {},
            },
        )
        secret["data"][key] = base64.b64encode(value.encode()).decode()
        secret["metadata"]["resourceVersion"] = str(next(self._versions))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        _, api, version, namespaces, namespace, kind, name = request.url.path.split("/")
        assert (api, version, namespaces, kind) == ("api", "v1", "namespaces", "secrets")
        stored = self.secrets.get((namespace, name))
        if stored is None:
            return httpx.Response(404, json={"kind": "Status", "reason": "NotFound"})
        if request.method == "GET":
            return httpx.Response(200, json=stored)
        if request.method == "PUT":
            body = json.loads(request.content)
            if body["metadata"].get("resourceVersion") != stored["metadata"]["resourceVersion"]:
                return httpx.Response(409, json={"kind": "Status", "reason": "Conflict"})
            for value in body["data"].values():
                base64.b64decode(value, validate=True)
            body["metadata"]["resourceVersion"] = str(next(self._versions))
            self.secrets[(namespace, name)] = body
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected {request.method} {request.url}")


def secret_name(location: Location) -> str:
    return ".".join(p for p in location.path.split("/") if p)


@pytest.fixture
def api():
    api = FakeApiServer()
    for location, value in ((A, "alpha"), (B, "beta"), (OTHER, "gamma")):
        api.put_key(NAMESPACE, secret_name(location), location.key, value)
    return api


class TestKubernetesStore(StoreContract):
    refuses_concurrent_change = False

    @pytest.fixture
    def store(self, api):
        client = httpx.Client(base_url="https://cluster.test", transport=httpx.MockTransport(api))
        return KubernetesStore({"prod": (client, NAMESPACE)})

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, api):
        return lambda location, value: api.put_key(
            NAMESPACE, secret_name(location), location.key, value
        )

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("prod", "/Vendor", "A"): Secret("x")}]

    def test_a_dashed_segment_and_a_nested_path_are_two_secrets(self, store, api):
        api.put_key(NAMESPACE, "a.b", "X", "nested")
        assert store.get_secret(Location("prod", "/a/b", "X")).value.reveal() == "nested"
        with pytest.raises(RotationError, match="no Secret prod/a-b"):
            store.get_secret(Location("prod", "/a-b", "X"))
