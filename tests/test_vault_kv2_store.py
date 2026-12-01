# SPDX-License-Identifier: FSL-1.1-ALv2
"""The Vault KV v2 store against a fake of Vault's HTTP API and, with FRESHKEY_IT_VAULT_ADDR and
FRESHKEY_IT_VAULT_TOKEN set, against a real Vault (a `vault server -dev` container)."""

import json
import os
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from freshkey.model import Location
from freshkey.secret import RotationError, Secret
from freshkey.stores.vault_kv2 import VaultKv2Store
from freshkey.testing import StoreContract

A, B, OTHER = (
    Location.parse(text)
    for text in ("prod:/vendor:A", "prod:/vendor:B", "prod:/elsewhere:C")
)
FAKE_TOKEN = "fake-vault-token"


class FakeVault:
    """The KV v2 routes the store uses on one mount, `secret`: versioned data and metadata, check-and-set writes,
    and Vault's 404 (with null data) for a missing or deleted version. With `delete_version_after`, each version is
    written with a deletion_time that far ahead, as Vault does, and stays readable until then."""

    def __init__(self, delete_version_after: timedelta | None = None):
        self.secrets: dict[str, dict] = {}
        self.delete_version_after = delete_version_after
        self._clock = (
            datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(seconds=n)
            for n in range(10**6)
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("X-Vault-Token") != FAKE_TOKEN:
            return httpx.Response(403, json={"errors": ["permission denied"]})
        _, _, mount, kind, path = request.url.path.split("/", 4)
        assert mount == "secret"
        secret = self.secrets.get(path)
        if kind == "metadata" and request.method == "GET":
            if secret is None:
                return httpx.Response(404, json={"errors": []})
            return httpx.Response(200, json={"data": self._metadata(secret)})
        if kind == "data" and request.method == "GET":
            if secret is None:
                return httpx.Response(404, json={"errors": []})
            number = int(request.url.params.get("version") or len(secret["versions"]))
            if not 1 <= number <= len(secret["versions"]):
                return httpx.Response(404, json={"errors": []})
            version = secret["versions"][number - 1]
            body = {"data": version["data"], "metadata": {**self._version_metadata(version), "version": number}}
            return httpx.Response(404 if version["data"] is None else 200, json={"data": body})
        if kind == "data" and request.method == "POST":
            body = json.loads(request.content)
            current = len(secret["versions"]) if secret else 0
            cas = body.get("options", {}).get("cas")
            if cas is not None and cas != current:
                return httpx.Response(
                    400, json={"errors": ["check-and-set parameter did not match the current version"]}
                )
            self.put(path, body["data"])
            return httpx.Response(200, json={"data": {"version": current + 1}})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    def put(self, path: str, data: dict) -> None:
        created = next(self._clock)
        now = created.strftime("%Y-%m-%dT%H:%M:%SZ")
        deletion = (created + self.delete_version_after).strftime("%Y-%m-%dT%H:%M:%SZ") if self.delete_version_after else ""
        secret = self.secrets.setdefault(path, {"created_time": now, "versions": []})
        secret["versions"].append({"data": dict(data), "created_time": now, "deletion_time": deletion, "destroyed": False})

    @staticmethod
    def _version_metadata(version: dict) -> dict:
        return {key: version[key] for key in ("created_time", "deletion_time", "destroyed")}

    def _metadata(self, secret: dict) -> dict:
        return {
            "created_time": secret["created_time"],
            "current_version": len(secret["versions"]),
            "versions": {
                str(number): self._version_metadata(version)
                for number, version in enumerate(secret["versions"], 1)
            },
        }


def fake_client(fake: FakeVault | None = None) -> httpx.Client:
    return httpx.Client(
        base_url="http://vault.test",
        headers={"X-Vault-Token": FAKE_TOKEN},
        transport=httpx.MockTransport(fake or FakeVault()),
    )


def container_client() -> httpx.Client:
    address = os.environ.get("FRESHKEY_IT_VAULT_ADDR")
    if not address:
        pytest.skip("set FRESHKEY_IT_VAULT_ADDR and FRESHKEY_IT_VAULT_TOKEN to run against a real Vault")
    return httpx.Client(
        base_url=address, headers={"X-Vault-Token": os.environ["FRESHKEY_IT_VAULT_TOKEN"]}
    )


class Vault:
    """A KV prefix of its own on a fake or real Vault, written as another client would and deleted afterwards."""

    def __init__(self, client: httpx.Client, real: bool):
        self.client = client
        self.real = real
        self.prefix = f"freshkey-test-{secrets.token_hex(4)}"
        self.paths: set[str] = set()

    def path(self, location: Location) -> str:
        return f"{self.prefix}/{location.env}{location.path}"

    def store(self) -> VaultKv2Store:
        return VaultKv2Store(self.client, {"prod": ("secret", f"{self.prefix}/prod")})

    def seed(self, values: dict[Location, str]) -> None:
        for location, value in values.items():
            self.outside_write(location, value)

    def outside_write(self, location: Location, value: str) -> None:
        path = self.path(location)
        response = self.client.get(f"/v1/secret/data/{path}")
        fields = response.json()["data"]["data"] if response.status_code == 200 else {}
        self.client.post(
            f"/v1/secret/data/{path}", json={"data": {**fields, location.key: value}}
        ).raise_for_status()
        self.paths.add(path)

    def delete(self) -> None:
        for path in self.paths if self.real else ():
            self.client.delete(f"/v1/secret/metadata/{path}").raise_for_status()


@pytest.fixture(params=["fake", "container"])
def vault(request):
    real = request.param == "container"
    vault = Vault(container_client() if real else fake_client(), real)
    vault.seed({A: "alpha", B: "beta", OTHER: "gamma"})
    yield vault
    vault.delete()


class TestVaultKv2Store(StoreContract):
    refuses_concurrent_change = False

    @pytest.fixture
    def store(self, vault):
        return vault.store()

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, vault):
        return vault.outside_write

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("dev", "/vendor", "A"): Secret("x")}]


def test_versions_a_version_ttl_will_delete_later_are_still_listed():
    vault = Vault(fake_client(FakeVault(delete_version_after=timedelta(days=30))), real=False)
    vault.seed({A: "alpha"})
    vault.outside_write(A, "alpha-2")
    store = vault.store()
    listed = store.list_versions(store.get_secret(A).secret_id)
    assert [(v.version, v.value.reveal()) for v in listed] == [(1, "alpha"), (2, "alpha-2")]


def test_nested_prefixes_in_one_mount_are_refused_and_sibling_prefixes_are_not():
    client = httpx.Client(base_url="http://vault.test")
    with pytest.raises(RotationError, match="could name the same secret"):
        VaultKv2Store(client, {"prod": ("secret", "app"), "staging": ("secret", "app/staging")})
    VaultKv2Store(client, {"prod": ("secret", "app"), "staging": ("secret", "app2")})
    VaultKv2Store(client, {"prod": ("secret", "app"), "staging": ("other", "app")})
