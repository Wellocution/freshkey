# SPDX-License-Identifier: FSL-1.1-ALv2
"""HashiCorp Vault's KV version 2 secrets engine as a secret store, over its HTTP API.

`env:/a/b:KEY` is the field `KEY` of the KV secret `<prefix>/a/b` in the environment's mount. Versions are Vault's
integers; the secret id carries the secret's creation time, so a secret deleted and recreated (its versions restart
at 1) reads as another secret and an old pin refuses. A write replaces its keys in one KV secret with a check-and-set
on the version it read, so the other fields and any concurrent writer survive. A version deleted or aged out of the
mount's `max_versions` cannot be pinned or rolled back to: on a shared path, keep one credential per KV secret.

Signs in with a token (from an environment variable or a file) or AppRole.
"""

import os
from datetime import datetime
from pathlib import Path

import httpx

from .. import grant_checks
from ..model import Location, SecretRecord, VersionRecord
from ..permissions import Grant, Permissions
from ..secret import RotationError, Secret, require_https, shown
from ..store import NoTopology
from .batching import (
    CONFLICT_ATTEMPTS,
    NativeWrite,
    planned_writes,
    require_unchanged,
    text_field,
)
from . import VAULT_KV2, refuse_overlapping_lanes


def _check(response: httpx.Response, what: str) -> None:
    if not response.is_success:
        raise RotationError(f"Vault {what} returned {response.status_code}")


class _Transport(httpx.HTTPTransport):
    """Turns a connection or TLS failure into one value-free line that names it, such as https against a dev server's
    http ("wrong version number"), and keeps a refusal or timeout readable as transient."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except httpx.TransportError as error:
            raise RotationError(
                f"Vault {request.method} {request.url.path} failed: {shown(error)}"
            ) from None


def _cas_mismatch(response: httpx.Response) -> bool:
    return response.status_code == 400 and any(
        "check-and-set" in error for error in response.json().get("errors", [])
    )


class VaultKv2Store(NoTopology):
    capabilities = VAULT_KV2.capabilities

    def __init__(self, client: httpx.Client, environments: dict[str, tuple[str, str]]):
        """`client` has Vault's address as its base URL and the token header; `environments` maps each environment to
        its mount and path prefix."""
        refuse_overlapping_lanes(
            "vault-kv2",
            {env: (mount, [part for part in prefix.split("/") if part]) for env, (mount, prefix) in environments.items()},
        )
        self._client = client
        self._environments = dict(environments)

    def _kv(self, location: Location) -> tuple[str, str]:
        return _kv(self._environments, location)

    def _get(self, url: str, params: dict | None = None) -> dict | None:
        response = self._client.get(url, params=params)
        if response.status_code == 404:
            return None
        _check(response, f"GET {url}")
        return response.json()["data"]

    def _read(self, location: Location) -> tuple[dict, int]:
        mount, path = self._kv(location)
        data = self._get(f"/v1/{mount}/data/{path}")
        if data is None:
            raise RotationError(f"{location}: no Vault secret at {mount}/{path}")
        return data["data"], data["metadata"]["version"]

    def _value(self, location: Location) -> Secret:
        fields, _ = self._read(location)
        return text_field(fields, location.key, f"{location} (Vault {'/'.join(self._kv(location))})")

    def get_secret(self, location: Location) -> SecretRecord:
        mount, path = self._kv(location)
        fields, version = self._read(location)
        value = text_field(fields, location.key, f"{location} (Vault {mount}/{path})")
        metadata = self._get(f"/v1/{mount}/metadata/{path}")
        if metadata is None:
            raise RotationError(f"{location}: Vault {mount}/{path} was deleted while read")
        secret_id = f"{mount}:{path}@{metadata['created_time']}#{location.key}"
        return SecretRecord(location, secret_id, version, value)

    def get_version(self, location: Location, version: int) -> VersionRecord:
        mount, path = self._kv(location)
        data = self._get(f"/v1/{mount}/data/{path}", {"version": version})
        if data is None or data["data"] is None or data["metadata"]["version"] != version:
            raise RotationError(
                f"{location}: Vault {mount}/{path} version {version} is deleted, destroyed or missing"
            )
        where = f"{location} (Vault {mount}/{path} version {version})"
        return VersionRecord("", version, text_field(data["data"], location.key, where))

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        rest, _, key = secret_id.rpartition("#")
        where, _, created = rest.rpartition("@")
        mount, _, path = where.partition(":")
        metadata = self._get(f"/v1/{mount}/metadata/{path}")
        if metadata is None or metadata["created_time"] != created:
            raise RotationError(f"Vault {mount}/{path} was deleted or recreated since {created}")
        records = []
        for number, info in sorted(metadata["versions"].items(), key=lambda item: int(item[0])):
            # A `delete_version_after` mount sets every live version's deletion_time ahead; the data GET's 404 decides.
            if info["destroyed"]:
                continue
            data = self._get(f"/v1/{mount}/data/{path}", {"version": number})
            if data is None or data["data"] is None or key not in data["data"]:
                continue
            value = text_field(data["data"], key, f"Vault {mount}/{path} version {number}")
            records.append(
                VersionRecord("", int(number), value, datetime.fromisoformat(info["created_time"]))
            )
        return records

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[NativeWrite]:
        """One write per KV secret, holding every group's values for it."""
        return planned_writes(groups, lambda loc: "/".join(self._kv(loc)), self._value)

    def write(self, batch: NativeWrite) -> None:
        mount, path = self._kv(batch.locations[0])
        for _ in range(CONFLICT_ATTEMPTS):
            fields, version = self._read(batch.locations[0])
            require_unchanged(
                batch,
                {key: text_field(fields, key, f"Vault {mount}/{path}") for key in batch.planned},
            )
            replaced = {loc.key: value.reveal() for loc, value in batch.values.items()}
            response = self._client.post(
                f"/v1/{mount}/data/{path}",
                json={"options": {"cas": version}, "data": {**fields, **replaced}},
            )
            if not _cas_mismatch(response):
                _check(response, f"write {mount}/{path}")
                return
        raise RotationError(f"{batch}: another client kept writing Vault {mount}/{path}; nothing written")

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return None

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return []

    def permissions(self, locations: list[Location]) -> Permissions:
        return _permissions(self._environments, locations)

    def doctor(self, locations: list[Location]) -> grant_checks.Checked:
        return grant_checks.vault(self._client, self.permissions(locations).grants)

    def create_throwaway(self, values: dict[Location, str]) -> None:
        """Creates one KV secret holding `values`, refusing (check-and-set 0) when it already exists."""
        [(mount, path)] = {self._kv(location) for location in values}
        response = self._client.post(
            f"/v1/{mount}/data/{path}",
            json={"options": {"cas": 0}, "data": {location.key: value for location, value in values.items()}},
        )
        _check(response, f"create {mount}/{path}")

    def delete_throwaway(self, locations: list[Location]) -> None:
        for mount, path in sorted({self._kv(location) for location in locations}):
            _check(self._client.delete(f"/v1/{mount}/metadata/{path}"), f"delete {mount}/{path}")


