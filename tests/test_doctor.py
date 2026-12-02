# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey doctor` and `freshkey selftest` through the CLI on fakes; `test_servers` runs both against a real Vault."""

import json

import httpx
import pytest
import yaml

from freshkey import cli, installation
from freshkey.stores.vault_kv2 import VaultKv2Store


def write_installation(root, store: dict):
    """An installation in `root` whose one store is `store`, holding the registry's one credential `prod:/svc:API_KEY`;
    its journal is a file and its sink prints, so neither has a grant to check."""
    (root / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "credentials": [
                    {
                        "id": "svc/api",
                        "locations": ["prod:/svc:API_KEY"],
                        "vendor": "svc",
                        "mechanism": "manual",
                        "copies_outside_store": [],
                        "consumers": [{"kind": "plain", "name": "svc", "pickup": "restart"}],
                    }
                ],
            }
        )
    )
    (root / "shared.jsonl").write_text("")
    path = root / "freshkey.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "paths": {"registry": "registry.yaml", "journal": "journal.jsonl", "reach_map": "reach.yaml", "step_targets": "t.yaml"},
                "reach_map_rerender": "true",
                "kill_switch": {"type": "file", "path": "paused"},
                "journal": {"shared": str(root / "shared.jsonl"), "state_dir": str(root / "state")},
                "event_sink": {"type": "stdout-json"},
                "secret_store": store,
                "timezone": "UTC",
                "environments": ["prod"],
                "window": {"cadence_days": [1, 7], "budget_minutes": 60},
            }
        )
    )
    return path


VAULT = {"type": "vault-kv2", "address": "http://vault.test", "auth": {"method": "token", "token_env": "UNSET"}, "environments": {"prod": {"mount": "secret", "prefix": "app"}}}


def test_doctor_names_what_the_vault_token_lacks_and_reports_what_it_cannot_check(tmp_path, chosen_config, monkeypatch, capsys):
    held = {"secret/data/app/svc": ["read"], "secret/metadata/app/svc": ["read", "list"]}

    def vault(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sys/capabilities-self"
        return httpx.Response(200, json={"data": {path: held[path] for path in json.loads(request.content)["paths"]}})

    client = httpx.Client(base_url="http://vault.test", transport=httpx.MockTransport(vault))
    monkeypatch.setattr(installation, "built_store", lambda config: VaultKv2Store(client, {"prod": ("secret", "app")}))
    path = write_installation(tmp_path, VAULT)

    assert cli.main(["doctor", "--config", str(path), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["missing"] == ["vault update on secret/data/app/svc"]
    assert {check["plugin"]: check["status"] for check in report["checks"]} == {
        "store vault-kv2": "missing",
        "journal": "unchecked",
        "kill_switch": "unchecked",
        "event_sink": "unchecked",
    }

    held["secret/data/app/svc"].append("update")
    assert cli.main(["doctor", "--config", str(path)]) == 0
    assert "doctor: 0 failed, 1 ok, 3 unchecked" in capsys.readouterr().out


def test_selftest_without_yes_off_a_terminal_needs_approval_and_signs_in_to_nothing(tmp_path, chosen_config, monkeypatch, capsys):
    monkeypatch.setattr(installation, "built_store", lambda config: pytest.fail("selftest signed in before a yes"))
    path = write_installation(tmp_path, VAULT)

    assert cli.main(["selftest", "--store", "vault-kv2", "--config", str(path), "--json"]) == cli.EXIT_NEEDS_APPROVAL
    approval = json.loads(capsys.readouterr().out)["needs_approval"]
    assert approval["store"] == "vault-kv2" and approval["step"] == "selftest"
    assert "freshkey-selftest-" in approval["action"] and "--yes" in approval["action"]
