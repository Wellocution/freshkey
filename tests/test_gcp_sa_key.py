# SPDX-License-Identifier: FSL-1.1-ALv2
import base64
import itertools
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from freshkey import runner, state, window
from freshkey.model import Location
from freshkey.providers import base, build
from freshkey.providers.base import Context
from freshkey.secret import RevokeDeferred, RotationError, Secret

from freshkey.testing import FakeStore, consumer_items, from_entry, write_one

gcp_sa_key = pytest.importorskip("freshkey.providers.gcp_sa_key")

SA = "reporter@proj-1.iam.gserviceaccount.com"
PROJECT = "proj-1"
OLD_ID = "a" * 40
SA_UNIQUE_ID = "104857600000000000001"
REAL_TOKEN_PRINCIPALS = gcp_sa_key.token_principals
OPERATOR = {"operator@example.test", "100000000000.apps.googleusercontent.com"}
RAW = "prod:/api:GCP_SA_KEY"
B64 = "dev:/api:GCP_SA_KEY"
PROPAGATED = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)


def key_info(key_id: str, email: str = SA) -> dict:
    return {
        "type": "service_account",
        "project_id": PROJECT,
        "private_key_id": key_id,
        "private_key": f"-----BEGIN PRIVATE KEY-----\n{key_id}\n-----END PRIVATE KEY-----\n",
        "client_email": email,
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def pretty(key_id: str, email: str = SA) -> str:
    return json.dumps(key_info(key_id, email), indent=2)


def b64(key_id: str) -> str:
    return base64.b64encode(json.dumps(key_info(key_id)).encode()).decode()


def held_key_id(value: Secret) -> str:
    return gcp_sa_key.decode_key(value)[1]["private_key_id"]


class FakeGcloud:
    """The gcloud subcommands the provider runs, over an in-memory key list."""

    def __init__(self, keys: dict[str, bool]):
        self.keys = dict(keys)
        self.created: dict[str, datetime] = {}
        self.calls: list[list[str]] = []
        self.created_paths: list[Path] = []
        self._ids = (f"{n:040x}" for n in itertools.count(0xB0))
        self.mint_text = None
        self.stale_lists_after_disable = 0
        self._stale = {}

    def _ok(self, args, stdout=""):
        return gcp_sa_key.subprocess.CompletedProcess(args, 0, stdout, "")

    def __call__(self, args, **kwargs):
        assert args[0] == "gcloud" and args[-1] == "--quiet", args
        self.calls.append(args)
        command = args[1:5]
        if command == ["iam", "service-accounts", "keys", "list"]:
            listed = [
                {
                    "name": f"projects/{PROJECT}/serviceAccounts/{SA}/keys/{key_id}",
                    "validAfterTime": self.created.get(key_id, PROPAGATED).isoformat(),
                    **(
                        {"disabled": True}
                        if disabled and not self._stale.get(key_id)
                        else {}
                    ),
                }
                for key_id, disabled in self.keys.items()
            ]
            self._stale = {k: n - 1 for k, n in self._stale.items() if n > 1}
            return self._ok(args, json.dumps(listed))
        if command == ["iam", "service-accounts", "keys", "create"]:
            path = Path(args[5])
            assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
            new_id = next(self._ids)
            path.write_text(
                self.mint_text(new_id) if self.mint_text else pretty(new_id)
            )
            self.created_paths.append(path)
            self.keys[new_id] = False
            return self._ok(args)
        if command == ["iam", "service-accounts", "keys", "disable"]:
            self.keys[args[5]] = True
            if self.stale_lists_after_disable:
                self._stale[args[5]] = self.stale_lists_after_disable
            return self._ok(args)
        if command == ["iam", "service-accounts", "keys", "delete"]:
            del self.keys[args[5]]
            return self._ok(args)
        if args[1:4] == ["iam", "service-accounts", "describe"]:
            assert args[4] == SA, args
            return self._ok(args, json.dumps({"email": SA, "uniqueId": SA_UNIQUE_ID}))
        if args[1:3] == ["auth", "print-access-token"]:
            return self._ok(args, "ya29.operator\n")
        raise AssertionError(f"unexpected gcloud {args}")

    def disabled(self, key_id: str) -> bool:
        return self.keys[key_id]


class Api:
    def __init__(self, status: int = 200):
        self.status = status
        self.calls = []
        self.tokens = []

    def token(self, info, scopes, subject):
        self.tokens.append((info["private_key_id"], tuple(scopes), subject))
        return Secret("ya29.fake")

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("json")))
        return gcp_sa_key.httpx.Response(self.status)


class Monitoring:
    def __init__(self):
        self.status = 200
        self.body: dict = {"unit": "1"}
        self.error: Exception | None = None
        self.calls = []
        self.bodies = []

    def __call__(self, url, params, headers, timeout):
        self.calls.append((url, params, headers["Authorization"]))
        if self.error:
            raise self.error
        return gcp_sa_key.httpx.Response(
            self.status, json=self.bodies.pop(0) if self.bodies else self.body
        )


def series(key_id: str, *counts: int) -> dict:
    return {
        "timeSeries": [
            {
                "metric": {"labels": {"key_id": key_id}},
                "points": [
                    {
                        "interval": {
                            "endTime": (
                                PROPAGATED + timedelta(minutes=30 * i)
                            ).isoformat()
                        },
                        "value": {"int64Value": str(c)},
                    }
                    for i, c in enumerate(counts)
                ],
            }
        ]
    }


