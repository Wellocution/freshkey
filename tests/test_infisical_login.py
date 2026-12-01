# SPDX-License-Identifier: FSL-1.1-ALv2
import subprocess

import pytest

from freshkey.secret import RotationError
from freshkey.stores import infisical


@pytest.fixture
def cli(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, 0, stdout="machine-token\n", stderr="")

    monkeypatch.setattr(infisical.subprocess, "run", run)
    monkeypatch.setattr(infisical, "configured_host", lambda: None)
    monkeypatch.setenv("INFISICAL_ROTATOR_IDENTITY_ID", "identity-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "long-term-key")
    return calls


def test_aws_iam_stays_the_default_and_never_signs_with_injected_keys(cli, monkeypatch):
    monkeypatch.delenv("INFISICAL_ROTATOR_LOGIN_METHOD", raising=False)
    assert infisical.machine_identity_token().reveal() == "machine-token"
    argv, env = cli[0]
    assert argv == ["infisical", "login", "--method=aws-iam", "--machine-identity-id=identity-1", "--plain", "--silent"]
    assert "AWS_ACCESS_KEY_ID" not in env


def test_gcp_id_token_signs_in_to_the_configured_host(cli, monkeypatch):
    monkeypatch.setenv("INFISICAL_ROTATOR_LOGIN_METHOD", "gcp-id-token")
    monkeypatch.setattr(infisical, "configured_host", lambda: "https://eu.infisical.com")
    infisical.machine_identity_token()
    argv, _ = cli[0]
    assert argv[1:5] == [
        "login",
        "--method=gcp-id-token",
        "--machine-identity-id=identity-1",
        "--domain=https://eu.infisical.com",
    ]


def test_a_method_that_carries_a_secret_is_refused_before_any_cli_call(cli, monkeypatch):
    monkeypatch.setenv("INFISICAL_ROTATOR_LOGIN_METHOD", "universal-auth")
    with pytest.raises(RotationError, match="not supported"):
        infisical.machine_identity_token()
    assert cli == []
