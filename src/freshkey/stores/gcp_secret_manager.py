# SPDX-License-Identifier: FSL-1.1-ALv2
"""Google Cloud Secret Manager as a secret store, over its REST API with Application Default Credentials.

GCP versions one payload per secret, and secret ids allow only `[A-Za-z0-9_-]`, so each key is its own secret:
`env:/a/b:KEY` is the secret `<prefix>a-b-KEY` in the environment's project (`/` alone gives `<prefix>KEY`, the
layout Infisical's GCP sync writes); a segment or key holding `-` is refused, so two locations never share an id.
Versions are GCP's integers; the secret id carries the secret's creation time, so
a secret deleted and recreated reads as another secret and an old pin refuses. Disabled and destroyed versions
cannot be pinned or rolled back to.

A write is one batch per path, adding one version to each key's secret: not atomic across keys, which the core's
written-state handling already covers. GCP has no conditional add, so the store reads each secret's latest version
first, refuses when a key changed since the write was planned, and after adding checks the new version is the one
after it read; otherwise another client added a version in between and the store raises.
"""

import base64
import binascii
import re
from datetime import datetime
from pathlib import Path

import httpx

from .. import grant_checks
from ..model import Location, SecretRecord, VersionRecord
from ..permissions import Grant, Permissions
from ..secret import RotationError, Secret
from ..store import NoTopology
from .batching import NativeWrite, planned_writes, require_unchanged
from . import GCP_SECRET_MANAGER, refuse_overlapping_lanes

API = "https://secretmanager.googleapis.com/v1/"
SECRET_NAME = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
PERMISSIONS = (
    "secretmanager.secrets.get",
    "secretmanager.versions.access",
    "secretmanager.versions.add",
    "secretmanager.versions.list",
)


def _check(response: httpx.Response, what: str) -> None:
    if not response.is_success:
        raise RotationError(f"Secret Manager {what} returned {response.status_code}")


def _number(version_name: str) -> int:
    return int(version_name.rsplit("/", 1)[1])


def _payload(response: dict, where: str) -> Secret:
    try:
        return Secret(base64.b64decode(response["payload"].get("data", "")).decode())
    except (binascii.Error, UnicodeDecodeError):
        raise RotationError(f"{where}: payload is not UTF-8 text") from None


def _lane(environments: dict[str, tuple[str, str]], location: Location) -> tuple[str, str]:
    lane = environments.get(location.env)
    if lane is None:
        raise RotationError(f"{location}: no GCP project for environment {location.env}")
    return lane


def _secret(environments: dict[str, tuple[str, str]], location: Location) -> str:
    project, prefix = _lane(environments, location)
    parts = [*(p for p in location.path.split("/") if p), location.key]
    if any("-" in part for part in parts):
        raise RotationError(f"{location}: a path segment or key holding '-' could share its secret id with another location")
    name = prefix + "-".join(parts)
    if not SECRET_NAME.match(name):
        raise RotationError(f"{location}: {name} is not a valid Secret Manager secret id")
    return f"projects/{project}/secrets/{name}"


def _permissions(environments: dict[str, tuple[str, str]], locations: list[Location]) -> Permissions:
    return Permissions(
        grants={Grant("gcp", permission, _secret(environments, location)) for location in locations for permission in PERMISSIONS}
    )


def _lanes(config: dict) -> dict[str, tuple[str, str]]:
    return {env: (entry["project"], entry.get("prefix", "")) for env, entry in config["environments"].items()}


def settings_permissions(config: dict, locations: list[Location]) -> Permissions:
    return _permissions(_lanes(config), locations)