def instant(key_id: str, at: datetime, count: int) -> dict:
    return {
        "timeSeries": [
            {
                "metric": {"labels": {"key_id": key_id}},
                "points": [
                    {
                        "interval": {"endTime": at.isoformat()},
                        "value": {"int64Value": str(count)},
                    }
                ],
            }
        ]
    }


ENGINE = {
    "module": "gcp_sa_key",
    "sync_wait_s": 0,
    "verify_timeout_s": 0,
    "verify": {
        "scopes": ["https://www.googleapis.com/auth/userinfo.email"],
        "method": "GET",
        "url": "https://verify.example.test/v1/ping",
    },
}


def credential(locations=(RAW, B64), **engine):
    return from_entry(
        {
            "id": "reporter",
            "vendor": "gcp",
            "mechanism": "custom",
            "locations": list(locations),
            "consumers": [{"kind": "store-scope", "scope": "prod:/api", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
            "verify": "GET /v1/ping",
            "soak": "7d",
            "provider": {**ENGINE, **engine},
        }
    )


@pytest.fixture
def gcloud(monkeypatch):
    fake = FakeGcloud({OLD_ID: False})
    monkeypatch.setattr(gcp_sa_key.subprocess, "run", fake)
    return fake


@pytest.fixture(autouse=True)
def principal(monkeypatch):
    """Who gcloud's token belongs to, as tokeninfo reports it; a test sets `who` to the rotated account."""

    class Principal:
        who: set[str] | Exception = OPERATOR

        def __call__(self, token):
            assert token.reveal() == "ya29.operator"
            if isinstance(self.who, Exception):
                raise self.who
            return set(self.who)

    fake = Principal()
    monkeypatch.setattr(gcp_sa_key, "token_principals", fake)
    return fake


@pytest.fixture(autouse=True)
def monitoring(monkeypatch):
    fake = Monitoring()
    monkeypatch.setattr(gcp_sa_key.httpx, "get", fake)
    return fake


@pytest.fixture
def api(monkeypatch):
    fake = Api()
    monkeypatch.setattr(gcp_sa_key, "access_token", fake.token)
    monkeypatch.setattr(gcp_sa_key.httpx, "request", fake.request)
    return fake


def ctx_at(infisical, now):
    return Context(
        store=infisical, interactive=False, now=lambda: now, out=lambda s: None
    )


@pytest.fixture
def propagated(state_dir, gcloud, api):
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    report = runner.rotate(credential(), ctx_at(infisical, PROPAGATED), execute=True)
    return infisical, report


def test_rotate_mints_verifies_and_keeps_each_location_encoding(
    propagated, gcloud, api
):
    infisical, report = propagated
    raw = infisical.get_secret(Location.parse(RAW)).value
    encoded = infisical.get_secret(Location.parse(B64)).value
    new_id = report["new"]["key_id"]
    assert new_id != OLD_ID and report["old"]["key_id"] == OLD_ID
    assert raw.reveal().startswith("{") and "\n" not in raw.reveal()
    assert gcp_sa_key.decode_key(encoded)[0] == "base64"
    assert held_key_id(raw) == held_key_id(encoded) == new_id
    assert [path.exists() or path.parent.exists() for path in gcloud.created_paths] == [
        False
    ]
    assert api.tokens == [(new_id, tuple(ENGINE["verify"]["scopes"]), None)]
    assert api.calls == [
        ("GET", ENGINE["verify"]["url"], None)
    ]
    assert len(infisical.batches) == 2
    assert not gcloud.disabled(OLD_ID)


def test_verify_failure_deletes_the_new_key_and_writes_nothing(state_dir, gcloud, api):
    api.status = 403
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    with pytest.raises(RotationError, match="returned 403, expected 200"):
        runner.rotate(credential(), ctx_at(infisical, PROPAGATED), execute=True)
    assert list(gcloud.keys) == [OLD_ID]
    assert infisical.batches == []
    assert state.pending_propagation("reporter") is None


def test_a_key_minted_for_the_wrong_account_is_deleted_at_once(state_dir, gcloud, api):
    gcloud.mint_text = lambda new_id: pretty(
        new_id, email="someone-else@example.iam.gserviceaccount.com"
    )
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    with pytest.raises(
        RotationError, match="minted key belongs to someone-else"
    ) as error:
        runner.rotate(credential(), ctx_at(infisical, PROPAGATED), execute=True)
    assert list(gcloud.keys) == [OLD_ID]
    assert any("deleted the unusable new key" in note for note in error.value.__notes__)
    assert infisical.batches == []


def test_an_unreadable_minted_key_is_named_for_manual_deletion(state_dir, gcloud, api):
    gcloud.mint_text = lambda new_id: "not json"
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    with pytest.raises(Exception) as error:
        runner.rotate(credential(), ctx_at(infisical, PROPAGATED), execute=True)
    assert any("could not be read" in note for note in error.value.__notes__)
    assert "not json" not in str(error.value)
    assert infisical.batches == []


def test_raw_and_base64_copies_of_one_key_are_one_value(gcloud):
    provider = build(credential(), ctx_at(FakeStore({}), PROPAGATED))
    provider.require_one_value(
        {
            Location.parse(RAW): Secret(pretty(OLD_ID)),
            Location.parse(B64): Secret(b64(OLD_ID)),
        }
    )
    with pytest.raises(RotationError, match="hold 2 different keys"):
        provider.require_one_value(
            {
                Location.parse(RAW): Secret(pretty(OLD_ID)),
                Location.parse(B64): Secret(b64("c" * 40)),
            }
        )


def test_preflight_lists_unknown_holders_and_stops_at_the_key_limit(gcloud):
    provider = build(credential(), ctx_at(FakeStore({}), PROPAGATED))
    old = {"service_account": SA, "project": PROJECT, "key_id": OLD_ID}
    gcloud.keys["d" * 40] = False
    gcloud.keys["e" * 40] = True
    lines = provider.preflight(old)
    assert (
        lines[-1]
        == "other active keys not held by this entry (unknown holders): dddddddd"
    )
    gcloud.keys.update({f"{n:040x}": True for n in range(7)})
    with pytest.raises(RotationError, match="10 keys, the GCP limit is 10"):
        provider.preflight(old)
    gcloud.keys = {OLD_ID: True}
    with pytest.raises(RotationError, match="already disabled"):
        provider.preflight(old)


def revoke_at(infisical, days_after: int, execute: bool = True) -> dict:
    return runner.revoke(
        credential(),
        ctx_at(infisical, PROPAGATED + timedelta(days=days_after)),
        execute,
    )


@pytest.mark.parametrize(
    ("status", "body", "error", "signal"),
    [
        (403, {}, None, "failed"),
        (200, {}, gcp_sa_key.httpx.ConnectError("down"), "failed"),
        (200, {"timeSeries": [{"metric": {"labels": {}}}]}, None, "failed"),
    ],
    ids=["http-error", "network-error", "malformed-series"],
)
def test_a_failed_usage_read_blocks_revoke(
    propagated, gcloud, monitoring, status, body, error, signal
):
    infisical, _ = propagated
    monitoring.status, monitoring.body, monitoring.error = status, body, error
    report = revoke_at(infisical, days_after=8)
    assert (report["usage"], report["gate"]["allowed"]) == (signal, False)
    assert report["action"] == "revoke-check"
    assert not gcloud.disabled(OLD_ID)


def test_usage_queries_exactly_the_old_key_over_the_window(
    propagated, gcloud, monitoring
):
    infisical, report = propagated
    revoke_at(infisical, days_after=8, execute=False)
    [(url, params, auth)] = monitoring.calls
    assert url == f"{gcp_sa_key.MONITORING}/projects/{PROJECT}/timeSeries"
    assert f'metric.labels.key_id="{OLD_ID}"' in params["filter"]
    assert gcp_sa_key.AUTHN_METRIC in params["filter"]
    assert params["interval.startTime"] == "2026-11-02T18:00:00+00:00"
    assert params["interval.endTime"] == "2026-11-09T18:00:00+00:00"
    assert not any(k.startswith("aggregation") for k in params)
    assert auth == "Bearer ya29.operator"


def test_a_window_past_metric_retention_is_failed(gcloud):
    provider = build(credential(), ctx_at(FakeStore({}), PROPAGATED))
    old = {"service_account": SA, "project": PROJECT, "key_id": OLD_ID}
    reading = provider.usage(old, PROPAGATED - timedelta(days=43))
    assert reading.signal.value == "failed"


@pytest.mark.parametrize(
    "old_counts,new_counts,signal",
    [
        ([2, 3], [2, 3], "unknown"),
        ([3, 3], [2, 3], "in_use"),
        ([2, 3], [], "in_use"),
        ([2, 3], [3, 2], "in_use"),
        ([2, 3], [2, 3, 1], "in_use"),
        ([0, 0], [2, 3], "unused"),
    ],
    ids=[
        "lockstep",
        "old-greater",
        "new-absent",
        "equal-totals",
        "extra-point",
        "zero-old",
    ],
)
def test_attribution_controls_the_usage_signal(
    propagated, monitoring, old_counts, new_counts, signal
):
    infisical, rotated = propagated
    new_id = rotated["new"]["key_id"]
    monitoring.body = {
        "timeSeries": series(OLD_ID, *old_counts)["timeSeries"]
        + (series(new_id, *new_counts)["timeSeries"] if new_counts else [])
    }
    report = revoke_at(infisical, days_after=8, execute=False)
    assert (report["usage"], report["gate"]["allowed"]) == (signal, True)
    if signal == "unknown":
        assert "unknown-by-attribution" in str(report)
        assert monitoring.calls[-1][1]["interval.startTime"] == PROPAGATED.isoformat()


@pytest.mark.parametrize(
    "flag,subject", [("true", "prod:/api:SUBJECT"), (True, None)]
)
def test_invalid_attribution_fallback_is_refused(gcloud, flag, subject):
    c = credential(
        attribution_fallback=flag, verify={**ENGINE["verify"], "subject": subject}
    )
    with pytest.raises(RotationError, match="attribution_fallback"):
        build(c, ctx_at(FakeStore({}), PROPAGATED))
    assert not gcloud.calls


@pytest.mark.parametrize("soak_minutes", [9, 10])
def test_attribution_fallback_minimum_soak_before_provider_calls(gcloud, soak_minutes):
    import dataclasses

    c = dataclasses.replace(
        credential(
            attribution_fallback=True,
            verify={**ENGINE["verify"], "subject": "prod:/api:SUBJECT"},
        ),
        soak=timedelta(minutes=soak_minutes),
    )
    if soak_minutes < 10:
        with pytest.raises(RotationError, match="attribution_fallback.*at least 10m"):
            build(c, ctx_at(FakeStore({}), PROPAGATED))
    else:
        build(c, ctx_at(FakeStore({}), PROPAGATED))
    assert not gcloud.calls


@pytest.mark.parametrize(
    "counts,signal", [([], "unknown"), ([0], "unknown"), ([2], "in_use")]
)
@pytest.mark.parametrize(
    "guard", ["complete", "inventory", "copies", "soak", "cutover"]
)
def test_delegated_short_soak_keeps_all_revoke_guards(
    propagated, monitoring, monkeypatch, counts, signal, guard
):
    import dataclasses
    from freshkey import cutover

    infisical, _ = propagated
    monitoring.body = series(OLD_ID, *counts) if counts else {}
    c = dataclasses.replace(
        credential(
            attribution_fallback=True,
            verify={**ENGINE["verify"], "subject": "prod:/api:SUBJECT"},
        ),
        soak=timedelta(minutes=10),
    )
    if guard == "inventory":
        c = dataclasses.replace(c, consumers=consumer_items([{"kind": "plain", "name": "unknown", "pickup": "unknown"}]))
    if guard == "copies":
        c = dataclasses.replace(c, copies_outside_store=["local key file"])
    if guard == "cutover":
        monkeypatch.setattr(
            cutover,
            "evaluate",
            lambda *args, **kwargs: [
                cutover.ConsumerStatus(
                    "orders", "sync-redeploy", cutover.Cutover.PENDING, ["no receipt"]
                )
            ],
        )
    report = runner.revoke(
        c,
        ctx_at(infisical, PROPAGATED + timedelta(minutes=9 if guard == "soak" else 10)),
        execute=False,
    )
    assert report["usage"] == signal
    assert report["gate"]["allowed"] is (guard == "complete")


def test_lockstep_requires_matching_intervals_and_labels(propagated, monitoring):
    infisical, rotated = propagated
    new = series(rotated["new"]["key_id"], 2)["timeSeries"][0]
    monitoring.body = {"timeSeries": series(OLD_ID, 2)["timeSeries"] + [new]}
    new["points"][0]["interval"]["endTime"] = "2026-11-01T18:01:00+00:00"
    assert revoke_at(infisical, 8, execute=False)["usage"] == "in_use"
    new["points"][0]["interval"]["endTime"] = PROPAGATED.isoformat()
    new["metric"]["labels"]["extra"] = "different"
    assert revoke_at(infisical, 8, execute=False)["usage"] == "in_use"


def test_attribution_query_reads_all_pages(propagated, monitoring):
    infisical, rotated = propagated
    monitoring.bodies = [
        series(OLD_ID, 2),
        {**series(OLD_ID, 2), "nextPageToken": "next"},
        series(rotated["new"]["key_id"], 3),
    ]
    assert revoke_at(infisical, 8, execute=False)["usage"] == "in_use"
    assert monitoring.calls[-1][1]["pageToken"] == "next"


def test_attribution_query_failure_still_blocks(propagated, monitoring):
    infisical, _ = propagated
    monitoring.bodies = [
        series(OLD_ID, 2),
        {"timeSeries": [{"metric": {"labels": {}}}]},
    ]
    assert revoke_at(infisical, 8, execute=False)["usage"] == "failed"


@pytest.mark.parametrize(
    "email,key_id", [(SA, OLD_ID), ("other@example.com", "b" * 40)]
)
def test_attribution_requires_a_replacement_of_the_same_account(
    gcloud, monitoring, email, key_id
):
    infisical = FakeStore({RAW: pretty(key_id, email=email)})
    provider = build(credential([RAW]), ctx_at(infisical, PROPAGATED))
    monitoring.body = series(OLD_ID, 2)
    old = {"service_account": SA, "project": PROJECT, "key_id": OLD_ID}
    assert provider.usage(old, PROPAGATED).signal.value == "in_use"


def test_missing_replacement_metadata_fails_closed(propagated, monitoring, monkeypatch):
    infisical, _ = propagated
    monitoring.body = series(OLD_ID, 2)
    monkeypatch.setattr(gcp_sa_key.GcpSaKey, "_keys", lambda *args: {OLD_ID: {}})
    assert revoke_at(infisical, 8, execute=False)["usage"] == "failed"


@pytest.mark.parametrize(
    "metadata",
    [
        {"validAfterTime": (PROPAGATED + timedelta(days=9)).isoformat()},
        {"validAfterTime": (PROPAGATED - timedelta(days=43)).isoformat()},
        {"disabled": True},
    ],
)
def test_lockstep_requires_a_valid_replacement_window(
    propagated, monitoring, monkeypatch, metadata
):
    infisical, rotated = propagated
    new_id = rotated["new"]["key_id"]
    monitoring.body = {
        "timeSeries": series(OLD_ID, 2)["timeSeries"] + series(new_id, 2)["timeSeries"]
    }
    monkeypatch.setattr(
        gcp_sa_key.GcpSaKey,
        "_keys",
        lambda *args: {
            OLD_ID: {},
            new_id: {"validAfterTime": PROPAGATED.isoformat(), **metadata},
        },
    )
    assert revoke_at(infisical, 8, execute=False)["usage"] == "in_use"


def bucket(start: datetime, end: datetime, count: int) -> dict:
    return {
        "interval": {"startTime": start.isoformat(), "endTime": end.isoformat()},
        "value": {"int64Value": str(count)},
    }


MANY = {f"p{k}": 1 for k in range(44)}


@pytest.mark.parametrize(
    "old_counts,new_counts,witness_counts,allowed",
    [
        ({"a": 1, "b": 1, "c": 1}, {"a": 1, "c": 1}, {"a": 1, "b": 1, "c": 1}, True),
        ({"a": 1, "b": 1, "c": 1}, {"a": 1, "c": 1}, {"a": 1, "c": 1}, False),
        ({"a": 1, "b": 1, "c": 1}, {"a": 1, "c": 1}, {"b": 1}, False),
        ({"a": 1, "b": 1, "c": 1}, {"a": 1, "c": 1}, {"a": 2, "b": 1, "c": 1}, False),
        ({"b": 1}, {}, {"b": 1}, False),
        (MANY, {k: 1 for k in list(MANY)[3:]}, MANY, False),
    ],
    ids=[
        "dropout-mirrored-by-another-key",
        "solo-old-point",
        "witness-reports-only-the-dropout",
        "witness-disagrees-elsewhere",
        "no-direct-match",
        "three-dropouts-in-44-points",
    ],
)
def test_a_replacement_dropout_counts_as_mirrored_only_when_another_key_mirrors_the_old_key(
    propagated, gcloud, monitoring, old_counts, new_counts, witness_counts, allowed
):
    """The old key and the system key show 1 and the replacement no point."""
    infisical, rotated = propagated
    new_id = rotated["new"]["key_id"]
    at = lambda minutes: PROPAGATED + timedelta(days=8, minutes=minutes)  # noqa: E731
    buckets = {
        "a": (at(-40), at(-30)),
        "b": (at(-30), at(-20)),
        "c": (at(-20), at(-10)),
        **{f"p{k}": (at(-50 - 10 * k), at(-40 - 10 * k)) for k in range(44)},
    }
    monitoring.body = {
        "timeSeries": [
            {
                "metric": {"labels": {"key_id": key_id}},
                "points": [bucket(*buckets[name], c) for name, c in counts.items()],
            }
            for key_id, counts in (
                (OLD_ID, old_counts),
                (new_id, new_counts),
                ("d" * 40, witness_counts),
            )
        ]
    }
    result = revoke_at(infisical, days_after=8, execute=False)
    assert result["usage"] == ("unknown" if allowed else "in_use")
    if allowed:
        assert "1 replacement dropout(s)" in str(result["usage_evidence"])
        lockstep_query = monitoring.calls[-1][1]["filter"]
        assert f'resource.labels.unique_id="{SA_UNIQUE_ID}"' in lockstep_query


@pytest.mark.parametrize(
    "body",
    [{"unit": "1"}, series(OLD_ID, 0, 0), series("b" * 40, 5)],
    ids=["no-series", "zero-events", "only-another-keys-events"],
)
def test_revoke_disables_the_idle_old_key_and_deletes_it_a_soak_later(
    propagated, gcloud, monitoring, body
):
    infisical, report = propagated
    monitoring.body = body
    with pytest.raises(
        RevokeDeferred, match=f"disabled old key {OLD_ID}; it is not deleted yet"
    ):
        revoke_at(infisical, days_after=8)
    assert gcloud.disabled(OLD_ID)
    assert not gcloud.disabled(report["new"]["key_id"])
    assert state.pending_propagation("reporter") is not None

    with pytest.raises(RotationError, match="delete on or after 2026-11-16 18:00 UTC"):
        revoke_at(infisical, days_after=12)
    assert OLD_ID in gcloud.keys

    result = revoke_at(infisical, days_after=15)
    assert result["revoked"] == [
        f"deleted old key {OLD_ID} (disabled since 2026-11-09 18:00 UTC)"
    ]
    assert set(gcloud.keys) == {report["new"]["key_id"]}
    with pytest.raises(RotationError, match="no executed propagate awaiting revoke"):
        revoke_at(infisical, days_after=16)


def test_revoke_waits_out_a_key_listing_that_lags_the_disable(
    propagated, gcloud, monitoring, monkeypatch
):
    infisical, _ = propagated
    monitoring.body = series(OLD_ID, 0, 0)
    gcloud.stale_lists_after_disable = 2
    monkeypatch.setitem(ENGINE, "verify_timeout_s", 60)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: None)
    with pytest.raises(RevokeDeferred, match=f"disabled old key {OLD_ID}"):
        revoke_at(infisical, days_after=8)
    assert gcloud.disabled(OLD_ID)


def test_revoke_fails_when_the_key_never_reads_disabled(
    propagated, gcloud, monitoring, monkeypatch
):
    infisical, _ = propagated
    monitoring.body = series(OLD_ID, 0, 0)
    gcloud.stale_lists_after_disable = 10**6
    monkeypatch.setitem(ENGINE, "verify_timeout_s", 60)
    clock = itertools.count(0, 100)
    monkeypatch.setattr(base.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(base.time, "sleep", lambda seconds: None)
    with pytest.raises(RotationError, match="still reads enabled after disable"):
        revoke_at(infisical, days_after=8)


def test_the_revoke_phase_reads_disable_then_wait_then_delete(propagated, gcloud):
    infisical, report = propagated
    provider = lambda days: build(  # noqa: E731
        credential(), ctx_at(infisical, PROPAGATED + timedelta(days=days))
    )
    assert provider(8).revoke_phase(report["old"]) == ("deactivate", "")
    with pytest.raises(RevokeDeferred):
        revoke_at(infisical, days_after=8)
    phase, reason = provider(10).revoke_phase(report["old"])
    assert phase == "wait" and "delete waits until 2026-11-16 18:00 UTC" in reason
    assert provider(15).revoke_phase(report["old"]) == ("complete", "")


def test_revoke_dry_run_never_disables(propagated, gcloud):
    infisical, _ = propagated
    assert revoke_at(infisical, days_after=8, execute=False)["gate"]["allowed"]
    assert not any(
        call[1:5] == ["iam", "service-accounts", "keys", "disable"]
        for call in gcloud.calls
    )


def test_revoke_refuses_while_infisical_serves_the_old_key_in_another_encoding(
    propagated, gcloud
):
    infisical, _ = propagated
    infisical.put(Location.parse(RAW), json.dumps(key_info(OLD_ID)))
    with pytest.raises(RotationError, match="still serves key aaaaaaaa"):
        revoke_at(infisical, days_after=8)
    assert not gcloud.disabled(OLD_ID)


def test_a_key_disabled_by_hand_waits_the_full_soak_before_delete(propagated, gcloud):
    infisical, _ = propagated
    gcloud.keys[OLD_ID] = True
    with pytest.raises(RotationError, match="delete on or after 2026-11-16 18:00 UTC"):
        revoke_at(infisical, days_after=8)
    assert OLD_ID in gcloud.keys
    revoke_at(infisical, days_after=15)
    assert OLD_ID not in gcloud.keys


def test_access_token_signs_a_jwt_bearer_grant(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    info = {**key_info(OLD_ID), "private_key": pem}
    sent = {}

    def post(url, data, timeout):
        sent.update(url=url, **data)
        return gcp_sa_key.httpx.Response(200, json={"access_token": "ya29.new"})

    monkeypatch.setattr(gcp_sa_key.httpx, "post", post)
    token = gcp_sa_key.access_token(info, ["scope-a", "scope-b"], "admin@example.com")
    assert token.reveal() == "ya29.new"
    header, claims = (
        json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        for part in sent["assertion"].split(".")[:2]
    )
    assert header["kid"] == OLD_ID
    assert claims["iss"] == SA and claims["sub"] == "admin@example.com"
    assert claims["scope"] == "scope-a scope-b" and claims["aud"] == sent["url"]
    assert sent["grant_type"] == gcp_sa_key.JWT_BEARER


def test_revoke_refuses_pinned_versions_that_hold_another_key(propagated, gcloud):
    infisical, report = propagated
    provider = build(credential(), ctx_at(infisical, PROPAGATED))
    with pytest.raises(
        RotationError, match="pinned prior versions do not hold key aaaaaaaa"
    ):
        provider.revoke(report["old"], {Location.parse(RAW): Secret(pretty("f" * 40))})
    assert not gcloud.disabled(OLD_ID)


def test_a_subject_held_as_a_reference_is_followed(state_dir, gcloud, api):
    subject = "prod:/api:GCP_SA_SUBJECT"
    infisical = FakeStore(
        {
            RAW: pretty(OLD_ID),
            subject: "${prod.vendors.google.ADMIN_EMAIL}",
            "prod:/vendors/google:ADMIN_EMAIL": "admin@example.com",
        }
    )
    verify = {**ENGINE["verify"], "subject": subject}
    runner.rotate(
        credential([RAW], verify=verify), ctx_at(infisical, PROPAGATED), execute=True
    )
    assert api.tokens[0][2] == "admin@example.com"


def test_gcloud_runs_without_identity_switching_cloudsdk_auth_vars(monkeypatch):
    seen = []

    def run(args, **kwargs):
        seen.append(kwargs["env"])
        return gcp_sa_key.subprocess.CompletedProcess(args, 0, "ya29.operator\n", "")

    monkeypatch.setattr(gcp_sa_key.subprocess, "run", run)
    for name in (
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        "CLOUDSDK_AUTH_ACCESS_TOKEN",
        "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
        "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT",
    ):
        monkeypatch.setenv(name, "/tmp/rotated-key.json")
    monkeypatch.setenv("CLOUDSDK_CORE_PROJECT", "proj-1")

    gcp_sa_key.operator_access_token()

    [env] = seen
    assert not [k for k in env if k.startswith("CLOUDSDK_AUTH_")]
    assert env["CLOUDSDK_CORE_PROJECT"] == "proj-1"


@pytest.mark.parametrize(
    "who", [{SA}, {SA_UNIQUE_ID, "other"}], ids=["email", "unique-id"]
)
def test_preflight_refuses_gcloud_running_as_the_rotated_account(
    state_dir, gcloud, api, principal, who
):
    principal.who = who
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    with pytest.raises(RotationError, match="the account being rotated"):
        runner.rotate(credential(), ctx_at(infisical, PROPAGATED), execute=True)
    assert set(gcloud.keys) == {OLD_ID} and infisical.batches == []


def test_preflight_refuses_when_tokeninfo_cannot_say_who_gcloud_is(
    state_dir, gcloud, api, principal
):
    principal.who = RotationError(
        "tokeninfo returned 400; cannot tell who gcloud runs as"
    )
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    with pytest.raises(RotationError, match="cannot tell who gcloud runs as"):
        runner.rotate(credential(), ctx_at(infisical, PROPAGATED), execute=True)
    assert set(gcloud.keys) == {OLD_ID}


def test_revoke_refuses_gcloud_running_as_the_rotated_account(
    propagated, gcloud, principal
):
    infisical, _ = propagated
    principal.who = {SA}
    with pytest.raises(RotationError, match="the account being rotated"):
        runner.revoke(
            credential(),
            ctx_at(infisical, PROPAGATED + timedelta(days=8)),
            execute=True,
        )
    assert not gcloud.disabled(OLD_ID)


def credential_file(tmp_path, kind):
    path = tmp_path / f"{kind}.json"
    path.write_text(json.dumps({"type": kind}))
    return str(path)


def test_the_runner_keeps_only_a_federated_credential_file(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "ya29.injected")
    monkeypatch.setenv(
        gcp_sa_key.CREDENTIAL_FILE_VAR, credential_file(tmp_path, "external_account")
    )
    env = gcp_sa_key.gcloud_env(runner=True)
    assert env[gcp_sa_key.CREDENTIAL_FILE_VAR].endswith("external_account.json")
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in env
    assert gcp_sa_key.CREDENTIAL_FILE_VAR not in gcp_sa_key.gcloud_env(runner=False)


@pytest.mark.parametrize("kind", ["service_account", "authorized_user"])
def test_the_runner_refuses_a_credential_file_that_holds_a_key(
    monkeypatch, tmp_path, kind
):
    monkeypatch.setenv(gcp_sa_key.CREDENTIAL_FILE_VAR, credential_file(tmp_path, kind))
    with pytest.raises(RotationError, match="external_account"):
        gcp_sa_key.gcloud_env(runner=True)


def test_token_principals_posts_the_token_in_the_body(monkeypatch):
    seen = {}

    def post(url, data, timeout):
        seen.update(url=url, data=data)
        return gcp_sa_key.httpx.Response(
            200, json={"email": SA, "azp": SA_UNIQUE_ID, "sub": SA_UNIQUE_ID}
        )

    monkeypatch.setattr(gcp_sa_key.httpx, "post", post)
    assert REAL_TOKEN_PRINCIPALS(Secret("ya29.x")) == {SA, SA_UNIQUE_ID}
    assert seen == {"url": gcp_sa_key.TOKENINFO, "data": {"access_token": "ya29.x"}}


def test_an_old_key_deleted_by_hand_completes_the_revoke(propagated, gcloud):
    infisical, _ = propagated
    del gcloud.keys[OLD_ID]
    assert revoke_at(infisical, days_after=8)["revoked"] == [
        f"old key {OLD_ID} already deleted"
    ]


def test_a_disabled_key_deleted_by_hand_ends_its_generation_despite_refusing_usage(
    propagated, gcloud, monitoring
):
    """The delete gate must not refuse on metric history the deleted key could never clear."""
    infisical, _ = propagated
    with pytest.raises(RevokeDeferred):
        revoke_at(infisical, days_after=8)
    monitoring.body = instant(OLD_ID, PROPAGATED + timedelta(days=8, hours=1), 1)
    assert not revoke_at(infisical, days_after=9)["gate"]["allowed"]
    del gcloud.keys[OLD_ID]
    report = revoke_at(infisical, days_after=9)
    assert report["revoked"] == [f"old key {OLD_ID} already deleted"]
    assert not state.pending_propagations(credential().id)


@pytest.mark.parametrize("delegated", [False, True])
def test_daily_gcp_window_rotates_while_previous_key_awaits_delete(
    state_dir, gcloud, api, monkeypatch, delegated
):
    import dataclasses
    from freshkey.testing import FakeSignals

    now = [PROPAGATED]

    class JournalTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(state, "datetime", JournalTime)
    monkeypatch.setattr(runner.time, "sleep", lambda *args: None)
    monkeypatch.setattr(window, "read_kill_switch", lambda: False)
    infisical = FakeStore({RAW: pretty(OLD_ID), B64: b64(OLD_ID)})
    c = dataclasses.replace(credential(), cadence_days=1, soak=timedelta(hours=4))
    if delegated:
        subject = "prod:/api:SUBJECT"
        infisical.put(Location.parse(subject), "admin@example.com")
        c = dataclasses.replace(
            c,
            soak=timedelta(minutes=10),
            provider={
                **c.provider,
                "attribution_fallback": True,
                "verify": {**ENGINE["verify"], "subject": subject},
            },
        )
    ctx = Context(
        infisical, interactive=False, now=lambda: now[0], signals=FakeSignals()
    )
    for day in range(4):
        outcome = write_one(
            ctx,
            window.Unit(c, "prod"),
            now[0].date(),
            lambda *args, **kwargs: False,
        )
        assert outcome.status == "done", outcome.reason
        assert "rotated" in outcome.actions
        assert len(gcloud.created_paths) == day + 1
        assert len(gcloud.keys) <= 3
        assert len(state.pending_propagations(c.id)) == (1 if day == 0 else 2)
        now[0] += timedelta(days=1)
    assert OLD_ID not in gcloud.keys


@pytest.mark.parametrize(
    "phase,stamp,incomplete",
    [("deactivate", True, False), ("wait", False, False), ("wait", True, True)],
)
def test_pending_gcp_bypass_requires_recorded_disable_and_complete_propagation(
    state_dir, monkeypatch, phase, stamp, incomplete
):
    from types import SimpleNamespace

    state.append(
        {
            "credential": "reporter",
            "mode": "execute",
            "action": "propagate-started" if incomplete else "propagate",
            "ts": PROPAGATED.isoformat(),
            "propagated_at": PROPAGATED.isoformat(),
            "old": {"key_id": OLD_ID},
            "prior": {},
        }
    )
    provider = SimpleNamespace(
        retirement_started=lambda *args: stamp,
        revoke_phase=lambda *args: (phase, ""),
    )
    monkeypatch.setattr(runner, "build", lambda *args: provider)
    with pytest.raises(RotationError):
        runner.pending_blocker(credential(), SimpleNamespace())


@pytest.mark.parametrize(
    "case", ["network", "json", "missing", "list", "empty", "wrong-type", "http"]
)
def test_access_token_errors_are_retryable_and_suppressed(monkeypatch, case):
    monkeypatch.setattr(
        gcp_sa_key.crypt.RSASigner, "from_service_account_info", lambda info: object()
    )
    monkeypatch.setattr(gcp_sa_key.jwt, "encode", lambda *args: b"assertion")

    def post(*args, **kwargs):
        if case == "network":
            raise gcp_sa_key.httpx.ConnectError("private-material")
        if case == "json":
            return gcp_sa_key.httpx.Response(200, text="private-material")
        body = {"error": "private-material"}
        if case == "list":
            body = []
        elif case in {"empty", "wrong-type"}:
            body = {
                "access_token": "" if case == "empty" else {"private-material": True}
            }
        return gcp_sa_key.httpx.Response(403 if case == "http" else 200, json=body)

    monkeypatch.setattr(gcp_sa_key.httpx, "post", post)
    with pytest.raises(RotationError) as error:
        gcp_sa_key.access_token(key_info(OLD_ID), ["scope"], None)
    assert "private-material" not in str(error.value)


def short_soak_credential():
    return from_entry(
        {
            "id": "reporter",
            "vendor": "gcp",
            "mechanism": "custom",
            "locations": [RAW, B64],
            "consumers": [{"kind": "store-scope", "scope": "prod:/api", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
            "verify": "GET /v1/ping",
            "soak": "1h",
            "delete_after": "4h",
            "provider": ENGINE,
        }
    )


def short_revoke_at(infisical, hours_after: float) -> dict:
    return runner.revoke(
        short_soak_credential(),
        ctx_at(infisical, PROPAGATED + timedelta(hours=hours_after)),
        True,
    )


def test_a_short_soak_disables_after_an_hour_and_the_delete_reads_usage_back_over_both(
    propagated, gcloud, monitoring
):
    infisical, report = propagated
    with pytest.raises(RevokeDeferred, match=f"disabled old key {OLD_ID}"):
        short_revoke_at(infisical, 1)
    assert monitoring.calls[-1][1]["interval.startTime"] == PROPAGATED.isoformat()
    assert gcloud.disabled(OLD_ID)

    phase, reason = build(
        short_soak_credential(), ctx_at(infisical, PROPAGATED + timedelta(hours=4))
    ).revoke_phase(report["old"])
    assert phase == "wait" and "delete waits until 2026-11-01 23:00 UTC" in reason
    early = short_revoke_at(infisical, 4)
    assert not early["gate"]["allowed"] and "soak not over" in early["gate"]["reason"]
    assert OLD_ID in gcloud.keys

    monitoring.body = instant(OLD_ID, PROPAGATED + timedelta(hours=2), 3)
    blocked = short_revoke_at(infisical, 5)
    assert monitoring.calls[-1][1]["interval.startTime"] == PROPAGATED.isoformat()
    assert (blocked["usage"], blocked["gate"]["allowed"]) == ("in_use", False)
    assert OLD_ID in gcloud.keys

    monitoring.body = series(OLD_ID, 0, 0)
    result = short_revoke_at(infisical, 6)
    assert monitoring.calls[-1][1]["interval.startTime"] == PROPAGATED.isoformat()
    assert result["revoked"] == [
        f"deleted old key {OLD_ID} (disabled since 2026-11-01 19:00 UTC)"
    ]


class PublishedMonitoring(Monitoring):
    """Answers only with points inside the requested interval, as Cloud Monitoring does."""

    def __call__(self, url, params, headers, timeout):
        response = super().__call__(url, params, headers, timeout)
        start = datetime.fromisoformat(params["interval.startTime"])
        body = response.json()
        for each in body.get("timeSeries", []):
            each["points"] = [
                p
                for p in each["points"]
                if datetime.fromisoformat(p["interval"]["endTime"]) >= start
            ]
        return gcp_sa_key.httpx.Response(response.status_code, json=body)


@pytest.fixture
def published(monkeypatch):
    fake = PublishedMonitoring()
    monkeypatch.setattr(gcp_sa_key.httpx, "get", fake)
    return fake


@pytest.mark.parametrize(
    ("point_hours", "read_hours", "usage"),
    [(0.5, 5, "unused"), (1, 5, "in_use"), (2, 5, "in_use"), (0.5, 3.5, "in_use")],
    ids=["late-pre-disable", "at-the-disable", "after-the-disable", "inside-the-lag"],
)
def test_past_the_lag_a_disabled_key_counts_only_events_from_its_disable_on(
    propagated, gcloud, published, point_hours, read_hours, usage
):
    """A pre-disable event published late must not keep every later delete read in_use."""
    infisical, _ = propagated
    with pytest.raises(RevokeDeferred, match=f"disabled old key {OLD_ID}"):
        short_revoke_at(infisical, 1)
    published.body = series(OLD_ID, *[0] * int(point_hours * 2), 2)
    result = short_revoke_at(infisical, read_hours)
    assert result["usage"] == usage
    assert (OLD_ID not in gcloud.keys) is (usage == "unused")
    if usage == "unused":
        assert "2 from before it ignored" in str(result["usage_evidence"])


def test_a_late_disable_reads_the_delete_from_the_disable_gate_start(
    propagated, gcloud, published
):
    infisical, _ = propagated
    with pytest.raises(RevokeDeferred, match=f"disabled old key {OLD_ID}"):
        short_revoke_at(infisical, 10)
    assert (
        published.calls[-1][1]["interval.startTime"]
        == (PROPAGATED + timedelta(hours=9)).isoformat()
    )
    result = short_revoke_at(infisical, 40)
    assert (
        published.calls[-1][1]["interval.startTime"]
        == (PROPAGATED + timedelta(hours=9)).isoformat()
    )
    assert result["revoked"] == [
        f"deleted old key {OLD_ID} (disabled since 2026-11-02 04:00 UTC)"
    ]
