# SPDX-License-Identifier: FSL-1.1-ALv2
"""Kubernetes Secrets as a secret store, over the API server's core v1 API.

`env:/a/b:KEY` is `data.KEY` of the Secret `a.b` in the environment's namespace, on the cluster its kubeconfig context
names (or the cluster the engine runs in). Each path segment must already be a lowercase DNS-1123 label, so two paths
never name one Secret. Kubernetes keeps no past values (`resourceVersion` orders writes, it is not history), so the
store is unversioned: a pin holds a fingerprint, rollback goes forward only, and revoke needs a provider that revokes
by handle. A write PUTs the whole Secret back with the `resourceVersion` it read, so a concurrent writer's change
makes it conflict; it then re-reads and tries once more, keeping that writer's other keys. A Secret that External
Secrets Operator or another controller fills is overwritten from its source unseen: rotate it at that source.

Signs in as the pod's service account in a cluster (its token re-read on every request, since the kubelet rotates
it), or with a kubeconfig context whose user has a bearer `token` or `tokenFile`; client certificates and exec
plugins are not supported.
"""

import base64
import binascii
import os
import re
import ssl
from pathlib import Path

import httpx
import yaml

from .. import grant_checks
from ..model import Location, SecretRecord, Unversioned, VersionRecord
from ..permissions import Grant, Permissions
from ..secret import RotationError, Secret
from ..store import NoTopology
from .batching import CONFLICT_ATTEMPTS, NativeWrite, planned_writes, require_unchanged
from . import KUBERNETES

LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _check(response: httpx.Response, what: str) -> None:
    if not response.is_success:
        raise RotationError(f"Kubernetes {what} returned {response.status_code}")


def _decoded(secret: dict, key: str, where: str) -> Secret:
    data = secret.get("data") or {}
    if key not in data:
        raise RotationError(f"{where} has no key {key}")
    try:
        return Secret(base64.b64decode(data[key], validate=True).decode())
    except (binascii.Error, UnicodeDecodeError):
        raise RotationError(f"{where}: {key} is not UTF-8 text") from None


def _secret(namespaces: dict[str, str], location: Location) -> tuple[str, str]:
    """The namespace and name of the Secret holding `location`."""
    namespace = namespaces.get(location.env)
    if namespace is None:
        raise RotationError(f"{location}: no namespace for environment {location.env}")
    parts = [part for part in location.path.split("/") if part]
    name = ".".join(parts)
    if not parts or not all(LABEL.match(part) for part in parts) or len(name) > 253:
        raise RotationError(f"{location}: path must be lowercase DNS-1123 labels naming a Secret")
    return namespace, name


def _permissions(namespaces: dict[str, str], locations: list[Location]) -> Permissions:
    """get and update on each Secret by name; the store never creates or lists one."""
    grants = set()
    for location in locations:
        namespace, name = _secret(namespaces, location)
        secret = f"{namespace}/secrets/{name}"
        grants |= {Grant("kubernetes", "get", secret), Grant("kubernetes", "update", secret)}
    return Permissions(grants=grants)


def settings_permissions(config: dict, locations: list[Location]) -> Permissions:
    return _permissions({env: entry["namespace"] for env, entry in config["environments"].items()}, locations)


