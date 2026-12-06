# SPDX-License-Identifier: FSL-1.1-ALv2
"""Fakes, fixtures and contract kits for testing freshkey and its plugins.

Fakes: `FakeStore` (versioned, references, syncs and folders), `FakeSignals`, `FakeProvider` over a `FakeVendor`
(overlapping keys, quota and injected failures), `FakeConsumer` (programmable cutover), `FakeClock`, `FakeS3` (a
bucket under S3 conditional writes, with interleaved writers), `FakeSsm` (one kill switch parameter), `FakeAws` (IAM and
STS for one user) and `PlainWrite` with `write_one` (one plain unit through `window.write_plain`).

Fixtures a suite imports into its conftest.py: `transient_waits`, `state_dir`, `journal_file`,
`fresh_kill_switch_read`, `cutover_passes`, `no_real_subprocess`, `no_real_browser` and `local_pg`. Network, cloud CLI and kill
switch isolation is the `freshkey.pytest_isolation` plugin, loaded with `-p freshkey.pytest_isolation`.

Contract kits, pytest base classes a plugin's tests subclass with fixtures: `StoreContract`, `ProviderContract`,
`ConsumerContract`, `JournalContract` and `KillSwitchContract`. Each class's docstring names the fixtures it needs.
"""

import itertools
import json
import shutil
import subprocess
import sys
import time
import uuid
import webbrowser
from concurrent import futures
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from . import cutover, journal, plugins, registry, runner, state, store_checks, transient, window
from .gate import Usage, UsageReading
from .interfaces import Consumer, Observed, StoreCapabilities
from .model import (
    FolderDescription,
    FolderListing,
    FolderMissing,
    Location,
    SecretRecord,
    VersionRecord,
)
from .permissions import Permissions
from .providers.base import Context, Minted, Provider
from .secret import RotationError, Secret
from .store_checks import CONTRACT_VALUE, written  # noqa: F401
from .stores.infisical import BatchRequest, batch_requests, referenced_location, references_in



def from_document(document: dict) -> registry.Registry:
    return registry.parse({"version": 2, **document})


def from_entry(entry: dict) -> registry.Credential:
    return from_document({"credentials": [entry]}).credentials[0].require_valid()


def pickups_of(credential: registry.Credential) -> dict[str, str]:
    return {item.label: item.pickup for item in credential.consumers}


def cutover_of(credential: registry.Credential) -> dict[str, dict]:
    """The spec of each consumer that lists its own signals or pickups."""
    return {
        item.label: item.spec
        for item in credential.consumers
        if item.signals is not None or item.pickups is not None
    }


def consumer_items(consumers: list[dict]) -> list[registry.ConsumerItem]:
    return from_entry({"id": "consumers", "consumers": consumers}).consumers


@dataclass(frozen=True)
class TestProvider(plugins.ProviderSpec):
    __test__ = False
    cls: type | None = None

    def load(self) -> type:
        return self.cls


def install_provider(monkeypatch, module: str, cls: type) -> None:
    """Registers a provider class defined in a test as `module`, for this test only."""
    monkeypatch.setitem(plugins.provider_specs(), module, TestProvider(f"tests:{cls.__name__}", cls=cls))


