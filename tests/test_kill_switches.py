# SPDX-License-Identifier: FSL-1.1-ALv2
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from freshkey import gcs, kill_switches, window
from freshkey.secret import RotationError, Secret
from freshkey.testing import KillSwitchContract

from .conformance import conforming_cli


def test_file_switch_runs_only_on_false_and_fails_closed_when_missing(tmp_path):
    switch = kill_switches.file({"path": str(tmp_path / "paused")})
    with pytest.raises(RotationError, match="unreadable: FileNotFoundError"):
        switch.paused()
    (tmp_path / "paused").write_text("false\n")
    assert switch.paused() is False
    (tmp_path / "paused").write_text("maybe")
    assert switch.paused() is True
    (tmp_path / "paused").write_text("false")
    switch.pause()
    assert (tmp_path / "paused").read_text() == "true" and switch.paused() is True


def test_an_unreadable_switch_stops_the_window(tmp_path, monkeypatch):
    switch = kill_switches.FileKillSwitch(tmp_path / "missing")
    monkeypatch.setattr(window, "kill_switch", lambda: switch)
    assert "unreadable" in window.kill_switch_stop(fresh=True)


def test_a_read_only_switch_reports_that_it_could_not_pause(monkeypatch):
    switch = kill_switches.env({"variable": "FRESHKEY_PAUSED"})
    monkeypatch.setattr(window, "kill_switch", lambda: switch)
    stopped, paused = window.pause_window("unit failed")
    assert paused is False and "set it to true in the CI settings" in stopped


class TestEnvKillSwitch(KillSwitchContract):
    @pytest.fixture
    def switch(self, monkeypatch):
        monkeypatch.setenv("FRESHKEY_PAUSED", "false")
        return kill_switches.env({"variable": "FRESHKEY_PAUSED"})

    @pytest.fixture
    def make_unreadable(self, monkeypatch):
        return lambda: monkeypatch.delenv("FRESHKEY_PAUSED")


class FakeAws:
    def __init__(self, body):
        self.body = body
        self.calls = []

    def __call__(self, *args, timeout=60):
        self.calls.append(args[:2])
        assert args[args.index("--bucket") + 1] == "acme-ops" and args[args.index("--key") + 1] == "rotation/paused"
        if args[:2] == ("s3api", "get-object"):
            if self.body is None:
                return subprocess.CompletedProcess(args, 254, "", "An error occurred (NoSuchKey)")
            Path(args[-1]).write_text(self.body)
            return subprocess.CompletedProcess(args, 0, "{}", "")
        self.body = Path(args[args.index("--body") + 1]).read_text()
        return subprocess.CompletedProcess(args, 0, "{}", "")


def test_s3_object_switch_fails_closed_and_pauses(monkeypatch):
    aws = FakeAws(None)
    monkeypatch.setattr(kill_switches, "aws", conforming_cli(aws))
    switch = kill_switches.s3_object({"uri": "s3://acme-ops/rotation/paused", "region": "us-east-1"})
    with pytest.raises(RotationError, match="NoSuchKey"):
        switch.paused()
    aws.body = "false"
    assert switch.paused() is False
    switch.pause()
    assert aws.body == "true" and switch.paused() is True


def test_gcs_object_switch_fails_closed_and_pauses(monkeypatch):
    stored = {}

    def bucket(request):
        if request.method == "GET":
            if "body" not in stored:
                return httpx.Response(404)
            return httpx.Response(200, text=stored["body"], headers={"x-goog-generation": "3"})
        assert "ifGenerationMatch" not in request.url.params
        stored["body"] = request.content.decode()
        return httpx.Response(200, json={})

    monkeypatch.setattr(gcs, "client", lambda: httpx.Client(base_url=gcs.API, transport=httpx.MockTransport(bucket)))
    switch = kill_switches.gcs_object({"uri": "gs://acme-ops/rotation/paused"})
    with pytest.raises(RotationError, match="no such object"):
        switch.paused()
    stored["body"] = "false"
    assert switch.paused() is False
    switch.pause()
    assert switch.paused() is True


def test_github_variable_switch_fails_closed_and_keeps_its_token_out_of_errors(monkeypatch):
    variables = {}

    def github(request):
        assert request.url.path == "/repos/acme/ops/actions/variables/ROTATION_PAUSED"
        assert request.headers["authorization"] == "Bearer synthetic-switch-token"
        if request.method == "PATCH":
            variables["ROTATION_PAUSED"] = json.loads(request.content)["value"]
            return httpx.Response(204)
        if "ROTATION_PAUSED" not in variables:
            return httpx.Response(404, text="synthetic-switch-token")
        return httpx.Response(200, json={"name": "ROTATION_PAUSED", "value": variables["ROTATION_PAUSED"]})

    switch = kill_switches.GitHubVariableKillSwitch(
        "acme/ops",
        "ROTATION_PAUSED",
        Secret("synthetic-switch-token"),
        httpx.Client(base_url="https://api.github.com/", transport=httpx.MockTransport(github)),
    )
    with pytest.raises(RotationError, match="returned 404") as unreadable:
        switch.paused()
    assert "synthetic-switch-token" not in str(unreadable.value)
    variables["ROTATION_PAUSED"] = "false"
    assert switch.paused() is False
    switch.pause()
    assert switch.paused() is True