class KubernetesStore(NoTopology):
    capabilities = KUBERNETES.capabilities

    def __init__(self, environments: dict[str, tuple[httpx.Client, str]]):
        """`environments` maps each environment to a client for its cluster (API server base URL, credentials) and
        its namespace."""
        lanes = {(str(client.base_url), namespace) for client, namespace in environments.values()}
        if len(lanes) != len(environments):
            raise RotationError("kubernetes: each environment needs its own cluster and namespace")
        self._environments = dict(environments)

    def _object(self, location: Location) -> tuple[httpx.Client, str, str]:
        namespace, name = _secret(self._namespaces(), location)
        client = self._environments[location.env][0]
        return client, f"/api/v1/namespaces/{namespace}/secrets/{name}", f"{namespace}/{name}"

    def _namespaces(self) -> dict[str, str]:
        return {env: namespace for env, (_, namespace) in self._environments.items()}

    def _read(self, location: Location) -> dict:
        client, url, name = self._object(location)
        response = client.get(url)
        if response.status_code == 404:
            raise RotationError(f"{location}: no Secret {name}")
        _check(response, f"GET Secret {name}")
        return response.json()

    def _value(self, location: Location) -> Secret:
        return _decoded(self._read(location), location.key, f"{location} (Secret {self._object(location)[2]})")

    def get_secret(self, location: Location) -> SecretRecord:
        secret = self._read(location)
        where = f"{location} (Secret {self._object(location)[2]})"
        return SecretRecord(location, secret["metadata"]["uid"], 0, _decoded(secret, location.key, where))

    def get_version(self, location: Location, version: int) -> VersionRecord:
        raise Unversioned(f"{location}: Kubernetes Secrets keep no versions")

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        raise Unversioned(f"Secret {secret_id}: Kubernetes Secrets keep no versions")

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[NativeWrite]:
        """One write per Secret, holding every group's values for it."""
        return planned_writes(groups, lambda loc: self._object(loc)[2], self._value)

    def write(self, batch: NativeWrite) -> None:
        client, url, name = self._object(batch.locations[0])
        for _ in range(CONFLICT_ATTEMPTS):
            secret = self._read(batch.locations[0])
            require_unchanged(
                batch, {key: _decoded(secret, key, f"Secret {name}") for key in batch.planned}
            )
            replaced = {
                loc.key: base64.b64encode(value.reveal().encode()).decode()
                for loc, value in batch.values.items()
            }
            secret["data"] = {**(secret.get("data") or {}), **replaced}
            response = client.put(url, json=secret)
            if response.status_code != 409:
                _check(response, f"PUT Secret {name}")
                return
        raise RotationError(f"{batch}: another client kept writing Secret {name}; nothing written")

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return None

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return []

    def permissions(self, locations: list[Location]) -> Permissions:
        return _permissions(self._namespaces(), locations)

    def doctor(self, locations: list[Location]) -> grant_checks.Checked:
        """Each environment's cluster answers for its own credentials with a SelfSubjectAccessReview."""
        missing = []
        for env in sorted({location.env for location in locations}):
            mine = [location for location in locations if location.env == env]
            client = self._environments[env][0]
            missing += grant_checks.kubernetes(client, self.permissions(mine).grants).missing
        return grant_checks.Checked(missing)

    def create_throwaway(self, values: dict[Location, str]) -> None:
        """Creates one Opaque Secret holding `values`; Kubernetes refuses a name that exists."""
        [(client, url, name)] = {self._object(location) for location in values}
        namespace, _, secret = name.partition("/")
        data = {location.key: base64.b64encode(value.encode()).decode() for location, value in values.items()}
        response = client.post(
            f"/api/v1/namespaces/{namespace}/secrets",
            json={"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": {"name": secret}, "data": data},
        )
        _check(response, f"create Secret {name}")

    def delete_throwaway(self, locations: list[Location]) -> None:
        for client, url, name in {self._object(location) for location in locations}:
            _check(client.delete(url), f"delete Secret {name}")


class TokenFile(httpx.Auth):
    """A bearer token read from its file on every request, so a rotated token is picked up."""

    def __init__(self, path: Path):
        self._path = path

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self._path.read_text().strip()}"
        yield request


def _in_cluster() -> httpx.Client:
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    if not host:
        raise RotationError("kubernetes: no kubeconfig given and not running in a cluster")
    host = f"[{host}]" if ":" in host else host
    return httpx.Client(
        base_url=f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}",
        verify=ssl.create_default_context(cafile=SERVICE_ACCOUNT / "ca.crt"),
        auth=TokenFile(SERVICE_ACCOUNT / "token"),
        timeout=30,
    )


def _named(entries: list[dict], name: str, kind: str) -> dict:
    found = [entry[kind] for entry in entries if entry["name"] == name]
    if len(found) != 1:
        raise RotationError(f"kubeconfig: {kind} {name!r} is not defined exactly once")
    return found[0]


def _from_kubeconfig(path: Path, context_name: str | None) -> httpx.Client:
    try:
        kubeconfig = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise RotationError(f"kubernetes: no kubeconfig at {path}") from None
    context = _named(kubeconfig["contexts"], context_name or kubeconfig["current-context"], "context")
    cluster = _named(kubeconfig["clusters"], context["cluster"], "cluster")
    user = _named(kubeconfig["users"], context["user"], "user")
    if "certificate-authority-data" in cluster:
        verify = ssl.create_default_context(
            cadata=base64.b64decode(cluster["certificate-authority-data"]).decode()
        )
    elif "certificate-authority" in cluster:
        verify = ssl.create_default_context(cafile=path.parent / cluster["certificate-authority"])
    else:
        verify = ssl.create_default_context()
    if "token" in user:
        auth, headers = None, {"Authorization": f"Bearer {user['token']}"}
    elif "tokenFile" in user:
        auth, headers = TokenFile(path.parent / user["tokenFile"]), {}
    else:
        raise RotationError(
            f"kubeconfig user {context['user']!r}: only token and tokenFile users are supported"
        )
    return httpx.Client(
        base_url=cluster["server"], verify=verify, auth=auth, headers=headers, timeout=30
    )


def from_settings(config: dict, base: Path) -> KubernetesStore:
    """An optional `kubeconfig` (in-cluster service account without one) and `environments` ({env: {namespace,
    context}}; `context` defaults to the kubeconfig's current context)."""
    if not config.get("kubeconfig"):
        client = _in_cluster()
        return KubernetesStore(
            {env: (client, entry["namespace"]) for env, entry in config["environments"].items()}
        )
    path = base / Path(config["kubeconfig"]).expanduser()
    return KubernetesStore(
        {
            env: (_from_kubeconfig(path, entry.get("context")), entry["namespace"])
            for env, entry in config["environments"].items()
        }
    )