class FakeStore:
    """An in-memory store shaped like Infisical: secret ids, version history, one-request batch writes, references,
    Secret Syncs and folder imports, and a clock that ticks a second per write, so creation and update times order
    the writes."""

    project_id = "test-project"
    capabilities = StoreCapabilities(versioned=True, references=True, topology=True)

    def __init__(self, values: dict[str, str]):
        self._ids = {}
        self._versions: dict[str, list[VersionRecord]] = {}
        self._counter = itertools.count(1)
        self._clock = itertools.count()
        self._created: dict[Location, str] = {}
        self._updated: dict[Location, str] = {}
        self.missing_folders: set[tuple[str, str]] = set()
        self.batches: list[BatchRequest] = []
        self.sync_list: list[dict] = []
        self.folder_imports: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for location, value in values.items():
            self.put(Location.parse(location), value)

    def put(self, location: Location, value: str, created_at: datetime | None = None) -> None:
        """`created_at` stamps the version as a store whose version list carries times would; None as one without."""
        secret_id = self._ids.setdefault(location, str(uuid.uuid4()))
        history = self._versions.setdefault(secret_id, [])
        history.append(VersionRecord(str(uuid.uuid4()), len(history) + 1, Secret(value), created_at))
        now = datetime(2026, 10, 27, tzinfo=timezone.utc) + timedelta(seconds=next(self._clock))
        self._updated[location] = now.isoformat().replace("+00:00", "Z")
        self._created.setdefault(location, self._updated[location])

    def delete(self, location: Location) -> None:
        del self._versions[self._ids.pop(location)]
        del self._created[location], self._updated[location]

    def secret_metadata(self, location: Location) -> dict:
        record = self.get_secret(location)
        return {"version": record.version, "updatedAt": self._updated[location]}

    def get_secret(self, location: Location) -> SecretRecord:
        if location not in self._ids:
            raise RotationError(f"Infisical GET {location} returned 404")
        secret_id = self._ids[location]
        latest = self._versions[secret_id][-1]
        return SecretRecord(location, secret_id, latest.version, latest.value)

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        return list(reversed(self._versions[secret_id]))

    def get_version(self, location: Location, version: int) -> VersionRecord:
        """Like Infisical's versioned read: the value by number, without the version record's id."""
        matches = [v for v in self._versions[self._ids[location]] if v.version == version]
        if not matches:
            raise RotationError(f"Infisical GET {location} version {version} returned 404")
        return VersionRecord("", version, matches[0].value)

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[BatchRequest]:
        return batch_requests(groups, self.project_id)

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return referenced_location(location, value)

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return references_in(location, value)

    def write(self, request: BatchRequest) -> None:
        self.batches.append(request)
        body = json.loads(request.body)
        writes = [
            (
                Location(body["environment"], item.get("secretPath", body.get("secretPath")), item["secretKey"]),
                item["secretValue"],
            )
            for item in body["secrets"]
        ]
        # Like Infisical's one-transaction bulk update: a missing key writes nothing.
        for location, _ in writes:
            if location not in self._ids:
                raise RotationError(f"batch update of missing key {location}")
        for location, value in writes:
            self.put(location, value)

    def syncs(self) -> list[dict]:
        return list(self.sync_list)

    def folder_paths(self, env: str) -> set[str]:
        return {location.path for location in self._ids if location.env == env}

    def list_folder(self, env: str, path: str) -> FolderListing:
        return FolderListing(
            {
                location: self._versions[secret_id][-1].value
                for location, secret_id in self._ids.items()
                if (location.env, location.path) == (env, path)
            },
            list(self.folder_imports.get((env, path), [])),
        )

    def describe_folder(self, env: str, path: str, *, fresh: bool = False) -> FolderDescription:
        if (env, path) in self.missing_folders:
            raise FolderMissing(f"Infisical folder {env}:{path} does not exist")
        here = [loc for loc in self._ids if (loc.env, loc.path) == (env, path)]
        return FolderDescription(
            sorted((loc.key, len(self._versions[self._ids[loc]])) for loc in here),
            sorted(self.folder_imports.get((env, path), [])),
            {loc.key: self._created[loc] for loc in here},
        )

    def reference_dependents(self, location: Location) -> set[Location]:
        """Like Infisical's reverse reference tree: every key whose value references the location, transitively."""
        found, queue = set(), [location]
        while queue:
            target = queue.pop()
            for other, secret_id in self._ids.items():
                value = self._versions[secret_id][-1].value
                if other not in found and target in references_in(other, value):
                    found.add(other)
                    queue.append(other)
        return found

    def import_edges(self) -> dict[tuple[str, str], list[tuple[str, str]]]:
        return {folder: sorted(targets) for folder, targets in self.folder_imports.items() if targets}


class FakeSignals:
    """Deploy signals from tables; a stored exception is raised, as a failed fetch would."""

    def __init__(self):
        self.render = {}
        self.render_names = {}
        self.heroku = {}
        self.heroku_dynos = {}
        self.modal = {}
        self.workflows = {}
        self.cloud_run = {}
        self.secret_manager = {}
        self.render_service_names = {}
        self.render_deploy_statuses = {}
        self.render_broken_images = set()
        self.render_pull_failures = set()
        self.triggered = []

    @staticmethod
    def _get(table, key):
        value = table[key]
        if isinstance(value, Exception):
            raise value
        return value

    def render_service_id(self, name):
        return self._get(self.render_names, name)

    def render_latest_deploy(self, service_id):
        return self._get(self.render, service_id)

    def render_live_deploy(self, service_id):
        return self._get(self.render, service_id)

    def heroku_latest_release(self, app):
        return self._get(self.heroku, app)

    def heroku_one_offs(self, app):
        return self._get(self.heroku_dynos, app) if app in self.heroku_dynos else []

    def pickup_status(self, target, since, drain=True):
        return cutover.Cutover.UNKNOWN, "no test pickup receipt"

    def modal_latest_deploy(self, app):
        return self._get(self.modal, app)

    def workflow_success_starts(self, workflow):
        return self._get(self.workflows, workflow)

    def cloud_run_serving_revisions(self, service, region, project):
        return self._get(self.cloud_run, service)

    def secret_manager_latest_version(self, secret, project):
        return self._get(self.secret_manager, secret)

    def render_service_name(self, service_id):
        return self._get(self.render_service_names, service_id)

    def render_trigger_deploy(self, service_id):
        self.triggered.append(service_id)
        return f"dep-{service_id}-{len(self.triggered)}"

    def render_deploy_status(self, service_id, deploy_id):
        return self._get(self.render_deploy_statuses, service_id)

    def render_image_broken(self, service_id, deploy_id, synced, redeployed_since):
        return service_id in self.render_broken_images

    def render_pull_failed(self, service_id, deploy_id):
        return deploy_id in self.render_pull_failures


