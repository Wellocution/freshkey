# SPDX-License-Identifier: FSL-1.1-ALv2
"""Pytest plugin that keeps a test run off every real cloud account and network service.

Load it with `-p freshkey.pytest_isolation`. For the whole session it puts recording stubs for the cloud CLIs first on
PATH (so child processes are covered too), removes cloud credentials from the environment, points the AWS config
files at an empty file and refuses every socket connection that is not to this machine. Each test fails, naming the
call, if it reached a stub or a refused connection, even when the code under test caught the error. Every test
also gets an in-memory kill switch from `installation.kill_switch`, which `window.kill_switch` and every other
caller go through, so no test can read or set the real one, starts with no live-rendered reach map, and sees a
fixed host memory (`pickup.available_memory_mb`) with no pickup admitted (`pickup.Admission`)."""

import ipaddress
import os
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from freshkey import installation, pickup, reach_map

TEST_HOST_MEMORY_MB = 8192
STUBBED_CLIS = ("aws", "infisical", "gh", "gcloud", "gsutil", "heroku", "modal", "kubectl", "render")
CREDENTIAL_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "INFISICAL_TOKEN",
    "INFISICAL_UNIVERSAL_AUTH_CLIENT_ID",
    "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
    "HEROKU_API_KEY",
    "MODAL_TOKEN_ID",
    "MODAL_TOKEN_SECRET",
)
STUB_LOG_ENV = "FRESHKEY_TEST_STUB_LOG"
STUB = """#!/bin/sh
printf '%s %s %s\\n' "$(basename "$0")" "$1" "$2" >> "$FRESHKEY_TEST_STUB_LOG"
echo "freshkey tests: the real $(basename "$0") CLI is refused in tests" >&2
exit 97
"""

refused: list[str] = []


@dataclass
class InMemoryKillSwitch:
    name: str
    is_paused: bool = False
    pauses: int = 0

    def paused(self) -> bool:
        return self.is_paused

    def pause(self) -> None:
        self.pauses += 1
        self.is_paused = True


def _loopback(address) -> bool:
    if not isinstance(address, tuple):
        return True
    host = address[0]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _guard(method):
    def guarded(self, address, *args):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _loopback(address):
            refused.append(f"socket connection to {address[0]}:{address[1]}")
            raise ConnectionRefusedError(f"freshkey tests refuse network access to {address[0]}")
        return method(self, address, *args)

    return guarded


def pytest_configure(config):
    stub_dir = Path(tempfile.mkdtemp(prefix="freshkey-test-stubs-"))
    for name in STUBBED_CLIS:
        stub = stub_dir / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    empty = stub_dir / "empty-aws-config"
    empty.write_text("")
    for name in CREDENTIAL_VARS:
        os.environ.pop(name, None)
    os.environ["AWS_CONFIG_FILE"] = str(empty)
    os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(empty)
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    os.environ["CLOUDSDK_CONFIG"] = str(stub_dir / "gcloud")
    os.environ[STUB_LOG_ENV] = str(stub_dir / "calls.log")
    os.environ["PATH"] = f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    socket.socket.connect = _guard(socket.socket.connect)
    socket.socket.connect_ex = _guard(socket.socket.connect_ex)


def _stub_calls() -> list[str]:
    log = Path(os.environ[STUB_LOG_ENV])
    return log.read_text().splitlines() if log.exists() else []


@pytest.fixture(autouse=True)
def no_external_calls():
    stubbed_before, refused_before = len(_stub_calls()), len(refused)
    yield
    reached = _stub_calls()[stubbed_before:] + [
        f"real {line}" for line in refused[refused_before:]
    ]
    if reached:
        pytest.fail(f"test reached outside the machine: {reached}", pytrace=False)


@pytest.fixture(autouse=True)
def in_memory_kill_switch(monkeypatch):
    switch = InMemoryKillSwitch("/freshkey-tests/paused")
    monkeypatch.setattr(installation, "kill_switch", lambda: switch)
    return switch


@pytest.fixture(autouse=True)
def fixed_host_memory(monkeypatch):
    monkeypatch.setattr(pickup, "available_memory_mb", lambda: TEST_HOST_MEMORY_MB)
    monkeypatch.setattr(pickup, "ADMISSION", pickup.Admission())


@pytest.fixture(autouse=True)
def no_live_reach_map():
    yield
    reach_map.use(None)
