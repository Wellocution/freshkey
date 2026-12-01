# SPDX-License-Identifier: FSL-1.1-ALv2
from dataclasses import asdict
import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from freshkey import cutover, pickup, state
from freshkey import journal as journals
from freshkey.consumers import hyperdrive
from freshkey.gate import PriorVersion
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.secret import RotationError
from freshkey.testing import ConsumerContract, FakeS3, FakeStore, from_entry

pytestmark = pytest.mark.real_cutover
NOW = datetime.now(timezone.utc)
TOKEN = "prod:/edge/db-proxy:DB_PROXY_TOKEN"
SOURCES = [f"prod:/orders-dashboard:{key}" for key in sorted(hyperdrive.KEYS)]
TARGET = dict(
    kind="hyperdrive-origin",
    account="a" * 32,
    config="b" * 32,
    name="orders",
    token=TOKEN,
    sources=SOURCES,
)


def credential():
    return from_entry(
        dict(
            id="db/orders-dashboard",
            locations=[
                s
                for s in SOURCES
                if Location.parse(s).key in {"DB_USER", "DB_PASSWORD"}
            ],
            consumers=[{"kind": "plain", "name": "worker", "pickup": "redeploy", "pickups": [TARGET]}],
        )
    )


@pytest.fixture
def world(state_dir):
    values = dict(
        DB_USER="old-user",
        DB_PASSWORD="old-password",
        DB_HOST="db.example",
        DB_DATABASE="database",
        DB_PORT="5432",
    )
    fake = FakeStore(
        {source: values[Location.parse(source).key] for source in SOURCES}
        | {TOKEN: "private-token"}
    )
    pins = {
        source: asdict(
            PriorVersion.from_record(fake.get_secret(Location.parse(source)), "")
        )
        for source in SOURCES
        if Location.parse(source).key in {"DB_USER", "DB_PASSWORD"}
    }
    for key, value in dict(DB_USER="new-user", DB_PASSWORD="new-password").items():
        fake.put(Location.parse(f"prod:/orders-dashboard:{key}"), value)
    state.append(
        dict(
            credential=credential().id,
            action="propagate",
            mode="execute",
            propagated_at=(NOW - timedelta(seconds=1)).isoformat(),
            prior=pins,
            old={},
        )
    )
    return SimpleNamespace(store=fake, now=lambda: NOW)


@pytest.fixture
def api(monkeypatch):
    config = dict(
        id=TARGET["config"],
        name=TARGET["name"],
        modified_on="v0",
        origin=dict(
            host="db.example",
            database="database",
            port=5432,
            scheme="postgres",
            user="old-user",
        ),
        caching={"disabled": True},
    )
    calls = []
    fault = {}
    real_client = httpx.Client

    def handle(request):
        assert request.url.scheme == "https"
        assert request.url.host.split(".") == ["api", "cloudflare", "com"]
        assert request.url.path.split("/") == [
            "", "client", "v4", "accounts", TARGET["account"], "hyperdrive", "configs", TARGET["config"]
        ]
        assert request.headers["Authorization"] == "Bearer private-token"
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, body))
        if fault.get("transport"):
            raise httpx.ReadTimeout("new-password private-token", request=request)
        if fault.get("http"):
            return httpx.Response(403, json={"errors": ["new-password private-token"]})
        if fault.get("json"):
            return httpx.Response(200, text="new-password private-token")
        if fault.get("result-shape"):
            return httpx.Response(200, json={"success": True, "result": []})
        if (
            fault.get("restore-patch-transport")
            and request.method == "PATCH"
            and body["origin"]["user"] == "old-user"
            or fault.get("restore-get-transport")
            and request.method == "GET"
            and config["origin"]["user"] == "old-user"
            and config["modified_on"] != "v0"
        ):
            raise httpx.ReadTimeout("new-password private-token", request=request)
        # Persistent: transient retries absorb a single 503 on this readback.
        if (
            fault.get("after-write")
            and request.method == "GET"
            and config["origin"]["user"] == "new-user"
        ):
            return httpx.Response(503, json={"success": False})
        if fault.get("shape"):
            return httpx.Response(200, json=[])
        if fault.get("envelope"):
            return httpx.Response(200, json={"success": False, "result": config})
        if request.method == "PATCH":
            assert set(body) == {"origin"} and set(body["origin"]) == {
                "user",
                "password",
            }
            if fault.get("patch") and (
                fault["patch"] == "all" or body["origin"]["user"] == "new-user"
            ):
                return httpx.Response(
                    400, json={"success": False, "errors": ["new-password"]}
                )
            config["origin"]["user"] = body["origin"]["user"]
            config["modified_on"] += "x"
        if (
            fault.get("timeout-write")
            and request.method == "PATCH"
            and config["origin"]["user"] == "new-user"
        ):
            del fault["timeout-write"]
            raise httpx.ReadTimeout("private-token new-password", request=request)
        result = copy.deepcopy(config)
        if (
            fault.get("ack")
            and request.method == "PATCH"
            and config["origin"]["user"] == "new-user"
        ):
            result["name"] = "wrong"
        if (
            fault.get("restore-readback")
            and request.method == "GET"
            and config["origin"]["user"] == "old-user"
            and config["modified_on"] != "v0"
        ):
            result["modified_on"] = "wrong"
        if (
            fault.get("readback")
            and request.method == "GET"
            and config["origin"]["user"] == "new-user"
        ):
            result["modified_on"] = "drift"
        return httpx.Response(200, json={"success": True, "result": result})

    monkeypatch.setattr(
        hyperdrive.httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(handle), trust_env=False
        ),
    )
    return config, calls, fault


