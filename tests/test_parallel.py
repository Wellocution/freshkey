# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey window --lanes` names what keeps a unit from running beside the others and the change that frees it, and
`freshkey doctor` warns at setup about a pickup kind that cannot name what it deploys to."""

import json

import pytest

from freshkey import cli, doctor, installation, parallel, pickup, reach_map, window
from freshkey.secret import RotationError
from freshkey.reach_map import ReachMap
from freshkey.testing import FakeConsumer, from_document

from .test_window import short_soak, world  # noqa: F401
from .test_window_lanes import webhook_target


@pytest.fixture
def mapped(monkeypatch):
    """Every credential of `registry` in the reach map, reached by no Secret Sync."""

    def use(registry):
        credentials = {entry["id"]: dict.fromkeys(entry["locations"], []) for entry in registry["credentials"]}
        monkeypatch.setattr(reach_map, "_live", ReachMap({"credentials": credentials}))

    return use


@pytest.mark.parametrize("turns", [False, True])
def test_a_staging_unit_deploying_what_a_prod_unit_deploys_runs_after_prod_or_takes_turns_beside_it(
    world, monkeypatch, mapped, capsys, turns
):
    registry = {
        "credentials": [
            short_soak(world, "staging-shared", env="staging"),
            short_soak(world, "staging-free", env="staging"),
            short_soak(world, "prod-shared", env="prod"),
        ]
    }
    audiences = {"staging-shared": "SHARED", "prod-shared": "SHARED", "staging-free": "FREE"}
    monkeypatch.setattr(pickup, "targets", lambda credential: [webhook_target(credential, audiences[credential.id])])
    monkeypatch.setattr(pickup.consumers()["webhook"], "deploys_in_deliver", turns)
    mapped(registry)
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document(registry))
    monkeypatch.setattr(installation, "secret_store", lambda: world.fake)

    assert cli.main(["window", "--lanes", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["prod"]["plain"] == ["prod-shared"]
    shared = "webhook prod:/vendors/webhook:SHARED"
    if turns:
        assert document["nonprod"]["beside_prod"] == ["staging-free", "staging-shared"]
        assert document["nonprod"]["turns_with_prod"] == [
            {"unit": "staging-shared", "with": "prod-shared", "on": [shared]}
        ]
        assert document["nonprod"]["after_prod"] == [] and document["serializing"] == []
        return
    assert document["nonprod"]["beside_prod"] == ["staging-free"]
    [after] = document["nonprod"]["after_prod"]
    assert after == {"unit": "staging-shared", "why": [f"deploys {shared} with prod-shared"]}
    [serializing] = document["serializing"]
    assert serializing["cause"] == "shared deploy" and serializing["fix"] == parallel.TURNS_FIX


class Opaque(FakeConsumer):
    def __init__(self, named):
        super().__init__()
        self.named = named

    def resources(self, target):
        return self.named


@pytest.mark.parametrize("named", [None, set()])
def test_a_pickup_kind_that_names_no_resources_warns_in_doctor_and_runs_alone_in_the_report(
    world, monkeypatch, mapped, named
):
    registry = {"credentials": [short_soak(world, cid, env="prod") for cid in ("prod-opaque", "prod-other")]}
    monkeypatch.setitem(pickup.consumers(), "opaque", Opaque(named))
    monkeypatch.setattr(
        pickup,
        "targets",
        lambda credential: [{"kind": "opaque", "name": "svc", "sources": [str(loc) for loc in credential.locations]}]
        if credential.id == "prod-opaque"
        else [],
    )
    mapped(registry)
    monkeypatch.setattr(installation, "secret_store", lambda: world.fake)
    reg = from_document(registry)

    [warning] = doctor.resource_warnings(reg)
    assert (warning.plugin, warning.status) == ("consumer opaque", "warning")
    assert "prod-opaque" in warning.note and "resources()" in warning.note
    assert doctor.report([warning])["ok"]

    [alone] = parallel.build(reg).serializing
    assert (alone.unit, alone.cause) == ("prod-opaque", "alone")
    assert "opaque pickup kind's resources() cannot name" in alone.fix

    opaque = next(credential for credential in reg.credentials if credential.id == "prod-opaque")
    assert window.retirement_resources(opaque) is window.ALONE
    with pytest.raises(RotationError, match="names nothing"):
        pickup.resources(pickup.targets(opaque)[0])
