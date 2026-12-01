# SPDX-License-Identifier: FSL-1.1-ALv2
import copy
import datetime

import pytest

from freshkey import installation, registry, schema
from freshkey.secret import RegistryInvalid

ACME_KEY = ["prod:/vendors/acme:ACME_KEY", "dev:/vendors/acme:ACME_KEY"]
V2 = {
    "version": 2,
    "not_secret": {"keys": ["*_PUBLIC_ID"]},
    "volatile_keys": [{"location": "prod:/orders-api:FEATURE_SALT", "reason": "rewritten by the app on deploy"}],
    "credentials": [
        {
            "id": "acme/api",
            "locations": ACME_KEY,
            "vendor": "acme",
            "x-local": {"team": "payments"},
            "risk": "R2",
            "mechanism": "custom",
            "cadence": "7d",
            "soak": "6h",
            "last_rotated": datetime.date(2026, 11, 1),
            "copies_outside_store": [],
            "consumers": [
                {
                    "kind": "github-workflow",
                    "workflow": "deploy.yml",
                    "pickup": "next-run",
                    "signals": [{"kind": "github-workflow", "workflow": "deploy.yml"}],
                },
                {
                    "kind": "plain",
                    "name": "developer machines",
                    "pickup": "restart",
                    "pickups": [
                        {
                            "kind": "modal-secret",
                            "environment": "prod",
                            "secret": "acme",
                            "app": "orders-app",
                            "keys": ["ACME_KEY"],
                            "sources": ACME_KEY[:1],
                        }
                    ],
                },
                {"kind": "store-scope", "scope": "prod:/orders-api", "pickup": "sync-redeploy"},
                {"kind": "render", "service": "orders-worker", "pickup": "redeploy"},
            ],
            "usage_signal": "acme audit log",
            "verify": "GET /v1/me",
            "runbook": "runbooks/acme.md#rotate",
            "notes": "",
            "provider": {"module": "dual_key"},
            "keep_previous": 2,
        }
    ],
    "planned_credentials": [
        {
            "id": "acme/legacy",
            "locations": ["prod:/orders-api:ACME_LEGACY"],
            "vendor": "acme",
            "risk": "R3",
            "mechanism": "never",
            "cadence": None,
            "last_rotated": None,
            "copies_outside_store": "unknown",
            "consumers": "unknown",
            "usage_signal": "",
            "verify": "",
            "runbook": None,
            "notes": "retired with the old API",
        }
    ],
    "x-local": {"labels": ["public"]},
}


def test_a_version_2_document_passes_the_schema_and_the_field_checks():
    assert schema.problems(V2, schema.REGISTRY) == []
    assert registry.document_problems(V2) == []
    assert registry.parse(V2).credentials[0].cadence_days == 7


def test_any_other_version_is_refused():
    with pytest.raises(RegistryInvalid, match="registry version must be 2, got 1"):
        registry.parse({**V2, "version": 1})


def test_a_consumer_field_its_kind_does_not_own_is_refused():
    document = copy.deepcopy(V2)
    worker = next(item for item in document["credentials"][0]["consumers"] if item["kind"] == "render")
    worker["region"] = "oregon"

    assert registry.document_problems(document) == [
        "acme/api: consumer render orders-worker: render does not take region"
    ]


def test_a_location_naming_the_default_store_is_refused():
    _, default = installation.store_settings()
    assert registry.location_problem("prod:/billing:KEY") is None
    assert "names the default store" in registry.location_problem(f"{default}:prod:/billing:KEY")
