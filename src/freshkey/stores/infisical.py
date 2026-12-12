# SPDX-License-Identifier: FSL-1.1-ALv2
import json
import math
import os
import re
import subprocess
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from time import monotonic

import httpx

from .. import installation, plugins, transient
from ..ambient import env_without_aws_keys, runner_mode
from ..model import (
    FolderDescription,
    FolderListing,
    FolderMissing,
    Location,
    SecretRecord,
    VersionRecord,
)
from ..secret import RotationError, Secret, require_https
from . import INFISICAL

BATCH_PATH = "/api/v3/secrets/batch/raw"
RATE_LIMIT_RETRIES = 5
OPERATOR_RETRIES = 2
RATE_LIMIT_ERROR = "Infisical rate limit (429) reached; rerun later."
RETRY_AFTER_CAP_S = 60
# The reach map re-describes its recorded folders on every check, several per unit, against the project's API rate limit.
# A read up to this old is reused unless a write (any non-GET request) through this client followed it;
# the one check right before a write (`stale_before_write`) reads fresh, since another client may have changed a folder.
DESCRIBE_REUSE_S = 60
ROTATOR_IDENTITY_ENV = "INFISICAL_ROTATOR_IDENTITY_ID"
ROTATOR_LOGIN_METHOD_ENV = "INFISICAL_ROTATOR_LOGIN_METHOD"
ROTATOR_LOGIN_METHODS = ("aws-iam", "gcp-id-token")
REFERENCE = re.compile(r"^\$\{([A-Za-z0-9_.-]+)\}$")
EMBEDDED_REFERENCE = re.compile(r"\$\{([A-Za-z0-9_.-]+)\}")


def configured_project() -> str | None:
    return installation.infisical_settings().get("project")


def configured_host() -> str | None:
    host = installation.infisical_settings().get("host")
    if host:
        require_https(host, "infisical host")
    return host


def wait_out_429(header: str | None, fallback: float) -> None:
    """Sleeps for a 429's `Retry-After`, at most `RETRY_AFTER_CAP_S`; `fallback` when the header is absent or garbage."""
    time.sleep(min(transient.retry_after(header, fallback), RETRY_AFTER_CAP_S))


@contextmanager
def unpaced(runner: bool):
    """No request budget shared with other processes: an operator's 429 waits out its `Retry-After` here."""
    yield wait_out_429


@cache
def _pacing():
    """The store setting `pacing: <name>`, a `freshkey.pacing` entry point: a `request_slot(runner)` context manager
    that spaces operator requests across processes and yields `cooldown(retry_after_header, fallback_s)` for a 429."""
    name = installation.infisical_settings().get("pacing")
    if not name:
        return unpaced
    return plugins.load(plugins.PACING, name)


@dataclass(frozen=True)
class BatchRequest:
    env: str
    path: str
    keys: tuple[str, ...]
    method: str
    url_path: str
    body: bytes
    locations: tuple[Location, ...] = ()

    def __repr__(self) -> str:
        return f"BatchRequest({self.method} {self.url_path} env={self.env} path={self.path} keys={list(self.keys)})"