class GcpSecretManagerStore(NoTopology):
    capabilities = GCP_SECRET_MANAGER.capabilities

    def __init__(self, client: httpx.Client, environments: dict[str, tuple[str, str]]):
        """`client` has the API as its base URL and signs requests; `environments` maps each environment to its project
        and secret name prefix."""
        refuse_overlapping_lanes("gcp-secret-manager", environments)
        self._client = client
        self._environments = dict(environments)

    def _lane(self, location: Location) -> tuple[str, str]:
        return _lane(self._environments, location)

    def _secret(self, location: Location) -> str:
        return _secret(self._environments, location)

    def _json(self, method: str, url: str, where: str, **arguments) -> dict:
        response = self._client.request(method, url, **arguments)
        if response.status_code == 404:
            raise RotationError(f"{where}: not found")
        _check(response, f"{method} {url}")
        return response.json()

    def _latest(self, location: Location) -> tuple[int, Secret]:
        secret = self._secret(location)
        accessed = self._json("GET", f"{secret}/versions/latest:access", f"{location} ({secret})")
        return _number(accessed["name"]), _payload(accessed, f"{location} ({secret})")

    def get_secret(self, location: Location) -> SecretRecord:
        secret = self._secret(location)
        version, value = self._latest(location)
        described = self._json("GET", secret, f"{location} ({secret})")
        return SecretRecord(
            location, f"{described['name']}@{described['createTime']}", version, value
        )

    def get_version(self, location: Location, version: int) -> VersionRecord:
        secret = self._secret(location)
        where = f"{location} ({secret} version {version})"
        if version < 1:
            raise RotationError(f"{where}: not a version number")
        response = self._client.get(f"{secret}/versions/{version}:access")
        if response.status_code in (400, 404):
            raise RotationError(f"{where}: disabled, destroyed or missing")
        _check(response, f"access {secret} version {version}")
        accessed = response.json()
        return VersionRecord("", _number(accessed["name"]), _payload(accessed, where))

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        secret, _, created = secret_id.rpartition("@")
        described = self._json("GET", secret, secret)
        if described["createTime"] != created:
            raise RotationError(f"{secret} was deleted and recreated since {created}")
        records, token = [], None
        while True:
            page = self._json(
                "GET",
                f"{secret}/versions",
                secret,
                params={"filter": "state:ENABLED", **({"pageToken": token} if token else {})},
            )
            for listed in page.get("versions", []):
                accessed = self._json("GET", f"{listed['name']}:access", listed["name"])
                records.append(
                    VersionRecord(
                        "",
                        _number(listed["name"]),
                        _payload(accessed, listed["name"]),
                        datetime.fromisoformat(listed["createTime"]) if listed.get("createTime") else None,
                    )
                )
            token = page.get("nextPageToken")
            if not token:
                return records

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[NativeWrite]:
        """One write per path: each key is its own secret, so a batch adds one version per key, in key order."""
        return planned_writes(groups, lambda loc: f"{self._lane(loc)[0]}:{loc.path}", self._value)

    def _value(self, location: Location) -> Secret:
        return self._latest(location)[1]

    def write(self, batch: NativeWrite) -> None:
        latest = {location: self._latest(location) for location in batch.locations}
        require_unchanged(batch, {loc.key: value for loc, (_, value) in latest.items()})
        for location in batch.locations:
            secret = self._secret(location)
            data = base64.b64encode(batch.values[location].reveal().encode()).decode()
            added = self._json(
                "POST", f"{secret}:addVersion", f"{location} ({secret})", json={"payload": {"data": data}}
            )
            if _number(added["name"]) != latest[location][0] + 1:
                raise RotationError(
                    f"{batch}: another client added a version to {secret} around this write, which read version "
                    f"{latest[location][0]} and added {_number(added['name'])}"
                )

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return None

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return []

    def permissions(self, locations: list[Location]) -> Permissions:
        return _permissions(self._environments, locations)

    def _held(self, resource: str, permissions: list[str]) -> set[str]:
        return set(
            self._json(
                "POST", f"{resource}:testIamPermissions", resource, json={"permissions": permissions}
            ).get("permissions", [])
        )

    def doctor(self, locations: list[Location]) -> grant_checks.Checked:
        """Each secret's own testIamPermissions, so a grant on the secret or anywhere above it counts."""
        return grant_checks.gcp(self._held, self.permissions(locations).grants)

    def create_throwaway(self, values: dict[Location, str]) -> None:
        """One secret per key, each with one version; GCP refuses an id that exists. A failure part-way deletes the
        secrets this call made before raising."""
        made = []
        try:
            for location, value in values.items():
                secret = self._secret(location)
                parent, _, secret_id = secret.rpartition("/secrets/")
                self._json(
                    "POST",
                    f"{parent}/secrets",
                    secret,
                    params={"secretId": secret_id},
                    json={"replication": {"automatic": {}}},
                )
                made.append(location)
                self._json(
                    "POST",
                    f"{secret}:addVersion",
                    secret,
                    json={"payload": {"data": base64.b64encode(value.encode()).decode()}},
                )
        except Exception as error:
            try:
                self.delete_throwaway(made)
            except Exception as cleanup:
                error.add_note(f"cleanup of {[str(location) for location in made]} failed: {type(cleanup).__name__}")
            raise

    def delete_throwaway(self, locations: list[Location]) -> None:
        for secret in sorted({self._secret(location) for location in locations}):
            self._json("DELETE", secret, secret)


class GoogleAuth(httpx.Auth):
    """A bearer token from the google-auth credentials `load()` returns, called on the first request, and refreshed
    through httpx when it has expired."""

    def __init__(self, load):
        self._load = load
        self._credentials = None

    def auth_flow(self, request: httpx.Request):
        if self._credentials is None:
            self._credentials = self._load()
        if not self._credentials.valid:
            self._credentials.refresh(_TokenRequest())
        request.headers["Authorization"] = f"Bearer {self._credentials.token}"
        yield request


class _TokenResponse:
    def __init__(self, response: httpx.Response):
        self.status = response.status_code
        self.headers = response.headers
        self.data = response.content


class _TokenRequest:
    """google-auth's transport callable, over httpx rather than the `requests` package it defaults to."""

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        return _TokenResponse(
            httpx.request(method, url, content=body, headers=headers, timeout=timeout or 30)
        )


def from_settings(config: dict, base: Path) -> GcpSecretManagerStore:
    """`environments` ({env: {project, prefix}}); credentials are Application Default Credentials."""
    import google.auth

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return GcpSecretManagerStore(
        httpx.Client(base_url=API, auth=GoogleAuth(lambda: credentials), timeout=30), _lanes(config)
    )