def _kv(environments: dict[str, tuple[str, str]], location: Location) -> tuple[str, str]:
    lane = environments.get(location.env)
    if lane is None:
        raise RotationError(f"{location}: no Vault mount for environment {location.env}")
    mount, prefix = lane
    parts = [part for part in [*prefix.split("/"), *location.path.split("/")] if part]
    if any(part in (".", "..") for part in parts):
        raise RotationError(f"{location}: path may not contain . or ..")
    if not parts:
        raise RotationError(f"{location}: names no KV path")
    return mount, "/".join(parts)


def _permissions(environments: dict[str, tuple[str, str]], locations: list[Location]) -> Permissions:
    """Read and update on each KV secret's data and read on its metadata: the store never creates a secret."""
    grants = set()
    for location in locations:
        mount, path = _kv(environments, location)
        grants |= {
            Grant("vault", "read", f"{mount}/data/{path}"),
            Grant("vault", "update", f"{mount}/data/{path}"),
            Grant("vault", "read", f"{mount}/metadata/{path}"),
        }
    return Permissions(grants=grants)


def _lanes(config: dict) -> dict[str, tuple[str, str]]:
    return {env: (entry["mount"], entry.get("prefix", "")) for env, entry in config["environments"].items()}


def settings_permissions(config: dict, locations: list[Location]) -> Permissions:
    return _permissions(_lanes(config), locations)


def _environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RotationError(f"vault-kv2: environment variable {name} is not set")
    return value


def _token(client: httpx.Client, auth: dict, base: Path) -> str:
    if auth["method"] == "token":
        if auth.get("token_file"):
            return (base / Path(auth["token_file"]).expanduser()).read_text().strip()
        return _environment(auth["token_env"])
    if auth["method"] == "approle":
        response = client.post(
            f"/v1/auth/{auth.get('mount', 'approle')}/login",
            json={
                "role_id": _environment(auth["role_id_env"]),
                "secret_id": _environment(auth["secret_id_env"]),
            },
        )
        _check(response, "AppRole login")
        return response.json()["auth"]["client_token"]
    raise RotationError(f"vault-kv2: unknown auth method {auth['method']!r}")


def from_settings(config: dict, base: Path) -> VaultKv2Store:
    """`address`, optional `namespace`, `auth` ({method: token, token_env | token_file} or {method: approle,
    role_id_env, secret_id_env, mount}) and `environments` ({env: {mount, prefix}})."""
    require_https(config["address"], "vault-kv2 address")
    headers = {"X-Vault-Namespace": config["namespace"]} if config.get("namespace") else {}
    client = httpx.Client(base_url=config["address"], headers=headers, timeout=30, transport=_Transport())
    client.headers["X-Vault-Token"] = _token(client, config["auth"], base)
    return VaultKv2Store(client, _lanes(config))
