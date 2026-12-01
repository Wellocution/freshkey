# SPDX-License-Identifier: FSL-1.1-ALv2
import datetime

import pytest

from freshkey import check, providers, registry, registry_checks
from freshkey.cadence import reversible_retirement
from freshkey.secret import RotationError

from freshkey.testing import from_document, from_entry, pickups_of

def entry(**fields):
    return {
        "id": "vendor",
        "locations": [],
        "vendor": "vendor",
        "risk": "R2",
        "mechanism": "manual",
        "cadence": "90d",
        "last_rotated": datetime.date(2026, 7, 24),
        "copies_outside_store": [],
        "consumers": [],
        "usage_signal": "dashboard",
        "verify": "call it",
        "runbook": None,
        "notes": "",
        **fields,
    }


def problems(*entries):
    return check.registry_problems({"version": 2, "credentials": list(entries), "not_secret": {}})[1]


def test_engine_module_typo_and_bad_soak_are_reported():
    typo = problems(entry(provider={"module": "postgres-ab"}, soak="7d"))
    assert any("provider.module 'postgres-ab' is not one of" in e for e in typo)
    soak = problems(entry(provider={"module": "postgres_ab"}, soak="7"))
    assert any("duration '7' is not a whole number of m, h or d" in e for e in soak), soak
    assert (
        problems(entry(provider={"module": "postgres_ab"}, soak="7d"))
        == []
    )


def test_strict_needs_a_runbook_or_an_engine_that_can_rotate(tmp_path):
    (tmp_path / "runbook.md").write_text("## Rotate\n")

    def failing(*entries):
        return [
            p.split(":")[0]
            for p in registry_checks.strict_problems(
                from_document({"credentials": list(entries)}), tmp_path
            )
        ]

    assert failing(
        entry(id="bare"),
        entry(id="unknown-runbook", runbook="unknown"),
        entry(id="missing-anchor", runbook="runbook.md#nope"),
        entry(id="manual-no-steps", provider={"module": "generic_manual"}),
        entry(id="engine-typo", provider={"module": "postgres-ab"}),
        entry(id="eliminate", mechanism="eliminate", cadence=None),
    ) == [
        "bare",
        "unknown-runbook",
        "missing-anchor",
        "manual-no-steps",
        "engine-typo",
        "eliminate",
    ]
    assert (
        failing(
            entry(id="runbook", runbook="runbook.md#rotate"),
            entry(id="hf", vendor="huggingface", provider={"read_only": False}),
            entry(id="pg", provider={"module": "postgres_ab"}),
            entry(
                id="manual",
                provider={
                    "module": "generic_manual",
                    "steps": {"mint": ["Create a key"]},
                },
            ),
            entry(id="static", mechanism="never", cadence=None),
            entry(id="public", mechanism="not-secret", cadence=None),
        )
        == []
    )


NATIVE_KEY = "prod:/vendors/acme:VENDOR_KEY_ROTATED"
NATIVE_REF = "prod:/vendors/acme:VENDOR_KEY"


def native_entry(**fields):
    return entry(
        mechanism="store-native",
        cadence="1d",
        locations=[NATIVE_REF, NATIVE_KEY],
        provider={
            "module": "store_native",
            "store": "infisical",
            "rotation": "weekly-key",
            "type": "api-key",
            "rotated": [NATIVE_KEY],
        },
        **fields,
    )


def test_an_infisical_native_entry_is_never_enrolled_and_the_engine_refuses_it():
    from freshkey import window
    from freshkey.providers import module_class

    raw = native_entry(window_enrolled=True)
    assert not from_entry(raw).window_enrolled
    assert from_document({"credentials": [raw, entry()]}).natively_rotated == {
        registry.Location.parse(NATIVE_KEY)
    }
    units, skipped = window.plan_units(from_document({"credentials": [raw]}))
    assert units == []
    assert [(o.label, o.status, o.reason) for o in skipped] == [
        ("vendor", "skipped", "rotated by its store's own rotation")
    ]
    with pytest.raises(RotationError, match="own rotation \\(weekly-key\\)"):
        module_class(from_entry(raw))


def test_a_valid_infisical_native_entry_passes_without_window_soak_or_module_rules():
    assert problems(native_entry(**{"x-local": {"team": "payments"}})) == []