class FakeClock:
    """A clock tests move by hand: `clock()` is `start` plus `offset`, and `sleep` advances it."""

    def __init__(self, start: datetime):
        self.start = start
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return self.start + self.offset

    def sleep(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


@dataclass
class FakeVendor:
    """The vendor behind `FakeProvider`: each credential's live keys by id, a per-credential quota of live keys, the
    usage each one reads and the steps (`mint`, `verify`, `abandon`, `revoke`) to fail, by credential id."""

    live: dict[str, dict[str, str]] = field(default_factory=dict)
    quota: int | None = None
    usage: dict[str, Usage] = field(default_factory=dict)
    failing: dict[str, set[str]] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    counter: itertools.count = field(default_factory=lambda: itertools.count(1))

    def issue(self, credential_id: str) -> tuple[str, str]:
        """A new live key for the credential: its id and its value."""
        live = self.live.setdefault(credential_id, {})
        if self.quota is not None and len(live) >= self.quota:
            raise RotationError(f"{credential_id}: the vendor allows {self.quota} live keys")
        key_id = f"key-{next(self.counter)}"
        live[key_id] = f"{credential_id}-{uuid.uuid4().hex}"
        return key_id, live[key_id]

    def key_ids(self, credential_id: str, fps: set[str]) -> list[str]:
        live = self.live.get(credential_id, {})
        return sorted(key_id for key_id, value in live.items() if Secret(value).fp in fps)

    def fail(self, step: str, credential_id: str) -> None:
        self.failing.setdefault(step, set()).add(credential_id)

    def check(self, step: str, credential_id: str) -> None:
        if credential_id in self.failing.get(step, set()):
            raise RotationError(f"vendor {step} returned 503")


class FakeProvider(Provider):
    """A headless provider whose keys overlap: a mint issues a live key beside the old one, and revoke retires the
    old keys the journal names by id, never by value. `vendor` is set by `install_fake_provider`."""

    vendor: FakeVendor
    revoke_needs_old_value = False
    abandon_revokes = True

    def identify(self, current):
        fps = {record.value.fp for record in current.values()}
        return {"key_ids": self.vendor.key_ids(self.credential.id, fps)}

    def mint(self, old):
        self.vendor.check("mint", self.credential.id)
        key_id, value = self.vendor.issue(self.credential.id)
        return Minted({"token": Secret(value)}, {"key_id": key_id})

    def verify(self, minted):
        self.vendor.check("verify", self.credential.id)
        return ["vendor ok"]

    def abandon(self, minted):
        self.vendor.check("abandon", self.credential.id)
        self.vendor.live.get(self.credential.id, {}).pop(minted.handle["key_id"], None)
        return [f"deleted {minted.handle['key_id']}"]

    def usage(self, old, since):
        return UsageReading(self.vendor.usage.get(self.credential.id, Usage.UNUSED), since)

    def revoke(self, old, prior_values):
        self.vendor.check("revoke", self.credential.id)
        live = self.vendor.live.get(self.credential.id, {})
        for key_id in old["key_ids"]:
            live.pop(key_id, None)
        self.vendor.revoked.append(self.credential.id)
        return [f"revoked {', '.join(old['key_ids'])}"]


def install_fake_provider(monkeypatch, module: str = "fake_vendor", vendor: FakeVendor | None = None) -> FakeVendor:
    """Registers a `FakeProvider` over its own vendor as `module`, for this test only."""
    vendor = vendor or FakeVendor()
    install_provider(monkeypatch, module, type("BoundFakeProvider", (FakeProvider,), {"vendor": vendor}))
    return vendor


class FakeConsumer(Consumer):
    """A deployment that runs what it was last given: `deliver` records the values' fingerprints as the live
    revision, and `verify` reports pending until the live revision matches the receipt. Program a cutover by
    setting `live` (a target name to fingerprints) or `failing` (target names whose deploy fails)."""

    required = ("name",)

    def __init__(self):
        self.live: dict[str, list[str]] = {}
        self.failing: set[str] = set()
        self.delivered: list[str] = []

    def validate(self, target):
        if not isinstance(target.get("name"), str) or not target["name"]:
            raise RotationError("a fake consumer target needs a name")

    def resources(self, target):
        return {("fake", target["name"])}

    def permissions(self, target):
        return Permissions()

    def deliver(self, ctx, credential, target, values, guard):
        guard()
        if target["name"] in self.failing:
            raise RotationError(f"fake deploy of {target['name']} failed")
        self.live[target["name"]] = sorted(value.fp for value in values.values())
        self.delivered.append(target["name"])
        return {"revision": self.live[target["name"]]}

    def receipt_holds(self, ctx, target, receipt, since):
        return self.live.get(target["name"]) == receipt["pickup_result"]["revision"]

    def verify(self, target, since, receipt, infisical, signals, drain):
        if self.live.get(target["name"]) != receipt["pickup_result"]["revision"]:
            return Observed(f"{target['name']} runs another revision than its receipt")
        return Observed()


class FakeS3:
    """list-objects-v2, get-object and put-object over one bucket, honoring If-Match and If-None-Match like S3
    conditional writes. `body` is the object at `key`, the journal's segment 0. Each text in `interleave` is another
    writer's append landing on the object our next put targets, just before that put."""

    def __init__(self, bucket: str, key: str):
        self.bucket, self.key = bucket, key
        self.objects: dict[str, str] = {}
        self.versions: dict[str, int] = {}
        self.calls: list[list[str]] = []
        self.interleave: list[str] = []

    @property
    def body(self) -> str | None:
        return self.objects.get(self.key)

    @body.setter
    def body(self, text: str) -> None:
        self._write(self.key, text)

    def text(self) -> str:
        """Every object under `key`, in key order: the whole journal."""
        return "".join(self.objects[name] for name in sorted(self.objects) if name.startswith(self.key))

    def _write(self, name: str, text: str) -> None:
        self.objects[name] = text
        self.versions[name] = self.versions.get(name, 0) + 1

    def _etag(self, name: str) -> str:
        return f'"{name}-{self.versions[name]}"'

    @staticmethod
    def _flag(args, name):
        return args[args.index(name) + 1] if name in args else None

    def __call__(self, *args, timeout=60):
        args = list(args)
        self.calls.append(args)
        assert self._flag(args, "--bucket") == self.bucket
        if args[:2] == ["s3api", "list-objects-v2"]:
            prefix = self._flag(args, "--prefix") or ""
            contents = [
                {"Key": name, "ETag": self._etag(name), "Size": len(self.objects[name].encode())}
                for name in sorted(self.objects)
                if name.startswith(prefix)
            ]
            return subprocess.CompletedProcess(args, 0, json.dumps({"Contents": contents} if contents else {}), "")
        name = self._flag(args, "--key")
        if args[:2] == ["s3api", "get-object"]:
            if name not in self.objects:
                return subprocess.CompletedProcess(args, 254, "", "An error occurred (NoSuchKey)")
            Path(args[-1]).write_text(self.objects[name])
            return subprocess.CompletedProcess(args, 0, json.dumps({"ETag": self._etag(name)}), "")
        if args[:2] == ["s3api", "put-object"]:
            if self.interleave:
                self._write(name, self.objects.get(name, "") + self.interleave.pop(0))
            match, none_match = self._flag(args, "--if-match"), self._flag(args, "--if-none-match")
            exists = name in self.objects
            if (
                (match and (not exists or match != self._etag(name)))
                or (none_match == "*" and exists)
                or (not match and not none_match)
            ):
                return subprocess.CompletedProcess(args, 254, "", "An error occurred (PreconditionFailed)")
            self._write(name, Path(self._flag(args, "--body")).read_text())
            return subprocess.CompletedProcess(args, 0, json.dumps({"ETag": self._etag(name)}), "")
        raise AssertionError(args)


class FakeSsm:
    """ssm get-parameter and put-parameter over one parameter; `value` None reads as missing."""

    def __init__(self, name: str, value: str | None = "false"):
        self.name, self.value = name, value
        self.calls: list[list[str]] = []

    def __call__(self, *args, timeout=60):
        args = list(args)
        self.calls.append(args)
        assert args[args.index("--name") + 1] == self.name
        if args[:2] == ["ssm", "get-parameter"]:
            if self.value is None:
                return subprocess.CompletedProcess(args, 254, "", "An error occurred (ParameterNotFound)")
            return subprocess.CompletedProcess(args, 0, json.dumps({"Parameter": {"Value": self.value}}), "")
        if args[:2] == ["ssm", "put-parameter"]:
            self.value = args[args.index("--value") + 1]
            return subprocess.CompletedProcess(args, 0, "{}", "")
        raise AssertionError(args)


class FakeAws:
    """IAM and STS for one user, run in place of `subprocess.run` for the `aws` CLI, with a new key that STS rejects
    for its first `unsettled` calls; the first key it mints is NEW_ID and later ones are numbered on from it."""

    USER = "ci-deployer"
    OLD_ID, OLD_SECRET = "AKIAOLDKEY0000000001", "old-secret-access-key-value"
    NEW_ID, NEW_SECRET = "AKIANEWKEY0000000002", "new-secret-access-key-value"

    def __init__(self, unsettled: int = 1, sts_user: str = USER):
        self.keys = {self.OLD_ID: {"secret": self.OLD_SECRET, "Status": "Active", "used": None}}
        self.extra_keys: dict[str, dict] = {}
        self.unsettled = unsettled
        self.sts_user = sts_user
        self.operator_arn = "arn:aws:iam::123456789012:user/operator"
        self.calls: list[list[str]] = []
        self.operator_envs: list[dict] = []
        self.sts_envs: list[dict] = []
        self.fail: set[str] = set()
        self.minted = 0

    def _all(self):
        return {**self.keys, **self.extra_keys}

    def __call__(self, args, **kwargs):
        args = list(args)
        self.calls.append(args)
        env = kwargs["env"]
        service, command = args[1], args[2]
        if command in self.fail:
            return subprocess.CompletedProcess(args, 255, "", "AccessDenied")
        if service == "sts" and "AWS_ACCESS_KEY_ID" not in env:
            self.operator_envs.append(dict(env))
            return self._out(args, {"Arn": self.operator_arn})
        if service == "sts":
            self.sts_envs.append(dict(env))
            key = self._all().get(env.get("AWS_ACCESS_KEY_ID"))
            if key is None or key["secret"] != env.get("AWS_SECRET_ACCESS_KEY"):
                return self._out(args, None, 254, "InvalidClientTokenId")
            if self.unsettled:
                self.unsettled -= 1
                return self._out(args, None, 254, "InvalidClientTokenId")
            return self._out(
                args, {"Arn": f"arn:aws:iam::123456789012:user/{self.sts_user}"}
            )
        self.operator_envs.append(dict(env))
        value = (
            args[args.index(f"--{self._flag(command)}") + 1]
            if self._flag(command)
            else None
        )
        if command == "get-access-key-last-used":
            if value not in self._all():
                return self._out(args, None, 254, "NoSuchEntity")
            used = self._all()[value]["used"]
            return self._out(
                args,
                {
                    "UserName": self.USER,
                    "AccessKeyLastUsed": {
                        "LastUsedDate": used,
                        "ServiceName": "ec2",
                        "Region": "us-east-1",
                    }
                    if used
                    else {"ServiceName": "N/A", "Region": "N/A"},
                },
            )
        if command == "list-access-keys":
            return self._out(
                args,
                {
                    "AccessKeyMetadata": [
                        {"AccessKeyId": k, "Status": v["Status"], "UserName": self.USER}
                        for k, v in self._all().items()
                    ]
                },
            )
        if command == "create-access-key":
            assert len(self._all()) < 2, "IAM allows two keys per user"
            self.minted += 1
            key_id, secret = (
                (self.NEW_ID, self.NEW_SECRET)
                if self.minted == 1
                else (f"AKIANEWKEY{self.minted + 1:010d}", f"new-secret-{self.minted}")
            )
            self.keys[key_id] = {"secret": secret, "Status": "Active", "used": None}
            return self._out(
                args,
                {
                    "AccessKey": {
                        "AccessKeyId": key_id,
                        "SecretAccessKey": secret,
                        "UserName": self.USER,
                        "Status": "Active",
                    }
                },
            )
        if command == "update-access-key":
            self.keys[value]["Status"] = args[args.index("--status") + 1]
            return self._out(args, {})
        if command == "delete-access-key":
            del self.keys[value]
            return self._out(args, {})
        raise AssertionError(f"unexpected aws {args}")

    @staticmethod
    def _flag(command):
        return {
            "get-access-key-last-used": "access-key-id",
            "update-access-key": "access-key-id",
            "delete-access-key": "access-key-id",
        }.get(command)

    @staticmethod
    def _out(args, payload, code=0, err=""):
        return subprocess.CompletedProcess(
            args, code, json.dumps(payload) if payload is not None else "", err
        )

    def commands(self, name):
        return [c for c in self.calls if c[2] == name]


class PlainWrite:
    """Just enough of `window.Window` for `window.write_plain`: each written unit is checked by `after_step`."""

    deadline_stop = None
    timed_out = False

    def __init__(self, after_step):
        self.after_step = after_step
        self.budget_cut, self.notes, self.mint_seconds = set(), [], {}
        self.step_start = None

    def settle_writes(self, written):
        for unit, outcome in written:
            if self.after_step(unit, set(outcome.written), wrote=True):
                window.health_stop(outcome)


def write_one(ctx, unit, today, after_step):
    """One plain unit's retirement and due rotation through `window.write_plain`, with the kill switch clear."""
    outcome, prepared = window.prepare_credential(ctx, unit, True, today, after_step)
    if prepared is None:
        return outcome
    job = futures.Future()
    job.set_result((outcome, prepared, None))
    steps = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(window, "read_kill_switch", lambda: False)
        window.write_plain(ctx, PlainWrite(after_step), [(unit, job)], steps)
    return steps[-1][1]


@pytest.fixture(autouse=True)
def transient_waits(monkeypatch):
    """Transient-read retries record their waits instead of sleeping."""
    waits = []
    monkeypatch.setattr(transient, "sleep", waits.append)
    return waits


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ROTATION_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture(autouse=True)
def journal_file(tmp_path, monkeypatch):
    """Keep tests off the committed journal."""
    path = tmp_path / "journal" / "journal.jsonl"
    monkeypatch.setenv("ROTATION_JOURNAL", str(path))
    monkeypatch.setattr(state, "default_journal", lambda: tmp_path / "committed" / "journal.jsonl")
    monkeypatch.setattr(journal, "_listed", {})
    monkeypatch.setattr(journal, "_segments", {})
    monkeypatch.setattr(journal, "_files", {})
    monkeypatch.setattr(state, "_journal_sorted", None)
    monkeypatch.setattr(state, "_all_merged", None)
    return path


@pytest.fixture(autouse=True)
def fresh_kill_switch_read(monkeypatch):
    monkeypatch.setattr(window, "_switch_read", None)


@pytest.fixture(autouse=True)
def cutover_passes(request, monkeypatch):
    """Tests of other gates see every consumer cut over; tests marked real_cutover run the real check."""
    if request.node.get_closest_marker("real_cutover"):
        return
    monkeypatch.setattr(
        cutover,
        "evaluate",
        lambda *args, **kwargs: [
            cutover.ConsumerStatus("every consumer", "sync-redeploy", cutover.Cutover.CUT_OVER, ["test default"])
        ],
    )


@pytest.fixture(autouse=True)
def no_real_subprocess(monkeypatch):
    """Keep tests off the real CLIs and the operator's clipboard; a test patches in its own fake."""

    def refuse(args, **kwargs):
        raise AssertionError(f"unpatched subprocess {args}")

    monkeypatch.setattr(subprocess, "run", refuse)


BROWSER_WORDS = ("chrome", "chromium", "playwright", "selenium", "safari", "firefox")


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    """No test may start a browser: it would open sign-in windows."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to open a browser: {args}")

    for name in ("open", "open_new", "open_new_tab", "get"):
        monkeypatch.setattr(webbrowser, name, refuse)
    for module in ("playwright", "playwright.sync_api", "selenium"):
        monkeypatch.setitem(sys.modules, module, None)

    class GuardedPopen(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            argv = [args] if isinstance(args, (str, bytes)) else list(args)
            program = str(argv[0]).rsplit("/", 1)[-1] if argv else ""
            if program in {"open", "osascript"} or any(word in str(argv).lower() for word in BROWSER_WORDS):
                refuse(argv)
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)


POSTGRES_IMAGE = "postgres:16@sha256:f9a7b9ebf6f56201f949db745e47bc423c0f0f8294bafe991cc10bf74b029657"


@pytest.fixture(scope="session")
def local_pg(tmp_path_factory):
    """A throwaway Postgres 16 container on a loopback port: `admin` signs in without a password, every other role by
    SCRAM, and DDL statements are logged to `log`. Skips where Docker is not running or psycopg is not installed."""
    pytest.importorskip("psycopg")
    docker = shutil.which("docker")
    if docker is None or subprocess.run([docker, "info"], capture_output=True).returncode != 0:
        pytest.skip("the Postgres tests need a running Docker")
    root = tmp_path_factory.mktemp("pg")
    root.chmod(0o755)
    (root / "pg_hba.conf").write_text("local all all trust\nhost all admin all trust\nhost all all all scram-sha-256\n")
    (root / "pg_hba.conf").chmod(0o644)
    (root / "logs").mkdir()
    (root / "logs").chmod(0o777)
    name = f"freshkey-test-pg-{uuid.uuid4().hex[:12]}"
    settings = {
        "hba_file": "/freshkey/pg_hba.conf",
        "log_statement": "ddl",
        "logging_collector": "on",
        "log_directory": "/freshkey/logs",
        "log_filename": "pg.log",
        "log_file_mode": "0644",
    }
    subprocess.run(
        [docker, "run", "--detach", "--name", name, "--publish", "127.0.0.1::5432",
         "--env", "POSTGRES_USER=admin", "--env", "POSTGRES_HOST_AUTH_METHOD=trust",
         "--volume", f"{root}:/freshkey", POSTGRES_IMAGE,
         *[part for key, value in settings.items() for part in ("-c", f"{key}={value}")]],
        check=True,
        capture_output=True,
    )
    try:
        mapped = subprocess.run([docker, "port", name, "5432/tcp"], check=True, capture_output=True, text=True)
        port = int(mapped.stdout.splitlines()[0].rsplit(":", 1)[1])
        deadline = time.monotonic() + 120
        while subprocess.run(
            [docker, "exec", name, "pg_isready", "--host", "127.0.0.1", "--username", "admin"], capture_output=True
        ).returncode:
            if time.monotonic() > deadline:
                logs = subprocess.run([docker, "logs", "--tail", "40", name], capture_output=True, text=True)
                raise RuntimeError(f"Postgres container {name} did not start:\n{logs.stdout}{logs.stderr}")
            time.sleep(0.5)
        yield {"port": port, "admin_uri": f"postgresql://admin@127.0.0.1:{port}/postgres", "log": root / "logs" / "pg.log"}
    finally:
        subprocess.run([docker, "rm", "--force", name], capture_output=True)


class StoreContract:
    """The invariants every `SecretStore` keeps (`store_checks`, which `freshkey selftest` also runs live). The subclass
    provides these fixtures:

    - `store`: a fresh store.
    - `pair`: two locations (A, B) in one native secret, each already holding a value.
    - `other`: a location in another native secret of the same environment, holding a value.
    - `outside_write`: `(location, value: str) -> None`, writing as another client would, around the store under test.
    - `unsupported_layout`: groups this store cannot write together, so `write_batches` must refuse them.

    `refuses_concurrent_change` says whether a write planned before another client changed the same native secret is
    refused (a store with a write precondition) or lands only its own keys.
    """

    refuses_concurrent_change: bool

    @pytest.fixture
    def subject(self, request, store, pair) -> store_checks.Subject:
        def fixture(name):
            return request.getfixturevalue(name) if name in request.fixturenames else None

        return store_checks.Subject(
            store, pair, fixture("other"), fixture("outside_write"), fixture("unsupported_layout"),
            self.refuses_concurrent_change,
        )

    @staticmethod
    def run(check, subject) -> None:
        try:
            check(subject)
        except store_checks.Skipped as skipped:
            pytest.skip(str(skipped))

    def test_a_write_reads_back_and_leaves_its_sibling(self, subject):
        self.run(store_checks.a_write_reads_back_and_leaves_its_sibling, subject)

    def test_secret_id_holds_and_history_matches_the_capability(self, subject):
        self.run(store_checks.secret_id_holds_and_history_matches_the_capability, subject)

    def test_a_pin_selects_the_prior_version_and_refuses_it_served_again(self, subject):
        self.run(store_checks.a_pin_selects_the_prior_version_and_refuses_it_served_again, subject)

    def test_one_native_secret_is_one_batch_and_each_location_one_write(self, subject, other):
        self.run(store_checks.one_native_secret_is_one_batch_and_each_location_one_write, subject)

    def test_a_concurrent_change_is_never_lost(self, subject, outside_write):
        self.run(store_checks.a_concurrent_change_is_never_lost, subject)

    def test_references_resolve_only_where_supported(self, subject):
        self.run(store_checks.references_resolve_only_where_supported, subject)

    def test_an_unsupported_layout_is_refused(self, subject, unsupported_layout):
        self.run(store_checks.an_unsupported_layout_is_refused, subject)

    def test_an_empty_value_reads_back_empty(self, subject):
        self.run(store_checks.an_empty_value_reads_back_empty, subject)

    def test_values_stay_out_of_every_text(self, subject):
        self.run(store_checks.values_stay_out_of_every_text, subject)


def served(store, credential) -> dict[Location, str]:
    return {location: store.get_secret(location).value.fp for location in credential.locations}


class ProviderContract:
    """The lifecycle invariants every `CredentialProvider` keeps, run through the engine. The subclass provides:

    - `credential`: a registry entry rotated by the provider under test, with a soak that `revoke_at` clears.
    - `store`: a fresh store already serving the entry's current credential.
    - `live`: `() -> set`, the vendor's live credentials (an identifier each).
    - `break_verify`: `() -> None`, making the next verification of a new credential fail.

    and the times `rotated_at` (the rotation) and `revoke_at` (after its soak, with the old credential unused). Each
    test runs with `state_dir`, so it journals to a temporary directory.
    """

    rotated_at: datetime
    revoke_at: datetime

    @pytest.fixture(autouse=True)
    def _contract_state(self, state_dir):
        return state_dir

    def context(self, store, now: datetime) -> Context:
        return Context(store=store, interactive=False, now=lambda: now, out=lambda line: None)

    def test_a_mint_overlaps_the_old_credential(self, credential, store, live):
        before = live()
        prepared = runner.prepare(credential, self.context(store, self.rotated_at), True)
        assert before < live()
        runner.abandon(prepared)

    def test_abandon_deletes_only_the_new_credential(self, credential, store, live):
        before, values = live(), served(store, credential)
        runner.abandon(runner.prepare(credential, self.context(store, self.rotated_at), True))
        assert live() == before
        assert served(store, credential) == values

    def test_a_verify_failure_deletes_the_new_credential_and_writes_nothing(self, credential, store, live, break_verify):
        before, values = live(), served(store, credential)
        break_verify()
        with pytest.raises(RotationError):
            runner.rotate(credential, self.context(store, self.rotated_at), execute=True)
        assert live() == before
        assert served(store, credential) == values

    def test_revoke_refuses_an_old_value_the_store_serves_again(self, credential, store, live):
        old = {location: store.get_secret(location).value for location in credential.locations}
        before = live()
        runner.rotate(credential, self.context(store, self.rotated_at), execute=True)
        written(store, old)
        report = runner.revoke(credential, self.context(store, self.revoke_at), execute=True)
        assert report["gate"]["allowed"] is False
        assert "serves the old value again" in report["gate"]["reason"]
        assert before <= live()


class ConsumerContract:
    """The pickup invariants every `Consumer` keeps. The subclass provides:

    - `consumer`: the consumer under test.
    - `target`: a valid target of its kind, whose `sources` the store serves.
    - `invalid_target`: a target of its kind that `validate` must refuse.
    - `pickup_ctx`: a `Context` over a store serving the target's sources, with any journal state the kind needs.
    - `credential`: the registry entry the target belongs to.
    - `drift`: `() -> None`, changing the live deployment outside the engine.
    """

    def values(self, pickup_ctx, target) -> dict[str, Secret]:
        return {source: pickup_ctx.store.get_secret(Location.parse(source)).value for source in target["sources"]}

    def receipt(self, consumer, pickup_ctx, credential, target) -> dict:
        values = self.values(pickup_ctx, target)
        return {"pickup_result": consumer.deliver(pickup_ctx, credential, target, values, lambda: None)}

    def test_validate_accepts_the_target_and_refuses_an_invalid_one(self, consumer, target, invalid_target):
        consumer.validate(target)
        with pytest.raises(RotationError):
            consumer.validate(invalid_target)

    def test_resources_name_what_the_pickup_deploys_to(self, consumer, target):
        assert consumer.resources(target)
        assert consumer.resources(target) == consumer.resources(dict(target))

    def test_a_delivery_is_seen_live_and_its_receipt_holds(self, consumer, pickup_ctx, credential, target):
        receipt = self.receipt(consumer, pickup_ctx, credential, target)
        observed = consumer.verify(target, pickup_ctx.now(), receipt, pickup_ctx.store, pickup_ctx.signals, True)
        assert observed.pending is None
        assert consumer.receipt_holds(pickup_ctx, target, receipt, pickup_ctx.now())

    def test_a_drifted_deployment_is_pending_and_its_receipt_no_longer_holds(
        self, consumer, pickup_ctx, credential, target, drift
    ):
        receipt = self.receipt(consumer, pickup_ctx, credential, target)
        drift()
        observed = consumer.verify(target, pickup_ctx.now(), receipt, pickup_ctx.store, pickup_ctx.signals, True)
        assert observed.pending
        assert not consumer.receipt_holds(pickup_ctx, target, receipt, pickup_ctx.now())

    def test_values_stay_out_of_the_receipt(self, consumer, pickup_ctx, credential, target):
        receipt = self.receipt(consumer, pickup_ctx, credential, target)
        text = json.dumps(receipt)
        assert not [value for value in self.values(pickup_ctx, target).values() if value.reveal() in text]


class JournalContract:
    """The invariants every `Journal` keeps. The subclass provides:

    - `journal`: a fresh, empty journal.
    - `second_writer`: another client of the same journal, as another machine would hold it.
    - `interleave`: `(record) -> None`, landing another writer's record just before this journal's next write.
    """

    def test_an_appended_record_reads_back(self, journal):
        journal.append({"id": "first", "action": "propagate"})
        assert [record["id"] for record in journal.read()] == ["first"]

    def test_records_read_in_the_order_they_were_appended(self, journal):
        for name in ("first", "second", "third"):
            journal.append({"id": name})
        assert [record["id"] for record in journal.read()] == ["first", "second", "third"]

    def test_a_second_writer_never_loses_a_record(self, journal, second_writer):
        journal.append({"id": "ours"})
        second_writer.append({"id": "theirs"})
        journal.append({"id": "ours-again"})
        assert {record["id"] for record in journal.read()} == {"ours", "theirs", "ours-again"}

    def test_a_write_that_races_another_keeps_both(self, journal, interleave):
        journal.append({"id": "ours"})
        interleave({"id": "theirs"})
        journal.append({"id": "ours-again"})
        assert [record["id"] for record in journal.read()] == ["ours", "theirs", "ours-again"]


class KillSwitchContract:
    """The invariants every `KillSwitch` keeps: it fails closed, and `pause` sets it, unless the switch declares
    `read_only = True` (it is set outside freshkey), in which case `pause` refuses and changes nothing. The subclass
    provides:

    - `switch`: a switch that is set to run.
    - `make_unreadable`: `() -> None`, making the next read of the switch fail.
    """

    def test_a_running_switch_reads_unpaused(self, switch):
        assert switch.paused() is False

    def test_pause_sets_the_switch(self, switch):
        if getattr(switch, "read_only", False):
            pytest.skip("a read-only switch is set outside freshkey")
        switch.pause()
        assert switch.paused() is True

    def test_an_unreadable_switch_raises_rather_than_reading_unpaused(self, switch, make_unreadable):
        make_unreadable()
        with pytest.raises(RotationError):
            switch.paused()

    def test_pausing_an_unreadable_switch_still_sets_it(self, switch, make_unreadable):
        if getattr(switch, "read_only", False):
            pytest.skip("a read-only switch is set outside freshkey")
        make_unreadable()
        switch.pause()
        assert switch.paused() is True

    def test_a_read_only_switch_refuses_to_pause_and_keeps_running(self, switch):
        if not getattr(switch, "read_only", False):
            pytest.skip("the switch can be set by freshkey")
        with pytest.raises(RotationError):
            switch.pause()
        assert switch.paused() is False