def build_batch_requests(
    values: dict[Location, Secret], project_id: str | None = None
) -> list[BatchRequest]:
    """One PATCH per environment for this credential's values, keeping key pairs together."""
    project_id = project_id or configured_project()
    by_env: dict[str, dict[str, dict[str, Secret]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    for location, value in values.items():
        by_env[location.env][location.path][location.key] = value
    requests = []
    for env in sorted(by_env):
        paths = by_env[env]
        if len(paths) != 1:
            raise RotationError(
                f"{env}: keys span {sorted(paths)}; one batch request per env needs one folder. "
                "Keep the value in one canonical folder and point the others at it with references."
            )
        [(path, keys)] = paths.items()
        body = json.dumps(
            {
                "workspaceId": project_id,
                "environment": env,
                "secretPath": path,
                "secrets": [
                    {"secretKey": key, "secretValue": keys[key].reveal()}
                    for key in sorted(keys)
                ],
            }
        ).encode()
        requests.append(
            BatchRequest(
                env,
                path,
                tuple(sorted(keys)),
                "PATCH",
                BATCH_PATH,
                body,
                tuple(sorted(loc for loc in values if loc.env == env)),
            )
        )
    return requests


def combined_batch_requests(
    groups: list[dict[Location, Secret]], project_id: str | None = None
) -> list[BatchRequest]:
    """One PATCH per environment for several credentials' values, each item naming its own folder, so the folders a
    Secret Sync reads change in one transaction and Infisical queues that sync once rather than once per credential."""
    project_id = project_id or configured_project()
    for values in groups:
        build_batch_requests(values, project_id)
    by_env: dict[str, dict[Location, Secret]] = defaultdict(dict)
    for values in groups:
        for location, value in values.items():
            if location in by_env[location.env]:
                raise RotationError(f"{location} is written by two batched steps")
            by_env[location.env][location] = value
    requests = []
    for env in sorted(by_env):
        items = sorted(by_env[env].items())
        body = json.dumps(
            {
                "workspaceId": project_id,
                "environment": env,
                "secrets": [
                    {
                        "secretPath": loc.path,
                        "secretKey": loc.key,
                        "secretValue": value.reveal(),
                    }
                    for loc, value in items
                ],
            }
        ).encode()
        requests.append(
            BatchRequest(
                env,
                ",".join(sorted({loc.path for loc, _ in items})),
                tuple(f"{loc.path}:{loc.key}" for loc, _ in items),
                "PATCH",
                BATCH_PATH,
                body,
                tuple(loc for loc, _ in items),
            )
        )
    return requests


def batch_requests(
    groups: list[dict[Location, Secret]], project_id: str | None = None
) -> list[BatchRequest]:
    if len(groups) == 1:
        return build_batch_requests(groups[0], project_id)
    return combined_batch_requests(groups, project_id)


def _reference_target(location: Location, expression: str) -> Location:
    parts = expression.split(".")
    if len(parts) == 1:
        return Location(location.env, location.path, parts[0], location.store)
    return Location(
        parts[0], "/" + "/".join(parts[1:-1]), parts[-1], location.store
    )


def referenced_location(location: Location, value: Secret) -> Location | None:
    """Where a whole-value `${KEY}` or `${env.path.parts.KEY}` reference points, or None for a literal."""
    match = REFERENCE.match(value.reveal())
    return _reference_target(location, match.group(1)) if match else None


def references_in(location: Location, value: Secret) -> list[Location]:
    """Every location a value interpolates, whole-value or embedded (`postgres://${USER}@host`)."""
    return [
        _reference_target(location, expression)
        for expression in EMBEDDED_REFERENCE.findall(value.reveal())
    ]


def folder_description(data: dict) -> FolderDescription:
    """A raw folder read's shared keys with their versions and creation times, and the folders it imports."""
    shared = [s for s in data.get("secrets", []) if s.get("type", "shared") == "shared"]
    return FolderDescription(
        sorted((s["secretKey"], int(s["version"])) for s in shared),
        sorted((i["environment"], i["secretPath"]) for i in data.get("imports", [])),
        {s["secretKey"]: s["createdAt"] for s in shared if s.get("createdAt")},
    )


def _cli_token(args: list[str], env: dict[str, str] | None, failure: str) -> Secret:
    result = subprocess.run(
        ["infisical", *args, "--plain", "--silent"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
    )
    lines = result.stdout.strip().splitlines()
    if result.returncode != 0 or not lines:
        raise RotationError(failure)
    return Secret(lines[-1].strip())


def operator_token() -> Secret:
    return _cli_token(
        ["user", "get", "token"], None, "no Infisical session: run `infisical login`"
    )


def machine_identity_token() -> Secret:
    """The rotator machine identity, proven by the host's own cloud identity (its AWS role, or its GCP service account
    through the metadata server), never by injected AWS keys or a key file."""
    identity = os.environ.get(ROTATOR_IDENTITY_ENV)
    if not identity:
        raise RotationError(f"runner mode needs {ROTATOR_IDENTITY_ENV}")
    method = os.environ.get(ROTATOR_LOGIN_METHOD_ENV) or "aws-iam"
    if method not in ROTATOR_LOGIN_METHODS:
        raise RotationError(
            f"{ROTATOR_LOGIN_METHOD_ENV}={method} is not supported; use one of {', '.join(ROTATOR_LOGIN_METHODS)}"
        )
    host = configured_host()
    return _cli_token(
        ["login", f"--method={method}", f"--machine-identity-id={identity}", *([f"--domain={host}"] if host else [])],
        env_without_aws_keys(),
        f"Infisical {method} login failed for the rotator identity",
    )


def session_token() -> Secret:
    return machine_identity_token() if runner_mode() else operator_token()


def from_settings(config: dict, base: Path) -> "InfisicalClient":
    return InfisicalClient(session_token())


class InfisicalClient:
    capabilities = INFISICAL.capabilities

    def __init__(
        self,
        token: Secret,
        host: str | None = None,
        project_id: str | None = None,
        http: httpx.Client | None = None,
    ):
        self._token = token
        self.project_id = project_id or configured_project()
        self._http = http or httpx.Client(base_url=host or configured_host(), timeout=30, trust_env=False)
        self._import_edges = None
        self._described: dict[
            tuple[str, str], tuple[int, float, "FolderDescription"]
        ] = {}
        self._writes = 0
        self._referrers_kept: tuple[int, float, dict[Location, set[Location]]] | None = None
        self._described_lock = threading.Lock()
        self._describing: dict[tuple[str, str], threading.Lock] = {}

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token.reveal()}"}

    def _get(self, path: str, params: dict) -> dict:
        response = self._request("GET", path, params=params, headers=self._headers())
        if response.status_code != 200:
            raise RotationError(f"Infisical GET {path} returned {response.status_code}")
        return response.json()

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return transient.request(
                method, lambda: self._send(method, path, **kwargs), paced=True
            )
        finally:
            if method != "GET":
                # Counted after the response, so a describe that overlapped the write is never reused.
                with self._described_lock:
                    self._writes += 1

    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        runner = runner_mode()
        retries = RATE_LIMIT_RETRIES if runner else OPERATOR_RETRIES
        for attempt in range(retries + 1):
            with _pacing()(runner) as cooldown:
                response = self._http.request(method, path, **kwargs)
                if response.status_code == 429 and not runner:
                    cooldown(response.headers.get("Retry-After"), 2**attempt)
            if response.status_code != 429:
                return response
            if attempt == retries:
                break
            if runner:
                wait_out_429(response.headers.get("Retry-After"), 2**attempt)
        if not runner:
            raise RotationError(RATE_LIMIT_ERROR)
        return response

    def get_secret(self, location: Location) -> SecretRecord:
        data = self._get(
            f"/api/v3/secrets/raw/{location.key}",
            {
                "workspaceId": self.project_id,
                "environment": location.env,
                "secretPath": location.path,
                "expandSecretReferences": "false",
                "include_imports": "false",
            },
        )["secret"]
        return SecretRecord(
            location,
            data["id"],
            int(data["version"]),
            Secret(data.get("secretValue") or ""),
        )

    def secret_metadata(self, location: Location) -> dict:
        """Version and update time only. https://infisical.com/docs/api-reference/endpoints/secrets/read"""
        data = self._get(
            f"/api/v4/secrets/{location.key}",
            {
                "projectId": self.project_id,
                "environment": location.env,
                "secretPath": location.path,
                "type": "shared",
                "viewSecretValue": "false",
                "expandSecretReferences": "false",
                "includeImports": "false",
            },
        )["secret"]
        return {"version": data["version"], "updatedAt": data["updatedAt"]}

    def get_version(self, location: Location, version: int) -> VersionRecord:
        """One version of a secret by number; machine identities may call this, unlike the secret-versions list."""
        data = self._get(
            f"/api/v3/secrets/raw/{location.key}",
            {
                "workspaceId": self.project_id,
                "environment": location.env,
                "secretPath": location.path,
                "version": str(version),
                "expandSecretReferences": "false",
                "include_imports": "false",
            },
        )["secret"]
        return VersionRecord(
            "", int(data["version"]), Secret(data.get("secretValue") or "")
        )

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        data = self._get(
            f"/api/v1/secret/{secret_id}/secret-versions", {"offset": 0, "limit": 100}
        )
        return [
            VersionRecord(
                v["id"],
                int(v["version"]),
                Secret(v.get("secretValue") or ""),
                datetime.fromisoformat(v["createdAt"]) if v.get("createdAt") else None,
            )
            for v in data["secretVersions"]
        ]

    def write_batches(
        self, groups: list[dict[Location, Secret]]
    ) -> list[BatchRequest]:
        return batch_requests(groups, self.project_id)

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return referenced_location(location, value)

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return references_in(location, value)

    def write(self, request: BatchRequest) -> None:
        response = self._request(
            request.method,
            request.url_path,
            content=request.body,
            headers={**self._headers(), "Content-Type": "application/json"},
        )
        if not 200 <= response.status_code < 300:
            raise RotationError(
                f"Infisical batch write {request.env}:{request.path} returned {response.status_code}"
            )

    def list_folder(self, env: str, path: str) -> FolderListing:
        """One folder's own secrets, unexpanded, and the folders it imports; the read is kept as its description."""
        with self._described_lock:
            writes = self._writes
        started = monotonic()
        data = self._get(
            "/api/v3/secrets/raw",
            {
                "workspaceId": self.project_id,
                "environment": env,
                "secretPath": path,
                "expandSecretReferences": "false",
                "include_imports": "true",
            },
        )
        description = folder_description(data)
        with self._described_lock:
            self._described[(env, path)] = (writes, started, description)
        return FolderListing(
            {
                Location(env, path, s["secretKey"]): Secret(s.get("secretValue") or "")
                for s in data.get("secrets", [])
            },
            [(i["environment"], i["secretPath"]) for i in data.get("imports", [])],
            description,
        )

    def describe_folder(
        self, env: str, path: str, *, fresh: bool = False
    ) -> FolderDescription:
        """`_describe_live`, reusing a read under DESCRIBE_REUSE_S old that no write through this client followed,
        unless `fresh` (the reach map's check right before a write)."""
        if fresh:
            return self._describe_and_keep(env, path)
        if (kept := self._kept_description(env, path)) is not None:
            return kept
        # Concurrent retirements verify the same folders: one live read per folder at a time, the rest reuse it.
        with self._described_lock:
            fetching = self._describing.setdefault((env, path), threading.Lock())
        with fetching:
            if (kept := self._kept_description(env, path)) is not None:
                return kept
            return self._describe_and_keep(env, path)

    def _kept_description(
        self, env: str, path: str, max_age: float = DESCRIBE_REUSE_S
    ) -> "FolderDescription | None":
        with self._described_lock:
            kept = self._described.get((env, path))
            if kept and kept[0] == self._writes and monotonic() - kept[1] < max_age:
                return kept[2]
        return None

    def _describe_and_keep(self, env: str, path: str) -> "FolderDescription":
        with self._described_lock:
            writes = self._writes
        started = monotonic()
        described = self._describe_live(env, path)
        with self._described_lock:
            self._described[(env, path)] = (writes, started, described)
        return described

    def _describe_live(self, env: str, path: str) -> FolderDescription:
        """`folder_description` of a read with every value masked. A missing folder is a 404."""
        params = {
            "workspaceId": self.project_id,
            "environment": env,
            "secretPath": path,
            "viewSecretValue": "false",
            "expandSecretReferences": "false",
            "include_imports": "true",
        }
        response = self._request(
            "GET", "/api/v3/secrets/raw", params=params, headers=self._headers()
        )
        if response.status_code == 404:
            raise FolderMissing(f"Infisical folder {env}:{path} does not exist")
        if response.status_code != 200:
            raise RotationError(
                f"Infisical GET /api/v3/secrets/raw returned {response.status_code}"
            )
        return folder_description(response.json())

    def reference_dependents(self, location: Location) -> set[Location]:
        """Every secret whose value references the location, transitively. Infisical's reverse reference tree takes user
        auth only, so this reads each environment's unexpanded values once and keeps only who references whom."""
        referrers = self._referrers()
        found, queue = set(), [location]
        while queue:
            for referrer in referrers.get(queue.pop(), ()):
                if referrer not in found:
                    found.add(referrer)
                    queue.append(referrer)
        return found

    def _referrers(self) -> dict[Location, set[Location]]:
        """Each referenced location's direct referrers, reused like a describe (`DESCRIBE_REUSE_S`, no write since)."""
        with self._described_lock:
            writes = self._writes
            kept = self._referrers_kept
            if kept and kept[0] == writes and monotonic() - kept[1] < DESCRIBE_REUSE_S:
                return kept[2]
        started = monotonic()
        referrers: dict[Location, set[Location]] = defaultdict(set)
        for env in installation.settings()["environments"]:
            data = self._get(
                "/api/v3/secrets/raw",
                {
                    "workspaceId": self.project_id,
                    "environment": env,
                    "secretPath": "/",
                    "recursive": "true",
                    "expandSecretReferences": "false",
                    "include_imports": "false",
                },
            )
            for secret in data.get("secrets", []):
                if secret.get("type", "shared") != "shared":
                    continue
                location = Location(env, secret["secretPath"], secret["secretKey"])
                for target in references_in(location, Secret(secret.get("secretValue") or "")):
                    referrers[target].add(location)
        with self._described_lock:
            self._referrers_kept = (writes, started, referrers)
        return referrers

    def import_edges(self) -> dict[tuple[str, str], list[tuple[str, str]]]:
        """Every folder's imports across the project, read once per client: Infisical has no reverse import lookup,
        so each folder is described, reusing any read of it this client kept since its last write."""
        if self._import_edges is None:
            edges = {}
            for env in installation.settings()["environments"]:
                for path in sorted({"/", *self.folder_paths(env)}):
                    kept = self._kept_description(env, path, max_age=math.inf)
                    imports = (kept or self.describe_folder(env, path)).imports
                    if imports:
                        edges[(env, path)] = imports
            self._import_edges = edges
        return self._import_edges

    def folder_paths(self, env: str) -> set[str]:
        data = self._get(
            "/api/v1/folders",
            {
                "workspaceId": self.project_id,
                "environment": env,
                "path": "/",
                "recursive": "true",
            },
        )
        return {f["relativePath"] for f in data.get("folders", [])}

    def create_folder(self, env: str, parent: str, name: str) -> None:
        """https://infisical.com/docs/api-reference/endpoints/folders/create"""
        body = {
            "projectId": self.project_id,
            "environment": env,
            "path": parent,
            "name": name,
        }
        self.write(
            BatchRequest(
                env, parent, (), "POST", "/api/v2/folders", json.dumps(body).encode()
            )
        )

    def create_secret(self, location: Location, value: Secret) -> None:
        """Create-only: fails rather than replace a value written meanwhile. https://infisical.com/docs/api-reference/endpoints/secrets/create"""
        body = {
            "projectId": self.project_id,
            "environment": location.env,
            "secretPath": location.path,
            "type": "shared",
            "secretValue": value.reveal(),
        }
        self.write(
            BatchRequest(
                location.env,
                location.path,
                (location.key,),
                "POST",
                f"/api/v4/secrets/{location.key}",
                json.dumps(body).encode(),
            )
        )

    def syncs(self) -> list[dict]:
        data = self._get("/api/v1/secret-syncs", {"projectId": self.project_id})
        return [
            {
                "id": s["id"],
                "name": s["name"],
                "env": (s.get("environment") or {}).get("slug"),
                "folder": (s.get("folder") or {}).get("path"),
                "status": s.get("syncStatus"),
                "last_synced_at": s.get("lastSyncedAt"),
                "destination": s.get("destination"),
                "destination_config": s.get("destinationConfig") or {},
                "auto_redeploy": bool(
                    (s.get("syncOptions") or {}).get("autoRedeployServices")
                ),
                "auto_sync_enabled": s["isAutoSyncEnabled"],
                "subfolders": bool(s.get("includeAllSubFolders")),
            }
            for s in data.get("secretSyncs", [])
        ]

    def trigger_sync(self, sync: dict) -> None:
        """https://infisical.com/docs/api-reference/endpoints/secret-syncs/heroku/sync-secrets"""
        if sync["destination"] != "heroku" or sync["auto_sync_enabled"]:
            raise RotationError("manual sync requires a Heroku sync with auto-sync off")
        path = f"/api/v1/secret-syncs/heroku/{sync['id']}/sync-secrets"
        response = self._http.post(path, headers=self._headers())
        if response.status_code != 200:
            raise RotationError(
                f"Infisical POST {path} returned {response.status_code}"
            )