@pytest.mark.parametrize(
    "change,detail",
    [
        (
            {"mechanism": "browser-manual"},
            "module store_native needs mechanism store-native",
        ),
        ({"provider": {"rotation": " "}}, "store_native needs provider.rotation"),
        ({"provider": {"rotation": None}}, "store_native needs provider.rotation"),
        (
            {"provider": {"rotated": []}},
            "store_native provider.rotated must list some of the entry's locations",
        ),
        (
            {"provider": {"rotated": "prod:/x:Y"}},
            "store_native provider.rotated must list some of the entry's locations",
        ),
        (
            {"provider": {"rotated": [{"a": 1}]}},
            "store_native provider.rotated must list some of the entry's locations",
        ),
        (
            {"provider": {"rotated": ["prod:/other:KEY"]}},
            "store_native provider.rotated must list some of the entry's locations",
        ),
    ],
)
def test_an_infisical_native_entry_must_name_its_rotation_and_rotated_locations(change, detail):
    raw = native_entry()
    for field, value in change.items():
        if field == "provider":
            raw["provider"] = {**raw["provider"], **value}
        else:
            raw[field] = value
    assert any(detail in error for error in problems(raw)), problems(raw)


def test_a_daily_non_native_entry_still_gets_window_rules():
    raw = native_entry()
    raw["provider"] = {"module": "generic_manual"}
    raw["mechanism"] = "browser-manual"
    errors = problems(raw)
    assert any("may not be a window entry yet" in error for error in errors), errors
    assert any("needs a soak of at most" in error for error in errors), errors


def test_unknown_consumers_and_copies_are_incomplete_not_crashes():
    unknown_consumers = from_entry(entry(consumers="unknown"))
    assert unknown_consumers.consumers_complete is False
    assert list(pickups_of(unknown_consumers).values()) == ["unknown"]

    unknown_copies = from_entry(
        entry(
            consumers=[{"kind": "plain", "name": "orders-worker", "pickup": "sync-redeploy"}],
            copies_outside_store="unknown",
        )
    )
    assert unknown_copies.copies_outside_store == ["unknown"]
    assert unknown_copies.consumers_complete is False


def test_engine_keys_narrow_the_rotated_locations_and_reject_typos():
    raw = entry(
        locations=[
            "prod:/vendors/acme:VENDOR_ACCOUNT_ID",
            "prod:/vendors/acme:VENDOR_API_KEY",
            "dev:/vendors/acme:VENDOR_API_KEY",
        ]
    )
    assert len(from_entry(raw).locations) == 3
    narrowed = from_entry({**raw, "provider": {"keys": ["VENDOR_API_KEY"]}})
    assert [str(loc) for loc in narrowed.locations] == [
        "prod:/vendors/acme:VENDOR_API_KEY",
        "dev:/vendors/acme:VENDOR_API_KEY",
    ]
    with pytest.raises(RotationError, match="VENDOR_APIKEY"):
        from_entry({**raw, "provider": {"keys": ["VENDOR_APIKEY"]}})


@pytest.mark.parametrize(
    ("fields", "soak"),
    [
        ({"soak": "0h"}, datetime.timedelta(0)),
        ({}, datetime.timedelta(days=7)),
    ],
    ids=["zero-hours", "default"],
)
def test_soak_comes_from_the_one_soak_field_set(fields, soak):
    assert from_entry(entry(**fields)).soak == soak


@pytest.mark.parametrize("hold", [None, " ", False])
def test_invalid_present_hold_is_rejected_everywhere(tmp_path, hold):
    import yaml

    raw = entry(hold=hold)
    assert any("hold must state why" in e for e in problems(raw))
    with pytest.raises(RotationError, match="hold must state why"):
        from_entry(raw)
    for section in ("credentials", "planned_credentials"):
        path = tmp_path / "registry.yaml"
        path.write_text(yaml.safe_dump({"version": 2, section: [raw]}))
        with pytest.raises(RotationError, match="hold must state why"):
            registry.load(path)


IRREVERSIBLE_MODULES = [
    "twilio_auth_token",
    "postgres_ab",
    registry.DUAL_KEY,
    "openai_project_key",
    "mailgun_key",
    "cloudflare_api_token",
    "heroku_authorization",
    "generic_manual",
    None,
]