def test_pickup_readback_gate_rollback_and_secret_free_journal(world, api):
    config, calls, _ = api
    pickup.perform(world, credential())
    assert [method for method, _ in calls] == ["GET", "PATCH", "GET"]
    assert calls[1][1]["origin"] == {"user": "new-user", "password": "new-password"}
    assert config["caching"] == {"disabled": True}
    status, _ = pickup.status(TARGET, NOW - timedelta(seconds=2), world.store, None)
    assert status is cutover.Cutover.CUT_OVER
    journal = json.dumps(state.read_all())
    assert all(
        value not in journal
        for value in ("new-password", "old-password", "private-token")
    )
    hyperdrive.rollback(world, credential(), TARGET)
    assert config["origin"]["user"] == "old-user"
    assert (
        pickup.status(TARGET, NOW - timedelta(seconds=2), world.store, None)[0]
        is cutover.Cutover.PENDING
    )
    pickup.perform(world, credential())
    assert config["origin"]["user"] == "new-user"


@pytest.mark.parametrize(
    "change",
    [
        "no-receipt",
        "stale",
        "password",
        "revision",
    ],
)
def test_gate_never_opens_for_missing_stale_or_drifted_evidence(world, api, change):
    config, _, _ = api
    if change != "no-receipt":
        pickup.perform(world, credential())
    floor = NOW - timedelta(seconds=2)
    if change == "stale":
        floor = NOW
    elif change == "password":
        world.store.put(
            Location.parse("prod:/orders-dashboard:DB_PASSWORD"), "different"
        )
    elif change == "revision":
        config["modified_on"] = "out-of-band-password-change"
    try:
        actual, _ = pickup.status(TARGET, floor, world.store, None)
        assert actual is cutover.Cutover.PENDING
    except RotationError:
        pass


@pytest.mark.parametrize("failure", ["patch", "readback", "source", "rollback"])
def test_failed_pickup_restores_prior_or_reports_failed_rollback_without_receipt(
    world, api, monkeypatch, failure
):
    config, calls, faults = api
    if failure == "patch":
        faults["patch"] = "new"
    elif failure == "rollback":
        faults["patch"] = "all"
    elif failure == "readback":
        faults["readback"] = True
    else:
        original = hyperdrive.patch

        def patch(*args):
            result = original(*args)
            world.store.put(
                Location.parse("prod:/orders-dashboard:DB_PASSWORD"), "drift"
            )
            return result

        monkeypatch.setattr(hyperdrive, "patch", patch)
    with pytest.raises(
        RotationError,
        match="rollback failed"
        if failure == "rollback"
        else "prior origin credentials restored",
    ):
        pickup.perform(world, credential())
    assert config["origin"]["user"] == "old-user"
    assert not any(row["action"] == "pickup" for row in state.read_all())
    patches = [body for method, body in calls if method == "PATCH"]
    assert patches[-1]["origin"] == {"user": "old-user", "password": "old-password"}


@pytest.mark.parametrize(
    "failure", ["transport", "http", "json", "envelope", "shape", "result-shape"]
)
def test_api_failures_are_sanitized(world, api, failure):
    api[2][failure] = True
    with pytest.raises(RotationError) as error:
        pickup.perform(world, credential())
    assert "new-password" not in str(error.value) and "private-token" not in str(
        error.value
    )
    assert not any(method == "PATCH" for method, _ in api[1])


