# SPDX-License-Identifier: FSL-1.1-ALv2
import subprocess

import httpx
import pytest

from freshkey import pickup, transient
from freshkey.consumers import github as github_app
from freshkey.consumers import modal as modal_pickup
from freshkey.secret import RotationError, Secret
from freshkey.stores.infisical import InfisicalClient

from .test_github_app import app_world  # noqa: F401


def github(app_world, monkeypatch, run_responses):
    """A GitHub client whose installation and token calls succeed and whose repo calls answer from the list in turn."""
    fake, _, _ = app_world
    calls = []

    def handler(request):
        path = request.url.path
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": 99})
        if path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "app-token"})
        calls.append((request.method, path))
        answer = run_responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(github_app.httpx, "Client", lambda **kwargs: client)
    return fake, calls


RUN = {"id": 7, "status": "completed"}


def test_persistent_github_500_fails_with_the_same_error_after_the_budget(
    app_world,
    monkeypatch,
    transient_waits,
):
    fake, calls = github(app_world, monkeypatch, [httpx.Response(500)] * 4)
    with pytest.raises(RotationError, match=r"^GitHub pickup GET returned 500$"):
        modal_pickup._github_run(fake, 7)
    assert len(calls) == transient.ATTEMPTS
    assert transient_waits == [5, 10, 20]


def test_github_404_fails_at_once(app_world, monkeypatch, transient_waits):
    fake, calls = github(app_world, monkeypatch, [httpx.Response(404)])
    with pytest.raises(
        github_app.GitHubNotFound, match=r"^GitHub pickup GET returned 404$"
    ):
        modal_pickup._github_run(fake, 7)
    assert len(calls) == 1
    assert transient_waits == []


def test_github_connection_reset_is_retried(app_world, monkeypatch, transient_waits):
    fake, calls = github(
        app_world,
        monkeypatch,
        [httpx.ReadError("connection reset"), httpx.Response(200, json=RUN)],
    )
    assert modal_pickup._github_run(fake, 7) == RUN
    assert len(calls) == 2


def test_github_dispatch_is_never_retried(app_world, monkeypatch, transient_waits):
    fake, calls = github(
        app_world, monkeypatch, [httpx.Response(500), httpx.Response(204)]
    )
    with github_app.GitHub(fake) as client:
        with pytest.raises(RotationError, match="GitHub pickup POST returned 500"):
            client.request(
                "POST", "actions/workflows/x.yml/dispatches", {"ref": "main"}
            )
    assert calls == [
        ("POST", "/repos/example-org/example-repo/actions/workflows/x.yml/dispatches")
    ]
    assert transient_waits == []


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_writes_are_sent_once_whatever_fails(method, transient_waits):
    sends = []

    def send():
        sends.append(1)
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(httpx.ConnectTimeout):
        transient.request(method, send)
    assert sends == [1]
    assert transient.request(method, lambda: httpx.Response(503)).status_code == 503
    assert transient_waits == []


def test_rate_limit_waits_for_retry_after(transient_waits):
    responses = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    assert transient.request("GET", lambda: responses.pop(0)).status_code == 200
    assert transient_waits == [7]


def test_retries_stop_at_the_budget(monkeypatch, transient_waits):
    clock = [0.0]
    monkeypatch.setattr(transient, "monotonic", lambda: clock[0])

    def wait(delay):
        transient_waits.append(delay)
        clock[0] += delay

    monkeypatch.setattr(transient, "sleep", wait)

    def slow():
        clock[0] += 25
        return httpx.Response(503)

    assert transient.request("GET", slow).status_code == 503
    # 25 s, wait 5 (30), 25 s (55): another wait of 10 would pass 60.
    assert transient_waits == [5]


def cli(results):
    calls = []

    def run_once():
        calls.append(1)
        return results.pop(0)

    return calls, run_once


def done(code, stderr=""):
    return subprocess.CompletedProcess([], code, "[]", stderr)


def test_gcloud_describe_retries_a_transient_failure(monkeypatch, transient_waits):
    seen = []
    results = [
        done(
            1,
            "ERROR: (gcloud.run.services.describe) HTTPError 503: Service Unavailable",
        ),
        done(0),
    ]

    def run(args, **kwargs):
        seen.append(args)
        return results.pop(0)

    monkeypatch.setattr(subprocess, "run", run)
    assert pickup._cli(["gcloud", "run", "services", "describe", "svc"]) == []
    assert len(seen) == 2
    assert transient_waits == [5]


def test_modal_history_retries_unavailable(transient_waits):
    calls, run_once = cli(
        [done(1, "grpclib StreamTerminatedError: UNAVAILABLE"), done(0)]
    )
    assert (
        transient.run(["modal", "app", "history", "app-a"], run_once).returncode
        == 0
    )
    assert len(calls) == 2


def test_cli_writes_are_never_retried(transient_waits):
    calls, run_once = cli([done(1, "HTTPError 503: Service Unavailable"), done(0)])
    assert transient.run(["gcloud", "run", "services", "update", "s"], run_once).returncode == 1
    assert len(calls) == 1
    assert transient_waits == []


def test_infisical_reads_retry_5xx_and_writes_do_not(monkeypatch, transient_waits):
    monkeypatch.setenv("FRESHKEY_HEADLESS", "0")
    statuses = [502, 200, 503, 200]
    methods = []

    def handler(request):
        methods.append(request.method)
        return httpx.Response(statuses.pop(0), json={"secretSyncs": []})

    http = httpx.Client(
        base_url="https://infisical.test", transport=httpx.MockTransport(handler)
    )
    c = InfisicalClient(Secret("token"), http=http)
    assert c.syncs() == []
    assert c._request("POST", "/api/v2/folders", json={}).status_code == 503
    assert methods == ["GET", "GET", "POST"]
    assert transient_waits == [5]


def test_infisical_runner_429_waits_are_capped_and_garbage_falls_back(monkeypatch):
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")
    headers = ["999999", "soon", "Wed, 21 Oct 2099 07:28:00 GMT", "3"]
    waits = []
    monkeypatch.setattr("freshkey.stores.infisical.time.sleep", waits.append)

    def handler(request):
        return httpx.Response(429, headers={"Retry-After": headers.pop(0)}) if headers else httpx.Response(200)

    http = httpx.Client(base_url="https://infisical.test", transport=httpx.MockTransport(handler))
    assert InfisicalClient(Secret("token"), http=http)._send("GET", "/api/v1/x").status_code == 200
    assert waits == [60, 2, 60, 3]
