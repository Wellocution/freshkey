# SPDX-License-Identifier: FSL-1.1-ALv2
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from freshkey import cli, state
from freshkey.gate import Usage
from freshkey.operator_io import TerminalOperator
from freshkey.providers.base import Context
from freshkey.secret import RotationError

from freshkey.testing import FakeStore, from_document, install_provider
from .test_window import FakeVendor, entry


class ConfirmingVendor(FakeVendor):
    def revoke(self, old, prior_values):
        if not self.ctx.operator.confirm(
            f"Deleted the old {self.credential.id} key in the dashboard?"
        ):
            raise RotationError("operator did not confirm the revoke")
        return super().revoke(old, prior_values)


@pytest.fixture
def clock(monkeypatch, state_dir):
    now = [datetime(2026, 10, 25, tzinfo=timezone.utc)]

    class Time(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(state, "datetime", Time)
    install_provider(monkeypatch, "fake_vendor", FakeVendor)
    install_provider(monkeypatch, "confirming_vendor", ConfirmingVendor)
    monkeypatch.setattr(FakeVendor, "revoked", [])
    monkeypatch.setattr(FakeVendor, "usage_signal", {})
    fake = FakeStore({"prod:/vendor:KEY": "old-value"})
    monkeypatch.setattr("freshkey.stores.infisical.session_token", lambda: "fake")
    monkeypatch.setattr("freshkey.stores.infisical.InfisicalClient", lambda token: fake)
    monkeypatch.setattr(
        cli,
        "Context",
        lambda **kwargs: Context(**kwargs, interactive=False, now=lambda: now[0]),
    )
    return now


def run_json(capsys, *args):
    capsys.readouterr()
    code = cli.main([*args, "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_exit_codes_separate_waiting_from_failure(clock, monkeypatch, capsys):
    row = entry("vendor", "R2", ["prod:/vendor:KEY"])
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    code, plan = run_json(capsys, "vendor")
    assert (code, plan["schema_version"], plan["action"]) == (0, 1, "plan")
    assert cli.main(["vendor", "--execute"]) == 0
    propagated = clock[0]
    clock[0] += timedelta(days=1)
    code, status = run_json(capsys, "vendor", "--status")
    assert code == cli.EXIT_WAITING == 75
    assert status["waiting"] == {
        "condition": "soak",
        "earliest": (propagated + timedelta(days=6)).isoformat(),
    }
    assert cli.main(["vendor", "--status"]) == 75
    assert "waiting" not in capsys.readouterr().out
    clock[0] = propagated + timedelta(days=6)
    FakeVendor.usage_signal["vendor"] = Usage.FAILED
    code, failed = run_json(capsys, "vendor", "--revoke", "--execute")
    assert code == 1 and "waiting" not in failed and FakeVendor.revoked == []
    FakeVendor.usage_signal["vendor"] = Usage.UNUSED
    assert cli.main(["vendor", "--revoke", "--execute"]) == 0
    assert FakeVendor.revoked == ["vendor"]
    for step in (["--status"], ["--revoke", "--execute"]):
        code, done = run_json(capsys, "vendor", *step)
        assert (code, done["pending"]) == (0, None) and "error" not in done
    assert FakeVendor.revoked == ["vendor"]


def test_needs_approval_names_the_action_and_only_its_step_clears_it(
    clock, monkeypatch, capsys
):
    row = entry(
        "vendor",
        "R2",
        ["prod:/vendor:KEY"],
        provider={"module": "confirming_vendor", "sync_wait_s": 0},
        soak="0d",
    )
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    assert cli.main(["vendor", "--execute"]) == 0
    code, refused = run_json(capsys, "vendor", "--revoke", "--execute")
    approval = refused["needs_approval"]
    assert code == cli.EXIT_NEEDS_APPROVAL == 77 and FakeVendor.revoked == []
    assert approval == {
        "credential": "vendor",
        "environment": "prod",
        "step": approval["step"],
        "action": "Deleted the old vendor key in the dashboard?",
    }
    assert approval["step"].startswith("revoke:")
    other = TerminalOperator(None, "revoke", "other").approval_step(approval["action"])
    assert other != approval["step"]
    wrong_step = "status:" + approval["step"].split(":", 1)[1]
    assert cli.main(["vendor", "--revoke", "--execute", "--approve", wrong_step]) == 77
    assert FakeVendor.revoked == []
    assert cli.main(["vendor", "--revoke", "--execute", "--approve", approval["step"]]) == 0
    assert FakeVendor.revoked == ["vendor"]


def test_a_refusing_sink_joins_the_one_json_document_and_fails_the_run(clock, monkeypatch, capsys):
    class RefusingSink:
        def event(self, event):
            raise RotationError("event webhook returned 503")

        summary = event

    row = entry("vendor", "R2", ["prod:/vendor:KEY"])
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    monkeypatch.setattr(cli, "run_sink", lambda client: RefusingSink())
    code, executed = run_json(capsys, "vendor", "--execute")
    assert code == 1 and executed["action"] == "propagate" and executed["sink_error"] == "event webhook returned 503"


def test_an_unexpected_connector_failure_still_prints_one_json_document(clock, monkeypatch, capsys):
    def unreachable(self, location):
        raise httpx.ConnectError("connection refused")

    row = entry("vendor", "R2", ["prod:/vendor:KEY"])
    monkeypatch.setattr(cli.registry, "load", lambda path: from_document({"credentials": [row]}))
    monkeypatch.setattr(FakeStore, "get_secret", unreachable)
    code, failed = run_json(capsys, "vendor")
    assert code == 1 and failed["error"].startswith("unexpected ConnectError")


def test_a_subcommand_failure_still_prints_one_json_document(tmp_path, capsys):
    code, failed = run_json(capsys, "check", "--registry", str(tmp_path / "missing.yaml"))
    assert code == 1 and failed["error"].startswith("unexpected FileNotFoundError")