@pytest.mark.parametrize(
    "failure", ["source", "readback-token", "restore-token", "restore-readback-token"]
)
def test_infisical_transport_after_patch_restores_or_reports_manual_repair(
    world, api, monkeypatch, failure
):
    config, calls, faults = api
    original = world.store.get_secret
    failed = False
    if failure.startswith("restore"):
        faults["readback"] = True

    def get_secret(location):
        nonlocal failed
        should_fail = (
            failure == "source"
            and location.key in hyperdrive.KEYS
            and len(calls) == 3
            or failure == "readback-token"
            and str(location) == TOKEN
            and len(calls) == 2
            or failure == "restore-token"
            and str(location) == TOKEN
            and len(calls) == 3
            or failure == "restore-readback-token"
            and str(location) == TOKEN
            and len(calls) == 4
        )
        if should_fail and not failed:
            failed = True
            raise httpx.ReadTimeout("new-password private-token")
        return original(location)

    monkeypatch.setattr(world.store, "get_secret", get_secret)
    manual_repair = failure.startswith("restore")
    with pytest.raises(
        RotationError,
        match="rollback failed; keep old role and repair manually"
        if manual_repair
        else "prior origin credentials restored",
    ) as error:
        pickup.perform(world, credential())
    assert failed
    assert "new-password" not in str(error.value) and "private-token" not in str(
        error.value
    )
    assert config["origin"]["user"] == (
        "new-user" if failure == "restore-token" else "old-user"
    )
    assert state.pending_propagation(credential().id)
    assert not any(row["action"] == "pickup" for row in state.read_all())


@pytest.mark.parametrize(
    "failure", ["missing", "incomplete", "pin", "value", "empty", "token", "identity"]
)
def test_preflight_failure_never_mutates(world, api, monkeypatch, failure):
    pending = state.pending_propagation(credential().id)
    if failure in {"missing", "incomplete", "pin"}:
        if failure == "incomplete":
            pending["incomplete"] = True
        if failure == "pin":
            pending["prior"] = {}
        monkeypatch.setattr(
            state,
            "pending_propagation",
            lambda *args: None if failure == "missing" else pending,
        )
    elif failure == "value":
        pending["prior"]["prod:/orders-dashboard:DB_PASSWORD"]["fp"] = "wrong"
        monkeypatch.setattr(state, "pending_propagation", lambda *args: pending)
    elif failure == "identity":
        api[0]["name"] = "wrong"
    else:
        world.store.put(
            Location.parse(
                TOKEN
                if failure == "token"
                else "prod:/orders-dashboard:DB_PASSWORD"
            ),
            "",
        )
    with pytest.raises(RotationError):
        pickup.perform(world, credential())
    assert not any(method == "PATCH" for method, _ in api[1])


@pytest.mark.parametrize(
    "changes",
    [
        {"account": "../x"},
        {"token": "bad"},
        {"name": ""},
        {"sources": SOURCES[:2]},
        {"sources": SOURCES + SOURCES[:1]},
        {
            "sources": [
                s.replace("/orders-dashboard", "/other", 1) if i == 0 else s
                for i, s in enumerate(SOURCES)
            ]
        },
    ],
)
def test_invalid_target(changes):
    with pytest.raises(RotationError):
        pickup.validate(TARGET | changes)


def test_completed_pickup_is_reused_only_while_live_revision_matches(world, api):
    pickup.perform(world, credential())
    first_patches = len([c for c in api[1] if c[0] == "PATCH"])
    pickup.perform(world, credential())
    assert len([c for c in api[1] if c[0] == "PATCH"]) == first_patches
    api[0]["modified_on"] = "external-edit"
    pickup.perform(world, credential())
    assert len([c for c in api[1] if c[0] == "PATCH"]) == first_patches + 1


@pytest.mark.parametrize("journal", ["file", "s3"])
def test_journal_failure_blocks_revoke_and_retry_persists_shared_receipt(
    world, api, monkeypatch, journal_file, journal
):
    if journal == "s3":
        s3 = FakeS3("freshkey-tests-journal", "journal.jsonl")
        s3.body = journal_file.read_text()
        monkeypatch.setenv("ROTATION_JOURNAL", "s3://freshkey-tests-journal/journal.jsonl")
        monkeypatch.setattr(journals, "aws", s3)

    def fail(*args):
        raise RotationError("journal unavailable")

    with monkeypatch.context() as patch:
        if journal == "s3":
            patch.setattr(journals.S3Journal, "append", fail)
        else:
            write = journals.write_record

            def write_local_only(path, record):
                if path == journal_file:
                    fail()
                write(path, record)

            patch.setattr(journals, "write_record", write_local_only)
        with pytest.raises(RotationError, match="journal unavailable"):
            pickup.perform(world, credential())

    since = NOW - timedelta(seconds=2)
    assert api[0]["origin"]["user"] == "new-user"
    assert len([r for r in state.read_all() if r["action"] == "pickup"]) == 1
    assert not any(r["action"] == "pickup" for r in state.read_journal())
    assert (
        pickup.status(TARGET, since, world.store, None)[0]
        is cutover.Cutover.PENDING
    )

    pickup.perform(world, credential())
    assert len([c for c in api[1] if c[0] == "PATCH"]) == 2
    assert len([r for r in state.read_journal() if r["action"] == "pickup"]) == 1
    state.state_path().unlink()
    assert (
        pickup.status(TARGET, since, world.store, None)[0]
        is cutover.Cutover.CUT_OVER
    )
    pickup.perform(world, credential())
    assert len([c for c in api[1] if c[0] == "PATCH"]) == 2


