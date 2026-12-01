# SPDX-License-Identifier: FSL-1.1-ALv2
import datetime
import json

import pytest
import yaml

from freshkey import check, installation


def entry(**fields):
    return {
        "id": "orders-api",
        "locations": ["prod:/orders-api:ORDERS_TOKEN"],
        "vendor": "orders",
        "risk": "R2",
        "mechanism": "manual",
        "cadence": "90d",
        "last_rotated": datetime.date(2026, 9, 1),
        "copies_outside_store": [],
        "consumers": [],
        "usage_signal": "dashboard",
        "verify": "call it",
        "runbook": "runbooks/orders.md#rotate",
        "notes": "",
        **fields,
    }


@pytest.fixture
def registry_file(tmp_path):
    (tmp_path / "runbooks").mkdir()
    (tmp_path / "runbooks" / "orders.md").write_text("# Orders\n\n## Rotate\n")
    path = tmp_path / "registry.yaml"

    def write(*entries):
        path.write_text(yaml.safe_dump({"version": 2, "credentials": list(entries)}))
        return str(path)

    return write


def test_json_prints_one_versioned_document(registry_file, capsys):
    assert check.main(["--json", "--registry", registry_file(entry())]) == 0
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "ok": True, "warnings": [], "credentials": 1}
    assert check.main(["--json", "--registry", registry_file(entry(soak="7"))]) == 1
    failed = json.loads(capsys.readouterr().out)
    assert (failed["schema_version"], failed["ok"], set(failed)) == (1, False, {"schema_version", "ok", "problems"})
    assert any("duration '7'" in problem for problem in failed["problems"]), failed["problems"]


def test_strict_fails_an_entry_nothing_can_rotate(registry_file, capsys):
    path = registry_file(entry(), entry(id="orphan", locations=["prod:/billing:BILLING_TOKEN"], runbook=None))
    assert check.main(["--registry", path]) == 0
    capsys.readouterr()
    assert check.main(["--strict", "--registry", path]) == 1
    out = capsys.readouterr().out
    assert "orphan: needs a runbook that resolves" in out
    assert "orders-api:" not in out


def test_an_unknown_plugin_or_timezone_fails_the_config():
    config = {**installation.settings(), "event_sink": {"type": "carrier-pigeon"}, "timezone": "Mars/Olympus"}
    problems = check.plugin_problems(config)
    assert any("'carrier-pigeon'" in problem for problem in problems)
    assert any("'Mars/Olympus'" in problem for problem in problems)
    assert check.plugin_problems(installation.settings()) == []