@pytest.mark.parametrize("module", IRREVERSIBLE_MODULES)
def test_only_a_reversible_first_retirement_may_split_its_delete_delay(module):
    raw = entry(
        cadence="1d",
        soak="1h",
        delete_after="4h",
        provider={"module": module} if module else {},
    )
    with pytest.raises(RotationError, match="delete_after is only for modules"):
        from_entry(raw)
    assert any(
        "delete_after is only for modules" in e
        for e in problems(raw)
    )


@pytest.mark.parametrize("module", sorted(reversible_retirement()))
def test_a_reversible_entry_disables_after_its_soak_and_deletes_after_its_delay(module):
    c = from_entry(
        entry(
            cadence="1d",
            soak="1h",
            delete_after="4h",
            provider={"module": module},
        )
    )
    assert (c.soak, c.delete_delay) == (
        datetime.timedelta(hours=1),
        datetime.timedelta(hours=4),
    )
    assert from_entry(
        entry(soak="4h", provider={"module": module})
    ).delete_delay == (datetime.timedelta(hours=4))


@pytest.mark.parametrize("value", ["0h", "-1h", True, "4", "2h"])
def test_a_delete_delay_must_be_a_duration_no_shorter_than_the_soak(value):
    with pytest.raises(RotationError, match="delete_after|duration"):
        from_entry(
            entry(
                soak="3h", delete_after=value, provider={"module": "gcp_sa_key"}
            )
        )


def test_gcp_metric_lag_is_held_by_the_delete_when_the_disable_soak_is_short():
    def gcp(**fields):
        return entry(
            cadence="1d",
            provider={
                "module": "gcp_sa_key",
                "verify": {"url": "https://x", "scopes": ["s"]},
            },
            **fields,
        )

    def lag_errors(raw):
        reason = registry_checks.revoke_blocker(from_document({"credentials": [raw]}).credentials[0]) or ""
        return "authn metric lags" in reason or "usage-publishing lag" in reason

    assert lag_errors(gcp(soak="1h"))
    assert lag_errors(gcp(soak="1h", delete_after="3h"))
    assert not lag_errors(gcp(soak="1h", delete_after="4h"))
    assert not lag_errors(gcp(soak="4h"))


def test_gcp_retention_bounds_the_soak_plus_the_delete_delay():
    def blocker(**fields):
        return (
            registry_checks.revoke_blocker(
                from_entry(
                    entry(
                        cadence="90d",
                        provider={
                            "module": "gcp_sa_key",
                            "verify": {"url": "https://x", "scopes": ["s"]},
                        },
                        **fields,
                    )
                )
            )
            or ""
        )

    retention = providers.GCP_METRIC_RETENTION_DAYS * 24
    assert "metric retention" in blocker(
        soak="10m", delete_after=f"{retention - 2}h"
    )
    assert "metric retention" not in blocker(
        soak="10m", delete_after=f"{retention - 3}h"
    )
    assert "metric retention" in blocker(soak="4h", delete_after=f"{retention - 3}h")
    assert "metric retention" not in blocker(
        soak="4h", delete_after=f"{retention - 4}h"
    )
    half = providers.GCP_METRIC_RETENTION_DAYS // 2
    assert "metric retention" in blocker(soak=f"{half + 1}d")
    assert "metric retention" not in blocker(soak=f"{half}d")


@pytest.mark.parametrize(
    "module,lag_hours", [("aws_iam_access_key", 4), ("gcp_sa_key", 3)]
)
def test_a_delete_before_the_vendor_publishes_last_use_is_refused(module, lag_hours):
    def raw(**fields):
        return entry(
            cadence="1d", soak="10m", provider={"module": module}, **fields
        )

    for early in (raw(), raw(delete_after=f"{lag_hours - 1}h")):
        with pytest.raises(RotationError, match="usage-publishing lag"):
            from_entry(early)
        assert any("usage-publishing lag" in e for e in problems(early))
    assert from_entry(raw(delete_after=f"{lag_hours}h")).delete_delay == (
        datetime.timedelta(hours=lag_hours)
    )