@pytest.mark.parametrize(
    "failure", ["patch", "readback", "identity", "recreated-secret", "no-fingerprint"]
)
def test_explicit_rollback_fails_closed(world, api, monkeypatch, failure):
    pickup.perform(world, credential())
    if failure == "patch":
        api[2]["patch"] = "all"
    elif failure == "readback":
        original = hyperdrive.request

        def request(infisical, target, method, body=None):
            result = original(infisical, target, method, body)
            if method == "GET" and api[0]["origin"]["user"] == "old-user":
                result["modified_on"] = "drift"
            return result

        monkeypatch.setattr(hyperdrive, "request", request)
    elif failure == "identity":
        api[0]["origin"]["host"] = "elsewhere"
    elif failure == "recreated-secret":
        world.store._ids[
            Location.parse("prod:/orders-dashboard:DB_PASSWORD")
        ] = "replacement"
        pending = state.pending_propagation(credential().id)
        world.store._versions["replacement"] = world.store._versions[
            pending["prior"]["prod:/orders-dashboard:DB_PASSWORD"]["secret_id"]
        ]
    else:
        pending = state.pending_propagation(credential().id)
        pending["prior"]["prod:/orders-dashboard:DB_PASSWORD"]["fp"] = None
        monkeypatch.setattr(state, "pending_propagation", lambda *args: pending)
    with pytest.raises(RotationError):
        hyperdrive.rollback(world, credential(), TARGET)


@pytest.mark.parametrize(
    "fault",
    [
        "timeout-write",
        "after-write",
        "ack",
        "restore-readback",
        "restore-patch-transport",
        "restore-get-transport",
    ],
)
def test_failures_after_remote_write_keep_revoke_closed(world, api, fault):
    api[2][fault] = True
    restore_failure = fault.startswith("restore")
    if restore_failure:
        api[2]["readback"] = True
    with pytest.raises(
        RotationError,
        match="rollback failed"
        if restore_failure
        else "prior origin credentials restored",
    ):
        pickup.perform(world, credential())
    assert api[0]["origin"]["user"] == (
        "new-user" if fault == "restore-patch-transport" else "old-user"
    )
    assert not any(row["action"] == "pickup" for row in state.read_all())


@pytest.mark.parametrize("port", [5433, "5432"])
def test_port_drift_blocks_retry_without_new_receipt(world, api, port):
    pickup.perform(world, credential())
    receipts = [row for row in state.read_all() if row["action"] == "pickup"]
    api[0]["origin"]["port"] = port
    calls_before = len(api[1])
    for _ in range(2):
        assert (
            pickup.status(TARGET, NOW - timedelta(seconds=2), world.store, None)[0]
            is cutover.Cutover.PENDING
        )
        with pytest.raises(RotationError, match="origin"):
            pickup.perform(world, credential())
    assert all(method == "GET" for method, _ in api[1][calls_before:])
    assert [row for row in state.read_all() if row["action"] == "pickup"] == receipts
    api[0]["origin"]["port"] = 5432
    pickup.perform(world, credential())
    assert (
        pickup.status(TARGET, NOW - timedelta(seconds=2), world.store, None)[0]
        is cutover.Cutover.CUT_OVER
    )


@pytest.mark.parametrize("port", ["0", "65536", "５４３２"])
def test_invalid_source_port_never_mutates(world, api, port):
    world.store.put(Location.parse("prod:/orders-dashboard:DB_PORT"), port)
    with pytest.raises(RotationError):
        pickup.perform(world, credential())
    assert not any(method == "PATCH" for method, _ in api[1])


class TestHyperdriveOrigin(ConsumerContract):
    @pytest.fixture
    def consumer(self):
        return hyperdrive.HYPERDRIVE_ORIGIN

    @pytest.fixture
    def target(self):
        return TARGET

    @pytest.fixture
    def invalid_target(self):
        return TARGET | {"config": "not-a-config-id"}

    @pytest.fixture
    def pickup_ctx(self, world, api):
        return Context(store=world.store, interactive=False, now=world.now, out=lambda line: None)

    @pytest.fixture
    def credential(self):
        return credential()

    @pytest.fixture
    def drift(self, api):
        return lambda: api[0].__setitem__("modified_on", "edited-in-the-dashboard")
