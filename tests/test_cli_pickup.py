# SPDX-License-Identifier: FSL-1.1-ALv2
from datetime import datetime, timezone

import pytest

from freshkey import cli, state
from freshkey.secret import RotationError

from freshkey.testing import FakeStore, from_document, install_provider
from .test_window import FakeVendor, entry
from freshkey.consumers import cloud_run as cloud_run_pickup
from freshkey.consumers import modal as modal_pickup

pytestmark = pytest.mark.real_cutover


@pytest.fixture
def canary(monkeypatch, state_dir):
    clock = [datetime(2026, 10, 25, tzinfo=timezone.utc)]

    class Time(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(state, "datetime", Time)
    monkeypatch.setattr(cloud_run_pickup, "datetime", Time)
    monkeypatch.setattr(modal_pickup, "datetime", Time)
    install_provider(monkeypatch, "fake_vendor", FakeVendor)
    monkeypatch.setattr(FakeVendor, "revoked", [])
    monkeypatch.setattr(FakeVendor, "usage_signal", {})
    monkeypatch.setattr(FakeVendor, "fail_mint", set())
    monkeypatch.setattr(FakeVendor, "fail_cleanup", set())
    monkeypatch.setattr("freshkey.stores.infisical.session_token", lambda: "fake")
    return clock


@pytest.mark.parametrize(
    "problem, execute",
    [("missing", True), ("incomplete", True), ("no-targets", True), ("failure", True), ("failure", False)],
)
def test_pickup_refuses_invalid_state_and_surfaces_failure(
    canary, monkeypatch, capsys, problem, execute
):
    source = "prod:/vendors/vendor:KEY"
    target = {
        "kind": "cloud-run-revision",
        "sources": [source],
        "project": "project",
        "region": "region",
        "service": "service",
        "bindings": {source: "KEY=SYNCED_KEY"},
    }
    row = entry(
        "vendor",
        "R2",
        [source],
        consumers=[{"kind": "plain", "name": "fleet", "pickup": "redeploy", "pickups": [target]}],
    )
    fake = FakeStore({source: "old"})
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    monkeypatch.setattr("freshkey.stores.infisical.InfisicalClient", lambda token: fake)
    assert cli.main(["vendor", "--execute"]) == 0
    if problem == "missing":
        monkeypatch.setattr(state, "pending_propagation", lambda cid: None)
    elif problem == "incomplete":
        monkeypatch.setattr(
            state,
            "pending_propagation",
            lambda cid: {"incomplete": True, "writes": [], "prior": {}, "ts": "test"},
        )
    elif problem == "no-targets":
        del row["consumers"][0]["pickups"]
    else:

        def fail(*args, **kwargs):
            raise RotationError("pickup failed")

        monkeypatch.setattr(cloud_run_pickup, "_cloud_run", fail)
    args = ["vendor", "--pickup"] + (["--execute"] if execute else [])
    assert cli.main(args) == (0 if problem == "failure" and not execute else 1)
    assert not [row for row in state.read_all() if row["action"] == "pickup"]
    if problem == "failure" and execute:
        assert "pickup failed" in capsys.readouterr().err
        assert state.pending_propagation("vendor") is not None


def test_pickup_argument_conflicts():
    with pytest.raises(SystemExit) as error:
        cli.main(["vendor", "--revoke", "--pickup"])
    assert error.value.code == 2


def test_direct_rotation_enforces_hold(canary, monkeypatch, capsys):
    row = entry("vendor", "R2", ["prod:/vendor:KEY"])
    row["hold"] = "activation pending"
    fake = FakeStore({"prod:/vendor:KEY": "old-value"})
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    monkeypatch.setattr("freshkey.stores.infisical.InfisicalClient", lambda token: fake)
    assert cli.main(["vendor", "--execute"]) == 1
    assert fake.batches == []
    assert "held: activation pending" in capsys.readouterr().err
    assert state.read_all() == []


@pytest.mark.parametrize("execute, hold", [(True, None), (True, " "), (False, False)])
def test_direct_rotation_rejects_invalid_hold(
    canary, monkeypatch, capsys, hold, execute
):
    row = entry("vendor", "R2", ["prod:/vendor:KEY"], hold=hold)
    fake = FakeStore({"prod:/vendor:KEY": "old-value"})
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    monkeypatch.setattr("freshkey.stores.infisical.InfisicalClient", lambda token: fake)
    assert cli.main(["vendor", *(["--execute"] if execute else [])]) == 1
    assert "hold must state why" in capsys.readouterr().err
    assert fake.batches == []
    assert state.read_all() == []
